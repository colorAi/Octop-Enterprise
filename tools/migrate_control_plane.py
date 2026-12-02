#!/usr/bin/env python3
"""Inventory a legacy Octop SQLite database without importing it into Enterprise 1.1."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Never

IMPORT_UNSUPPORTED = (
    "SQLite import is disabled in Octop Enterprise 1.1. Use a fresh PostgreSQL installation. "
    "Restore old backups with their original Octop version."
)


def import_database(source: Path, dsn: str, *, data_root: Path | None = None) -> Never:
    """Reject legacy callers before opening either database."""
    raise ValueError(IMPORT_UNSUPPORTED)


def sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name<>'_schema_version' ORDER BY name"
        )
    ]


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def inventory(source: Path, data_root: Path | None) -> dict[str, Any]:
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        counts = {
            t: conn.execute(f"SELECT COUNT(*) FROM {quote(t)}").fetchone()[0]
            for t in sqlite_tables(conn)
        }
        version = conn.execute("SELECT version FROM _schema_version").fetchone()[0]
    return {
        "source": str(source.resolve()),
        "schema_version": version,
        "rows": counts,
        "ai_files": sorted(str(p.relative_to(data_root)) for p in data_root.rglob("*.sqlite*"))
        if data_root
        else [],
        "writes": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, required=True, help="Legacy SQLite database to inventory"
    )
    parser.add_argument("--data-root", type=Path, help="List SQLite files under this directory")
    parser.add_argument("--report", type=Path, help="Write the JSON inventory to a separate file")
    # Accept the old command line so automation receives the 1.1 recovery instructions.
    parser.add_argument("--apply", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--maintenance-confirmed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--target-dsn-env", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.apply:
        parser.error(IMPORT_UNSUPPORTED)

    if args.report:
        source = args.source.resolve()
        output = args.report.resolve()
        for suffix in ("", "-wal", "-shm", "-journal"):
            protected = source.with_name(source.name + suffix)
            if output == protected or (
                output.exists() and protected.exists() and output.samefile(protected)
            ):
                parser.error(
                    "Choose a report file separate from the SQLite database and its journal files."
                )

    report = inventory(args.source, args.data_root)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        args.report.write_text(rendered, encoding="utf-8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
