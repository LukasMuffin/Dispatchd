"""Database connection pool shared by the API and the worker (ADR-002)."""

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

type Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]


def create_pool(conninfo: str, max_size: int) -> Pool:
    """Create a pool without opening it. Call `await pool.open()` from inside the event loop."""
    return AsyncConnectionPool(conninfo, min_size=1, max_size=max_size, open=False)
