"""Сквозной учебный сценарий против запущенного HTTP API."""

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

BASE_URL = os.environ.get("LAB_CHECKER_API_URL", "http://127.0.0.1:8000")


def call(
    method: str,
    path: str,
    token: str,
    payload: dict[str, object] | None = None,
    expected: tuple[int, ...] = (200,),
) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        BASE_URL + path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status = response.status
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path}: HTTP {exc.code}: {detail}") from exc
    if status not in expected:
        raise RuntimeError(f"{method} {path}: неожиданный HTTP {status}")
    if not isinstance(result, dict):
        raise RuntimeError(f"{method} {path}: ожидался JSON-объект")
    return result


def main() -> None:
    student_token = os.environ["LAB_CHECKER_STUDENT_TOKEN"]
    teacher_token = os.environ["LAB_CHECKER_TEACHER_TOKEN"]
    submission = {
        "schema_version": 1,
        "submission_id": "demo-sub-001",
        "student_id": "student-001",
        "assignment_id": "assignment-01",
        "submitted_at": "2026-12-12T12:00:00+03:00",
        "text": "Синтетическая сдача для демонстрации ЛР 4.",
        "code": "def solve(values):\n    return sum(values)\n",
        "template_id": None,
        "ai_declaration": {
            "used": True,
            "tool": "Учебный ИИ-ассистент",
            "purpose": "Черновое объяснение решения",
            "verified_by_student": True,
        },
    }
    accepted = call("POST", "/submissions", student_token, submission, expected=(200, 201))
    created = call(
        "POST",
        "/submissions/demo-sub-001/analysis",
        student_token,
        {"analyzer_id": "length", "idempotency_key": "demo-length-v1"},
        expected=(200, 202),
    )
    job_id = str(created["job_id"])
    for _ in range(600):
        job = call("GET", f"/jobs/{job_id}", student_token)
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    if job["status"] != "succeeded":
        raise RuntimeError(f"Анализ завершился статусом {job['status']}")

    teacher_reports = call("GET", "/submissions/demo-sub-001/reports", teacher_token)["reports"]
    if len(teacher_reports) != 1:
        raise RuntimeError("Ожидался один канонический отчёт")
    report_id = teacher_reports[0]["report_id"]
    decision = call(
        "POST",
        f"/reports/{report_id}/decisions",
        teacher_token,
        {
            "outcome": "needs_clarification",
            "rationale": "Преподавателю нужно устное пояснение выбранного решения.",
        },
        expected=(201,),
    )
    student_reports = call("GET", "/submissions/demo-sub-001/reports", student_token)
    feedback = call("GET", "/submissions/demo-sub-001/decisions", student_token)
    print(
        json.dumps(
            {
                "submission": accepted["status"],
                "job_id": job_id,
                "job_status": job["status"],
                "report_id": report_id,
                "decision": decision["outcome"],
                "student_reports": len(student_reports["reports"]),
                "student_decisions": len(feedback["decisions"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
