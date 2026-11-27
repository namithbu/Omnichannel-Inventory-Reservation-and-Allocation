"""Idempotency keys: one logical operation per (endpoint, key), on any replica (DESIGN §6.3, §7.3).

Lifecycle of a key
------------------
1. CLAIM    INSERT ... (IN_PROGRESS, owner_token, locked_until = now() + lease) ON CONFLICT DO NOTHING.
            Whoever inserts the row owns the key. The row is visible to every replica at once.
2. EXECUTE  The owner runs the operation.
3. FINISH   - Decisive outcome (success, out of stock, unknown SKU, ...): the response is stored and the key
              becomes DONE. For an outcome with a side effect, this happens IN THE SAME TRANSACTION as the
              effect (`complete_in_tx`), so "effect committed but response lost" cannot exist.
            - Transient outcome ("contended, retry", database error, crash): the owner deletes its claim
              (`release`), so a retry with the same key runs the operation again instead of replaying
              "please retry" forever. If the owner died before it could release, the lease expires instead.
4. OTHERS   A caller that finds the key already claimed:
              different request fingerprint      -> KeyReused (422)
              DONE                               -> the stored response, byte for byte
              IN_PROGRESS, lease still valid     -> wait (poll) up to `wait_s`, then StillInProgress (409)
              IN_PROGRESS, lease expired         -> take over with a compare-and-set on the owner token

Stale-owner protection: every write by an owner is guarded by `owner_token = <mine> AND status =
'IN_PROGRESS'`. An owner whose lease expired and was taken over matches 0 rows, raises LostOwnership, and
its transaction (including the business effect) rolls back. It then waits for the new owner's result.

Why a stale IN_PROGRESS key is safe to take over: for operations whose effect is a single transaction
(reservations), the effect and the DONE marker commit together, so IN_PROGRESS means nothing was committed.
Checkout (Phase 7) links an order to the key; keys with a linked order are never taken over (`order_id IS NULL`
guard) because the saga worker owns their completion.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

MAX_KEY_LENGTH = 255
POLL_INTERVAL_S = 0.05


class KeyReused(Exception):
    """The key was first used for a different request (different fingerprint)."""


class StillInProgress(Exception):
    """Another caller owns the key and has not finished within the wait budget."""


class LostOwnership(Exception):
    """This caller's claim was taken over after its lease expired; its writes must not count."""


@dataclass(frozen=True)
class Claim:
    endpoint: str
    key: str
    owner_token: uuid.UUID
    took_over: bool = False


@dataclass(frozen=True)
class StoredResponse:
    status_code: int
    body: str


def fingerprint(endpoint: str, canonical_request: object) -> str:
    """SHA-256 of the endpoint plus the request in canonical JSON (sorted keys, no whitespace).

    Callers pass the VALIDATED, normalised request (for reservations: zone and duplicate-merged lines sorted
    by SKU), so field order, line order and equivalent spellings of the same request hash identically.
    """
    canonical = json.dumps({"endpoint": endpoint, "request": canonical_request},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def begin(pool: AsyncConnectionPool, endpoint: str, key: str, request_hash: str, *,
                lease_s: int, wait_s: float) -> Claim | StoredResponse:
    """Return a Claim (the caller must execute and finish) or the StoredResponse of a finished request."""
    deadline = time.monotonic() + wait_s
    while True:
        token = uuid.uuid4()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO idempotency_keys (endpoint, idem_key, request_hash, status, owner_token, locked_until)
                VALUES (%s, %s, %s, 'IN_PROGRESS', %s, now() + make_interval(secs => %s))
                ON CONFLICT (endpoint, idem_key) DO NOTHING
                RETURNING owner_token
                """,
                (endpoint, key, request_hash, token, lease_s))
            if await cur.fetchone():
                return Claim(endpoint, key, token)

            cur = await conn.execute(
                """
                SELECT request_hash, status, response_code, response_body, owner_token, order_id,
                       locked_until < now() AS lease_expired
                  FROM idempotency_keys WHERE endpoint = %s AND idem_key = %s
                """,
                (endpoint, key))
            row = await cur.fetchone()

            if row is not None:
                stored_hash, status, code, body, owner, order_id, lease_expired = row
                if stored_hash != request_hash:
                    raise KeyReused(key)
                if status == "DONE":
                    return StoredResponse(code, body)
                if lease_expired and order_id is None:
                    # Take over a stale claim. Comparing the observed owner token means that of several
                    # callers seeing the same stale claim, exactly one wins.
                    cur = await conn.execute(
                        """
                        UPDATE idempotency_keys
                           SET owner_token = %s, locked_until = now() + make_interval(secs => %s)
                         WHERE endpoint = %s AND idem_key = %s AND owner_token = %s
                           AND status = 'IN_PROGRESS' AND locked_until < now()
                        RETURNING owner_token
                        """,
                        (token, lease_s, endpoint, key, owner))
                    if await cur.fetchone():
                        return Claim(endpoint, key, token, took_over=True)
            # row is None: the owner released its claim between our INSERT and SELECT -> try to claim again.

        if time.monotonic() >= deadline:
            raise StillInProgress(key)
        await asyncio.sleep(POLL_INTERVAL_S)


async def complete_in_tx(conn: AsyncConnection, claim: Claim, status_code: int, body: str) -> None:
    """Store the response as part of the caller's open transaction (atomic with the business effect)."""
    cur = await conn.execute(
        """
        UPDATE idempotency_keys
           SET status = 'DONE', response_code = %s, response_body = %s
         WHERE endpoint = %s AND idem_key = %s AND owner_token = %s AND status = 'IN_PROGRESS'
        """,
        (status_code, body, claim.endpoint, claim.key, claim.owner_token))
    if cur.rowcount != 1:
        raise LostOwnership(claim.key)


async def link_order(conn: AsyncConnection, claim: Claim, order_id: uuid.UUID) -> None:
    """Link the key to the order it started, in the order's creating transaction. From then on the key can
    never be taken over: the order's saga (handler or recovery worker) owns its completion."""
    cur = await conn.execute(
        """
        UPDATE idempotency_keys SET order_id = %s
         WHERE endpoint = %s AND idem_key = %s AND owner_token = %s AND status = 'IN_PROGRESS'
        """,
        (order_id, claim.endpoint, claim.key, claim.owner_token))
    if cur.rowcount != 1:
        raise LostOwnership(claim.key)


async def complete_for_order(conn: AsyncConnection, order_id: uuid.UUID, status_code: int, body: str) -> bool:
    """Used by the recovery worker, which finishes orders whose request handler died. Stores the final
    response only if no response was ever stored (the first answer a client received stays permanent)."""
    cur = await conn.execute(
        """
        UPDATE idempotency_keys SET status = 'DONE', response_code = %s, response_body = %s
         WHERE order_id = %s AND status = 'IN_PROGRESS'
        """,
        (status_code, body, order_id))
    return cur.rowcount == 1


async def complete(pool: AsyncConnectionPool, claim: Claim, status_code: int, body: str) -> None:
    """Store the response of an outcome that had no side effect (its own single-statement transaction)."""
    async with pool.connection() as conn:
        await complete_in_tx(conn, claim, status_code, body)


async def release(pool: AsyncConnectionPool, claim: Claim) -> None:
    """Give up an unfinished claim so that a retry with the same key executes afresh."""
    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM idempotency_keys WHERE endpoint = %s AND idem_key = %s "
            "AND owner_token = %s AND status = 'IN_PROGRESS'",
            (claim.endpoint, claim.key, claim.owner_token))
