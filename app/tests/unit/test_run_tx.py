"""run_tx must retry deadlocks/serialization failures, give up after N attempts, and never retry other errors."""
import asyncio
from contextlib import asynccontextmanager

import pytest
from psycopg import errors

from inventory.db import run_tx


class FakeConn:
    @asynccontextmanager
    async def transaction(self):
        yield


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield FakeConn()


def run(fn, attempts=5):
    return asyncio.run(run_tx(FakePool(), fn, attempts=attempts, base_delay=0))


def failing_then_ok(exc_type, failures):
    calls = {"n": 0}

    async def fn(conn):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise exc_type("simulated")
        return "ok"

    return fn, calls


@pytest.mark.parametrize("exc_type", [errors.DeadlockDetected, errors.SerializationFailure])
def test_retryable_error_is_retried_until_success(exc_type):
    fn, calls = failing_then_ok(exc_type, failures=2)
    assert run(fn) == "ok"
    assert calls["n"] == 3


def test_gives_up_after_max_attempts():
    fn, calls = failing_then_ok(errors.DeadlockDetected, failures=99)
    with pytest.raises(errors.DeadlockDetected):
        run(fn, attempts=3)
    assert calls["n"] == 3


def test_other_errors_are_not_retried():
    fn, calls = failing_then_ok(errors.CheckViolation, failures=1)
    with pytest.raises(errors.CheckViolation):
        run(fn)
    assert calls["n"] == 1
