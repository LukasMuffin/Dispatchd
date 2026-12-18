"""A write must be committed before the client hears that it succeeded.

Otherwise a client can act on a `201`/`202` before the data is visible (the smoke test
hit this: a tenant created with `201` was "unknown" to the next request), and a failed
commit would mean an event was reported as accepted but never stored (ADR-001).
"""

from typing import Any

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg import sql
from starlette.types import Message, Receive, Scope, Send

from tests.helpers import new_tenant


def count_rows(database: str, table: str) -> int:
    with psycopg.connect(database) as conn:
        query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        row = conn.execute(query).fetchone()
    assert row is not None
    return int(row[0])


def client_checking_at_response_start(
    app: FastAPI, path: str, check: dict[str, Any], database: str, table: str
) -> TestClient:
    """A client whose app records, as the response to `path` starts, how many rows
    another connection can see in `table`."""

    async def checking_app(scope: Scope, receive: Receive, send: Send) -> None:
        async def checking_send(message: Message) -> None:
            if (
                scope["type"] == "http"
                and scope["path"] == path
                and message["type"] == "http.response.start"
            ):
                check["visible"] = count_rows(database, table)
            await send(message)

        await app(scope, receive, checking_send)

    return TestClient(checking_app)


def test_tenant_is_committed_before_the_response_is_sent(
    app: FastAPI, migrated_database: str
) -> None:
    check: dict[str, Any] = {}
    with client_checking_at_response_start(
        app, "/tenants", check, migrated_database, "tenants"
    ) as client:
        response = client.post("/tenants", json={"name": "acme"})

    assert response.status_code == 201
    assert check["visible"] == 1


def test_event_and_deliveries_are_committed_before_the_response_is_sent(
    app: FastAPI, migrated_database: str
) -> None:
    check: dict[str, Any] = {}
    with client_checking_at_response_start(
        app, "/events", check, migrated_database, "deliveries"
    ) as client:
        headers = new_tenant(client)
        client.post("/endpoints", json={"url": "https://example.com/hook"}, headers=headers)
        response = client.post("/events", json={"type": "t", "payload": {}}, headers=headers)

    assert response.status_code == 202
    assert check["visible"] == 1
