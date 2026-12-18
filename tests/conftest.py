import os
import uuid
from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from dispatchd.api.app import create_app
from dispatchd.core.config import Settings
from dispatchd.core.migrate import migrate

# A Postgres server the tests may create and drop databases on. Each test that needs
# a database gets a fresh, uniquely named one and drops it afterwards.
TEST_SERVER_URL = os.environ.get(
    "DISPATCHD_TEST_DATABASE_URL",
    "postgresql://dispatchd:dispatchd@localhost:5432/postgres",
)


async def _admin_connection() -> psycopg.AsyncConnection[tuple[object, ...]]:
    try:
        return await psycopg.AsyncConnection.connect(TEST_SERVER_URL, autocommit=True)
    except psycopg.OperationalError as exc:
        raise RuntimeError(
            f"Tests need a Postgres server at {TEST_SERVER_URL}. Start one with "
            "`docker compose up -d postgres`, or point DISPATCHD_TEST_DATABASE_URL at one."
        ) from exc


@pytest.fixture
async def empty_database() -> AsyncIterator[str]:
    """Create an empty database for one test and yield its connection string."""
    name = f"dispatchd_test_{uuid.uuid4().hex[:12]}"
    async with await _admin_connection() as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(TEST_SERVER_URL, dbname=name)
    finally:
        async with await _admin_connection() as admin:
            await admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
async def migrated_database(empty_database: str) -> str:
    """A fresh database with every packaged migration applied."""
    await migrate(empty_database)
    return empty_database


@pytest.fixture
def app(migrated_database: str) -> FastAPI:
    return create_app(Settings(database_url=migrated_database))


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client for the API, with its lifespan (and connection pool) running."""
    with TestClient(app) as client:
        yield client
