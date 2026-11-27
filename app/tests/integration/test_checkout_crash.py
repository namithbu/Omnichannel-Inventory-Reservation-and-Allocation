"""Real crashes: an application process is SIGKILLed at a chosen saga step; the running replicas recover it.

A third application process ("crashy") is started from the test with FAULT_INJECTION=1 against the same
database and payment mock. A checkout sent to it with `X-Fault: <step>` makes it kill itself with SIGKILL at
that step, exactly like `kill -9`. Nothing is mocked: recovery is done by app1/app2's own workers once the
order lease (10 s) expires, and the client's retry with the same key goes through nginx.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import httpx
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform == "win32", reason="needs SIGKILL and the Linux test container"),
]

PORT = 8100


@pytest.fixture
def crashy(database_url, payment_url):
    env = {**os.environ, "DATABASE_URL": database_url, "PAYMENT_URL": payment_url, "REPLICA_ID": "crashy",
           "FAULT_INJECTION": "1", "LOG_LEVEL": "WARNING"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "inventory.main:create_app",
                             "--host", "127.0.0.1", "--port", str(PORT)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{PORT}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("crashy app did not become healthy")
    yield url, proc
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def wait_for(world, wanted, timeout_s=40):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        orders = world.orders()
        if orders and orders[0][1] in wanted:
            return orders[0]
        time.sleep(0.25)
    raise AssertionError(f"order not recovered: {world.orders()}")


@pytest.mark.parametrize("fault, final, code, stock_after", [
    ("after_order_created", "PAYMENT_FAILED", 402, (5, 0, 0)),   # killed before the charge was sent
    ("after_charge", "CONFIRMED", 201, (3, 0, 2)),               # killed after the provider charged
    ("after_paid", "CONFIRMED", 201, (3, 0, 2)),                 # killed after PAID, before allocation
])
def test_process_killed_mid_saga_is_recovered_by_the_replicas(crashy, service_urls, shared_world,
                                                              payments_database_url, fault, final, code, stock_after):
    url, proc = crashy
    w = shared_world.seed([("A", "N1", 5)], km={"N1": 3})
    key = w.new_key()
    body = {"zone": w.zone, "lines": [{"sku": w.sku("A"), "qty": 2}], "card_token": "tok_ok"}

    with pytest.raises(httpx.HTTPError):                          # the connection dies with the process
        httpx.post(f"{url}/checkout", json=body, headers={"Idempotency-Key": key, "X-Fault": fault}, timeout=30)
    assert proc.wait(timeout=10) == -9                            # really SIGKILLed

    # Within the 10 s lease the order is visibly in flight, and the reservation is still checking out.
    [(order_id, status, *_)] = w.orders()
    in_flight = httpx.get(f"{service_urls['lb']}/orders/{order_id}", timeout=30).json()
    if status not in ("CONFIRMED", "PAYMENT_FAILED"):
        assert in_flight["final"] is False and in_flight["status"] in ("PAYMENT_PENDING", "PAID")

    order = wait_for(w, {final})
    assert order[1] == final
    assert w.stock("A", "N1") == stock_after
    current = httpx.get(f"{service_urls['lb']}/orders/{order[0]}", timeout=30).json()     # read model agrees
    assert current["status"] == final and current["history"][-1]["by"].endswith("/recovery")
    retry = httpx.post(f"{service_urls['lb']}/checkout", json=body, headers={"Idempotency-Key": key}, timeout=30)
    assert retry.status_code == code and retry.headers["Idempotent-Replayed"] == "true"
    assert retry.json()["order_id"] == str(order[0])
    assert len(w.orders()) == 1                                    # the retry did not create a second order
    w.assert_invariants()
    w.assert_money_consistent(payments_database_url)
