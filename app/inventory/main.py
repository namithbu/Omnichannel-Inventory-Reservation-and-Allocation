"""Application factory. Run with: ``uvicorn --factory inventory.main:create_app``.

A factory (rather than a module-level ``app``) means importing this module has no side effects, so tests
can build an app with their own settings.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from inventory import checkout_api, health, read_api, reservations_api
from inventory.checkout import SagaContext
from inventory.config import Settings, configure_logging
from inventory.db import create_pool
from inventory.migrate import latest_version
from inventory.payments import PaymentClient
from inventory.saga_worker import run_saga_worker
from inventory.sweeper import run_sweeper

log = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level, settings.replica_id)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = create_pool(settings)
        # wait=False: the replica starts even if the database is briefly unavailable. /healthz reports 503
        # until it connects, so traffic is only routed here once the replica is actually usable.
        await pool.open(wait=False)
        app.state.pool = pool
        payments = PaymentClient(settings.payment_url, settings.payment_timeout_s)
        app.state.payments = payments
        # Every replica sweeps and recovers; SKIP LOCKED and leases keep them from colliding (DESIGN §7.6).
        background = [
            asyncio.create_task(run_sweeper(pool, interval_s=settings.sweep_interval_s,
                                            batch_size=settings.sweep_batch_size), name="expiry-sweeper"),
            asyncio.create_task(run_saga_worker(SagaContext(pool, settings, payments,
                                                            f"{settings.replica_id}/recovery")), name="saga-worker"),
        ]
        log.info("replica %s started (expected schema %s, pool %d-%d, reservation TTL %ds, payments at %s%s)",
                 settings.replica_id, app.state.expected_schema, settings.db_pool_min, settings.db_pool_max,
                 settings.reservation_ttl_s, settings.payment_url,
                 ", FAULT INJECTION ENABLED" if settings.fault_injection else "")
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            for task in background:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await payments.aclose()
            await pool.close()
            log.info("replica %s stopped", settings.replica_id)

    app = FastAPI(title="P1 inventory engine", lifespan=lifespan)
    app.state.settings = settings
    app.state.expected_schema = latest_version()

    @app.middleware("http")
    async def tag_replica(request: Request, call_next):
        # Every response says which replica produced it: this is how load balancing and the
        # "two replicas" race tests are verified.
        response = await call_next(request)
        response.headers["X-Replica-Id"] = settings.replica_id
        return response

    @app.exception_handler(PoolTimeout)
    @app.exception_handler(psycopg.OperationalError)
    async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
        log.error("database unavailable on %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=503, content={"error": "DATABASE_UNAVAILABLE"},
                            headers={"Retry-After": "1"})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # One error shape for every 4xx this API returns: {"error": CODE, ...}.
        return JSONResponse(status_code=422,
                            content={"error": "VALIDATION_ERROR", "detail": jsonable_encoder(exc.errors())})

    app.include_router(health.router)
    app.include_router(reservations_api.router)
    app.include_router(checkout_api.router)
    app.include_router(read_api.router)
    return app
