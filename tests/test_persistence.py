import asyncio
from collections.abc import Callable, Coroutine

import pytest
from conftest import RAW_EXAMPLE, changed
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from lab_checker.analysis import AnalysisContext
from lab_checker.analyzers import LengthAnalyzer
from lab_checker.errors import SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.job_store import utc_now
from lab_checker.models import AnalysisJob, Assignment, Submission
from lab_checker.parsing import parse_submission
from lab_checker.persistence import SQLAlchemyJobStore


def run[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


def job_for(
    submission: Submission, assignment: Assignment, key: str = "persistent-key"
) -> AnalysisJob:
    return AnalysisJob(
        job_id="persistent-job",
        submission_id=submission.submission_id,
        submission_hash=submission_hash(submission),
        analyzer_id="length",
        config_hash=AnalysisContext(assignment).config_hash,
        status="queued",
        attempt_no=1,
        created_at=utc_now(),
        started_at=None,
        finished_at=None,
        idempotency_key=key,
    )


def test_submission_job_and_report_survive_restart(
    store_factory: Callable[[], SQLAlchemyJobStore], assignment: Assignment
) -> None:
    async def scenario() -> None:
        first = store_factory()
        submission = parse_submission(RAW_EXAMPLE)
        assert (await first.save_submission(submission)).status == "accepted"
        assert (await first.save_submission(submission)).status == "duplicate"
        with pytest.raises(SubmissionError) as conflict:
            await first.save_submission(parse_submission(changed(code="pass\n")))
        assert conflict.value.code == "conflict"
        job = job_for(submission, assignment)
        await first.create_job(job)
        await first.change_status(job.job_id, ("queued",), "running")
        report = LengthAnalyzer().analyze(submission, AnalysisContext(assignment))
        await first.save_success(job.job_id, report)
        await first.close()

        second = store_factory()
        restored = await second.get_job(job.job_id)
        assert restored is not None and restored.status == "succeeded"
        reports = await second.list_reports(submission.submission_id)
        assert reports == (report,)
        assert await second.get_submission(submission.submission_id) == submission
        await second.close()

    run(scenario())


def test_report_insert_failure_rolls_back_status(
    store_factory: Callable[[], SQLAlchemyJobStore], assignment: Assignment
) -> None:
    async def scenario() -> None:
        store = store_factory()
        submission = parse_submission(RAW_EXAMPLE)
        await store.save_submission(submission)
        job = job_for(submission, assignment)
        await store.create_job(job)
        await store.change_status(job.job_id, ("queued",), "running")
        report = LengthAnalyzer().analyze(submission, AnalysisContext(assignment))

        def fail_report_insert(
            conn: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            if statement.upper().startswith("INSERT INTO") and "analysis_reports" in statement:
                raise RuntimeError("Смоделированный сбой записи отчёта")

        event.listen(store.database.engine.sync_engine, "before_cursor_execute", fail_report_insert)
        try:
            with pytest.raises(RuntimeError, match="Смоделированный сбой"):
                await store.save_success(job.job_id, report)
        finally:
            event.remove(
                store.database.engine.sync_engine, "before_cursor_execute", fail_report_insert
            )
        restored = await store.get_job(job.job_id)
        assert restored is not None and restored.status == "running"
        assert await store.list_reports(submission.submission_id) == ()
        await store.close()

    run(scenario())


def test_restart_fails_unfinished_job_when_attempts_are_exhausted(
    store_factory: Callable[[], SQLAlchemyJobStore], assignment: Assignment
) -> None:
    async def scenario() -> None:
        store = store_factory()
        submission = parse_submission(RAW_EXAMPLE)
        await store.save_submission(submission)
        job = job_for(submission, assignment)
        await store.create_job(job)
        await store.change_status(job.job_id, ("queued",), "running")
        assert await store.recover_unfinished(max_attempts=1) == ()
        restored = await store.get_job(job.job_id)
        assert restored is not None
        assert restored.status == "failed"
        assert restored.finished_at is not None
        assert "перезапуском" in (restored.error or "")
        attempts = await store.list_attempts(job.job_id)
        assert len(attempts) == 1
        assert attempts[0].error_code == "interrupted"
        await store.close()

    run(scenario())


def test_deferred_constraint_fails_at_commit(
    store_factory: Callable[[], SQLAlchemyJobStore], assignment: Assignment
) -> None:
    async def scenario() -> None:
        store = store_factory()
        submission = parse_submission(RAW_EXAMPLE)
        await store.save_submission(submission)
        job = job_for(submission, assignment)
        await store.create_job(job)
        await store.change_status(job.job_id, ("queued",), "running")
        report = LengthAnalyzer().analyze(submission, AnalysisContext(assignment))
        engine = store.database.engine
        schema = engine.get_execution_options()["schema_translate_map"][None]
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"ALTER TABLE {schema}.analysis_reports ADD CONSTRAINT deferred_check "
                    f"FOREIGN KEY (report_id) REFERENCES {schema}.analysis_jobs(job_id) "
                    "DEFERRABLE INITIALLY DEFERRED"
                )
            )
        with pytest.raises(IntegrityError, match="deferred_check"):
            await store.save_success(job.job_id, report)
        restored = await store.get_job(job.job_id)
        assert restored is not None and restored.status == "running"
        assert not await store.list_reports(job.submission_id)
        assert (await store.list_attempts(job.job_id))[0].finished_at is None
        await store.close()

    run(scenario())
