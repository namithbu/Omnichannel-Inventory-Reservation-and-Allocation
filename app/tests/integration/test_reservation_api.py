"""POST /reservations over real HTTP against both running replicas and the shared database."""
from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
import pytest

pytestmark = pytest.mark.integration


def post(url, body, key=None):
    """POST /reservations with a fresh idempotency key unless one is given (Phase 5: the key is required)."""
    # The zone carries the test's unique prefix, so World.cleanup() also removes these keys.
    key = key or f"{body.get('zone', 'k')}-{uuid.uuid4().hex}"
    return httpx.post(f"{url}/reservations", json=body, headers={"Idempotency-Key": key}, timeout=30)


def body_for(world, short_lines):
    return {"zone": world.zone, "lines": [{"sku": world.sku(s), "qty": q} for s, q in short_lines.items()]}


async def race(service_urls, world, short_lines, count):
    """Fire `count` identical requests at once, alternating between the two replicas (not via nginx)."""
    async with httpx.AsyncClient(timeout=60) as client:
        targets = [service_urls["app1"], service_urls["app2"]]
        return await asyncio.gather(*[
            client.post(f"{targets[i % 2]}/reservations", json=body_for(world, short_lines),
                        headers={"Idempotency-Key": world.new_key()})
            for i in range(count)])


# --- contract ----------------------------------------------------------------------------------------------------

def test_pdf_example_is_reserved_at_w2_with_full_response_contract(service_urls, shared_world):
    w = shared_world.seed(
        [("A", "W1", 10), ("B", "W1", 10), ("C", "S7", 10), ("A", "W2", 10), ("B", "W2", 10), ("C", "W2", 10)],
        km={"W1": 10, "S7": 5, "W2": 40})
    r = post(service_urls["lb"], body_for(w, {"A": 1, "B": 1, "C": 1}))

    assert r.status_code == 201, r.text
    assert r.headers["X-Replica-Id"] in {"app1", "app2"}
    body = r.json()
    assert body["status"] == "HELD" and body["zone"] == w.zone
    assert body["lines"] == [{"sku": w.sku(s), "qty": 1} for s in "ABC"]
    allocation = body["allocation"]
    assert [s["node_id"] for s in allocation["shipments"]] == [w.node("W2")]
    assert allocation["quality"] == "optimal" and allocation["total_km"] == 40
    expires_in = datetime.fromisoformat(body["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=4, seconds=50) < expires_in <= timedelta(minutes=5, seconds=5)
    assert w.lines_of(body["reservation_id"]) == {("A", "W2"): 1, ("B", "W2"): 1, ("C", "W2"): 1}
    w.assert_invariants()


def test_duplicate_sku_lines_are_merged(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    body = {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 2}, {"sku": w.sku("A"), "qty": 1}]}
    r = post(service_urls["app1"], body)
    assert r.status_code == 201 and r.json()["lines"] == [{"sku": w.sku("A"), "qty": 3}]
    assert w.stock("A", "N1") == (2, 3, 0)


def test_out_of_stock_is_409_with_shortfalls(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 2, 1)], km={"N1": 1})    # 1 sellable (safety stock 1)
    r = post(service_urls["app2"], body_for(w, {"A": 3}))
    assert r.status_code == 409
    assert r.json() == {"error": "OUT_OF_STOCK", "shortfalls": [{"sku": w.sku("A"), "missing": 2}]}
    assert w.stock("A", "N1") == (2, 0, 0)


@pytest.mark.parametrize("make_body, code", [
    (lambda w: {"zone": w.zone, "lines": []}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 0}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": -1}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": "1"}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1.5}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1001}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": "", "qty": 1}]}, "VALIDATION_ERROR"),
    (lambda w: {"lines": [{"sku": w.sku("A"), "qty": 1}]}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}], "extra": 1}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}] * 51}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 600}] * 2}, "VALIDATION_ERROR"),
    (lambda w: {"zone": w.zone, "lines": [{"sku": w.sku("NOPE"), "qty": 1}]}, "UNKNOWN_SKU"),
    (lambda w: {"zone": "no-such-zone", "lines": [{"sku": w.sku("A"), "qty": 1}]}, "UNKNOWN_ZONE"),
])
def test_invalid_requests_are_422_and_change_nothing(service_urls, shared_world, make_body, code):
    w = shared_world.seed([("A", "N1", 2000)], km={"N1": 1})
    r = post(service_urls["app1"], make_body(w), key=w.new_key())
    assert r.status_code == 422, r.text
    assert r.json()["error"] == code
    assert w.statuses() == {} and w.stock("A", "N1") == (2000, 0, 0)


def test_malformed_json_is_422(service_urls):
    r = httpx.post(f"{service_urls['app1']}/reservations", content=b"{not json",
                   headers={"Content-Type": "application/json", "Idempotency-Key": "k-malformed"}, timeout=10)
    assert r.status_code == 422 and r.json()["error"] == "VALIDATION_ERROR"


# --- concurrency across the two replicas ---------------------------------------------------------------------------

def test_last_unit_race_across_replicas_has_one_winner(service_urls, shared_world):
    w = shared_world.seed([("B", "N1", 1)], km={"N1": 1})
    responses = asyncio.run(race(service_urls, w, {"B": 1}, 50))

    statuses = Counter(r.status_code for r in responses)
    assert statuses == {201: 1, 409: 49}, statuses
    assert {r.json()["error"] for r in responses if r.status_code == 409} == {"OUT_OF_STOCK"}
    assert {r.headers["X-Replica-Id"] for r in responses} == {"app1", "app2"}
    assert w.stock("B", "N1") == (0, 1, 0)        # sold + reserved + available = initial; never 2 held
    w.assert_invariants()


def test_scarce_multi_node_stock_under_concurrency_never_oversells(service_urls, shared_world):
    w = shared_world.seed([("A", f"N{i}", 10) for i in range(4)], km={f"N{i}": i + 1 for i in range(4)})
    responses = asyncio.run(race(service_urls, w, {"A": 1}, 120))

    codes = Counter(r.status_code for r in responses)
    winners = codes[201]
    initial, available, reserved, _ = w.totals()
    assert reserved == winners <= 40 and available == 40 - winners
    assert set(codes) <= {201, 409}
    errors = Counter(r.json()["error"] for r in responses if r.status_code == 409)
    assert set(errors) <= {"OUT_OF_STOCK", "STOCK_CONTENDED"}
    assert winners == 40 or errors["STOCK_CONTENDED"] > 0   # unsold units only if some requests gave up
    w.assert_invariants()


# --- expiry without any API call -------------------------------------------------------------------------------------

def test_replica_sweepers_release_expired_holds_without_any_api_call(service_urls, shared_world):
    w = shared_world.seed([("A", "W1", 10)], km={"W1": 1})
    assert post(service_urls["lb"], body_for(w, {"A": 3})).status_code == 201
    assert w.stock("A", "W1") == (7, 3, 0)

    w.expire_all_held()                      # time travel: the hold is now 1 s past its expiry
    w.wait_until_no_held(timeout_s=10)       # nobody calls the API; the replicas' sweepers must act

    assert w.statuses() == {"EXPIRED": 1}
    assert w.stock("A", "W1") == (10, 0, 0)
    w.assert_invariants()
