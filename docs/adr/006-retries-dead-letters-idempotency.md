# ADR-006: Retries, dead letters and idempotency

- **Status:** Proposed
- **Date:** 2026-12-18

## Context

Milestone 1 makes one attempt per delivery. A `2xx` marks it `succeeded`, and
anything else marks it `failed` for good. Milestone 2 has to make delivery reliable
when endpoints are down, slow or flaky, without sending duplicates the client
didn't cause.

What's already fixed:

- **At-least-once delivery** (ADR-001). An accepted delivery must never be silently
  dropped, and receivers dedupe on the event ID, which every attempt sends in the
  `Dispatchd-Event-Id` header.
- **Delayed retries are a column** (ADR-001). A delivery waiting for its next try is a
  `pending` row with a future `next_attempt_at`. The worker's partial index on
  `next_attempt_at WHERE status = 'pending'` already skips it until it's due.
- **One transaction per delivery** (ADR-005, Option A). The worker claims a row, sends
  it and records the result in one transaction. So scheduling the next retry is part
  of recording the result: there's no lease to release and no separate scheduler.
- **A crash or hang rolls back** (ADR-005). If a worker dies or Postgres cuts it off
  mid-delivery, the row returns to `pending` with `attempts` unchanged. A rolled-back
  attempt is never counted.
- **The dead-letter queue** must let deliveries that have run out of retries be
  inspected and replayed (ADR-001; the dashboard comes in milestone 4).
- **A duplicate ingest must not create duplicate deliveries** (ADR-001). ADR-004
  deferred the idempotency key on `events` to this milestone.

Four questions are open:

1. **Which failures are retried?**
2. **How long between attempts, and when to give up?**
3. **Where dead deliveries live** and how they're replayed.
4. **How clients make ingest idempotent.**

The backoff function itself is the project owner's milestone 2 piece. This ADR
decides its shape, and that PR writes it.

## Decision 1: Which failures are retried

A failed attempt is one of: a non-`2xx` status (redirects included, since they
aren't followed), a timeout, or a connection error.

### Option A: Retry every failure

Every failed attempt is retried until the give-up rule in Decision 2 is reached.

- **Pros:**
  - Simplest rule, with nothing to classify.
  - Receivers often return a `4xx` for a problem they will fix: `404` while a route
    is being deployed, `401` or `403` while a secret is being rotated, `410` from a
    misconfigured proxy. Retrying gives them time to recover with no replay needed.
- **Cons:**
  - An endpoint that permanently rejects a delivery still gets every attempt in the
    schedule. That wastes worker slots and keeps the delivery out of the DLQ for the
    whole retry window.
  - The tenant learns about a permanent problem only when the schedule runs out.

### Option B: Classify failures

Timeouts, connection errors, `5xx`, `408` and `429` are retried. Any other
non-`2xx` status, including `3xx`, sends the delivery straight to the dead-letter
queue.

- **Pros:**
  - Permanent rejections reach the DLQ in one attempt, so tenants see them quickly.
  - No retry traffic to endpoints that have said no.
- **Cons:**
  - A receiver's temporary `4xx` (mid-deploy `404`, mid-rotation `401`) dead-letters
    the delivery after one attempt, and recovering it needs a replay. That's a step
    a tenant may never take, which is close to the silent drop ADR-001 rules out.
  - One more rule to build, document and test, and receivers have to know which
    status codes mean "try again".

## Decision 2: Backoff schedule and when to give up

After a failed attempt that will be retried, the worker sets `next_attempt_at` to
now plus a delay. The options differ in how the delay grows and what ends the
retries.

### Option P: Capped exponential backoff with jitter, limited by attempts

The delay before attempt `n + 1` is a random value between 0 and
`min(cap, base × 2^n)` ("full jitter"). The delivery gives up after a fixed number
of attempts. For example, with a base of 10 s, a cap of 1 h and 15 attempts, the
last attempt lands within about 6.4 h of the first, and about 3.2 h on average.

- **Pros:**
  - The standard pattern, and easy to explain in an interview.
  - Jitter spreads retries out, so an endpoint coming back from an outage isn't hit
    by every delivery at the same moment.
  - Three numbers to tune: base, cap and attempts.
- **Cons:**
  - The total retry window is a consequence of three settings, not a setting itself.
    "How long can my endpoint be down?" needs a calculation to answer.
  - Full jitter can produce near-zero delays, so two attempts can land close
    together. That's harmless for correctness but looks odd in a log.

### Option Q: Fixed schedule with small jitter

A list of delays, each with ±10% jitter: 5 s, 1 min, 5 min, 30 min, 2 h, 6 h,
12 h, 24 h. That makes nine attempts including the first, and it gives up after
about 1.9 days.

- **Pros:**
  - The schedule and total window can be read straight off the list, which suits
    the docs and the dashboard ("next retry in 2 h").
  - Spans a long outage, such as a receiver down over a weekend, with few attempts.
- **Cons:**
  - Changing it means editing a list, not a number.
  - Ten percent jitter spreads retries less than full jitter does.
  - Slow to recover from short outages in the middle of the list: an endpoint that
    was down for 40 minutes waits up to 2 hours for its next attempt.

### Option R: Exponential backoff with jitter, limited by age

Same delays as Option P, but the delivery gives up once it's older than a fixed
window (for example 24 h after the event was accepted), however many attempts that
took.

- **Pros:**
  - The promise to tenants is one number: "we retry for 24 hours".
  - Also covers deliveries whose attempts keep being rolled back. With ADR-005, a
    delivery that crashes the worker, or runs into Postgres's session timeout, never
    increments `attempts`, so an attempt limit never stops it. An age limit does.
- **Cons:**
  - The number of attempts varies, so receivers can't predict it.
  - A delivery that waited in a backlog (workers down for hours) uses up its window
    while queued, and may get few or no real attempts.

### Comparison

| | P: Exponential, attempt limit | Q: Fixed schedule | R: Exponential, age limit |
|---|---|---|---|
| What the tenant is told | Up to N attempts | The exact schedule | Retries for 24 h |
| Total window | Derived (~6.4 h max in the example) | ~1.9 days | 24 h |
| Spreads retries after an outage | Well (full jitter) | Somewhat (±10%) | Well (full jitter) |
| Stops a delivery whose attempts keep rolling back | No | No | Yes |
| Settings | base, cap, attempts | the list | base, cap, window |

## Decision 3: Where dead deliveries live

### Option X: A `dead` status on `deliveries`

A delivery that's given up on gets `status = 'dead'`. The milestone 1 `failed`
status is retired: a failed attempt that will be retried goes back to `pending`.
Replaying sets the row back to `pending` with `next_attempt_at = now()`.

- **Pros:**
  - One table and one place to look for a delivery, whatever its state. ADR-004
    already planned for a `dead` status.
  - Replay is a single `UPDATE`. The `(event_id, endpoint_id)` unique constraint
    keeps holding.
  - The worker's claim is unaffected, because the partial index covers only
    `pending` rows.
  - The dashboard lists the DLQ with `WHERE status = 'dead'`.
- **Cons:**
  - Dead rows stay in the busiest table until the cleanup job ADR-001 already
    expects.
  - The DLQ has no columns of its own (for example when it died, or who replayed
    it) unless they're added to `deliveries`.

### Option Y: A separate `dead_deliveries` table

Giving up moves the row: `INSERT INTO dead_deliveries` and `DELETE FROM
deliveries` in the claiming transaction. Replay moves it back.

- **Pros:**
  - `deliveries` holds only live work, so it stays smaller.
  - The DLQ can carry its own columns, such as `died_at` and `replayed_at`, and its
    own retention policy.
- **Cons:**
  - A delivery lives in one of two tables. Every lookup, the dashboard and the
    replay path have to check both.
  - The `(event_id, endpoint_id)` uniqueness no longer covers both tables. A replay
    racing a duplicate needs care.
  - More code to write and test for a table-size benefit this project won't need
    before milestone 5.

## Decision 4: How clients make ingest idempotent

A client that times out on `POST /events` can't tell whether the event was stored.
It needs to be able to retry without creating a second event and a second round of
deliveries.

### Option K: `Idempotency-Key` header, kept as long as the event

`POST /events` accepts an optional `Idempotency-Key` header. `events` gains
`idempotency_key` and `request_hash` columns, with a unique index on
`(tenant_id, idempotency_key)` where the key isn't null. The ingest insert uses
`ON CONFLICT DO NOTHING`:

- A new key stores the event and fans out, exactly as now.
- A repeat with the same body returns `202` and the original event, with no new
  deliveries.
- A repeat with a different body is rejected, because the client has reused a key
  by mistake.

Two concurrent requests with the same key are safe: Postgres makes the second wait
for the first to commit, then reports the conflict.

- **Pros:**
  - No extra table and no cleanup job. A key is valid for as long as its event
    exists.
  - It fits the existing single-statement ingest: when the conflict means no event
    row is inserted, the fan-out inserts nothing.
  - The same header and behaviour as widely used payment and messaging APIs, so
    clients know how to use it.
- **Cons:**
  - A key can never be reused by the same tenant.
  - Two more columns on `events`, and every ingest with a key does a unique-index
    check.
  - Clients that don't send a key get no protection.

### Option L: `Idempotency-Key` header with expiring keys

The same header, but keys live in their own `idempotency_keys` table with an
`expires_at` (for example 24 h). A cleanup job deletes expired keys.

- **Pros:**
  - Storage for keys stays bounded, and a key can be reused after it expires.
  - The key table could later store the full response for any endpoint, not only
    events.
- **Cons:**
  - A second table to write in the ingest transaction, plus a cleanup job.
  - A client retrying after the key has expired creates a duplicate.

### Option M: Deduplicate on content

No header. Ingest rejects an event whose tenant, type and payload match one accepted
within a recent window.

- **Pros:**
  - Clients don't have to change anything.
- **Cons:**
  - Two real, identical events (two `ping` events, or the same order event sent on
    purpose) are wrongly merged. That's a silent drop of something the client meant
    to send.
  - Needs a payload hash index and a window to tune.

## Proposed defaults (small decisions, open to change)

These follow from the options above but don't need a separate vote.

- **Retry state lives on the row.** A retried failure updates the delivery in the
  claiming transaction: `attempts + 1`, `last_error`, and `next_attempt_at = now() +
  delay`, with `status` staying `pending`.
- **`Retry-After` is honoured** on `429` and `503` when it asks for a longer wait than
  the schedule, up to the schedule's largest delay.
- **The backoff function is pure:** it takes the number of attempts so far (and a
  random source, so tests can fix it) and returns the delay. That's the owner's
  milestone 2 piece, and it's unit-tested without a database.
- **Replay API:** `GET /deliveries?status=dead` lists a tenant's dead deliveries, and
  `POST /deliveries/{id}/replay` replays one. A replay resets `attempts` to 0, so it
  gets the full schedule again.
- **Idempotency key format:** 1–255 printable ASCII characters. `request_hash` is a
  SHA-256 of the canonical JSON of `type` and `payload`, so key order and whitespace
  don't matter. A repeat with a different body returns `422`.

## Questions that would decide this

- When a receiver returns a `4xx`, is it more often a mistake they'll fix, or a final
  "no"?
- How long should a tenant's endpoint be allowed to be down before its deliveries go
  to the DLQ: hours, a day, or a weekend?
- Is a delivery that keeps crashing the worker likely enough that the give-up rule
  needs to catch it?
- Should a client be able to retry an ingest days later with the same key and still
  get no duplicate?

## Decision

_Pending._ Filled in by the project owner: which option for each decision, and why.

## Consequences

To be completed once decided. Whichever options are chosen:

- A new migration, `002_...sql`, changes `deliveries.status` (adding `dead`, retiring
  `failed`) and adds the chosen idempotency columns or table.
- The worker's `record_result` schedules retries and dead-letters deliveries instead
  of marking them `failed`.
- `ingest_event` gains the idempotency path, and `POST /events` gains the header.
- The owner's backoff function and its tests are the first milestone 2 PR, since
  the worker changes call it.
