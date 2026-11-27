"""Shared settings and helpers for the harness scripts.

The harness is independent of the application code: it talks to the running system through nginx (HTTP) and
verifies outcomes by reading the databases with its own SQL. It never imports `inventory.*`.

Defaults match `docker compose` on localhost; override with environment variables:
  HARNESS_BASE_URL      http://127.0.0.1:8080              (nginx, the public entry point)
  HARNESS_DATABASE_URL  postgresql://inventory:inventory@127.0.0.1:55432/inventory
  HARNESS_PAYMENTS_URL  postgresql://inventory:inventory@127.0.0.1:55432/payments
  HARNESS_OUT           <repo>/harness/out                   (results, reports; git-ignored)
"""
from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path

import psycopg

BASE_URL = os.environ.get("HARNESS_BASE_URL", "http://127.0.0.1:8080")
DATABASE_URL = os.environ.get("HARNESS_DATABASE_URL", "postgresql://inventory:inventory@127.0.0.1:55432/inventory")
PAYMENTS_URL = os.environ.get("HARNESS_PAYMENTS_URL", "postgresql://inventory:inventory@127.0.0.1:55432/payments")
OUT_DIR = Path(os.environ.get("HARNESS_OUT", Path(__file__).resolve().parent / "out"))

ACTIVE_ORDER_STATUSES = ("PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID", "VOIDING")


def out_path(name: str) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    return OUT_DIR / name


def write_json(name: str, data: object) -> Path:
    path = out_path(name)
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    return path


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))]


def median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or DATABASE_URL, autocommit=True)   # module global read at call time (tests)


def wait_until_quiet(timeout_s: float, poll_s: float = 1.0) -> tuple[bool, dict]:
    """Wait until no order is mid-saga and nothing is held. Returns (settled, last observed counts)."""
    deadline = time.monotonic() + timeout_s
    while True:
        with connect() as conn:
            state = dict(zip(
                ("active_orders", "held_or_checking_out", "reserved_units"),
                conn.execute(
                    """
                    SELECT (SELECT count(*) FROM orders WHERE status = ANY(%s)),
                           (SELECT count(*) FROM reservations WHERE status IN ('HELD', 'CHECKING_OUT')),
                           (SELECT COALESCE(sum(reserved), 0) FROM stock)
                    """, (list(ACTIVE_ORDER_STATUSES),)).fetchone()))
        if not any(state.values()):
            return True, state
        if time.monotonic() >= deadline:
            return False, state
        time.sleep(poll_s)


def banner(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 70 - len(title)))
