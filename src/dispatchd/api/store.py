"""SQL used by the API. Hand-written queries on psycopg 3 (ADR-002)."""

import uuid
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import TupleRow, class_row
from psycopg.types.json import Jsonb

from dispatchd.api.models import Endpoint, EventAccepted, Tenant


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


async def create_endpoint(
    conn: AsyncConnection[TupleRow], tenant_id: uuid.UUID, url: str
) -> Endpoint:
    async with conn.cursor(row_factory=class_row(Endpoint)) as cur:
        await cur.execute(
            "INSERT INTO endpoints (tenant_id, url) VALUES (%s, %s) RETURNING id, url, created_at",
            (tenant_id, url),
        )
        endpoint = await cur.fetchone()
    assert endpoint is not None
    return endpoint


async def list_endpoints(conn: AsyncConnection[TupleRow], tenant_id: uuid.UUID) -> list[Endpoint]:
    async with conn.cursor(row_factory=class_row(Endpoint)) as cur:
        await cur.execute(
            "SELECT id, url, created_at FROM endpoints"
            " WHERE tenant_id = %s ORDER BY created_at, id",
            (tenant_id,),
        )
        return await cur.fetchall()


# Stores the event and fans it out to every endpoint the tenant has right now, in one
# statement and so one transaction (ADR-001, ADR-004). Each delivery row is a queue job.
_INGEST_EVENT = """
WITH event AS (
    INSERT INTO events (tenant_id, type, payload)
    VALUES (%(tenant_id)s, %(type)s, %(payload)s)
    RETURNING id, type, created_at
), fan_out AS (
    INSERT INTO deliveries (event_id, endpoint_id)
    SELECT event.id, endpoints.id
    FROM event, endpoints
    WHERE endpoints.tenant_id = %(tenant_id)s
)
SELECT id, type, created_at FROM event
"""


async def ingest_event(
    conn: AsyncConnection[TupleRow],
    tenant_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
) -> EventAccepted:
    async with conn.cursor(row_factory=class_row(EventAccepted)) as cur:
        await cur.execute(
            _INGEST_EVENT,
            {"tenant_id": tenant_id, "type": event_type, "payload": Jsonb(payload)},
        )
        event = await cur.fetchone()
    assert event is not None
    return event
