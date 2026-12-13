import asyncio
import copy
import json
import os
import uuid
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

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
    name = make_url(url).database or ""
    if not name.endswith("_test") or url == os.environ.get("LAB_CHECKER_DATABASE_URL"):
        raise ValueError("Нужна отдельная тестовая БД с суффиксом _test")
    schema = "test_" + uuid.uuid4().hex
    databases: list[Database] = []

    async def prepare() -> None:
        database = Database(url, schema=schema)
        try:
            async with database.engine.begin() as connection:
                await connection.execute(CreateSchema(schema))
                await connection.run_sync(Base.metadata.create_all)
        finally:
            await database.close()

    async def cleanup() -> None:
        database = Database(url)
        try:
            async with database.engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
        finally:
            await database.close()

    run_async(prepare())

    def factory() -> SQLAlchemyJobStore:
        database = Database(url, schema=schema)
        databases.append(database)
        return SQLAlchemyJobStore(database)

    try:
        yield factory
    finally:
        for database in databases:
            run_async(database.close())
        run_async(cleanup())
