# ADR-007: API keys and webhook signing

- **Status:** Proposed
- **Date:** 2026-12-18

## Context

Milestone 3 closes the two security gaps that milestones 1 and 2 leave open:

- **Inbound: who is calling the API.** ADR-004 identifies the tenant with an
  `X-Tenant-ID` header and no check at all, so anyone who knows or guesses a tenant
  ID can act as that tenant, and `POST /tenants` is open to anyone. ADR-004 made this
  temporary: a single FastAPI dependency (`current_tenant` in `dispatchd.api.deps`)
  resolves the tenant for every tenant-scoped route, and milestone 3 replaces only
  that dependency. ADR-004 also left open who may call `POST /tenants` once keys
  exist.
- **Outbound: proving a webhook came from dispatchd.** Today a receiver can't tell a
  real delivery from a forged `POST` to its endpoint. Deliveries need a signature the
  receiver can verify, and a timestamp so a captured request can't be replayed later.

What's already fixed:

- **The worker sends exact bytes.** `request_body` serialises the event once, as
  compact JSON, and sends those bytes. A signature computed over them is what the
  receiver gets. Receivers must verify the raw body before parsing it.
- **Each delivery carries stable IDs.** `Dispatchd-Event-Id` stays the same across
  retries (ADR-006), and receivers dedupe on it (ADR-001).
- **Endpoint IDs are server-generated UUIDs** (ADR-004), so a scheme that signs the
  endpoint ID can rely on them.

Three questions are open:

1. **What an API key looks like** and how it's stored and checked.
2. **Who can create tenants.**
3. **How deliveries are signed.**

The signing function is the project owner's milestone 3 piece. This ADR decides the
scheme, and that PR writes it.

## Decision 1: API key format and storage

In every option the client sends `Authorization: Bearer <key>`, and a tenant can
hold several keys at once, so a key can be rotated without downtime.

### Option A: Opaque random key, stored as a SHA-256 hash

A key is a fixed prefix plus 32 random bytes, for example `dsp_` and 43 URL-safe
base64 characters. It's shown once, when created. The database stores its SHA-256
hash under a unique index, plus the first few characters in clear so the key can be
recognised in a list. A request is authenticated by hashing the key it sent and
looking that hash up.

- **Pros:**
  - One indexed lookup per request, with no secret at rest. A leaked database
    doesn't leak usable keys.
  - A fast hash is safe here because the key is random: 256 bits of entropy can't
    be brute-forced, unlike a human-chosen password.
  - The prefix lets secret scanners (and people) spot a leaked key in code or logs.
  - No new dependency: `secrets` and `hashlib` are in the standard library.
- **Cons:**
  - A lost key can't be shown again. The tenant has to create a new one.
  - Keys never expire on their own. A leaked key works until someone revokes it.

### Option B: Key ID plus secret, checked with a slow hash

A key has two parts, such as `dsp_<key_id>_<secret>`. The API looks the row up by
`key_id` and checks the secret against an Argon2id hash.

- **Pros:**
  - The key ID can appear in logs, audit records and the dashboard on its own.
  - A slow hash is the textbook defence for stored credentials, which reviewers may
    expect to see.
- **Cons:**
  - A slow hash on every request costs tens of milliseconds of CPU, which shows up
    directly in ingest latency and the milestone 5 load test. Caching verified keys
    to avoid that brings its own invalidation problem.
  - The slow hash protects nothing extra when the secret is random. It's built for
    guessable passwords.
  - A new dependency (`argon2-cffi`) and a key format to parse.

### Option C: Signed tokens (JWT)

The API issues tokens signed with a server key. A request is authenticated by
checking the signature and expiry, with no database lookup.

- **Pros:**
  - No database read to authenticate a request.
  - Expiry is built into the token.
- **Cons:**
  - Revoking a token before it expires needs a denylist, which is a database lookup
    again.
  - Rotating the server's signing key invalidates every tenant's tokens at once,
    unless several keys are supported.
  - Long tokens, a new dependency, and a well-known list of JWT pitfalls (algorithm
    confusion, unchecked `alg`) to defend against. All of that is for a server-to-
    server API where a lookup is cheap.

## Decision 2: Who can create tenants

`POST /tenants` returns the new tenant and its first API key.

### Option X: An admin token from configuration

`POST /tenants` requires `Authorization: Bearer <admin token>`, where the token is
set with `DISPATCHD_ADMIN_TOKEN`. If the setting is empty, the route is disabled.

- **Pros:**
  - The API keeps one way to do everything, and the smoke test and load test can
    create tenants over HTTP.
  - Small to build: a constant-time comparison with one configured value.
- **Cons:**
  - One shared secret with full power. It has to be kept out of logs and rotated by
    redeploying.
  - Two kinds of bearer token on one API, which the auth code has to keep apart.

### Option Y: A command-line tool only

`POST /tenants` is removed. Tenants are created with a command, such as
`dispatchd-admin create-tenant acme`, run wherever the database is reachable.

- **Pros:**
  - No admin credential exposed to the network at all.
  - Mirrors how `dispatchd-migrate` already runs as an operator task.
- **Cons:**
  - The smoke test, the load test and demos need a shell on the database's network
    (for example `docker compose run`) instead of an HTTP call.
  - Removes a route that exists today, which changes the README and the smoke test.

### Option Z: Open sign-up

Anyone can call `POST /tenants` and receive a tenant and its first key, as now.

- **Pros:**
  - The easiest demo: one `curl` and you have a working tenant.
- **Cons:**
  - Anyone can create unlimited tenants and use the service to send traffic to any
    URL. A deployed instance (milestone 5) would need rate limits and abuse controls
    before it's safe.

## Decision 3: How deliveries are signed

In every option a delivery carries a timestamp and a signature over the timestamp
and the exact body bytes, and receivers reject timestamps outside a tolerance (for
example five minutes) to stop replays.

### Option S: Our own HMAC-SHA256 scheme

Each endpoint gets its own random signing secret. Every delivery carries a
`Dispatchd-Timestamp` header (unix seconds) and a `Dispatchd-Signature` header of
`v1=<hex HMAC-SHA256 of "{timestamp}.{body}">`. During a secret rotation both
signatures are sent, separated by a space.

- **Pros:**
  - Header names match the `Dispatchd-*` headers already sent.
  - The whole scheme fits in a paragraph of docs and a few lines of verification
    code in any language.
  - The same shape as the schemes long used by large payment and developer
    platforms, so receivers have seen it before.
- **Cons:**
  - A scheme of our own: receivers write their verification by hand, and every
    detail (encoding, separator, version tag) is ours to document and keep stable.
  - The event ID isn't part of what's signed, so the signature doesn't bind the
    dedupe key the receiver relies on.

### Option T: Follow the Standard Webhooks spec (symmetric)

Implement the [Standard Webhooks
spec](https://github.com/standard-webhooks/standard-webhooks/blob/main/spec/standard-webhooks.md).
Every delivery carries `webhook-id` (our event ID, stable across retries),
`webhook-timestamp` (unix seconds) and `webhook-signature`, a space-separated list
of `v1,<base64 HMAC-SHA256 of "{id}.{timestamp}.{body}">`. Each endpoint gets a
random 24–64 byte secret, shown to the tenant as `whsec_` plus base64.

- **Pros:**
  - Receivers can verify with the spec's existing libraries instead of writing
    their own, and the spec already covers rotation (several signatures in one
    header) and replay protection.
  - The message ID is signed, so the dedupe key can't be swapped by an attacker.
  - An interview-friendly choice: "we followed the industry spec" rather than "we
    designed our own crypto format".
- **Cons:**
  - The spec fixes header names and formats. `Dispatchd-Event-Id` becomes
    `webhook-id` (or both are sent for a while).
  - We have to match the spec exactly, including base64 handling and the `whsec_`
    format, and test against its published examples.

### Option U: Asymmetric signatures (Standard Webhooks `v2a`, Ed25519)

dispatchd holds one Ed25519 key pair per environment and publishes the public key.
Each delivery is signed over `{endpoint_id}.{id}.{timestamp}.{body}`, following the
spec's `v2a` scheme. The endpoint ID is included so a delivery can't be replayed to
a different endpoint that trusts the same key.

- **Pros:**
  - Receivers hold only a public key, so a leak on their side can't be used to
    forge deliveries.
  - No per-endpoint secrets to generate, store or rotate in our database.
- **Cons:**
  - One private key signs for every tenant. Losing or rotating it affects everyone
    at once, and it should really live in a KMS, which is milestone 5 territory.
  - Fewer receivers know how to verify Ed25519, and it needs the `cryptography`
    dependency.
  - Larger signatures, and more to explain than an HMAC.

## Comparison

| | S: Own HMAC | T: Standard Webhooks (HMAC) | U: Standard Webhooks `v2a` (Ed25519) |
|---|---|---|---|
| Secret on the receiver's side | Per-endpoint shared secret | Per-endpoint shared secret | Public key only |
| Secret stored by dispatchd | Per endpoint | Per endpoint | One private key |
| Receivers can use a library | No | Yes | Yes |
| Event ID covered by the signature | No | Yes | Yes |
| Rotation | Two signatures in the header | Two signatures in the header (spec) | Rotating the key pair affects all tenants |
| New dependency | None | None | `cryptography` |

## Proposed defaults (small decisions, open to change)

- **Key management routes:** `POST /api-keys` creates a key and returns it once,
  `GET /api-keys` lists keys (prefix, created time, never the key itself), and
  `DELETE /api-keys/{id}` revokes one. A tenant can't revoke its last key.
- **Auth failures** all return `401` with the same message, whatever went wrong, so
  responses don't reveal whether a key exists. `X-Tenant-ID` is removed.
- **Signing secrets are per endpoint.** They're generated when the endpoint is
  created, returned in the `POST /endpoints` response, and readable again from
  `GET /endpoints/{id}/secret`. `POST /endpoints/{id}/rotate-secret` sends both the
  old and new signatures for 24 hours.
- **Signing secrets are stored as-is** in the database, because the worker needs
  them to sign. Encrypting them at rest is left for the deploy ADR, since it needs a
  key held outside the database.
- **The signing function is pure:** it takes the secret, the IDs, the timestamp and
  the body bytes and returns the header value. That's the owner's milestone 3 piece.
  It's tested against fixed vectors (and the spec's examples if T or U is chosen).

## Questions that would decide this

- Is extra CPU per request (Option B) worth it when keys are random, given the
  milestone 5 load test?
- Should the smoke test and load test create tenants over HTTP (Option X), or is a
  `docker compose run` step acceptable (Option Y)?
- How much is "receivers can use an existing library" worth against keeping the
  current `Dispatchd-*` headers?
- Is a deployed instance something strangers can reach, which would rule out open
  sign-up?

## Decision

_Pending._ Filled in by the project owner: which option for each decision, and why.

## Consequences

To be completed once decided. Whichever options are chosen:

- A new migration adds an `api_keys` table and the signing secret column (or the
  configured key pair).
- `current_tenant` reads `Authorization` instead of `X-Tenant-ID`. No other route
  changes (ADR-004).
- Every test, the smoke test, and the README switch from `X-Tenant-ID` to keys.
- The worker signs each attempt just before sending it, so the timestamp is fresh on
  every retry.
