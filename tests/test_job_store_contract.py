import asyncio
from collections.abc import Callable, Coroutine, Iterator

import pytest
from conftest import RAW_EXAMPLE, changed

from lab_checker.analysis import AnalysisContext
from lab_checker.analyzers import LengthAnalyzer
from lab_checker.errors import ObjectNotFound, SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.job_store import InMemoryJobStore, JobStore, utc_now
from lab_checker.models import AnalysisJob, Assignment, DecisionOutcome, TeacherDecision
from lab_checker.parsing import parse_submission
from lab_checker.persistence import SQLAlchemyJobStore


def run[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


@pytest.fixture(params=("memory", "postgresql"))
def job_store(
    request: pytest.FixtureRequest, store_factory: Callable[[], SQLAlchemyJobStore]
) -> Iterator[JobStore]:
    store: JobStore = InMemoryJobStore() if request.param == "memory" else store_factory()
    yield store


def test_job_store_contract(job_store: JobStore, assignment: Assignment) -> None:
    async def scenario() -> None:
        submission = parse_submission(RAW_EXAMPLE)
        accepted = await job_store.save_submission(submission)
        duplicate = await job_store.save_submission(submission)
        assert accepted.status == "accepted"
        assert duplicate.status == "duplicate"
        with pytest.raises(SubmissionError) as conflict:
            await job_store.save_submission(parse_submission(changed(code="pass\n")))
        assert conflict.value.code == "conflict"
        assert await job_store.get_submission(submission.submission_id) == submission

        context = AnalysisContext(assignment)
        job = AnalysisJob(
            job_id="contract-job",
            submission_id=submission.submission_id,
            submission_hash=submission_hash(submission),
            analyzer_id="length",
            config_hash=context.config_hash,
            status="queued",
            attempt_no=1,
            created_at=utc_now(),
            started_at=None,
            finished_at=None,
            idempotency_key="contract-key",
        )
        created, first = await job_store.create_job(job)
        assert first
        repeated, second = await job_store.create_job(job)
        assert not second
        assert repeated == created
        assert await job_store.find_job("contract-key") == created
        running = await job_store.change_status(job.job_id, ("queued",), "running")
        assert running is not None and running.started_at is not None
        report = LengthAnalyzer().analyze(submission, context)
        succeeded = await job_store.save_success(job.job_id, report)
        assert succeeded is not None and succeeded.status == "succeeded"
        assert succeeded.finished_at is not None
        assert await job_store.list_reports(submission.submission_id) == (report,)
        assert await job_store.save_success(job.job_id, report) == succeeded
        assert await job_store.get_report(report.report_id) == report
        assert len(await job_store.list_reports(submission.submission_id)) == 1
        attempts = await job_store.list_attempts(job.job_id)
        assert len(attempts) == 1 and attempts[0].status == "succeeded"
        with pytest.raises(ObjectNotFound):
            await job_store.save_decision(
                TeacherDecision(
                    decision_id="orphan-decision",
                    report_id="missing-report",
                    teacher_id="teacher-001",
                    outcome="no_issue",
                    rationale="",
                    created_at=utc_now(),
                )
            )
        outcomes: tuple[DecisionOutcome, ...] = ("needs_clarification", "no_issue")
        for number, outcome in enumerate(outcomes, 1):
            await job_store.save_decision(
                TeacherDecision(
                    decision_id=f"decision-{number}",
                    report_id=report.report_id,
                    teacher_id="teacher-001",
                    outcome=outcome,
                    rationale="Пояснение преподавателя",
                    created_at=utc_now(),
                )
            )
        assert len(await job_store.list_decisions(submission.submission_id)) == 2
        summary = await job_store.summary()
        assert summary.status_counts["succeeded"] == 1
        assert summary.retry_count == 0
        assert await job_store.ping()
        assert await job_store.change_status(job.job_id, ("running",), "canceled") is None
        await job_store.close()

    run(scenario())
