"""PostgreSQL-хранение сдач, заданий и отчётов через SQLAlchemy."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Literal, cast

from pydantic import TypeAdapter
from sqlalchemy import ForeignKey, String, Text, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from lab_checker.errors import SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.job_store import TERMINAL_STATUSES, check_report, utc_now
from lab_checker.models import AnalysisJob, AnalysisReport, JobStatus, Submission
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


class AnalysisReportRow(Base):
    __tablename__ = "analysis_reports"

    report_id: Mapped[str] = mapped_column(String, primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("analysis_jobs.job_id"), unique=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.submission_id"), index=True)
    created_at: Mapped[str] = mapped_column(String, index=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class Database:
    def __init__(self, url: str) -> None:
        self.engine: AsyncEngine = create_async_engine(url, pool_pre_ping=True)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as session:
            try:
                yield session
                await session.commit()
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

    async def change_status(
        self,
        job_id: str,
        expected: tuple[JobStatus, ...],
        status: JobStatus,
        error: str | None = None,
    ) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id, with_for_update=True)
            if row is None or row.status not in expected:
                return None
            now = utc_now()
            row.status = status
            row.started_at = now if status == "running" else row.started_at
            row.finished_at = now if status in TERMINAL_STATUSES else row.finished_at
            row.error = error
            return _job(row)

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None:
        async with self.database.transaction() as session:
            row = await session.get(AnalysisJobRow, job_id, with_for_update=True)
            if row is None or row.status != "running":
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
            row.status = "succeeded"
            row.finished_at = utc_now()
            row.error = None
            return _job(row)

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(AnalysisReportRow)
                .where(AnalysisReportRow.submission_id == submission_id)
                .order_by(AnalysisReportRow.created_at, AnalysisReportRow.report_id)
            )
            return tuple(_REPORT.validate_python(row.payload) for row in rows)

    async def fail_unfinished(self) -> int:
        async with self.database.transaction() as session:
            rows = await session.scalars(
                select(AnalysisJobRow)
                .where(AnalysisJobRow.status.in_(("queued", "running")))
                .with_for_update()
            )
            values = tuple(rows)
            for row in values:
                row.status = "failed"
                row.finished_at = utc_now()
                row.error = "Задание прервано перезапуском исполнителя"
            return len(values)

    async def close(self) -> None:
        await self.database.close()
