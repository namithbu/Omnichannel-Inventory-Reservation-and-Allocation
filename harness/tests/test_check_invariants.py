"""The invariant checker must catch real violations, not just pass on healthy data.

Each test builds a small, valid world in two scratch databases (the application schema comes from the
migration SQL files; the provider ledger is a minimal `payments` table), confirms the checker passes, then
injects ONE kind of corruption and asserts that exactly the matching check fails.
Conservation / safety-floor / negative-quantity violations cannot be injected: the schema's CHECK constraints
reject them (which is the point), so those checks are exercised only in the passing direction.

  python -m pytest harness/tests          # needs the compose Postgres on 127.0.0.1:55432
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

import check_invariants
import common

ADMIN = os.environ.get("HARNESS_DATABASE_URL", common.DATABASE_URL)
MIGRATIONS = Path(__file__).resolve().parents[2] / "app" / "inventory" / "migrations"
ORDER, RES, SHIP = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def _create(name: str) -> str:
    with psycopg.connect(ADMIN, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return make_conninfo(ADMIN, dbname=name)


def _drop(name: str) -> None:
    with psycopg.connect(ADMIN, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def world(monkeypatch):
    tag = uuid.uuid4().hex[:10]
    app_name, pay_name = f"harness_app_{tag}", f"harness_pay_{tag}"
    app_url, pay_url = _create(app_name), _create(pay_name)
    try:
        with psycopg.connect(app_url, autocommit=True) as conn:
            for path in sorted(MIGRATIONS.glob("*.sql")):
                conn.execute(path.read_text(encoding="utf-8"))
            # A healthy world: 10 units of A at N1; one confirmed order of 2 units, fully shipped.
            conn.execute("INSERT INTO skus VALUES ('A', 1000); INSERT INTO nodes VALUES ('N1', 'STORE', 'N1')")
            conn.execute("INSERT INTO node_distances VALUES ('Z', 'N1', 5)")
            conn.execute("INSERT INTO stock (sku, node_id, initial, available, sold, safety_stock) "
                         "VALUES ('A', 'N1', 10, 8, 2, 1)")
            conn.execute("INSERT INTO reservations (reservation_id, zone_id, status, expires_at) "
                         "VALUES (%s, 'Z', 'CONSUMED', now())", (RES,))
            conn.execute("INSERT INTO reservation_lines VALUES (%s, 'A', 'N1', 2)", (RES,))
            conn.execute("INSERT INTO orders (order_id, reservation_id, status, amount_minor, card_token, payment_ref) "
                         "VALUES (%s, %s, 'CONFIRMED', 2000, 'tok', %s)", (ORDER, RES, str(ORDER)))
            conn.execute("INSERT INTO shipments (shipment_id, order_id, node_id, km) VALUES (%s, %s, 'N1', 5)", (SHIP, ORDER))
            conn.execute("INSERT INTO shipment_lines VALUES (%s, 'A', 2)", (SHIP,))
        with psycopg.connect(pay_url, autocommit=True) as conn:
            conn.execute("CREATE TABLE payments (payment_ref text PRIMARY KEY, status text, amount_minor bigint)")
            conn.execute("INSERT INTO payments VALUES (%s, 'CHARGED', 2000)", (str(ORDER),))
        monkeypatch.setattr(common, "DATABASE_URL", app_url)
        monkeypatch.setattr(common, "PAYMENTS_URL", pay_url)
        yield app_url, pay_url
    finally:
        _drop(app_name)
        _drop(pay_name)


def failing(settled: bool = True) -> set[str]:
    return {c["check"] for c in check_invariants.run(settled=settled)["checks"] if not c["ok"]}


def run_sql(url: str, statement: str, *params) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(statement, params)


def test_healthy_world_passes(world):
    assert failing() == set()


def test_reserved_units_without_an_active_hold_are_caught(world):
    app, _ = world
    run_sql(app, "UPDATE stock SET available = available - 1, reserved = 1")         # stock says 1 held, no hold exists
    assert failing() == {"reserved = units held by active reservations", "settled: reserved stock = 0"}


def test_sold_units_without_a_shipment_are_caught(world):
    app, _ = world
    run_sql(app, "UPDATE stock SET available = available - 1, sold = sold + 1")      # one unit "sold" to nobody
    assert failing() == {"sold = units in shipments"}


def test_shipment_for_a_failed_order_is_caught(world):
    app, pay = world
    run_sql(app, "UPDATE orders SET status = 'PAYMENT_FAILED'")
    run_sql(pay, "UPDATE payments SET status = 'VOIDED'")
    # Caught twice: as a shipment on a non-confirmed order, and as shipped lines no confirmed order accounts for.
    assert failing() == {"shipments only for CONFIRMED orders", "every CONFIRMED order ships exactly its reserved lines"}


def test_confirmed_order_without_a_charge_is_caught(world):
    _, pay = world
    run_sql(pay, "DELETE FROM payments")
    assert failing() == {"money: every CONFIRMED order is charged exactly its amount",
                         "money: provider total held = sum of CONFIRMED orders (settled)"}


def test_wrong_charge_amount_is_caught(world):
    _, pay = world
    run_sql(pay, "UPDATE payments SET amount_minor = 1999")
    assert "money: every CONFIRMED order is charged exactly its amount" in failing()


def test_orphan_charge_is_caught(world):
    _, pay = world
    run_sql(pay, "INSERT INTO payments VALUES ('no-such-order', 'CHARGED', 500)")
    assert failing() == {"money: no charge without a matching order",
                         "money: provider total held = sum of CONFIRMED orders (settled)"}


def test_declined_order_that_holds_money_is_caught(world):
    app, _ = world
    run_sql(app, "DELETE FROM shipment_lines; DELETE FROM shipments; "
                 "UPDATE stock SET available = 10, sold = 0; UPDATE orders SET status = 'PAYMENT_DECLINED'; "
                 "UPDATE reservations SET status = 'RELEASED'")
    assert "money: declined / failed orders hold no money" in failing()


def test_unsettled_state_fails_only_in_settled_mode(world):
    app, _ = world
    run_sql(app, "INSERT INTO reservations (zone_id, status, expires_at) VALUES ('Z', 'HELD', now() + interval '5 min')")
    assert failing(settled=False) == set()
    assert failing(settled=True) == {"settled: no HELD / CHECKING_OUT reservation"}
