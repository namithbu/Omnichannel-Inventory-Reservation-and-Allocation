"""HTTP contract for reservations (DESIGN §10), with idempotency (DESIGN §7.3).

POST /reservations   Idempotency-Key: <1-255 printable ASCII chars>   (required)
     {"zone": "...", "lines": [{"sku": "...", "qty": 1}, ...]}
  201  reservation held; body includes the allocation plan and its quality label
  409  OUT_OF_STOCK (with per-SKU shortfalls)
  409  STOCK_CONTENDED          retryable; not stored, so a retry with the SAME key runs again
  409  REQUEST_IN_PROGRESS      the same key is still being processed elsewhere; Retry-After: 1
  400  IDEMPOTENCY_KEY_REQUIRED | INVALID_IDEMPOTENCY_KEY
  422  VALIDATION_ERROR (never stored: an invalid request does not claim the key)
  422  UNKNOWN_SKU | UNKNOWN_ZONE
  422  IDEMPOTENCY_KEY_REUSED   the key was first used with a different request
  503  DATABASE_UNAVAILABLE     (handled in main.py; not stored)

Replays return the stored status code and the stored body byte for byte, plus `Idempotent-Replayed: true`.
"""
from __future__ import annotations

import contextlib
import json
import logging
from typing import Annotated, NamedTuple

from fastapi import APIRouter, Header, Request
from fastapi.responses import Response
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from inventory import idempotency
from inventory.allocator import Plan, SearchLimits
from inventory.config import Settings
from inventory.logs import event
from inventory.idempotency import Claim, KeyReused, LostOwnership, StillInProgress, StoredResponse
from inventory.reservations import (
    Contended, OutOfStock, Reserved, UnknownSkus, UnknownZone, reserve,
)

log = logging.getLogger(__name__)

ENDPOINT = "POST /reservations"
MAX_LINES = 50
MAX_QTY = 1_000

router = APIRouter()


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1, le=MAX_QTY)


class ReservationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone: str = Field(min_length=1, max_length=64)
    lines: list[LineIn] = Field(min_length=1, max_length=MAX_LINES)


class ApiResponse(NamedTuple):
    status_code: int
    body: str                      # exact JSON text sent (and, if decisive, stored for replays)
    headers: dict[str, str]


def dumps(content: dict) -> str:
    # Same compact encoding Starlette's JSONResponse uses.
    return json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def merge_lines(lines: list[LineIn]) -> dict[str, int]:
    """The same SKU on two lines is one demand (the allocator takes a mapping)."""
    merged: dict[str, int] = {}
    for line in lines:
        merged[line.sku] = merged.get(line.sku, 0) + line.qty
    return merged


def request_fingerprint(zone: str, lines: dict[str, int]) -> str:
    """Identity of the logical request: zone + merged lines sorted by SKU. Field order, line order and
    splitting one SKU across several lines do not change it; any difference in zone, SKU or quantity does."""
    return idempotency.fingerprint(ENDPOINT, {"zone": zone, "lines": sorted(lines.items())})


def valid_key(key: str) -> bool:
    return 1 <= len(key) <= idempotency.MAX_KEY_LENGTH and key.isascii() and key.isprintable()


def plan_body(plan: Plan) -> dict:
    return {
        "shipments": [
            {"node_id": s.node_id, "km": s.km, "lines": [{"sku": sku, "qty": q} for sku, q in s.lines]}
            for s in plan.shipments
        ],
        "shipment_count": plan.shipment_count,
        "total_km": plan.total_km,
        "quality": plan.quality.value,
        "min_shipments_lower_bound": plan.min_shipments_lower_bound,
    }


def reservation_body(zone: str, lines: dict[str, int], reserved: Reserved) -> dict:
    return {
        "reservation_id": str(reserved.reservation_id),
        "status": "HELD",
        "zone": zone,
        "expires_at": reserved.expires_at.isoformat(),
        "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(lines.items())],
        "allocation": plan_body(reserved.plan),
    }


# ---------------------------------------------------------------------------------------------------------
# Idempotent processing (independent of HTTP, so tests can drive it in-process)
# ---------------------------------------------------------------------------------------------------------

async def process_reservation(pool: AsyncConnectionPool, settings: Settings, key: str, zone: str,
                              lines: dict[str, int]) -> ApiResponse:
    """Run a reservation at most once per key. Raises KeyReused / StillInProgress for the caller to map."""
    request_hash = request_fingerprint(zone, lines)
    while True:
        state = await idempotency.begin(pool, ENDPOINT, key, request_hash,
                                        lease_s=settings.idempotency_lease_s, wait_s=settings.idempotency_wait_s)
        if isinstance(state, StoredResponse):
            return ApiResponse(state.status_code, state.body, {"Idempotent-Replayed": "true"})
        claim = state
        if claim.took_over:
            event(log, "idempotency.takeover", "previous owner's claim expired; re-running", logging.WARNING,
                  endpoint=ENDPOINT, idem_key=key)
        try:
            return await _execute(pool, settings, claim, zone, lines)
        except LostOwnership:
            # Our lease expired and another caller took over; our writes were rolled back. Report the new
            # owner's result rather than our own, so every caller with this key sees the same answer.
            event(log, "idempotency.lost_ownership", "claim taken over before completion; deferring to the new owner",
                  logging.WARNING, endpoint=ENDPOINT, idem_key=key)
            continue
        except BaseException:
            # Database error, crash-like failure: nothing was committed. Release the claim so a retry runs
            # again immediately (if this fails too, the lease expiry has the same effect, just later).
            with contextlib.suppress(Exception):
                await idempotency.release(pool, claim)
            raise


async def _execute(pool: AsyncConnectionPool, settings: Settings, claim: Claim, zone: str,
                   lines: dict[str, int]) -> ApiResponse:
    stored_body: str | None = None

    async def store_with_hold(conn: AsyncConnection, reserved: Reserved) -> None:
        nonlocal stored_body
        body = dumps(reservation_body(zone, lines, reserved))
        await idempotency.complete_in_tx(conn, claim, 201, body)   # same transaction as the stock hold
        stored_body = body

    try:
        outcome = await reserve(
            pool, zone, lines,
            ttl_s=settings.reservation_ttl_s,
            limits=SearchLimits(settings.alloc_max_shipments, settings.alloc_budget),
            max_attempts=settings.reserve_max_attempts,
            on_hold=store_with_hold,
        )
    except UnknownSkus as exc:
        return await _decided(pool, claim, 422, {"error": "UNKNOWN_SKU", "skus": list(exc.skus)})
    except UnknownZone as exc:
        return await _decided(pool, claim, 422, {"error": "UNKNOWN_ZONE", "zone": exc.zone})

    match outcome:
        case Reserved():
            assert stored_body is not None
            return ApiResponse(201, stored_body, {})
        case OutOfStock(shortfalls=shortfalls):
            return await _decided(pool, claim, 409, {
                "error": "OUT_OF_STOCK",
                "shortfalls": [{"sku": sku, "missing": missing} for sku, missing in shortfalls],
            })
        case Contended(attempts=attempts):
            # Transient: "retry" must not become this key's permanent answer.
            await idempotency.release(pool, claim)
            return ApiResponse(409, dumps({"error": "STOCK_CONTENDED", "attempts": attempts}), {"Retry-After": "1"})
    raise AssertionError(f"unhandled outcome {outcome!r}")


async def _decided(pool: AsyncConnectionPool, claim: Claim, status_code: int, content: dict) -> ApiResponse:
    """A decisive outcome without side effects: store it, then return exactly what was stored."""
    body = dumps(content)
    await idempotency.complete(pool, claim, status_code, body)
    return ApiResponse(status_code, body, {})


# ---------------------------------------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------------------------------------

def _error(status_code: int, content: dict, headers: dict[str, str] | None = None) -> Response:
    return Response(dumps(content), status_code=status_code, media_type="application/json", headers=headers)


@router.post("/reservations")
async def create_reservation(
    body: ReservationIn,
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Response:
    if idempotency_key is None:
        return _error(400, {"error": "IDEMPOTENCY_KEY_REQUIRED"})
    if not valid_key(idempotency_key):
        return _error(400, {"error": "INVALID_IDEMPOTENCY_KEY",
                            "detail": f"1-{idempotency.MAX_KEY_LENGTH} printable ASCII characters"})

    lines = merge_lines(body.lines)
    if any(qty > MAX_QTY for qty in lines.values()):
        return _error(422, {"error": "VALIDATION_ERROR", "detail": f"merged qty per sku must be <= {MAX_QTY}"})

    try:
        result = await process_reservation(request.app.state.pool, request.app.state.settings,
                                           idempotency_key, body.zone, lines)
    except KeyReused:
        return _error(422, {"error": "IDEMPOTENCY_KEY_REUSED"})
    except StillInProgress:
        return _error(409, {"error": "REQUEST_IN_PROGRESS"}, {"Retry-After": "1"})
    return Response(result.body, status_code=result.status_code, media_type="application/json",
                    headers=result.headers)
