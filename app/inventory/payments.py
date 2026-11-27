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
        try:
            r = await self._http.post("/charges", json={
                "payment_ref": payment_ref, "amount_minor": amount_minor, "card_token": card_token})
        except httpx.HTTPError as exc:
            log.warning("charge %s: no answer (%s) -> outcome unknown", payment_ref, type(exc).__name__)
            return ChargeResult.UNKNOWN
        status = _status(r) if r.status_code == 200 else None
        if status in ("CHARGED", "DECLINED"):
            return ChargeResult(status)
        # 200 VOIDED (the ref was voided concurrently), 409, 5xx, 504...: let the authoritative query decide.
        log.warning("charge %s: HTTP %s %s -> outcome unknown", payment_ref, r.status_code, status)
        return ChargeResult.UNKNOWN

    async def query(self, payment_ref: str) -> QueryResult:
        try:
            r = await self._http.get(f"/charges/{payment_ref}")
        except httpx.HTTPError:
            return QueryResult.UNREACHABLE
        status = _status(r)
        if r.status_code == 200 and status in ("CHARGED", "DECLINED", "VOIDED"):
            return QueryResult(status)
        if r.status_code == 404 and status == "NOT_FOUND":
            return QueryResult.NOT_FOUND
        return QueryResult.UNREACHABLE

    async def void(self, payment_ref: str) -> VoidResult:
        try:
            r = await self._http.post(f"/charges/{payment_ref}/void")
        except httpx.HTTPError:
            return VoidResult.UNREACHABLE
        status = _status(r)
        if r.status_code == 200 and status in ("VOIDED", "DECLINED"):
            return VoidResult(status)
        return VoidResult.UNREACHABLE


def _status(response: httpx.Response) -> str | None:
    try:
        return response.json().get("status")
    except ValueError:
        return None
