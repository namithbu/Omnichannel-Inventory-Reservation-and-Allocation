"""Test data helper: an isolated slice of the catalogue (unique prefix) plus invariant checks.

Every test gets its own prefix for SKUs, nodes and its delivery zone, so tests never see each other's
rows, even on the shared database the replicas use.
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Iterable, Mapping

import psycopg


class World:
    def __init__(self, database_url: str) -> None:
        self.url = database_url
        self.prefix = f"t{uuid.uuid4().hex[:10]}-"
        self.zone = self.prefix + "Z"

    # --- names ---------------------------------------------------------------------------------------------
    def sku(self, name: str) -> str:
        return self.prefix + name

    def node(self, name: str) -> str:
        return self.prefix + name

    def lines(self, short: Mapping[str, int]) -> dict[str, int]:
        return {self.sku(s): q for s, q in short.items()}

    def new_key(self) -> str:
        """A fresh idempotency key, prefixed so cleanup can find it."""
        return self.prefix + uuid.uuid4().hex

    def reservation_count(self) -> int:
        return sum(self.statuses().values())

    # --- setup / teardown ----------------------------------------------------------------------------------
    def seed(self, rows: Iterable[tuple], km: Mapping[str, int]) -> World:
        """rows: (sku, node, available) or (sku, node, available, safety_stock), short names.
        km: {node: km to this world's zone}; nodes absent from km do not serve the zone."""
        rows = [r if len(r) == 4 else (*r, 0) for r in rows]
        skus = sorted({r[0] for r in rows})
        nodes = sorted({r[1] for r in rows} | set(km))
        with psycopg.connect(self.url, autocommit=True) as conn, conn.transaction():
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO skus (sku, price_minor) VALUES (%s, 1000)",
                                [(self.sku(s),) for s in skus])
                cur.executemany("INSERT INTO nodes (node_id, kind, name) VALUES (%s, 'STORE', %s)",
                                [(self.node(n), n) for n in nodes])
                cur.executemany("INSERT INTO node_distances (zone_id, node_id, km) VALUES (%s, %s, %s)",
                                [(self.zone, self.node(n), d) for n, d in km.items()])
                cur.executemany(
                    "INSERT INTO stock (sku, node_id, initial, available, safety_stock) VALUES (%s, %s, %s, %s, %s)",
                    [(self.sku(s), self.node(n), a, a, safety) for s, n, a, safety in rows])
        return self

    def cleanup(self) -> None:
        like = self.prefix + "%"
        orders = "SELECT order_id FROM orders o JOIN reservations r USING (reservation_id) WHERE r.zone_id = %s"
        with psycopg.connect(self.url, autocommit=True) as conn, conn.transaction():
            conn.execute("DELETE FROM idempotency_keys WHERE idem_key LIKE %s", (like,))
            conn.execute(f"DELETE FROM idempotency_keys WHERE order_id IN ({orders})", (self.zone,))
            conn.execute(f"DELETE FROM shipment_lines WHERE shipment_id IN (SELECT shipment_id FROM shipments "
                         f"WHERE order_id IN ({orders}))", (self.zone,))
            conn.execute(f"DELETE FROM shipments WHERE order_id IN ({orders})", (self.zone,))
            conn.execute(f"DELETE FROM order_events WHERE order_id IN ({orders})", (self.zone,))
            conn.execute(f"DELETE FROM orders WHERE order_id IN ({orders})", (self.zone,))
            conn.execute("DELETE FROM reservation_lines WHERE sku LIKE %s", (like,))
            conn.execute("DELETE FROM reservations WHERE zone_id = %s", (self.zone,))
            conn.execute("DELETE FROM stock WHERE sku LIKE %s", (like,))
            conn.execute("DELETE FROM node_distances WHERE node_id LIKE %s", (like,))
            conn.execute("DELETE FROM nodes WHERE node_id LIKE %s", (like,))
            conn.execute("DELETE FROM skus WHERE sku LIKE %s", (like,))

    # --- observation ---------------------------------------------------------------------------------------
    def stock(self, sku: str, node: str) -> tuple[int, int, int]:
        """(available, reserved, sold) for short names."""
        with psycopg.connect(self.url) as conn:
            return conn.execute("SELECT available, reserved, sold FROM stock WHERE sku = %s AND node_id = %s",
                                (self.sku(sku), self.node(node))).fetchone()

    def totals(self) -> tuple[int, int, int, int]:
        """(initial, available, reserved, sold) summed over this world's stock."""
        with psycopg.connect(self.url) as conn:
            return conn.execute(
                "SELECT sum(initial), sum(available), sum(reserved), sum(sold) FROM stock WHERE sku LIKE %s",
                (self.prefix + "%",)).fetchone()

    def statuses(self) -> dict[str, int]:
        with psycopg.connect(self.url) as conn:
            return dict(conn.execute(
                "SELECT status, count(*) FROM reservations WHERE zone_id = %s GROUP BY status",
                (self.zone,)).fetchall())

    def lines_of(self, reservation_id) -> dict[tuple[str, str], int]:
        with psycopg.connect(self.url) as conn:
            rows = conn.execute("SELECT sku, node_id, qty FROM reservation_lines WHERE reservation_id = %s",
                                (reservation_id,)).fetchall()
        return {(s.removeprefix(self.prefix), n.removeprefix(self.prefix)): q for s, n, q in rows}

    # --- time travel -----------------------------------------------------------------------------------------
    def expire_all_held(self) -> int:
        """Move every HELD reservation's expiry into the past (the sweeper decides by DB time)."""
        with psycopg.connect(self.url, autocommit=True) as conn:
            return conn.execute(
                "UPDATE reservations SET expires_at = now() - interval '1 second' "
                "WHERE zone_id = %s AND status = 'HELD'", (self.zone,)).rowcount

    def wait_until_all_due(self, timeout_s: float = 10.0) -> None:
        """Wait until every HELD reservation is past its expiry by DATABASE time, which is what the sweeper
        uses. A fixed sleep in the test process is not enough: under heavy host load the VM's wall clock can
        lag the monotonic clock the test sleeps on."""
        deadline = time.monotonic() + timeout_s
        while True:
            with psycopg.connect(self.url) as conn:
                pending = conn.execute(
                    "SELECT count(*) FROM reservations WHERE zone_id = %s AND status = 'HELD' "
                    "AND expires_at >= now()", (self.zone,)).fetchone()[0]
            if not pending:
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"{pending} reservations still not due after {timeout_s}s")
            time.sleep(0.05)

    def wait_until_no_held(self, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        while self.statuses().get("HELD", 0):
            if time.monotonic() > deadline:
                raise AssertionError(f"reservations still HELD after {timeout_s}s: {self.statuses()}")
            time.sleep(0.1)

    # --- invariants (DESIGN §5.3) ----------------------------------------------------------------------------
    def assert_invariants(self) -> None:
        """I1 conservation, I2 safety floor, I3 non-negative, I4 reserved = sum of active reservation lines."""
        with psycopg.connect(self.url) as conn:
            bad = conn.execute(
                """
                SELECT s.sku, s.node_id, s.initial, s.available, s.reserved, s.sold, s.safety_stock,
                       COALESCE(h.held, 0) AS held
                  FROM stock s
                  LEFT JOIN (SELECT l.sku, l.node_id, SUM(l.qty) AS held
                               FROM reservation_lines l JOIN reservations r USING (reservation_id)
                              WHERE r.status IN ('HELD', 'CHECKING_OUT')
                              GROUP BY l.sku, l.node_id) h USING (sku, node_id)
                 WHERE s.sku LIKE %s
                   AND (s.available + s.reserved + s.sold <> s.initial
                        OR s.available < LEAST(s.safety_stock, s.initial)
                        OR s.reserved < 0 OR s.sold < 0
                        OR s.reserved <> COALESCE(h.held, 0))
                """,
                (self.prefix + "%",)).fetchall()
        assert not bad, f"invariant violations: {bad}"
        # I5: sold units are exactly the units in shipments (nothing allocated without stock, nothing lost).
        with psycopg.connect(self.url) as conn:
            bad_sold = conn.execute(
                """
                SELECT s.sku, s.node_id, s.sold, COALESCE(x.shipped, 0)
                  FROM stock s
                  LEFT JOIN (SELECT sl.sku, sh.node_id, SUM(sl.qty) AS shipped
                               FROM shipment_lines sl JOIN shipments sh USING (shipment_id)
                              GROUP BY sl.sku, sh.node_id) x USING (sku, node_id)
                 WHERE s.sku LIKE %s AND s.sold <> COALESCE(x.shipped, 0)
                """, (self.prefix + "%",)).fetchall()
        assert not bad_sold, f"sold != shipped: {bad_sold}"

    # --- orders and money --------------------------------------------------------------------------------------
    def orders(self) -> list[tuple]:
        """(order_id, status, amount_minor, payment_ref, reservation_id) for this world's orders."""
        with psycopg.connect(self.url) as conn:
            return conn.execute(
                "SELECT o.order_id, o.status, o.amount_minor, o.payment_ref, o.reservation_id FROM orders o "
                "JOIN reservations r USING (reservation_id) WHERE r.zone_id = %s ORDER BY o.created_at",
                (self.zone,)).fetchall()

    def order_events(self, order_id) -> list[tuple[str | None, str]]:
        with psycopg.connect(self.url) as conn:
            return conn.execute("SELECT from_status, to_status FROM order_events WHERE order_id = %s "
                                "ORDER BY event_id", (order_id,)).fetchall()

    def reservation_status(self, reservation_id) -> str:
        with psycopg.connect(self.url) as conn:
            return conn.execute("SELECT status FROM reservations WHERE reservation_id = %s",
                                (reservation_id,)).fetchone()[0]

    def expire_order_leases(self) -> int:
        """Time travel: make every active order of this world look abandoned by its owner."""
        with psycopg.connect(self.url, autocommit=True) as conn:
            return conn.execute(
                "UPDATE orders SET lease_until = now() - interval '1 second' WHERE reservation_id IN "
                "(SELECT reservation_id FROM reservations WHERE zone_id = %s) "
                "AND status IN ('PAYMENT_PENDING','PAYMENT_UNKNOWN','PAID','VOIDING')", (self.zone,)).rowcount

    def assert_money_consistent(self, payments_url: str) -> None:
        """Settled orders and the provider agree: money is held exactly for CONFIRMED orders; declined/failed
        orders hold none. In-flight orders (pending, unknown, paid, voiding) are not judged."""
        with psycopg.connect(payments_url) as conn:
            pay = {ref: (status, amount, captured, refunded) for ref, status, amount, captured, refunded in conn.execute(
                "SELECT payment_ref, status, amount_minor, captured, refunded FROM payments WHERE payment_ref = ANY(%s)",
                ([o[3] for o in self.orders()],)).fetchall()}
        for order_id, status, amount, ref, _ in self.orders():
            p = pay.get(ref)
            held = p is not None and p[0] == "CHARGED"
            if status == "CONFIRMED":
                assert held and p[1] == amount, f"CONFIRMED order {order_id} without a matching charge: {p}"
            elif status in ("PAYMENT_DECLINED", "PAYMENT_FAILED"):
                assert not held, f"{status} order {order_id} but the provider holds money: {p}"
