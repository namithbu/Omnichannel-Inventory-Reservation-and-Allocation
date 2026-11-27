"""Mock payment provider (harness, not application code). Contract: docs/DESIGN.md assumption A16.

  POST /charges              {payment_ref, amount_minor, card_token}  charge, deduplicated by payment_ref
  GET  /charges/{ref}        the persisted record, or 404 {"status": "NOT_FOUND"}
  POST /charges/{ref}/void   refund a captured charge, or tombstone an unseen ref (idempotent)
  GET  /charges              ledger (optionally ?ref_prefix=...), for the invariant checker
  GET  /healthz

State model (one row per payment_ref, persisted in the `payments` database):

      (no row) --charge: approve--> CHARGED --void--> VOIDED (captured, refunded)
      (no row) --charge: decline--> DECLINED            (void: no-op, nothing to reverse)
      (no row) --void-------------> VOIDED  (tombstone: never captured; every later charge is refused)
      VOIDED   --charge-----------> VOIDED  (refused: no money moves)

Guarantees:
  - At most one charge per payment_ref, ever: the first INSERT wins; duplicates (sequential or concurrent)
    get the stored record. A different amount/card for an existing ref is a 409 conflict, never a 2nd charge.
  - The outcome is COMMITTED BEFORE any response delay, so a lost or late response never means "not recorded".
  - Void is one atomic upsert, so charge/void races always end with no money held: either the void refunds
    the charge, or the tombstone makes the charge a no-op.
  - Status queries read the persisted row; they never infer anything from earlier HTTP responses.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from outcomes import Outcome, decide

log = logging.getLogger("payment-mock")

DATABASE_URL = os.environ.get("PAYMENT_DATABASE_URL", "postgresql://inventory:inventory@postgres:5432/payments")
DECLINE_RATE = float(os.environ.get("PAYMENT_DECLINE_RATE", "0.15"))
TIMEOUT_RATE = float(os.environ.get("PAYMENT_TIMEOUT_RATE", "0.05"))
TIMEOUT_DELAY_S = float(os.environ.get("PAYMENT_TIMEOUT_DELAY_SECONDS", "5"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    payment_ref  text        PRIMARY KEY,
    status       text        NOT NULL CONSTRAINT payments_status_valid
                             CHECK (status IN ('CHARGED', 'DECLINED', 'VOIDED')),
    amount_minor bigint      CONSTRAINT payments_amount_positive CHECK (amount_minor > 0),
    card_token   text,
    captured     boolean     NOT NULL DEFAULT false,   -- money was taken at some point
    refunded     boolean     NOT NULL DEFAULT false,   -- money was given back by a void
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    -- Only coherent money states can exist:
    CONSTRAINT payments_charged_is_held   CHECK (status <> 'CHARGED'  OR (captured AND NOT refunded)),
    CONSTRAINT payments_declined_no_money CHECK (status <> 'DECLINED' OR NOT captured),
    CONSTRAINT payments_voided_settled    CHECK (status <> 'VOIDED'   OR captured = refunded),
    -- A tombstone (voided before any charge) carries no amount; every real charge does.
    CONSTRAINT payments_amount_iff_charge CHECK ((amount_minor IS NULL) = (status = 'VOIDED' AND NOT captured))
)
"""

COLUMNS = "payment_ref, status, amount_minor, captured, refunded, created_at, updated_at"


class ChargeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_ref: str = Field(min_length=1, max_length=128)
    amount_minor: StrictInt = Field(gt=0, le=1_000_000_000)
    card_token: str = Field(min_length=1, max_length=64)


def record(row: dict, **extra) -> dict:
    return jsonable_encoder({**row, **extra})


# ---------------------------------------------------------------------------------------------------------
# Startup: own database, created on first start, kept in the Postgres volume across restarts
# ---------------------------------------------------------------------------------------------------------

def ensure_database(url: str, timeout_s: float = 60) -> None:
    dbname = conninfo_to_dict(url)["dbname"]
    admin = make_conninfo(url, dbname="postgres")
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with psycopg.connect(admin, autocommit=True, connect_timeout=3) as conn:
                if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone():
                    try:
                        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
                    except psycopg.errors.DuplicateDatabase:
                        pass
            with psycopg.connect(url, autocommit=True, connect_timeout=3) as conn:
                conn.execute(SCHEMA)
            return
        except psycopg.OperationalError as exc:
            if time.monotonic() > deadline:
                raise
            log.info("waiting for database (%s)", exc)
            time.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [payment-mock] %(message)s")
    await asyncio.to_thread(ensure_database, DATABASE_URL)
    pool = AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=20, open=False, timeout=5.0,
                               kwargs={"autocommit": True, "row_factory": dict_row, "application_name": "payment-mock"},
                               check=AsyncConnectionPool.check_connection)
    await pool.open(wait=False)
    app.state.pool = pool
    log.info("ready (decline %.0f%%, timeout %.0f%%, timeout delay %.1fs)",
             DECLINE_RATE * 100, TIMEOUT_RATE * 100, TIMEOUT_DELAY_S)
    try:
        yield
    finally:
        await pool.close()


app = FastAPI(title="Payment provider mock", lifespan=lifespan)


@app.exception_handler(PoolTimeout)
@app.exception_handler(psycopg.OperationalError)
async def store_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Nothing was committed by the failing statement; for a charge the caller must treat this as "unknown"
    # and query, exactly like a timeout.
    log.warning("payment store unavailable on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=503, content={"error": "PAYMENT_STORE_UNAVAILABLE"}, headers={"Retry-After": "1"})


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": "VALIDATION_ERROR", "detail": jsonable_encoder(exc.errors())})


# ---------------------------------------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------------------------------------

@app.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    try:
        async with request.app.state.pool.connection(timeout=2.0) as conn:
            await conn.execute("SELECT 1 FROM payments LIMIT 1")
    except (PoolTimeout, psycopg.Error) as exc:
        return JSONResponse(status_code=503, content={"status": "unavailable", "reason": type(exc).__name__})
    return JSONResponse(content={"status": "ok", "service": "payment-mock"})


@app.post("/charges")
async def charge(body: ChargeIn, request: Request) -> JSONResponse:
    outcome = decide(body.payment_ref, body.card_token, decline_rate=DECLINE_RATE, timeout_rate=TIMEOUT_RATE)

    status = "DECLINED" if outcome is Outcome.DECLINE else "CHARGED"
    created = None
    async with request.app.state.pool.connection() as conn:
        if outcome is not Outcome.TIMEOUT_NOT_CHARGED:
            cur = await conn.execute(
                f"""
                INSERT INTO payments (payment_ref, status, amount_minor, card_token, captured)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (payment_ref) DO NOTHING
                RETURNING {COLUMNS}, card_token
                """,
                (body.payment_ref, status, body.amount_minor, body.card_token, status == "CHARGED"))
            created = await cur.fetchone()
        if created is None:
            cur = await conn.execute(f"SELECT {COLUMNS}, card_token FROM payments WHERE payment_ref = %s",
                                     (body.payment_ref,))
            existing = await cur.fetchone()

    if created is None and existing is None:
        # TIMEOUT_NOT_CHARGED for a ref with no record: the request is "lost before processing". Nothing is
        # recorded; the caller only gets a late error. A query shows NOT_FOUND; a void then tombstones the ref.
        log.info("charge %s: simulated loss before processing (nothing recorded)", body.payment_ref)
        await asyncio.sleep(TIMEOUT_DELAY_S)
        return JSONResponse(status_code=504, content={"error": "GATEWAY_TIMEOUT", "payment_ref": body.payment_ref})

    if created is None:
        token = existing.pop("card_token")
        if existing["amount_minor"] is not None and (existing["amount_minor"], token) != (body.amount_minor, body.card_token):
            return JSONResponse(status_code=409, content={
                "error": "PAYMENT_REF_CONFLICT", "detail": "payment_ref already used with a different amount or card",
                **record(existing)})
        # Duplicate (or charge after a void tombstone): the stored outcome, no new money movement.
        return JSONResponse(content=record(existing, replayed=True))

    created.pop("card_token")
    log.info("charge %s: %s (%s)", body.payment_ref, created["status"], outcome.value)
    if outcome is Outcome.TIMEOUT_CHARGED:
        await asyncio.sleep(TIMEOUT_DELAY_S)   # recorded and committed above; only the response is late
    return JSONResponse(content=record(created, replayed=False))


@app.get("/charges/{payment_ref}")
async def get_charge(payment_ref: str, request: Request) -> JSONResponse:
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(f"SELECT {COLUMNS} FROM payments WHERE payment_ref = %s", (payment_ref,))
        row = await cur.fetchone()
    if row is None:
        return JSONResponse(status_code=404, content={"payment_ref": payment_ref, "status": "NOT_FOUND"})
    return JSONResponse(content=record(row))


@app.post("/charges/{payment_ref}/void")
async def void(payment_ref: str, request: Request) -> JSONResponse:
    if not 1 <= len(payment_ref) <= 128:
        return JSONResponse(status_code=422, content={"error": "VALIDATION_ERROR", "detail": "payment_ref length"})
    async with request.app.state.pool.connection() as conn:
        # One atomic statement covers every case, so a concurrent charge can never slip in between:
        #   no row   -> tombstone (VOIDED, never captured): every later charge for this ref is refused
        #   CHARGED  -> VOIDED, refunded
        #   DECLINED -> unchanged (nothing to reverse);  VOIDED -> unchanged (idempotent)
        cur = await conn.execute(
            f"""
            INSERT INTO payments (payment_ref, status) VALUES (%s, 'VOIDED')
            ON CONFLICT (payment_ref) DO UPDATE
               SET status     = CASE WHEN payments.status = 'CHARGED' THEN 'VOIDED' ELSE payments.status END,
                   refunded   = payments.refunded OR payments.status = 'CHARGED',
                   updated_at = CASE WHEN payments.status = 'CHARGED' THEN now() ELSE payments.updated_at END
            RETURNING {COLUMNS}
            """,
            (payment_ref,))
        row = await cur.fetchone()
    log.info("void %s: now %s (captured=%s refunded=%s)", payment_ref, row["status"], row["captured"], row["refunded"])
    return JSONResponse(content=record(row))


@app.get("/charges")
async def ledger(request: Request, ref_prefix: str = "") -> JSONResponse:
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            f"SELECT {COLUMNS} FROM payments WHERE payment_ref LIKE %s ORDER BY payment_ref",
            (ref_prefix.replace("%", r"\%").replace("_", r"\_") + "%",))
        rows = await cur.fetchall()
    held = sum(r["amount_minor"] for r in rows if r["status"] == "CHARGED")
    return JSONResponse(content={"count": len(rows), "held_minor": held, "payments": record({"rows": rows})["rows"]})
