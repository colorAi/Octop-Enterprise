from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from tools.migrate_control_plane import import_database

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo

SCRIPT = Path(__file__).resolve().parents[3] / "tools" / "migrate_control_plane.py"


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "original.sqlite"
    pool = SqlitePool(path)
    try:
        run_migrations(pool)
        UserRepo(pool).create(username="alice", role="admin", password_hash="retained-hash")
    finally:
        pool.close()
    return path


@pytest.fixture
def target():
    admin = os.environ.get("OCTOP_IM_TEST_DATABASE_URL")
    if not admin:
        pytest.skip("isolated PostgreSQL admin URL not provided")
    name = "octop_migration_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(**{**conninfo_to_dict(admin), "dbname": name})
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def run_tool(source: Path, *options: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(source), *map(str, options)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_inventory_preserves_source_and_report_format(source, tmp_path):
    original = source.read_bytes()
    result = run_tool(source, "--data-root", tmp_path)
    assert result.returncode == 0, result.stderr
    inventory = json.loads(result.stdout)
    assert inventory["source"] == str(source.resolve())
    assert inventory["schema_version"] == 36
    assert inventory["rows"]["users"] == 1
    assert source.name in inventory["ai_files"]
    assert inventory["writes"] is False

    report = tmp_path / "inventory.json"
    result = run_tool(source, "--data-root", tmp_path, "--report", report)
    assert result.returncode == 0, result.stderr
    assert json.loads(report.read_text(encoding="utf-8")) == inventory
    assert source.read_bytes() == original


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_report_cannot_use_database_files(source, suffix):
    original = source.read_bytes()
    report = source.with_name(source.name + suffix)
    previous = report.read_bytes() if report.exists() else None
    result = run_tool(source, "--report", report)
    assert source.read_bytes() == original
    assert result.returncode == 2
    assert (report.read_bytes() if report.exists() else None) == previous


@pytest.mark.parametrize("flags", [[], ["--maintenance-confirmed"]])
def test_apply_rejected_without_source_or_target_credentials(tmp_path, flags, monkeypatch):
    source = tmp_path / "absent.sqlite"
    report = tmp_path / "report.json"
    monkeypatch.delenv("OCTOP_MIGRATION_DATABASE_URL", raising=False)
    result = run_tool(source, "--apply", *flags, "--report", report)
    assert result.returncode == 2
    assert "fresh PostgreSQL" in result.stderr
    assert not source.exists()
    assert not report.exists()


def test_python_import_entry_rejects_before_database_access(tmp_path):
    with pytest.raises(ValueError, match="fresh PostgreSQL"):
        import_database(tmp_path / "absent.sqlite", "unused", data_root=tmp_path)


def test_apply_leaves_empty_postgresql_database_untouched(source, target, tmp_path, monkeypatch):
    original = source.read_bytes()
    report = tmp_path / "report.json"
    monkeypatch.setenv("OCTOP_LEGACY_IMPORT_TEST_TARGET", target)
    result = run_tool(
        source,
        "--apply",
        "--maintenance-confirmed",
        "--target-dsn-env",
        "OCTOP_LEGACY_IMPORT_TEST_TARGET",
        "--report",
        report,
    )
    with psycopg.connect(target) as conn:
        assert conn.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
        ).fetchone() == (0,)
    assert result.returncode == 2
    assert "fresh PostgreSQL" in result.stderr
    assert source.read_bytes() == original
    assert not report.exists()
