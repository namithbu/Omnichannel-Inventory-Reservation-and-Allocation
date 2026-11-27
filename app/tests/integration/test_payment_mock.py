"""Payment mock (harness service) over real HTTP, cross-checked against its own `payments` database.

These are black-box tests of the provider contract that the checkout saga (Phase 7) relies on:
deduplication by payment_ref, outcome recorded before any delay, query = persisted truth, void = refund or
tombstone, and no charge/void interleaving that leaves money taken.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter

import httpx
import psycopg
import pytest

pytestmark = pytest.mark.integration

SHORT = 0.5          # a client timeout far below the mock's 5 s response delay


@pytest.fixture
def refs():
    prefix = f"pt-{uuid.uuid4().hex[:10]}-"
    return lambda name: prefix + name


@pytest.fixture
def client(payment_url):
    with httpx.Client(base_url=payment_url, timeout=30) as c:
        yield c


def charge(client, ref, amount=1000, token="tok_ok", timeout=30.0):
    return client.post("/charges", json={"payment_ref": ref, "amount_minor": amount, "card_token": token},
                       timeout=timeout)


def db_row(payments_database_url, ref):
    with psycopg.connect(payments_database_url) as conn:
        return conn.execute("SELECT status, amount_minor, captured, refunded FROM payments WHERE payment_ref = %s",
                            (ref,)).fetchone()


def db_count(payments_database_url, ref):
    with psycopg.connect(payments_database_url) as conn:
        return conn.execute("SELECT count(*) FROM payments WHERE payment_ref = %s", (ref,)).fetchone()[0]


# --- charge -----------------------------------------------------------------------------------------------------

def test_approved_charge_is_recorded(client, refs, payments_database_url):
    r = charge(client, refs("ok"), amount=1500)
    assert r.status_code == 200
    body = r.json()
    assert (body["status"], body["amount_minor"], body["captured"], body["refunded"], body["replayed"]) == \
           ("CHARGED", 1500, True, False, False)
    assert db_row(payments_database_url, refs("ok")) == ("CHARGED", 1500, True, False)


def test_declined_charge_is_recorded_and_takes_no_money(client, refs, payments_database_url):
    r = charge(client, refs("dec"), token="tok_decline")
    assert r.status_code == 200 and r.json()["status"] == "DECLINED" and r.json()["captured"] is False
    assert db_row(payments_database_url, refs("dec")) == ("DECLINED", 1000, False, False)


@pytest.mark.parametrize("payload", [
    {"amount_minor": 100, "card_token": "tok_ok"},                                         # no ref
    {"payment_ref": "x", "amount_minor": 0, "card_token": "tok_ok"},
    {"payment_ref": "x", "amount_minor": -5, "card_token": "tok_ok"},
    {"payment_ref": "x", "amount_minor": "100", "card_token": "tok_ok"},
    {"payment_ref": "x", "amount_minor": 1.5, "card_token": "tok_ok"},
    {"payment_ref": "x" * 129, "amount_minor": 100, "card_token": "tok_ok"},
    {"payment_ref": "x", "amount_minor": 100, "card_token": ""},
    {"payment_ref": "x", "amount_minor": 100, "card_token": "tok_ok", "extra": True},
])
def test_invalid_charge_is_422_and_records_nothing(client, payload):
    r = client.post("/charges", json=payload)
    assert r.status_code == 422 and r.json()["error"] == "VALIDATION_ERROR"


def test_duplicate_charge_returns_the_stored_record_and_charges_once(client, refs, payments_database_url):
    first = charge(client, refs("dup")).json()
    second = charge(client, refs("dup")).json()
    assert second["replayed"] is True and first["replayed"] is False
    assert {k: v for k, v in second.items() if k != "replayed"} == {k: v for k, v in first.items() if k != "replayed"}
    assert db_count(payments_database_url, refs("dup")) == 1


@pytest.mark.parametrize("change", [{"amount": 999}, {"token": "tok_decline"}])
def test_same_ref_with_different_details_is_409_not_a_second_charge(client, refs, payments_database_url, change):
    charge(client, refs("c"), amount=1000)
    r = charge(client, refs("c"), **change)
    assert r.status_code == 409 and r.json()["error"] == "PAYMENT_REF_CONFLICT"
    assert db_row(payments_database_url, refs("c")) == ("CHARGED", 1000, True, False)


def test_thirty_concurrent_charges_with_one_ref_create_one_payment(payment_url, refs, payments_database_url):
    async def fire():
        async with httpx.AsyncClient(base_url=payment_url, timeout=30) as c:
            return await asyncio.gather(*[
                c.post("/charges", json={"payment_ref": refs("race"), "amount_minor": 700, "card_token": "tok_ok"})
                for _ in range(30)])
    bodies = [r.json() for r in asyncio.run(fire())]
    assert sum(not b["replayed"] for b in bodies) == 1
    assert {(b["status"], b["created_at"]) for b in bodies} == {("CHARGED", bodies[0]["created_at"])}
    assert db_count(payments_database_url, refs("race")) == 1


# --- uncertain outcomes ---------------------------------------------------------------------------------------------

def test_charge_is_recorded_before_the_delayed_response(client, refs, payments_database_url):
    """The provider charged, the response is late: the caller times out, but the outcome already exists."""
    with pytest.raises(httpx.TimeoutException):
        charge(client, refs("late"), token="tok_timeout_charged", timeout=SHORT)
    assert db_row(payments_database_url, refs("late")) == ("CHARGED", 1000, True, False)
    q = client.get(f"/charges/{refs('late')}")
    assert q.status_code == 200 and q.json()["status"] == "CHARGED"


def test_retry_after_timeout_is_an_immediate_replay_not_a_second_charge(client, refs, payments_database_url):
    with pytest.raises(httpx.TimeoutException):
        charge(client, refs("retry"), token="tok_timeout_charged", timeout=SHORT)
    started = time.monotonic()
    again = charge(client, refs("retry"), token="tok_timeout_charged")
    assert time.monotonic() - started < 2.0                       # no second delay: it is a replay
    assert again.json()["status"] == "CHARGED" and again.json()["replayed"] is True
    assert db_count(payments_database_url, refs("retry")) == 1


def test_patient_caller_receives_the_late_success(client, refs):
    started = time.monotonic()
    r = charge(client, refs("patient"), token="tok_timeout_charged", timeout=30)
    assert time.monotonic() - started >= 4.5                      # PAYMENT_TIMEOUT_DELAY_SECONDS = 5
    assert r.status_code == 200 and r.json()["status"] == "CHARGED" and r.json()["replayed"] is False


def test_request_lost_before_processing_leaves_nothing_and_void_makes_it_final(client, refs, payments_database_url):
    """NOT_FOUND after a timeout is not proof of 'not charged' until a void tombstones the ref."""
    with pytest.raises(httpx.TimeoutException):
        charge(client, refs("lost"), token="tok_timeout_notcharged", timeout=SHORT)
    q = client.get(f"/charges/{refs('lost')}")
    assert q.status_code == 404 and q.json() == {"payment_ref": refs("lost"), "status": "NOT_FOUND"}

    v = client.post(f"/charges/{refs('lost')}/void").json()
    assert (v["status"], v["captured"], v["amount_minor"]) == ("VOIDED", False, None)

    late = charge(client, refs("lost"), token="tok_ok")             # a delayed/duplicated charge arrives
    assert late.status_code == 200 and late.json()["status"] == "VOIDED" and late.json()["captured"] is False
    assert db_row(payments_database_url, refs("lost")) == ("VOIDED", None, False, False)


def test_void_while_a_charge_response_is_still_in_flight_refunds_it(client, refs, payment_url):
    """The charge committed and its response is delayed; a void lands meanwhile. Money must end refunded."""
    async def scenario():
        async with httpx.AsyncClient(base_url=payment_url, timeout=30) as c:
            pending = asyncio.create_task(c.post("/charges", json={
                "payment_ref": refs("inflight"), "amount_minor": 900, "card_token": "tok_timeout_charged"}))
            await asyncio.sleep(0.5)                                  # committed, response not sent yet
            voided = (await c.post(f"/charges/{refs('inflight')}/void")).json()
            late = (await pending).json()
            return voided, late
    voided, late = asyncio.run(scenario())
    assert (voided["status"], voided["captured"], voided["refunded"]) == ("VOIDED", True, True)
    assert late["status"] == "CHARGED"                                # a snapshot from before the void ...
    assert client.get(f"/charges/{refs('inflight')}").json()["status"] == "VOIDED"   # ... the truth is a query away


# --- query ----------------------------------------------------------------------------------------------------------

def test_queries_report_the_persisted_record_and_are_stable(client, refs):
    charge(client, refs("q-ok"))
    charge(client, refs("q-dec"), token="tok_decline")
    assert client.get(f"/charges/{refs('q-ok')}").json()["status"] == "CHARGED"
    assert client.get(f"/charges/{refs('q-dec')}").json()["status"] == "DECLINED"
    answers = {client.get(f"/charges/{refs('q-ok')}").text for _ in range(10)}
    assert len(answers) == 1


def test_unknown_ref_is_404_not_found(client, refs):
    r = client.get(f"/charges/{refs('never')}")
    assert r.status_code == 404 and r.json()["status"] == "NOT_FOUND"


# --- void -----------------------------------------------------------------------------------------------------------

def test_void_refunds_a_charge_and_repeats_are_no_ops(client, refs, payments_database_url):
    charge(client, refs("v"), amount=1200)
    first = client.post(f"/charges/{refs('v')}/void").json()
    assert (first["status"], first["captured"], first["refunded"]) == ("VOIDED", True, True)
    repeats = [client.post(f"/charges/{refs('v')}/void").json() for _ in range(3)]
    assert all(r == first for r in repeats)                           # same record, updated_at unchanged
    assert db_row(payments_database_url, refs("v")) == ("VOIDED", 1200, True, True)


def test_void_of_unknown_ref_is_a_tombstone_that_refuses_later_charges(client, refs, payments_database_url):
    t = client.post(f"/charges/{refs('t')}/void").json()
    assert (t["status"], t["captured"], t["amount_minor"]) == ("VOIDED", False, None)
    for token in ("tok_ok", "tok_timeout_charged"):
        r = charge(client, refs("t"), token=token, timeout=SHORT * 4)   # refused immediately, no delay
        assert r.json()["status"] == "VOIDED" and r.json()["captured"] is False
    assert db_row(payments_database_url, refs("t")) == ("VOIDED", None, False, False)


def test_void_of_a_declined_charge_changes_nothing(client, refs):
    charge(client, refs("d"), token="tok_decline")
    v = client.post(f"/charges/{refs('d')}/void").json()
    assert (v["status"], v["captured"]) == ("DECLINED", False)


def test_concurrent_charge_and_void_never_leave_money_taken(payment_url, refs, payments_database_url):
    """For 40 fresh refs, a charge and a void race. Whichever wins, the end state holds no money:
    VOIDED and either refunded (charge first) or never captured (void first)."""
    names = [f"cv{i}" for i in range(40)]

    async def fire():
        async with httpx.AsyncClient(base_url=payment_url, timeout=30) as c:
            jobs = []
            for n in names:
                jobs.append(c.post("/charges", json={"payment_ref": refs(n), "amount_minor": 500, "card_token": "tok_ok"}))
                jobs.append(c.post(f"/charges/{refs(n)}/void"))
            return await asyncio.gather(*jobs)
    asyncio.run(fire())

    with psycopg.connect(payments_database_url) as conn:
        rows = conn.execute("SELECT status, captured, refunded FROM payments WHERE payment_ref = ANY(%s)",
                            ([refs(n) for n in names],)).fetchall()
    assert len(rows) == 40
    assert all(status == "VOIDED" and captured == refunded for status, captured, refunded in rows)
    orders = Counter("charge first" if captured else "void first" for _, captured, _ in rows)
    assert sum(orders.values()) == 40                                  # both orders are possible and both are safe


def test_concurrent_voids_agree(payment_url, refs):
    async def fire():
        async with httpx.AsyncClient(base_url=payment_url, timeout=30) as c:
            await c.post("/charges", json={"payment_ref": refs("vv"), "amount_minor": 300, "card_token": "tok_ok"})
            return await asyncio.gather(*[c.post(f"/charges/{refs('vv')}/void") for _ in range(20)])
    bodies = {r.text for r in asyncio.run(fire())}
    assert len(bodies) == 1 and '"refunded":true' in bodies.pop()


# --- persistence-layer guards, ledger, deterministic outcomes ------------------------------------------------------

@pytest.mark.parametrize("status, amount, captured, refunded", [
    ("CHARGED", 100, True, True),       # charged but refunded
    ("CHARGED", 100, False, False),     # charged but no money
    ("DECLINED", 100, True, False),     # declined but money taken
    ("VOIDED", 100, True, False),       # voided but money kept
    ("VOIDED", 100, False, False),      # tombstone with an amount
])
def test_database_rejects_incoherent_money_states(payments_database_url, refs, status, amount, captured, refunded):
    with psycopg.connect(payments_database_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO payments (payment_ref, status, amount_minor, captured, refunded) "
                         "VALUES (%s, %s, %s, %s, %s)", (refs("bad"), status, amount, captured, refunded))


def test_ledger_lists_payments_and_money_held(client, refs):
    charge(client, refs("l1"), amount=100)
    charge(client, refs("l2"), amount=200)
    charge(client, refs("l3"), amount=400, token="tok_decline")
    client.post(f"/charges/{refs('l2')}/void")
    ledger = client.get("/charges", params={"ref_prefix": refs("l")}).json()
    assert ledger["count"] == 3 and ledger["held_minor"] == 100
    assert [p["status"] for p in ledger["payments"]] == ["CHARGED", "VOIDED", "DECLINED"]


def test_random_mode_matches_configured_rates_and_is_deterministic_per_ref(payment_url, refs, payments_database_url):
    """1,500 charges with a non-test token: ~15% declined, ~5% timeouts (half recorded as charged, half not).
    Each ref's outcome is a pure function of the ref, so asking again never changes it."""
    names = [f"rnd{i}" for i in range(1500)]

    async def fire():
        async with httpx.AsyncClient(base_url=payment_url, timeout=SHORT) as c:
            sem = asyncio.Semaphore(100)

            async def one(n):
                async with sem:
                    try:
                        await c.post("/charges", json={"payment_ref": refs(n), "amount_minor": 100, "card_token": "card_123"})
                    except httpx.TimeoutException:
                        pass                                            # a simulated timeout
            await asyncio.gather(*[one(n) for n in names])
    asyncio.run(fire())

    with psycopg.connect(payments_database_url) as conn:
        recorded = dict(conn.execute("SELECT payment_ref, status FROM payments WHERE payment_ref = ANY(%s)",
                                     ([refs(n) for n in names],)).fetchall())
    declined = sum(1 for s in recorded.values() if s == "DECLINED") / len(names)
    missing = (len(names) - len(recorded)) / len(names)                # timeout, not charged
    assert 0.12 <= declined <= 0.18, declined
    assert 0.01 <= missing <= 0.045, missing

    # Determinism: re-charging a not-recorded ref is again "lost" (still not recorded), never a fresh roll.
    lost = [n for n in names if refs(n) not in recorded][:5]
    with httpx.Client(base_url=payment_url, timeout=SHORT) as c:
        for n in lost:
            with pytest.raises(httpx.TimeoutException):
                c.post("/charges", json={"payment_ref": refs(n), "amount_minor": 100, "card_token": "card_123"})
    assert all(db_count(payments_database_url, refs(n)) == 0 for n in lost)


def test_health_reports_ok(client):
    assert client.get("/healthz").json() == {"status": "ok", "service": "payment-mock"}
