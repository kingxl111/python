"""Одна попытка штатного анализатора в отдельном процессе."""

import asyncio
import sys
from contextlib import suppress
from dataclasses import dataclass

from pydantic import TypeAdapter

from lab_checker.analysis import AnalysisContext, AnalysisService
from lab_checker.bootstrap import build_registry
from lab_checker.errors import AnalysisFailure
from lab_checker.models import AnalysisReport, Submission
from lab_checker.repositories import InMemorySubmissionRepository
from lab_checker.similarity import SimilarityConfig


@dataclass(frozen=True)
class Request:
    submissions: tuple[Submission, ...]
    submission_id: str
    analyzer_id: str
    context: AnalysisContext
    config: SimilarityConfig


_REQUEST = TypeAdapter(Request)
_REPORT = TypeAdapter(AnalysisReport)


async def run_isolated(request: Request) -> AnalysisReport:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "lab_checker.isolated",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await process.communicate(_REQUEST.dump_json(request))
        if process.returncode:
            raise AnalysisFailure("Ошибка процесса анализа", error_code="process_error")
        return _REPORT.validate_json(output)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


def main() -> None:
    request = _REQUEST.validate_json(sys.stdin.buffer.read())
    repository = InMemorySubmissionRepository()
    for submission in request.submissions:
        repository.add(submission)
    registry = build_registry(repository, request.config)
    report = AnalysisService(repository, registry).run(
        request.submission_id, request.analyzer_id, request.context
    )
    sys.stdout.buffer.write(_REPORT.dump_json(report))


if __name__ == "__main__":
    main()
