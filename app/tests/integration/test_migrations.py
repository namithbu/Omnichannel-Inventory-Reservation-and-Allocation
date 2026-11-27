"""Migrations and the schema's database-level invariants, each test on its own scratch database."""
from __future__ import annotations

import shutil
import threading
import uuid

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import make_conninfo

from inventory.migrate import MIGRATIONS_DIR, MigrationError, apply_migrations, available_migrations

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "nodes", "node_distances", "skus", "stock", "reservations", "reservation_lines", "orders",
    "order_events", "shipments", "shipment_lines", "idempotency_keys", "schema_migrations",
}


@pytest.fixture
def scratch_db(database_url):
    name = f"scratch_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(database_url, dbname=name)
    finally:
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def migrated_db(scratch_db):
    apply_migrations(scratch_db)
    with psycopg.connect(scratch_db, autocommit=True) as conn:
        conn.execute("INSERT INTO nodes VALUES ('W1', 'WAREHOUSE', 'Warehouse 1')")
        conn.execute("INSERT INTO skus VALUES ('A', 1000)")
        yield conn


# --- migration runner -------------------------------------------------------------------------------------

def test_fresh_database_gets_every_table(scratch_db):
    applied = apply_migrations(scratch_db)
    assert applied == [m.version for m in available_migrations()]
    with psycopg.connect(scratch_db) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert EXPECTED_TABLES <= tables


def test_second_run_is_a_no_op(scratch_db):
    apply_migrations(scratch_db)
    assert apply_migrations(scratch_db) == []


def test_concurrent_runs_apply_each_migration_exactly_once(scratch_db):
    results, failures = [], []

    def worker():
        try:
            results.append(apply_migrations(scratch_db))
        except Exception as exc:  # noqa: BLE001 - surface any failure to the assertion below
            failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert failures == []
    all_applied = [v for run in results for v in run]
    assert sorted(all_applied) == [m.version for m in available_migrations()]


def test_editing_an_applied_migration_is_refused(scratch_db, tmp_path):
    for path in MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(path, tmp_path / path.name)
    apply_migrations(scratch_db, tmp_path)

    first = sorted(tmp_path.glob("*.sql"))[0]
    first.write_text(first.read_text() + "\n-- edited after being applied\n")
    with pytest.raises(MigrationError, match="modified after it was applied"):
        apply_migrations(scratch_db, tmp_path)


# --- database-level invariants (DESIGN §5.3) -----------------------------------------------------------------

def insert_stock(conn, initial, available, reserved=0, sold=0, safety=0):
    conn.execute(
        "INSERT INTO stock (sku, node_id, initial, available, reserved, sold, safety_stock) "
        "VALUES ('A', 'W1', %s, %s, %s, %s, %s)", (initial, available, reserved, sold, safety))


def assert_violates(constraint, fn):
    with pytest.raises(errors.CheckViolation) as info:
        fn()
    assert info.value.diag.constraint_name == constraint


def test_valid_stock_row_is_accepted(migrated_db):
    insert_stock(migrated_db, initial=10, available=7, reserved=3, safety=2)


def test_conservation_is_enforced(migrated_db):
    assert_violates("stock_conservation", lambda: insert_stock(migrated_db, initial=10, available=10, reserved=1))


def test_update_breaking_conservation_is_rejected(migrated_db):
    insert_stock(migrated_db, initial=10, available=10)
    assert_violates("stock_conservation",
                    lambda: migrated_db.execute("UPDATE stock SET reserved = reserved + 1"))


def test_safety_stock_cannot_be_sold_online(migrated_db):
    insert_stock(migrated_db, initial=3, available=3, safety=2)
    # Moving 2 units to reserved would leave available = 1 < safety 2.
    assert_violates("stock_safety_floor", lambda: migrated_db.execute(
        "UPDATE stock SET available = available - 2, reserved = reserved + 2"))


def test_negative_reserved_is_rejected(migrated_db):
    insert_stock(migrated_db, initial=5, available=5)
    assert_violates("stock_nonnegative", lambda: migrated_db.execute(
        "UPDATE stock SET available = available + 1, reserved = reserved - 1"))


def test_one_order_per_reservation(migrated_db):
    res_id = migrated_db.execute(
        "INSERT INTO reservations (zone_id, status, expires_at) "
        "VALUES ('Z1', 'CHECKING_OUT', now() + interval '5 minutes') RETURNING reservation_id").fetchone()[0]
    insert_order = ("INSERT INTO orders (order_id, reservation_id, status, amount_minor, card_token, payment_ref)"
                    " VALUES (%s, %s, 'PAYMENT_PENDING', 1000, 'tok', %s)")
    first, second = uuid.uuid4(), uuid.uuid4()
    migrated_db.execute(insert_order, (first, res_id, str(first)))
    with pytest.raises(errors.UniqueViolation):
        migrated_db.execute(insert_order, (second, res_id, str(second)))


def test_finished_idempotency_key_must_store_a_response(migrated_db):
    assert_violates("idempotency_done_has_response", lambda: migrated_db.execute(
        "INSERT INTO idempotency_keys (endpoint, idem_key, request_hash, status, owner_token, locked_until) "
        "VALUES ('POST /reservations', 'k1', 'h', 'DONE', gen_random_uuid(), now())"))
