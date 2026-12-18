import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dispatchd.api.deps import CurrentTenant


def test_create_tenant_returns_201_with_the_tenant(client: TestClient) -> None:
    response = client.post("/tenants", json={"name": "acme"})

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "acme"
    assert uuid.UUID(body["id"])
    assert body["created_at"]


@pytest.mark.parametrize("name", ["", "x" * 201])
def test_create_tenant_rejects_invalid_names(client: TestClient, name: str) -> None:
    response = client.post("/tenants", json={"name": name})

    assert response.status_code == 422


@pytest.fixture
def whoami_client(app: FastAPI) -> TestClient:
    """The API plus a test-only route that just returns the resolved tenant."""

    @app.get("/test/whoami")
    async def whoami(tenant: CurrentTenant) -> dict[str, str]:
        return {"id": str(tenant.id), "name": tenant.name}

    return TestClient(app)


def test_tenant_header_resolves_the_tenant(whoami_client: TestClient) -> None:
    with whoami_client as client:
        tenant = client.post("/tenants", json={"name": "acme"}).json()

        response = client.get("/test/whoami", headers={"X-Tenant-ID": tenant["id"]})

    assert response.status_code == 200
    assert response.json() == {"id": tenant["id"], "name": "acme"}


@pytest.mark.parametrize(
    ("headers", "detail"),
    [
        ({}, "Missing X-Tenant-ID header"),
        ({"X-Tenant-ID": "not-a-uuid"}, "X-Tenant-ID must be a UUID"),
        ({"X-Tenant-ID": str(uuid.uuid4())}, "Unknown tenant"),
    ],
)
def test_tenant_header_is_rejected_with_401(
    whoami_client: TestClient, headers: dict[str, str], detail: str
) -> None:
    with whoami_client as client:
        response = client.get("/test/whoami", headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": detail}
