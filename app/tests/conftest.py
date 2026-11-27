"""Shared test configuration.

Defaults point at the ports the compose stack publishes on localhost, so integration tests also run from a
local virtualenv. Inside the ``tests`` container, compose overrides them with in-network service names.
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from hypothesis import settings

# psycopg's async driver cannot use Windows' default Proactor event loop (only relevant for local runs;
# the containers are Linux).
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# "ci" (used by the tests container, where /app is read-only): no on-disk example database.
# Locally the default profile keeps the database, so a failing example is replayed on the next run.
settings.register_profile("ci", database=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))


@pytest.fixture(scope="session")
def database_url() -> str:
    return os.environ.get("TEST_DATABASE_URL", "postgresql://inventory:inventory@127.0.0.1:55432/inventory")


@pytest.fixture(scope="session")
def payment_url() -> str:
    return os.environ.get("PAYMENT_URL", "http://127.0.0.1:8090")


@pytest.fixture(scope="session")
def payments_database_url() -> str:
    return os.environ.get("TEST_PAYMENTS_DATABASE_URL", "postgresql://inventory:inventory@127.0.0.1:55432/payments")


@pytest.fixture(scope="session")
def service_urls() -> dict[str, str]:
    return {
        "app1": os.environ.get("APP1_URL", "http://127.0.0.1:8001"),
        "app2": os.environ.get("APP2_URL", "http://127.0.0.1:8002"),
        "lb": os.environ.get("LB_URL", "http://127.0.0.1:8080"),
    }
