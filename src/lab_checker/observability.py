"""Структурные события заданий и сводка без содержимого сдач."""

import json
import logging
from dataclasses import asdict, dataclass

from lab_checker.models import JobStatus

JOB_STATUSES: tuple[JobStatus, ...] = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "canceled",
    "timeout",
)


@dataclass(frozen=True, slots=True)
class JobSummary:
    status_counts: dict[str, int]
    total_duration_ms: float
    retry_count: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def log_job_event(
    logger: logging.Logger,
    *,
    correlation_id: str,
    job_id: str,
    attempt_no: int,
    status: JobStatus,
    duration_ms: float,
    error_code: str | None,
    analyzer_version: str,
) -> None:
    """Пишет только технические поля; сообщения исключений и payload сюда не попадают."""
    event = {
        "correlation_id": correlation_id,
        "job_id": job_id,
        "attempt_no": attempt_no,
        "status": status,
        "duration_ms": round(duration_ms, 3),
        "error_code": error_code,
        "analyzer_version": analyzer_version,
    }
    logger.info(json.dumps(event, ensure_ascii=False, allow_nan=False))
