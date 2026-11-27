import pytest

from inventory.config import ConfigError, Settings

BASE = {"DATABASE_URL": "postgresql://u:p@db/x", "REPLICA_ID": "app1"}


def test_defaults_are_applied():
    s = Settings.from_env(BASE)
    assert (s.replica_id, s.db_pool_min, s.db_pool_max, s.log_level) == ("app1", 2, 20, "INFO")


def test_database_url_is_required():
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        Settings.from_env({"REPLICA_ID": "app1"})


def test_non_integer_is_rejected_with_variable_name():
    with pytest.raises(ConfigError, match="DB_POOL_MAX"):
        Settings.from_env({**BASE, "DB_POOL_MAX": "twenty"})


def test_pool_max_below_min_is_rejected():
    with pytest.raises(ConfigError, match="DB_POOL_MAX"):
        Settings.from_env({**BASE, "DB_POOL_MIN": "10", "DB_POOL_MAX": "5"})


def test_invalid_log_level_is_rejected():
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        Settings.from_env({**BASE, "LOG_LEVEL": "LOUD"})


def test_reservation_settings_default_to_design_values():
    s = Settings.from_env(BASE)
    assert (s.reservation_ttl_s, s.reserve_max_attempts, s.sweep_interval_s, s.sweep_batch_size) == (300, 5, 1.0, 100)
    assert (s.alloc_max_shipments, s.alloc_budget) == (4, 100_000)


def test_reservation_settings_are_read_and_validated():
    s = Settings.from_env({**BASE, "RESERVATION_TTL_SECONDS": "2", "SWEEP_INTERVAL_SECONDS": "0.25"})
    assert (s.reservation_ttl_s, s.sweep_interval_s) == (2, 0.25)
    with pytest.raises(ConfigError, match="SWEEP_INTERVAL_SECONDS"):
        Settings.from_env({**BASE, "SWEEP_INTERVAL_SECONDS": "soon"})
    with pytest.raises(ConfigError, match="RESERVATION_TTL_SECONDS"):
        Settings.from_env({**BASE, "RESERVATION_TTL_SECONDS": "0"})


def test_replica_id_falls_back_to_hostname():
    assert Settings.from_env({"DATABASE_URL": "postgresql://u:p@db/x"}).replica_id
