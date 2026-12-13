"""Измерение стоимости ограниченных повторов ЛР 4.

Запуск: python scripts/benchmark_reliability.py --repeats 3 --jobs 20 --seed 42
"""

import argparse
import asyncio
import json
import platform
import random
import statistics
import sys
import time
from pathlib import Path

from benchmark_jobs import records

from lab_checker.analysis import AnalyzerRegistry
from lab_checker.bootstrap import load_assignments
from lab_checker.execution import AnalysisExecutor
from lab_checker.job_service import JobService
from lab_checker.job_store import InMemoryJobStore
from lab_checker.models import JobStatus
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.retry import RetryPolicy
from lab_checker.testing import ControlledAnalyzer

ROOT = Path(__file__).resolve().parent.parent


async def measure(
    values: list[dict[str, object]],
    *,
    transient: bool,
    max_attempts: int,
    concurrency: int,
    backoff: float,
    jitter: float,
    seed: int,
) -> dict[str, float | int]:
    store = InMemoryJobStore()
    analyzer = ControlledAnalyzer(
        transient_for={str(value["submission_id"]) for value in values} if transient else (),
        transient_failures=1,
    )

    def registry(repository: InMemorySubmissionRepository) -> AnalyzerRegistry:
        result = AnalyzerRegistry()
        result.register(analyzer.analyzer_id, lambda: analyzer)
        return result

    assignment = load_assignments(ROOT / "data" / "assignments.json")["assignment-01"]
    rng = random.Random(seed)
    executor = AnalysisExecutor(
        store,
        {assignment.assignment_id: assignment},
        registry,
        concurrency_limit=concurrency,
        queue_limit=len(values),
        retry_policy=RetryPolicy(max_attempts=max_attempts, backoff=backoff, jitter=jitter),
        random_source=rng.random,
    )
    service = JobService(store, executor, {assignment.assignment_id: assignment}, ("controlled",))
    await service.start()
    try:
        for value in values:
            await service.submit(value, "student-001")
        started = time.perf_counter()
        jobs = [
            await service.enqueue(
                str(value["submission_id"]), "controlled", f"key-{value['submission_id']}"
            )
            for value in values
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
        summary = await service.summary()
        return {
            "wall_seconds": elapsed,
            "throughput_jobs_per_second": len(values) / elapsed,
            "errors": sum(status != "succeeded" for status in statuses),
            "retries": summary.retry_count,
        }
    finally:
        await service.stop()


def summarize(runs: list[dict[str, float | int]]) -> dict[str, object]:
    durations = [float(item["wall_seconds"]) for item in runs]
    throughput = [float(item["throughput_jobs_per_second"]) for item in runs]
    return {
        "wall_seconds_median": statistics.median(durations),
        "wall_seconds_runs": durations,
        "throughput_jobs_per_second_median": statistics.median(throughput),
        "throughput_jobs_per_second_runs": throughput,
        "errors_runs": [item["errors"] for item in runs],
        "retries_runs": [item["retries"] for item in runs],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--backoff", type=float, default=0.001)
    parser.add_argument("--jitter", type=float, default=0.001)
    parser.add_argument("--output", type=Path, default=ROOT / "reports" / "lab-4-benchmark.json")
    args = parser.parse_args()
    if args.repeats < 3 or args.jobs < 1 or args.concurrency < 1:
        parser.error("repeats >= 3, jobs >= 1, concurrency >= 1")
    values = records(args.jobs, args.seed)
    baseline = [
        asyncio.run(
            measure(
                values,
                transient=False,
                max_attempts=1,
                concurrency=args.concurrency,
                backoff=args.backoff,
                jitter=args.jitter,
                seed=args.seed + repeat,
            )
        )
        for repeat in range(args.repeats)
    ]
    retries = [
        asyncio.run(
            measure(
                values,
                transient=True,
                max_attempts=2,
                concurrency=args.concurrency,
                backoff=args.backoff,
                jitter=args.jitter,
                seed=args.seed + repeat,
            )
        )
        for repeat in range(args.repeats)
    ]
    baseline_summary = summarize(baseline)
    retries_summary = summarize(retries)
    report = {
        "trajectory": "Backend",
        "level": "основной",
        "environment": {"python": sys.version, "platform": platform.platform()},
        "parameters": {
            "seed": args.seed,
            "repeats": args.repeats,
            "jobs": args.jobs,
            "concurrency_limit": args.concurrency,
            "backoff_seconds": args.backoff,
            "jitter_seconds": args.jitter,
        },
        "load_model": (
            "Синтетические сдачи ЛР 3; в retry-режиме каждая первая попытка получает "
            "управляемую transient-ошибку, вторая успешно завершается"
        ),
        "results": {
            "without_retries": baseline_summary,
            "one_retry_per_job": retries_summary,
        },
    }
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(f"Отчёт: {args.output}")
    print(f"Без повторов: {baseline_summary}")
    print(f"Один повтор на job: {retries_summary}")


if __name__ == "__main__":
    main()
