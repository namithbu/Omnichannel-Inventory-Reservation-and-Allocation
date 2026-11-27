"""How the mock provider decides a NEW charge. Pure functions, no I/O.

The decision is a deterministic function of (payment_ref, card_token):
  - the same ref always gets the same outcome, across retries, concurrent duplicates and restarts, so a
    retry can never "roll the dice again" and harness runs are reproducible;
  - test tokens force a specific outcome.

Rates (problem statement): 15% decline, 5% timeout "with an unknown result". A timeout is split evenly into
  TIMEOUT_CHARGED      the charge IS recorded, then the response is delayed past the caller's timeout
                       (the provider charged, the response was lost);
  TIMEOUT_NOT_CHARGED  nothing is recorded, the response is delayed and then fails
                       (the request was lost before the provider processed it).
"""
from __future__ import annotations

import hashlib
from enum import StrEnum


class Outcome(StrEnum):
    APPROVE = "approve"
    DECLINE = "decline"
    TIMEOUT_CHARGED = "timeout_charged"
    TIMEOUT_NOT_CHARGED = "timeout_not_charged"


FORCED_TOKENS = {
    "tok_ok": Outcome.APPROVE,
    "tok_decline": Outcome.DECLINE,
    "tok_timeout_charged": Outcome.TIMEOUT_CHARGED,
    "tok_timeout_notcharged": Outcome.TIMEOUT_NOT_CHARGED,
}


def _unit_interval(payment_ref: str, salt: bytes) -> float:
    digest = hashlib.sha256(salt + payment_ref.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def decide(payment_ref: str, card_token: str, *, decline_rate: float, timeout_rate: float) -> Outcome:
    if card_token in FORCED_TOKENS:
        return FORCED_TOKENS[card_token]
    x = _unit_interval(payment_ref, b"outcome:")
    if x < decline_rate:
        return Outcome.DECLINE
    if x < decline_rate + timeout_rate:
        charged = _unit_interval(payment_ref, b"timeout:") < 0.5
        return Outcome.TIMEOUT_CHARGED if charged else Outcome.TIMEOUT_NOT_CHARGED
    return Outcome.APPROVE
