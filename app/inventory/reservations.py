"""Reservations: turn an allocation plan into held stock, safely across replicas (DESIGN §4.2, §7.2).

Concurrency strategy — optimistic planning, conditional apply:
  1. Read a snapshot of sellable stock WITHOUT locks.
  2. Run the allocator on the snapshot (off the event loop: it is CPU-bound).
  3. In ONE transaction: insert the reservation, then for every pick, in (sku, node_id) order, run a
     conditional decrement `... WHERE available - qty >= safety_stock`. Under READ COMMITTED, an UPDATE that
     waited on a row lock re-checks its WHERE clause against the newly committed row, so two buyers can
     never both take the last unit. Any pick that matches 0 rows means the snapshot was stale: the whole
     transaction rolls back (nothing partial survives) and we re-plan on a fresh snapshot.
  Only the (sku, node) rows a plan touches are ever locked: no table lock, no global lock.

Lock order everywhere (DESIGN §7.1): orders -> reservations -> stock rows sorted by (sku, node_id).
"""
from __future__ import annotations

import asyncio
import logging
import random
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from inventory.allocator import Plan, SearchLimits, StockLevel, Unfillable, allocate
from inventory.db import run_tx
from inventory.logs import event, tx_event

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Reserved:
    reservation_id: uuid.UUID
    expires_at: datetime
    plan: Plan
    attempts: int


@dataclass(frozen=True)
class OutOfStock:
    shortfalls: tuple[tuple[str, int], ...]   # (sku, missing units)


@dataclass(frozen=True)
class Contended:
    """Stock exists, but every attempt lost a race for it. Safe for the client to retry."""
    attempts: int


ReserveOutcome = Reserved | OutOfStock | Contended

# Runs inside the reservation's transaction, after the stock is held. Used by the idempotency layer to store
# the response atomically with the hold. If it raises, the whole hold rolls back.
OnHold = Callable[[AsyncConnection, Reserved], Awaitable[None]]


class UnknownSkus(ValueError):
    def __init__(self, skus: Sequence[str]) -> None:
        super().__init__(f"unknown skus: {', '.join(skus)}")
        self.skus = tuple(skus)


class UnknownZone(ValueError):
    def __init__(self, zone: str) -> None:
        super().__init__(f"unknown zone: {zone}")
        self.zone = zone


class StockConflict(Exception):
    """A conditional decrement matched 0 rows: the snapshot the plan was built on is stale."""

    def __init__(self, sku: str, node_id: str) -> None:
        super().__init__(f"stock for ({sku}, {node_id}) changed since the snapshot")
        self.sku, self.node_id = sku, node_id


# ---------------------------------------------------------------------------------------------------------
# Reserve
# ---------------------------------------------------------------------------------------------------------

async def reserve(
    pool: AsyncConnectionPool,
    zone: str,
    lines: Mapping[str, int],
    *,
    ttl_s: int,
    limits: SearchLimits,
    max_attempts: int,
    on_hold: OnHold | None = None,
) -> ReserveOutcome:
    """Hold `lines` for `ttl_s` seconds, or explain why not. All-or-nothing (assumption A6)."""
    await check_references(pool, zone, list(lines))

    for attempt in range(1, max_attempts + 1):
        stock, distances = await load_snapshot(pool, zone, list(lines))
        result = await asyncio.to_thread(allocate, lines, stock, distances, limits)
        if isinstance(result, Unfillable):
            # A normal business outcome (thousands per flash sale): DEBUG, not INFO.
            event(log, "reservation.out_of_stock", "cannot fill the cart from sellable stock", logging.DEBUG,
                  zone=zone, shortfalls=result.shortfalls)
            return OutOfStock(result.shortfalls)
        plan = result

        async def hold(conn: AsyncConnection, plan: Plan = plan, attempt: int = attempt) -> Reserved:
            reservation_id, expires_at = await insert_reservation(conn, zone, plan, ttl_s)
            reserved = Reserved(reservation_id, expires_at, plan, attempt)
            if on_hold is not None:
                await on_hold(conn, reserved)     # idempotency response / order rows: no stock-row locks yet
            await take_stock(conn, plan)          # hot rows locked last, released at COMMIT right after
            return reserved

        try:
            return await run_tx(pool, hold)
        except StockConflict as conflict:
            event(log, "reservation.conflict", "stock changed since the snapshot; re-planning", logging.DEBUG,
                  attempt=attempt, max_attempts=max_attempts, sku=conflict.sku, node_id=conflict.node_id)
            await asyncio.sleep(random.uniform(0, 0.005 * attempt))

    event(log, "reservation.contended", f"gave up after {max_attempts} contended attempts", logging.WARNING,
          zone=zone, attempts=max_attempts)
    return Contended(max_attempts)


async def check_references(pool: AsyncConnectionPool, zone: str, skus: list[str]) -> None:
    """Reject unknown SKUs and zones up front: they are client errors, not stock problems."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT ARRAY(SELECT unnest(%(skus)s::text[]) EXCEPT SELECT sku FROM skus ORDER BY 1),
                   EXISTS (SELECT 1 FROM node_distances WHERE zone_id = %(zone)s)
            """,
            {"skus": skus, "zone": zone},
        )
        unknown, zone_exists = await cur.fetchone()
    if unknown:
        raise UnknownSkus(unknown)
    if not zone_exists:
        raise UnknownZone(zone)


async def load_snapshot(pool: AsyncConnectionPool, zone: str, skus: list[str]
                        ) -> tuple[list[StockLevel], dict[str, int]]:
    """Sellable stock for the requested SKUs at nodes that serve the zone, read without locks.

    A node with no distance to the zone does not deliver there, so it is not a candidate.
    """
    async with pool.connection() as conn:
        cur = await conn.execute(
            """
            SELECT s.sku, s.node_id, s.available, s.safety_stock, d.km
              FROM stock s
              JOIN node_distances d ON d.node_id = s.node_id AND d.zone_id = %s
             WHERE s.sku = ANY(%s) AND s.available > s.safety_stock
            """,
            (zone, skus),
        )
        rows = await cur.fetchall()
    stock = [StockLevel(sku, node, available, safety) for sku, node, available, safety, _ in rows]
    distances = {node: km for _, node, _, _, km in rows}
    return stock, distances


async def apply_plan(conn: AsyncConnection, zone: str, plan: Plan, ttl_s: int) -> tuple[uuid.UUID, datetime]:
    """Insert a HELD reservation and hold every pick. Must run inside a transaction (raises on conflict)."""
    reservation_id, expires_at = await insert_reservation(conn, zone, plan, ttl_s)
    await take_stock(conn, plan)
    return reservation_id, expires_at


async def insert_reservation(conn: AsyncConnection, zone: str, plan: Plan, ttl_s: int) -> tuple[uuid.UUID, datetime]:
    """Write the reservation and its lines. Takes NO lock that blocks another buyer: the lines' foreign-key check
    takes FOR KEY SHARE on the stock rows, which only conflicts with key changes and deletes (none happen)."""
    cur = await conn.execute(
        """
        INSERT INTO reservations (zone_id, status, expires_at)
        VALUES (%s, 'HELD', now() + make_interval(secs => %s))
        RETURNING reservation_id, expires_at
        """,
        (zone, ttl_s),
    )
    reservation_id, expires_at = await cur.fetchone()
    picks = plan.picks()
    async with conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO reservation_lines (reservation_id, sku, node_id, qty) VALUES (%s, %s, %s, %s)",
            [(reservation_id, sku, node_id, qty) for sku, node_id, qty in picks],
        )
    tx_event(log, "reservation.transition", "reservation created -> HELD (stock held)",
             reservation_id=reservation_id, zone=zone, **{"from": None, "to": "HELD"},
             units=sum(q for _, _, q in picks), shipments=plan.shipment_count, quality=plan.quality.value,
             expires_at=expires_at)
    return reservation_id, expires_at


async def take_stock(conn: AsyncConnection, plan: Plan) -> None:
    """The conditional decrements that actually hold the units (raises StockConflict if one no longer fits).

    Hot-SKU handling: callers run this as the LAST statements before COMMIT. The row lock on a hot (sku, node) row
    is then held for one round trip plus the commit, instead of across every later statement of the transaction.
    Correctness is unchanged: the same conditional UPDATE decides, and any failure rolls the whole transaction back.
    """
    for sku, node_id, qty in plan.picks():   # sorted by (sku, node_id): the global lock order for stock rows
        cur = await conn.execute(
            """
            UPDATE stock
               SET available = available - %(qty)s, reserved = reserved + %(qty)s
             WHERE sku = %(sku)s AND node_id = %(node)s AND available - %(qty)s >= safety_stock
            """,
            {"qty": qty, "sku": sku, "node": node_id},
        )
        if cur.rowcount != 1:
            raise StockConflict(sku, node_id)


# ---------------------------------------------------------------------------------------------------------
# Release (used by the expiry sweeper now; by checkout compensation in Phase 7)
# ---------------------------------------------------------------------------------------------------------

async def release_stock(conn: AsyncConnection, reservation_ids: Sequence[uuid.UUID]) -> int:
    """Return the held units of these reservations to available stock. Returns stock rows updated.

    Must run in the SAME transaction that moved the reservations out of HELD/CHECKING_OUT: that state
    change is what guarantees each reservation is released at most once.

    Two traps handled here:
      - Quantities are summed per (sku, node) first. `UPDATE ... FROM` applies only ONE joined row per
        target row, so two reservations on the same row would otherwise release only one of them.
      - Rows are locked in (sku, node_id) order before updating, the same order reservations use, so a
        release and a reservation cannot deadlock on each other.
    """
    ids = list(reservation_ids)
    if not ids:
        return 0
    await conn.execute(
        """
        SELECT 1 FROM stock s
         WHERE (s.sku, s.node_id) IN (SELECT sku, node_id FROM reservation_lines WHERE reservation_id = ANY(%s))
         ORDER BY s.sku, s.node_id
           FOR NO KEY UPDATE
        """,
        (ids,),
    )
    cur = await conn.execute(
        """
        UPDATE stock s
           SET available = s.available + l.qty, reserved = s.reserved - l.qty
          FROM (SELECT sku, node_id, SUM(qty) AS qty
                  FROM reservation_lines WHERE reservation_id = ANY(%s)
                 GROUP BY sku, node_id) l
         WHERE s.sku = l.sku AND s.node_id = l.node_id
        """,
        (ids,),
    )
    return cur.rowcount
