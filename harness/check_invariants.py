"""Independent invariant checker: reads both databases with its own SQL; never imports application code.

  python harness/check_invariants.py                     # check now (in-flight orders allowed)
  python harness/check_invariants.py --settled 360       # wait up to 360 s for everything to settle, then also
                                                         # require reserved = 0, no active holds, no active orders

Checks (the Definition of Done plus the design's invariants):
  stock      sold + reserved + available = initial, for every SKU and node
  stock      no node below its safety stock (available >= min(safety, initial)); no negative quantities
  holds      reserved = units in HELD / CHECKING_OUT reservations, per SKU and node
  sales      sold = units in shipments, per SKU and node (no order allocated to a node without stock)
  orders     at most one order per reservation and per idempotency key; shipments only for CONFIRMED orders;
             every CONFIRMED order's shipments cover exactly its reserved lines
  money      CONFIRMED order  <=> provider holds a charge of exactly the order amount
             DECLINED / FAILED order => provider holds no money for it
             every money-holding charge belongs to an order (no orphan charge)
  settled    (--settled) reserved = 0, no HELD/CHECKING_OUT reservation, no order mid-saga
Exit code 0 when every check passes, 1 otherwise. Report: harness/out/invariants.json.
"""
from __future__ import annotations

import argparse
import sys

import common
from common import ACTIVE_ORDER_STATUSES, banner, connect, wait_until_quiet, write_json

CHECKS: list[tuple[str, str]] = [
    ("conservation: sold + reserved + available = initial",
     "SELECT sku, node_id, initial, available, reserved, sold FROM stock WHERE available + reserved + sold <> initial"),
    ("no node below safety stock",
     "SELECT sku, node_id, available, safety_stock FROM stock WHERE available < LEAST(safety_stock, initial)"),
    ("no negative quantities",
     "SELECT sku, node_id, available, reserved, sold FROM stock WHERE available < 0 OR reserved < 0 OR sold < 0"),
    ("reserved = units held by active reservations",
     """SELECT s.sku, s.node_id, s.reserved, COALESCE(h.held, 0)
          FROM stock s LEFT JOIN (SELECT l.sku, l.node_id, SUM(l.qty) AS held FROM reservation_lines l
                                    JOIN reservations r USING (reservation_id)
                                   WHERE r.status IN ('HELD', 'CHECKING_OUT') GROUP BY 1, 2) h USING (sku, node_id)
         WHERE s.reserved <> COALESCE(h.held, 0)"""),
    ("sold = units in shipments",
     """SELECT s.sku, s.node_id, s.sold, COALESCE(x.shipped, 0)
          FROM stock s LEFT JOIN (SELECT sl.sku, sh.node_id, SUM(sl.qty) AS shipped FROM shipment_lines sl
                                    JOIN shipments sh USING (shipment_id) GROUP BY 1, 2) x USING (sku, node_id)
         WHERE s.sold <> COALESCE(x.shipped, 0)"""),
    ("every shipment line has a stock row at its node",
     """SELECT sh.order_id, sh.node_id, sl.sku FROM shipments sh JOIN shipment_lines sl USING (shipment_id)
         LEFT JOIN stock s ON s.sku = sl.sku AND s.node_id = sh.node_id WHERE s.sku IS NULL"""),
    ("at most one order per reservation",
     "SELECT reservation_id, count(*) FROM orders GROUP BY 1 HAVING count(*) > 1"),
    ("at most one order per idempotency key",
     "SELECT order_id, count(*) FROM idempotency_keys WHERE order_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1"),
    ("shipments only for CONFIRMED orders",
     "SELECT DISTINCT o.order_id, o.status FROM orders o JOIN shipments sh USING (order_id) WHERE o.status <> 'CONFIRMED'"),
    ("every CONFIRMED order ships exactly its reserved lines",
     """WITH want AS (SELECT o.order_id, l.sku, l.node_id, l.qty FROM orders o JOIN reservation_lines l USING (reservation_id)
                       WHERE o.status = 'CONFIRMED'),
             got AS (SELECT sh.order_id, sl.sku, sh.node_id, sl.qty FROM shipments sh JOIN shipment_lines sl USING (shipment_id))
        SELECT * FROM (SELECT * FROM want EXCEPT SELECT * FROM got) a
        UNION ALL SELECT * FROM (SELECT * FROM got EXCEPT SELECT * FROM want) b"""),
    ("CONFIRMED orders have shipments, and reservations are CONSUMED",
     """SELECT o.order_id, r.status FROM orders o JOIN reservations r USING (reservation_id)
         WHERE o.status = 'CONFIRMED' AND (r.status <> 'CONSUMED'
               OR NOT EXISTS (SELECT 1 FROM shipments sh WHERE sh.order_id = o.order_id))"""),
]

SETTLED_CHECKS: list[tuple[str, str]] = [
    ("settled: reserved stock = 0", "SELECT sku, node_id, reserved FROM stock WHERE reserved <> 0"),
    ("settled: no HELD / CHECKING_OUT reservation",
     "SELECT reservation_id, status FROM reservations WHERE status IN ('HELD', 'CHECKING_OUT')"),
    ("settled: no order mid-saga",
     f"SELECT order_id, status FROM orders WHERE status IN {tuple(ACTIVE_ORDER_STATUSES)}"),
]


def money_checks(settled: bool) -> list[tuple[str, list]]:
    """Compare the application's orders with the payment provider's ledger (a separate database)."""
    with connect() as conn:
        orders = {ref: (oid, status, amount) for oid, status, amount, ref in conn.execute(
            "SELECT order_id, status, amount_minor, payment_ref FROM orders")}
    with connect(common.PAYMENTS_URL) as pay:
        ledger = {ref: (status, amount) for ref, status, amount in pay.execute(
            "SELECT payment_ref, status, amount_minor FROM payments")}
    confirmed_bad, failed_holding, orphans = [], [], []
    for ref, (oid, status, amount) in orders.items():
        p = ledger.get(ref)
        holds = p is not None and p[0] == "CHARGED"
        if status == "CONFIRMED" and not (holds and p[1] == amount):
            confirmed_bad.append({"order_id": str(oid), "amount": amount, "provider": p})
        if status in ("PAYMENT_DECLINED", "PAYMENT_FAILED") and holds:
            failed_holding.append({"order_id": str(oid), "status": status, "provider": p})
    for ref, (status, amount) in ledger.items():
        order = orders.get(ref)
        # A charge is an orphan if no order exists for it, or (once settled) if its order is not CONFIRMED.
        if status == "CHARGED" and (order is None or (settled and order[1] != "CONFIRMED")):
            orphans.append({"payment_ref": ref, "amount": amount, "order": order and order[1]})
    held = sum(a for s, a in ledger.values() if s == "CHARGED")
    confirmed_total = sum(a for _, s, a in orders.values() if s == "CONFIRMED")
    totals = [] if not settled or held == confirmed_total else [{"provider_holds": held, "confirmed_orders_total": confirmed_total}]
    return [
        ("money: every CONFIRMED order is charged exactly its amount", confirmed_bad),
        ("money: declined / failed orders hold no money", failed_holding),
        ("money: no charge without a matching order", orphans),
        ("money: provider total held = sum of CONFIRMED orders (settled)", totals),
    ]


def run(settled: bool) -> dict:
    results = []
    with connect() as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")   # one consistent snapshot
            for name, sql in CHECKS + (SETTLED_CHECKS if settled else []):
                rows = conn.execute(sql).fetchall()
                results.append({"check": name, "ok": not rows, "violations": len(rows),
                                "examples": [list(map(str, r)) for r in rows[:5]]})
            totals = dict(zip(("initial", "available", "reserved", "sold", "safety"), conn.execute(
                "SELECT COALESCE(sum(initial),0), COALESCE(sum(available),0), COALESCE(sum(reserved),0), "
                "COALESCE(sum(sold),0), COALESCE(sum(safety_stock),0) FROM stock").fetchone()))
            orders = dict(conn.execute("SELECT status, count(*) FROM orders GROUP BY 1").fetchall())
            reservations = dict(conn.execute("SELECT status, count(*) FROM reservations GROUP BY 1").fetchall())
    for name, rows in money_checks(settled):
        results.append({"check": name, "ok": not rows, "violations": len(rows), "examples": rows[:5]})
    return {"settled_mode": settled, "ok": all(r["ok"] for r in results), "stock_totals": totals,
            "orders_by_status": orders, "reservations_by_status": reservations, "checks": results}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--settled", type=float, metavar="SECONDS", default=None,
                    help="wait up to SECONDS for the system to settle, then also apply the settled checks")
    args = ap.parse_args()

    settle_info = None
    if args.settled is not None:
        print(f"Waiting up to {args.settled:.0f} s for holds to expire and sagas to finish ...")
        ok, state = wait_until_quiet(args.settled)
        settle_info = {"settled_within_timeout": ok, "last_state": state}
        print(f"  settled: {ok}; last observed: {state}")

    report = run(settled=args.settled is not None)
    report["settle"] = settle_info
    path = write_json("invariants.json", report)

    banner("Invariants " + ("PASS" if report["ok"] else "FAIL"))
    for r in report["checks"]:
        print(f"  [{'PASS' if r['ok'] else 'FAIL'}] {r['check']}" + ("" if r["ok"] else f"  ({r['violations']}: {r['examples']})"))
    print(f"  stock totals: {report['stock_totals']}")
    print(f"  orders: {report['orders_by_status']}")
    print(f"  reservations: {report['reservations_by_status']}")
    print(f"  report: {path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
