"""Versioned schema migrations, run once per deployment by the one-shot ``migrate`` container.

Why a separate one-shot container rather than migrating inside each replica at startup:
- exactly one process changes the schema; the replicas start only after it exits successfully
  (compose ``service_completed_successfully``), so no replica ever serves traffic on a half-built schema;
- a failed migration stops the deployment visibly instead of leaving replicas crash-looping.

Safety:
- a Postgres advisory lock serialises concurrent runs (for example two developers, or a manual run while
  the stack starts), so a migration can never be applied twice;
- each migration runs in its own transaction together with its ``schema_migrations`` row: it is applied
  completely or not at all;
- every applied file's SHA-256 is recorded. If a file is edited after being applied, the run fails instead
  of silently leaving databases that disagree. Schema changes go in a new numbered file.

Run: ``python -m inventory.migrate`` (reads ``DATABASE_URL``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

log = logging.getLogger("inventory.migrate")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
ADVISORY_LOCK_KEY = 4_211_001  # arbitrary constant, unique to this application
FILENAME_PATTERN = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")

CREATE_TRACKING_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text        PRIMARY KEY,
    name       text        NOT NULL,
    checksum   text        NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationError(RuntimeError):
    """The migration set or the database's migration history is inconsistent."""


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    sql: str
    checksum: str


def available_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Load ``NNN_name.sql`` files in version order. Any other ``.sql`` file name is an error."""
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        match = FILENAME_PATTERN.match(path.name)
        if not match:
            raise MigrationError(f"migration file name must look like 001_name.sql: {path.name}")
        raw = path.read_bytes()
        migrations.append(Migration(
            version=match.group(1),
            name=path.name,
            sql=raw.decode("utf-8"),
            checksum=hashlib.sha256(raw).hexdigest(),
        ))
    versions = [m.version for m in migrations]
    if len(versions) != len(set(versions)):
        raise MigrationError(f"duplicate migration versions in {directory}: {versions}")
    if not migrations:
        raise MigrationError(f"no migrations found in {directory}")
    return migrations


def latest_version(directory: Path = MIGRATIONS_DIR) -> str:
    return available_migrations(directory)[-1].version


def apply_migrations(conninfo: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every pending migration. Returns the versions applied by this call (empty if up to date)."""
    migrations = available_migrations(directory)
    known_versions = {m.version for m in migrations}

    with psycopg.connect(conninfo, autocommit=True, application_name="migrate") as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_KEY,))
        try:
            conn.execute(CREATE_TRACKING_TABLE)
            applied = dict(conn.execute("SELECT version, checksum FROM schema_migrations").fetchall())

            unknown = sorted(set(applied) - known_versions)
            if unknown:
                # The database is newer than this code. Harmless for additive migrations; worth a warning.
                log.warning("database has migrations this code does not know: %s", unknown)

            newly_applied: list[str] = []
            for migration in migrations:
                recorded = applied.get(migration.version)
                if recorded is not None:
                    if recorded != migration.checksum:
                        raise MigrationError(
                            f"{migration.name} was modified after it was applied "
                            f"(recorded {recorded[:12]}, file {migration.checksum[:12]}); "
                            "put schema changes in a new migration file")
                    continue
                with conn.transaction():
                    conn.execute(migration.sql)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                        (migration.version, migration.name, migration.checksum))
                log.info("applied migration %s", migration.name)
                newly_applied.append(migration.version)
            return newly_applied
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_KEY,))


def _wait_for_database(conninfo: str, timeout_s: float) -> None:
    """Compose already waits for Postgres to be healthy; this covers manual runs and slow first starts."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with psycopg.connect(conninfo, connect_timeout=3):
                return
        except psycopg.OperationalError as exc:
            if time.monotonic() >= deadline:
                raise MigrationError(f"database not reachable after {timeout_s:.0f}s: {exc}") from exc
            log.info("waiting for database ...")
            time.sleep(1)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [migrate] %(message)s")
    conninfo = os.environ.get("DATABASE_URL", "")
    if not conninfo:
        log.error("DATABASE_URL is required")
        return 2
    try:
        _wait_for_database(conninfo, timeout_s=60)
        applied = apply_migrations(conninfo)
    except MigrationError as exc:
        log.error("migration failed: %s", exc)
        return 1
    log.info("schema is up to date (version %s); applied this run: %s",
             latest_version(), ", ".join(applied) or "none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
