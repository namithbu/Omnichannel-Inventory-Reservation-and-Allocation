"""Graceful shutdown and lease handover, on the live stack.

  python harness/graceful_shutdown.py

Each scenario sends checkouts DIRECTLY to app1 (:8001) while a payment is slow, then interferes:
  stop      `docker compose stop app1` (SIGTERM: graceful shutdown) while the charge is in flight
  steal     expire the order's lease in the database while app1's handler is still waiting on the provider,
            so a recovery worker takes the order over while the original handler is alive (a lease handover
            with an overlap: the worst case for "two processes decide the same checkout")
  both      steal + stop together
  burst     30 mixed checkouts in flight, then stop app1

For every order it checks one decision was made: the final status matches the provider's money (CONFIRMED <=>
charged and not refunded; anything else => no money kept), no order moved after a final status, one order per key,
held stock fully sold or fully returned, and a replay of the key (through app2) returns exactly the response the
client got. Uses its own SKU / nodes / zone (prefix GS-), deleted afterwards. Restarts app1 after each stop.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import subprocess
import sys
import threading
import time
import uuid

import httpx

from common import PAYMENTS_URL, banner, connect, write_json

APP1, APP2 = "http://127.0.0.1:8001", "http://127.0.0.1:8002"
FINAL = ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED")


def compose(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "compose", *args], capture_output=True, text=True)


def wait_healthy(url: str, timeout_s: float = 90) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/healthz", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"{url} not healthy after {timeout_s}s")


def setup(prefix: str, units: int) -> None:
    with connect() as conn, conn.transaction():
        conn.execute("INSERT INTO skus VALUES (%s, 1000)", (prefix + "SKU",))
        conn.execute("INSERT INTO nodes VALUES (%s, 'WAREHOUSE', 'graceful shutdown probe')", (prefix + "N",))
        conn.execute("INSERT INTO node_distances VALUES (%s, %s, 5)", (prefix + "Z", prefix + "N"))
        conn.execute("INSERT INTO stock (sku, node_id, initial, available) VALUES (%s, %s, %s, %s)",
                     (prefix + "SKU", prefix + "N", units, units))


def teardown(prefix: str) -> None:
    with connect() as conn, conn.transaction():
        orders = [r[0] for r in conn.execute(
            "SELECT o.order_id FROM orders o JOIN reservations r USING (reservation_id) WHERE r.zone_id = %s",
            (prefix + "Z",)).fetchall()]
        conn.execute("DELETE FROM idempotency_keys WHERE idem_key LIKE %s", (prefix + "%",))
        conn.execute("DELETE FROM shipment_lines WHERE sku = %s", (prefix + "SKU",))
        conn.execute("DELETE FROM shipments WHERE order_id = ANY(%s)", (orders,))
        conn.execute("DELETE FROM order_events WHERE order_id = ANY(%s)", (orders,))
        conn.execute("DELETE FROM orders WHERE order_id = ANY(%s)", (orders,))
        conn.execute("DELETE FROM reservation_lines WHERE sku = %s", (prefix + "SKU",))
        conn.execute("DELETE FROM reservations WHERE zone_id = %s", (prefix + "Z",))
        conn.execute("DELETE FROM stock WHERE sku = %s", (prefix + "SKU",))
        conn.execute("DELETE FROM node_distances WHERE zone_id = %s", (prefix + "Z",))
        conn.execute("DELETE FROM nodes WHERE node_id = %s", (prefix + "N",))
        conn.execute("DELETE FROM skus WHERE sku = %s", (prefix + "SKU",))
    with connect(PAYMENTS_URL) as conn:
        conn.execute("DELETE FROM payments WHERE payment_ref = ANY(%s)", ([str(o) for o in orders],))
        conn.commit()


def post_checkout(base: str, prefix: str, key: str, token: str) -> dict:
    body = {"zone": prefix + "Z", "lines": [{"sku": prefix + "SKU", "qty": 1}], "card_token": token}
    try:
        r = httpx.post(f"{base}/checkout", json=body, headers={"Idempotency-Key": key}, timeout=60)
        return {"code": r.status_code, "body": r.text, "replica": r.headers.get("X-Replica-Id")}
    except httpx.HTTPError as exc:
        return {"code": None, "body": None, "error": type(exc).__name__}


def order_of(key: str) -> uuid.UUID | None:
    with connect() as conn:
        row = conn.execute("SELECT order_id FROM idempotency_keys WHERE idem_key = %s", (key,)).fetchone()
    return row[0] if row else None


def wait_for_order(key: str, timeout_s: float = 10) -> uuid.UUID:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if (oid := order_of(key)) is not None:
            return oid
        time.sleep(0.02)
    raise RuntimeError(f"no order for {key}")


def steal_lease(order_id: uuid.UUID) -> int:
    """What a stalled handler looks like to the other replicas: its lease has run out while it still works."""
    with connect() as conn:
        n = conn.execute("UPDATE orders SET lease_until = now() - interval '1 second' "
                         "WHERE order_id = %s AND status = 'PAYMENT_PENDING'", (order_id,)).rowcount
        conn.commit()
    return n


def wait_final(order_ids: list[uuid.UUID], timeout_s: float = 120) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with connect() as conn:
            n = conn.execute("SELECT count(*) FROM orders WHERE order_id = ANY(%s) AND status <> ALL(%s)",
                             (order_ids, list(FINAL))).fetchone()[0]
        if n == 0:
            return True
        time.sleep(0.5)
    return False


def verify(prefix: str, sent: dict[str, dict]) -> dict:
    """sent: key -> response the client received. Returns per-order facts and a list of problems."""
    problems: list[str] = []
    facts = []
    with connect() as conn, connect(PAYMENTS_URL) as pay:
        stock = conn.execute("SELECT initial, available, reserved, sold FROM stock WHERE sku = %s",
                             (prefix + "SKU",)).fetchone()
        for key, resp in sent.items():
            orders = conn.execute(
                "SELECT o.order_id, o.status FROM idempotency_keys k JOIN orders o ON o.order_id = k.order_id "
                "WHERE k.idem_key = %s", (key,)).fetchall()
            per_key = conn.execute("SELECT count(*) FROM idempotency_keys WHERE idem_key = %s", (key,)).fetchone()[0]
            if per_key > 1:
                problems.append(f"{key}: {per_key} key rows")
            if not orders:
                if resp["code"] is not None and resp["code"] in (201, 202, 402):
                    problems.append(f"{key}: client got {resp['code']} but no order exists")
                continue
            (order_id, status), = orders
            events = conn.execute("SELECT from_status, to_status, actor FROM order_events WHERE order_id = %s "
                                  "ORDER BY event_id", (order_id,)).fetchall()
            p = pay.execute("SELECT status, captured, refunded FROM payments WHERE payment_ref = %s",
                            (str(order_id),)).fetchone()
            kept = bool(p and p[1] and not p[2])
            if status not in FINAL:
                problems.append(f"{order_id}: not final ({status})")
            if (status == "CONFIRMED") != kept:
                problems.append(f"{order_id}: status {status} but provider {p} (money kept={kept})")
            finals = [i for i, e in enumerate(events) if e[1] in FINAL]
            if len(finals) != 1 or finals[0] != len(events) - 1:
                problems.append(f"{order_id}: final status reached {len(finals)} times or not last: {events}")
            for a, b in zip(events, events[1:]):
                if a[1] != b[0]:
                    problems.append(f"{order_id}: broken transition chain {a} -> {b}")
            stored = conn.execute("SELECT response_code, response_body FROM idempotency_keys WHERE idem_key = %s",
                                  (key,)).fetchone()
            if resp["code"] is not None and (stored[0], stored[1]) != (resp["code"], resp["body"]):
                problems.append(f"{key}: client got {resp['code']} but key stores {stored[0]}")
            facts.append({"key": key, "order_id": str(order_id), "client_code": resp["code"],
                          "client_replica": resp.get("replica"), "client_error": resp.get("error"),
                          "status": status, "provider": list(p) if p else None,
                          "history": [f"{e[0]}->{e[1]} by {e[2]}" for e in events]})
        initial, available, reserved, sold = stock
        if available + reserved + sold != initial or reserved != 0:
            problems.append(f"stock not settled/conserved: {stock}")
        confirmed = sum(1 for f in facts if f["status"] == "CONFIRMED")
        if sold != confirmed:
            problems.append(f"sold {sold} != confirmed orders {confirmed}")
    return {"facts": facts, "stock": list(stock), "problems": problems}


def replay_matches(prefix: str, sent: dict[str, dict], tokens: dict[str, str]) -> list[str]:
    """Replay every key through app2: the answer must be byte-identical to what the client first received."""
    problems = []
    for key, resp in sent.items():
        if resp["code"] is None:
            continue
        again = post_checkout(APP2, prefix, key, tokens[key])
        if (again["code"], again["body"]) != (resp["code"], resp["body"]):
            problems.append(f"{key}: replay {again['code']} differs from first answer {resp['code']}")
    return problems


def app1_shutdown_log(since: str) -> list[str]:
    out = compose("logs", "--no-color", "--since", since, "app1").stdout.splitlines()
    wanted = ("app.leases_released", "app.stopped", "Cancel ", "Waiting for connections", "Waiting for background",
              "Waiting for application shutdown", "Shutting down")
    lines = []
    for line in out:
        if any(w in line for w in wanted):
            text = line[line.find("|") + 1:].strip()
            try:
                rec = json.loads(text)
                text = f"pid {rec.get('pid')}: {rec.get('msg')}"
            except ValueError:
                pass
            lines.append(text[:200])
    return lines


def scenario_handover() -> dict:
    """The shutdown hand-off itself: app1's recovery worker holds a lease (provider down, backing off), app1 is
    stopped gracefully, and app2 must resume the order at once instead of waiting for the lease to run out."""
    prefix = f"GS-{uuid.uuid4().hex[:6]}-"
    setup(prefix, units=3)
    key, token = prefix + "0", "tok_ok"
    problems: list[str] = []
    compose("stop", "app2")
    compose("stop", "payment-mock")
    try:
        sent = {key: post_checkout(APP1, prefix, key, token)}       # charge cannot connect -> 202 PAYMENT_UNKNOWN
        order_id = wait_for_order(key)
        deadline, held = time.monotonic() + 150, None
        while time.monotonic() < deadline:                          # wait until app1's recovery backs off long
            with connect() as conn:
                held = conn.execute("SELECT lease_owner, extract(epoch FROM lease_until - now()), attempts, status "
                                    "FROM orders WHERE order_id = %s", (order_id,)).fetchone()
            # > 10.5 s left can only come from the back-off (15 s), not from a claim (SAGA_LEASE_SECONDS = 10):
            # the worker has finished its attempt and is idle, holding the lease, exactly the state to hand over.
            if held[0] and held[0].startswith("app1:") and held[0].endswith("/recovery") and held[1] > 10.5:
                break
            time.sleep(0.2)
        else:
            problems.append(f"app1's recovery never held a long lease: {held}")
    finally:
        compose("start", "payment-mock")
        compose("start", "app2")
    wait_healthy(APP2)
    wait_healthy("http://127.0.0.1:8090")
    with connect() as conn:
        owner, remaining = conn.execute("SELECT lease_owner, extract(epoch FROM lease_until - now()) FROM orders "
                                        "WHERE order_id = %s", (order_id,)).fetchone()
    since = str(int(time.time()) - 1)
    t0 = time.monotonic()
    compose("stop", "app1")
    stop_s = time.monotonic() - t0
    settled = wait_final([order_id], timeout_s=60)
    handover_s = time.monotonic() - t0
    log_lines = app1_shutdown_log(since)
    compose("start", "app1")
    wait_healthy(APP1)
    result = verify(prefix, sent)
    problems += result["problems"] + replay_matches(prefix, sent, {key: token})
    released = sum(int(x.split("released ")[1].split(" ")[0]) for x in log_lines if "released " in x)
    finisher = result["facts"][0]["history"][-1] if result["facts"] else ""
    if not settled:
        problems.append("order not final 60 s after the stop")
    if released < 1:
        problems.append("app1 released no lease on shutdown")
    if not finisher.endswith("/recovery") or "by app2:" not in finisher:
        problems.append(f"order not finished by app2's recovery: {finisher}")
    if float(remaining) > 0 and handover_s >= float(remaining) + stop_s:
        problems.append(f"app2 waited for the lease to run out ({handover_s:.1f} s vs {remaining:.1f} s left)")
    teardown(prefix)
    return {"scenario": "graceful stop hands app1's recovery lease to app2 at once", "action": "handover",
            "requests": 1, "lease_owner_at_stop": owner, "lease_seconds_left_at_stop": round(float(remaining), 1),
            "stop_s": round(stop_s, 2), "final_after_s": round(handover_s, 2), "released": released,
            "app1_shutdown_log": log_lines, **result, "problems": problems, "ok": not problems}


def scenario(name: str, tokens: list[str], action: str) -> dict:
    prefix = f"GS-{uuid.uuid4().hex[:6]}-"
    setup(prefix, units=len(tokens) + 5)
    keys = {f"{prefix}{i}": t for i, t in enumerate(tokens)}
    since = str(int(time.time()) - 1)
    sent: dict[str, dict] = {}
    stop_result: dict = {}
    stopper = None
    started = time.monotonic()
    with cf.ThreadPoolExecutor(len(keys)) as pool:
        futures = {k: pool.submit(post_checkout, APP1, prefix, k, t) for k, t in keys.items()}
        first = next(iter(keys))
        order_id = wait_for_order(first)                    # the charge is now in flight on app1
        if action in ("steal", "both"):
            stop_result["stolen"] = steal_lease(order_id)
        if action in ("stop", "both", "burst"):
            def stop():
                t = time.monotonic()
                r = compose("stop", "app1")
                stop_result.update(stop_s=round(time.monotonic() - t, 2), stop_rc=r.returncode)
            stopper = threading.Thread(target=stop)
            stopper.start()
        for k, f in futures.items():
            sent[k] = f.result()
    if stopper:
        stopper.join()
    elapsed = round(time.monotonic() - started, 2)
    order_ids = [o for k in keys if (o := order_of(k)) is not None]
    settled = wait_final(order_ids)
    log_lines = app1_shutdown_log(since) if stopper else []
    if stopper:
        compose("start", "app1")
        wait_healthy(APP1)
    result = verify(prefix, sent)
    result["problems"] += replay_matches(prefix, sent, keys)
    if not settled:
        result["problems"].append("orders did not settle within 120 s")
    teardown(prefix)
    return {"scenario": name, "action": action, "requests": len(keys), "client_wall_s": elapsed,
            **stop_result, "app1_shutdown_log": log_lines, **result, "ok": not result["problems"]}


SCENARIOS = [
    ("stop during delayed payment that was charged", ["tok_timeout_charged"], "stop"),
    ("stop during delayed payment that never reached the provider", ["tok_timeout_notcharged"], "stop"),
    ("lease taken over while the handler waits on a charged payment", ["tok_timeout_charged"], "steal"),
    ("lease taken over while the handler waits on a lost payment", ["tok_timeout_notcharged"], "steal"),
    ("lease taken over AND graceful stop, charged payment", ["tok_timeout_charged"], "both"),
    ("stop with 30 mixed checkouts in flight",
     ["tok_timeout_charged"]
     + (["tok_ok", "tok_decline", "tok_timeout_charged", "tok_timeout_notcharged", "card-x"] * 6)[:29], "burst"),
]


def main() -> int:
    # No options: parsing still matters, so that `--help` prints this description instead of stopping replicas.
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args()
    wait_healthy(APP1)
    wait_healthy(APP2)
    results = [scenario(*s) for s in SCENARIOS] + [scenario_handover()]
    write_json("graceful_shutdown.json", results)
    banner("Graceful shutdown and lease handover")
    for r in results:
        codes: dict = {}
        for f in r["facts"]:
            codes[f"{f['client_code']}->{f['status']}"] = codes.get(f"{f['client_code']}->{f['status']}", 0) + 1
        print(f"  [{'PASS' if r['ok'] else 'FAIL'}] {r['scenario']}")
        print(f"         client answer -> final status: {codes}; stock [initial, available, reserved, sold] {r['stock']}"
              + (f"; stop took {r['stop_s']} s" if "stop_s" in r else "")
              + (f"; lease stolen: {r['stolen']}" if "stolen" in r else "")
              + (f"; lease {r['lease_owner_at_stop']} had {r['lease_seconds_left_at_stop']} s left, "
                 f"order final {r['final_after_s']} s after the stop" if r["action"] == "handover" else ""))
        if r["requests"] == 1 and r["facts"]:
            print(f"         history: {' | '.join(r['facts'][0]['history'])}")
        for line in r["app1_shutdown_log"]:
            print(f"         app1: {line}")
        for p in r["problems"]:
            print(f"         PROBLEM: {p}")
    ok = all(r["ok"] for r in results)
    print(f"  all scenarios ok: {ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
