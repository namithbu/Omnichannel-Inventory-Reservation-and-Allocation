"""``GET /healthz``: is this replica able to serve traffic right now?

Ready means: the database answers through this replica's own pool, AND the schema is at least the version
this code was built for. Docker's healthcheck and nginx's routing both rely on it.

The payment provider is deliberately NOT checked. A provider outage is a handled business condition
(orders go to PAYMENT_UNKNOWN, DESIGN §4.3); taking both replicas out of the load balancer because of it
would turn a partial outage into a total one.
"""
from __future__ import annotations

import logging
import os

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from psycopg import errors
from psycopg_pool import PoolTimeout

from inventory.logs import event

log = logging.getLogger(__name__)

router = APIRouter()


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    state = request.app.state
    body = {"replica_id": state.settings.replica_id, "expected_schema": state.expected_schema}

    try:
        async with state.pool.connection(timeout=2.0) as conn:
            cur = await conn.execute(
                "SELECT current_database(), (SELECT max(version) FROM schema_migrations)")
            database, schema_version = await cur.fetchone()
    except errors.UndefinedTable:
        return _unavailable(body, db="ok", reason="schema_not_migrated")
    except (PoolTimeout, psycopg.OperationalError) as exc:
        event(log, "health.db_unreachable", "health check: database unreachable", logging.WARNING,
              error_class=type(exc).__name__)
        return _unavailable(body, db="unreachable", reason=type(exc).__name__)

    body.update(database=database, schema_version=schema_version, pool=pool_stats(state.pool))
    # Zero-padded versions compare correctly as strings. A newer schema is accepted (additive migrations).
    if schema_version is None or schema_version < state.expected_schema:
        return _unavailable(body, db="ok", reason="schema_behind_code")
    return JSONResponse(status_code=200, content={"status": "ok", "db": "ok", **body})


def pool_stats(pool) -> dict:
    """Connection-pool figures for THIS worker process (cumulative since start): how many connections exist,
    how many are idle, how many requests are queued right now, and the total time requests spent waiting."""
    s = pool.get_stats()
    return {
        "pid": os.getpid(),
        "size": s.get("pool_size", 0), "max": s.get("pool_max", 0), "idle": s.get("pool_available", 0),
        "waiting_now": s.get("requests_waiting", 0),
        "requests": s.get("requests_num", 0), "requests_queued": s.get("requests_queued", 0),
        "wait_ms_total": s.get("requests_wait_ms", 0), "timeouts": s.get("requests_errors", 0),
        "connections_lost": s.get("connections_lost", 0),
    }


def _unavailable(body: dict, *, db: str, reason: str) -> JSONResponse:
    return JSONResponse(status_code=503, content={"status": "unavailable", "db": db, "reason": reason, **body})
