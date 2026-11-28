"""Error contract: database failures are classified, logged with diagnostics, and never leak internals."""
import logging

import psycopg
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from psycopg import errors
from psycopg_pool import PoolTimeout

from inventory import errors as error_handlers


def make_client(exc: BaseException) -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def rid(request: Request, call_next):
        request.state.request_id = "rid-1"
        return await call_next(request)

    error_handlers.register(app)

    @app.get("/boom")
    async def boom():
        raise exc
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("exc, status, code, level", [
    (errors.CheckViolation("new row violates check constraint"), 500, "INTEGRITY_VIOLATION", "ERROR"),
    (errors.UniqueViolation("duplicate key"), 500, "INTEGRITY_VIOLATION", "ERROR"),
    (errors.DeadlockDetected("deadlock"), 503, "DATABASE_CONFLICT", "WARNING"),
    (errors.SerializationFailure("could not serialize"), 503, "DATABASE_CONFLICT", "WARNING"),
    (psycopg.OperationalError("connection refused"), 503, "DATABASE_UNAVAILABLE", "ERROR"),
    (PoolTimeout("no connection"), 503, "DATABASE_UNAVAILABLE", "ERROR"),
    (ValueError("unexpected bug"), 500, "INTERNAL_ERROR", "ERROR"),
])
def test_each_failure_class_maps_to_its_contract(exc, status, code, level, caplog):
    caplog.set_level(logging.INFO)
    r = make_client(exc).get("/boom")
    assert r.status_code == status
    assert r.json() == {"error": code, "request_id": "rid-1"}           # no message, no stack trace
    if status == 503:
        assert r.headers["Retry-After"] == "1"
    record = [x for x in caplog.records if x.name == "inventory.errors"][-1]
    assert record.levelname == level
    assert record.fields["request_id"] == "rid-1"


def test_integrity_violation_is_logged_with_database_diagnostics(caplog):
    make_client(errors.CheckViolation("violates check constraint")).get("/boom")
    record = [x for x in caplog.records if getattr(x, "fields", {}).get("event") == "db.integrity_violation"][-1]
    assert {"sqlstate", "constraint", "table", "error_class"} <= set(record.fields)
    assert record.fields["error_class"] == "CheckViolation"


def test_unexpected_error_keeps_the_traceback_in_the_log_only(caplog):
    r = make_client(RuntimeError("secret internal detail")).get("/boom")
    assert "secret internal detail" not in r.text
    assert any(rec.exc_info for rec in caplog.records if rec.name == "inventory.errors")
