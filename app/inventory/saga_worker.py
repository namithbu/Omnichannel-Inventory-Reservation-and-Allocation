"""Checkout recovery worker: finishes every order whose request handler is gone (DESIGN H4, §7.6).

Runs in every replica. Each pass claims due orders (status active AND lease expired) with FOR UPDATE SKIP
LOCKED, so two replicas never claim the same order at the same time, and takes a fresh lease on them. A worker
that dies mid-recovery simply lets its lease expire; the next claim (on any replica) resumes from the
persisted status. Every step is a status compare-and-set, so a stale worker that overlaps a newer one can
never apply a step twice; provider calls (query, void) are idempotent.

Resolution per status (the worker never sends a charge: it only queries, voids and confirms):
  PAYMENT_PENDING  handler died around the charge        -> PAYMENT_UNKNOWN, then as below
  PAYMENT_UNKNOWN  query the provider (authoritative):
                     CHARGED                              -> PAID -> CONFIRMED
                     DECLINED                             -> PAYMENT_DECLINED (stock released)
                     NOT_FOUND / VOIDED                   -> VOIDING (stock released) -> void -> PAYMENT_FAILED
                     unreachable, < deadline              -> retry later (stock stays held)
                     unreachable, >= deadline             -> VOIDING (stock released; void retried until it lands)
  PAID             charge confirmed, allocation pending   -> CONFIRMED (roll forward)
  VOIDING          void not yet acknowledged              -> void -> PAYMENT_FAILED
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from psycopg import AsyncConnection

from inventory.checkout import (
    ACTIVE_STATUSES, SagaContext, Superseded, begin_voiding, confirm, decline, finish_void, mark_paid,
    mark_unknown_after_crash,
)
from inventory.db import run_tx
from inventory.errors import log_worker_failure
from inventory.logs import event
from inventory.payments import QueryResult, VoidResult

log = logging.getLogger(__name__)

MAX_BACKOFF_S = 15


async def claim_due(ctx: SagaContext) -> list[tuple[uuid.UUID, str, str, int]]:
    """Take a lease on up to `saga_batch_size` orders that need recovery. Returns (order_id, status, ref, attempts)."""
    s = ctx.settings

    async def tx(conn: AsyncConnection):
        cur = await conn.execute(
            """
            WITH due AS (
                SELECT order_id FROM orders
                 WHERE status = ANY(%s) AND lease_until < now()
                 ORDER BY lease_until
                 LIMIT %s
                   FOR UPDATE SKIP LOCKED
            )
            UPDATE orders o
               SET lease_owner = %s, lease_until = now() + make_interval(secs => %s), attempts = o.attempts + 1
              FROM due
             WHERE o.order_id = due.order_id
            RETURNING o.order_id, o.status, o.payment_ref, o.attempts
            """, (list(ACTIVE_STATUSES), s.saga_batch_size, ctx.actor, s.saga_lease_s))
        return await cur.fetchall()
    return await run_tx(ctx.pool, tx)


async def recover(ctx: SagaContext, order_id: uuid.UUID, status: str, payment_ref: str, attempts: int) -> str:
    """Advance one claimed order as far as possible. Returns a short description of what happened."""
    pool, actor = ctx.pool, ctx.actor
    try:
        if status == "PAYMENT_PENDING":
            await run_tx(pool, lambda c: mark_unknown_after_crash(c, order_id, actor))
            status = "PAYMENT_UNKNOWN"

        if status == "PAYMENT_UNKNOWN":
            result = await ctx.payments.query(payment_ref)
            if result is QueryResult.CHARGED:
                await run_tx(pool, lambda c: mark_paid(c, order_id, ("PAYMENT_UNKNOWN",), actor))
                status = "PAID"
            elif result is QueryResult.DECLINED:
                await run_tx(pool, lambda c: decline(c, order_id, ("PAYMENT_UNKNOWN",), actor, None))
                return "declined"
            elif result in (QueryResult.NOT_FOUND, QueryResult.VOIDED):
                await run_tx(pool, lambda c: begin_voiding(c, order_id, actor, f"provider reported {result.value}"))
                status = "VOIDING"
            elif await _past_deadline(ctx, order_id):
                await run_tx(pool, lambda c: begin_voiding(
                    c, order_id, actor, "provider unreachable past the unknown-outcome deadline"))
                status = "VOIDING"
            else:
                await _back_off(ctx, order_id, attempts)
                return "provider unreachable; retry later"

        if status == "PAID":
            await run_tx(pool, lambda c: confirm(c, order_id, actor, None))
            return "confirmed"

        if status == "VOIDING":
            if await ctx.payments.void(payment_ref) is VoidResult.UNREACHABLE:
                await _back_off(ctx, order_id, attempts)
                return "void pending; retry later"
            await run_tx(pool, lambda c: finish_void(c, order_id, actor))
            return "failed (voided)"
        return f"nothing to do for {status}"
    except Superseded as exc:
        return f"superseded: {exc}"


async def _past_deadline(ctx: SagaContext, order_id: uuid.UUID) -> bool:
    async with ctx.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT unknown_since IS NOT NULL AND now() - unknown_since >= make_interval(secs => %s) "
            "FROM orders WHERE order_id = %s", (ctx.settings.unknown_deadline_s, order_id))
        row = await cur.fetchone()
    return bool(row and row[0])


async def _back_off(ctx: SagaContext, order_id: uuid.UUID, attempts: int) -> None:
    delay = min(2 ** min(attempts, 4), MAX_BACKOFF_S)
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE orders SET lease_until = now() + make_interval(secs => %s) "
                           "WHERE order_id = %s AND lease_owner = %s", (delay, order_id, ctx.actor))


async def release_own_leases(pool, actors: tuple[str, ...]) -> int:
    """On graceful shutdown: expire the leases this process holds, so another process resumes them at once."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "UPDATE orders SET lease_until = now() WHERE lease_owner = ANY(%s) AND status = ANY(%s) "
            "AND lease_until > now()", (list(actors), list(ACTIVE_STATUSES)))
        return cur.rowcount


async def recover_once(ctx: SagaContext) -> list[str]:
    """One pass: claim a batch and recover the orders concurrently. Returns one outcome per claimed order."""
    claimed = await claim_due(ctx)
    if not claimed:
        return []
    results = await asyncio.gather(*[recover(ctx, *row) for row in claimed], return_exceptions=True)
    outcomes = []
    for (order_id, status, _, attempts), result in zip(claimed, results):
        if isinstance(result, BaseException):
            # The lease expires and the order is retried (here or on another replica).
            log_worker_failure(log, "recovery", result, ctx.settings.saga_lease_s, order_id=order_id,
                               status=status, actor=ctx.actor)
            outcomes.append(f"error: {type(result).__name__}")
        else:
            event(log, "recovery.outcome", f"recovered order from {status}: {result}", order_id=order_id,
                  status=status, outcome=result, attempt=attempts, actor=ctx.actor)
            outcomes.append(result)
    return outcomes


async def run_saga_worker(ctx: SagaContext) -> None:
    """Recover forever. Never dies on errors: logs, backs off, resumes when the database is back."""
    s = ctx.settings
    delay = s.saga_interval_s
    while True:
        try:
            outcomes = await recover_once(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background loop must survive any failure
            delay = min(max(delay, s.saga_interval_s) * 2, 30.0)
            log_worker_failure(log, "recovery", exc, delay, actor=ctx.actor)
            await asyncio.sleep(delay)
            continue
        delay = s.saga_interval_s
        if len(outcomes) < s.saga_batch_size:
            await asyncio.sleep(s.saga_interval_s)
