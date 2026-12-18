# ADR-005: Worker semantics

- **Status:** Accepted (2026-12-18)
- **Date:** 2026-12-17

## Context

ADR-001 made `deliveries` the job queue: workers claim rows with `SELECT ... FOR
UPDATE SKIP LOCKED`. ADR-002 made the worker async, running many deliveries as tasks
in one event loop. ADR-004 fixed the starting schema: `deliveries` has `status`
(`pending`, `succeeded`, `failed`), `attempts`, `next_attempt_at`, and `last_error`,
and a partial index on `next_attempt_at WHERE status = 'pending'`. It left the lease
columns to this ADR.

What's still open is how a delivery moves from "pending" to "done":

1. **How a worker claims a delivery** and keeps others away from it while the HTTP
   call is in flight, and what happens when a worker crashes or hangs mid-delivery.
2. **How a worker finds new work:** polling only, or polling plus `LISTEN/NOTIFY`.

Retries, backoff, and the dead-letter queue are milestone 2 and get their own ADR.
In milestone 1 a failed attempt is simply marked `failed`. This ADR has to leave room
for retries, but doesn't decide them.

What matters:

- **At-least-once delivery.** ADR-001 accepted this. A delivery may be sent more than
  once, but an accepted delivery must never be silently dropped.
- **Crashes and hangs.** A worker can be killed (deploy, OOM) or stall in the middle
  of an HTTP call. Its deliveries must become claimable again.
- **Many in-flight deliveries per worker.** Most time is spent waiting on tenants'
  endpoints, which can be slow. One worker should handle many deliveries at once
  without needing one database connection for each.
- **Several workers side by side.** Two workers must never both believe they own the
  same delivery at the same time, and a stale worker must not overwrite a newer
  result.
- **Table health.** `deliveries` is updated constantly. ADR-001 already flagged
  autovacuum, and long-running transactions make that worse.

The claim query itself is the project owner's milestone 1 piece, so this ADR
describes the claim semantics in prose and leaves the SQL to that PR.

## Decision 1: How a delivery is claimed

### Option A: Hold the row lock for the whole delivery

The worker opens a transaction, claims a batch of due rows with `FOR UPDATE SKIP
LOCKED`, makes the HTTP calls, writes each result, and commits. The row lock is
what keeps other workers away.

- **Pros:**
  - Simplest to build: no extra columns, and ownership is just "who holds the lock".
  - Crash recovery is automatic. If the process dies, Postgres sees the connection
    close, rolls the transaction back, and the rows are claimable straight away.
  - No stale-worker problem: only the lock holder can write the result.
- **Cons:**
  - Every in-flight delivery holds a connection and an open transaction for the
    whole HTTP call. Concurrency is capped by the pool size, and the pool by
    Postgres `max_connections` (100 by default), shared with the API.
  - Long transactions hold back vacuum on a table that's updated constantly, which
    is the bloat ADR-001 warned about.
  - A worker that hangs (instead of dying) keeps its locks until something kills the
    session. That needs `idle_in_transaction_session_timeout` or a statement
    timeout, tuned against the HTTP timeout.
  - If the batch shares one transaction, one slow endpoint delays committing every
    result in it. Using one transaction per delivery avoids that but uses even more
    connections.

### Option B: Lease column with short transactions

`deliveries` gains `locked_until` (a timestamp) and `lease_id` (a UUID). Claiming is
one short transaction: pick due rows whose lease is empty or expired, skipping rows
other claimers have locked, and set `locked_until = now() + lease` and a fresh
`lease_id` on them. Then commit. The worker makes the HTTP call with no transaction
open, and writes the result in a second short transaction that only matches if the
row still carries its `lease_id`.

- **Pros:**
  - Connections are held only for the two short transactions. A pool of a few
    connections can serve hundreds of in-flight deliveries.
  - No long transactions, so vacuum isn't held back.
  - Hangs and crashes are handled the same way: the lease expires and the row is
    claimable again. This is the same idea as an SQS visibility timeout.
  - It's the fix ADR-001 already named for holding locks during HTTP calls.
  - The `lease_id` check stops a stale worker from overwriting the result of the
    worker that reclaimed its row.
- **Cons:**
  - Two more columns and a second condition in the claim query.
  - After a crash, a row waits up to the lease length before it's retried, instead
    of being freed immediately.
  - The lease must be longer than the longest delivery (HTTP timeout plus margin).
    If a delivery outlives its lease, a second worker can send it again. That's
    allowed under at-least-once, but it's a real duplicate.
  - More edge cases to test: an expired lease, a stale result write, and two workers
    racing for the same row.

### Option C: Lease with heartbeats

Like Option B, but the worker extends `locked_until` every few seconds while a
delivery is still running, so the lease can be short (say 15 s) without risking a
second sender on slow endpoints.

- **Pros:**
  - Crashed workers' rows come back quickly, because the lease is short.
  - Slow deliveries don't get duplicated, because the lease keeps being renewed.
- **Cons:**
  - A background task and an extra write every few seconds for every in-flight
    delivery, which adds load on the hottest table.
  - More moving parts than milestone 1 needs. With an HTTP timeout of a few seconds,
    a fixed lease from Option B already covers every delivery.
  - Can be added on top of Option B later without a schema change.

## Decision 2: How a worker finds new work

### Option X: Polling only

When a claim finds nothing due, the worker sleeps for
`worker_poll_interval_seconds` (already in `Settings`, default 1 s) and tries again.
When a claim is full, it claims again immediately.

- **Pros:** simple, with one code path. Missed notifications aren't possible.
- **Cons:** on an idle queue, a new event waits up to one poll interval before
  delivery. Every idle worker runs one claim query per interval.

### Option Y: Polling plus `LISTEN/NOTIFY`

The ingest transaction runs `NOTIFY` on a channel. Workers `LISTEN` on a dedicated
connection and wake up as soon as a notification arrives, falling back to polling
for anything they missed.

- **Pros:** near-immediate pickup on an idle queue, which ADR-001 listed as the way
  to close the latency gap.
- **Cons:** a dedicated connection per worker, and a second wake-up path to build
  and test. Polling is still needed, because notifications are lost while a worker
  is disconnected. `NOTIFY` adds work to every ingest transaction.

## Proposed defaults (small decisions, open to change)

These follow from the options above. They're listed here because they shape delivery
behaviour, not because they need a separate vote.

- **Concurrency cap:** one `asyncio.Semaphore` limits in-flight deliveries per worker
  (setting `worker_concurrency`, default 50). The claim batch size never exceeds the
  free slots.
- **HTTP timeouts:** connect 5 s, total 10 s per attempt (`delivery_timeout_seconds`).
  With Option B, the lease defaults to 30 s, comfortably above the timeout.
- **What counts as success:** any `2xx` response. Everything else, including
  timeouts, connection errors, and `3xx`, is a failed attempt. Redirects are not
  followed, so an endpoint can't bounce deliveries to another host.
- **What's recorded:** each attempt increments `attempts`. A failure stores a short
  `last_error` (status code or exception type and message), never the response body.
- **Graceful shutdown:** on `SIGTERM` the worker stops claiming, waits up to a grace
  period (default 15 s) for in-flight deliveries, then exits. Anything still running
  is recovered by Decision 1's mechanism.
- **Ordering:** no ordering guarantee, not even per endpoint. Receivers order by the
  event's `created_at` if they need to.
- **Sync stub replaced:** the current thread-based loop in `dispatchd.worker.main`
  becomes an `asyncio` loop, as ADR-002 requires.

## Comparison

| | A: Hold the lock | B: Lease | C: Lease + heartbeat |
|---|---|---|---|
| Schema change | None | `locked_until`, `lease_id` | Same as B |
| Connections per in-flight delivery | 1 | ~0 (two short transactions) | ~0, plus heartbeat writes |
| Long transactions | Yes, the length of the HTTP call | No | No |
| Recovery after a crash | Immediate | After the lease expires (~30 s) | After a short lease (~15 s) |
| Recovery after a hang | Needs a session timeout | After the lease expires | After a short lease |
| Duplicate from a slow delivery | No | If it outlives the lease | No |
| Stale-worker write | Impossible | Prevented by `lease_id` check | Prevented by `lease_id` check |
| Code we build | Least | Moderate | Most |

## Questions that would decide this

- Is immediate crash recovery (Option A) worth capping concurrency at the
  connection pool size?
- Is waiting up to one lease length after a crash acceptable, given ADR-001 already
  accepts up to one poll interval of pickup latency?
- Is near-instant pickup on an idle queue part of what you want milestone 1 to show,
  or can `LISTEN/NOTIFY` wait until the milestone 5 load test shows a need?

## Decision

- **Decision 1: Option A.** A worker holds the row lock for the whole delivery: it
  claims a due row with `FOR UPDATE SKIP LOCKED`, makes the HTTP call, records the
  result, and commits, all in one transaction.
- **Decision 2: Option X.** Workers poll. When a claim finds nothing due, the worker
  sleeps for `worker_poll_interval_seconds` and tries again.
- Why Option A: it's the simplest model that's still correct. Ownership is just
  "who holds the lock", so there are no extra columns, no stale-worker writes to
  guard against, and a crashed worker's rows are claimable again the moment Postgres
  sees its connection close.
- Did not choose Option B because its lease columns, lease-expiry rules, and stale
  write checks are more to build and test than milestone 1 needs. Its main benefit,
  not holding a connection per in-flight delivery, only matters at a concurrency this
  project hasn't reached. Moving to B later is an additive migration.
- Did not choose Option C because heartbeats add a background task and constant
  writes on the hottest table, on top of everything Option B needs.
- Why Option X: one wake-up path is simpler to build and test, and ADR-001 already
  accepted up to one poll interval of pickup latency on an idle queue.
- Did not choose Option Y because it needs a dedicated connection per worker and a
  second code path, while polling is still required to catch missed notifications.

## Consequences

- **No schema change.** The `deliveries` table from `001_initial.sql` is enough. There
  are no lease columns.
- **One transaction per delivery.** Each in-flight delivery runs as its own task
  with its own connection and transaction, claiming one row at a time. Sharing one
  transaction across a batch would let one slow endpoint hold every result in it.
- **Concurrency equals connections.** The number of in-flight deliveries per worker
  is capped by its pool size (`worker_concurrency`, default 20, replacing the
  proposed default of 50). Two workers plus the API's pool of 10 stay well below
  Postgres's default `max_connections` of 100.
- **Hung workers are cut off by Postgres.** Worker connections set
  `idle_in_transaction_session_timeout` (default 60 s), well above the 10 s HTTP
  timeout, so a worker that stalls mid-delivery loses its session and its row is
  rolled back and claimable again.
- **At-least-once delivery.** If the HTTP call succeeds but the commit fails, or the
  worker dies between the two, the delivery is sent again. Receivers dedupe on the
  event ID (ADR-001).
- **Long-ish transactions.** Each transaction lasts up to the HTTP timeout, which holds
  back vacuum on `deliveries` for that long. That's acceptable at this scale. The
  milestone 5 load test watches for bloat.
- **Polling cost.** An idle worker runs one claim query per poll interval (default
  1 s). After a claim finds work, the worker claims again straight away instead of
  sleeping.
- **The proposed defaults apply**, adjusted for Option A: the semaphore is replaced by
  the pool-size cap above, and there is no lease length. HTTP timeouts, what counts
  as success, what's recorded, graceful shutdown, no ordering guarantee, and the move
  to `asyncio` stand as written.
- **The claim query** (the owner's milestone 1 piece) selects one due `pending` row
  with `FOR UPDATE SKIP LOCKED` inside the delivery's transaction.

## Revisit when

- The milestone 5 load test shows the worker is limited by database connections, or
  `deliveries` bloats from long transactions. Option B is then an additive migration
  (`locked_until`, `lease_id`).
- Pickup latency on an idle queue matters more than one poll interval. Option Y can be
  added on top of polling.
