"""Shared helpers for API tests."""

from fastapi.testclient import TestClient


def new_tenant(client: TestClient, name: str = "acme") -> dict[str, str]:
    """Create a tenant and return the headers that act as it."""
    tenant = client.post("/tenants", json={"name": name}).json()
    return {"X-Tenant-ID": tenant["id"]}
