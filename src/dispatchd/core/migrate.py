"""Forward-only SQL migration runner (ADR-003).

Migrations are numbered `.sql` files in `dispatchd/core/migrations/`, named like
`001_initial.sql`. The runner applies the pending ones in order, each in its own
transaction, and records each one in `schema_migrations` in that same transaction.
A Postgres advisory lock makes concurrent runners wait for each other instead of
applying the same migration twice.

Run with: dispatchd-migrate
"""

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

from dispatchd.core.config import get_settings
from dispatchd.core.logging import configure_logging

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

# Arbitrary constant shared by every runner. Only dispatchd-migrate uses this lock.
ADVISORY_LOCK_KEY = 7_291_034_118

_FILENAME = re.compile(r"^(?P<version>\d{3})_(?P<name>[a-z0-9_]+)\.sql$")

_CREATE_TABLE = b"""
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text        PRIMARY KEY,
    name       text        NOT NULL,
    checksum   text        NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationError(Exception):
    """A migration file is invalid, was edited after being applied, or failed to run."""


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    path: Path
    sql: bytes

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql).hexdigest()


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Read every migration file in `directory`, sorted by version.

    Every `.sql` file must match `NNN_name.sql`, and versions must be unique, so a
    misnamed file fails loudly instead of being skipped.
    """
    migrations: list[Migration] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _FILENAME.match(path.name)
        if match is None:
            raise MigrationError(f"{path.name}: expected a name like 001_short_name.sql")
        version = match["version"]
        if version in seen:
            raise MigrationError(
                f"{path.name}: version {version} is also used by {seen[version].name}"
            )
        seen[version] = path
        migrations.append(Migration(version, match["name"], path, path.read_bytes()))
    return migrations


async def migrate(conninfo: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the versions applied by this call."""
    migrations = load_migrations(directory)
    applied_now: list[str] = []

    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
        # Session-level lock: held across the per-migration transactions below, and
        # released automatically if this process dies and the connection closes.
        await conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        try:
            await conn.execute(_CREATE_TABLE)
            cursor = await conn.execute("SELECT version, checksum FROM schema_migrations")
            applied = {version: checksum for version, checksum in await cursor.fetchall()}

            for migration in migrations:
                recorded = applied.get(migration.version)
                if recorded is not None:
                    if recorded != migration.checksum:
                        raise MigrationError(
                            f"{migration.path.name} was edited after it was applied. "
                            "Applied migrations must not change: add a new migration instead."
                        )
                    continue

                logger.info("applying migration %s", migration.path.name)
                try:
                    async with conn.transaction():
                        await conn.execute(migration.sql)
                        await conn.execute(
                            "INSERT INTO schema_migrations (version, name, checksum)"
                            " VALUES (%s, %s, %s)",
                            (migration.version, migration.name, migration.checksum),
                        )
                except psycopg.Error as exc:
                    raise MigrationError(f"{migration.path.name} failed: {exc}") from exc
                applied_now.append(migration.version)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))

    if applied_now:
        logger.info("applied %d migration(s)", len(applied_now))
    else:
        logger.info("database is up to date")
    return applied_now


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        asyncio.run(migrate(settings.database_url))
    except MigrationError as exc:
        logger.error("%s", exc)
        raise SystemExit(1) from exc
    except psycopg.OperationalError as exc:
        logger.error("could not connect to the database: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
