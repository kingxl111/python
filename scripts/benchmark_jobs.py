"""Замер исполнителя ЛР 3 и выбор потоков для синхронного анализа.

Запуск: python scripts/benchmark_jobs.py --repeats 3 --jobs 20 --seed 42
"""

import argparse
import asyncio
import json
import platform
import random
import statistics
import sys
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

from lab_checker.analysis import AnalyzerRegistry
from lab_checker.bootstrap import load_assignments
from lab_checker.execution import AnalysisExecutor
from lab_checker.job_service import JobService
from lab_checker.job_store import InMemoryJobStore
from lab_checker.models import JobStatus
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.testing import ControlledAnalyzer

ROOT = Path(__file__).resolve().parent.parent


def records(count: int, seed: int) -> list[dict[str, object]]:
    rng = random.Random(seed)
    result: list[dict[str, object]] = []
    for index in range(count):
        body = "\n".join(f"    value_{i} = {rng.randint(0, 999)}" for i in range(20))
        result.append(
            {
                "schema_version": 1,
                "submission_id": f"benchmark-{index:03d}",
                "student_id": "student-001",
                "assignment_id": "assignment-01",
                "submitted_at": "2026-09-01T10:00:00+03:00",
                "text": "Синтетическая нагрузочная сдача ЛР 3.",
                "code": f"def solve(values):\n{body}\n    return sum(values)\n",
                "template_id": None,
                "ai_declaration": {
                    "used": False,
                    "tool": None,
                    "purpose": None,
                    "verified_by_student": True,
                },
            }
        )
    return result


async def service_run(
    values: list[dict[str, object]], concurrency: int, delay: float
) -> tuple[float, int]:
    store = InMemoryJobStore()
    analyzer = ControlledAnalyzer(delay=delay)

    def registry(repository: InMemorySubmissionRepository) -> AnalyzerRegistry:
        result = AnalyzerRegistry()
        result.register(analyzer.analyzer_id, lambda: analyzer)
        return result

    assignment = load_assignments(ROOT / "data" / "assignments.json")["assignment-01"]
    executor = AnalysisExecutor(
        store,
        {assignment.assignment_id: assignment},
        registry,
        concurrency_limit=concurrency,
        queue_limit=len(values),
    )
    service = JobService(store, executor, {assignment.assignment_id: assignment}, ("controlled",))
    await service.start()
    try:
        for value in values:
            await service.submit(value, "student-001")
        started = time.perf_counter()
        jobs = [
            await service.enqueue(f"benchmark-{index:03d}", "controlled", f"key-{index}")
            for index in range(len(values))
        ]
        statuses: list[JobStatus] = []
        async with asyncio.timeout(30):
            while len(statuses) < len(jobs):
                statuses = []
                for item in jobs:
                    job = await store.get_job(item.job.job_id)
                    assert job is not None
                    statuses.append(job.status)
                if any(status in ("queued", "running") for status in statuses):
                    statuses = []
                    await asyncio.sleep(0)
        elapsed = time.perf_counter() - started
        errors = sum(status != "succeeded" for status in statuses)
        return elapsed, errors
    finally:
        await service.stop()


def summary(runs: list[tuple[float, int]], count: int) -> dict[str, object]:
    durations = [item[0] for item in runs]
    return {
        "wall_seconds_runs": durations,
        "wall_seconds_median": statistics.median(durations),
        "throughput_jobs_per_second_runs": [count / item[0] for item in runs],
        "throughput_jobs_per_second_median": statistics.median(count / item[0] for item in runs),
        "errors_runs": [item[1] for item in runs],
    }


def cpu_work(source: str, rounds: int) -> int:
    total = 0
    for _ in range(rounds):
        for char in source:
            total = (total * 33 + ord(char)) % 1_000_000_007
    return total


def cpu_run(sources: list[str], rounds: int, workers: int, mode: str) -> float:
    started = time.perf_counter()
    if mode == "sequential":
        for source in sources:
            cpu_work(source, rounds)
    else:
        pool_type: Callable[[int], ThreadPoolExecutor | ProcessPoolExecutor]
        pool_type = ThreadPoolExecutor if mode == "threads" else ProcessPoolExecutor
        with pool_type(workers) as pool:
            list(pool.map(cpu_work, sources, [rounds] * len(sources)))
    return time.perf_counter() - started


def cpu_summary(runs: list[float]) -> dict[str, object]:
    return {"wall_seconds_runs": runs, "wall_seconds_median": statistics.median(runs)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--delay", type=float, default=0.005)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--cpu-rounds", type=int, default=200)
    parser.add_argument("--output", type=Path, default=ROOT / "reports" / "lab-3-benchmark.json")
    args = parser.parse_args()
    if args.repeats < 3 or args.jobs < 1 or args.concurrency < 1:
        parser.error("repeats >= 3, jobs >= 1, concurrency >= 1")
    values = records(args.jobs, args.seed)
    sequential = [asyncio.run(service_run(values, 1, args.delay)) for _ in range(args.repeats)]
    threaded = [
        asyncio.run(service_run(values, args.concurrency, args.delay)) for _ in range(args.repeats)
    ]
    sources = [str(value["code"]) for value in values]
    cpu = {
        mode: [
            cpu_run(sources, args.cpu_rounds, args.concurrency, mode) for _ in range(args.repeats)
        ]
        for mode in ("sequential", "threads", "processes")
    }
    sequential_summary = summary(sequential, args.jobs)
    threads_summary = summary(threaded, args.jobs)
    report = {
        "trajectory": "Backend",
        "level": "основной",
        "environment": {"python": sys.version, "platform": platform.platform()},
        "parameters": {
            "seed": args.seed,
            "repeats": args.repeats,
            "jobs": args.jobs,
            "delay_seconds": args.delay,
            "concurrency_limit": args.concurrency,
            "cpu_rounds": args.cpu_rounds,
        },
        "load_model": (
            "Одинаковые синтетические сдачи; исполнитель с задержкой I/O; "
            "время включает постановку и ожидание всех результатов"
        ),
        "service": {"sequential": sequential_summary, "threads": threads_summary},
        "cpu_comparison": {mode: cpu_summary(runs) for mode, runs in cpu.items()},
    }
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(f"Отчёт: {args.output}")
    print(f"Последовательно: {sequential_summary}")
    print(f"Потоки: {threads_summary}")


if __name__ == "__main__":
    main()
