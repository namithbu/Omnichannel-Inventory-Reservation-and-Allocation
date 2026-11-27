"""Idempotency against a real (fresh) Postgres, driving the same code path as the HTTP route.

Failure scenarios are simulated where they happen: a claim that is never finished (crash), an owner that is
slower than its lease (stall), database errors in the middle of processing, and a process restart.
"""
from __future__ import annotations

import asyncio
import dataclasses

import psycopg
import pytest

from inventory import idempotency, reservations_api
from inventory.config import Settings
from inventory.idempotency import KeyReused, StillInProgress
from inventory.reservations import Contended
from inventory.reservations_api import ENDPOINT, process_reservation, request_fingerprint
from tests.integration.conftest import open_pool

pytestmark = pytest.mark.integration


@pytest.fixture
def world(shared_world):
    """Shared database with prefixed, isolated data: these tests need no private database (creating one per
    test costs 1-3 s of fsync on Docker Desktop), and the replicas' sweepers do not affect them."""
    return shared_world


@pytest.fixture
def settings(database_url):
    return Settings(replica_id="test", database_url=database_url, db_pool_min=1, db_pool_max=20,
                    db_statement_timeout_ms=10_000, log_level="INFO",
                    idempotency_lease_s=30, idempotency_wait_s=10.0)


def run(world, settings, key, short_lines, **overrides):
    s = dataclasses.replace(settings, **overrides)

    async def main():
        async with open_pool(world.url) as pool:
            return await process_reservation(pool, s, key, world.zone, world.lines(short_lines))
    return asyncio.run(main())


def key_row(world, key):
    with psycopg.connect(world.url) as conn:
        return conn.execute("SELECT status, response_code FROM idempotency_keys "
                            "WHERE endpoint = %s AND idem_key = %s", (ENDPOINT, key)).fetchone()


def slow_first_reserve(monkeypatch, delay_s):
    """Make the first reservation attempt stall for `delay_s` before touching stock (a slow owner)."""
    real = reservations_api.reserve
    calls = {"n": 0}

    async def maybe_slow(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(delay_s)
        return await real(*args, **kwargs)
    monkeypatch.setattr(reservations_api, "reserve", maybe_slow)
    return calls


# --- basic behaviour -----------------------------------------------------------------------------------------------

def test_first_request_then_replay_returns_identical_bytes_and_deducts_once(world, settings):
    """Also the 'client timed out but the server finished' case: the retry gets the original result."""
    world.seed([("A", "N1", 10)], km={"N1": 1})
    key = world.new_key()
    first = run(world, settings, key, {"A": 2})
    replay = run(world, settings, key, {"A": 2})

    assert first.status_code == 201 and first.headers == {}
    assert (replay.status_code, replay.body) == (first.status_code, first.body)
    assert replay.headers == {"Idempotent-Replayed": "true"}
    assert world.reservation_count() == 1 and world.stock("A", "N1") == (8, 2, 0)
    assert key_row(world, key) == ("DONE", 201)
    world.assert_invariants()


def test_equivalent_request_is_a_replay_and_a_different_one_is_rejected(world, settings):
    world.seed([("A", "N1", 10), ("B", "N1", 10)], km={"N1": 1})
    key = world.new_key()
    first = run(world, settings, key, {"A": 2, "B": 1})
    assert run(world, settings, key, {"B": 1, "A": 2}).body == first.body       # same logical request
    with pytest.raises(KeyReused):
        run(world, settings, key, {"A": 3, "B": 1})
    with pytest.raises(KeyReused):
        run(world, settings, key, {"A": 2})
    assert world.reservation_count() == 1


def test_different_keys_with_the_same_payload_are_independent(world, settings):
    world.seed([("A", "N1", 10)], km={"N1": 1})
    bodies = {run(world, settings, world.new_key(), {"A": 1}).body for _ in range(3)}
    assert len(bodies) == 3 and world.reservation_count() == 3
    assert world.stock("A", "N1") == (7, 3, 0)


def test_out_of_stock_is_a_decision_and_is_replayed_even_after_restock(world, settings):
    world.seed([("A", "N1", 1)], km={"N1": 1})
    key = world.new_key()
    first = run(world, settings, key, {"A": 2})
    assert first.status_code == 409 and '"OUT_OF_STOCK"' in first.body
    with psycopg.connect(world.url, autocommit=True) as conn:        # stock arrives later
        conn.execute("UPDATE stock SET initial = 5, available = 5 WHERE sku = %s", (world.sku("A"),))
    replay = run(world, settings, key, {"A": 2})
    assert (replay.status_code, replay.body) == (409, first.body)
    assert world.reservation_count() == 0


def test_unknown_sku_is_stored(world, settings):
    world.seed([("A", "N1", 1)], km={"N1": 1})
    key = world.new_key()
    first = run(world, settings, key, {"NOPE": 1})
    assert first.status_code == 422 and key_row(world, key) == ("DONE", 422)
    assert run(world, settings, key, {"NOPE": 1}).body == first.body


def test_contended_is_not_stored_so_a_retry_with_the_same_key_runs_again(world, settings, monkeypatch):
    world.seed([("A", "N1", 5)], km={"N1": 1})
    real = reservations_api.reserve
    calls = {"n": 0}

    async def contended_once(*args, **kwargs):
        calls["n"] += 1
        return Contended(5) if calls["n"] == 1 else await real(*args, **kwargs)
    monkeypatch.setattr(reservations_api, "reserve", contended_once)

    key = world.new_key()
    first = run(world, settings, key, {"A": 1})
    assert first.status_code == 409 and first.headers == {"Retry-After": "1"}
    assert key_row(world, key) is None                     # claim released, nothing stored
    second = run(world, settings, key, {"A": 1})
    assert second.status_code == 201 and world.reservation_count() == 1


# --- concurrency ---------------------------------------------------------------------------------------------------

def test_thirty_simultaneous_requests_with_one_key_create_one_reservation(world, settings):
    world.seed([("A", "N1", 100)], km={"N1": 1})
    key = world.new_key()

    async def main():
        async with open_pool(world.url, max_size=40) as pool:
            return await asyncio.gather(*[
                process_reservation(pool, settings, key, world.zone, world.lines({"A": 3})) for _ in range(30)])
    results = asyncio.run(main())

    assert {(r.status_code, r.body) for r in results} == {(201, results[0].body)}
    assert sum(1 for r in results if not r.headers) == 1          # exactly one executed; 29 replays
    assert world.reservation_count() == 1 and world.stock("A", "N1") == (97, 3, 0)
    world.assert_invariants()


def test_request_arriving_while_first_is_in_progress_waits_for_its_result(world, settings, monkeypatch):
    world.seed([("A", "N1", 10)], km={"N1": 1})
    slow_first_reserve(monkeypatch, delay_s=1.0)
    key = world.new_key()

    async def main():
        async with open_pool(world.url) as pool:
            first = asyncio.create_task(process_reservation(pool, settings, key, world.zone, world.lines({"A": 1})))
            await asyncio.sleep(0.2)                               # the first call owns the key and is busy
            second = await process_reservation(pool, settings, key, world.zone, world.lines({"A": 1}))
            return await first, second
    first, second = asyncio.run(main())
    assert second.body == first.body and second.headers == {"Idempotent-Replayed": "true"}
    assert world.reservation_count() == 1


def test_waiting_longer_than_the_budget_reports_in_progress(world, settings, monkeypatch):
    world.seed([("A", "N1", 10)], km={"N1": 1})
    slow_first_reserve(monkeypatch, delay_s=1.5)
    key = world.new_key()
    quick = dataclasses.replace(settings, idempotency_wait_s=0.3)

    async def main():
        async with open_pool(world.url) as pool:
            first = asyncio.create_task(process_reservation(pool, settings, key, world.zone, world.lines({"A": 1})))
            await asyncio.sleep(0.2)
            with pytest.raises(StillInProgress):
                await process_reservation(pool, quick, key, world.zone, world.lines({"A": 1}))
            return await first
    assert asyncio.run(main()).status_code == 201
    assert world.reservation_count() == 1


# --- failure and recovery ------------------------------------------------------------------------------------------

def claim_and_abandon(world, key, short_lines, lease_s):
    """A request that claimed the key and then died (crash / kill -9) without finishing or releasing."""
    async def main():
        async with open_pool(world.url) as pool:
            return await idempotency.begin(pool, ENDPOINT, key,
                                           request_fingerprint(world.zone, world.lines(short_lines)),
                                           lease_s=lease_s, wait_s=0)
    return asyncio.run(main())


def test_crashed_owner_blocks_until_its_lease_expires_then_a_retry_takes_over(world, settings):
    world.seed([("A", "N1", 10)], km={"N1": 1})
    key = world.new_key()
    claim_and_abandon(world, key, {"A": 2}, lease_s=1)

    with pytest.raises(StillInProgress):                     # lease still valid: nobody may run it twice
        run(world, settings, key, {"A": 2}, idempotency_wait_s=0.2)
    import time; time.sleep(1.1)                             # noqa: E702 - the lease runs out
    result = run(world, settings, key, {"A": 2})
    assert result.status_code == 201 and result.headers == {}
    assert world.reservation_count() == 1 and world.stock("A", "N1") == (8, 2, 0)


def test_stale_owner_finishing_after_takeover_is_rolled_back_and_reports_new_owners_result(
        world, settings, monkeypatch):
    """Owner A stalls past its 1 s lease; B takes over and finishes; then A tries to commit its hold.
    A's guarded write must fail, its reservation must roll back, and A must return B's response."""
    world.seed([("A", "N1", 10)], km={"N1": 1})
    # A stalls for 3 s, far past its 1 s lease; B arrives at 1.2 s and (polling, by DB time) takes over as
    # soon as the lease has expired. The wide margin keeps the ordering robust on a loaded machine.
    slow_first_reserve(monkeypatch, delay_s=3.0)
    key = world.new_key()
    short = dataclasses.replace(settings, idempotency_lease_s=1)

    async def main():
        async with open_pool(world.url) as pool:
            a = asyncio.create_task(process_reservation(pool, short, key, world.zone, world.lines({"A": 2})))
            await asyncio.sleep(1.2)                         # A's lease has expired; A is still stalled
            b = await process_reservation(pool, short, key, world.zone, world.lines({"A": 2}))
            return await a, b
    a, b = asyncio.run(main())

    assert b.status_code == 201 and b.headers == {}           # B executed
    assert a.body == b.body                                   # A reports B's result, not its own
    assert world.reservation_count() == 1                     # A's hold was rolled back
    assert world.stock("A", "N1") == (8, 2, 0)                # deducted once
    world.assert_invariants()


def test_database_error_during_processing_releases_the_claim(world, settings, monkeypatch):
    world.seed([("A", "N1", 10)], km={"N1": 1})
    real = reservations_api.reserve
    calls = {"n": 0}

    async def fail_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise psycopg.OperationalError("connection lost")
        return await real(*args, **kwargs)
    monkeypatch.setattr(reservations_api, "reserve", fail_once)

    key = world.new_key()
    with pytest.raises(psycopg.OperationalError):            # the route maps this to 503
        run(world, settings, key, {"A": 1})
    assert key_row(world, key) is None                        # released: retry runs immediately
    assert run(world, settings, key, {"A": 1}).status_code == 201
    assert world.reservation_count() == 1


def test_database_error_when_release_also_fails_recovers_after_the_lease(world, settings, monkeypatch):
    world.seed([("A", "N1", 10)], km={"N1": 1})

    async def broken(*args, **kwargs):
        raise psycopg.OperationalError("database went away")
    monkeypatch.setattr(reservations_api, "reserve", broken)
    monkeypatch.setattr(idempotency, "release", broken)

    key = world.new_key()
    with pytest.raises(psycopg.OperationalError):
        run(world, settings, key, {"A": 1}, idempotency_lease_s=1)
    assert key_row(world, key) == ("IN_PROGRESS", None)       # orphaned claim
    monkeypatch.undo()
    import time; time.sleep(1.1)                              # noqa: E702
    assert run(world, settings, key, {"A": 1}).status_code == 201
    assert world.reservation_count() == 1


def test_unfinished_request_survives_an_application_restart(world, settings):
    """Process 1 claims and dies; process 2 (a new pool, as after a restart) completes the request once."""
    world.seed([("A", "N1", 10)], km={"N1": 1})
    key = world.new_key()
    claim_and_abandon(world, key, {"A": 1}, lease_s=1)        # process 1
    import time; time.sleep(1.1)                              # noqa: E702
    first = run(world, settings, key, {"A": 1})               # process 2
    again = run(world, settings, key, {"A": 1})
    assert first.status_code == 201 and again.body == first.body
    assert world.reservation_count() == 1


def test_replay_after_the_reservation_expired_returns_the_original_and_holds_nothing_new(world, settings):
    world.seed([("A", "N1", 5)], km={"N1": 1})
    key = world.new_key()
    first = run(world, settings, key, {"A": 2})
    world.expire_all_held()
    world.wait_until_no_held()                                # the running replicas' sweepers expire it
    assert world.stock("A", "N1") == (5, 0, 0)

    replay = run(world, settings, key, {"A": 2})
    assert replay.body == first.body                          # the original answer ...
    assert world.statuses() == {"EXPIRED": 1}                 # ... but no new hold
    assert world.stock("A", "N1") == (5, 0, 0)
