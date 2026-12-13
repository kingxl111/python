"""FastAPI-интерфейс, health-checks и сборка приложения ЛР 4."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from lab_checker.auth import AuthConfig, Principal
from lab_checker.bootstrap import build_registry, load_assignments, similarity_config
from lab_checker.errors import (
    AccessDenied,
    AnalysisFailure,
    ObjectNotFound,
    QueueOverflow,
    ServiceUnavailable,
    SubmissionError,
)
from lab_checker.execution import STORE_ERRORS, AnalysisExecutor, RegistryFactory
from lab_checker.job_service import JobService
from lab_checker.job_store import JobStore
from lab_checker.models import DecisionOutcome, Submission
from lab_checker.parsing import NonEmptyStr
from lab_checker.persistence import Database, SQLAlchemyJobStore
from lab_checker.retry import RetryPolicy


@dataclass(frozen=True, slots=True)
class APIConfig:
    database_url: str
    assignments_path: Path
    auth_path: Path
    concurrency_limit: int = 4
    queue_limit: int = 16
    job_timeout: float = 30.0
    max_attempts: int = 3
    retry_backoff: float = 0.1
    retry_jitter: float = 0.1

    @classmethod
    def from_env(cls) -> "APIConfig":
        try:
            return cls(
                database_url=os.environ["LAB_CHECKER_DATABASE_URL"],
                assignments_path=Path(
                    os.environ.get("LAB_CHECKER_ASSIGNMENTS_PATH", "data/assignments.json")
                ),
                auth_path=Path(os.environ["LAB_CHECKER_AUTH_CONFIG"]),
                concurrency_limit=int(os.environ.get("LAB_CHECKER_CONCURRENCY_LIMIT", "4")),
                queue_limit=int(os.environ.get("LAB_CHECKER_QUEUE_LIMIT", "16")),
                job_timeout=float(os.environ.get("LAB_CHECKER_JOB_TIMEOUT", "30")),
                max_attempts=int(os.environ.get("LAB_CHECKER_MAX_ATTEMPTS", "3")),
                retry_backoff=float(os.environ.get("LAB_CHECKER_RETRY_BACKOFF", "0.1")),
                retry_jitter=float(os.environ.get("LAB_CHECKER_RETRY_JITTER", "0.1")),
            )
        except KeyError as exc:
            raise RuntimeError(f"Не задана переменная окружения: {exc.args[0]}") from exc
        except ValueError as exc:
            raise RuntimeError(f"Некорректный числовой параметр: {exc}") from exc


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    analyzer_id: NonEmptyStr
    idempotency_key: NonEmptyStr


class DecisionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    outcome: DecisionOutcome
    rationale: str


def create_app(
    config: APIConfig | None = None,
    *,
    store: JobStore | None = None,
    registry_factory: RegistryFactory | None = None,
    analyzers: Sequence[str] = ("length", "template", "similarity"),
) -> FastAPI:
    config = config if config is not None else APIConfig.from_env()
    assignments = load_assignments(config.assignments_path)
    auth = AuthConfig.from_file(config.auth_path)
    store = store if store is not None else SQLAlchemyJobStore(Database(config.database_url))
    similarity = similarity_config(assignments)
    isolated_config = similarity if registry_factory is None else None
    registry_factory = registry_factory or (
        lambda repository: build_registry(repository, similarity)
    )
    executor = AnalysisExecutor(
        store,
        assignments,
        registry_factory,
        isolated_config=isolated_config,
        concurrency_limit=config.concurrency_limit,
        queue_limit=config.queue_limit,
        job_timeout=config.job_timeout,
        retry_policy=RetryPolicy(
            max_attempts=config.max_attempts,
            backoff=config.retry_backoff,
            jitter=config.retry_jitter,
        ),
    )
    service = JobService(store, executor, assignments, analyzers)
    bearer = HTTPBearer(auto_error=False)
    logger = logging.getLogger("lab_checker.jobs")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.ready = False
        first_attempt = asyncio.Event()

        async def start_when_available() -> None:
            while True:
                try:
                    await service.start()
                except STORE_ERRORS:
                    logger.warning('{"status":"not_ready","error_code":"startup_retry"}')
                    first_attempt.set()
                    await asyncio.sleep(1)
                except Exception:
                    logger.error('{"status":"not_ready","error_code":"startup_failed"}')
                    first_attempt.set()
                    return
                else:
                    app.state.ready = True
                    first_attempt.set()
                    return

        startup = asyncio.create_task(start_when_available())
        try:
            await first_attempt.wait()
            yield
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
            app.state.ready = False
            await service.stop()

    app = FastAPI(title="lab-checker", lifespan=lifespan)
    app.state.job_service = service

    async def principal(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
    ) -> Principal:
        if credentials is None or credentials.scheme != "Bearer":
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Требуется Bearer-токен")
        result = auth.authenticate(credentials.credentials)
        if result is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Недействительный токен")
        return result

    async def authorized_submission(submission_id: str, user: Principal) -> Submission:
        submission = await service.require_submission(submission_id)
        if not user.can_read(submission):
            raise AccessDenied("Нет доступа к этой сдаче")
        return submission

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> JSONResponse:
        is_ready = bool(app.state.ready) and executor.accepting
        if is_ready:
            try:
                is_ready = await store.ping()
            except Exception:
                is_ready = False
        return JSONResponse(
            {"status": "ready" if is_ready else "not_ready"},
            status_code=status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @app.post("/submissions", status_code=status.HTTP_201_CREATED)
    async def post_submission(
        response: Response,
        payload: Annotated[dict[str, object], Body()],
        user: Annotated[Principal, Depends(principal)],
    ) -> dict[str, object]:
        if user.role != "student":
            raise AccessDenied("Только студент может отправлять сдачу")
        acceptance = await service.submit(payload, user.subject)
        if acceptance.status == "duplicate":
            response.status_code = status.HTTP_200_OK
        return asdict(acceptance)

    @app.post("/submissions/{submission_id}/analysis")
    async def post_analysis(
        submission_id: str,
        payload: AnalysisRequest,
        user: Annotated[Principal, Depends(principal)],
    ) -> JSONResponse:
        await authorized_submission(submission_id, user)
        result = await service.enqueue(submission_id, payload.analyzer_id, payload.idempotency_key)
        return JSONResponse(
            asdict(result.job),
            status_code=status.HTTP_202_ACCEPTED if result.created else status.HTTP_200_OK,
        )

    @app.get("/jobs/summary")
    async def job_summary(user: Annotated[Principal, Depends(principal)]) -> dict[str, object]:
        if user.role != "teacher":
            raise AccessDenied("Сводка доступна преподавателю")
        return (await service.summary()).to_dict()

    @app.get("/jobs/{job_id}")
    async def get_job(
        job_id: str, user: Annotated[Principal, Depends(principal)]
    ) -> dict[str, object]:
        job = await service.require_job(job_id)
        await authorized_submission(job.submission_id, user)
        return asdict(job)

    @app.get("/submissions/{submission_id}/reports")
    async def get_reports(
        submission_id: str, user: Annotated[Principal, Depends(principal)]
    ) -> dict[str, object]:
        await authorized_submission(submission_id, user)
        reports = await service.reports(submission_id)
        return {"reports": [asdict(report) for report in reports]}

    @app.post("/reports/{report_id}/decisions", status_code=status.HTTP_201_CREATED)
    async def post_decision(
        report_id: str,
        payload: DecisionRequest,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict[str, object]:
        if user.role != "teacher":
            raise AccessDenied("Только преподаватель может сохранять решение")
        report = await service.require_report(report_id)
        await authorized_submission(report.submission_id, user)
        decision = await service.decide(report_id, user.subject, payload.outcome, payload.rationale)
        return asdict(decision)

    @app.get("/submissions/{submission_id}/decisions")
    async def get_decisions(
        submission_id: str, user: Annotated[Principal, Depends(principal)]
    ) -> dict[str, object]:
        await authorized_submission(submission_id, user)
        decisions = await service.decisions(submission_id)
        return {"decisions": [asdict(decision) for decision in decisions]}

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(
        job_id: str, user: Annotated[Principal, Depends(principal)]
    ) -> dict[str, object]:
        job = await service.require_job(job_id)
        await authorized_submission(job.submission_id, user)
        return asdict(await service.cancel(job_id))

    async def not_found(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=status.HTTP_404_NOT_FOUND)

    async def forbidden(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=status.HTTP_403_FORBIDDEN)

    async def submission_error(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, SubmissionError)
        codes = {
            "invalid_json": 400,
            "schema_error": 422,
            "unsupported_version": 422,
            "conflict": 409,
        }
        return JSONResponse({"error": exc.to_dict()}, status_code=codes[exc.code])

    async def queue_overflow(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "queue_full", "message": str(exc)}},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    async def service_unavailable(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "service_unavailable", "message": str(exc)}},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    async def database_unavailable(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "code": "database_unavailable",
                    "message": "База данных временно недоступна",
                }
            },
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    async def analysis_failure(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)

    app.add_exception_handler(ObjectNotFound, not_found)
    app.add_exception_handler(AccessDenied, forbidden)
    app.add_exception_handler(SubmissionError, submission_error)
    app.add_exception_handler(QueueOverflow, queue_overflow)
    app.add_exception_handler(ServiceUnavailable, service_unavailable)
    app.add_exception_handler(SQLAlchemyError, database_unavailable)
    app.add_exception_handler(OSError, database_unavailable)
    app.add_exception_handler(AnalysisFailure, analysis_failure)
    return app


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(
        "lab_checker.http_api:create_app",
        factory=True,
        host=os.environ.get("LAB_CHECKER_HOST", "127.0.0.1"),
        port=int(os.environ.get("LAB_CHECKER_PORT", "8000")),
    )
