"""Checkout saga: confirm reservation -> charge -> allocate -> confirm order (DESIGN §4.2, §6.2, H2, H4).

Shape of the saga
-----------------
  START     (1 transaction)  reservation HELD -> CHECKING_OUT (only if not expired); order PAYMENT_PENDING with
                             payment_ref = order_id and a lease; idempotency key linked to the order.
                             From here on the sweeper cannot touch the reservation and the key cannot be taken
                             over: the order's saga owns both.
  CHARGE    (no transaction) POST /charges, 2 s timeout. Never inside a DB transaction.
  RESOLVE   (1 transaction each, compare-and-set on the order status)
              CHARGED  -> PAID -> CONFIRMED  (reserved -> sold, shipments, reservation CONSUMED)
              DECLINED -> PAYMENT_DECLINED   (stock released, reservation RELEASED)
              unknown  -> PAYMENT_UNKNOWN    (nothing released; the recovery worker queries the provider)

The charge is the pivot: before a successful charge, failures roll BACKWARD (release stock, void); after it,
they roll FORWARD (confirm). Confirmation cannot fail for lack of stock: the units were held at reservation.

Every transition locks the order row and checks its current status first (lock order: order -> reservation ->
stock rows sorted by (sku, node_id), DESIGN §7.1). If another actor (the recovery worker on any replica) has
already moved the order, the transition raises Superseded and changes nothing; the request handler then
returns whatever response that actor stored for the idempotency key.

Responses: a handler stores its response with its idempotency claim (owner-token guarded) in the same
transaction as the state change. The recovery worker stores the final response only for keys that never got
one (a handler that died). The first response a client received is permanent, including a 202.
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import uuid
from collections import defaultdict
from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from inventory import idempotency
from inventory.allocator import SearchLimits
from inventory.config import Settings
from inventory.db import run_tx
from inventory.logs import event, tx_event
from inventory.idempotency import Claim, LostOwnership, StoredResponse
from inventory.payments import ChargeResult, PaymentClient
from inventory.reservations import (
    Contended, OutOfStock, Reserved, UnknownSkus, UnknownZone, release_stock, reserve,
)
from inventory.reservations_api import ApiResponse, dumps

log = logging.getLogger(__name__)

ENDPOINT = "POST /checkout"
ACTIVE_STATUSES = ("PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID", "VOIDING")


class Superseded(Exception):
    """The order is no longer in the status this step expected: another actor already progressed it."""


class ReservationNotFound(Exception):
    pass


class ReservationNotActive(Exception):
    def __init__(self, status: str, expired: bool) -> None:
        super().__init__(f"reservation is {status}{' (expired)' if expired else ''}")
        self.status, self.expired = status, expired


@dataclass(frozen=True)
class CheckoutRequest:
    card_token: str
    reservation_id: uuid.UUID | None = None
    zone: str | None = None
    lines: dict[str, int] | None = None

    def canonical(self) -> dict:
        """Request identity for idempotency (same normalisation as reservations)."""
        if self.reservation_id is not None:
            return {"reservation_id": str(self.reservation_id), "card_token": self.card_token}
        return {"zone": self.zone, "lines": sorted((self.lines or {}).items()), "card_token": self.card_token}


@dataclass(frozen=True)
class SagaContext:
    pool: AsyncConnectionPool
    settings: Settings
    payments: PaymentClient
    actor: str                       # e.g. "app1/checkout" or "app2/recovery"; recorded in order_events


@dataclass(frozen=True)
class StartedOrder:
    order_id: uuid.UUID
    reservation_id: uuid.UUID
    amount_minor: int
    payment_ref: str


# ---------------------------------------------------------------------------------------------------------
# Request handler flow
# ---------------------------------------------------------------------------------------------------------

async def process_checkout(ctx: SagaContext, key: str, req: CheckoutRequest, fault: str | None = None) -> ApiResponse:
    """Run checkout at most once per idempotency key. Raises KeyReused / StillInProgress for the route."""
    s = ctx.settings
    request_hash = idempotency.fingerprint(ENDPOINT, req.canonical())
    while True:
        state = await idempotency.begin(ctx.pool, ENDPOINT, key, request_hash,
                                        lease_s=s.idempotency_lease_s, wait_s=s.idempotency_wait_s)
        if isinstance(state, StoredResponse):
            return ApiResponse(state.status_code, state.body, {"Idempotent-Replayed": "true"})
        claim = state
        if claim.took_over:
            event(log, "idempotency.takeover", "previous owner's claim expired before an order existed; re-running",
                  logging.WARNING, endpoint=ENDPOINT, idem_key=key)
        progress = {"started": False}
        try:
            return await _run(ctx, claim, req, fault, progress)
        except (LostOwnership, Superseded) as exc:
            # Someone else holds the outcome now (the recovery worker, or a newer key owner). Report what they
            # stored instead of our own view, so every caller with this key gets the same answer.
            event(log, "idempotency.deferred", "another actor holds this checkout's outcome; returning its answer",
                  endpoint=ENDPOINT, idem_key=key, reason=type(exc).__name__)
            continue
        except BaseException:
            if not progress["started"]:
                # Nothing was committed: free the key so a retry runs again immediately.
                with contextlib.suppress(Exception):
                    await idempotency.release(ctx.pool, claim)
            # Otherwise the order exists and its saga (recovery worker) will finish it and store the answer.
            raise


async def _run(ctx: SagaContext, claim: Claim, req: CheckoutRequest, fault: str | None, progress: dict) -> ApiResponse:
    s = ctx.settings
    if req.reservation_id is not None:
        try:
            order = await run_tx(ctx.pool, lambda conn: start_checkout(
                conn, claim, req.reservation_id, req.card_token, ctx.actor, s.saga_lease_s))
        except ReservationNotFound:
            return await _decided(ctx, claim, 404, {"error": "RESERVATION_NOT_FOUND",
                                                    "reservation_id": str(req.reservation_id)})
        except ReservationNotActive as exc:
            return await _decided(ctx, claim, 409, {"error": "RESERVATION_NOT_ACTIVE",
                                                    "reservation_id": str(req.reservation_id),
                                                    "reservation_status": exc.status, "expired": exc.expired})
    else:
        started: dict[str, StartedOrder] = {}

        async def on_hold(conn: AsyncConnection, reserved: Reserved) -> None:
            # Inline checkout: the reservation, the order and the key link commit together.
            await conn.execute("UPDATE reservations SET status = 'CHECKING_OUT', updated_at = now() "
                               "WHERE reservation_id = %s AND status = 'HELD'", (reserved.reservation_id,))
            tx_event(log, "reservation.transition", "reservation HELD -> CHECKING_OUT",
                     reservation_id=reserved.reservation_id, **{"from": "HELD", "to": "CHECKING_OUT"}, actor=ctx.actor)
            started["order"] = await _create_order(conn, claim, reserved.reservation_id, req.card_token,
                                                   ctx.actor, s.saga_lease_s)
        try:
            outcome = await reserve(ctx.pool, req.zone, req.lines,
                                    ttl_s=s.reservation_ttl_s,
                                    limits=SearchLimits(s.alloc_max_shipments, s.alloc_budget),
                                    max_attempts=s.reserve_max_attempts, on_hold=on_hold)
        except UnknownSkus as exc:
            return await _decided(ctx, claim, 422, {"error": "UNKNOWN_SKU", "skus": list(exc.skus)})
        except UnknownZone as exc:
            return await _decided(ctx, claim, 422, {"error": "UNKNOWN_ZONE", "zone": exc.zone})
        if isinstance(outcome, OutOfStock):
            return await _decided(ctx, claim, 409, {
                "error": "OUT_OF_STOCK",
                "shortfalls": [{"sku": sku, "missing": m} for sku, m in outcome.shortfalls]})
        if isinstance(outcome, Contended):
            await idempotency.release(ctx.pool, claim)      # transient: not this key's permanent answer
            return ApiResponse(409, dumps({"error": "STOCK_CONTENDED", "attempts": outcome.attempts}),
                               {"Retry-After": "1"})
        order = started["order"]

    progress["started"] = True
    _maybe_crash(fault, "after_order_created")

    result = await ctx.payments.charge(order.payment_ref, order.amount_minor, req.card_token)
    _maybe_crash(fault, "after_charge")

    if result is ChargeResult.CHARGED:
        await run_tx(ctx.pool, lambda conn: mark_paid(conn, order.order_id, ("PAYMENT_PENDING",), ctx.actor))
        _maybe_crash(fault, "after_paid")
        return await run_tx(ctx.pool, lambda conn: confirm(conn, order.order_id, ctx.actor, claim))
    if result is ChargeResult.DECLINED:
        return await run_tx(ctx.pool, lambda conn: decline(conn, order.order_id, ("PAYMENT_PENDING",),
                                                           ctx.actor, claim))
    return await run_tx(ctx.pool, lambda conn: mark_unknown(conn, order.order_id, ctx.actor, claim))


async def _decided(ctx: SagaContext, claim: Claim, status_code: int, content: dict) -> ApiResponse:
    body = dumps(content)
    await idempotency.complete(ctx.pool, claim, status_code, body)
    return ApiResponse(status_code, body, {})


def _maybe_crash(fault: str | None, point: str) -> None:
    """Test-only fault injection (FAULT_INJECTION=1 and an X-Fault header): die like `kill -9` at a saga step."""
    if fault == point:
        event(log, "app.fault_injected", f"fault injection: SIGKILL at {point}", logging.CRITICAL, point=point)
        os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))


# ---------------------------------------------------------------------------------------------------------
# Saga steps (each runs inside one transaction; shared by the request handler and the recovery worker)
# ---------------------------------------------------------------------------------------------------------

async def start_checkout(conn: AsyncConnection, claim: Claim, reservation_id: uuid.UUID, card_token: str,
                         actor: str, lease_s: int) -> StartedOrder:
    cur = await conn.execute(
        """
        UPDATE reservations SET status = 'CHECKING_OUT', updated_at = now()
         WHERE reservation_id = %s AND status = 'HELD' AND expires_at > now()
        RETURNING reservation_id
        """, (reservation_id,))
    if await cur.fetchone() is None:
        cur = await conn.execute("SELECT status, expires_at <= now() FROM reservations WHERE reservation_id = %s",
                                 (reservation_id,))
        row = await cur.fetchone()
        if row is None:
            raise ReservationNotFound(reservation_id)
        raise ReservationNotActive(row[0], bool(row[1]))
    tx_event(log, "reservation.transition", "reservation HELD -> CHECKING_OUT", reservation_id=reservation_id,
             **{"from": "HELD", "to": "CHECKING_OUT"}, actor=actor)
    return await _create_order(conn, claim, reservation_id, card_token, actor, lease_s)


async def _create_order(conn: AsyncConnection, claim: Claim, reservation_id: uuid.UUID, card_token: str,
                        actor: str, lease_s: int) -> StartedOrder:
    cur = await conn.execute(
        "SELECT COALESCE(SUM(l.qty * k.price_minor), 0) FROM reservation_lines l JOIN skus k USING (sku) "
        "WHERE l.reservation_id = %s", (reservation_id,))
    (amount,) = await cur.fetchone()
    order_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO orders (order_id, reservation_id, status, amount_minor, card_token, payment_ref,
                            lease_owner, lease_until)
        VALUES (%s, %s, 'PAYMENT_PENDING', %s, %s, %s, %s, now() + make_interval(secs => %s))
        """, (order_id, reservation_id, amount, card_token, str(order_id), actor, lease_s))
    await _event(conn, order_id, None, "PAYMENT_PENDING", actor)
    await idempotency.link_order(conn, claim, order_id)
    tx_event(log, "order.transition", "order created -> PAYMENT_PENDING", order_id=order_id,
             reservation_id=reservation_id, **{"from": None, "to": "PAYMENT_PENDING"}, actor=actor,
             amount_minor=int(amount), idem_key=claim.key)
    return StartedOrder(order_id, reservation_id, int(amount), str(order_id))


async def _transition(conn: AsyncConnection, order_id: uuid.UUID, allowed: tuple[str, ...], to: str, actor: str,
                      *, reason: str | None = None, extra_sets: str = "") -> dict:
    """Lock the order, verify its status, move it. Raises Superseded (changing nothing) if it moved already."""
    cur = await conn.execute(
        "SELECT status, reservation_id, amount_minor, payment_ref FROM orders WHERE order_id = %s FOR UPDATE",
        (order_id,))
    row = await cur.fetchone()
    if row is None or row[0] not in allowed:
        raise Superseded(f"order {order_id} is {row[0] if row else 'missing'}, expected one of {allowed}")
    await conn.execute(
        f"UPDATE orders SET status = %s, updated_at = now(), failure_reason = COALESCE(%s, failure_reason)"
        f"{extra_sets} WHERE order_id = %s", (to, reason, order_id))
    await _event(conn, order_id, row[0], to, actor, {"reason": reason} if reason else None)
    tx_event(log, "order.transition", f"order {row[0]} -> {to}", order_id=order_id, reservation_id=row[1],
             **{"from": row[0], "to": to}, actor=actor, reason=reason)
    return {"from": row[0], "reservation_id": row[1], "amount_minor": row[2], "payment_ref": row[3]}


async def _event(conn: AsyncConnection, order_id: uuid.UUID, from_status: str | None, to_status: str, actor: str,
                 detail: dict | None = None) -> None:
    await conn.execute(
        "INSERT INTO order_events (order_id, from_status, to_status, actor, detail) VALUES (%s, %s, %s, %s, %s)",
        (order_id, from_status, to_status, actor, Jsonb(detail) if detail else None))


async def _mark_released(conn: AsyncConnection, reservation_id: uuid.UUID) -> None:
    """Reservation CHECKING_OUT -> RELEASED. The caller returns its stock with release_stock() as the LAST
    statement of the transaction (hot stock rows are locked last; see reservations.take_stock)."""
    cur = await conn.execute("UPDATE reservations SET status = 'RELEASED', updated_at = now() "
                             "WHERE reservation_id = %s AND status = 'CHECKING_OUT'", (reservation_id,))
    if cur.rowcount != 1:
        raise RuntimeError(f"reservation {reservation_id} was not CHECKING_OUT while its order was active")
    tx_event(log, "reservation.transition", "reservation CHECKING_OUT -> RELEASED (stock returned)",
             reservation_id=reservation_id, **{"from": "CHECKING_OUT", "to": "RELEASED"})


async def _store(conn: AsyncConnection, claim: Claim | None, order_id: uuid.UUID, status_code: int,
                 content: dict) -> ApiResponse:
    body = dumps(content)
    if claim is not None:
        await idempotency.complete_in_tx(conn, claim, status_code, body)
    else:
        await idempotency.complete_for_order(conn, order_id, status_code, body)
    return ApiResponse(status_code, body, {})


def _order_ref(order_id: uuid.UUID, status: str, o: dict) -> dict:
    return {"order_id": str(order_id), "status": status, "reservation_id": str(o["reservation_id"]),
            "payment_ref": o["payment_ref"], "amount_minor": o["amount_minor"]}


async def mark_paid(conn: AsyncConnection, order_id: uuid.UUID, allowed: tuple[str, ...], actor: str) -> None:
    await _transition(conn, order_id, allowed, "PAID", actor)


async def confirm(conn: AsyncConnection, order_id: uuid.UUID, actor: str, claim: Claim | None) -> ApiResponse:
    """PAID -> CONFIRMED: held units become sold and shipments are written. Roll-forward step: it cannot
    run out of stock because the units are already held by this order's reservation."""
    o = await _transition(conn, order_id, ("PAID",), "CONFIRMED", actor)
    cur = await conn.execute("UPDATE reservations SET status = 'CONSUMED', updated_at = now() "
                             "WHERE reservation_id = %s AND status = 'CHECKING_OUT' RETURNING zone_id",
                             (o["reservation_id"],))
    row = await cur.fetchone()
    if row is None:
        raise RuntimeError(f"reservation {o['reservation_id']} was not CHECKING_OUT for a PAID order")
    cur = await conn.execute(
        """
        SELECT l.sku, l.node_id, l.qty, COALESCE(d.km, 0)
          FROM reservation_lines l
          LEFT JOIN node_distances d ON d.node_id = l.node_id AND d.zone_id = %s
         WHERE l.reservation_id = %s
         ORDER BY l.sku, l.node_id
        """, (row[0], o["reservation_id"]))
    lines = await cur.fetchall()

    by_node: dict[tuple[int, str], list[tuple[str, int]]] = defaultdict(list)
    for sku, node_id, qty, km in lines:
        by_node[(km, node_id)].append((sku, qty))

    shipments = []
    for (km, node_id), node_lines in sorted(by_node.items()):
        cur = await conn.execute("INSERT INTO shipments (order_id, node_id, km) VALUES (%s, %s, %s) "
                                 "RETURNING shipment_id", (order_id, node_id, km))
        (shipment_id,) = await cur.fetchone()
        async with conn.cursor() as c:
            await c.executemany("INSERT INTO shipment_lines (shipment_id, sku, qty) VALUES (%s, %s, %s)",
                                [(shipment_id, sku, qty) for sku, qty in node_lines])
        shipments.append({"node_id": node_id, "km": km,
                          "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(node_lines)]})
    tx_event(log, "order.allocated", f"order allocated to {len(shipments)} shipment(s); reservation CONSUMED",
             order_id=order_id, reservation_id=o["reservation_id"], actor=actor,
             shipments=[{"node_id": s["node_id"], "units": sum(x["qty"] for x in s["lines"])} for s in shipments])
    response = await _store(conn, claim, order_id, 201,
                            {**_order_ref(order_id, "CONFIRMED", o), "shipments": shipments})
    # Last statements before COMMIT: held units become sold. Hot stock rows are locked only from here to COMMIT.
    for sku, node_id, qty, _ in lines:                        # (sku, node_id) order = global stock lock order
        cur = await conn.execute(
            "UPDATE stock SET reserved = reserved - %(q)s, sold = sold + %(q)s "
            "WHERE sku = %(sku)s AND node_id = %(node)s AND reserved >= %(q)s",
            {"q": qty, "sku": sku, "node": node_id})
        if cur.rowcount != 1:
            raise RuntimeError(f"held units missing for ({sku}, {node_id})")
    return response


async def decline(conn: AsyncConnection, order_id: uuid.UUID, allowed: tuple[str, ...], actor: str,
                  claim: Claim | None) -> ApiResponse:
    """Provider declined: undo exactly what was done (release the held units); no allocation is made."""
    o = await _transition(conn, order_id, allowed, "PAYMENT_DECLINED", actor, reason="declined by provider")
    await _mark_released(conn, o["reservation_id"])
    response = await _store(conn, claim, order_id, 402, {"error": "PAYMENT_DECLINED",
                                                         **_order_ref(order_id, "PAYMENT_DECLINED", o)})
    await release_stock(conn, [o["reservation_id"]])          # last: stock rows locked only until COMMIT
    return response


async def mark_unknown(conn: AsyncConnection, order_id: uuid.UUID, actor: str, claim: Claim) -> ApiResponse:
    """Charge outcome unknown: keep the stock held, hand the order to the recovery worker immediately."""
    o = await _transition(conn, order_id, ("PAYMENT_PENDING",), "PAYMENT_UNKNOWN", actor,
                          reason="charge outcome unknown", extra_sets=", unknown_since = now(), lease_until = now()")
    return await _store(conn, claim, order_id, 202, _order_ref(order_id, "PAYMENT_UNKNOWN", o))


async def mark_unknown_after_crash(conn: AsyncConnection, order_id: uuid.UUID, actor: str) -> None:
    """Recovery of a PAYMENT_PENDING order whose handler died: we cannot know whether the charge was sent."""
    await _transition(conn, order_id, ("PAYMENT_PENDING",), "PAYMENT_UNKNOWN", actor,
                      reason="handler lease expired before the charge outcome was recorded",
                      extra_sets=", unknown_since = now()")


async def begin_voiding(conn: AsyncConnection, order_id: uuid.UUID, actor: str, reason: str) -> None:
    """The order will not be confirmed: release its stock now and make 'not charged' final with a void
    (tombstone, or refund if a late charge landed). The final answer for the key is decided here."""
    o = await _transition(conn, order_id, ("PAYMENT_UNKNOWN",), "VOIDING", actor, reason=reason)
    await _mark_released(conn, o["reservation_id"])
    await _store(conn, None, order_id, 402, {"error": "PAYMENT_FAILED", **_order_ref(order_id, "PAYMENT_FAILED", o)})
    await release_stock(conn, [o["reservation_id"]])          # last: stock rows locked only until COMMIT


async def finish_void(conn: AsyncConnection, order_id: uuid.UUID, actor: str) -> None:
    await _transition(conn, order_id, ("VOIDING",), "PAYMENT_FAILED", actor)
