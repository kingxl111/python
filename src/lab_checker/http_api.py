"""FastAPI-интерфейс ЛР 3 и сборка приложения из локальной конфигурации."""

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

from lab_checker.auth import AuthConfig, Principal
from lab_checker.bootstrap import build_registry, load_assignments, similarity_config
from lab_checker.errors import (
    AccessDenied,
    AnalysisFailure,
    ObjectNotFound,
    QueueOverflow,
    SubmissionError,
)
from lab_checker.execution import AnalysisExecutor, RegistryFactory
from lab_checker.job_service import JobService
from lab_checker.job_store import JobStore
from lab_checker.models import Submission
from lab_checker.parsing import NonEmptyStr
from lab_checker.persistence import Database, SQLAlchemyJobStore


@dataclass(frozen=True, slots=True)
class APIConfig:
    database_url: str
    assignments_path: Path
    auth_path: Path
    concurrency_limit: int = 4
    queue_limit: int = 16
    job_timeout: float = 30.0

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
            )
        except KeyError as exc:
            raise RuntimeError(f"Не задана переменная окружения: {exc.args[0]}") from exc
        except ValueError as exc:
            raise RuntimeError(f"Некорректный числовой параметр: {exc}") from exc


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    analyzer_id: NonEmptyStr
    idempotency_key: NonEmptyStr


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
    registry_factory = registry_factory or (
        lambda repository: build_registry(repository, similarity)
    )
    executor = AnalysisExecutor(
        store,
        assignments,
        registry_factory,
        concurrency_limit=config.concurrency_limit,
        queue_limit=config.queue_limit,
        job_timeout=config.job_timeout,
    )
    service = JobService(store, executor, assignments, analyzers)
    bearer = HTTPBearer(auto_error=False)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await service.start()
            yield
        finally:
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

    async def analysis_failure(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)

    app.add_exception_handler(ObjectNotFound, not_found)
    app.add_exception_handler(AccessDenied, forbidden)
    app.add_exception_handler(SubmissionError, submission_error)
    app.add_exception_handler(QueueOverflow, queue_overflow)
    app.add_exception_handler(AnalysisFailure, analysis_failure)
    return app


def run() -> None:
    uvicorn.run(
        "lab_checker.http_api:create_app",
        factory=True,
        host=os.environ.get("LAB_CHECKER_HOST", "127.0.0.1"),
        port=int(os.environ.get("LAB_CHECKER_PORT", "8000")),
    )
