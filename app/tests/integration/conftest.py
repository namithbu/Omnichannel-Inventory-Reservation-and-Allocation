"""Fixtures for integration tests.

- ``fresh_db``: a brand-new, migrated database used only by this test. In-process service and sweeper
  tests use it, so the replicas' background sweepers (which watch the shared database) cannot interfere
  with exact counts.
- ``world`` / ``shared_world``: isolated test data on the fresh database / on the shared database that the
  running replicas use (for HTTP tests).
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool

from inventory.migrate import apply_migrations
from tests.integration.world import World


@pytest.fixture
def fresh_db(database_url):
    name = f"scratch_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_conninfo(database_url, dbname=name)
    try:
        apply_migrations(url)
        yield url
    finally:
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def world(fresh_db):
    return World(fresh_db)


@pytest.fixture
def shared_world(database_url):
    w = World(database_url)
    try:
        yield w
    finally:
        w.cleanup()


@asynccontextmanager
async def open_pool(url: str, max_size: int = 20, timeout: float = 5.0):
    """A pool configured like the application's (autocommit; transactions only via run_tx)."""
    pool = AsyncConnectionPool(url, min_size=1, max_size=max_size, kwargs={"autocommit": True},
                               timeout=timeout, open=False)
    await pool.open(wait=False)
    try:
        yield pool
    finally:
        await pool.close()
