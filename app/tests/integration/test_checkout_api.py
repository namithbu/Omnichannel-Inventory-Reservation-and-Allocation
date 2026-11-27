"""POST /checkout over real HTTP against both replicas, the shared database and the real payment mock."""
from __future__ import annotations

import asyncio
import time
from collections import Counter

import httpx
import pytest

pytestmark = pytest.mark.integration


def reserve(url, world, short_lines):
    r = httpx.post(f"{url}/reservations", json={"zone": world.zone, "lines": [
        {"sku": world.sku(s), "qty": q} for s, q in short_lines.items()]},
        headers={"Idempotency-Key": world.new_key()}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()["reservation_id"]


def checkout(url, body, key):
    return httpx.post(f"{url}/checkout", json=body, headers={"Idempotency-Key": key}, timeout=30)


def wait_for_status(world, wanted, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        statuses = [o[1] for o in world.orders()]
        if statuses and all(s in wanted for s in statuses):
            return statuses
        time.sleep(0.25)
    raise AssertionError(f"orders not settled: {world.orders()}")


def test_checkout_on_app1_replays_identically_on_app2(service_urls, shared_world, payments_database_url):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    rid = reserve(service_urls["app1"], w, {"A": 2})
    key = w.new_key()
    first = checkout(service_urls["app1"], {"reservation_id": rid, "card_token": "tok_ok"}, key)
    again = checkout(service_urls["app2"], {"reservation_id": rid, "card_token": "tok_ok"}, key)
    assert first.status_code == 201 and again.content == first.content
    assert again.headers["Idempotent-Replayed"] == "true" and again.headers["X-Replica-Id"] == "app2"
    assert w.stock("A", "N1") == (3, 0, 2)
    w.assert_invariants()
    w.assert_money_consistent(payments_database_url)


def test_missing_key_and_invalid_body(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    rid = reserve(service_urls["app1"], w, {"A": 1})
    no_key = httpx.post(f"{service_urls['app1']}/checkout", json={"reservation_id": rid, "card_token": "tok_ok"}, timeout=30)
    assert no_key.status_code == 400 and no_key.json() == {"error": "IDEMPOTENCY_KEY_REQUIRED"}
    both = checkout(service_urls["app1"], {"reservation_id": rid, "zone": w.zone, "card_token": "tok_ok"}, w.new_key())
    assert both.status_code == 422 and both.json()["error"] == "VALIDATION_ERROR"
    assert w.orders() == []


def test_same_key_from_both_replicas_at_once_makes_one_order(service_urls, shared_world, payments_database_url):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    rid = reserve(service_urls["lb"], w, {"A": 1})
    key = w.new_key()

    async def fire():
        async with httpx.AsyncClient(timeout=60) as c:
            urls = [service_urls["app1"], service_urls["app2"]]
            return await asyncio.gather(*[c.post(f"{urls[i % 2]}/checkout", json={"reservation_id": rid, "card_token": "tok_ok"},
                                                 headers={"Idempotency-Key": key}) for i in range(30)])
    responses = asyncio.run(fire())
    assert Counter(r.status_code for r in responses) == {201: 30}
    assert len({r.content for r in responses}) == 1
    assert len(w.orders()) == 1 and w.stock("A", "N1") == (4, 0, 1)
    w.assert_money_consistent(payments_database_url)


def test_different_keys_for_one_reservation_from_both_replicas_make_one_order(service_urls, shared_world,
                                                                               payments_database_url):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    rid = reserve(service_urls["lb"], w, {"A": 1})

    async def fire():
        async with httpx.AsyncClient(timeout=60) as c:
            urls = [service_urls["app1"], service_urls["app2"]]
            return await asyncio.gather(*[c.post(f"{urls[i % 2]}/checkout", json={"reservation_id": rid, "card_token": "tok_ok"},
                                                 headers={"Idempotency-Key": w.new_key()}) for i in range(30)])
    responses = asyncio.run(fire())
    codes = Counter(r.status_code for r in responses)
    assert codes == {201: 1, 409: 29}
    assert {r.json()["error"] for r in responses if r.status_code == 409} == {"RESERVATION_NOT_ACTIVE"}
    assert len(w.orders()) == 1
    w.assert_money_consistent(payments_database_url)


def test_last_unit_race_two_shoppers_check_out_on_different_replicas(service_urls, shared_world, payments_database_url):
    """The problem statement's worked example: SKU B has 1 unit; shoppers check out at the same time, one on
    each replica (here 40 of them). Exactly one 201, the rest 409 OUT_OF_STOCK, sold = 1."""
    w = shared_world.seed([("B", "N1", 1)], km={"N1": 1})

    async def fire():
        async with httpx.AsyncClient(timeout=60) as c:
            urls = [service_urls["app1"], service_urls["app2"]]
            body = {"zone": w.zone, "lines": [{"sku": w.sku("B"), "qty": 1}], "card_token": "tok_ok"}
            return await asyncio.gather(*[c.post(f"{urls[i % 2]}/checkout", json=body,
                                                 headers={"Idempotency-Key": w.new_key()}) for i in range(40)])
    responses = asyncio.run(fire())
    assert Counter(r.status_code for r in responses) == {201: 1, 409: 39}
    assert {r.json()["error"] for r in responses if r.status_code == 409} == {"OUT_OF_STOCK"}
    assert {r.headers["X-Replica-Id"] for r in responses} == {"app1", "app2"}
    assert w.stock("B", "N1") == (0, 0, 1)
    w.assert_invariants()
    w.assert_money_consistent(payments_database_url)


def test_unknown_payment_is_resolved_by_a_replica_recovery_worker(service_urls, shared_world, payments_database_url):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    rid = reserve(service_urls["app2"], w, {"A": 2})
    key = w.new_key()
    first = checkout(service_urls["app2"], {"reservation_id": rid, "card_token": "tok_timeout_charged"}, key)
    assert first.status_code == 202 and first.json()["status"] == "PAYMENT_UNKNOWN"
    assert wait_for_status(w, {"CONFIRMED"}) == ["CONFIRMED"]         # some replica recovered it
    assert w.stock("A", "N1") == (3, 0, 2)
    again = checkout(service_urls["app1"], {"reservation_id": rid, "card_token": "tok_timeout_charged"}, key)
    assert again.content == first.content                            # replay = the original 202
    w.assert_invariants()
    w.assert_money_consistent(payments_database_url)


def test_lost_charge_is_failed_by_recovery_and_stock_returns(service_urls, shared_world, payments_database_url):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    body = {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 2}], "card_token": "tok_timeout_notcharged"}
    first = checkout(service_urls["lb"], body, w.new_key())
    assert first.status_code == 202
    assert wait_for_status(w, {"PAYMENT_FAILED"}) == ["PAYMENT_FAILED"]
    assert w.stock("A", "N1") == (5, 0, 0)
    w.assert_invariants()
    w.assert_money_consistent(payments_database_url)
