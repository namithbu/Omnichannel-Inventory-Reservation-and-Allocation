"""Runtime configuration, read once from environment variables and validated at startup.

A misconfigured replica fails fast with a clear message instead of failing later on the first request.
Business settings are added by the phases that use them (Phase 4: reservations, sweeper, allocator limits).
"""
from __future__ import annotations

import os
import secrets
import socket
from collections.abc import Mapping
from dataclasses import dataclass

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class ConfigError(ValueError):
    """Raised when an environment variable is missing or invalid."""


def _int(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = env.get(name, "")
    if raw == "":
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _float(env: Mapping[str, str], name: str, default: float, minimum: float) -> float:
    raw = env.get(name, "")
    if raw == "":
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _choice(env: Mapping[str, str], name: str, allowed: tuple[str, ...], default: str) -> str:
    value = (env.get(name) or default).lower()
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {allowed}, got {value!r}")
    return value


@dataclass(frozen=True)
class Settings:
    replica_id: str
    database_url: str
    db_pool_min: int
    db_pool_max: int
    db_statement_timeout_ms: int
    log_level: str
    # Reservations (DESIGN §4.2, §7.2, §7.5, §10)
    reservation_ttl_s: int = 300
    reserve_max_attempts: int = 5
    sweep_interval_s: float = 1.0
    sweep_batch_size: int = 100
    alloc_max_shipments: int = 4
    alloc_budget: int = 100_000
    # Idempotency (DESIGN §7.3)
    idempotency_lease_s: int = 30
    idempotency_wait_s: float = 10.0
    # Checkout saga (DESIGN §4.2, §6.2, H2, H4)
    payment_url: str = "http://payment-mock:8000"
    payment_timeout_s: float = 2.0
    saga_lease_s: int = 10
    unknown_deadline_s: int = 60
    saga_interval_s: float = 1.0
    saga_batch_size: int = 20
    fault_injection: bool = False      # test-only: honours the X-Fault header (never enabled in compose)
    # Operations (Phase 10)
    log_format: str = "json"           # json | text
    db_pool_timeout_s: float = 5.0     # max wait for a pooled connection before 503 DATABASE_UNAVAILABLE
    db_connect_timeout_s: int = 5

    def validate(self) -> Settings:
        """Cross-field rules: combinations that would quietly break the saga or idempotency guarantees."""
        if self.saga_lease_s <= self.payment_timeout_s:
            raise ConfigError(f"SAGA_LEASE_SECONDS ({self.saga_lease_s}) must exceed PAYMENT_TIMEOUT_SECONDS "
                              f"({self.payment_timeout_s}): otherwise recovery takes over a live checkout mid-charge")
        if self.idempotency_lease_s <= self.payment_timeout_s:
            raise ConfigError(f"IDEMPOTENCY_LEASE_SECONDS ({self.idempotency_lease_s}) must exceed "
                              f"PAYMENT_TIMEOUT_SECONDS ({self.payment_timeout_s})")
        # (No TTL-vs-payment-timeout rule: checkout moves a reservation to CHECKING_OUT before it charges, so
        #  the hold's TTL never runs during a payment call.)
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        database_url = env.get("DATABASE_URL", "")
        if not database_url:
            raise ConfigError("DATABASE_URL is required")

        pool_min = _int(env, "DB_POOL_MIN", default=2, minimum=1)
        pool_max = _int(env, "DB_POOL_MAX", default=20, minimum=1)
        if pool_max < pool_min:
            raise ConfigError(f"DB_POOL_MAX ({pool_max}) must be >= DB_POOL_MIN ({pool_min})")

        log_level = env.get("LOG_LEVEL", "INFO").upper()
        if log_level not in LOG_LEVELS:
            raise ConfigError(f"LOG_LEVEL must be one of {LOG_LEVELS}, got {log_level!r}")

        return cls(
            replica_id=env.get("REPLICA_ID") or socket.gethostname(),
            database_url=database_url,
            db_pool_min=pool_min,
            db_pool_max=pool_max,
            db_statement_timeout_ms=_int(env, "DB_STATEMENT_TIMEOUT_MS", default=10_000, minimum=100),
            log_level=log_level,
            reservation_ttl_s=_int(env, "RESERVATION_TTL_SECONDS", default=300, minimum=1),
            reserve_max_attempts=_int(env, "RESERVE_MAX_ATTEMPTS", default=5, minimum=1),
            sweep_interval_s=_float(env, "SWEEP_INTERVAL_SECONDS", default=1.0, minimum=0.05),
            sweep_batch_size=_int(env, "SWEEP_BATCH_SIZE", default=100, minimum=1),
            alloc_max_shipments=_int(env, "ALLOC_MAX_SHIPMENTS", default=4, minimum=1),
            alloc_budget=_int(env, "ALLOC_BUDGET", default=100_000, minimum=1),
            idempotency_lease_s=_int(env, "IDEMPOTENCY_LEASE_SECONDS", default=30, minimum=1),
            idempotency_wait_s=_float(env, "IDEMPOTENCY_WAIT_SECONDS", default=10.0, minimum=0.0),
            payment_url=env.get("PAYMENT_URL") or "http://payment-mock:8000",
            payment_timeout_s=_float(env, "PAYMENT_TIMEOUT_SECONDS", default=2.0, minimum=0.1),
            saga_lease_s=_int(env, "SAGA_LEASE_SECONDS", default=10, minimum=1),
            unknown_deadline_s=_int(env, "UNKNOWN_DEADLINE_SECONDS", default=60, minimum=0),
            saga_interval_s=_float(env, "SAGA_INTERVAL_SECONDS", default=1.0, minimum=0.05),
            saga_batch_size=_int(env, "SAGA_BATCH_SIZE", default=20, minimum=1),
            fault_injection=env.get("FAULT_INJECTION", "").lower() in ("1", "true", "yes"),
            log_format=_choice(env, "LOG_FORMAT", ("json", "text"), "json"),
            db_pool_timeout_s=_float(env, "DB_POOL_TIMEOUT_SECONDS", default=5.0, minimum=0.1),
            db_connect_timeout_s=_int(env, "DB_CONNECT_TIMEOUT_SECONDS", default=5, minimum=1),
        ).validate()


_INCARNATIONS: dict[int, str] = {}


def process_actor(replica_id: str, component: str) -> str:
    """Identity of one worker process for leases and order history, e.g. "app1:7-3fa9c1/recovery".

    A replica may run several uvicorn worker processes (WEB_CONCURRENCY). Leases are owned per process, so
    one process never backs off or releases a lease that a sibling process in the same container holds.
    The pid alone is not enough: a restarted container reuses the same pids, so the random per-process
    incarnation keeps a new process from sharing a lease-owner name with the dead one it replaces."""
    pid = os.getpid()
    incarnation = _INCARNATIONS.setdefault(pid, secrets.token_hex(3))   # keyed by pid: a fork gets its own
    return f"{replica_id}:{pid}-{incarnation}/{component}"
