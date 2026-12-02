"""Bind an Enterprise installation's application database to its data directory."""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from octop.infra.db.pool import PostgresPool

MARKER = "enterprise-installation-id"
FRESH_INSTALL_REQUIRED = (
    "Octop Enterprise 1.1 requires a fresh installation and is incompatible with 1.0.x. "
    "Use new databases and directories. Back up or recover an older installation with its original version."
)


def home_identity(home: Path) -> str | None:
    expected = os.environ.get("OCTOP_INSTALLATION_ID") or None
    marker = home / MARKER
    if marker.exists():
        identity = str(UUID(marker.read_text(encoding="ascii").strip()))
        if expected and identity != str(UUID(expected)):
            raise ValueError(FRESH_INSTALL_REQUIRED)
        return identity
    # A pre-provisioned configuration is valid on the first CLI or wizard launch.
    if home.exists() and any(
        not item.name.startswith(".installation-")
        and item.name not in {"config.json", "env", ".DS_Store"}
        for item in home.iterdir()
    ):
        raise ValueError(FRESH_INSTALL_REQUIRED)
    return str(UUID(expected)) if expected else None


def claim_home(home: Path) -> str:
    known = home_identity(home)
    marker = home / MARKER
    if known and marker.is_file():
        return known
    identity = known or str(uuid4())
    home.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=home, prefix=".installation-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write((identity + "\n").encode("ascii"))
    try:
        with suppress(FileExistsError):
            os.link(temporary, marker)
    finally:
        temporary.unlink()
    confirmed = home_identity(home)
    if confirmed is None:
        raise ValueError(FRESH_INSTALL_REQUIRED)
    return confirmed


def inspect_database(conn: Any, home: Path | None) -> str | None:
    """Read-only. An unmarked, nonempty schema may belong to an older installation."""
    expected = home_identity(home) if home is not None else None
    tables = {
        (row[0], row[1])
        for row in conn.execute(
            "SELECT n.nspname=current_schema(), c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            "AND c.relkind IN ('r','p','v','m','S','f') "
            "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass "
            "AND d.objid=c.oid AND d.deptype='e')"
        ).fetchall()
    }
    if not tables:
        return None
    if (True, "_octop_app_installation_v1") not in tables:
        raise ValueError(FRESH_INSTALL_REQUIRED)
    row = conn.execute(
        "SELECT installation_id FROM _octop_app_installation_v1 WHERE singleton"
    ).fetchone()
    if not row or (home is not None and (not (home / MARKER).is_file() or str(row[0]) != expected)):
        raise ValueError(FRESH_INSTALL_REQUIRED)
    return str(row[0])


def claim_database(db: PostgresPool) -> None:
    """Called under the migration lock. The marker also identifies an interrupted bootstrap."""
    with db.transaction() as conn:
        if inspect_database(conn, db.installation_home):
            return
        identity = (
            claim_home(db.installation_home) if db.installation_home is not None else str(uuid4())
        )
        conn.execute(
            "CREATE TABLE _octop_app_installation_v1 (singleton BOOLEAN PRIMARY KEY CHECK (singleton), "
            "installation_id UUID NOT NULL)"
        )
        conn.execute("INSERT INTO _octop_app_installation_v1 VALUES (TRUE, ?)", (identity,))
