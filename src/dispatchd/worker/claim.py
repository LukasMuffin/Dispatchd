"""Claiming the next due delivery (ADR-001, ADR-005).

This is the project owner's milestone 1 piece. Until it's written, `claim_delivery`
claims nothing, so the worker runs and polls but never sends anything.
"""

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from dispatchd.worker.delivery import ClaimedDelivery


async def claim_delivery(conn: AsyncConnection[TupleRow]) -> ClaimedDelivery | None:
    """Claim one due delivery inside the caller's open transaction, or return None.

    Contract (ADR-005, Option A):

    - Runs inside a transaction the worker has already opened on `conn`. The row lock
      it takes must last until the worker commits or rolls back, after the HTTP call.
    - Considers only deliveries with `status = 'pending'` whose `next_attempt_at` has
      passed (the partial index `deliveries_pending_next_attempt_at_idx` covers this).
    - Uses `FOR UPDATE SKIP LOCKED`, so concurrent workers never wait on, or both
      claim, the same row.
    - Claims at most one row.
    - Returns the delivery together with its endpoint's URL and its event's id, type,
      created_at and payload, as a `ClaimedDelivery`. Returns None if nothing is due.
    """
    # TODO(owner): milestone 1 piece — write the SKIP LOCKED claim query.
    return None
