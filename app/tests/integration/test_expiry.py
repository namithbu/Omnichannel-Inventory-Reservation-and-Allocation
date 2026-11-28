"""Expiry sweeper against a real (fresh) Postgres: correctness, exactly-once release, many sweepers, outages."""
from __future__ import annotations

import asyncio
import time

import pytest

from inventory.allocator import SearchLimits
from inventory.reservations import Reserved, reserve
from inventory.sweeper import run_sweeper, sweep_expired
from tests.integration.conftest import open_pool

pytestmark = pytest.mark.integration

LIMITS = SearchLimits()


async def hold_many(pool, world, short_lines, count, ttl_s=300):
    outcomes = await asyncio.gather(*[
        reserve(pool, world.zone, world.lines(short_lines), ttl_s=ttl_s, limits=LIMITS, max_attempts=50)
        for _ in range(count)])
    assert all(isinstance(o, Reserved) for o in outcomes), outcomes
    return outcomes


async def sweep_until_idle(pool, batch_size=100):
    total = 0
    while (n := await sweep_expired(pool, batch_size)):
        total += n
    return total


def test_expired_reservation_is_marked_and_its_stock_returned(world):
    world.seed([("A", "N1", 10), ("B", "N2", 4)], km={"N1": 1, "N2": 2})

    async def main():
        async with open_pool(world.url) as pool:
            await reserve(pool, world.zone, world.lines({"A": 3, "B": 1}), ttl_s=1, limits=LIMITS, max_attempts=1)
            assert world.stock("A", "N1") == (7, 3, 0)          # the PDF's "immediately: 7 and 3"
            assert await sweep_expired(pool, 100) == 0           # not due yet
            await asyncio.to_thread(world.wait_until_all_due)    # 1 s TTL elapses (by database time)
            return await sweep_expired(pool, 100)
    assert asyncio.run(main()) == 1
    assert world.stock("A", "N1") == (10, 0, 0) and world.stock("B", "N2") == (4, 0, 0)
    assert world.statuses() == {"EXPIRED": 1}
    world.assert_invariants()


def test_unexpired_reservations_are_untouched(world):
    world.seed([("A", "N1", 5)], km={"N1": 1})

    async def main():
        async with open_pool(world.url) as pool:
            await hold_many(pool, world, {"A": 1}, 3)
            return await sweep_expired(pool, 100)
    assert asyncio.run(main()) == 0
    assert world.statuses() == {"HELD": 3} and world.stock("A", "N1") == (2, 3, 0)


def test_many_reservations_on_one_row_release_every_unit(world):
    """The aggregation trap: 60 reservations on the SAME stock row expiring in ONE batch."""
    world.seed([("A", "N1", 60)], km={"N1": 1})

    async def main():
        async with open_pool(world.url) as pool:
            await hold_many(pool, world, {"A": 1}, 60)
            world.expire_all_held()
            return await sweep_expired(pool, 100)
    assert asyncio.run(main()) == 60
    assert world.stock("A", "N1") == (60, 0, 0)
    world.assert_invariants()


def test_batches_are_bounded_and_drain(world):
    world.seed([("A", "N1", 25)], km={"N1": 1})

    async def main():
        async with open_pool(world.url) as pool:
            await hold_many(pool, world, {"A": 1}, 25)
            world.expire_all_held()
            return [await sweep_expired(pool, 10) for _ in range(4)]
    assert asyncio.run(main()) == [10, 10, 5, 0]
    assert world.stock("A", "N1") == (25, 0, 0)


def test_concurrent_sweepers_release_each_reservation_exactly_once(world):
    """8 sweepers race over 200 due reservations: the expired counts must add up to exactly 200, and stock
    must return exactly to its initial level (a double release would break conservation or the CHECK)."""
    world.seed([("A", "N1", 100), ("A", "N2", 100), ("B", "N1", 50)], km={"N1": 1, "N2": 2})

    async def main():
        async with open_pool(world.url, max_size=40) as pool:
            await hold_many(pool, world, {"A": 1}, 150)
            await hold_many(pool, world, {"A": 1, "B": 1}, 50)
            world.expire_all_held()
            return await asyncio.gather(*[sweep_until_idle(pool, batch_size=7) for _ in range(8)])
    per_sweeper = asyncio.run(main())

    assert sum(per_sweeper) == 200
    assert sum(1 for n in per_sweeper if n) > 1          # the work really was shared
    assert world.statuses() == {"EXPIRED": 200}
    assert world.totals() == (250, 250, 0, 0)
    world.assert_invariants()


def test_reserving_while_sweeping_keeps_every_invariant(world):
    """New reservations and expiries hit the same rows at the same time; nothing may be lost or doubled."""
    world.seed([("A", "N1", 20), ("A", "N2", 20)], km={"N1": 1, "N2": 2})

    async def buyer(pool):
        for _ in range(15):
            await reserve(pool, world.zone, world.lines({"A": 1}), ttl_s=1, limits=LIMITS, max_attempts=10)
            await asyncio.sleep(0.02)

    async def sweeper(pool, stop):
        while not stop.is_set():
            await sweep_expired(pool, 5)
            await asyncio.sleep(0.01)

    async def main():
        async with open_pool(world.url, max_size=30) as pool:
            stop = asyncio.Event()
            sweepers = [asyncio.create_task(sweeper(pool, stop)) for _ in range(3)]
            await asyncio.gather(*[buyer(pool) for _ in range(10)])
            world.assert_invariants()                       # mid-run: holds and stock agree
            await asyncio.to_thread(world.wait_until_all_due)   # let the last holds expire (DB time)
            stop.set()
            await asyncio.gather(*sweepers)
            await sweep_until_idle(pool)
    asyncio.run(main())

    assert set(world.statuses()) == {"EXPIRED"}
    assert world.totals() == (40, 40, 0, 0)
    world.assert_invariants()


def test_sweeper_survives_database_outage_and_resumes(world, caplog):
    """A sweeper whose database is unreachable keeps running (logging and backing off) instead of dying;
    pointed at a working database it releases what is due."""
    world.seed([("A", "N1", 2)], km={"N1": 1})

    async def main():
        async with open_pool("postgresql://inventory:inventory@127.0.0.1:1/x", timeout=0.2) as dead:
            task = asyncio.create_task(run_sweeper(dead, interval_s=0.05, batch_size=10))
            await asyncio.sleep(1.0)
            alive_during_outage = not task.done()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async with open_pool(world.url) as pool:
            await hold_many(pool, world, {"A": 1}, 2)
            world.expire_all_held()
            task = asyncio.create_task(run_sweeper(pool, interval_s=0.05, batch_size=10))
            deadline = time.monotonic() + 5
            while world.statuses().get("HELD") and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return alive_during_outage

    assert asyncio.run(main()) is True
    # The failure is logged as a structured WARNING event (Phase 10 renamed the message, not the behaviour).
    failures = [r for r in caplog.records if getattr(r, "fields", {}).get("event") == "sweeper.failed"]
    assert failures and all(r.levelname == "WARNING" for r in failures)
    assert world.statuses() == {"EXPIRED": 2} and world.stock("A", "N1") == (2, 0, 0)


def test_reservations_survive_an_application_restart(world):
    """Holds live in Postgres, not in a replica: a new process (new pool) expires what the old one created."""
    world.seed([("A", "N1", 3)], km={"N1": 1})

    async def first_process():
        async with open_pool(world.url) as pool:
            await hold_many(pool, world, {"A": 1}, 3)

    async def second_process():
        async with open_pool(world.url) as pool:
            world.expire_all_held()
            return await sweep_expired(pool, 100)

    asyncio.run(first_process())
    assert world.stock("A", "N1") == (0, 3, 0)
    assert asyncio.run(second_process()) == 3
    assert world.stock("A", "N1") == (3, 0, 0)
