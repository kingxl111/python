import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import DATA, RAW_EXAMPLE, changed
from fastapi.testclient import TestClient

from lab_checker.analysis import AnalyzerRegistry
from lab_checker.http_api import APIConfig, create_app
from lab_checker.persistence import SQLAlchemyJobStore
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.testing import ControlledAnalyzer

STUDENT = {"Authorization": "Bearer test-student-one-token"}
OTHER_STUDENT = {"Authorization": "Bearer test-student-two-token"}
TEACHER = {"Authorization": "Bearer test-teacher-one-token"}
OTHER_TEACHER = {"Authorization": "Bearer test-teacher-two-token"}


@pytest.fixture
def auth_path(tmp_path: Path) -> Path:
    path = tmp_path / "auth.json"
    values = [
        {
            "token": "test-student-one-token",
            "role": "student",
            "subject": "student-001",
            "assignment_ids": [],
        },
        {
            "token": "test-student-two-token",
            "role": "student",
            "subject": "student-002",
            "assignment_ids": [],
        },
        {
            "token": "test-teacher-one-token",
            "role": "teacher",
            "subject": "teacher-001",
            "assignment_ids": ["assignment-01"],
        },
        {
            "token": "test-teacher-two-token",
            "role": "teacher",
            "subject": "teacher-002",
            "assignment_ids": ["assignment-02"],
        },
    ]
    path.write_text(json.dumps(values), encoding="utf-8")
    return path


@pytest.fixture
def client(
    store_factory: Callable[[], SQLAlchemyJobStore], auth_path: Path
) -> Iterator[TestClient]:
    config = APIConfig(
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1/unused",
        assignments_path=DATA / "assignments.json",
        auth_path=auth_path,
        job_timeout=2,
    )
    with TestClient(create_app(config, store=store_factory())) as value:
        yield value


def wait_for_success(client: TestClient, job_id: str) -> dict[str, Any]:
    for _ in range(1000):
        response = client.get(f"/jobs/{job_id}", headers=STUDENT)
        assert response.status_code == 200
        result = cast(dict[str, Any], response.json())
        if result["status"] != "queued" and result["status"] != "running":
            assert result["status"] == "succeeded"
            return result
    raise AssertionError("Задание не завершилось")


def test_http_submission_analysis_idempotency_and_access(
    client: TestClient, store_factory: Callable[[], SQLAlchemyJobStore], auth_path: Path
) -> None:
    assert client.post("/submissions", json=RAW_EXAMPLE).status_code == 401
    created = client.post("/submissions", json=RAW_EXAMPLE, headers=STUDENT)
    assert created.status_code == 201
    assert created.json()["status"] == "accepted"
    duplicate = client.post("/submissions", json=RAW_EXAMPLE, headers=STUDENT)
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "duplicate"
    assert client.post("/submissions", json=RAW_EXAMPLE, headers=OTHER_STUDENT).status_code == 403
    assert client.post("/submissions", json=RAW_EXAMPLE, headers=TEACHER).status_code == 403
    conflict = client.post("/submissions", json=changed(code="pass\n"), headers=STUDENT)
    assert conflict.status_code == 409

    request = {"analyzer_id": "length", "idempotency_key": "http-key"}
    accepted = client.post("/submissions/sub-001/analysis", json=request, headers=STUDENT)
    assert accepted.status_code == 202
    job = accepted.json()
    assert job["status"] in ("queued", "running", "succeeded")
    repeated = client.post("/submissions/sub-001/analysis", json=request, headers=STUDENT)
    assert repeated.status_code == 200
    assert repeated.json()["job_id"] == job["job_id"]
    payload_conflict = client.post(
        "/submissions/sub-001/analysis",
        json={"analyzer_id": "template", "idempotency_key": "http-key"},
        headers=STUDENT,
    )
    assert payload_conflict.status_code == 409
    wait_for_success(client, job["job_id"])

    own_reports = client.get("/submissions/sub-001/reports", headers=STUDENT)
    assert own_reports.status_code == 200
    assert len(own_reports.json()["reports"]) == 1
    assert client.get("/submissions/sub-001/reports", headers=TEACHER).status_code == 200
    assert client.get("/submissions/sub-001/reports", headers=OTHER_STUDENT).status_code == 403
    assert client.get("/submissions/sub-001/reports", headers=OTHER_TEACHER).status_code == 403
    assert client.get("/submissions/missing/reports", headers=STUDENT).status_code == 404
    assert client.get(f"/jobs/{job['job_id']}", headers=OTHER_STUDENT).status_code == 403
    assert client.get(f"/jobs/{job['job_id']}", headers=OTHER_TEACHER).status_code == 403
    assert client.get("/jobs/missing", headers=STUDENT).status_code == 404

    config = APIConfig(
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1/unused",
        assignments_path=DATA / "assignments.json",
        auth_path=auth_path,
    )
    with TestClient(create_app(config, store=store_factory())) as restarted:
        restored = restarted.get("/submissions/sub-001/reports", headers=STUDENT)
        assert restored.status_code == 200
        assert restored.json() == own_reports.json()


def test_cancel_running_job_through_http(
    store_factory: Callable[[], SQLAlchemyJobStore], auth_path: Path
) -> None:
    release = threading.Event()
    started = threading.Event()
    analyzer = ControlledAnalyzer(release=release, notify_at=1, started=started)

    def registry(repository: InMemorySubmissionRepository) -> AnalyzerRegistry:
        result = AnalyzerRegistry()
        result.register("controlled", lambda: analyzer)
        return result

    config = APIConfig(
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1/unused",
        assignments_path=DATA / "assignments.json",
        auth_path=auth_path,
        concurrency_limit=1,
        job_timeout=2,
    )
    app = create_app(
        config,
        store=store_factory(),
        registry_factory=registry,
        analyzers=("controlled",),
    )
    with TestClient(app) as client:
        assert client.post("/submissions", json=RAW_EXAMPLE, headers=STUDENT).status_code == 201
        response = client.post(
            "/submissions/sub-001/analysis",
            json={"analyzer_id": "controlled", "idempotency_key": "cancel-http"},
            headers=STUDENT,
        )
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        assert started.wait(1)
        canceled = client.post(f"/jobs/{job_id}/cancel", headers=STUDENT)
        assert canceled.status_code == 200
        assert canceled.json()["status"] == "canceled"
        release.set()
        restored = client.get(f"/jobs/{job_id}", headers=STUDENT)
        assert restored.json()["status"] == "canceled"
        reports = client.get("/submissions/sub-001/reports", headers=STUDENT)
        assert reports.json() == {"reports": []}


def test_teacher_decisions_history_feedback_and_health(
    client: TestClient, store_factory: Callable[[], SQLAlchemyJobStore], auth_path: Path
) -> None:
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").json() == {"status": "ready"}
    assert client.post("/submissions", json=RAW_EXAMPLE, headers=STUDENT).status_code == 201
    accepted = client.post(
        "/submissions/sub-001/analysis",
        json={"analyzer_id": "length", "idempotency_key": "decision-key"},
        headers=STUDENT,
    )
    assert accepted.status_code == 202
    wait_for_success(client, accepted.json()["job_id"])
    assert client.get("/submissions/sub-001/decisions", headers=STUDENT).json() == {"decisions": []}

    report = client.get("/submissions/sub-001/reports", headers=TEACHER).json()["reports"][0]
    path = f"/reports/{report['report_id']}/decisions"
    violation = {"outcome": "policy_violation", "rationale": "   "}
    assert client.post(path, json=violation, headers=TEACHER).status_code == 422
    assert (
        client.post(
            path, json={"outcome": "no_issue", "rationale": ""}, headers=STUDENT
        ).status_code
        == 403
    )
    assert (
        client.post(
            path, json={"outcome": "no_issue", "rationale": ""}, headers=OTHER_TEACHER
        ).status_code
        == 403
    )
    assert (
        client.post("/reports/missing/decisions", json=violation, headers=TEACHER).status_code
        == 404
    )

    first = client.post(
        path,
        json={"outcome": "needs_clarification", "rationale": "Нужно устное пояснение"},
        headers=TEACHER,
    )
    assert first.status_code == 201
    second = client.post(
        path,
        json={"outcome": "policy_violation", "rationale": "Подтверждено ручным разбором"},
        headers=TEACHER,
    )
    assert second.status_code == 201
    assert second.json()["rationale"] == "Подтверждено ручным разбором"
    assert first.json()["decision_id"] != second.json()["decision_id"]

    feedback = client.get("/submissions/sub-001/decisions", headers=STUDENT)
    assert feedback.status_code == 200
    assert len(feedback.json()["decisions"]) == 2
    assert client.get("/submissions/sub-001/decisions", headers=OTHER_STUDENT).status_code == 403
    assert client.post(path, json=violation, headers=OTHER_STUDENT).status_code == 403
    summary = client.get("/jobs/summary", headers=TEACHER)
    assert summary.status_code == 200
    assert summary.json()["status_counts"]["succeeded"] == 1
    assert client.get("/jobs/summary", headers=STUDENT).status_code == 403

    config = APIConfig(
        database_url="postgresql+asyncpg://unused:unused@127.0.0.1/unused",
        assignments_path=DATA / "assignments.json",
        auth_path=auth_path,
    )
    with TestClient(create_app(config, store=store_factory())) as restarted:
        restored = restarted.get("/submissions/sub-001/decisions", headers=STUDENT)
        assert restored.status_code == 200
        assert restored.json() == feedback.json()


@pytest.mark.parametrize("analyzer", ["similarity", "template"])
def test_isolated_analyzers(client: TestClient, analyzer: str) -> None:
    assert client.post("/submissions", json=RAW_EXAMPLE, headers=STUDENT).status_code == 201
    result = client.post(
        "/submissions/sub-001/analysis",
        json={"analyzer_id": analyzer, "idempotency_key": analyzer},
        headers=STUDENT,
    )
    wait_for_success(client, result.json()["job_id"])
    reports = client.get("/submissions/sub-001/reports", headers=STUDENT).json()["reports"]
    assert len(reports) == 1
    assert reports[0]["analyzer_id"] == analyzer
    assert reports[0]["config_hash"] == result.json()["config_hash"]
