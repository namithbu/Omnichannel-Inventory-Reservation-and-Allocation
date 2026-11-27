"""Checkout saga and recovery, in-process, against a fresh Postgres and the REAL payment mock.

A private database keeps the running replicas' recovery workers away, so each test controls exactly when
recovery runs. "Crashes" are produced by stopping the saga at a given step (as a killed process would) and
expiring the order lease; the real-process SIGKILL tests are in test_checkout_crash.py.
"""
from __future__ import annotations

import asyncio
import random
import uuid
from contextlib import asynccontextmanager

import psycopg
import pytest

from inventory import idempotency
from inventory.allocator import SearchLimits
from inventory.checkout import (
    ENDPOINT, CheckoutRequest, SagaContext, mark_paid, process_checkout, start_checkout,
)
from inventory.config import Settings
from inventory.db import run_tx
from inventory.payments import PaymentClient
from inventory.reservations import OutOfStock, Reserved, reserve
from inventory.saga_worker import claim_due, recover, recover_once
from inventory.sweeper import sweep_expired
from tests.integration.conftest import open_pool

pytestmark = pytest.mark.integration


@pytest.fixture
def settings(fresh_db, payment_url):
    return Settings(replica_id="test", database_url=fresh_db, db_pool_min=1, db_pool_max=30,
                    db_statement_timeout_ms=10_000, log_level="INFO", payment_url=payment_url)


@pytest.fixture
def seeded(world):
    return world.seed([("A", "N1", 10), ("B", "N2", 10)], km={"N1": 5, "N2": 20})


@asynccontextmanager
async def saga(settings, actor="test/checkout", payment_url=None, pool=None):
    payments = PaymentClient(payment_url or settings.payment_url, settings.payment_timeout_s)
    try:
        if pool is not None:
            yield SagaContext(pool, settings, payments, actor)
        else:
            async with open_pool(settings.database_url, max_size=30) as own:
                yield SagaContext(own, settings, payments, actor)
    finally:
        await payments.aclose()


def run(coro_factory):
    return asyncio.run(coro_factory())


async def hold(ctx, world, short_lines, ttl_s=300) -> Reserved:
    r = await reserve(ctx.pool, world.zone, world.lines(short_lines), ttl_s=ttl_s, limits=SearchLimits(),
                      max_attempts=5)
    assert isinstance(r, Reserved), r
    return r


async def recover_all(ctx, world, rounds=10) -> list[str]:
    outcomes = []
    for _ in range(rounds):
        world.expire_order_leases()
        got = await recover_once(ctx)
        outcomes += got
        if not got:
            break
    return outcomes


def payment(payments_database_url, ref):
    with psycopg.connect(payments_database_url) as conn:
        return conn.execute("SELECT status, amount_minor, captured, refunded FROM payments WHERE payment_ref = %s",
                            (ref,)).fetchone()


def key_row(world, order_id):
    with psycopg.connect(world.url) as conn:
        return conn.execute("SELECT status, response_code, response_body FROM idempotency_keys WHERE order_id = %s",
                            (order_id,)).fetchone()


def check(world, payments_database_url):
    world.assert_invariants()
    world.assert_money_consistent(payments_database_url)


# --- normal checkout -------------------------------------------------------------------------------------------------

def test_successful_checkout_confirms_order_sells_stock_and_charges_once(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 2, "B": 1})
            return r, await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))
    r, resp = run(main)

    assert resp.status_code == 201
    [(order_id, status, amount, ref, rid)] = w.orders()
    assert (status, amount, rid) == ("CONFIRMED", 3000, r.reservation_id)
    assert w.reservation_status(rid) == "CONSUMED"
    assert w.stock("A", "N1") == (8, 0, 2) and w.stock("B", "N2") == (9, 0, 1)
    assert payment(payments_database_url, ref) == ("CHARGED", 3000, True, False)
    assert w.order_events(order_id) == [(None, "PAYMENT_PENDING"), ("PAYMENT_PENDING", "PAID"), ("PAID", "CONFIRMED")]
    assert key_row(w, order_id)[:2] == ("DONE", 201)
    assert '"shipments":[{"node_id":"' + w.node("N1") + '","km":5' in resp.body
    check(w, payments_database_url)


def test_declined_payment_releases_stock_and_creates_no_allocation(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 3})
            assert w.stock("A", "N1") == (7, 3, 0)
            return await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_decline", r.reservation_id))
    resp = run(main)

    assert resp.status_code == 402 and '"PAYMENT_DECLINED"' in resp.body
    [(order_id, status, _, ref, rid)] = w.orders()
    assert status == "PAYMENT_DECLINED" and w.reservation_status(rid) == "RELEASED"
    assert w.stock("A", "N1") == (10, 0, 0)                      # back to its prior level
    assert payment(payments_database_url, ref)[0] == "DECLINED"
    check(w, payments_database_url)


def test_unknown_expired_and_used_reservations_are_refused_without_charging(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            missing = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", uuid.uuid4()))
            expired = await hold(ctx, w, {"A": 1}, ttl_s=1)
            await asyncio.to_thread(w.wait_until_all_due)            # expired, but not swept yet
            late = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", expired.reservation_id))
            used = await hold(ctx, w, {"B": 1})
            first = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", used.reservation_id))
            again = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", used.reservation_id))
            return missing, late, first, again
    missing, late, first, again = run(main)

    assert missing.status_code == 404 and '"RESERVATION_NOT_FOUND"' in missing.body
    assert late.status_code == 409 and '"expired":true' in late.body
    assert first.status_code == 201
    assert again.status_code == 409 and '"reservation_status":"CONSUMED"' in again.body
    assert len(w.orders()) == 1                                   # only the valid checkout made an order
    check(w, payments_database_url)


def test_replay_with_the_same_key_returns_the_same_order_without_a_second_charge(settings, seeded):
    w = seeded
    key = w.new_key()

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 1})
            req = CheckoutRequest("tok_ok", r.reservation_id)
            return await process_checkout(ctx, key, req), await process_checkout(ctx, key, req)
    first, again = run(main)
    assert again.body == first.body and again.headers == {"Idempotent-Replayed": "true"}
    assert len(w.orders()) == 1


def test_inline_checkout_reserves_and_confirms_in_one_request(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            ok = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", zone=w.zone, lines=w.lines({"B": 2})))
            short = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", zone=w.zone, lines=w.lines({"B": 99})))
            unknown = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", zone=w.zone, lines=w.lines({"Z": 1})))
            return ok, short, unknown
    ok, short, unknown = run(main)
    assert ok.status_code == 201 and w.stock("B", "N2") == (8, 0, 2)
    assert short.status_code == 409 and '"OUT_OF_STOCK"' in short.body
    assert unknown.status_code == 422 and '"UNKNOWN_SKU"' in unknown.body
    assert [o[1] for o in w.orders()] == ["CONFIRMED"]
    check(w, payments_database_url)


# --- payment uncertainty ---------------------------------------------------------------------------------------------

def test_charge_succeeded_but_response_lost_is_confirmed_by_recovery(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 2})
            resp = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_timeout_charged", r.reservation_id))
            assert w.stock("A", "N1") == (8, 2, 0)               # unknown: stock stays held
            return resp, await recover_all(ctx, w)
    resp, outcomes = run(main)

    assert resp.status_code == 202 and '"PAYMENT_UNKNOWN"' in resp.body
    assert outcomes == ["confirmed"]
    [(order_id, status, _, ref, _)] = w.orders()
    assert status == "CONFIRMED" and w.stock("A", "N1") == (8, 0, 2)
    assert key_row(w, order_id)[1] == 202                        # the first answer the client got is permanent
    assert [e[1] for e in w.order_events(order_id)] == ["PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID", "CONFIRMED"]
    check(w, payments_database_url)


def test_charge_lost_before_processing_is_voided_then_failed_and_a_late_charge_is_refused(
        settings, seeded, payments_database_url, payment_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 2})
            resp = await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_timeout_notcharged", r.reservation_id))
            outcomes = await recover_all(ctx, w)
            ref = w.orders()[0][3]
            late = await ctx.payments.charge(ref, 2000, "tok_ok")    # the lost request finally arrives
            return resp, outcomes, late
    resp, outcomes, late = run(main)

    assert resp.status_code == 202
    assert outcomes == ["failed (voided)"]
    [(order_id, status, _, ref, rid)] = w.orders()
    assert status == "PAYMENT_FAILED" and w.reservation_status(rid) == "RELEASED"
    assert w.stock("A", "N1") == (10, 0, 0)
    assert payment(payments_database_url, ref) == ("VOIDED", None, False, False)   # tombstone
    assert late.value == "UNKNOWN"                               # mock answers VOIDED: no charge happened
    assert [e[1] for e in w.order_events(order_id)][-2:] == ["VOIDING", "PAYMENT_FAILED"]
    check(w, payments_database_url)


def test_provider_unavailable_holds_stock_until_the_deadline_then_fails_safely(settings, seeded, payments_database_url):
    w = seeded
    dead = "http://127.0.0.1:1"

    async def main():
        async with open_pool(settings.database_url, max_size=10) as pool:
            async with saga(settings, payment_url=dead, pool=pool) as down:
                r = await hold(down, w, {"A": 1})
                resp = await process_checkout(down, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))
                before_deadline = await recover_all(down, w, rounds=1)
                held = w.stock("A", "N1")
            past = Settings(**{**settings.__dict__, "unknown_deadline_s": 0})
            async with saga(past, payment_url=dead, pool=pool) as down_past_deadline:
                after_deadline = await recover_all(down_past_deadline, w, rounds=1)
                released = w.stock("A", "N1")
                status_while_down = w.orders()[0][1]
            async with saga(settings, pool=pool) as back_up:
                final = await recover_all(back_up, w)
            return resp, before_deadline, held, after_deadline, released, status_while_down, final
    resp, before, held, after, released, status_while_down, final = run(main)

    assert resp.status_code == 202
    assert before == ["provider unreachable; retry later"] and held == (9, 1, 0)        # stock not released early
    assert after == ["void pending; retry later"] and released == (10, 0, 0)            # deadline: released, void pending
    assert status_while_down == "VOIDING"
    assert final == ["failed (voided)"] and w.orders()[0][1] == "PAYMENT_FAILED"
    check(w, payments_database_url)


# --- crash recovery (handler stopped at each step, lease expired) -----------------------------------------------------

async def started_order(ctx, world, short_lines, *, charge_token=None, paid=False):
    """Run the saga up to a point and stop, as a killed handler would: returns (order, claim)."""
    r = await hold(ctx, world, short_lines)
    key = world.new_key()
    req = CheckoutRequest(charge_token or "tok_ok", r.reservation_id)
    claim = await idempotency.begin(ctx.pool, ENDPOINT, key, idempotency.fingerprint(ENDPOINT, req.canonical()),
                                    lease_s=30, wait_s=0)
    order = await run_tx(ctx.pool, lambda c: start_checkout(c, claim, r.reservation_id, req.card_token, ctx.actor, 10))
    if charge_token:
        await ctx.payments.charge(order.payment_ref, order.amount_minor, charge_token)
    if paid:
        await run_tx(ctx.pool, lambda c: mark_paid(c, order.order_id, ("PAYMENT_PENDING",), ctx.actor))
    return order, key, req


@pytest.mark.parametrize("token, paid, outcome, final, code", [
    (None, False, "failed (voided)", "PAYMENT_FAILED", 402),           # died before charging
    ("tok_ok", False, "confirmed", "CONFIRMED", 201),                  # died after the provider charged
    ("tok_decline", False, "declined", "PAYMENT_DECLINED", 402),       # died after a decline
    ("tok_ok", True, "confirmed", "CONFIRMED", 201),                   # died after PAID, before allocation
])
def test_recovery_finishes_an_order_whose_handler_died(settings, seeded, payments_database_url,
                                                       token, paid, outcome, final, code):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            order, key, req = await started_order(ctx, w, {"A": 2}, charge_token=token, paid=paid)
            assert await recover_once(ctx) == []                  # lease still valid: nobody touches it
            outcomes = await recover_all(ctx, w)
            replay = await process_checkout(ctx, key, req)       # the client retries with its key
            return order, outcomes, replay
    order, outcomes, replay = run(main)

    assert outcomes == [outcome]
    assert w.orders()[0][1] == final
    assert key_row(w, order.order_id)[:2] == ("DONE", code)       # recovery stored the final answer
    assert replay.status_code == code and replay.headers == {"Idempotent-Replayed": "true"}
    assert w.stock("A", "N1") == ((8, 0, 2) if final == "CONFIRMED" else (10, 0, 0))
    check(w, payments_database_url)


def test_concurrent_recovery_workers_finish_each_order_exactly_once(settings, world, payments_database_url):
    w = world.seed([("A", "N1", 100), ("B", "N2", 100)], km={"N1": 1, "N2": 2})
    tokens = ["tok_ok", "tok_decline", None, "tok_ok", "tok_timeout_charged"] * 3

    async def main():
        async with open_pool(settings.database_url, max_size=40) as pool:
            async with saga(settings, pool=pool) as ctx:
                for t in tokens:
                    await started_order(ctx, w, {"A": 1, "B": 1}, charge_token=t)
            workers = [saga(settings, actor=f"w{i}/recovery", pool=pool) for i in range(4)]
            ctxs = [await cm.__aenter__() for cm in workers]
            try:
                w.expire_order_leases()
                for _ in range(6):
                    await asyncio.gather(*[recover_once(c) for c in ctxs])
                    w.expire_order_leases()
            finally:
                for cm in workers:
                    await cm.__aexit__(None, None, None)
    run(main)

    statuses = [o[1] for o in w.orders()]
    assert sorted(set(statuses)) == ["CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED"]
    for order_id, status, *_ in w.orders():
        terminal = [e for e in w.order_events(order_id) if e[1] == status]
        assert len(terminal) == 1, (order_id, w.order_events(order_id))   # reached its end state once
    with psycopg.connect(w.url) as conn:
        dup = conn.execute("SELECT order_id FROM shipments GROUP BY order_id, node_id HAVING count(*) > 1").fetchall()
    assert dup == []
    check(w, payments_database_url)


def test_a_stale_recovery_worker_cannot_apply_a_step_twice(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with open_pool(settings.database_url) as pool:
            async with saga(settings, actor="A/recovery", pool=pool) as a, saga(settings, actor="B/recovery", pool=pool) as b:
                order, *_ = await started_order(a, w, {"A": 1}, charge_token="tok_ok", paid=True)
                w.expire_order_leases()
                stale_claim = await claim_due(a)                  # A claims ... and stalls past its lease
                w.expire_order_leases()
                assert await recover_once(b) == ["confirmed"]     # B takes over and finishes
                return await recover(a, *stale_claim[0])          # A wakes up with its old view
    late = run(main)
    assert late.startswith("superseded")
    order_id = w.orders()[0][0]
    assert [e[1] for e in w.order_events(order_id)].count("CONFIRMED") == 1
    assert w.stock("A", "N1") == (9, 0, 1)
    check(w, payments_database_url)


def test_recovery_racing_a_slow_handler_voids_first_and_the_late_charge_moves_no_money(
        settings, seeded, payments_database_url, monkeypatch):
    """The handler stalls before sending its charge; its lease expires; recovery finds NOT_FOUND, releases the
    stock and tombstones the ref. Then the handler's charge arrives: the provider refuses it, the handler's
    own step is superseded, and it returns the answer recovery stored."""
    w = seeded

    async def main():
        async with open_pool(settings.database_url) as pool:
            async with saga(settings, pool=pool) as handler_ctx, saga(settings, actor="r/recovery", pool=pool) as rec:
                real_charge = handler_ctx.payments.charge

                async def slow_charge(*args):
                    await asyncio.sleep(1.5)
                    return await real_charge(*args)
                monkeypatch.setattr(handler_ctx.payments, "charge", slow_charge)

                r = await hold(handler_ctx, w, {"A": 2})
                handler = asyncio.create_task(process_checkout(handler_ctx, w.new_key(),
                                                               CheckoutRequest("tok_ok", r.reservation_id)))
                await asyncio.sleep(0.5)                          # order created, charge not sent yet
                outcomes = await recover_all(rec, w)
                return outcomes, await handler
    outcomes, resp = run(main)

    assert outcomes == ["failed (voided)"]
    assert resp.status_code == 402 and '"PAYMENT_FAILED"' in resp.body
    [(_, status, _, ref, _)] = w.orders()
    assert status == "PAYMENT_FAILED" and w.stock("A", "N1") == (10, 0, 0)
    assert payment(payments_database_url, ref) == ("VOIDED", None, False, False)   # no money ever taken
    check(w, payments_database_url)


# --- concurrency -----------------------------------------------------------------------------------------------------

def test_twenty_checkouts_of_one_reservation_with_different_keys_make_one_order(settings, seeded, payments_database_url):
    w = seeded

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 1})
            return await asyncio.gather(*[process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))
                                          for _ in range(20)])
    results = run(main)
    assert sorted(x.status_code for x in results) == [201] + [409] * 19
    assert len(w.orders()) == 1 and w.stock("A", "N1") == (9, 0, 1)
    check(w, payments_database_url)


def test_twenty_checkouts_with_one_key_make_one_order_and_one_answer(settings, seeded):
    w = seeded
    key = w.new_key()

    async def main():
        async with saga(settings) as ctx:
            r = await hold(ctx, w, {"A": 1})
            req = CheckoutRequest("tok_ok", r.reservation_id)
            return await asyncio.gather(*[process_checkout(ctx, key, req) for _ in range(20)])
    results = run(main)
    assert {(x.status_code, x.body) for x in results} == {(201, results[0].body)}
    assert len(w.orders()) == 1


def test_expiry_racing_checkout_has_one_winner_per_reservation(settings, world, payments_database_url):
    """Checkouts and the sweeper hit reservations right at their expiry. For each reservation exactly one side
    wins: it is EXPIRED with no order, or it has an order and was never expired."""
    w = world.seed([("A", "N1", 40)], km={"N1": 1})

    async def main():
        async with saga(settings) as ctx:
            held = [await hold(ctx, w, {"A": 1}, ttl_s=1) for _ in range(20)]

            async def checkout_later(r):
                await asyncio.sleep(random.uniform(0.7, 1.3))
                return await process_checkout(ctx, w.new_key(), CheckoutRequest("tok_ok", r.reservation_id))

            async def sweep_repeatedly():
                for _ in range(30):
                    await sweep_expired(ctx.pool, 5)
                    await asyncio.sleep(0.05)
            results = await asyncio.gather(sweep_repeatedly(), *[checkout_later(r) for r in held])
            return held, results[1:]
    held, results = run(main)

    with_order = {o[4] for o in w.orders()}
    for r, resp in zip(held, results):
        status = w.reservation_status(r.reservation_id)
        if r.reservation_id in with_order:
            assert resp.status_code == 201 and status == "CONSUMED"
        else:
            assert resp.status_code == 409 and status in ("HELD", "EXPIRED")
    check(w, payments_database_url)
