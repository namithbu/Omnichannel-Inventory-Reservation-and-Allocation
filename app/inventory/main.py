"""Application factory. Run with: ``uvicorn --factory inventory.main:create_app``.

A factory (rather than a module-level ``app``) means importing this module has no side effects, so tests
can build an app with their own settings.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from inventory import checkout_api, errors, health, read_api, reservations_api
from inventory.checkout import SagaContext
from inventory.config import Settings, process_actor
from inventory.db import create_pool
from inventory.logs import configure_logging, event, request_id_var
from inventory.migrate import latest_version
from inventory.payments import PaymentClient
from inventory.saga_worker import release_own_leases, run_saga_worker
from inventory.sweeper import run_sweeper

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.replica_id, settings.log_format)
    actors = (process_actor(settings.replica_id, "checkout"), process_actor(settings.replica_id, "recovery"))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = create_pool(settings)
        # wait=False: the replica starts even if the database is briefly unavailable. /healthz reports 503
        # until it connects, so traffic is only routed here once the replica is actually usable.
        await pool.open(wait=False)
        app.state.pool = pool
        payments = PaymentClient(settings.payment_url, settings.payment_timeout_s)
        app.state.payments = payments
        # Every process sweeps and recovers; SKIP LOCKED and leases keep them from colliding (DESIGN §7.6).
        background = [
            asyncio.create_task(run_sweeper(pool, interval_s=settings.sweep_interval_s,
                                            batch_size=settings.sweep_batch_size), name="expiry-sweeper"),
            asyncio.create_task(run_saga_worker(SagaContext(pool, settings, payments, actors[1])), name="saga-worker"),
        ]
        event(log, "app.started", f"replica {settings.replica_id} worker started",
              schema=app.state.expected_schema, pool_min=settings.db_pool_min, pool_max=settings.db_pool_max,
              reservation_ttl_s=settings.reservation_ttl_s, payment_url=settings.payment_url,
              payment_timeout_s=settings.payment_timeout_s, saga_lease_s=settings.saga_lease_s,
              unknown_deadline_s=settings.unknown_deadline_s)
        if settings.fault_injection:
            event(log, "app.fault_injection_enabled", "FAULT INJECTION ENABLED: X-Fault can SIGKILL this process "
                  "(test-only setting)", logging.WARNING)
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            for task in background:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # Hand our in-flight orders to the other replica now instead of after the lease runs out. Safe: every
            # saga step re-checks the order status, so a resumed order can never apply a step twice.
            with contextlib.suppress(Exception):
                released = await release_own_leases(pool, actors)
                event(log, "app.leases_released", f"released {released} order lease(s) on shutdown", released=released)
            await payments.aclose()
            await pool.close()
            event(log, "app.stopped", f"replica {settings.replica_id} worker stopped")

    app = FastAPI(title="P1 inventory engine", lifespan=lifespan)
    app.state.settings = settings
    app.state.expected_schema = latest_version()

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        # nginx sends its $request_id as X-Request-Id; keep it so one request can be followed from nginx's
        # access log into the application log. Direct calls (tests) get a fresh id.
        rid = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        request.state.request_id = rid
        token = request_id_var.set(rid)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-Id"] = rid
        # Every response says which replica produced it (load-balancing and cross-replica tests rely on it).
        response.headers["X-Replica-Id"] = settings.replica_id
        return response

    errors.register(app)
    app.include_router(health.router)
    app.include_router(reservations_api.router)
    app.include_router(checkout_api.router)
    app.include_router(read_api.router)
    return app
