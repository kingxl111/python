import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Literal

import pytest
from conftest import DATA, changed
from fastapi.testclient import TestClient

from lab_checker.analysis import AnalysisContext, AnalyzerRegistry
from lab_checker.execution import AnalysisExecutor, SimulatedCrash
from lab_checker.hashing import submission_hash
from lab_checker.http_api import APIConfig, create_app
from lab_checker.job_service import JobService
from lab_checker.job_store import InMemoryJobStore, JobStore, utc_now
from lab_checker.models import AnalysisJob, AnalysisReport, Assignment, JobStatus
from lab_checker.parsing import parse_submission
from lab_checker.persistence import Database, SQLAlchemyJobStore
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.retry import RetryPolicy
from lab_checker.testing import ControlledAnalyzer


def run[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


def executor_for(
    store: JobStore,
    analyzer: ControlledAnalyzer,
    assignment: Assignment,
    *,
    max_attempts: int = 3,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    crash_at: Literal["after_compute", "after_save"] | None = None,
) -> AnalysisExecutor:
    def registry(repository: InMemorySubmissionRepository) -> AnalyzerRegistry:
        result = AnalyzerRegistry()
        result.register(analyzer.analyzer_id, lambda: analyzer)
        return result

    return AnalysisExecutor(
        store,
        {assignment.assignment_id: assignment},
        registry,
        concurrency_limit=1,
        queue_limit=4,
        retry_policy=RetryPolicy(max_attempts=max_attempts, backoff=0.1, jitter=0.2),
        random_source=lambda: 0.25,
        sleep=sleep if sleep is not None else asyncio.sleep,
        crash_at=crash_at,
    )


async def wait_status(store: JobStore, job_id: str, expected: JobStatus) -> None:
    async with asyncio.timeout(2):
        while True:
            job = await store.get_job(job_id)
            assert job is not None
            if job.status == expected:
                return
            await asyncio.sleep(0)


async def create_job(store: JobStore, assignment: Assignment, submission_id: str) -> AnalysisJob:
    submission = parse_submission(changed(submission_id=submission_id))
    await store.save_submission(submission)
    job = AnalysisJob(
        job_id=f"{submission_id}-analysis",
        submission_id=submission_id,
        submission_hash=submission_hash(submission),
        analyzer_id="controlled",
        config_hash=AnalysisContext(assignment).config_hash,
        status="queued",
        attempt_no=1,
        created_at=utc_now(),
        started_at=None,
        finished_at=None,
        idempotency_key=f"{submission_id}-key",
    )
    await store.create_job(job)
    return job


def test_transient_retries_have_controlled_backoff_and_jitter(
    assignment: Assignment, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        delays: list[float] = []

        async def sleep(delay: float) -> None:
            delays.append(delay)

        analyzer = ControlledAnalyzer(transient_for={"job-00"}, transient_failures=2)
        store = InMemoryJobStore()
        executor = executor_for(store, analyzer, assignment, sleep=sleep)
        service = JobService(
            store, executor, {assignment.assignment_id: assignment}, ("controlled",)
        )
        await service.start()
        try:
            await service.submit(changed(submission_id="job-00"), "student-001")
            result = await service.enqueue("job-00", "controlled", "retry-key")
            await wait_status(store, result.job.job_id, "succeeded")
            assert analyzer.calls == ("job-00", "job-00", "job-00")
            assert delays == pytest.approx([0.15, 0.25])
            attempts = await store.list_attempts(result.job.job_id)
            assert [item.status for item in attempts] == ["failed", "failed", "succeeded"]
            summary = await service.summary()
            assert summary.retry_count == 2
            assert summary.status_counts["succeeded"] == 1
            assert summary.total_duration_ms >= 0
        finally:
            await service.stop()

    with caplog.at_level(logging.INFO, logger="lab_checker.jobs"):
        run(scenario())
    events = [json.loads(record.message) for record in caplog.records]
    required = {
        "correlation_id",
        "job_id",
        "attempt_no",
        "status",
        "duration_ms",
        "error_code",
        "analyzer_version",
    }
    assert events
    assert all(set(event) == required for event in events)
    assert "super-secret-token" not in caplog.text
    assert "return sum" not in caplog.text


def test_transient_retries_are_exhausted(assignment: Assignment) -> None:
    async def scenario() -> None:
        analyzer = ControlledAnalyzer(transient_for={"job-00"}, transient_failures=3)
        store = InMemoryJobStore()
        executor = executor_for(store, analyzer, assignment, max_attempts=2)
        service = JobService(
            store, executor, {assignment.assignment_id: assignment}, ("controlled",)
        )
        await service.start()
        try:
            await service.submit(changed(submission_id="job-00"), "student-001")
            result = await service.enqueue("job-00", "controlled", "exhausted-key")
            await wait_status(store, result.job.job_id, "failed")
            assert len(analyzer.calls) == 2
            exhausted = await store.get_job(result.job.job_id)
            assert exhausted is not None and exhausted.attempt_no == 2
            assert await store.list_reports("job-00") == ()
        finally:
            await service.stop()

    run(scenario())


def test_permanent_error_is_not_retried(assignment: Assignment) -> None:
    async def scenario() -> None:
        analyzer = ControlledAnalyzer(fail_for={"job-00"})
        store = InMemoryJobStore()
        executor = executor_for(store, analyzer, assignment)
        service = JobService(
            store, executor, {assignment.assignment_id: assignment}, ("controlled",)
        )
        await service.start()
        try:
            await service.submit(changed(submission_id="job-00"), "student-001")
            result = await service.enqueue("job-00", "controlled", "permanent-key")
            await wait_status(store, result.job.job_id, "failed")
            assert analyzer.calls == ("job-00",)
            attempts = await store.list_attempts(result.job.job_id)
            assert len(attempts) == 1
            assert attempts[0].error_code == "analysis_error"
        finally:
            await service.stop()

    run(scenario())


def test_crash_after_compute_recovers_running_attempt(assignment: Assignment) -> None:
    async def scenario() -> None:
        store = InMemoryJobStore()
        analyzer = ControlledAnalyzer()
        job = await create_job(store, assignment, "crash-compute")
        executor = executor_for(store, analyzer, assignment, crash_at="after_compute")
        with pytest.raises(SimulatedCrash):
            await executor._execute(job.job_id)
        await executor.stop()
        interrupted = await store.get_job(job.job_id)
        assert interrupted is not None and interrupted.status == "running"
        assert await store.list_reports(job.submission_id) == ()

        recovered_executor = executor_for(store, analyzer, assignment)
        service = JobService(
            store,
            recovered_executor,
            {assignment.assignment_id: assignment},
            ("controlled",),
        )
        await service.start()
        try:
            await wait_status(store, job.job_id, "succeeded")
            restored = await store.get_job(job.job_id)
            assert restored is not None and restored.attempt_no == 2
            attempts = await store.list_attempts(job.job_id)
            assert [item.error_code for item in attempts] == ["interrupted", None]
            assert len(await store.list_reports(job.submission_id)) == 1
            assert len(analyzer.calls) == 2
        finally:
            await service.stop()

    run(scenario())


def test_crash_after_save_does_not_duplicate_canonical_report(assignment: Assignment) -> None:
    async def scenario() -> None:
        store = InMemoryJobStore()
        analyzer = ControlledAnalyzer()
        job = await create_job(store, assignment, "crash-save")
        executor = executor_for(store, analyzer, assignment, crash_at="after_save")
        with pytest.raises(SimulatedCrash):
            await executor._execute(job.job_id)
        await executor.stop()
        saved = await store.get_job(job.job_id)
        assert saved is not None and saved.status == "succeeded"
        before = await store.list_reports(job.submission_id)
        assert len(before) == 1

        recovered_executor = executor_for(store, analyzer, assignment)
        service = JobService(
            store,
            recovered_executor,
            {assignment.assignment_id: assignment},
            ("controlled",),
        )
        await service.start()
        try:
            await asyncio.sleep(0)
            assert await store.list_reports(job.submission_id) == before
            assert len(await store.list_attempts(job.job_id)) == 1
            assert len(analyzer.calls) == 1
        finally:
            await service.stop()

    run(scenario())


def test_startup_recovers_saved_queued_job(assignment: Assignment) -> None:
    async def scenario() -> None:
        store = InMemoryJobStore()
        analyzer = ControlledAnalyzer()
        job = await create_job(store, assignment, "queued-recovery")
        executor = executor_for(store, analyzer, assignment)
        service = JobService(
            store, executor, {assignment.assignment_id: assignment}, ("controlled",)
        )
        await service.start()
        try:
            await wait_status(store, job.job_id, "succeeded")
            assert analyzer.calls == (job.submission_id,)
            restored = await store.get_job(job.job_id)
            assert restored is not None and restored.attempt_no == 1
        finally:
            await service.stop()

    run(scenario())


@pytest.fixture
def auth_path(tmp_path: Path) -> Path:
    path = tmp_path / "auth.json"
    path.write_text("[]", encoding="utf-8")
    return path


def test_liveness_and_readiness_differ_when_database_is_unavailable(
    auth_path: Path,
) -> None:
    store = SQLAlchemyJobStore(
        Database("postgresql+asyncpg://postgres:postgres@127.0.0.1:1/unavailable")
    )
    config = APIConfig(
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1:1/unused",
        assignments_path=DATA / "assignments.json",
        auth_path=auth_path,
    )
    with TestClient(create_app(config, store=store)) as client:
        assert client.get("/health/live").status_code == 200
        readiness = client.get("/health/ready")
        assert readiness.status_code == 503
        assert readiness.json() == {"status": "not_ready"}


def test_store_disconnect_and_lost_commit_ack(assignment: Assignment) -> None:
    class FlakyStore(InMemoryJobStore):
        offline = True

        async def get_job(self, job_id: str) -> AnalysisJob | None:
            if self.offline:
                self.offline = False
                raise ConnectionError
            return await super().get_job(job_id)

        async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None:
            await super().save_success(job_id, report)
            raise ConnectionError

    async def scenario() -> None:
        store = FlakyStore()
        analyzer = ControlledAnalyzer()
        job = await create_job(store, assignment, "lost-ack")
        executor = executor_for(store, analyzer, assignment)
        await asyncio.wait_for(executor._execute(job.job_id), 3)
        await executor.stop()
        assert analyzer.calls == ("lost-ack",)
        assert len(await store.list_reports(job.submission_id)) == 1
        await wait_status(store, job.job_id, "succeeded")

    run(scenario())


def test_timeouts_do_not_queue_hidden_work(assignment: Assignment) -> None:
    async def scenario() -> None:
        store = InMemoryJobStore()
        release = threading.Event()
        analyzer = ControlledAnalyzer(release=release)
        executor = executor_for(store, analyzer, assignment)
        executor.job_timeout = 0.05
        job = await create_job(store, assignment, "blocked")
        try:
            await executor.start()
            await wait_status(store, job.job_id, "timeout")
            assert len(await store.list_attempts(job.job_id)) == 3
            assert len(executor._futures) == 1
            await asyncio.wait_for(executor.stop(), 0.5)
        finally:
            release.set()
        await asyncio.gather(*executor._futures)
        assert analyzer.calls == ("blocked",)
        assert not await store.list_reports(job.submission_id)

    run(scenario())


def test_backoff_preserves_error(assignment: Assignment) -> None:
    async def scenario() -> None:
        store = InMemoryJobStore()
        job = await create_job(store, assignment, "retry")
        entered = asyncio.Event()

        async def pause(delay: float) -> None:
            entered.set()
            await asyncio.Event().wait()

        executor = executor_for(
            store, ControlledAnalyzer(transient_for={"retry"}), assignment, sleep=pause
        )
        service = JobService(
            store, executor, {assignment.assignment_id: assignment}, ("controlled",)
        )
        await service.start()
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert (await service.get_job(job.job_id)).status == "queued"
            await service.cancel(job.job_id)
            attempts = await store.list_attempts(job.job_id)
            assert len(attempts) == 1
            assert attempts[0].status == "failed"
        finally:
            await service.stop()

    run(scenario())
