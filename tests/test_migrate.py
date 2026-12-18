import asyncio
from pathlib import Path

import psycopg
import pytest

from dispatchd.core.migrate import MigrationError, load_migrations, migrate


def write_migrations(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(exist_ok=True)
    for name, content in files.items():
        (directory / name).write_text(content)
    return directory


async def applied_versions(conninfo: str) -> list[str]:
    async with await psycopg.AsyncConnection.connect(conninfo) as conn:
        cursor = await conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        return [row[0] for row in await cursor.fetchall()]


async def table_exists(conninfo: str, table: str) -> bool:
    async with await psycopg.AsyncConnection.connect(conninfo) as conn:
        cursor = await conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
        row = await cursor.fetchone()
        assert row is not None
        return bool(row[0])


async def test_applies_all_migrations_in_order_on_empty_database(
    empty_database: str, tmp_path: Path
) -> None:
    directory = write_migrations(
        tmp_path / "migrations",
        {
            "002_add_column.sql": "ALTER TABLE things ADD COLUMN label text;",
            "001_create_things.sql": "CREATE TABLE things (id int PRIMARY KEY);",
        },
    )

    applied = await migrate(empty_database, directory)

    assert applied == ["001", "002"]
    assert await applied_versions(empty_database) == ["001", "002"]
    assert await table_exists(empty_database, "things")


async def test_rerun_with_nothing_pending_applies_nothing(
    empty_database: str, tmp_path: Path
) -> None:
    directory = write_migrations(tmp_path / "migrations", {"001_a.sql": "CREATE TABLE a (id int);"})
    await migrate(empty_database, directory)

    assert await migrate(empty_database, directory) == []
    assert await applied_versions(empty_database) == ["001"]


async def test_applies_only_new_migrations(empty_database: str, tmp_path: Path) -> None:
    directory = write_migrations(tmp_path / "migrations", {"001_a.sql": "CREATE TABLE a (id int);"})
    await migrate(empty_database, directory)
    write_migrations(directory, {"002_b.sql": "CREATE TABLE b (id int);"})

    assert await migrate(empty_database, directory) == ["002"]
    assert await applied_versions(empty_database) == ["001", "002"]


async def test_failing_migration_is_rolled_back_and_stops_the_run(
    empty_database: str, tmp_path: Path
) -> None:
    directory = write_migrations(
        tmp_path / "migrations",
        {
            "001_a.sql": "CREATE TABLE a (id int);",
            # The first statement succeeds, the second fails: both must roll back.
            "002_broken.sql": "CREATE TABLE b (id int); SELECT * FROM no_such_table;",
            "003_c.sql": "CREATE TABLE c (id int);",
        },
    )

    with pytest.raises(MigrationError, match=r"002_broken\.sql failed"):
        await migrate(empty_database, directory)

    assert await applied_versions(empty_database) == ["001"]
    assert await table_exists(empty_database, "a")
    assert not await table_exists(empty_database, "b")
    assert not await table_exists(empty_database, "c")


async def test_concurrent_runners_apply_each_migration_once(
    empty_database: str, tmp_path: Path
) -> None:
    # The sleep keeps the first runner inside the migration while the second starts.
    directory = write_migrations(
        tmp_path / "migrations",
        {"001_slow.sql": "SELECT pg_sleep(0.3); CREATE TABLE slow (id int);"},
    )

    results = await asyncio.gather(
        migrate(empty_database, directory), migrate(empty_database, directory)
    )

    assert sorted(results) == [[], ["001"]]
    assert await applied_versions(empty_database) == ["001"]


async def test_edited_migration_is_rejected(empty_database: str, tmp_path: Path) -> None:
    directory = write_migrations(tmp_path / "migrations", {"001_a.sql": "CREATE TABLE a (id int);"})
    await migrate(empty_database, directory)
    (directory / "001_a.sql").write_text("CREATE TABLE a (id bigint);")

    with pytest.raises(MigrationError, match="edited after it was applied"):
        await migrate(empty_database, directory)


def test_misnamed_file_is_rejected(tmp_path: Path) -> None:
    directory = write_migrations(tmp_path / "migrations", {"1_initial.sql": "SELECT 1;"})

    with pytest.raises(MigrationError, match="expected a name like"):
        load_migrations(directory)


def test_duplicate_version_is_rejected(tmp_path: Path) -> None:
    directory = write_migrations(
        tmp_path / "migrations", {"001_a.sql": "SELECT 1;", "001_b.sql": "SELECT 2;"}
    )

    with pytest.raises(MigrationError, match="version 001 is also used by"):
        load_migrations(directory)


def test_packaged_migrations_are_valid() -> None:
    migrations = load_migrations()

    assert [m.version for m in migrations] == sorted(m.version for m in migrations)
