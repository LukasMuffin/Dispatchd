import psycopg
import pytest


async def test_initial_migration_creates_the_tables(migrated_database: str) -> None:
    async with await psycopg.AsyncConnection.connect(migrated_database) as conn:
        cursor = await conn.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = 'public' ORDER BY table_name"
        )
        tables = [row[0] for row in await cursor.fetchall()]

    assert tables == ["deliveries", "endpoints", "events", "schema_migrations", "tenants"]


async def test_delivery_is_unique_per_event_and_endpoint(migrated_database: str) -> None:
    async with await psycopg.AsyncConnection.connect(migrated_database) as conn:
        cursor = await conn.execute(
            "WITH t AS (INSERT INTO tenants (name) VALUES ('acme') RETURNING id),"
            " e AS (INSERT INTO endpoints (tenant_id, url)"
            "       SELECT id, 'https://example.com/hook' FROM t RETURNING id),"
            " ev AS (INSERT INTO events (tenant_id, type, payload)"
            "        SELECT id, 'order.created', '{}' FROM t RETURNING id)"
            " SELECT ev.id, e.id FROM ev, e"
        )
        row = await cursor.fetchone()
        assert row is not None
        insert = "INSERT INTO deliveries (event_id, endpoint_id) VALUES (%s, %s)"
        await conn.execute(insert, row)

        with pytest.raises(psycopg.errors.UniqueViolation):
            await conn.execute(insert, row)


async def test_delivery_status_is_restricted(migrated_database: str) -> None:
    async with await psycopg.AsyncConnection.connect(migrated_database) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            await conn.execute(
                "WITH t AS (INSERT INTO tenants (name) VALUES ('acme') RETURNING id),"
                " e AS (INSERT INTO endpoints (tenant_id, url)"
                "       SELECT id, 'https://example.com/hook' FROM t RETURNING id),"
                " ev AS (INSERT INTO events (tenant_id, type, payload)"
                "        SELECT id, 'order.created', '{}' FROM t RETURNING id)"
                " INSERT INTO deliveries (event_id, endpoint_id, status)"
                " SELECT ev.id, e.id, 'sent' FROM ev, e"
            )
