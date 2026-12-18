import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from tests.helpers import new_tenant


def add_endpoint(client: TestClient, headers: dict[str, str], url: str) -> str:
    response = client.post("/endpoints", json={"url": url}, headers=headers)
    return str(response.json()["id"])


def deliveries_for(database: str, event_id: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(database) as conn:
        return conn.execute(
            "SELECT endpoint_id::text, status, attempts FROM deliveries"
            " WHERE event_id = %s ORDER BY endpoint_id",
            (event_id,),
        ).fetchall()


def test_ingest_returns_202_with_the_event(client: TestClient) -> None:
    response = client.post(
        "/events",
        json={"type": "order.created", "payload": {"order_id": 42}},
        headers=new_tenant(client),
    )

    assert response.status_code == 202
    body = response.json()
    assert body["type"] == "order.created"
    assert uuid.UUID(body["id"])
    assert body["created_at"]
    assert set(body) == {"id", "type", "created_at"}


def test_ingest_stores_the_payload(client: TestClient, migrated_database: str) -> None:
    payload = {"order_id": 42, "items": [{"sku": "A1", "qty": 2}], "note": None}
    response = client.post(
        "/events", json={"type": "order.created", "payload": payload}, headers=new_tenant(client)
    )

    with psycopg.connect(migrated_database) as conn:
        row = conn.execute(
            "SELECT type, payload FROM events WHERE id = %s", (response.json()["id"],)
        ).fetchone()
    assert row == ("order.created", payload)


def test_ingest_creates_one_pending_delivery_per_endpoint(
    client: TestClient, migrated_database: str
) -> None:
    acme = new_tenant(client, "acme")
    first = add_endpoint(client, acme, "https://acme.example/a")
    second = add_endpoint(client, acme, "https://acme.example/b")
    globex = new_tenant(client, "globex")
    add_endpoint(client, globex, "https://globex.example/a")

    response = client.post("/events", json={"type": "t", "payload": {}}, headers=acme)

    assert deliveries_for(migrated_database, response.json()["id"]) == sorted(
        [(first, "pending", 0), (second, "pending", 0)]
    )


def test_event_for_a_tenant_without_endpoints_is_stored_without_deliveries(
    client: TestClient, migrated_database: str
) -> None:
    response = client.post("/events", json={"type": "t", "payload": {}}, headers=new_tenant(client))

    assert response.status_code == 202
    assert deliveries_for(migrated_database, response.json()["id"]) == []


def test_endpoint_added_after_an_event_does_not_receive_it(
    client: TestClient, migrated_database: str
) -> None:
    headers = new_tenant(client)
    response = client.post("/events", json={"type": "t", "payload": {}}, headers=headers)
    add_endpoint(client, headers, "https://late.example/hook")

    assert deliveries_for(migrated_database, response.json()["id"]) == []


@pytest.mark.parametrize(
    "body",
    [
        {"type": "t", "payload": [1, 2, 3]},
        {"type": "t", "payload": "text"},
        {"type": "t"},
        {"type": "", "payload": {}},
        {"payload": {}},
    ],
)
def test_ingest_rejects_invalid_events(client: TestClient, body: dict[str, Any]) -> None:
    response = client.post("/events", json=body, headers=new_tenant(client))

    assert response.status_code == 422


def test_ingest_rejects_payloads_over_the_limit(client: TestClient, migrated_database: str) -> None:
    payload = {"blob": "x" * (256 * 1024)}

    response = client.post(
        "/events", json={"type": "t", "payload": payload}, headers=new_tenant(client)
    )

    assert response.status_code == 413
    with psycopg.connect(migrated_database) as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone() == (0,)


def test_ingest_requires_a_tenant(client: TestClient) -> None:
    response = client.post("/events", json={"type": "t", "payload": {}})

    assert response.status_code == 401
