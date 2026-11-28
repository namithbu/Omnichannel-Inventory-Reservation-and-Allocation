"""Database access: the connection pool and the one transaction helper every write path uses.

Rules (docs/DESIGN.md §7.1):
- Connections are in autocommit mode; a transaction exists only inside ``run_tx``. Nothing can leave a
  transaction open by accident, and no transaction can span an HTTP call unless written to.
- Isolation is READ COMMITTED (the Postgres default). Correctness comes from conditional writes and CHECK
  constraints, not from snapshot isolation.
- Deadlocks and serialization failures are retried with jittered exponential backoff. They should be rare
  because every transaction locks rows in one global order, but they are not impossible.
"""
from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from psycopg import AsyncConnection, errors
from psycopg_pool import AsyncConnectionPool

from inventory.config import Settings
from inventory.logs import begin_tx_events, end_tx_events

log = logging.getLogger(__name__)

T = TypeVar("T")

RETRYABLE_ERRORS: tuple[type[Exception], ...] = (errors.DeadlockDetected, errors.SerializationFailure)


def create_pool(settings: Settings) -> AsyncConnectionPool:
    """Build (but do not open) the replica's pool.

    ``application_name`` is set to the replica id, so ``pg_stat_activity`` shows which replica owns each
    connection. ``statement_timeout`` bounds any single statement, so a stuck query cannot hold row locks
    forever. ``check`` costs one local round trip per checkout and buys immediate recovery after a
    database restart.
    """
    return AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        kwargs={
            "autocommit": True,
            "application_name": settings.replica_id,
            "connect_timeout": settings.db_connect_timeout_s,
            "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
        },
        timeout=settings.db_pool_timeout_s,  # max wait for a free connection before PoolTimeout
        # Verify a connection before handing it out. Without this, after a database restart every pooled
        # connection is dead and the next few requests fail one by one while the pool discards them.
        check=AsyncConnectionPool.check_connection,
        name=f"pool-{settings.replica_id}",
        open=False,
    )


async def run_tx(
    pool: AsyncConnectionPool,
    fn: Callable[[AsyncConnection], Awaitable[T]],
    *,
    attempts: int = 5,
    base_delay: float = 0.01,
) -> T:
    """Run ``fn(conn)`` inside one transaction; retry the whole transaction on deadlock/serialization errors.

    ``fn`` must be safe to re-run from the start: a retried attempt sees none of the failed attempt's writes,
    because the failed transaction was rolled back.
    """
    for attempt in range(1, attempts + 1):
        token = begin_tx_events()          # events logged by fn are held until the commit succeeds
        committed = False
        try:
            async with pool.connection() as conn:
                async with conn.transaction():
                    result = await fn(conn)
            committed = True
            return result
        except RETRYABLE_ERRORS as exc:
            if attempt == attempts:
                log.error("transaction failed after %d attempts: %s", attempts, type(exc).__name__)
                raise
            delay = random.uniform(0, base_delay * 2**attempt)
            log.warning("transaction attempt %d hit %s; retrying in %.3fs",
                        attempt, type(exc).__name__, delay)
            await asyncio.sleep(delay)
        finally:
            end_tx_events(token, committed)
    raise AssertionError("unreachable")  # the loop always returns or raises


async def read_snapshot(pool: AsyncConnectionPool, fn: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """Run read queries in one REPEATABLE READ, READ ONLY transaction.

    - One snapshot for all queries: a response combining a reservation, its order and its shipments can never
      mix states from before and after a concurrent saga step (those steps change several rows at once).
    - READ ONLY: Postgres rejects any write, so a read endpoint cannot modify state even by mistake.
    - A read-only transaction takes no row locks and cannot fail with a serialization error, so it never
      blocks or disturbs the write paths.
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            return await fn(conn)
