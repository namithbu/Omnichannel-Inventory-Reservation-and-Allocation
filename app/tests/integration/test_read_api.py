"""Read endpoints over real HTTP, both replicas, shared database and real payment mock."""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid

import httpx
import psycopg
import pytest

pytestmark = pytest.mark.integration

SECRET_CARD = "tok_ok"          # the mock's approve token: must never appear in a read response


def get(url, path):
    return httpx.get(f"{url}{path}", timeout=30)


def reserve(url, w, short, key=None):
    r = httpx.post(f"{url}/reservations", json={"zone": w.zone, "lines": [{"sku": w.sku(s), "qty": q} for s, q in short.items()]},
                   headers={"Idempotency-Key": key or w.new_key()}, timeout=30)
    assert r.status_code == 201, r.text
    return r


def checkout(url, w, body):
    return httpx.post(f"{url}/checkout", json=body, headers={"Idempotency-Key": w.new_key()}, timeout=30)


def wait_order(url, order_id, wanted, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        o = get(url, f"/orders/{order_id}").json()
        if o["status"] in wanted:
            return o
        time.sleep(0.25)
    raise AssertionError(f"order {order_id} not in {wanted}: {o}")


def fingerprint(w) -> str:
    """Digest of every row this world owns (stock, reservations, orders, keys): detects any write."""
    with psycopg.connect(w.url) as conn:
        rows = conn.execute(
            """
            SELECT (SELECT string_agg(concat_ws(',', sku, node_id, available, reserved, sold), ';' ORDER BY sku, node_id)
                      FROM stock WHERE sku LIKE %(p)s),
                   (SELECT string_agg(concat_ws(',', reservation_id, status, updated_at), ';' ORDER BY reservation_id)
                      FROM reservations WHERE zone_id = %(z)s),
                   (SELECT string_agg(concat_ws(',', o.order_id, o.status, o.updated_at), ';' ORDER BY o.order_id)
                      FROM orders o JOIN reservations r USING (reservation_id) WHERE r.zone_id = %(z)s),
                   (SELECT string_agg(concat_ws(',', idem_key, status, response_code), ';' ORDER BY idem_key)
                      FROM idempotency_keys WHERE idem_key LIKE %(p)s)
            """, {"p": w.prefix + "%", "z": w.zone}).fetchone()
    return hashlib.sha256(repr(rows).encode()).hexdigest()


# --- stock -----------------------------------------------------------------------------------------------------------

def test_stock_through_reserve_checkout_and_expiry(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 10, 2), ("A", "N2", 4)], km={"N1": 1, "N2": 9})
    lb = service_urls["lb"]

    def node(body, n):
        return next(x for x in body["nodes"] if x["node_id"] == w.node(n))

    before = get(lb, f"/stock/{w.sku('A')}").json()
    assert before["totals"] == {"initial": 14, "available": 14, "reserved": 0, "sold": 0, "safety_stock": 2,
                                "sellable": 12, "on_hand": 14}
    rid = reserve(lb, w, {"A": 3}).json()["reservation_id"]
    held = get(service_urls["app1"], f"/stock/{w.sku('A')}").json()
    assert (node(held, "N1")["available"], node(held, "N1")["reserved"]) == (7, 3)
    assert checkout(lb, w, {"reservation_id": rid, "card_token": "tok_ok"}).status_code == 201
    sold = get(service_urls["app2"], f"/stock/{w.sku('A')}").json()
    assert (node(sold, "N1")["reserved"], node(sold, "N1")["sold"], node(sold, "N1")["on_hand"]) == (0, 3, 7)

    reserve(lb, w, {"A": 5})
    w.expire_all_held()
    w.wait_until_no_held()
    after = get(lb, f"/stock/{w.sku('A')}").json()
    assert after["totals"]["reserved"] == 0 and after["totals"]["sold"] == 3
    for body in (before, held, sold, after):
        for n in body["nodes"]:
            assert n["available"] + n["reserved"] + n["sold"] == n["initial"]
            assert n["sellable"] == max(0, n["available"] - n["safety_stock"])


def test_unknown_sku_is_404(service_urls):
    r = get(service_urls["lb"], f"/stock/no-such-sku-{uuid.uuid4().hex}")
    assert r.status_code == 404 and r.json()["error"] == "SKU_NOT_FOUND"


# --- reservations -----------------------------------------------------------------------------------------------------

def test_reservation_404_and_invalid_id(service_urls):
    assert get(service_urls["lb"], f"/reservations/{uuid.uuid4()}").json()["error"] == "RESERVATION_NOT_FOUND"
    bad = get(service_urls["lb"], "/reservations/not-a-uuid")
    assert bad.status_code == 422 and bad.json()["error"] == "VALIDATION_ERROR"


def test_replayed_post_shows_the_past_while_get_shows_the_present(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    key = w.new_key()
    first = reserve(service_urls["app1"], w, {"A": 2}, key=key).json()
    w.expire_all_held()
    w.wait_until_no_held()                                  # the replicas' sweeper expired it
    replay = reserve(service_urls["app2"], w, {"A": 2}, key=key).json()
    now = get(service_urls["app2"], f"/reservations/{first['reservation_id']}").json()
    assert replay == first and replay["status"] == "HELD"    # the original answer, by design
    assert (now["status"], now["checkoutable"]) == ("EXPIRED", False)


def test_reservation_with_two_nodes_and_its_confirmed_order(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5), ("B", "N2", 5)], km={"N1": 3, "N2": 7})
    rid = reserve(service_urls["lb"], w, {"A": 1, "B": 2}).json()["reservation_id"]
    res = get(service_urls["lb"], f"/reservations/{rid}").json()
    assert (res["status"], res["checkoutable"], res["order"]) == ("HELD", True, None)
    assert {(a["sku"], a["node_id"], a["qty"]) for a in res["allocation"]} == \
           {(w.sku("A"), w.node("N1"), 1), (w.sku("B"), w.node("N2"), 2)}
    order_id = checkout(service_urls["lb"], w, {"reservation_id": rid, "card_token": "tok_ok"}).json()["order_id"]
    res = get(service_urls["app1"], f"/reservations/{rid}").json()
    assert res["status"] == "CONSUMED" and res["order"] == {"order_id": order_id, "status": "CONFIRMED"}


# --- orders -----------------------------------------------------------------------------------------------------------

def test_confirmed_order_with_two_shipments(service_urls, shared_world, payments_database_url):
    w = shared_world.seed([("A", "N1", 5), ("B", "N2", 5)], km={"N1": 3, "N2": 7})
    body = {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 2}, {"sku": w.sku("B"), "qty": 1}], "card_token": "tok_ok"}
    created = checkout(service_urls["app1"], w, body).json()
    o = get(service_urls["app2"], f"/orders/{created['order_id']}").json()
    assert (o["status"], o["final"], o["payment"]["state"], o["amount_minor"]) == ("CONFIRMED", True, "charged", 3000)
    assert o["reservation_id"] == created["reservation_id"] and o["payment"]["payment_ref"] == created["order_id"]
    assert o["shipments"] == [{"node_id": w.node("N1"), "km": 3, "lines": [{"sku": w.sku("A"), "qty": 2}]},
                              {"node_id": w.node("N2"), "km": 7, "lines": [{"sku": w.sku("B"), "qty": 1}]}]
    assert o["shipments"] == created["shipments"]
    with psycopg.connect(payments_database_url) as conn:                 # the provider agrees
        assert conn.execute("SELECT status, amount_minor FROM payments WHERE payment_ref = %s",
                            (o["payment"]["payment_ref"],)).fetchone() == ("CHARGED", 3000)


def test_order_404(service_urls):
    r = get(service_urls["lb"], f"/orders/{uuid.uuid4()}")
    assert r.status_code == 404 and r.json()["error"] == "ORDER_NOT_FOUND"


def test_202_answer_versus_current_state_after_recovery(service_urls, shared_world):
    """The checkout answered 202 PAYMENT_UNKNOWN; the recovery worker then settled the order. The read shows the
    settled state and who settled it."""
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    first = checkout(service_urls["lb"], w, {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}],
                                             "card_token": "tok_timeout_notcharged"})
    assert first.status_code == 202
    o = wait_order(service_urls["lb"], first.json()["order_id"], {"PAYMENT_FAILED"})
    assert (o["final"], o["payment"]["state"]) == (True, "voided")
    assert [h["to"] for h in o["history"]][-2:] == ["VOIDING", "PAYMENT_FAILED"]
    assert o["history"][-1]["by"].endswith("/recovery")
    res = get(service_urls["lb"], f"/reservations/{o['reservation_id']}").json()
    assert res["status"] == "RELEASED" and res["order"]["status"] == "PAYMENT_FAILED"


def test_declined_order(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 1})
    r = checkout(service_urls["lb"], w, {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}], "card_token": "tok_decline"})
    o = get(service_urls["lb"], f"/orders/{r.json()['order_id']}").json()
    assert (o["status"], o["payment"]["state"], o["shipments"]) == ("PAYMENT_DECLINED", "declined", [])
    assert o["failure_reason"] == "declined by provider"


# --- preview ------------------------------------------------------------------------------------------------------------

def test_preview_shows_optimal_versus_greedy_on_the_pdf_example_without_holding_anything(service_urls, shared_world):
    w = shared_world.seed([("A", "W1", 10), ("B", "W1", 10), ("C", "S7", 10), ("A", "W2", 10), ("B", "W2", 10),
                           ("C", "W2", 10)], km={"W1": 10, "S7": 5, "W2": 40})
    before = fingerprint(w)
    lines = [{"sku": w.sku(s), "qty": 1} for s in "ABC"]
    best = httpx.post(f"{service_urls['lb']}/allocations/preview", json={"zone": w.zone, "lines": lines}, timeout=30).json()
    greedy = httpx.post(f"{service_urls['lb']}/allocations/preview",
                        json={"zone": w.zone, "lines": lines, "strategy": "greedy"}, timeout=30).json()
    assert [s["node_id"] for s in best["plan"]["shipments"]] == [w.node("W2")]
    assert best["plan"]["quality"] == "optimal" and best["explanation"]["candidate_nodes"] == 3
    assert {s["node_id"] for s in greedy["plan"]["shipments"]} == {w.node("W1"), w.node("S7")}
    assert fingerprint(w) == before                                  # nothing held, nothing written


def test_preview_unfillable_and_errors(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 1)], km={"N1": 1})
    url = f"{service_urls['lb']}/allocations/preview"
    short = httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 3}]}, timeout=30).json()
    assert short == {"strategy": "optimal", "fillable": False, "shortfalls": [{"sku": w.sku("A"), "missing": 2}]}
    assert httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("Z"), "qty": 1}]}, timeout=30).json()["error"] == "UNKNOWN_SKU"
    bad = httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}], "strategy": "random"}, timeout=30)
    assert bad.status_code == 422 and bad.json()["error"] == "VALIDATION_ERROR"


# --- explanation ("why this node", Level 3) ------------------------------------------------------------------------------

def test_explain_says_why_w2_and_not_the_nearer_nodes_without_writing_anything(service_urls, shared_world):
    w = shared_world.seed([("A", "W1", 10), ("B", "W1", 10), ("C", "S7", 10), ("A", "W2", 10), ("B", "W2", 10),
                           ("C", "W2", 10)], km={"W1": 10, "S7": 5, "W2": 40})
    before = fingerprint(w)
    r = httpx.post(f"{service_urls['lb']}/allocations/explain",
                   json={"zone": w.zone, "lines": [{"sku": w.sku(s), "qty": 1} for s in "ABC"]}, timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    nodes = {n["node_id"]: n for n in body["nodes"]}
    assert body["fillable"] is True and [s["node_id"] for s in body["plan"]["shipments"]] == [w.node("W2")]
    assert nodes[w.node("W2")]["verdict"] == "chosen"
    assert nodes[w.node("W2")]["best_plan_with_this_node"] == {"shipments": 1, "total_km": 40}
    w1 = nodes[w.node("W1")]
    assert (w1["verdict"], w1["best_plan_with_this_node"]) == ("not_chosen", {"shipments": 2, "total_km": 15})
    assert "needs 2 shipments instead of 1" in w1["reason"]
    assert nodes[w.node("S7")]["can_supply"] == [{"sku": w.sku("C"), "qty": 1}]
    assert fingerprint(w) == before                                  # read-only: nothing held, nothing written


def test_explain_respects_safety_stock_and_reports_errors(service_urls, shared_world):
    w = shared_world.seed([("A", "S7", 3, 2), ("A", "W1", 5)], km={"S7": 5, "W1": 20})
    url = f"{service_urls['lb']}/allocations/explain"
    body = httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 2}]}, timeout=30).json()
    s7 = next(n for n in body["nodes"] if n["node_id"] == w.node("S7"))
    assert [s["node_id"] for s in body["plan"]["shipments"]] == [w.node("W1")]
    assert s7["can_supply"] == [{"sku": w.sku("A"), "qty": 1}] and s7["verdict"] == "not_chosen"
    short = httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 9}]}, timeout=30).json()
    assert short == {"fillable": False, "shortfalls": [{"sku": w.sku("A"), "missing": 3}]}
    assert httpx.post(url, json={"zone": w.zone, "lines": [{"sku": w.sku("Z"), "qty": 1}]},
                      timeout=30).json()["error"] == "UNKNOWN_SKU"
    assert httpx.post(url, json={"zone": "no-such-zone", "lines": [{"sku": w.sku("A"), "qty": 1}]},
                      timeout=30).json()["error"] == "UNKNOWN_ZONE"
    bad = httpx.post(url, json={"zone": w.zone, "lines": []}, timeout=30)
    assert bad.status_code == 422 and bad.json()["error"] == "VALIDATION_ERROR"


# --- safety and concurrency ---------------------------------------------------------------------------------------------

def test_reads_write_nothing_and_leak_nothing(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 9)], km={"N1": 1})
    created = checkout(service_urls["lb"], w, {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}],
                                               "card_token": SECRET_CARD}).json()
    rid = reserve(service_urls["lb"], w, {"A": 2}).json()["reservation_id"]
    before = fingerprint(w)
    paths = [f"/stock/{w.sku('A')}", f"/reservations/{rid}", f"/orders/{created['order_id']}",
             f"/reservations/{created['reservation_id']}"]
    bodies = [get(service_urls["app1" if i % 2 else "app2"], paths[i % len(paths)]).text for i in range(80)]
    assert fingerprint(w) == before
    for text in bodies:
        for secret in (SECRET_CARD, "card_token", "owner_token", "lease_owner", "lease_until", "attempts"):
            assert secret not in text, (secret, text)


def test_reads_during_reservations_checkouts_and_expiry_are_always_consistent(service_urls, shared_world):
    w = shared_world.seed([("A", "N1", 30), ("A", "N2", 30)], km={"N1": 1, "N2": 2})
    problems = []

    async def scenario():
        async with httpx.AsyncClient(base_url=service_urls["lb"], timeout=60) as c:
            stop = asyncio.Event()

            async def writer(i):
                r = await c.post("/checkout", json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}],
                                                    "card_token": "tok_ok" if i % 3 else "tok_decline"},
                                 headers={"Idempotency-Key": w.new_key()})
                await c.post("/reservations", json={"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 1}]},
                             headers={"Idempotency-Key": w.new_key()})
                return r

            async def reader():
                while not stop.is_set():
                    s = (await c.get(f"/stock/{w.sku('A')}")).json()
                    for n in s["nodes"]:
                        if n["available"] + n["reserved"] + n["sold"] != n["initial"] or n["available"] < 0:
                            problems.append(s)
                    await asyncio.sleep(0.01)

            readers = [asyncio.create_task(reader()) for _ in range(4)]
            first = await asyncio.gather(*[writer(i) for i in range(20)])
            await asyncio.to_thread(w.expire_all_held)                    # expiry runs while reads continue
            await asyncio.to_thread(w.wait_until_no_held)
            stop.set()
            await asyncio.gather(*readers)
            return first
    checkouts = asyncio.run(scenario())
    assert problems == []
    for r in checkouts:
        o = get(service_urls["lb"], f"/orders/{r.json()['order_id']}").json()
        assert o["status"] == ("CONFIRMED" if r.status_code == 201 else "PAYMENT_DECLINED")
        assert bool(o["shipments"]) == (o["status"] == "CONFIRMED")
    final = get(service_urls["lb"], f"/stock/{w.sku('A')}").json()["totals"]
    assert final["reserved"] == 0 and final["sold"] == sum(1 for r in checkouts if r.status_code == 201)
    w.assert_invariants()
