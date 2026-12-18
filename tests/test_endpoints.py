import uuid

import pytest
from fastapi.testclient import TestClient

from tests.helpers import new_tenant


def test_create_endpoint_returns_201_with_the_endpoint(client: TestClient) -> None:
    headers = new_tenant(client)

    response = client.post("/endpoints", json={"url": "https://example.com/hooks"}, headers=headers)

    assert response.status_code == 201
    body = response.json()
    assert body["url"] == "https://example.com/hooks"
    assert uuid.UUID(body["id"])
    assert body["created_at"]


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/hooks",
        "file:///etc/passwd",
        "not a url",
        "https://",
        "https://example.com/" + "a" * 2048,
    ],
)
def test_create_endpoint_rejects_invalid_urls(client: TestClient, url: str) -> None:
    response = client.post("/endpoints", json={"url": url}, headers=new_tenant(client))

    assert response.status_code == 422


def test_list_endpoints_returns_only_the_callers_endpoints(client: TestClient) -> None:
    acme = new_tenant(client, "acme")
    globex = new_tenant(client, "globex")
    client.post("/endpoints", json={"url": "https://acme.example/a"}, headers=acme)
    client.post("/endpoints", json={"url": "https://acme.example/b"}, headers=acme)
    client.post("/endpoints", json={"url": "https://globex.example/a"}, headers=globex)

    response = client.get("/endpoints", headers=acme)

    assert response.status_code == 200
    assert [e["url"] for e in response.json()] == [
        "https://acme.example/a",
        "https://acme.example/b",
    ]


def test_list_endpoints_is_empty_for_a_new_tenant(client: TestClient) -> None:
    response = client.get("/endpoints", headers=new_tenant(client))

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    ("method", "body"), [("GET", None), ("POST", {"url": "https://example.com"})]
)
def test_endpoints_require_a_tenant(
    client: TestClient, method: str, body: dict[str, str] | None
) -> None:
    response = client.request(method, "/endpoints", json=body)

    assert response.status_code == 401
