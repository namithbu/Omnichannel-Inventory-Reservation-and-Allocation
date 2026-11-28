"""Structured logs: JSON shape, request id, and 'only committed transitions are logged'."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager

import pytest
from psycopg import errors

from inventory.db import run_tx
from inventory.logs import JsonFormatter, event, request_id_var, tx_event

log = logging.getLogger("test.logs")


def render(record: logging.LogRecord) -> dict:
    return json.loads(JsonFormatter("app9").format(record))


def test_json_line_has_replica_pid_event_fields_and_request_id(caplog):
    caplog.set_level(logging.INFO)
    token = request_id_var.set("rid-123")
    try:
        event(log, "order.transition", "order PAID -> CONFIRMED", order_id="o-1", **{"from": "PAID", "to": "CONFIRMED"})
    finally:
        request_id_var.reset(token)
    line = render(caplog.records[-1])
    assert line["replica"] == "app9" and isinstance(line["pid"], int) and line["level"] == "INFO"
    assert (line["event"], line["order_id"], line["from"], line["to"]) == ("order.transition", "o-1", "PAID", "CONFIRMED")
    assert line["msg"] == "order PAID -> CONFIRMED"


def test_exception_is_rendered_as_a_single_json_field(caplog):
    try:
        raise ValueError("boom")
    except ValueError:
        log.error("failed", exc_info=True)
    line = render(caplog.records[-1])
    assert "ValueError: boom" in line["exc"]


class FakeConn:
    @asynccontextmanager
    async def transaction(self):
        yield


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield FakeConn()


def events_named(caplog, name):
    return [r for r in caplog.records if getattr(r, "fields", {}).get("event") == name]


def test_transition_events_are_written_only_after_commit(caplog):
    caplog.set_level(logging.INFO)

    async def step(conn):
        tx_event(log, "t.done", "step committed", n=1)
        assert events_named(caplog, "t.done") == []        # buffered while the transaction is open
        return "ok"
    assert asyncio.run(run_tx(FakePool(), step)) == "ok"
    assert len(events_named(caplog, "t.done")) == 1


def test_events_from_a_rolled_back_attempt_are_discarded(caplog):
    caplog.set_level(logging.INFO)
    calls = {"n": 0}

    async def flaky(conn):
        calls["n"] += 1
        tx_event(log, "t.attempt", "attempt", n=calls["n"])
        if calls["n"] == 1:
            raise errors.DeadlockDetected("simulated")    # attempt 1 rolls back; run_tx retries
        return "ok"
    asyncio.run(run_tx(FakePool(), flaky, base_delay=0))
    assert [r.fields["n"] for r in events_named(caplog, "t.attempt")] == [2]   # only the committed attempt


def test_failed_transaction_logs_nothing(caplog):
    caplog.set_level(logging.INFO)

    async def fails(conn):
        tx_event(log, "t.never", "never")
        raise errors.CheckViolation("rejected")
    with pytest.raises(errors.CheckViolation):
        asyncio.run(run_tx(FakePool(), fails))
    assert events_named(caplog, "t.never") == []
