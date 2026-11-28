"""Client for the payment provider (the harness mock; contract in DESIGN assumption A16).

Every method maps the HTTP exchange to a small set of outcomes the saga can act on, and never guesses:
  - a timeout, a connection error or a 5xx on CHARGE is UNKNOWN (the provider may have charged);
  - only a query is authoritative about what happened; a charge response is a snapshot;
  - NOT_FOUND from a query is not "not charged" until a void has tombstoned the ref.
"""
from __future__ import annotations

import logging
from enum import StrEnum

import httpx

from inventory.logs import event

log = logging.getLogger(__name__)


class ChargeResult(StrEnum):
    CHARGED = "CHARGED"
    DECLINED = "DECLINED"
    UNKNOWN = "UNKNOWN"          # timeout / connection error / 5xx / anything unexpected


class QueryResult(StrEnum):
    CHARGED = "CHARGED"
    DECLINED = "DECLINED"
    VOIDED = "VOIDED"            # refunded, or a tombstone: no money is held either way
    NOT_FOUND = "NOT_FOUND"      # nothing recorded YET; only a void makes that final
    UNREACHABLE = "UNREACHABLE"


class VoidResult(StrEnum):
    VOIDED = "VOIDED"
    DECLINED = "DECLINED"        # nothing was ever captured; nothing to reverse
    UNREACHABLE = "UNREACHABLE"


class PaymentClient:
    def __init__(self, base_url: str, timeout_s: float) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def charge(self, payment_ref: str, amount_minor: int, card_token: str) -> ChargeResult:
        # The card token is sent to the provider and never logged.
        try:
            r = await self._http.post("/charges", json={
                "payment_ref": payment_ref, "amount_minor": amount_minor, "card_token": card_token})
        except httpx.HTTPError as exc:
            return self._log("charge", payment_ref, ChargeResult.UNKNOWN, transport_error=type(exc).__name__)
        status = _status(r) if r.status_code == 200 else None
        if status in ("CHARGED", "DECLINED"):
            return self._log("charge", payment_ref, ChargeResult(status), amount_minor=amount_minor)
        # 200 VOIDED (the ref was voided concurrently), 409, 5xx, 504...: let the authoritative query decide.
        return self._log("charge", payment_ref, ChargeResult.UNKNOWN, http_status=r.status_code, provider_status=status)

    async def query(self, payment_ref: str) -> QueryResult:
        try:
            r = await self._http.get(f"/charges/{payment_ref}")
        except httpx.HTTPError as exc:
            return self._log("query", payment_ref, QueryResult.UNREACHABLE, transport_error=type(exc).__name__)
        status = _status(r)
        if r.status_code == 200 and status in ("CHARGED", "DECLINED", "VOIDED"):
            return self._log("query", payment_ref, QueryResult(status))
        if r.status_code == 404 and status == "NOT_FOUND":
            return self._log("query", payment_ref, QueryResult.NOT_FOUND)
        return self._log("query", payment_ref, QueryResult.UNREACHABLE, http_status=r.status_code)

    async def void(self, payment_ref: str) -> VoidResult:
        try:
            r = await self._http.post(f"/charges/{payment_ref}/void")
        except httpx.HTTPError as exc:
            return self._log("void", payment_ref, VoidResult.UNREACHABLE, transport_error=type(exc).__name__)
        status = _status(r)
        if r.status_code == 200 and status in ("VOIDED", "DECLINED"):
            return self._log("void", payment_ref, VoidResult(status))
        return self._log("void", payment_ref, VoidResult.UNREACHABLE, http_status=r.status_code)

    @staticmethod
    def _log(operation: str, payment_ref: str, result, **fields):
        uncertain = result.value in ("UNKNOWN", "UNREACHABLE")
        event(log, f"payment.{operation}", f"payment {operation}: {result.value}",
              logging.WARNING if uncertain else logging.INFO,
              payment_ref=payment_ref, order_id=payment_ref, result=result.value, **fields)
        return result


def _status(response: httpx.Response) -> str | None:
    try:
        return response.json().get("status")
    except ValueError:
        return None
