"""Sending one delivery over HTTP and recording the outcome (ADR-005)."""

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

USER_AGENT = "dispatchd/0.1"
_MAX_ERROR_LENGTH = 500


@dataclass(frozen=True)
class ClaimedDelivery:
    """Everything the worker needs to send one delivery, as returned by the claim."""

    delivery_id: uuid.UUID
    attempts: int
    endpoint_url: str
    event_id: uuid.UUID
    event_type: str
    event_created_at: datetime
    payload: dict[str, Any]


@dataclass(frozen=True)
class DeliveryResult:
    succeeded: bool
    error: str | None = None


def request_body(delivery: ClaimedDelivery) -> bytes:
    """The JSON body sent to the endpoint: the event, with the tenant's payload in `data`."""
    envelope = {
        "id": str(delivery.event_id),
        "type": delivery.event_type,
        "created_at": delivery.event_created_at.isoformat(),
        "data": delivery.payload,
    }
    return json.dumps(envelope, separators=(",", ":")).encode()


async def send_delivery(
    http: httpx2.AsyncClient, delivery: ClaimedDelivery, timeout_seconds: float
) -> DeliveryResult:
    """POST the event to the endpoint. Any 2xx is a success; everything else is a failure.

    Redirects aren't followed (the client is created with follow_redirects=False), and
    the response body is never read, so a slow or huge body can't hold the delivery up.
    """
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Dispatchd-Event-Id": str(delivery.event_id),
        "Dispatchd-Delivery-Id": str(delivery.delivery_id),
        "Dispatchd-Attempt": str(delivery.attempts + 1),
    }
    try:
        async with asyncio.timeout(timeout_seconds):
            async with http.stream(
                "POST", delivery.endpoint_url, content=request_body(delivery), headers=headers
            ) as response:
                status = response.status_code
    except TimeoutError:
        return DeliveryResult(succeeded=False, error=f"timed out after {timeout_seconds:g}s")
    except httpx2.HTTPError as exc:
        return DeliveryResult(succeeded=False, error=_describe(exc))

    if 200 <= status < 300:
        return DeliveryResult(succeeded=True)
    return DeliveryResult(succeeded=False, error=f"HTTP {status}")


async def record_result(
    conn: AsyncConnection[TupleRow], delivery: ClaimedDelivery, result: DeliveryResult
) -> None:
    """Write the outcome in the claiming transaction. Retries come in milestone 2."""
    await conn.execute(
        "UPDATE deliveries"
        " SET status = %s, attempts = attempts + 1, last_error = %s, updated_at = now()"
        " WHERE id = %s",
        ("succeeded" if result.succeeded else "failed", result.error, delivery.delivery_id),
    )


def _describe(exc: Exception) -> str:
    message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return message[:_MAX_ERROR_LENGTH]
