"""Ограниченный asyncio-исполнитель с повторами и восстановлением."""

import asyncio
import logging
import math
import random
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Literal

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from lab_checker.analysis import AnalysisContext, AnalysisService, AnalyzerRegistry
from lab_checker.errors import (
    AnalysisFailure,
    QueueOverflow,
    ServiceUnavailable,
    TransientAnalysisError,
)
from lab_checker.isolated import Request, run_isolated
from lab_checker.job_store import JobStore
from lab_checker.models import AnalysisReport, Assignment, Submission
from lab_checker.observability import log_job_event
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.retry import RetryPolicy
from lab_checker.similarity import SimilarityConfig

RegistryFactory = Callable[[InMemorySubmissionRepository], AnalyzerRegistry]
Sleep = Callable[[float], Awaitable[None]]
CrashPoint = Literal["after_compute", "after_save"]


STORE_ERRORS = (OSError, InterfaceError, OperationalError, PoolTimeout)


class _ComputeTimeout(TimeoutError):
    """Истёк срок вычисления, а не обращения к БД."""


class SimulatedCrash(BaseException):
    """Контролируемая остановка без перевода задания в конечный статус."""


class AnalysisExecutor:
    """Один диспетчер очереди. Штатный API изолирует вычисления в процессах."""

    def __init__(
        self,
        store: JobStore,
        assignments: dict[str, Assignment],
        registry_factory: RegistryFactory,
        *,
        isolated_config: SimilarityConfig | None = None,
        concurrency_limit: int = 4,
        queue_limit: int = 16,
        job_timeout: float = 30.0,
        retry_policy: RetryPolicy | None = None,
        sleep: Sleep = asyncio.sleep,
        random_source: Callable[[], float] = random.random,
        logger: logging.Logger | None = None,
        crash_at: CrashPoint | None = None,
    ) -> None:
        if (
            type(concurrency_limit) is not int
            or concurrency_limit < 1
            or type(queue_limit) is not int
            or queue_limit < 1
        ):
            raise ValueError("Лимиты конкурентности и очереди должны быть положительными int")
        if (
            type(job_timeout) not in (int, float)
            or not math.isfinite(job_timeout)
            or job_timeout <= 0
        ):
            raise ValueError("Тайм-аут должен быть конечным положительным числом")
        self._isolated_config = isolated_config
        self._slots = asyncio.BoundedSemaphore(concurrency_limit)
        self.store = store
        self.assignments = assignments
        self.registry_factory = registry_factory
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.job_timeout = job_timeout
        self.retry_policy = retry_policy or RetryPolicy(max_attempts=1)
        self._sleep = sleep
        self._random_source = random_source
        self._logger = logger or logging.getLogger("lab_checker.jobs")
        self._crash_at = crash_at
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=queue_limit)
        self._admission_lock = asyncio.Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=concurrency_limit, thread_name_prefix="lab-checker-analysis"
        )
        self._workers: list[asyncio.Task[None]] = []
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._futures: set[asyncio.Future[AnalysisReport]] = set()
        self._accepting = False
        self._stopped = False

    @property
    def active_job_count(self) -> int:
        return len(self._job_tasks)

    @property
    def waiting_job_count(self) -> int:
        return self._queue.qsize()

    @property
    def accepting(self) -> bool:
        return self._accepting

    def context_for(self, assignment: Assignment, analyzer_id: str) -> AnalysisContext:
        if analyzer_id == "similarity" and self._isolated_config is not None:
            return AnalysisContext(assignment, config_version=self._isolated_config.config_hash)
        return AnalysisContext(assignment)

    async def start(self) -> None:
        if self._accepting:
            return
        if self._stopped:
            raise RuntimeError("Остановленный исполнитель нельзя запустить повторно")
        recovered = await self.store.recover_unfinished(self.retry_policy.max_attempts)
        self._accepting = True
        self._workers = [
            asyncio.create_task(self._worker(), name=f"analysis-worker-{number}")
            for number in range(self.concurrency_limit)
        ]
        for job_id in recovered:
            await self._queue.put(job_id)

    @asynccontextmanager
    async def admission(self) -> AsyncIterator[None]:
        """Резервирует место на всю операцию сохранения и постановки."""
        async with self._admission_lock:
            if not self._accepting:
                raise ServiceUnavailable("Исполнитель не готов принимать задания")
            if self._queue.full():
                raise QueueOverflow("Очередь заданий заполнена")
            yield

    def put_nowait(self, job_id: str) -> None:
        self._queue.put_nowait(job_id)

    def cancel_running(self, job_id: str) -> None:
        task = self._job_tasks.get(job_id)
        if task is not None:
            task.cancel()

    async def stop(self) -> None:
        self._accepting = False
        self._stopped = True
        self._pool.shutdown(wait=False, cancel_futures=True)
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        while not self._queue.empty():
            job_id = self._queue.get_nowait()
            try:
                await self.store.change_status(
                    job_id,
                    ("queued",),
                    "canceled",
                    "Исполнитель остановлен до запуска",
                    error_code="executor_stopped",
                )
            except STORE_ERRORS:
                # Сохранённое queued-задание подберёт следующий запуск.
                self._logger.warning("Остановка без связи с БД job_id=%s", job_id)
            self._queue.task_done()
        if self._futures:
            await asyncio.wait(self._futures, timeout=min(1.0, self.job_timeout))

    async def _worker(self) -> None:
        while not self._stopped:
            job_id = await self._queue.get()
            task = asyncio.create_task(self._execute(job_id), name=f"analysis-job-{job_id}")
            self._job_tasks[job_id] = task
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is None or current.cancelling():
                    raise
            except Exception:
                self._accepting = False
                raise
            finally:
                self._job_tasks.pop(job_id, None)
                self._queue.task_done()

    def _log(
        self,
        *,
        correlation_id: str,
        job_id: str,
        attempt_no: int,
        status: Literal["queued", "running", "succeeded", "failed", "canceled", "timeout"],
        started: float,
        error_code: str | None,
        analyzer_version: str,
    ) -> None:
        log_job_event(
            self._logger,
            correlation_id=correlation_id,
            job_id=job_id,
            attempt_no=attempt_no,
            status=status,
            duration_ms=(time.monotonic() - started) * 1000,
            error_code=error_code,
            analyzer_version=analyzer_version,
        )

    async def _cancel(
        self, job_id: str, correlation_id: str, attempt_no: int, started: float
    ) -> None:
        changed = await self.store.change_status(
            job_id,
            ("queued", "running"),
            "canceled",
            "Задание отменено пользователем",
            error_code="canceled",
        )
        self._log(
            correlation_id=correlation_id,
            job_id=job_id,
            attempt_no=attempt_no,
            status=changed.status if changed is not None else "canceled",
            started=started,
            error_code="canceled",
            analyzer_version="unknown",
        )

    async def _execute(self, job_id: str) -> None:
        # После потери подтверждения сначала читаем зафиксированное состояние.
        failures = 0
        while True:
            try:
                if failures:
                    current = await self.store.get_job(job_id)
                    if current is None or current.status not in ("queued", "running"):
                        return
                    if current.status == "running":
                        await self.store.retry_or_fail(
                            job_id,
                            "Связь с хранилищем прервана",
                            "dependency_unavailable",
                            self.retry_policy.max_attempts,
                            "failed",
                        )
                await self._attempts(job_id)
                return
            except STORE_ERRORS:
                if self._stopped:
                    return
                failures += 1
                self._logger.warning("Сбой хранилища job_id=%s, повтор %s", job_id, failures)
                await asyncio.sleep(
                    max(0.1, self.retry_policy.delay(failures, self._random_source))
                )

    async def _attempts(self, job_id: str) -> None:
        correlation_id = str(uuid.uuid4())
        while True:
            job = await self.store.get_job(job_id)
            if job is None or job.status != "queued":
                return
            attempt_no = job.attempt_no
            started = time.monotonic()
            running = await self.store.change_status(job_id, ("queued",), "running")
            if running is None:
                return
            self._log(
                correlation_id=correlation_id,
                job_id=job_id,
                attempt_no=attempt_no,
                status="running",
                started=started,
                error_code=None,
                analyzer_version="unknown",
            )
            retry_delay: float | None = None
            retry_error = ""
            retry_code = ""
            retry_status: Literal["failed", "timeout"] = "failed"
            analyzer_version = "unknown"
            try:
                submission = await self.store.get_submission(job.submission_id)
                if submission is None:
                    raise AnalysisFailure(
                        "Сдача задания отсутствует", error_code="missing_submission"
                    )
                assignment = self.assignments.get(submission.assignment_id)
                if assignment is None:
                    raise AnalysisFailure(
                        "Задание для сдачи не описано", error_code="missing_assignment"
                    )
                context = self.context_for(assignment, job.analyzer_id)
                if job.config_hash != context.config_hash:
                    raise AnalysisFailure(
                        "Конфигурация задания изменилась", error_code="config_changed"
                    )
                submissions = (
                    (submission,)
                    if self._isolated_config is not None
                    and job.analyzer_id in ("length", "template")
                    else await self.store.list_submissions()
                )
                try:
                    async with asyncio.timeout(self.job_timeout):
                        report = await self._compute(
                            submissions, job.submission_id, job.analyzer_id, context
                        )
                except TimeoutError as exc:
                    raise _ComputeTimeout from exc
                analyzer_version = report.analyzer_version
                if self._crash_at == "after_compute":
                    raise SimulatedCrash
                saved = await self.store.save_success(job_id, report)
                if self._crash_at == "after_save":
                    raise SimulatedCrash
                if saved is None:
                    return
                self._log(
                    correlation_id=correlation_id,
                    job_id=job_id,
                    attempt_no=attempt_no,
                    status="succeeded",
                    started=started,
                    error_code=None,
                    analyzer_version=analyzer_version,
                )
                return
            except _ComputeTimeout:
                retry_delay = (
                    self.retry_policy.delay(attempt_no, self._random_source)
                    if attempt_no < self.retry_policy.max_attempts
                    else 0.0
                )
                retry_error = f"Превышен тайм-аут {self.job_timeout} с"
                retry_code = "timeout"
                retry_status = "timeout"
            except STORE_ERRORS:
                raise
            except asyncio.CancelledError:
                await self._cancel(job_id, correlation_id, attempt_no, started)
                raise
            except SimulatedCrash:
                raise
            except Exception as exc:
                transient = isinstance(exc, TransientAnalysisError)
                if isinstance(exc, AnalysisFailure):
                    error_code = exc.error_code
                    message = str(exc)
                else:
                    error_code = "internal_error"
                    message = f"Ошибка обработки: {type(exc).__name__}"
                if not transient:
                    changed = await self.store.change_status(
                        job_id,
                        ("running",),
                        "failed",
                        message,
                        error_code=error_code,
                    )
                    if changed is not None:
                        self._log(
                            correlation_id=correlation_id,
                            job_id=job_id,
                            attempt_no=attempt_no,
                            status="failed",
                            started=started,
                            error_code=error_code,
                            analyzer_version=analyzer_version,
                        )
                    return
                retry_delay = (
                    self.retry_policy.delay(attempt_no, self._random_source)
                    if attempt_no < self.retry_policy.max_attempts
                    else 0.0
                )
                retry_error = message
                retry_code = error_code
                retry_status = "failed"
            if retry_delay is not None:
                changed = await self.store.retry_or_fail(
                    job_id,
                    retry_error,
                    retry_code,
                    self.retry_policy.max_attempts,
                    retry_status,
                )
                if changed is None:
                    return
                self._log(
                    correlation_id=correlation_id,
                    job_id=job_id,
                    attempt_no=attempt_no,
                    status=changed.status,
                    started=started,
                    error_code=retry_code,
                    analyzer_version=analyzer_version,
                )
                if changed.status != "queued":
                    return

                await self._sleep(retry_delay)

    async def _compute(
        self,
        submissions: tuple[Submission, ...],
        submission_id: str,
        analyzer_id: str,
        context: AnalysisContext,
    ) -> AnalysisReport:
        if self._isolated_config is not None:
            return await run_isolated(
                Request(submissions, submission_id, analyzer_id, context, self._isolated_config)
            )
        # Локальные тестовые фабрики могут содержать threading.Event и замыкания.
        await self._slots.acquire()
        try:
            future = asyncio.get_running_loop().run_in_executor(
                self._pool,
                self._run_sync,
                submissions,
                submission_id,
                analyzer_id,
                context,
            )
        except BaseException:
            self._slots.release()
            raise
        self._futures.add(future)
        future.add_done_callback(self._future_done)
        return await asyncio.shield(future)

    def _future_done(self, future: asyncio.Future[AnalysisReport]) -> None:
        self._slots.release()
        self._futures.discard(future)
        if not future.cancelled():
            future.exception()

    def _run_sync(
        self,
        submissions: tuple[Submission, ...],
        submission_id: str,
        analyzer_id: str,
        context: AnalysisContext,
    ) -> AnalysisReport:
        repository = InMemorySubmissionRepository()
        for submission in submissions:
            repository.add(submission)
        registry = self.registry_factory(repository)
        return AnalysisService(repository, registry).run(submission_id, analyzer_id, context)
