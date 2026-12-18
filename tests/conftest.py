import os
import uuid
from collections.abc import AsyncIterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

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
