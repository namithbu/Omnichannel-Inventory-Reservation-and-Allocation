"""Idempotency over real HTTP, across both replicas, on the shared database."""
from __future__ import annotations

import asyncio
from collections import Counter

import httpx
import pytest

pytestmark = pytest.mark.integration


def body_for(world, short_lines):
    return {"zone": world.zone, "lines": [{"sku": world.sku(s), "qty": q} for s, q in short_lines.items()]}


def post(url, body, key):
    headers = {} if key is None else {"Idempotency-Key": key}
    return httpx.post(f"{url}/reservations", json=body, headers=headers, timeout=30)


def test_missing_or_malformed_key_is_400_and_reserves_nothing(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    body = body_for(w, {"A": 1})
    missing = post(service_urls["app1"], body, None)
    assert missing.status_code == 400 and missing.json() == {"error": "IDEMPOTENCY_KEY_REQUIRED"}
    too_long = httpx.post(f"{service_urls['app1']}/reservations", json=body,
                          headers={"Idempotency-Key": "x" * 256}, timeout=30)
    assert too_long.status_code == 400 and too_long.json()["error"] == "INVALID_IDEMPOTENCY_KEY"
    assert w.reservation_count() == 0


def test_invalid_request_does_not_consume_the_key(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    key = w.new_key()
    bad = post(service_urls["app1"], {"zone": w.zone, "lines": []}, key)
    assert bad.status_code == 422 and bad.json()["error"] == "VALIDATION_ERROR"
    good = post(service_urls["app1"], body_for(w, {"A": 1}), key)
    assert good.status_code == 201 and "Idempotent-Replayed" not in good.headers


def test_replay_on_the_other_replica_is_byte_identical(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    key = w.new_key()
    first = post(service_urls["app1"], body_for(w, {"A": 2}), key)
    replay = post(service_urls["app2"], body_for(w, {"A": 2}), key)
    assert first.status_code == replay.status_code == 201
    assert replay.content == first.content
    assert replay.headers["Idempotent-Replayed"] == "true" and replay.headers["X-Replica-Id"] == "app2"
    assert w.reservation_count() == 1 and w.stock("A", "N1") == (3, 2, 0)


def test_key_reused_with_a_different_payload_is_422(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    key = w.new_key()
    assert post(service_urls["lb"], body_for(w, {"A": 1}), key).status_code == 201
    r = post(service_urls["lb"], body_for(w, {"A": 2}), key)
    assert r.status_code == 422 and r.json() == {"error": "IDEMPOTENCY_KEY_REUSED"}
    assert w.reservation_count() == 1


def test_same_key_fired_simultaneously_at_both_replicas_creates_one_reservation(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 50)], km={"N1": 1})
    key = w.new_key()

    async def fire():
        async with httpx.AsyncClient(timeout=60) as client:
            targets = [service_urls["app1"], service_urls["app2"]]
            return await asyncio.gather(*[
                client.post(f"{targets[i % 2]}/reservations", json=body_for(w, {"A": 3}),
                            headers={"Idempotency-Key": key}) for i in range(40)])
    responses = asyncio.run(fire())

    assert Counter(r.status_code for r in responses) == {201: 40}
    assert len({r.content for r in responses}) == 1                       # one answer, byte for byte
    assert sum("Idempotent-Replayed" not in r.headers for r in responses) == 1
    assert {r.headers["X-Replica-Id"] for r in responses} == {"app1", "app2"}
    assert w.reservation_count() == 1 and w.stock("A", "N1") == (47, 3, 0)
    w.assert_invariants()


def test_different_keys_fired_simultaneously_are_independent(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 50)], km={"N1": 1})

    async def fire():
        async with httpx.AsyncClient(timeout=60) as client:
            return await asyncio.gather(*[
                client.post(f"{service_urls['lb']}/reservations", json=body_for(w, {"A": 1}),
                            headers={"Idempotency-Key": w.new_key()}) for _ in range(20)])
    responses = asyncio.run(fire())
    assert Counter(r.status_code for r in responses) == {201: 20}
    assert len({r.json()["reservation_id"] for r in responses}) == 20
    assert w.stock("A", "N1") == (30, 20, 0)


def test_replay_after_expiry_returns_the_original_without_holding_again(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    key = w.new_key()
    first = post(service_urls["app1"], body_for(w, {"A": 2}), key)
    w.expire_all_held()
    w.wait_until_no_held()                                  # the replicas' sweepers release it
    replay = post(service_urls["app2"], body_for(w, {"A": 2}), key)
    assert replay.content == first.content
    assert w.statuses() == {"EXPIRED": 1} and w.stock("A", "N1") == (5, 0, 0)
