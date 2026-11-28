"""Reservation service against a real (fresh) Postgres: holds, conflicts, rollback, retries, concurrency."""
from __future__ import annotations

import asyncio
from collections import Counter

import psycopg
import pytest
from psycopg_pool import PoolTimeout

from inventory import reservations
from inventory.allocator import Quality, SearchLimits, StockLevel, allocate
from inventory.db import run_tx
from inventory.reservations import (
    Contended, OutOfStock, Reserved, StockConflict, UnknownSkus, UnknownZone, apply_plan, reserve,
)
from tests.integration.conftest import open_pool

pytestmark = pytest.mark.integration

LIMITS = SearchLimits()


@pytest.fixture
def world(shared_world):
    """Shared database with prefixed, isolated data. These tests never let a hold expire, so the replicas'
    sweepers cannot interfere, and they avoid the 1-3 s cost of creating a private database per test."""
    return shared_world


def do_reserve(world, short_lines, *, ttl_s=300, max_attempts=5, limits=LIMITS):
    async def main():
        async with open_pool(world.url) as pool:
            return await reserve(pool, world.zone, world.lines(short_lines),
                                 ttl_s=ttl_s, limits=limits, max_attempts=max_attempts)
    return asyncio.run(main())


# --- successful holds ---------------------------------------------------------------------------------------

def test_multi_sku_reservation_holds_exactly_the_planned_units(world):
    # A only at N1, B only at N2: two shipments; quantities must land on exactly those rows.
    world.seed([("A", "N1", 5), ("B", "N2", 4), ("B", "N3", 9)], km={"N1": 3, "N2": 5, "N3": 50})
    outcome = do_reserve(world, {"A": 2, "B": 3})

    assert isinstance(outcome, Reserved) and outcome.attempts == 1
    assert world.lines_of(outcome.reservation_id) == {("A", "N1"): 2, ("B", "N2"): 3}
    assert world.stock("A", "N1") == (3, 2, 0)
    assert world.stock("B", "N2") == (1, 3, 0)
    assert world.stock("B", "N3") == (9, 0, 0)
    assert world.statuses() == {"HELD": 1}
    world.assert_invariants()


def test_expiry_is_set_from_database_time(world):
    world.seed([("A", "N1", 1)], km={"N1": 1})
    outcome = do_reserve(world, {"A": 1}, ttl_s=300)
    with psycopg.connect(world.url) as conn:
        seconds = conn.execute("SELECT extract(epoch FROM expires_at - created_at) FROM reservations "
                               "WHERE reservation_id = %s", (outcome.reservation_id,)).fetchone()[0]
    assert 299.9 <= float(seconds) <= 300.1


def test_line_split_across_nodes_is_held_on_each_node(world):
    world.seed([("A", "N1", 2), ("A", "N2", 2)], km={"N1": 1, "N2": 2})
    outcome = do_reserve(world, {"A": 3})
    assert world.lines_of(outcome.reservation_id) == {("A", "N1"): 2, ("A", "N2"): 1}
    world.assert_invariants()


def test_heuristic_plan_from_allocator_is_still_reserved(world):
    # Five SKUs at five different nodes, K = 4: the allocator returns a labelled heuristic plan.
    world.seed([(s, f"N{s}", 1) for s in "ABCDE"], km={f"N{s}": i for i, s in enumerate("ABCDE", 1)})
    outcome = do_reserve(world, {s: 1 for s in "ABCDE"})
    assert isinstance(outcome, Reserved)
    assert outcome.plan.quality is Quality.HEURISTIC and outcome.plan.shipment_count == 5
    assert sum(world.lines_of(outcome.reservation_id).values()) == 5
    world.assert_invariants()


# --- refusals ----------------------------------------------------------------------------------------------

def test_out_of_stock_reports_shortfall_and_changes_nothing(world):
    world.seed([("A", "N1", 2), ("B", "N1", 5)], km={"N1": 1})
    outcome = do_reserve(world, {"A": 3, "B": 1})
    assert outcome == OutOfStock(((world.sku("A"), 1),))
    assert world.statuses() == {}
    assert world.stock("A", "N1") == (2, 0, 0) and world.stock("B", "N1") == (5, 0, 0)


def test_safety_stock_is_never_reserved(world):
    # N1: 3 available, safety 2 -> 1 sellable. N2: 1. Total sellable for A = 2.
    world.seed([("A", "N1", 3, 2), ("A", "N2", 1)], km={"N1": 1, "N2": 2})
    assert isinstance(do_reserve(world, {"A": 3}), OutOfStock)
    assert isinstance(do_reserve(world, {"A": 2}), Reserved)
    assert world.stock("A", "N1") == (2, 1, 0)       # stopped exactly at the safety floor
    assert isinstance(do_reserve(world, {"A": 1}), OutOfStock)
    world.assert_invariants()


def test_node_that_does_not_serve_the_zone_is_not_used(world):
    world.seed([("A", "FAR", 10)], km={})          # FAR has stock but no distance to this zone
    world.seed([("B", "N1", 1)], km={"N1": 1})     # the zone itself exists
    assert do_reserve(world, {"A": 1}) == OutOfStock(((world.sku("A"), 1),))


def test_unknown_sku_and_unknown_zone_are_rejected(world):
    world.seed([("A", "N1", 1)], km={"N1": 1})
    with pytest.raises(UnknownSkus) as info:
        do_reserve(world, {"A": 1, "NOPE": 1})
    assert info.value.skus == (world.sku("NOPE"),)

    async def wrong_zone():
        async with open_pool(world.url) as pool:
            await reserve(pool, "no-such-zone", world.lines({"A": 1}), ttl_s=300, limits=LIMITS, max_attempts=1)
    with pytest.raises(UnknownZone):
        asyncio.run(wrong_zone())


# --- conflicts, rollback, retry -------------------------------------------------------------------------------

def test_conflict_mid_plan_rolls_back_every_earlier_hold(world):
    """Plan picks (A, N1) then (B, N1). B is taken after the plan was made: the A hold must be undone too."""
    world.seed([("A", "N1", 1), ("B", "N1", 1)], km={"N1": 1})
    levels = [StockLevel(world.sku(s), world.node("N1"), 1, 0) for s in "AB"]
    stale_plan = allocate(world.lines({"A": 1, "B": 1}), levels, {world.node("N1"): 1})
    assert isinstance(do_reserve(world, {"B": 1}), Reserved)      # someone else takes B

    async def main():
        async with open_pool(world.url) as pool:
            await run_tx(pool, lambda conn: apply_plan(conn, world.zone, stale_plan, 300))
    with pytest.raises(StockConflict) as info:
        asyncio.run(main())

    assert info.value.sku == world.sku("B")
    assert world.stock("A", "N1") == (1, 0, 0)        # the A decrement was rolled back
    assert world.statuses() == {"HELD": 1}            # only the competing reservation exists
    world.assert_invariants()


def test_stale_snapshot_is_replanned_on_fresh_stock(world, monkeypatch):
    """First snapshot claims N1 has stock (it does not): the hold fails, the retry plans N2 from real data."""
    world.seed([("A", "N1", 0), ("A", "N2", 1)], km={"N1": 1, "N2": 5})
    real_load = reservations.load_snapshot
    calls = Counter()

    async def stale_then_real(pool, zone, skus):
        calls["n"] += 1
        if calls["n"] == 1:
            return [StockLevel(world.sku("A"), world.node("N1"), 1, 0)], {world.node("N1"): 1}
        return await real_load(pool, zone, skus)

    monkeypatch.setattr(reservations, "load_snapshot", stale_then_real)
    outcome = do_reserve(world, {"A": 1})
    assert isinstance(outcome, Reserved) and outcome.attempts == 2
    assert world.lines_of(outcome.reservation_id) == {("A", "N2"): 1}
    world.assert_invariants()


def test_retry_exhaustion_returns_contended_and_changes_nothing(world, monkeypatch):
    world.seed([("A", "N1", 5)], km={"N1": 1})
    attempts = Counter()

    async def always_conflict(conn, plan):
        attempts["n"] += 1   # runs after insert_reservation: the reservation row must roll back with the attempt
        await conn.execute("UPDATE stock SET available = available - 1, reserved = reserved + 1 "
                           "WHERE sku = %s AND node_id = %s", (world.sku("A"), world.node("N1")))
        raise StockConflict(world.sku("A"), world.node("N1"))

    monkeypatch.setattr(reservations, "take_stock", always_conflict)
    outcome = do_reserve(world, {"A": 1}, max_attempts=4)
    assert outcome == Contended(4) and attempts["n"] == 4
    assert world.statuses() == {}                       # every attempt rolled back
    assert world.stock("A", "N1") == (5, 0, 0)


# --- concurrency on a real database ---------------------------------------------------------------------------

def test_last_unit_race_has_exactly_one_winner(world):
    world.seed([("A", "N1", 1)], km={"N1": 1})

    async def main():
        async with open_pool(world.url, max_size=30) as pool:
            return await asyncio.gather(*[
                reserve(pool, world.zone, world.lines({"A": 1}), ttl_s=300, limits=LIMITS, max_attempts=5)
                for _ in range(40)])
    outcomes = asyncio.run(main())

    assert sum(isinstance(o, Reserved) for o in outcomes) == 1
    assert all(isinstance(o, (Reserved, OutOfStock)) for o in outcomes)
    assert world.stock("A", "N1") == (0, 1, 0)
    world.assert_invariants()


def test_concurrent_multi_node_reservations_never_oversell(world):
    # 30 units over 3 nodes, 100 buyers of 1-2 units across two SKUs. Generous retries so stock is used up.
    world.seed([("A", "N1", 10), ("A", "N2", 10), ("A", "N3", 10), ("B", "N1", 5), ("B", "N3", 5)],
               km={"N1": 1, "N2": 2, "N3": 3})

    async def main():
        async with open_pool(world.url, max_size=40) as pool:
            jobs = [reserve(pool, world.zone, world.lines({"A": 1 + i % 2, **({"B": 1} if i % 3 == 0 else {})}),
                            ttl_s=300, limits=LIMITS, max_attempts=50) for i in range(100)]
            return await asyncio.gather(*jobs)
    outcomes = asyncio.run(main())

    held = sum(qty for o in outcomes if isinstance(o, Reserved) for _, _, qty in o.plan.picks())
    initial, available, reserved, sold = world.totals()
    assert reserved == held and available + reserved == initial == 40
    assert not any(isinstance(o, Contended) for o in outcomes)
    assert any(isinstance(o, OutOfStock) for o in outcomes)    # demand exceeded supply
    world.assert_invariants()


# --- database failure ----------------------------------------------------------------------------------------

def test_unreachable_database_raises_instead_of_reserving():
    async def main():
        async with open_pool("postgresql://inventory:inventory@127.0.0.1:1/inventory", timeout=1.0) as pool:
            await reserve(pool, "Z", {"A": 1}, ttl_s=300, limits=LIMITS, max_attempts=1)
    with pytest.raises((PoolTimeout, psycopg.OperationalError)):
        asyncio.run(main())
