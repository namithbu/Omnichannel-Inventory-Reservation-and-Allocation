import pytest

from inventory.migrate import MigrationError, available_migrations, latest_version


def test_shipped_migrations_are_numbered_from_001_without_gaps():
    versions = [m.version for m in available_migrations()]
    assert versions == [f"{i:03d}" for i in range(1, len(versions) + 1)]
    assert latest_version() == versions[-1]


def test_badly_named_file_is_rejected(tmp_path):
    (tmp_path / "001_ok.sql").write_text("SELECT 1;")
    (tmp_path / "schema.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="schema.sql"):
        available_migrations(tmp_path)


def test_duplicate_versions_are_rejected(tmp_path):
    (tmp_path / "001_a.sql").write_text("SELECT 1;")
    (tmp_path / "001_b.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="duplicate"):
        available_migrations(tmp_path)


def test_checksum_changes_when_content_changes(tmp_path):
    path = tmp_path / "001_a.sql"
    path.write_text("SELECT 1;")
    before = available_migrations(tmp_path)[0].checksum
    path.write_text("SELECT 2;")
    assert available_migrations(tmp_path)[0].checksum != before
