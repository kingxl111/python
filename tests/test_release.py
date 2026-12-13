import asyncio
import importlib.metadata
import json
import math
import sys
from collections.abc import Coroutine
from typing import Any

import pytest
from conftest import DATA, changed

import lab_checker
from lab_checker.analysis import AnalysisContext, AnalyzerRegistry
from lab_checker.bootstrap import similarity_config
from lab_checker.execution import AnalysisExecutor
from lab_checker.hashing import submission_hash
from lab_checker.isolated import Request, run_isolated
from lab_checker.job_store import InMemoryJobStore, utc_now
from lab_checker.models import AnalysisJob, Assignment
from lab_checker.parsing import parse_submission
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.retry import RetryPolicy
from lab_checker.testing import ControlledAnalyzer


def run[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


def executor_for(
    store: InMemoryJobStore,
    analyzer: ControlledAnalyzer,
    assignment: Assignment,
    *,
    job_timeout: float = 5.0,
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
        job_timeout=job_timeout,
    )


def test_package_version_matches_distribution() -> None:
    assert lab_checker.__version__ == importlib.metadata.version("lab-checker") == "1.0.0"


def test_executor_rejects_non_finite_timeout(assignment: Assignment) -> None:
    with pytest.raises(ValueError, match="конечным"):
        executor_for(InMemoryJobStore(), ControlledAnalyzer(), assignment, job_timeout=math.nan)


def test_stopped_executor_cannot_be_restarted(assignment: Assignment) -> None:
    async def scenario() -> None:
        executor = executor_for(InMemoryJobStore(), ControlledAnalyzer(), assignment)
        await executor.stop()
        with pytest.raises(RuntimeError, match="повторно"):
            await executor.start()

    run(scenario())


def test_unexpected_worker_failure_disables_readiness(assignment: Assignment) -> None:
    class UnavailableJobStore(InMemoryJobStore):
        async def get_job(self, job_id: str) -> AnalysisJob | None:
            raise RuntimeError("Зависимость недоступна")

    async def scenario() -> None:
        store = UnavailableJobStore()
        submission = parse_submission(changed())
        await store.save_submission(submission)
        job = AnalysisJob(
            job_id="worker-failure-job",
            submission_id=submission.submission_id,
            submission_hash=submission_hash(submission),
            analyzer_id="controlled",
            config_hash=AnalysisContext(assignment).config_hash,
            status="queued",
            attempt_no=1,
            created_at=utc_now(),
            started_at=None,
            finished_at=None,
            idempotency_key="worker-failure-key",
        )
        await store.create_job(job)
        executor = executor_for(store, ControlledAnalyzer(), assignment)
        await executor.start()
        async with asyncio.timeout(1):
            while executor.accepting:
                await asyncio.sleep(0)
        await executor.stop()

    run(scenario())


def test_retry_policy_rejects_invalid_random_source() -> None:
    with pytest.raises(ValueError, match="Генератор"):
        RetryPolicy().delay(1, lambda: math.nan)
    with pytest.raises(ValueError, match="Генератор"):
        RetryPolicy().delay(1, lambda: 1.5)


def test_release_threshold_matches_tuning() -> None:
    result = json.loads((DATA.parent / "reports/lab-2-experiment.json").read_text())
    assert similarity_config({}).threshold == result["quality"]["threshold_selected_on_tuning"]


def test_retry_delay_is_bounded() -> None:
    assert RetryPolicy().delay(10000) == 60.0


def test_cancel_reaps_isolated_process(
    assignment: Assignment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        children: list[asyncio.subprocess.Process] = []
        spawn = asyncio.create_subprocess_exec

        async def stalled(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await spawn(sys.executable, "-c", "import time; time.sleep(60)", **kwargs)
            children.append(process)
            started.set()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled)
        submission = parse_submission(changed())
        request = Request(
            (submission,),
            submission.submission_id,
            "length",
            AnalysisContext(assignment),
            similarity_config({}),
        )
        task = asyncio.create_task(run_isolated(request))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert children[0].returncode is not None

    run(scenario())
