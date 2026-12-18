"""FastAPI application. Run with: uvicorn dispatchd.api.app:app"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status

from dispatchd.api import store
from dispatchd.api.deps import Connection, CurrentTenant
from dispatchd.api.models import (
    Endpoint,
    EndpointCreate,
    EventAccepted,
    EventCreate,
    Tenant,
    TenantCreate,
)
from dispatchd.core.config import Settings, get_settings
from dispatchd.core.db import create_pool
from dispatchd.core.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = create_pool(settings.database_url, settings.database_pool_max_size)
        await pool.open(wait=True)
        app.state.pool = pool
        try:
            yield
        finally:
            await pool.close()

    app = FastAPI(title="dispatchd", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Open until milestone 3 decides who may create tenants (ADR-004).
    @app.post("/tenants", status_code=status.HTTP_201_CREATED)
    async def create_tenant(body: TenantCreate, conn: Connection) -> Tenant:
        return await store.create_tenant(conn, body.name)

    @app.post("/endpoints", status_code=status.HTTP_201_CREATED)
    async def create_endpoint(
        body: EndpointCreate, tenant: CurrentTenant, conn: Connection
    ) -> Endpoint:
        return await store.create_endpoint(conn, tenant.id, str(body.url))

    @app.get("/endpoints")
    async def list_endpoints(tenant: CurrentTenant, conn: Connection) -> list[Endpoint]:
        return await store.list_endpoints(conn, tenant.id)

    # 202: the event is stored and queued for delivery, which happens later.
    @app.post("/events", status_code=status.HTTP_202_ACCEPTED)
    async def ingest_event(
        body: EventCreate, tenant: CurrentTenant, conn: Connection
    ) -> EventAccepted:
        size = len(json.dumps(body.payload, separators=(",", ":")).encode())
        if size > settings.event_payload_max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"payload is {size} bytes; the limit is "
                f"{settings.event_payload_max_bytes} bytes",
            )
        return await store.ingest_event(conn, tenant.id, body.type, body.payload)

    return app


app = create_app()
