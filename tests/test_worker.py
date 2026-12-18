"""Worker tests. The claim is faked (it's the owner's milestone 1 piece) and HTTP goes
through a mock transport, but every result is written to a real Postgres row."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any

import httpx2
import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from dispatchd.core.db import Pool, create_pool
from dispatchd.worker.delivery import ClaimedDelivery
from dispatchd.worker.main import WorkerConfig, process_one, run

Handler = Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]


@pytest.fixture
async def pool(migrated_database: str) -> AsyncIterator[Pool]:
    pool = create_pool(migrated_database, max_size=5, idle_in_transaction_timeout_seconds=60)
    await pool.open(wait=True)
    try:
        yield pool
    finally:
        await pool.close()


async def insert_delivery(
    database: str, url: str = "https://receiver.test/hook"
) -> ClaimedDelivery:
    """Insert a tenant, endpoint, event and pending delivery; return it as claimed."""
    async with await psycopg.AsyncConnection.connect(database) as conn:
        cursor = await conn.execute(
            "WITH t AS (INSERT INTO tenants (name) VALUES ('acme') RETURNING id),"
            " e AS (INSERT INTO endpoints (tenant_id, url) SELECT id, %s FROM t RETURNING id),"
            " ev AS (INSERT INTO events (tenant_id, type, payload)"
            "        SELECT id, 'order.created', '{\"order_id\": 42}' FROM t"
            "        RETURNING id, type, created_at, payload)"
            " INSERT INTO deliveries (event_id, endpoint_id) SELECT ev.id, e.id FROM ev, e"
            " RETURNING id, (SELECT id FROM ev), (SELECT type FROM ev),"
            "           (SELECT created_at FROM ev), (SELECT payload FROM ev)",
            (url,),
        )
        row = await cursor.fetchone()
    assert row is not None
    return ClaimedDelivery(
        delivery_id=row[0],
        attempts=0,
        endpoint_url=url,
        event_id=row[1],
        event_type=row[2],
        event_created_at=row[3],
        payload=row[4],
    )


async def delivery_row(database: str, delivery: ClaimedDelivery) -> tuple[Any, ...]:
    async with await psycopg.AsyncConnection.connect(database) as conn:
        cursor = await conn.execute(
            "SELECT status, attempts, last_error FROM deliveries WHERE id = %s",
            (delivery.delivery_id,),
        )
        row = await cursor.fetchone()
    assert row is not None
    return row


def fake_claim(
    deliveries: list[ClaimedDelivery],
) -> Callable[[AsyncConnection[TupleRow]], Awaitable[ClaimedDelivery | None]]:
    """Stands in for the real claim: hands out each delivery once, then nothing."""
    queue = list(deliveries)

    async def claim(_conn: AsyncConnection[TupleRow]) -> ClaimedDelivery | None:
        return queue.pop(0) if queue else None

    return claim


def http_client(handler: Handler) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), follow_redirects=False)


async def respond(status: int) -> httpx2.Response:
    return httpx2.Response(status, headers={"Location": "https://elsewhere.test/"})


# --- one delivery -------------------------------------------------------------------


async def test_2xx_marks_the_delivery_succeeded_and_sends_the_event(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return await respond(204)

    async with http_client(handler) as http:
        assert await process_one(pool, http, fake_claim([delivery]), timeout_seconds=5)

    assert await delivery_row(migrated_database, delivery) == ("succeeded", 1, None)
    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "https://receiver.test/hook"
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Dispatchd-Event-Id"] == str(delivery.event_id)
    assert request.headers["Dispatchd-Delivery-Id"] == str(delivery.delivery_id)
    assert request.headers["Dispatchd-Attempt"] == "1"
    assert json.loads(request.content) == {
        "id": str(delivery.event_id),
        "type": "order.created",
        "created_at": delivery.event_created_at.isoformat(),
        "data": {"order_id": 42},
    }


@pytest.mark.parametrize("status", [302, 400, 404, 500, 503])
async def test_non_2xx_marks_the_delivery_failed(
    pool: Pool, migrated_database: str, status: int
) -> None:
    delivery = await insert_delivery(migrated_database)
    calls = 0

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return await respond(status)

    async with http_client(handler) as http:
        await process_one(pool, http, fake_claim([delivery]), timeout_seconds=5)

    assert await delivery_row(migrated_database, delivery) == ("failed", 1, f"HTTP {status}")
    assert calls == 1  # a 302 is not followed


async def test_connection_error_marks_the_delivery_failed(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    async with http_client(handler) as http:
        await process_one(pool, http, fake_claim([delivery]), timeout_seconds=5)

    assert await delivery_row(migrated_database, delivery) == (
        "failed",
        1,
        "ConnectError: connection refused",
    )


async def test_slow_endpoint_times_out_and_is_marked_failed(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return await respond(200)

    async with http_client(handler) as http:
        await process_one(pool, http, fake_claim([delivery]), timeout_seconds=0.05)

    assert await delivery_row(migrated_database, delivery) == (
        "failed",
        1,
        "timed out after 0.05s",
    )


async def test_nothing_due_sends_nothing(pool: Pool) -> None:
    async def handler(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no request expected")

    async with http_client(handler) as http:
        assert not await process_one(pool, http, fake_claim([]), timeout_seconds=5)


async def test_unexpected_error_rolls_back_and_leaves_the_delivery_pending(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError("bug in the worker")

    async with http_client(handler) as http:
        with pytest.raises(RuntimeError):
            await process_one(pool, http, fake_claim([delivery]), timeout_seconds=5)

    assert await delivery_row(migrated_database, delivery) == ("pending", 0, None)


async def test_pool_sets_the_idle_in_transaction_timeout(pool: Pool) -> None:
    async with pool.connection() as conn:
        cursor = await conn.execute("SHOW idle_in_transaction_session_timeout")
        assert await cursor.fetchone() == ("1min",)


# --- the worker loop ----------------------------------------------------------------


def config(**overrides: float) -> WorkerConfig:
    values: dict[str, Any] = {
        "concurrency": 3,
        "poll_interval_seconds": 0.01,
        "delivery_timeout_seconds": 5,
        "shutdown_grace_seconds": 5,
    }
    values.update(overrides)
    return WorkerConfig(**values)


async def wait_until(condition: Callable[[], Awaitable[bool]], timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not await condition():
        assert time.monotonic() < deadline, "condition not met in time"
        await asyncio.sleep(0.01)


async def test_run_delivers_with_up_to_concurrency_in_flight(
    pool: Pool, migrated_database: str
) -> None:
    deliveries = [await insert_delivery(migrated_database) for _ in range(6)]
    in_flight = 0
    most_in_flight = 0

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, most_in_flight
        in_flight += 1
        most_in_flight = max(most_in_flight, in_flight)
        await asyncio.sleep(0.1)
        in_flight -= 1
        return await respond(200)

    async def all_delivered() -> bool:
        rows = [await delivery_row(migrated_database, d) for d in deliveries]
        return all(row[0] == "succeeded" for row in rows)

    stop = asyncio.Event()
    async with http_client(handler) as http:
        worker = asyncio.create_task(run(pool, http, config(), stop, claim=fake_claim(deliveries)))
        await wait_until(all_delivered)
        stop.set()
        await worker

    assert most_in_flight == 3


async def test_run_stops_promptly_when_idle(pool: Pool) -> None:
    stop = asyncio.Event()

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no request expected")

    async with http_client(handler) as http:
        worker = asyncio.create_task(
            run(pool, http, config(poll_interval_seconds=30), stop, claim=fake_claim([]))
        )
        await asyncio.sleep(0.05)
        started = time.monotonic()
        stop.set()
        await worker

    assert time.monotonic() - started < 1


async def test_shutdown_lets_an_in_flight_delivery_finish(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)
    sending = asyncio.Event()

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        sending.set()
        await asyncio.sleep(0.2)
        return await respond(200)

    stop = asyncio.Event()
    async with http_client(handler) as http:
        worker = asyncio.create_task(
            run(pool, http, config(concurrency=1), stop, claim=fake_claim([delivery]))
        )
        await sending.wait()
        stop.set()
        await worker

    assert await delivery_row(migrated_database, delivery) == ("succeeded", 1, None)


async def test_shutdown_cancels_deliveries_past_the_grace_period(
    pool: Pool, migrated_database: str
) -> None:
    delivery = await insert_delivery(migrated_database)
    sending = asyncio.Event()

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        sending.set()
        await asyncio.sleep(30)
        return await respond(200)

    stop = asyncio.Event()
    async with http_client(handler) as http:
        worker = asyncio.create_task(
            run(
                pool,
                http,
                config(concurrency=1, shutdown_grace_seconds=0.1, delivery_timeout_seconds=60),
                stop,
                claim=fake_claim([delivery]),
            )
        )
        await sending.wait()
        started = time.monotonic()
        stop.set()
        await worker

    assert time.monotonic() - started < 2
    # Cancelled mid-send: the transaction rolled back, so it's still pending.
    assert await delivery_row(migrated_database, delivery) == ("pending", 0, None)
