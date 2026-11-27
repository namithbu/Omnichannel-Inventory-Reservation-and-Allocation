"""The running stack: both replicas healthy, on the same database, and both reachable through nginx."""
from __future__ import annotations

import httpx
import psycopg
import pytest

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("replica", ["app1", "app2"])
def test_each_replica_is_healthy_and_identifies_itself(service_urls, replica):
    response = httpx.get(f"{service_urls[replica]}/healthz", timeout=5)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok" and body["db"] == "ok"
    assert body["replica_id"] == replica
    assert response.headers["X-Replica-Id"] == replica
    assert body["schema_version"] >= body["expected_schema"]


def test_both_replicas_use_the_same_database_and_schema(service_urls):
    bodies = [httpx.get(f"{service_urls[r]}/healthz", timeout=5).json() for r in ("app1", "app2")]
    assert bodies[0]["database"] == bodies[1]["database"]
    assert bodies[0]["schema_version"] == bodies[1]["schema_version"]


def test_load_balancer_reaches_both_replicas(service_urls):
    seen = set()
    with httpx.Client(base_url=service_urls["lb"], timeout=5) as client:
        for _ in range(20):
            response = client.get("/healthz")
            assert response.status_code == 200
            seen.add(response.headers["X-Replica-Id"])
    assert seen == {"app1", "app2"}


def test_both_replicas_hold_connections_to_the_database(database_url):
    with psycopg.connect(database_url) as conn:
        names = {r[0] for r in conn.execute(
            "SELECT DISTINCT application_name FROM pg_stat_activity WHERE datname = current_database()")}
    assert {"app1", "app2"} <= names
