-- Initial schema (ADR-004). Lease columns on deliveries come later, with ADR-005.

CREATE TABLE tenants (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    name       text        NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE endpoints (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid        NOT NULL REFERENCES tenants (id),
    url        text        NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Fan-out at ingest selects a tenant's endpoints.
CREATE INDEX endpoints_tenant_id_idx ON endpoints (tenant_id);

CREATE TABLE events (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id  uuid        NOT NULL REFERENCES tenants (id),
    type       text        NOT NULL,
    payload    jsonb       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Deliveries are the queue's jobs (ADR-001): one row per event per endpoint.
CREATE TABLE deliveries (
    id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id        uuid        NOT NULL REFERENCES events (id),
    endpoint_id     uuid        NOT NULL REFERENCES endpoints (id),
    status          text        NOT NULL DEFAULT 'pending'
                                CHECK (status IN ('pending', 'succeeded', 'failed')),
    attempts        integer     NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, endpoint_id)
);

-- What the worker's SKIP LOCKED claim scans: due, pending deliveries.
CREATE INDEX deliveries_pending_next_attempt_at_idx
    ON deliveries (next_attempt_at)
    WHERE status = 'pending';
