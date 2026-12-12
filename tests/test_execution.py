import asyncio
import threading
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager

import pytest
from conftest import changed

from lab_checker.analysis import AnalyzerRegistry
from lab_checker.errors import QueueOverflow, SubmissionError
from lab_checker.execution import AnalysisExecutor
from lab_checker.job_service import EnqueueResult, JobService
from lab_checker.job_store import InMemoryJobStore
from lab_checker.models import AnalysisJob, Assignment, JobStatus
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.testing import ControlledAnalyzer


def run[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


def harness(
    analyzer: ControlledAnalyzer,
    assignment: Assignment,
    *,
    concurrency_limit: int = 3,
    queue_limit: int = 32,
    job_timeout: float = 5.0,
) -> tuple[InMemoryJobStore, JobService, AnalysisExecutor]:
    store = InMemoryJobStore()

    def registry(repository: InMemorySubmissionRepository) -> AnalyzerRegistry:
        result = AnalyzerRegistry()
        result.register(analyzer.analyzer_id, lambda: analyzer)
        return result

    executor = AnalysisExecutor(
        store,
        {assignment.assignment_id: assignment},
        registry,
        concurrency_limit=concurrency_limit,
        queue_limit=queue_limit,
        job_timeout=job_timeout,
    )
    service = JobService(
        store, executor, {assignment.assignment_id: assignment}, (analyzer.analyzer_id,)
    )
    return store, service, executor


@asynccontextmanager
async def running(
    service: JobService, release: threading.Event | None = None
) -> AsyncIterator[None]:
    await service.start()
    try:
        yield
    finally:
        if release is not None:
            release.set()
        await service.stop()


async def submit_many(service: JobService, count: int) -> None:
    for number in range(count):
        await service.submit(changed(submission_id=f"job-{number:02d}"), "student-001")


async def wait_status(store: InMemoryJobStore, job_id: str, expected: JobStatus) -> None:
    async with asyncio.timeout(2):
        while True:
            job = await store.get_job(job_id)
            assert job is not None
            if job.status == expected:
                return
            await asyncio.sleep(0)


async def wait_stopped(executor: AnalysisExecutor) -> None:
    async with asyncio.timeout(2):
        while executor.active_job_count:
            await asyncio.sleep(0)


async def stored_job(store: InMemoryJobStore, job_id: str) -> AnalysisJob:
    job = await store.get_job(job_id)
    assert job is not None
    return job


def enqueue(
    service: JobService, number: int, key: str | None = None
) -> Coroutine[object, object, EnqueueResult]:
    return service.enqueue(f"job-{number:02d}", "controlled", key or f"key-{number}")


def test_twenty_jobs_obey_concurrency_limit(assignment: Assignment) -> None:
    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()
        analyzer = ControlledAnalyzer(release=release, notify_at=3, started=started)
        store, service, _ = harness(analyzer, assignment)
        async with running(service, release):
            await submit_many(service, 20)
            jobs = [
                await service.enqueue(f"job-{n:02d}", "controlled", f"key-{n}") for n in range(20)
            ]
            assert await asyncio.to_thread(started.wait, 1)
            assert analyzer.active == 3
            release.set()
            for item in jobs:
                await wait_status(store, item.job.job_id, "succeeded")
            assert analyzer.max_active == 3
            assert len(analyzer.calls) == 20

    run(scenario())


def test_queue_overflow_preserves_submission(assignment: Assignment) -> None:
    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()
        analyzer = ControlledAnalyzer(release=release, notify_at=1, started=started)
        store, service, _ = harness(analyzer, assignment, concurrency_limit=1, queue_limit=1)
        async with running(service, release):
            await submit_many(service, 3)
            first = (await enqueue(service, 0)).job
            assert await asyncio.to_thread(started.wait, 1)
            second = (await enqueue(service, 1)).job
            with pytest.raises(QueueOverflow):
                await enqueue(service, 2)
            assert await store.get_submission("job-02") is not None
            assert await store.find_job("key-2") is None
            release.set()
            await wait_status(store, first.job_id, "succeeded")
            await wait_status(store, second.job_id, "succeeded")

    run(scenario())


def test_cancel_before_start(assignment: Assignment) -> None:
    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()
        analyzer = ControlledAnalyzer(release=release, notify_at=1, started=started)
        store, service, _ = harness(analyzer, assignment, concurrency_limit=1, queue_limit=2)
        async with running(service, release):
            await submit_many(service, 2)
            first = (await enqueue(service, 0)).job
            assert await asyncio.to_thread(started.wait, 1)
            second = (await enqueue(service, 1)).job
            canceled = await service.cancel(second.job_id)
            assert canceled.status == "canceled"
            release.set()
            await wait_status(store, first.job_id, "succeeded")
            assert (await stored_job(store, second.job_id)).status == "canceled"
            assert "job-01" not in analyzer.calls
            assert await store.list_reports("job-01") == ()

    run(scenario())


def test_cancel_running_job(assignment: Assignment) -> None:
    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()
        analyzer = ControlledAnalyzer(release=release, notify_at=1, started=started)
        store, service, executor = harness(analyzer, assignment, concurrency_limit=1)
        async with running(service, release):
            await submit_many(service, 1)
            job = (await enqueue(service, 0)).job
            assert await asyncio.to_thread(started.wait, 1)
            assert (await service.cancel(job.job_id)).status == "canceled"
            release.set()
            await wait_stopped(executor)
            assert (await stored_job(store, job.job_id)).status == "canceled"
            assert await store.list_reports("job-00") == ()
            assert executor.active_job_count == 0
        remaining = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and task.get_name().startswith("analysis-")
        ]
        assert remaining == []

    run(scenario())


def test_timeout(assignment: Assignment) -> None:
    async def scenario() -> None:
        release = threading.Event()
        started = threading.Event()
        analyzer = ControlledAnalyzer(release=release, notify_at=1, started=started)
        store, service, executor = harness(
            analyzer, assignment, concurrency_limit=1, job_timeout=0.02
        )
        async with running(service, release):
            await submit_many(service, 1)
            job = (await enqueue(service, 0)).job
            assert await asyncio.to_thread(started.wait, 1)
            await wait_status(store, job.job_id, "timeout")
            release.set()
            await wait_stopped(executor)
            assert await store.list_reports("job-00") == ()

    run(scenario())


def test_collect_errors_policy(assignment: Assignment) -> None:
    async def scenario() -> None:
        analyzer = ControlledAnalyzer(fail_for={"job-00"})
        store, service, _ = harness(analyzer, assignment, concurrency_limit=2)
        async with running(service):
            await submit_many(service, 2)
            failed = (await enqueue(service, 0)).job
            succeeded = (await enqueue(service, 1)).job
            await wait_status(store, failed.job_id, "failed")
            await wait_status(store, succeeded.job_id, "succeeded")
            error = (await stored_job(store, failed.job_id)).error
            assert error is not None and "Запрошенный отказ" in error
            assert len(await store.list_reports("job-01")) == 1

    run(scenario())


def test_idempotency_and_conflict(assignment: Assignment) -> None:
    async def scenario() -> None:
        analyzer = ControlledAnalyzer()
        store, service, _ = harness(analyzer, assignment)
        async with running(service):
            await submit_many(service, 1)
            first = await service.enqueue("job-00", "controlled", "same-key")
            repeated = await service.enqueue("job-00", "controlled", "same-key")
            assert repeated.job.job_id == first.job.job_id
            assert not repeated.created
            with pytest.raises(SubmissionError) as conflict:
                await service.enqueue("job-00", "other", "same-key")
            assert conflict.value.code == "conflict"
            await wait_status(store, first.job.job_id, "succeeded")

    run(scenario())


def test_failed_job_requires_new_key_for_new_job(assignment: Assignment) -> None:
    async def scenario() -> None:
        analyzer = ControlledAnalyzer(fail_for={"job-00"})
        store, service, _ = harness(analyzer, assignment)
        async with running(service):
            await submit_many(service, 1)
            first = await service.enqueue("job-00", "controlled", "failed-key")
            await wait_status(store, first.job.job_id, "failed")
            repeated = await service.enqueue("job-00", "controlled", "failed-key")
            assert repeated.job.job_id == first.job.job_id
            second = await service.enqueue("job-00", "controlled", "new-key")
            assert second.job.job_id != first.job.job_id
            assert second.job.attempt_no == 1
            await wait_status(store, second.job.job_id, "failed")
            assert (await stored_job(store, first.job.job_id)).status == "failed"
