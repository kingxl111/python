"""Контракт состояния заданий и его in-memory реализация."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal, Protocol

from lab_checker.errors import ObjectNotFound, SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.models import (
    AnalysisAttempt,
    AnalysisJob,
    AnalysisReport,
    JobStatus,
    Submission,
    TeacherDecision,
)
from lab_checker.observability import JOB_STATUSES, JobSummary
from lab_checker.services import Acceptance

TERMINAL_STATUSES: tuple[JobStatus, ...] = ("succeeded", "failed", "canceled", "timeout")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _duration_ms(started_at: str, finished_at: str) -> float:
    started = datetime.fromisoformat(started_at)
    finished = datetime.fromisoformat(finished_at)
    return max(0.0, (finished - started).total_seconds() * 1000)


def check_report(job: AnalysisJob, report: AnalysisReport) -> None:
    if (
        report.submission_id != job.submission_id
        or report.submission_hash != job.submission_hash
        or report.analyzer_id != job.analyzer_id
        or report.config_hash != job.config_hash
    ):
        raise ValueError("Отчёт не соответствует заданию")


class JobStore(Protocol):
    async def save_submission(self, submission: Submission) -> Acceptance: ...

    async def get_submission(self, submission_id: str) -> Submission | None: ...

    async def list_submissions(self) -> tuple[Submission, ...]: ...

    async def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]: ...

    async def get_job(self, job_id: str) -> AnalysisJob | None: ...

    async def find_job(self, idempotency_key: str) -> AnalysisJob | None: ...

    async def change_status(
        self,
        job_id: str,
        expected: tuple[JobStatus, ...],
        status: JobStatus,
        error: str | None = None,
        *,
        error_code: str | None = None,
    ) -> AnalysisJob | None: ...

    async def retry_or_fail(
        self,
        job_id: str,
        error: str,
        error_code: str,
        max_attempts: int,
        final_status: Literal["failed", "timeout"],
    ) -> AnalysisJob | None: ...

    async def recover_unfinished(self, max_attempts: int) -> tuple[str, ...]: ...

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None: ...

    async def get_report(self, report_id: str) -> AnalysisReport | None: ...

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]: ...

    async def list_attempts(self, job_id: str) -> tuple[AnalysisAttempt, ...]: ...

    async def save_decision(self, decision: TeacherDecision) -> None: ...

    async def list_decisions(self, submission_id: str) -> tuple[TeacherDecision, ...]: ...

    async def summary(self) -> JobSummary: ...

    async def ping(self) -> bool: ...

    async def close(self) -> None: ...


class InMemoryJobStore:
    """Хранилище для проверки исполнителя без внешних сервисов."""

    def __init__(self) -> None:
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._idempotency: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._attempts: dict[tuple[str, int], AnalysisAttempt] = {}
        self._decisions: dict[str, TeacherDecision] = {}
        self._lock = asyncio.Lock()

    async def save_submission(self, submission: Submission) -> Acceptance:
        digest = submission_hash(submission)
        async with self._lock:
            previous = self._submissions.get(submission.submission_id)
            if previous is not None:
                if submission_hash(previous) != digest:
                    raise SubmissionError(
                        "conflict",
                        "submission_id",
                        "Для новой версии требуется новый submission_id",
                    )
                return Acceptance("duplicate", submission.submission_id, digest)
            self._submissions[submission.submission_id] = submission
            return Acceptance("accepted", submission.submission_id, digest)

    async def get_submission(self, submission_id: str) -> Submission | None:
        async with self._lock:
            return self._submissions.get(submission_id)

    async def list_submissions(self) -> tuple[Submission, ...]:
        async with self._lock:
            return tuple(self._submissions[key] for key in sorted(self._submissions))

    async def create_job(self, job: AnalysisJob) -> tuple[AnalysisJob, bool]:
        async with self._lock:
            previous_id = self._idempotency.get(job.idempotency_key)
            if previous_id is not None:
                return self._jobs[previous_id], False
            self._jobs[job.job_id] = job
            self._idempotency[job.idempotency_key] = job.job_id
            return job, True

    async def get_job(self, job_id: str) -> AnalysisJob | None:
        async with self._lock:
            return self._jobs.get(job_id)

    async def find_job(self, idempotency_key: str) -> AnalysisJob | None:
        async with self._lock:
            job_id = self._idempotency.get(idempotency_key)
            return self._jobs.get(job_id) if job_id is not None else None

    def _finish_attempt(
        self,
        job: AnalysisJob,
        status: JobStatus,
        finished_at: str,
        error_code: str | None,
    ) -> None:
        key = (job.job_id, job.attempt_no)
        attempt = self._attempts.get(key)
        if attempt is None or attempt.finished_at is not None:
            return
        self._attempts[key] = replace(
            attempt,
            status=status,
            finished_at=finished_at,
            duration_ms=_duration_ms(attempt.started_at, finished_at),
            error_code=error_code,
        )

    async def change_status(
        self,
        job_id: str,
        expected: tuple[JobStatus, ...],
        status: JobStatus,
        error: str | None = None,
        *,
        error_code: str | None = None,
    ) -> AnalysisJob | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in expected:
                return None
            now = utc_now()
            if status == "running":
                self._attempts[(job_id, job.attempt_no)] = AnalysisAttempt(
                    job_id, job.attempt_no, "running", now, None, None, None
                )
            if status in TERMINAL_STATUSES:
                self._finish_attempt(job, status, now, error_code)
            changed = replace(
                job,
                status=status,
                started_at=now if status == "running" else job.started_at,
                finished_at=now if status in TERMINAL_STATUSES else job.finished_at,
                error=error,
            )
            self._jobs[job_id] = changed
            return changed

    def _retry_or_fail(
        self,
        job: AnalysisJob,
        error: str,
        error_code: str,
        max_attempts: int,
        final_status: Literal["failed", "timeout"],
    ) -> AnalysisJob:
        now = utc_now()
        self._finish_attempt(job, final_status, now, error_code)
        if job.attempt_no < max_attempts:
            changed = replace(
                job,
                status="queued",
                attempt_no=job.attempt_no + 1,
                started_at=None,
                finished_at=None,
                error=error,
            )
        else:
            changed = replace(job, status=final_status, finished_at=now, error=error)
        self._jobs[job.job_id] = changed
        return changed

    async def retry_or_fail(
        self,
        job_id: str,
        error: str,
        error_code: str,
        max_attempts: int,
        final_status: Literal["failed", "timeout"],
    ) -> AnalysisJob | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return None
            return self._retry_or_fail(job, error, error_code, max_attempts, final_status)

    async def recover_unfinished(self, max_attempts: int) -> tuple[str, ...]:
        async with self._lock:
            recovered: list[str] = []
            for job_id, job in tuple(self._jobs.items()):
                if job.status == "queued":
                    recovered.append(job_id)
                elif job.status == "running":
                    changed = self._retry_or_fail(
                        job,
                        "Попытка прервана перезапуском исполнителя",
                        "interrupted",
                        max_attempts,
                        "failed",
                    )
                    if changed.status == "queued":
                        recovered.append(job_id)
            return tuple(sorted(recovered))

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status == "succeeded":
                if self._reports.get(job_id) == report:
                    return job
                raise ValueError("Для задания уже сохранён другой канонический отчёт")
            if job.status != "running":
                return None
            check_report(job, report)
            self._reports[job_id] = report
            now = utc_now()
            self._finish_attempt(job, "succeeded", now, None)
            changed = replace(job, status="succeeded", finished_at=now, error=None)
            self._jobs[job_id] = changed
            return changed

    async def get_report(self, report_id: str) -> AnalysisReport | None:
        async with self._lock:
            return next(
                (report for report in self._reports.values() if report.report_id == report_id),
                None,
            )

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]:
        async with self._lock:
            values = (
                report for report in self._reports.values() if report.submission_id == submission_id
            )
            return tuple(sorted(values, key=lambda item: (item.created_at, item.report_id)))

    async def list_attempts(self, job_id: str) -> tuple[AnalysisAttempt, ...]:
        async with self._lock:
            values = (item for item in self._attempts.values() if item.job_id == job_id)
            return tuple(sorted(values, key=lambda item: item.attempt_no))

    async def save_decision(self, decision: TeacherDecision) -> None:
        async with self._lock:
            if not any(report.report_id == decision.report_id for report in self._reports.values()):
                raise ObjectNotFound("Отчёт для решения не найден")
            if decision.decision_id in self._decisions:
                raise ValueError("Решение с таким идентификатором уже сохранено")
            self._decisions[decision.decision_id] = decision

    async def list_decisions(self, submission_id: str) -> tuple[TeacherDecision, ...]:
        async with self._lock:
            report_ids = {
                report.report_id
                for report in self._reports.values()
                if report.submission_id == submission_id
            }
            values = (
                decision
                for decision in self._decisions.values()
                if decision.report_id in report_ids
            )
            return tuple(sorted(values, key=lambda item: (item.created_at, item.decision_id)))

    async def summary(self) -> JobSummary:
        async with self._lock:
            counts: dict[str, int] = {status: 0 for status in JOB_STATUSES}
            for job in self._jobs.values():
                counts[job.status] += 1
            duration = sum(
                attempt.duration_ms or 0.0
                for attempt in self._attempts.values()
                if attempt.finished_at is not None
            )
            retries = sum(max(0, job.attempt_no - 1) for job in self._jobs.values())
            return JobSummary(counts, duration, retries)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None
