"""Read model, in-process, against a fresh Postgres and the real payment mock.

A private database means no replica worker or sweeper touches these rows, so every lifecycle state
(including transient ones like PAYMENT_PENDING, PAYMENT_UNKNOWN, PAID, VOIDING) can be produced and read
deterministically.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json

import psycopg
import pytest

from inventory.checkout import CheckoutRequest, mark_paid, process_checkout
from inventory.db import read_snapshot, run_tx
from inventory.read_api import PAYMENT_STATE, fetch_order, fetch_reservation, fetch_stock
from inventory.saga_worker import recover_once
from inventory.sweeper import sweep_expired
from tests.integration.conftest import open_pool
from tests.integration.test_checkout_saga import hold, recover_all, saga, settings, started_order  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
def w(world):
    return world.seed([("A", "N1", 10, 2), ("B", "N2", 6)], km={"N1": 5, "N2": 20})


async def read(pool, fn, *args):
    return await read_snapshot(pool, lambda conn: fn(conn, *args))


def test_every_order_status_has_a_payment_state():
    with_check = {"PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID", "CONFIRMED", "PAYMENT_DECLINED", "VOIDING",
                  "PAYMENT_FAILED"}                                 # orders_status_valid in migration 001
    assert set(PAYMENT_STATE) == with_check


def test_read_snapshot_cannot_write(fresh_db):
    async def main():
        async with open_pool(fresh_db) as pool:
            await read_snapshot(pool, lambda conn: conn.execute(
                "INSERT INTO skus (sku, price_minor) VALUES ('X', 1)"))
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        asyncio.run(main())


def test_stock_quantities_follow_holds_sales_and_releases(settings, w):  # noqa: F811
    async def main():
        async with saga(settings) as ctx:
            snaps = [await read(ctx.pool, fetch_stock, w.sku("A"))]
            r = await hold(ctx, w, {"A": 3})
            snaps.append(await read(ctx.pool, fetch_stock, w.sku("A")))
            await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))
            snaps.append(await read(ctx.pool, fetch_stock, w.sku("A")))
            r2 = await hold(ctx, w, {"A": 2}, ttl_s=1)
            await asyncio.to_thread(w.wait_until_all_due)
            await sweep_expired(ctx.pool, 10)
            snaps.append(await read(ctx.pool, fetch_stock, w.sku("A")))
            return snaps, r2
    snaps, _ = asyncio.run(main())
    n1 = [s["nodes"][0] for s in snaps]
    #                (initial, available, reserved, sold, safety, sellable, on_hand)
    rows = [(n["initial"], n["available"], n["reserved"], n["sold"], n["safety_stock"], n["sellable"], n["on_hand"])
            for n in n1]
    assert rows == [(10, 10, 0, 0, 2, 8, 10),      # before anything
                    (10, 7, 3, 0, 2, 5, 10),       # held: available -> reserved, still on hand
                    (10, 7, 0, 3, 2, 5, 7),        # sold: reserved -> sold, no longer on hand
                    (10, 7, 0, 3, 2, 5, 7)]        # a 2-unit hold expired and was released
    for n in n1:
        assert n["available"] + n["reserved"] + n["sold"] == n["initial"]
    assert snaps[0]["totals"]["initial"] == 10 and snaps[0]["nodes"][0]["kind"] == "STORE"


def test_unknown_sku_reads_as_none_and_known_sku_without_stock_is_empty(settings, w):  # noqa: F811
    with psycopg.connect(w.url, autocommit=True) as conn:
        conn.execute("INSERT INTO skus (sku, price_minor) VALUES (%s, 100)", (w.sku("EMPTY"),))

    async def main():
        async with open_pool(w.url) as pool:
            return await read(pool, fetch_stock, w.sku("NOPE")), await read(pool, fetch_stock, w.sku("EMPTY"))
    missing, empty = asyncio.run(main())
    assert missing is None
    assert empty["nodes"] == [] and empty["totals"]["initial"] == 0


def test_reservation_states_as_the_lifecycle_moves(settings, w):  # noqa: F811
    async def main():
        async with saga(settings) as ctx:
            out = {}
            lapsed = await hold(ctx, w, {"B": 1}, ttl_s=1)                 # the only HELD one while we wait
            await asyncio.to_thread(w.wait_until_all_due)
            out["lapsed"] = await read(ctx.pool, fetch_reservation, lapsed.reservation_id)
            await sweep_expired(ctx.pool, 10)
            out["expired"] = await read(ctx.pool, fetch_reservation, lapsed.reservation_id)
            held = await hold(ctx, w, {"A": 1, "B": 2})
            out["held"] = await read(ctx.pool, fetch_reservation, held.reservation_id)
            order, *_ = await started_order(ctx, w, {"A": 1})       # handler died after START
            out["checking_out"] = await read(ctx.pool, fetch_reservation, order.reservation_id)
            await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", held.reservation_id))
            out["consumed"] = await read(ctx.pool, fetch_reservation, held.reservation_id)
            declined = await hold(ctx, w, {"A": 1})
            await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_decline", declined.reservation_id))
            out["released"] = await read(ctx.pool, fetch_reservation, declined.reservation_id)
            return out
    s = asyncio.run(main())

    assert (s["held"]["status"], s["held"]["checkoutable"], s["held"]["order"]) == ("HELD", True, None)
    assert s["held"]["lines"] == [{"sku": w.sku("A"), "qty": 1}, {"sku": w.sku("B"), "qty": 2}]
    assert s["held"]["allocation"] == [{"sku": w.sku("A"), "node_id": w.node("N1"), "qty": 1, "km": 5},
                                       {"sku": w.sku("B"), "node_id": w.node("N2"), "qty": 2, "km": 20}]
    assert (s["lapsed"]["status"], s["lapsed"]["checkoutable"]) == ("HELD", False)    # lapsed, not yet swept
    assert (s["expired"]["status"], s["expired"]["checkoutable"]) == ("EXPIRED", False)
    assert s["checking_out"]["status"] == "CHECKING_OUT"
    assert s["checking_out"]["order"]["status"] == "PAYMENT_PENDING"
    assert s["consumed"]["status"] == "CONSUMED" and s["consumed"]["order"]["status"] == "CONFIRMED"
    assert s["released"]["status"] == "RELEASED" and s["released"]["order"]["status"] == "PAYMENT_DECLINED"


def test_order_states_including_transient_and_recovered_ones(settings, w):  # noqa: F811
    async def main():
        out = {}
        async with open_pool(settings.database_url, max_size=20) as pool:
            # First, while it is the only order: provider down past the deadline -> VOIDING (void unreachable).
            dead = dataclasses.replace(settings, unknown_deadline_s=0)
            async with saga(dead, payment_url="http://127.0.0.1:1", pool=pool, actor="r/recovery") as down:
                lost = await process_checkout(down, w.new_key(), CheckoutRequest(
                    "tok_ok", (await hold(down, w, {"B": 1})).reservation_id))
                lost_id = json.loads(lost.body)["order_id"]
                await recover_once(down)
                out["voiding"] = await read(pool, fetch_order, lost_id)
            # Then orders frozen mid-saga (no worker runs on this private database until we call it).
            async with saga(settings, pool=pool) as ctx:
                pending, *_ = await started_order(ctx, w, {"A": 1})
                out["pending"] = await read(pool, fetch_order, pending.order_id)
                paid, *_ = await started_order(ctx, w, {"A": 1}, charge_token="tok_ok", paid=True)
                out["paid"] = await read(pool, fetch_order, paid.order_id)
                unknown = await process_checkout(ctx, w.new_key(), CheckoutRequest(
                    "tok_timeout_charged", (await hold(ctx, w, {"B": 1})).reservation_id))
                unknown_id = json.loads(unknown.body)["order_id"]
                out["unknown"] = await read(pool, fetch_order, unknown_id)
            async with saga(settings, pool=pool, actor="r/recovery") as rec:
                await recover_all(rec, w)                                 # everything settles
                for name, oid in (("pending_after", pending.order_id), ("paid_after", paid.order_id),
                                  ("unknown_after", unknown_id), ("voiding_after", lost_id)):
                    out[name] = await read(pool, fetch_order, oid)
        return out
    s = asyncio.run(main())

    def view(o):
        return o["status"], o["final"], o["payment"]["state"], len(o["shipments"])
    assert view(s["pending"]) == ("PAYMENT_PENDING", False, "pending", 0)
    assert view(s["paid"]) == ("PAID", False, "charged", 0)
    assert view(s["unknown"]) == ("PAYMENT_UNKNOWN", False, "unknown", 0)
    assert s["unknown"]["payment"]["unknown_since"] is not None
    assert view(s["voiding"]) == ("VOIDING", False, "voiding", 0)
    assert view(s["pending_after"]) == ("PAYMENT_FAILED", True, "voided", 0)   # died before charging
    assert view(s["paid_after"]) == ("CONFIRMED", True, "charged", 1)
    assert view(s["unknown_after"]) == ("CONFIRMED", True, "charged", 1)
    assert view(s["voiding_after"]) == ("PAYMENT_FAILED", True, "voided", 0)
    # The history says who did what: recovery finished these orders.
    assert s["unknown_after"]["history"][-1]["by"] == "r/recovery"
    assert [h["to"] for h in s["unknown_after"]["history"]] == ["PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID", "CONFIRMED"]
    assert s["voiding"]["failure_reason"] == "provider unreachable past the unknown-outcome deadline"


def test_reads_never_see_a_half_applied_checkout(settings, world):  # noqa: F811
    """While 15 checkouts confirm, poll their reservations and orders. Each response comes from one snapshot,
    so a CONSUMED reservation always shows a CONFIRMED order, and a CONFIRMED order always has its shipments."""
    w = world.seed([("A", "N1", 50), ("B", "N2", 50)], km={"N1": 1, "N2": 2})
    torn = []

    async def main():
        async with saga(settings) as ctx:
            held = [await hold(ctx, w, {"A": 1, "B": 1}) for _ in range(15)]
            stop = asyncio.Event()

            async def reader():
                while not stop.is_set():
                    for r in held:
                        res = await read(ctx.pool, fetch_reservation, r.reservation_id)
                        if res["status"] == "CONSUMED" and res["order"]["status"] != "CONFIRMED":
                            torn.append(res)
                        if res["order"]:
                            o = await read(ctx.pool, fetch_order, res["order"]["order_id"])
                            if (o["status"] == "CONFIRMED") != bool(o["shipments"]):
                                torn.append(o)
            readers = [asyncio.create_task(reader()) for _ in range(3)]
            await asyncio.gather(*[process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))
                                   for r in held])
            stop.set()
            await asyncio.gather(*readers)
    asyncio.run(main())
    assert torn == []
    assert all(o[1] == "CONFIRMED" for o in w.orders())
