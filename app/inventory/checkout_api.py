"""HTTP contract for checkout (DESIGN §10).

POST /checkout   Idempotency-Key: <required>
     {"reservation_id": "<uuid>", "card_token": "..."}                       check out an existing hold
  or {"zone": "...", "lines": [{"sku": "...", "qty": 1}], "card_token": "..."} reserve and check out at once

  201  CONFIRMED            {order_id, status, reservation_id, payment_ref, amount_minor, shipments}
  202  PAYMENT_UNKNOWN      the charge outcome is unknown; stock stays held; recovery resolves it
  402  PAYMENT_DECLINED     stock released, no allocation
  402  PAYMENT_FAILED       (stored by recovery) the charge could not be confirmed; any charge is voided
  404  RESERVATION_NOT_FOUND
  409  RESERVATION_NOT_ACTIVE (expired, already checked out, released) | OUT_OF_STOCK | STOCK_CONTENDED
  409  REQUEST_IN_PROGRESS  same key still being processed (or being recovered); retry with the same key
  400 / 422                 key errors, validation, UNKNOWN_SKU / UNKNOWN_ZONE, IDEMPOTENCY_KEY_REUSED
  503                       database unavailable
"""
from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from inventory.checkout import CheckoutRequest, SagaContext, process_checkout
from inventory.config import process_actor
from inventory.idempotency import MAX_KEY_LENGTH, KeyReused, StillInProgress
from inventory.reservations_api import MAX_LINES, MAX_QTY, LineIn, dumps, merge_lines, valid_key

router = APIRouter()


class CheckoutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    card_token: str = Field(min_length=1, max_length=64)
    reservation_id: uuid.UUID | None = None
    zone: str | None = Field(default=None, min_length=1, max_length=64)
    lines: list[LineIn] | None = Field(default=None, min_length=1, max_length=MAX_LINES)

    @model_validator(mode="after")
    def one_mode(self) -> CheckoutIn:
        inline = self.zone is not None or self.lines is not None
        if self.reservation_id is not None and inline:
            raise ValueError("give either reservation_id or zone+lines, not both")
        if self.reservation_id is None and (self.zone is None or self.lines is None):
            raise ValueError("give reservation_id, or both zone and lines")
        return self


def _error(status_code: int, content: dict, headers: dict[str, str] | None = None) -> Response:
    return Response(dumps(content), status_code=status_code, media_type="application/json", headers=headers)


@router.post("/checkout")
async def checkout(
    body: CheckoutIn,
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    x_fault: Annotated[str | None, Header(alias="X-Fault")] = None,
) -> Response:
    if idempotency_key is None:
        return _error(400, {"error": "IDEMPOTENCY_KEY_REQUIRED"})
    if not valid_key(idempotency_key):
        return _error(400, {"error": "INVALID_IDEMPOTENCY_KEY", "detail": f"1-{MAX_KEY_LENGTH} printable ASCII characters"})

    lines = merge_lines(body.lines) if body.lines is not None else None
    if lines and any(q > MAX_QTY for q in lines.values()):
        return _error(422, {"error": "VALIDATION_ERROR", "detail": f"merged qty per sku must be <= {MAX_QTY}"})

    state = request.app.state
    settings = state.settings
    ctx = SagaContext(state.pool, settings, state.payments, process_actor(settings.replica_id, "checkout"))
    req = CheckoutRequest(body.card_token, body.reservation_id, body.zone, lines)
    fault = x_fault if settings.fault_injection else None
    try:
        result = await process_checkout(ctx, idempotency_key, req, fault)
    except KeyReused:
        return _error(422, {"error": "IDEMPOTENCY_KEY_REUSED"})
    except StillInProgress:
        return _error(409, {"error": "REQUEST_IN_PROGRESS"}, {"Retry-After": "1"})
    return Response(result.body, status_code=result.status_code, media_type="application/json",
                    headers=result.headers)
