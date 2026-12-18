"""SQL used by the API. Hand-written queries on psycopg 3 (ADR-002)."""

import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow, class_row

from dispatchd.api.models import Tenant


async def create_tenant(conn: AsyncConnection[TupleRow], name: str) -> Tenant:
    async with conn.cursor(row_factory=class_row(Tenant)) as cur:
        await cur.execute(
            "INSERT INTO tenants (name) VALUES (%s) RETURNING id, name, created_at",
            (name,),
        )
        tenant = await cur.fetchone()
    assert tenant is not None  # INSERT ... RETURNING always returns the row
    return tenant


async def get_tenant(conn: AsyncConnection[TupleRow], tenant_id: uuid.UUID) -> Tenant | None:
    async with conn.cursor(row_factory=class_row(Tenant)) as cur:
        await cur.execute("SELECT id, name, created_at FROM tenants WHERE id = %s", (tenant_id,))
        return await cur.fetchone()
