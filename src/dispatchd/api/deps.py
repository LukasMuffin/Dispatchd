"""FastAPI dependencies: database connections and the calling tenant."""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from dispatchd.api.models import Tenant
from dispatchd.api.store import get_tenant
from dispatchd.core.db import Pool


async def get_connection(request: Request) -> AsyncIterator[AsyncConnection[TupleRow]]:
    """A pooled connection for one request. Commits on success, rolls back on error."""
    pool: Pool = request.app.state.pool
    async with pool.connection() as conn:
        yield conn


# scope="function": FastAPI runs the code after `yield` (the commit) when the route
# function returns, before the response is sent. With the default scope it would run
# after the response, so a client could see 201/202 before the data is committed.
Connection = Annotated[AsyncConnection[TupleRow], Depends(get_connection, scope="function")]


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


async def current_tenant(
    conn: Connection,
    x_tenant_id: Annotated[str | None, Header()] = None,
) -> Tenant:
    """Resolve the calling tenant from the X-Tenant-ID header (ADR-004).

    This is the one place milestone 3 changes: it will check an API key instead.
    Every failure is a 401, which is what clients will also get from a bad API key.
    """
    if x_tenant_id is None:
        raise _unauthorized("Missing X-Tenant-ID header")
    try:
        tenant_id = uuid.UUID(x_tenant_id)
    except ValueError:
        raise _unauthorized("X-Tenant-ID must be a UUID") from None
    tenant = await get_tenant(conn, tenant_id)
    if tenant is None:
        raise _unauthorized("Unknown tenant")
    return tenant


CurrentTenant = Annotated[Tenant, Depends(current_tenant)]
