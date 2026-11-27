"""HTTP contract for reservations (DESIGN §10).

POST /reservations  {"zone": "...", "lines": [{"sku": "...", "qty": 1}, ...]}
  201  reservation held; body includes the allocation plan and its quality label
  409  OUT_OF_STOCK (with per-SKU shortfalls) | STOCK_CONTENDED (retryable, Retry-After: 1)
  422  VALIDATION_ERROR | UNKNOWN_SKU | UNKNOWN_ZONE
  503  DATABASE_UNAVAILABLE (handled in main.py)

The Idempotency-Key header required on every write is added in Phase 5 (DESIGN §7.3).
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from inventory.allocator import Plan, SearchLimits
from inventory.reservations import Contended, OutOfStock, Reserved, UnknownSkus, UnknownZone, reserve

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


def _json(status: int, content: dict, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content=content, headers=headers)


def merge_lines(lines: list[LineIn]) -> dict[str, int]:
    """The same SKU on two lines is one demand (the allocator takes a mapping)."""
    merged: dict[str, int] = {}
    for line in lines:
        merged[line.sku] = merged.get(line.sku, 0) + line.qty
    return merged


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


@router.post("/reservations")
async def create_reservation(body: ReservationIn, request: Request) -> JSONResponse:
    settings = request.app.state.settings
    lines = merge_lines(body.lines)
    if any(qty > MAX_QTY for qty in lines.values()):
        return _json(422, {"error": "VALIDATION_ERROR", "detail": f"merged qty per sku must be <= {MAX_QTY}"})

    try:
        outcome = await reserve(
            request.app.state.pool, body.zone, lines,
            ttl_s=settings.reservation_ttl_s,
            limits=SearchLimits(settings.alloc_max_shipments, settings.alloc_budget),
            max_attempts=settings.reserve_max_attempts,
        )
    except UnknownSkus as exc:
        return _json(422, {"error": "UNKNOWN_SKU", "skus": list(exc.skus)})
    except UnknownZone as exc:
        return _json(422, {"error": "UNKNOWN_ZONE", "zone": exc.zone})

    match outcome:
        case Reserved(reservation_id=rid, expires_at=expires_at, plan=plan):
            return _json(201, {
                "reservation_id": str(rid),
                "status": "HELD",
                "zone": body.zone,
                "expires_at": expires_at.isoformat(),
                "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(lines.items())],
                "allocation": plan_body(plan),
            })
        case OutOfStock(shortfalls=shortfalls):
            return _json(409, {
                "error": "OUT_OF_STOCK",
                "shortfalls": [{"sku": sku, "missing": missing} for sku, missing in shortfalls],
            })
        case Contended(attempts=attempts):
            return _json(409, {"error": "STOCK_CONTENDED", "attempts": attempts}, headers={"Retry-After": "1"})
    raise AssertionError(f"unhandled outcome {outcome!r}")
