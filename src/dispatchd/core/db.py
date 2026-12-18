"""Database connection pool shared by the API and the worker (ADR-002)."""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

type Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]


def create_pool(
    conninfo: str,
    max_size: int,
    *,
    idle_in_transaction_timeout_seconds: float | None = None,
) -> Pool:
    """Create a pool without opening it. Call `await pool.open()` from inside the event loop.

    `idle_in_transaction_timeout_seconds` sets Postgres's
    `idle_in_transaction_session_timeout` on every connection in the pool.
    """
    kwargs: dict[str, Any] = {}
    if idle_in_transaction_timeout_seconds is not None:
        milliseconds = int(idle_in_transaction_timeout_seconds * 1000)
        kwargs["options"] = f"-c idle_in_transaction_session_timeout={milliseconds}"
    return AsyncConnectionPool(conninfo, min_size=1, max_size=max_size, kwargs=kwargs, open=False)
