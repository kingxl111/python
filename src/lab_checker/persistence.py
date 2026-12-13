"""PostgreSQL-хранение сдач, заданий, попыток, отчётов и решений."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Literal, cast

from pydantic import TypeAdapter
from sqlalchemy import ForeignKey, String, Text, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from lab_checker.errors import ObjectNotFound, SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.job_store import TERMINAL_STATUSES, _duration_ms, check_report, utc_now
from lab_checker.models import (
    AnalysisAttempt,
    AnalysisJob,
    AnalysisReport,
    DecisionOutcome,
    JobStatus,
    Submission,
    TeacherDecision,
)
from lab_checker.observability import JOB_STATUSES, JobSummary
from lab_checker.parsing import parse_submission
from lab_checker.services import Acceptance

_REPORT = TypeAdapter(AnalysisReport)


class Base(DeclarativeBase):
    pass


class SubmissionRow(Base):
    __tablename__ = "submissions"

    submission_id: Mapped[str] = mapped_column(String, primary_key=True)
    student_id: Mapped[str] = mapped_column(String, index=True)
    assignment_id: Mapped[str] = mapped_column(String, index=True)
    submission_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class AnalysisJobRow(Base):
    __tablename__ = "analysis_jobs"

    job_id: Mapped[str] = mapped_column(String, primary_key=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.submission_id"), index=True)
    submission_hash: Mapped[str] = mapped_column(String(64))
    analyzer_id: Mapped[str] = mapped_column(String)
    config_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), index=True)
    attempt_no: Mapped[int] = mapped_column()
    created_at: Mapped[str] = mapped_column(String)
    started_at: Mapped[str | None] = mapped_column(String, nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String, unique=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AnalysisAttemptRow(Base):
    __tablename__ = "analysis_attempts"

    job_id: Mapped[str] = mapped_column(ForeignKey("analysis_jobs.job_id"), primary_key=True)
    attempt_no: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[str] = mapped_column(String)
    finished_at: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)


class AnalysisReportRow(Base):
    __tablename__ = "analysis_reports"

    report_id: Mapped[str] = mapped_column(String, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("analysis_jobs.job_id"), unique=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.submission_id"), index=True)
    created_at: Mapped[str] = mapped_column(String, index=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class TeacherDecisionRow(Base):
    __tablename__ = "teacher_decisions"

    decision_id: Mapped[str] = mapped_column(String, primary_key=True)
    report_id: Mapped[str] = mapped_column(ForeignKey("analysis_reports.report_id"), index=True)
    teacher_id: Mapped[str] = mapped_column(String, index=True)
    outcome: Mapped[str] = mapped_column(String(32))
    rationale: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String, index=True)


class Database:
    def __init__(self, url: str, *, schema: str | None = None) -> None:
        self.engine: AsyncEngine = create_async_engine(url, pool_pre_ping=True)
        if schema is not None:
            self.engine = self.engine.execution_options(schema_translate_map={None: schema})
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as session:
            try:
                yield session
                await session.commit()
            except DBAPIError as exc:
                await session.rollback()
                state = getattr(exc.orig, "sqlstate", "") or ""
                if (
                    exc.connection_invalidated
                    or state.startswith("08")
                    or state
                    in (
                        "40001",
                        "40P01",
                        "57P01",
                        "57P02",
                        "57P03",
                    )
                ):
                    raise ConnectionError("Временная ошибка PostgreSQL") from exc
                raise
            except BaseException:
                await session.rollback()
                raise

    async def close(self) -> None:
        await self.engine.dispose()


def _job(row: AnalysisJobRow) -> AnalysisJob:
    return AnalysisJob(
        job_id=row.job_id,
        submission_id=row.submission_id,
        submission_hash=row.submission_hash,
        analyzer_id=row.analyzer_id,
        config_hash=row.config_hash,
        status=cast(JobStatus, row.status),
        attempt_no=row.attempt_no,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        idempotency_key=row.idempotency_key,
        error=row.error,
    )


def _attempt(row: AnalysisAttemptRow) -> AnalysisAttempt:
    return AnalysisAttempt(
        job_id=row.job_id,
        attempt_no=row.attempt_no,
        status=cast(JobStatus, row.status),
        started_at=row.started_at,
        finished_at=row.finished_at,
        duration_ms=row.duration_ms,
        error_code=row.error_code,
    )


def _decision(row: TeacherDecisionRow) -> TeacherDecision:
    return TeacherDecision(
        decision_id=row.decision_id,
        report_id=row.report_id,
        teacher_id=row.teacher_id,
        outcome=cast(DecisionOutcome, row.outcome),
        rationale=row.rationale,
        created_at=row.created_at,
    )


class SQLAlchemyJobStore:
    """Каждая операция получает отдельную AsyncSession и транзакцию."""

    def __init__(self, database: Database) -> None:
        self.database = database

    async def save_submission(self, submission: Submission) -> Acceptance:
        digest = submission_hash(submission)
        payload = asdict(submission)
        async with self.database.transaction() as session:
            statement = (
                insert(SubmissionRow)
                .values(
                    submission_id=submission.submission_id,
                    student_id=submission.student_id,
                    assignment_id=submission.assignment_id,
                    submission_hash=digest,
                    payload=payload,
                )
                .on_conflict_do_nothing(index_elements=[SubmissionRow.submission_id])
            )
            result = cast(CursorResult[Any], await session.execute(statement))
            row = await session.get(SubmissionRow, submission.submission_id)
            assert row is not None
            if row.submission_hash != digest:
                raise SubmissionError(
                    "conflict", "submission_id", "Для новой версии требуется новый submission_id"
                )
            status: Literal["accepted", "duplicate"] = (
                "accepted" if result.rowcount == 1 else "duplicate"
            )
            return Acceptance(status, submission.submission_id, digest)

    async def get_submission(self, submission_id: str) -> Submission | None:
        async with self.database.transaction() as session:
            row = await session.get(SubmissionRow, submission_id)
            return parse_submission(row.payload) if row is not None else None

    async def list_submissions(self) -> tuple[Submission, ...]:
        async with self.database.transaction() as session:
            result = await session.scalars(
                select(SubmissionRow).order_by(SubmissionRow.submission_id)
            )
            return tuple(parse_submission(row.payload) for row in result)

    async def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]:
        async with self.database.transaction() as session:
            statement = (
                insert(AnalysisJobRow)
                .values(**asdict(job))
                .on_conflict_do_nothing(index_elements=[AnalysisJobRow.idempotency_key])
            )
            result = cast(CursorResult[Any], await session.execute(statement))
            row = await session.scalar(
                select(AnalysisJobRow).where(AnalysisJobRow.idempotency_key == job.idempotency_key)
            )
            assert row is not None
            return _job(row), result.rowcount == 1

    async def get_job(self, job_id: str) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id)
            return _job(row) if row is not None else None

    async def find_job(self, idempotency_key: str) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.scalar(
                select(AnalysisJobRow).where(AnalysisJobRow.idempotency_key == idempotency_key)
            )
            return _job(row) if row is not None else None

    @staticmethod
    async def _finish_attempt(
        session: AsyncSession,
        job: AnalysisJobRow,
        status: JobStatus,
        finished_at: str,
        error_code: str | None,
    ) -> None:
        attempt = await session.get(AnalysisAttemptRow, (job.job_id, job.attempt_no))
        if attempt is None or attempt.finished_at is not None:
            return
        attempt.status = status
        attempt.finished_at = finished_at
        attempt.duration_ms = _duration_ms(attempt.started_at, finished_at)
        attempt.error_code = error_code

    async def change_status(
        self,
        job_id: str,
        expected: tuple[JobStatus, ...],
        status: JobStatus,
        error: str | None = None,
        *,
        error_code: str | None = None,
    ) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id, with_for_update=True)
            if row is None or row.status not in expected:
                return None
            now = utc_now()
            if status == "running":
                session.add(
                    AnalysisAttemptRow(
                        job_id=job_id,
                        attempt_no=row.attempt_no,
                        status="running",
                        started_at=now,
                        finished_at=None,
                        duration_ms=None,
                        error_code=None,
                    )
                )
            if status in TERMINAL_STATUSES:
                await self._finish_attempt(session, row, status, now, error_code)
            row.status = status
            row.started_at = now if status == "running" else row.started_at
            row.finished_at = now if status in TERMINAL_STATUSES else row.finished_at
            row.error = error
            return _job(row)

    @staticmethod
    def _retry_or_fail(
        job: AnalysisJobRow,
        error: str,
        max_attempts: int,
        final_status: Literal["failed", "timeout"],
        now: str,
    ) -> None:
        if job.attempt_no < max_attempts:
            job.status = "queued"
            job.attempt_no += 1
            job.started_at = None
            job.finished_at = None
        else:
            job.status = final_status
            job.finished_at = now
        job.error = error

    async def retry_or_fail(
        self,
        job_id: str,
        error: str,
        error_code: str,
        max_attempts: int,
        final_status: Literal["failed", "timeout"],
    ) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id, with_for_update=True)
            if row is None or row.status != "running":
                return None
            now = utc_now()
            await self._finish_attempt(session, row, final_status, now, error_code)
            self._retry_or_fail(row, error, max_attempts, final_status, now)
            return _job(row)

    async def recover_unfinished(self, max_attempts: int) -> tuple[str, ...]:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(AnalysisJobRow)
                .where(AnalysisJobRow.status.in_(("queued", "running")))
                .with_for_update()
            )
            recovered: list[str] = []
            for row in rows:
                if row.status == "queued":
                    recovered.append(row.job_id)
                    continue
                now = utc_now()
                await self._finish_attempt(session, row, "failed", now, "interrupted")
                self._retry_or_fail(
                    row,
                    "Попытка прервана перезапуском исполнителя",
                    max_attempts,
                    "failed",
                    now,
                )
                if row.status == "queued":
                    recovered.append(row.job_id)
            return tuple(sorted(recovered))

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id, with_for_update=True)
            if row is None:
                return None
            if row.status == "succeeded":
                existing = await session.scalar(
                    select(AnalysisReportRow).where(AnalysisReportRow.job_id == job_id)
                )
                if existing is not None and _REPORT.validate_python(existing.payload) == report:
                    return _job(row)
                raise ValueError("Для задания уже сохранён другой канонический отчёт")
            if row.status != "running":
                return None
            job = _job(row)
            check_report(job, report)
            session.add(
                AnalysisReportRow(
                    report_id=report.report_id,
                    job_id=job_id,
                    submission_id=report.submission_id,
                    created_at=report.created_at,
                    payload=asdict(report),
                )
            )
            now = utc_now()
            await self._finish_attempt(session, row, "succeeded", now, None)
            row.status = "succeeded"
            row.finished_at = now
            row.error = None
            return _job(row)

    async def get_report(self, report_id: str) -> AnalysisReport | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisReportRow, report_id)
            return _REPORT.validate_python(row.payload) if row is not None else None

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(AnalysisReportRow)
                .where(AnalysisReportRow.submission_id == submission_id)
                .order_by(AnalysisReportRow.created_at, AnalysisReportRow.report_id)
            )
            return tuple(_REPORT.validate_python(row.payload) for row in rows)

    async def list_attempts(self, job_id: str) -> tuple[AnalysisAttempt, ...]:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(AnalysisAttemptRow)
                .where(AnalysisAttemptRow.job_id == job_id)
                .order_by(AnalysisAttemptRow.attempt_no)
            )
            return tuple(_attempt(row) for row in rows)

    async def save_decision(self, decision: TeacherDecision) -> None:
        async with self.database.transaction() as session:
            if await session.get(AnalysisReportRow, decision.report_id) is None:
                raise ObjectNotFound("Отчёт для решения не найден")
            session.add(
                TeacherDecisionRow(
                    decision_id=decision.decision_id,
                    report_id=decision.report_id,
                    teacher_id=decision.teacher_id,
                    outcome=decision.outcome,
                    rationale=decision.rationale,
                    created_at=decision.created_at,
                )
            )

    async def list_decisions(self, submission_id: str) -> tuple[TeacherDecision, ...]:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(TeacherDecisionRow)
                .join(AnalysisReportRow)
                .where(AnalysisReportRow.submission_id == submission_id)
                .order_by(TeacherDecisionRow.created_at, TeacherDecisionRow.decision_id)
            )
            return tuple(_decision(row) for row in rows)

    async def summary(self) -> JobSummary:
        async with self.database.transaction() as session:
            jobs = (await session.scalars(select(AnalysisJobRow))).all()
            attempts = (await session.scalars(select(AnalysisAttemptRow))).all()
            counts: dict[str, int] = {status: 0 for status in JOB_STATUSES}
            for job in jobs:
                counts[cast(JobStatus, job.status)] += 1
            duration = sum(
                attempt.duration_ms or 0.0
                for attempt in attempts
                if attempt.finished_at is not None
            )
            retries = sum(max(0, job.attempt_no - 1) for job in jobs)
            return JobSummary(counts, duration, retries)

    async def ping(self) -> bool:
        async with self.database.transaction() as session:
            await session.execute(select(1))
        return True

    async def close(self) -> None:
        await self.database.close()
