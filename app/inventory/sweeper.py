"""Reservation expiry sweeper (DESIGN §7.5, §7.6).

Every replica runs one sweeper loop. Coordination happens entirely in Postgres:
  - `FOR UPDATE SKIP LOCKED` hands each replica a disjoint batch of due reservations;
  - the HELD -> EXPIRED update and the stock release are ONE transaction, so a crash at any point either
    expires-and-releases a reservation completely or not at all, and a later sweep retries it;
  - a reservation is released only by the transaction that moved it out of HELD, so it can never be
    released twice, no matter how many sweepers run.

Expiry is decided by database time (`now()`), never by a replica's clock (assumption A7). Checkout (Phase 7)
moves a reservation HELD -> CHECKING_OUT with a guard on `expires_at > now()`; the sweeper only touches
HELD rows, so the two can never both win.
"""
from __future__ import annotations

import asyncio
import logging

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from inventory.db import run_tx
from inventory.errors import log_worker_failure
from inventory.logs import tx_event
from inventory.reservations import release_stock

log = logging.getLogger(__name__)

MAX_BACKOFF_S = 30.0


async def sweep_expired(pool: AsyncConnectionPool, batch_size: int) -> int:
    """Expire one batch of due reservations and release their stock. Returns how many were expired."""

    async def expire_batch(conn: AsyncConnection) -> int:
        cur = await conn.execute(
            """
            WITH due AS (
                SELECT reservation_id
                  FROM reservations
                 WHERE status = 'HELD' AND expires_at < now()
                 ORDER BY expires_at
                 LIMIT %s
                   FOR UPDATE SKIP LOCKED
            )
            UPDATE reservations r
               SET status = 'EXPIRED', updated_at = now()
              FROM due
             WHERE r.reservation_id = due.reservation_id
            RETURNING r.reservation_id
            """,
            (batch_size,),
        )
        expired = [row[0] for row in await cur.fetchall()]
        await release_stock(conn, expired)
        if expired:
            tx_event(log, "reservation.expired", f"{len(expired)} reservation(s) HELD -> EXPIRED (stock returned)",
                     count=len(expired), reservation_ids=expired, **{"from": "HELD", "to": "EXPIRED"})
        return len(expired)

    return await run_tx(pool, expire_batch)


async def run_sweeper(pool: AsyncConnectionPool, *, interval_s: float, batch_size: int) -> None:
    """Sweep forever. Never dies on database errors: logs, backs off, and resumes when the DB is back."""
    delay = interval_s
    while True:
        try:
            expired = await sweep_expired(pool, batch_size)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background loop must survive any failure
            delay = min(max(delay, interval_s) * 2, MAX_BACKOFF_S)
            log_worker_failure(log, "sweeper", exc, delay)
            await asyncio.sleep(delay)
            continue
        delay = interval_s
        if expired == batch_size:
            continue          # more are probably due: drain without waiting
        await asyncio.sleep(interval_s)
