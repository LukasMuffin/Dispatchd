"""FastAPI application. Run with: uvicorn dispatchd.api.app:app"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, status

from dispatchd.api import store
from dispatchd.api.deps import Connection
from dispatchd.api.models import Tenant, TenantCreate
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

    return app


app = create_app()
