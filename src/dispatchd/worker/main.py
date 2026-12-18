"""Delivery worker (ADR-005). Run with: dispatchd-worker

The worker runs `worker_concurrency` slots as asyncio tasks in one event loop. Each
slot repeatedly opens a transaction, claims one due delivery, sends it, records the
result and commits. The row lock taken by the claim is held for the whole delivery,
so a crashed worker's rows are released as soon as Postgres sees its connection
close. When a slot finds nothing due it sleeps for the poll interval.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx2
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from dispatchd.core.config import Settings, get_settings
from dispatchd.core.db import Pool, create_pool
from dispatchd.core.logging import configure_logging
from dispatchd.worker.claim import claim_delivery
from dispatchd.worker.delivery import ClaimedDelivery, record_result, send_delivery

logger = logging.getLogger(__name__)

type Claim = Callable[[AsyncConnection[TupleRow]], Awaitable[ClaimedDelivery | None]]


@dataclass(frozen=True)
class WorkerConfig:
    concurrency: int
    poll_interval_seconds: float
    delivery_timeout_seconds: float
    shutdown_grace_seconds: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "WorkerConfig":
        return cls(
            concurrency=settings.worker_concurrency,
            poll_interval_seconds=settings.worker_poll_interval_seconds,
            delivery_timeout_seconds=settings.delivery_timeout_seconds,
            shutdown_grace_seconds=settings.worker_shutdown_grace_seconds,
        )


async def process_one(
    pool: Pool, http: httpx2.AsyncClient, claim: Claim, timeout_seconds: float
) -> bool:
    """Claim, send and record one delivery in a single transaction.

    Returns False if nothing was due. If this task is cancelled or anything raises,
    the transaction rolls back and the delivery stays pending for another attempt.
    """
    async with pool.connection() as conn, conn.transaction():
        delivery = await claim(conn)
        if delivery is None:
            return False
        result = await send_delivery(http, delivery, timeout_seconds)
        await record_result(conn, delivery, result)
    if result.succeeded:
        logger.info("delivered %s to %s", delivery.delivery_id, delivery.endpoint_url)
    else:
        logger.warning("delivery %s failed: %s", delivery.delivery_id, result.error)
    return True


async def _sleep_unless_stopped(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _slot(
    pool: Pool, http: httpx2.AsyncClient, claim: Claim, config: WorkerConfig, stop: asyncio.Event
) -> None:
    while not stop.is_set():
        try:
            worked = await process_one(pool, http, claim, config.delivery_timeout_seconds)
        except Exception:
            logger.exception("delivery slot failed; retrying after the poll interval")
            worked = False
        if not worked:
            await _sleep_unless_stopped(stop, config.poll_interval_seconds)


async def run(
    pool: Pool,
    http: httpx2.AsyncClient,
    config: WorkerConfig,
    stop: asyncio.Event,
    claim: Claim = claim_delivery,
) -> None:
    """Run the delivery slots until `stop` is set, then shut down gracefully.

    After `stop` is set, slots finish their in-flight delivery and don't claim another.
    Anything still running after `shutdown_grace_seconds` is cancelled, which rolls its
    transaction back so the delivery stays pending.
    """
    slots = [
        asyncio.create_task(_slot(pool, http, claim, config, stop), name=f"slot-{i}")
        for i in range(config.concurrency)
    ]
    logger.info("worker started with %d slots", config.concurrency)

    await stop.wait()
    logger.info(
        "stopping: waiting up to %gs for in-flight deliveries", config.shutdown_grace_seconds
    )
    _, still_running = await asyncio.wait(slots, timeout=config.shutdown_grace_seconds)
    for task in still_running:
        task.cancel()
    await asyncio.gather(*slots, return_exceptions=True)
    if still_running:
        logger.warning("cancelled %d in-flight deliveries; they stay pending", len(still_running))
    logger.info("worker stopped")


def create_http_client(settings: Settings) -> httpx2.AsyncClient:
    timeout = httpx2.Timeout(
        settings.delivery_timeout_seconds, connect=settings.delivery_connect_timeout_seconds
    )
    return httpx2.AsyncClient(timeout=timeout, follow_redirects=False)


async def serve(settings: Settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    pool = create_pool(
        settings.database_url,
        settings.worker_concurrency,
        idle_in_transaction_timeout_seconds=settings.worker_idle_in_transaction_timeout_seconds,
    )
    await pool.open(wait=True)
    try:
        async with create_http_client(settings) as http:
            await run(pool, http, WorkerConfig.from_settings(settings), stop)
    finally:
        await pool.close()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
