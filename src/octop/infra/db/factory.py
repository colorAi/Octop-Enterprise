"""Open a database pool from process configuration."""

from __future__ import annotations

import os
from pathlib import Path

from octop.config import DatabaseConfig, OctopConfig, database_env_configured
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.utils.paths import PathLayout

POSTGRESQL_REQUIRED_MESSAGE = (
    "Octop Enterprise server requires PostgreSQL (driver='postgresql'); "
    "SQLite is not supported for server deployments."
)


def allow_sqlite_control_plane() -> bool:
    """True only when test harnesses explicitly opt into SQLite control-plane fixtures."""
    return os.environ.get("OCTOP_ALLOW_SQLITE_FOR_TESTS", "").strip() == "1"


def assert_postgresql_control_plane(
    db_config: DatabaseConfig,
    *,
    allow_sqlite: bool = False,
) -> None:
    """Reject SQLite for server control-plane startup/bootstrap in production."""
    if db_config.is_postgresql or allow_sqlite or allow_sqlite_control_plane():
        return
    raise ValueError(POSTGRESQL_REQUIRED_MESSAGE)


def resolve_sqlite_db_path(config: OctopConfig, paths: PathLayout) -> Path:
    """Return the SQLite file path that ``open_database`` would use for sqlite."""
    db_cfg = config.database
    if config.database_in_file or database_env_configured():
        return db_cfg.resolve_sqlite_path(paths.root)
    return paths.db


def should_defer_control_plane_db(
    config: OctopConfig,
    paths: PathLayout,
    *,
    require_postgresql: bool = False,
) -> bool:
    """True when first-run setup should delay opening the control-plane DB.

    Defer only for greenfield installs with no existing DB file and no explicit
    ``database`` section or ``OCTOP_DATABASE_*`` configuration. When
    ``require_postgresql=True`` and SQLite was explicitly configured (via env,
    ``config.json``, or an existing ``octop.db``), do not defer so startup fails
    immediately with a clear PostgreSQL-required error.
    """
    if config.database.is_postgresql:
        return False
    if database_env_configured() or config.database_in_file:
        return False
    return not resolve_sqlite_db_path(config, paths).exists()


def open_database(config: OctopConfig, paths: PathLayout) -> DatabasePool:
    """Return a DB pool for the configured driver.

    When ``config.json`` has no ``database`` section and no ``OCTOP_DATABASE_*``
    env overrides are set, falls back to ``paths.db`` (legacy/test layout).
    """
    db_cfg = config.database
    if db_cfg.is_postgresql:
        return PostgresPool(
            db_cfg.postgresql_conninfo(),
            min_size=db_cfg.pool_min,
            max_size=db_cfg.pool_max,
            installation_home=paths.root,
        )

    return SqlitePool(resolve_sqlite_db_path(config, paths))
