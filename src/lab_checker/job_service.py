"""Сервисный слой сохранения сдач, постановки, опроса и отмены заданий."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from lab_checker.errors import AccessDenied, AnalysisFailure, ObjectNotFound, SubmissionError
from lab_checker.execution import AnalysisExecutor
from lab_checker.hashing import submission_hash
from lab_checker.job_store import JobStore, utc_now
from lab_checker.models import (
    AnalysisJob,
    AnalysisReport,
    Assignment,
    DecisionOutcome,
    Submission,
    TeacherDecision,
)
from lab_checker.observability import JobSummary
from lab_checker.parsing import validate_submission_input
from lab_checker.services import Acceptance


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    job: AnalysisJob
    created: bool


class JobService:
    def __init__(
        self,
        store: JobStore,
        executor: AnalysisExecutor,
        assignments: dict[str, Assignment],
        analyzers: Sequence[str],
    ) -> None:
        self.store = store
        self.executor = executor
        self.assignments = assignments
        self.analyzers = frozenset(analyzers)

    async def start(self) -> None:
        await self.executor.start()

    async def stop(self) -> None:
        try:
            await self.executor.stop()
        finally:
            await self.store.close()

    async def submit(self, raw: object, student_id: str) -> Acceptance:
        submission = validate_submission_input(raw).to_domain()
        if submission.student_id != student_id:
            raise AccessDenied("Нельзя отправить сдачу другого студента")
        return await self.store.save_submission(submission)

    async def require_submission(self, submission_id: str) -> Submission:
        submission = await self.store.get_submission(submission_id)
        if submission is None:
            raise ObjectNotFound("Сдача не найдена")
        return submission

    async def require_job(self, job_id: str) -> AnalysisJob:
        job = await self.store.get_job(job_id)
        if job is None:
            raise ObjectNotFound("Задание не найдено")
        return job

    async def enqueue(
        self, submission_id: str, analyzer_id: str, idempotency_key: str
    ) -> EnqueueResult:
        submission = await self.require_submission(submission_id)
        assignment = self.assignments.get(submission.assignment_id)
        if assignment is None:
            raise AnalysisFailure("Задание для сдачи не описано")
        digest = submission_hash(submission)
        config_hash = self.executor.context_for(assignment, analyzer_id).config_hash
        previous = await self.store.find_job(idempotency_key)
        if previous is not None:
            return EnqueueResult(
                self._check_repeat(previous, digest, analyzer_id, config_hash), False
            )
        if analyzer_id not in self.analyzers:
            raise AnalysisFailure(f"Неизвестный анализатор: {analyzer_id}")
        job = AnalysisJob(
            job_id=str(uuid.uuid4()),
            submission_id=submission_id,
            submission_hash=digest,
            analyzer_id=analyzer_id,
            config_hash=config_hash,
            status="queued",
            attempt_no=1,
            created_at=utc_now(),
            started_at=None,
            finished_at=None,
            idempotency_key=idempotency_key,
        )
        async with self.executor.admission():
            saved, created = await self.store.create_job(job)
            if not created:
                return EnqueueResult(
                    self._check_repeat(saved, digest, analyzer_id, config_hash), False
                )
            self.executor.put_nowait(job.job_id)
        return EnqueueResult(job, True)

    @staticmethod
    def _check_repeat(
        job: AnalysisJob, digest: str, analyzer_id: str, config_hash: str
    ) -> AnalysisJob:
        if (
            job.submission_hash != digest
            or job.analyzer_id != analyzer_id
            or job.config_hash != config_hash
        ):
            raise SubmissionError(
                "conflict", "idempotency_key", "Ключ уже использован для другой нагрузки"
            )
        return job

    async def get_job(self, job_id: str) -> AnalysisJob:
        return await self.require_job(job_id)

    async def cancel(self, job_id: str) -> AnalysisJob:
        job = await self.require_job(job_id)
        if job.status not in ("queued", "running"):
            return job
        changed = await self.store.change_status(
            job_id, ("queued", "running"), "canceled", "Задание отменено пользователем"
        )
        if changed is None:
            return await self.require_job(job_id)
        self.executor.cancel_running(job_id)
        return changed

    async def reports(self, submission_id: str) -> tuple[AnalysisReport, ...]:
        await self.require_submission(submission_id)
        return await self.store.list_reports(submission_id)

    async def require_report(self, report_id: str) -> AnalysisReport:
        report = await self.store.get_report(report_id)
        if report is None:
            raise ObjectNotFound("Отчёт не найден")
        return report

    async def decide(
        self,
        report_id: str,
        teacher_id: str,
        outcome: DecisionOutcome,
        rationale: str,
    ) -> TeacherDecision:
        await self.require_report(report_id)
        if outcome == "policy_violation" and not rationale.strip():
            raise SubmissionError(
                "schema_error", "rationale", "Для policy_violation требуется обоснование"
            )
        decision = TeacherDecision(
            decision_id=str(uuid.uuid4()),
            report_id=report_id,
            teacher_id=teacher_id,
            outcome=outcome,
            rationale=rationale,
            created_at=utc_now(),
        )
        await self.store.save_decision(decision)
        return decision

    async def decisions(self, submission_id: str) -> tuple[TeacherDecision, ...]:
        await self.require_submission(submission_id)
        return await self.store.list_decisions(submission_id)

    async def summary(self) -> JobSummary:
        return await self.store.summary()
