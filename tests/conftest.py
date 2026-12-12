import asyncio
import copy
import json
import os
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from lab_checker.analysis import AnalysisContext
from lab_checker.bootstrap import Application, build_application
from lab_checker.models import Assignment, Submission
from lab_checker.parsing import parse_submission
from lab_checker.persistence import Base, Database, SQLAlchemyJobStore

DATA = Path(__file__).resolve().parent.parent / "data"
PUBLIC_SUBMISSIONS: list[dict[str, Any]] = [
    json.loads(line) for line in (DATA / "submissions.jsonl").read_text("utf-8").splitlines()
]
RAW_EXAMPLE = PUBLIC_SUBMISSIONS[0]


def changed(**updates: Any) -> dict[str, Any]:
    result = copy.deepcopy(RAW_EXAMPLE)
    result.update(updates)
    return result


@pytest.fixture
def submission() -> Submission:
    return parse_submission(copy.deepcopy(RAW_EXAMPLE))


@pytest.fixture
def assignment() -> Assignment:
    return Assignment("assignment-01", "from typing import Iterable\n", ("Наличие функции solve",))


@pytest.fixture
def context(assignment: Assignment) -> AnalysisContext:
    return AnalysisContext(assignment)


@pytest.fixture
def app() -> Application:
    return build_application()


def run_async[T](value: Coroutine[object, object, T]) -> T:
    return asyncio.run(value)


@pytest.fixture
def store_factory() -> Iterator[Callable[[], SQLAlchemyJobStore]]:
    url = os.environ.get(
        "LAB_CHECKER_TEST_DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/lab_checker_test",
    )
    databases: list[Database] = []

    async def reset() -> None:
        database = Database(url)
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                text("TRUNCATE analysis_reports, analysis_jobs, submissions CASCADE")
            )
        await database.close()

    run_async(reset())

    def factory() -> SQLAlchemyJobStore:
        database = Database(url)
        databases.append(database)
        return SQLAlchemyJobStore(database)

    yield factory
    for database in databases:
        run_async(database.close())
