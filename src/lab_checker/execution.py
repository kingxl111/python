"""Ограниченный asyncio-исполнитель синхронных анализаторов."""

import asyncio
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from lab_checker.analysis import AnalysisContext, AnalysisService, AnalyzerRegistry
from lab_checker.errors import AnalysisFailure, QueueOverflow
from lab_checker.job_store import JobStore
from lab_checker.models import AnalysisReport, Assignment, Submission
from lab_checker.repositories import InMemorySubmissionRepository

RegistryFactory = Callable[[InMemorySubmissionRepository], AnalyzerRegistry]


class AnalysisExecutor:
    """Очередь живёт в одном процессе; синхронный CPU-анализ уходит в потоки."""

    def __init__(
        self,
        store: JobStore,
        assignments: dict[str, Assignment],
        registry_factory: RegistryFactory,
        *,
        concurrency_limit: int = 4,
        queue_limit: int = 16,
        job_timeout: float = 30.0,
    ) -> None:
        if concurrency_limit < 1 or queue_limit < 1 or job_timeout <= 0:
            raise ValueError("Лимиты должны быть положительными")
        self.store = store
        self.assignments = assignments
        self.registry_factory = registry_factory
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.job_timeout = job_timeout
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=queue_limit)
        self._admission_lock = asyncio.Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=concurrency_limit, thread_name_prefix="lab-checker-analysis"
        )
        self._workers: list[asyncio.Task[None]] = []
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._futures: set[asyncio.Future[AnalysisReport]] = set()
        self._accepting = False

    @property
    def active_job_count(self) -> int:
        return len(self._job_tasks)

    @property
    def waiting_job_count(self) -> int:
        return self._queue.qsize()

    async def start(self) -> None:
        if self._accepting:
            return
        await self.store.fail_unfinished()
        self._accepting = True
        self._workers = [
            asyncio.create_task(self._worker(), name=f"analysis-worker-{number}")
            for number in range(self.concurrency_limit)
        ]

    @asynccontextmanager
    async def admission(self) -> AsyncIterator[None]:
        """Резервирует место на всю операцию сохранения и постановки."""
        async with self._admission_lock:
            if not self._accepting:
                raise RuntimeError("Исполнитель остановлен")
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
        if not self._accepting and not self._workers:
            return
        self._accepting = False
        for task in tuple(self._job_tasks.values()):
            task.cancel()
        if self._job_tasks:
            await asyncio.gather(*tuple(self._job_tasks.values()), return_exceptions=True)
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        while not self._queue.empty():
            job_id = self._queue.get_nowait()
            await self.store.change_status(
                job_id, ("queued",), "canceled", "Исполнитель остановлен до запуска"
            )
            self._queue.task_done()
        if self._futures:
            await asyncio.gather(*tuple(self._futures), return_exceptions=True)
        await asyncio.to_thread(self._pool.shutdown, wait=True, cancel_futures=True)

    async def _worker(self) -> None:
        while True:
            job_id = await self._queue.get()
            task = asyncio.create_task(self._execute(job_id), name=f"analysis-job-{job_id}")
            self._job_tasks[job_id] = task
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is None or current.cancelling():
                    raise
            finally:
                self._job_tasks.pop(job_id, None)
                self._queue.task_done()

    async def _execute(self, job_id: str) -> None:
        job = await self.store.get_job(job_id)
        if job is None or job.status != "queued":
            return
        running = await self.store.change_status(job_id, ("queued",), "running")
        if running is None:
            return
        try:
            submission = await self.store.get_submission(job.submission_id)
            if submission is None:
                raise AnalysisFailure("Сдача задания отсутствует")
            assignment = self.assignments.get(submission.assignment_id)
            if assignment is None:
                raise AnalysisFailure("Задание для сдачи не описано")
            submissions = await self.store.list_submissions()
            context = AnalysisContext(assignment)
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(
                self._pool, self._run_sync, submissions, job.submission_id, job.analyzer_id, context
            )
            self._futures.add(future)
            future.add_done_callback(self._future_done)
            report = await asyncio.wait_for(asyncio.shield(future), timeout=self.job_timeout)
            await self.store.save_success(job_id, report)
        except TimeoutError:
            await self.store.change_status(
                job_id,
                ("running",),
                "timeout",
                f"Превышен тайм-аут {self.job_timeout} с",
            )
        except asyncio.CancelledError:
            await self.store.change_status(
                job_id, ("running",), "canceled", "Задание отменено пользователем"
            )
            raise
        except Exception as exc:
            await self.store.change_status(job_id, ("running",), "failed", str(exc))

    def _future_done(self, future: asyncio.Future[AnalysisReport]) -> None:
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
