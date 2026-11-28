"""One error contract for every endpoint: `{"error": CODE, ...}` plus the request id, never a stack trace.

  422 VALIDATION_ERROR      malformed request (client error)
  503 DATABASE_UNAVAILABLE  connection failure / pool timeout: retry with the same Idempotency-Key
  503 DATABASE_CONFLICT     deadlock or serialization failure that survived run_tx's retries: retry
  500 INTEGRITY_VIOLATION   a database constraint rejected a write. Never a client mistake: constraints are
                            the last line of defence behind the application's own checks, so reaching one
                            means a bug or corrupted data. Logged at ERROR with SQLSTATE, constraint, table.
  500 INTERNAL_ERROR        anything else unexpected; full traceback in the log only

The failing transaction has already been rolled back by `run_tx` / the pool before a handler runs, so the
connection goes back to the pool clean.
"""
from __future__ import annotations

import logging

import psycopg
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import errors
from psycopg_pool import PoolTimeout

from inventory.logs import event

log = logging.getLogger("inventory.errors")


def _rid(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _reply(request: Request, status: int, code: str, headers: dict | None = None, **extra) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, **extra, "request_id": _rid(request)},
                        headers=headers)


def describe_db_error(exc: psycopg.Error) -> dict:
    diag = exc.diag
    return {"sqlstate": exc.sqlstate, "error_class": type(exc).__name__, "constraint": diag.constraint_name,
            "table": diag.table_name, "detail": diag.message_primary}


def log_worker_failure(logger: logging.Logger, component: str, exc: BaseException, retry_in_s: float,
                       **fields) -> None:
    """Background loops never die, but their failures must be visible and classified: an integrity violation
    is a defect (ERROR, with constraint details); an outage or conflict is transient (WARNING)."""
    if isinstance(exc, psycopg.IntegrityError):
        event(logger, f"{component}.integrity_violation", f"{component}: database constraint rejected a write",
              logging.ERROR, retry_in_s=retry_in_s, **describe_db_error(exc), **fields)
    else:
        event(logger, f"{component}.failed", f"{component} failed ({type(exc).__name__}); retrying in {retry_in_s:.1f}s",
              logging.WARNING, error_class=type(exc).__name__, error=str(exc)[:300], retry_in_s=retry_in_s, **fields)


def register(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _reply(request, 422, "VALIDATION_ERROR", detail=jsonable_encoder(exc.errors()))

    @app.exception_handler(PoolTimeout)
    @app.exception_handler(psycopg.OperationalError)
    async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
        event(log, "db.unavailable", f"database unavailable on {request.method} {request.url.path}",
              logging.ERROR, error_class=type(exc).__name__, path=request.url.path, request_id=_rid(request))
        return _reply(request, 503, "DATABASE_UNAVAILABLE", headers={"Retry-After": "1"})

    @app.exception_handler(errors.DeadlockDetected)
    @app.exception_handler(errors.SerializationFailure)
    async def database_conflict(request: Request, exc: psycopg.Error) -> JSONResponse:
        event(log, "db.conflict", "transaction conflict persisted after retries", logging.WARNING,
              path=request.url.path, request_id=_rid(request), **describe_db_error(exc))
        return _reply(request, 503, "DATABASE_CONFLICT", headers={"Retry-After": "1"})

    @app.exception_handler(psycopg.IntegrityError)
    async def integrity_violation(request: Request, exc: psycopg.IntegrityError) -> JSONResponse:
        event(log, "db.integrity_violation", "database constraint rejected a write (application or data defect)",
              logging.ERROR, path=request.url.path, request_id=_rid(request), **describe_db_error(exc))
        return _reply(request, 500, "INTEGRITY_VIOLATION")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error on %s %s", request.method, request.url.path, exc_info=exc,
                  extra={"fields": {"event": "app.unhandled_error", "error_class": type(exc).__name__,
                                    "path": request.url.path, "request_id": _rid(request)}})
        return _reply(request, 500, "INTERNAL_ERROR")
