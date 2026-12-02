"""Historical SQLite device tables remain usable by the local test fixtures."""

import pytest

from octop.infra.db import migrate
from octop.infra.db.pool import SqlitePool


@pytest.mark.parametrize("start", [21, 22])
def test_device_schema_updates_preserve_local_accounts(tmp_path, start):
    db = SqlitePool(tmp_path / "local.db")
    try:
        for version, path in migrate._discover("sqlite"):
            if version > start:
                break
            migrate._apply_sqlite_migration(
                db, version, path, watermark=migrate._current_version(db)
            )
        with db.transaction() as conn:
            conn.executemany(
                "INSERT INTO users(username,password_hash,role,created_at) VALUES (?, 'hash','user',1)",
                [("alice",), ("bob",)],
            )
        migrate.run_migrations(db)
        migrate.run_migrations(db)
        assert migrate._current_version(db) == migrate.SQLITE_MAX_SCHEMA_VERSION
        with db.connect() as conn:
            for table in ("desktop_devices", "desktop_pairing_codes", "desktop_file_threads"):
                assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            assert [r[0] for r in conn.execute("SELECT username FROM users ORDER BY username")] == [
                "alice",
                "bob",
            ]
    finally:
        db.close()
