#!/usr/bin/env python3
"""Prune server assets and test bloat from a staged ``octop-client-runtime`` packages tree."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

FORBIDDEN_PACKAGES = frozenset(
    {
        "octop_harness",
        "deepagents",
        "octop_gateway",
        "octop_memory",
        "fastapi",
        "uvicorn",
        "starlette",
        "psycopg",
        "psycopg_pool",
        "playwright",
        "browser_use",
        "litellm",
        "openai",
        "anthropic",
        "sqlalchemy",
        "scalar_fastapi",
        "typer",
    }
)


def prune_packages(packages_dir: Path) -> dict[str, int]:
    """Remove non-client SPA/test/cache payload and verify forbidden server pkgs are absent."""
    packages_dir = packages_dir.resolve()
    if not packages_dir.is_dir():
        raise FileNotFoundError(f"packages directory not found: {packages_dir}")

    for child in packages_dir.iterdir():
        top_name = child.name.split("-")[0].lower().replace("-", "_")
        if child.name in FORBIDDEN_PACKAGES or top_name in FORBIDDEN_PACKAGES:
            raise ValueError(
                f"Forbidden server/harness package present in slim client: {child.name}"
            )

    removed_files = 0
    removed_bytes = 0

    def _drop_tree(path: Path) -> None:
        nonlocal removed_files, removed_bytes
        if not path.exists():
            return
        if path.is_file() or path.is_symlink():
            removed_files += 1
            removed_bytes += path.lstat().st_size
            path.unlink()
            return
        for item in path.rglob("*"):
            if item.is_file() or item.is_symlink():
                removed_files += 1
                removed_bytes += item.lstat().st_size
        shutil.rmtree(path, ignore_errors=True)

    # Remove server-only web SPA bundle inside octop package while leaving .py/.yaml digests intact.
    _drop_tree(packages_dir / "octop" / "dashboard")

    for dir_name in ("__pycache__", "tests", "testing"):
        for match in sorted(packages_dir.rglob(dir_name)):
            if not match.exists() or match.is_relative_to(packages_dir / "octop"):
                continue
            if dir_name in {"tests", "testing"} and match.parent == packages_dir:
                continue
            _drop_tree(match)

    # Preserve *.dist-info/licenses and license files of all bundled third-party packages.

    for pattern in ("*.pyc", "*.pyo"):
        for match in sorted(packages_dir.rglob(pattern)):
            _drop_tree(match)

    return {"removed_files": removed_files, "removed_bytes": removed_bytes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages_dir", type=Path)
    args = parser.parse_args(argv)
    stats = prune_packages(args.packages_dir)
    print(
        f"pruned_files={stats['removed_files']} pruned_bytes={stats['removed_bytes']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
