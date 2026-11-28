"""Read endpoints (DESIGN §10): current persisted state of stock, reservations and orders, plus a read-only
allocation preview.

  GET  /stock/{sku}             per-node and total quantities
  GET  /reservations/{id}       lifecycle state, allocated lines, linked order
  GET  /orders/{id}             lifecycle state, payment state, shipments, transition history
  POST /allocations/preview     what the allocator (or the greedy baseline) would choose right now; no side effects

Every response is built from ONE read-only snapshot (db.read_snapshot) and always reflects the current
tables, never a stored idempotency response: a replayed POST shows what was answered then; these show now.
Never exposed: card tokens, idempotency owner tokens, lease owners/expiries, retry counters.
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from fastapi import APIRouter, Path, Request
from fastapi.responses import Response
from psycopg import AsyncConnection
from pydantic import BaseModel, ConfigDict, Field

from inventory.allocator import Explanation, Plan, SearchLimits, allocate, allocate_greedy, explain
from inventory.db import read_snapshot
from inventory.reservations import UnknownSkus, UnknownZone, check_references, load_snapshot
from inventory.reservations_api import MAX_LINES, MAX_QTY, LineIn, dumps, merge_lines, plan_body

router = APIRouter()

TERMINAL_ORDER_STATUSES = ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED")

# What the order status says about the money, in the application's own records (the provider's ledger is not
# consulted by a read: the recovery worker keeps the two in agreement).
PAYMENT_STATE = {
    "PAYMENT_PENDING": "pending",       # charge being sent / handler in flight
    "PAYMENT_UNKNOWN": "unknown",       # no answer from the provider yet; recovery is asking it
    "PAID": "charged",                  # charged; allocation being finalised
    "CONFIRMED": "charged",
    "PAYMENT_DECLINED": "declined",     # no money taken
    "VOIDING": "voiding",               # order failed; void being sent (any late charge will be reversed)
    "PAYMENT_FAILED": "voided",         # order failed; provider record voided (never charged, or refunded)
}


def _json(status_code: int, content: dict) -> Response:
    return Response(dumps(content), status_code=status_code, media_type="application/json")


def _ts(value) -> str | None:
    return value.isoformat() if value is not None else None


# ---------------------------------------------------------------------------------------------------------
# Queries (each takes a connection inside a read snapshot; return None when the entity does not exist)
# ---------------------------------------------------------------------------------------------------------

async def fetch_stock(conn: AsyncConnection, sku: str) -> dict | None:
    cur = await conn.execute("SELECT 1 FROM skus WHERE sku = %s", (sku,))
    if await cur.fetchone() is None:
        return None
    cur = await conn.execute(
        """
        SELECT s.node_id, n.kind, s.initial, s.available, s.reserved, s.sold, s.safety_stock
          FROM stock s JOIN nodes n USING (node_id)
         WHERE s.sku = %s
         ORDER BY s.node_id
        """, (sku,))
    nodes = []
    for node_id, kind, initial, available, reserved, sold, safety in await cur.fetchall():
        nodes.append({
            "node_id": node_id, "kind": kind,
            "initial": initial,                       # baseline seeded for this node
            "available": available,                   # not held, not sold (includes safety stock)
            "reserved": reserved,                     # held by HELD / CHECKING_OUT reservations
            "sold": sold,                             # committed to confirmed orders (shipments)
            "safety_stock": safety,                   # never sellable online
            "sellable": max(0, available - safety),   # what a new online reservation can take now
            "on_hand": available + reserved,          # physically present (initial - sold)
        })
    keys = ("initial", "available", "reserved", "sold", "safety_stock", "sellable", "on_hand")
    totals = {k: sum(n[k] for n in nodes) for k in keys}
    return {"sku": sku, "totals": totals, "nodes": nodes}


async def fetch_reservation(conn: AsyncConnection, reservation_id: uuid.UUID) -> dict | None:
    cur = await conn.execute(
        """
        SELECT r.status, r.zone_id, r.created_at, r.updated_at, r.expires_at,
               r.status = 'HELD' AND r.expires_at > now() AS checkoutable,
               o.order_id, o.status
          FROM reservations r LEFT JOIN orders o USING (reservation_id)
         WHERE r.reservation_id = %s
        """, (reservation_id,))
    row = await cur.fetchone()
    if row is None:
        return None
    status, zone, created, updated, expires, checkoutable, order_id, order_status = row
    cur = await conn.execute(
        """
        SELECT l.sku, l.node_id, l.qty, d.km
          FROM reservation_lines l
          LEFT JOIN node_distances d ON d.node_id = l.node_id AND d.zone_id = %s
         WHERE l.reservation_id = %s
         ORDER BY l.sku, l.node_id
        """, (zone, reservation_id))
    allocation = [{"sku": sku, "node_id": node, "qty": qty, "km": km} for sku, node, qty, km in await cur.fetchall()]
    requested: dict[str, int] = {}
    for line in allocation:
        requested[line["sku"]] = requested.get(line["sku"], 0) + line["qty"]
    return {
        "reservation_id": str(reservation_id),
        "status": status,                     # HELD | CHECKING_OUT | CONSUMED | RELEASED | EXPIRED
        # HELD but past expires_at: the hold has lapsed and checkout will refuse it; the sweeper moves it to
        # EXPIRED and returns its stock within about a second.
        "checkoutable": checkoutable,
        "zone": zone,
        "created_at": _ts(created), "updated_at": _ts(updated), "expires_at": _ts(expires),
        "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(requested.items())],
        "allocation": allocation,             # which node holds (or held) each unit
        "order": None if order_id is None else {"order_id": str(order_id), "status": order_status},
    }


async def fetch_order(conn: AsyncConnection, order_id: uuid.UUID) -> dict | None:
    cur = await conn.execute(
        """
        SELECT status, reservation_id, amount_minor, payment_ref, failure_reason, unknown_since,
               created_at, updated_at
          FROM orders WHERE order_id = %s
        """, (order_id,))
    row = await cur.fetchone()
    if row is None:
        return None
    status, reservation_id, amount, payment_ref, failure_reason, unknown_since, created, updated = row

    cur = await conn.execute(
        """
        SELECT sh.node_id, sh.km, sl.sku, sl.qty
          FROM shipments sh JOIN shipment_lines sl USING (shipment_id)
         WHERE sh.order_id = %s
         ORDER BY sh.km, sh.node_id, sl.sku
        """, (order_id,))
    shipments: list[dict] = []
    for node_id, km, sku, qty in await cur.fetchall():
        if not shipments or shipments[-1]["node_id"] != node_id:
            shipments.append({"node_id": node_id, "km": km, "lines": []})
        shipments[-1]["lines"].append({"sku": sku, "qty": qty})

    cur = await conn.execute(
        "SELECT from_status, to_status, actor, at FROM order_events WHERE order_id = %s ORDER BY event_id",
        (order_id,))
    history = [{"from": f, "to": t, "by": actor, "at": _ts(at)} for f, t, actor, at in await cur.fetchall()]

    return {
        "order_id": str(order_id),
        "status": status,
        "final": status in TERMINAL_ORDER_STATUSES,
        "reservation_id": str(reservation_id),
        "amount_minor": amount,
        "payment": {"payment_ref": payment_ref, "state": PAYMENT_STATE[status], "unknown_since": _ts(unknown_since)},
        "failure_reason": failure_reason,
        "created_at": _ts(created), "updated_at": _ts(updated),
        "shipments": shipments,               # non-empty only for CONFIRMED orders
        "history": history,                   # every transition, with the replica/component that made it
    }


# ---------------------------------------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------------------------------------

@router.get("/stock/{sku}")
async def get_stock(request: Request, sku: str = Path(min_length=1, max_length=64)) -> Response:
    body = await read_snapshot(request.app.state.pool, lambda conn: fetch_stock(conn, sku))
    return _json(404, {"error": "SKU_NOT_FOUND", "sku": sku}) if body is None else _json(200, body)


@router.get("/reservations/{reservation_id}")
async def get_reservation(reservation_id: uuid.UUID, request: Request) -> Response:
    body = await read_snapshot(request.app.state.pool, lambda conn: fetch_reservation(conn, reservation_id))
    if body is None:
        return _json(404, {"error": "RESERVATION_NOT_FOUND", "reservation_id": str(reservation_id)})
    return _json(200, body)


@router.get("/orders/{order_id}")
async def get_order(order_id: uuid.UUID, request: Request) -> Response:
    body = await read_snapshot(request.app.state.pool, lambda conn: fetch_order(conn, order_id))
    if body is None:
        return _json(404, {"error": "ORDER_NOT_FOUND", "order_id": str(order_id)})
    return _json(200, body)


class PreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone: str = Field(min_length=1, max_length=64)
    lines: list[LineIn] = Field(min_length=1, max_length=MAX_LINES)
    strategy: Literal["optimal", "greedy"] = "optimal"


class ExplainIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone: str = Field(min_length=1, max_length=64)
    lines: list[LineIn] = Field(min_length=1, max_length=MAX_LINES)


@router.post("/allocations/explain")
async def explain_allocation(body: ExplainIn, request: Request) -> Response:
    """Level 3 "why this node": the plan the allocator would choose for this cart on CURRENT stock, and for the
    chosen nodes and the nearest alternatives, what the best plan using each of them would cost. Read-only."""
    pool, s = request.app.state.pool, request.app.state.settings
    lines = merge_lines(body.lines)
    if any(q > MAX_QTY for q in lines.values()):
        return _json(422, {"error": "VALIDATION_ERROR", "detail": f"merged qty per sku must be <= {MAX_QTY}"})
    try:
        await check_references(pool, body.zone, list(lines))
    except UnknownSkus as exc:
        return _json(422, {"error": "UNKNOWN_SKU", "skus": list(exc.skus)})
    except UnknownZone as exc:
        return _json(422, {"error": "UNKNOWN_ZONE", "zone": exc.zone})
    stock, distances = await load_snapshot(pool, body.zone, list(lines))
    result = await asyncio.to_thread(explain, lines, stock, distances,
                                     SearchLimits(s.alloc_max_shipments, s.alloc_budget))
    if not isinstance(result, Explanation):
        return _json(200, {"fillable": False,
                           "shortfalls": [{"sku": sku, "missing": m} for sku, m in result.shortfalls]})
    return _json(200, {
        "fillable": True,
        "plan": plan_body(result.plan),
        "nodes": [{"node_id": v.node_id, "km": v.km, "verdict": v.verdict,
                   "can_supply": [{"sku": sku, "qty": q} for sku, q in v.supplies],
                   "best_plan_with_this_node": {"shipments": v.best_plan_with_node[0],
                                                "total_km": v.best_plan_with_node[1]},
                   "reason": v.reason} for v in result.candidates],
    })


@router.post("/allocations/preview")
async def preview_allocation(body: PreviewIn, request: Request) -> Response:
    """Read-only (DESIGN A17): no idempotency key, nothing held. Uses the same snapshot query as a reservation."""
    pool, s = request.app.state.pool, request.app.state.settings
    lines = merge_lines(body.lines)
    if any(q > MAX_QTY for q in lines.values()):
        return _json(422, {"error": "VALIDATION_ERROR", "detail": f"merged qty per sku must be <= {MAX_QTY}"})
    try:
        await check_references(pool, body.zone, list(lines))
    except UnknownSkus as exc:
        return _json(422, {"error": "UNKNOWN_SKU", "skus": list(exc.skus)})
    except UnknownZone as exc:
        return _json(422, {"error": "UNKNOWN_ZONE", "zone": exc.zone})

    stock, distances = await load_snapshot(pool, body.zone, list(lines))
    if body.strategy == "greedy":
        result = await asyncio.to_thread(allocate_greedy, lines, stock, distances)
    else:
        result = await asyncio.to_thread(allocate, lines, stock, distances,
                                         SearchLimits(s.alloc_max_shipments, s.alloc_budget))
    if not isinstance(result, Plan):
        return _json(200, {"strategy": body.strategy, "fillable": False,
                           "shortfalls": [{"sku": sku, "missing": m} for sku, m in result.shortfalls]})
    stats = result.stats
    return _json(200, {
        "strategy": body.strategy, "fillable": True,
        "plan": plan_body(result),
        "explanation": {                     # "why this node": how much of the network the search considered
            "search": stats.strategy, "candidate_nodes": stats.candidate_nodes, "pruned_nodes": stats.pruned_nodes,
            "search_steps": stats.search_steps, "budget_exhausted": stats.budget_exhausted,
        },
    })
