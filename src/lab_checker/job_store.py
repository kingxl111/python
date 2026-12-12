"""Контракт состояния заданий и его in-memory реализация."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

from lab_checker.errors import SubmissionError
from lab_checker.hashing import submission_hash
from lab_checker.models import AnalysisJob, AnalysisReport, JobStatus, Submission
from lab_checker.services import Acceptance

TERMINAL_STATUSES: tuple[JobStatus, ...] = ("succeeded", "failed", "canceled", "timeout")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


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
    ) -> AnalysisJob | None: ...

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None: ...

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]: ...

    async def fail_unfinished(self) -> int: ...

    async def close(self) -> None: ...


class InMemoryJobStore:
    """Хранилище для проверки исполнителя без внешних сервисов."""

    def __init__(self) -> None:
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._idempotency: dict[str, str] = {}
        self._reports: dict[str, AnalysisReport] = {}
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

    async def change_status(
        self,
        job_id: str,
        expected: tuple[JobStatus, ...],
        status: JobStatus,
        error: str | None = None,
    ) -> AnalysisJob | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in expected:
                return None
            now = utc_now()
            changed = replace(
                job,
                status=status,
                started_at=now if status == "running" else job.started_at,
                finished_at=now if status in TERMINAL_STATUSES else job.finished_at,
                error=error,
            )
            self._jobs[job_id] = changed
            return changed

    async def save_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return None
            check_report(job, report)
            self._reports[job_id] = report
            changed = replace(job, status="succeeded", finished_at=utc_now(), error=None)
            self._jobs[job_id] = changed
            return changed

    async def list_reports(self, submission_id: str) -> tuple[AnalysisReport, ...]:
        async with self._lock:
            values = (
                report for report in self._reports.values() if report.submission_id == submission_id
            )
            return tuple(sorted(values, key=lambda item: (item.created_at, item.report_id)))

    async def fail_unfinished(self) -> int:
        async with self._lock:
            changed = 0
            for job_id, job in tuple(self._jobs.items()):
                if job.status not in ("queued", "running"):
                    continue
                self._jobs[job_id] = replace(
                    job,
                    status="failed",
                    finished_at=utc_now(),
                    error="Задание прервано перезапуском исполнителя",
                )
                changed += 1
            return changed

    async def close(self) -> None:
        return None
