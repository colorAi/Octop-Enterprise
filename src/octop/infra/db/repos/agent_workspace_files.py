"""PostgreSQL-backed workspace files for containerless server agents & source experts."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, now_ts


@dataclass(frozen=True)
class WorkspaceFileRow:
    agent_id: str
    path: str
    content_text: str | None
    blob_sha256: str | None
    media_type: str | None
    byte_size: int
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, row: DbRow) -> WorkspaceFileRow:
        return cls(
            agent_id=str(row["agent_id"]),
            path=str(row["path"]),
            content_text=str(row["content_text"]) if row["content_text"] is not None else None,
            blob_sha256=str(row["blob_sha256"]) if row["blob_sha256"] is not None else None,
            media_type=str(row["media_type"]) if row["media_type"] is not None else None,
            byte_size=int(row["byte_size"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )


class AgentWorkspaceFileRepo:
    """CRUD over ``agent_workspace_files`` (SQL only)."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def ensure_table(self) -> None:
        """Ensure table exists (used for SQLite unit-test compatibility; PG uses 037 migration)."""
        if self._db.dialect == "postgresql":
            return
        with self._db.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS agent_workspace_files ("
                "agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE, "
                "path TEXT NOT NULL, "
                "content_text TEXT, "
                "blob_sha256 TEXT, "
                "media_type TEXT, "
                "byte_size INTEGER NOT NULL DEFAULT 0 CHECK (byte_size >= 0), "
                "created_at INTEGER NOT NULL, "
                "updated_at INTEGER NOT NULL, "
                "PRIMARY KEY (agent_id, path), "
                "CHECK ("
                "(content_text IS NOT NULL AND blob_sha256 IS NULL) "
                "OR (content_text IS NULL AND blob_sha256 IS NOT NULL)"
                ")"
                ")"
            )

    def get(self, agent_id: str, path: str) -> WorkspaceFileRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_workspace_files WHERE agent_id = ? AND path = ?",
                (agent_id, path),
            ).fetchone()
        return WorkspaceFileRow.from_row(row) if row is not None else None

    def exists_file_or_dir(self, agent_id: str, path: str) -> bool:
        if not path or path == ".":
            return True
        prefix = path.rstrip("/") + "/"
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM agent_workspace_files "
                "WHERE agent_id = ? AND (path = ? OR (path >= ? AND path < ?)) LIMIT 1",
                (agent_id, path, prefix, prefix[:-1] + "0"),
            ).fetchone()
        return row is not None

    def count_for_agent(self, agent_id: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM agent_workspace_files WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_by_prefix(self, agent_id: str, prefix: str = "") -> list[WorkspaceFileRow]:
        clean = prefix.strip("/")
        with self._db.connect() as conn:
            if not clean:
                rows = conn.execute(
                    "SELECT * FROM agent_workspace_files WHERE agent_id = ? ORDER BY path ASC",
                    (agent_id,),
                ).fetchall()
            else:
                slash_prefix = clean + "/"
                rows = conn.execute(
                    "SELECT * FROM agent_workspace_files "
                    "WHERE agent_id = ? AND (path = ? OR (path >= ? AND path < ?)) "
                    "ORDER BY path ASC",
                    (agent_id, clean, slash_prefix, slash_prefix[:-1] + "0"),
                ).fetchall()
        return [WorkspaceFileRow.from_row(r) for r in rows]

    @contextmanager
    def _write(self, agent_id: str) -> Iterator[Any]:
        with self._db.transaction() as conn:
            if self._db.dialect == "postgresql":
                conn.execute("SELECT agent_id FROM agents WHERE agent_id=? FOR UPDATE", (agent_id,))
            yield conn

    def _check_destination(self, conn: Any, agent_id: str, path: str, *, directory: bool) -> None:
        parts = path.strip("/").split("/")
        for depth in range(1, len(parts) + int(directory)):
            parent = "/".join(parts[:depth])
            if conn.execute(
                "SELECT 1 FROM agent_workspace_files WHERE agent_id=? AND path=?",
                (agent_id, parent),
            ).fetchone():
                raise NotADirectoryError(parent)
        if (
            not directory
            and conn.execute(
                "SELECT 1 FROM agent_workspace_files WHERE agent_id=? AND path>=? AND path<? LIMIT 1",
                (agent_id, path + "/", path + "0"),
            ).fetchone()
        ):
            raise IsADirectoryError(path)

    def mkdir(self, agent_id: str, path: str) -> None:
        # Normal file paths never end in '/'. This row represents an explicit directory.
        ts = now_ts()
        with self._write(agent_id) as conn:
            self._check_destination(conn, agent_id, path, directory=True)
            conn.execute(
                "INSERT INTO agent_workspace_files (agent_id,path,content_text,byte_size,created_at,updated_at) "
                "VALUES (?,?,'',0,?,?) ON CONFLICT(agent_id,path) DO NOTHING",
                (agent_id, path + "/", ts, ts),
            )

    def put_text(
        self,
        agent_id: str,
        path: str,
        content: str,
        *,
        media_type: str | None = "text/plain; charset=utf-8",
    ) -> None:
        ts = now_ts()
        size = len(content.encode("utf-8"))
        with self._write(agent_id) as conn:
            self._check_destination(conn, agent_id, path, directory=False)
            conn.execute(
                "INSERT INTO agent_workspace_files "
                "(agent_id, path, content_text, blob_sha256, media_type, byte_size, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, path) DO UPDATE SET "
                "content_text = excluded.content_text, "
                "blob_sha256 = NULL, "
                "media_type = excluded.media_type, "
                "byte_size = excluded.byte_size, "
                "updated_at = excluded.updated_at",
                (agent_id, path, content, media_type, size, ts, ts),
            )

    def put_blob(
        self,
        agent_id: str,
        path: str,
        blob_sha256: str,
        *,
        byte_size: int,
        media_type: str | None = None,
    ) -> None:
        ts = now_ts()
        with self._write(agent_id) as conn:
            self._check_destination(conn, agent_id, path, directory=False)
            conn.execute(
                "INSERT INTO agent_workspace_files "
                "(agent_id, path, content_text, blob_sha256, media_type, byte_size, created_at, updated_at) "
                "VALUES (?, ?, NULL, ?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, path) DO UPDATE SET "
                "content_text = NULL, "
                "blob_sha256 = excluded.blob_sha256, "
                "media_type = excluded.media_type, "
                "byte_size = excluded.byte_size, "
                "updated_at = excluded.updated_at",
                (agent_id, path, blob_sha256, media_type, byte_size, ts, ts),
            )

    def put_many(
        self,
        agent_id: str,
        entries: Sequence[tuple[str, str | None, str | None, str | None, int]],
    ) -> None:
        """Batch upsert ``(path, content_text, blob_sha256, media_type, byte_size)``."""
        if not entries:
            return
        ts = now_ts()
        with self._write(agent_id) as conn:
            for path, content_text, blob_sha256, media_type, byte_size in entries:
                conn.execute(
                    "INSERT INTO agent_workspace_files "
                    "(agent_id, path, content_text, blob_sha256, media_type, byte_size, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(agent_id, path) DO UPDATE SET "
                    "content_text = excluded.content_text, "
                    "blob_sha256 = excluded.blob_sha256, "
                    "media_type = excluded.media_type, "
                    "byte_size = excluded.byte_size, "
                    "updated_at = excluded.updated_at",
                    (agent_id, path, content_text, blob_sha256, media_type, byte_size, ts, ts),
                )

    def delete_path(self, agent_id: str, path: str) -> int:
        clean = path.strip("/")
        with self._write(agent_id) as conn:
            if not clean:
                cur = conn.execute(
                    "DELETE FROM agent_workspace_files WHERE agent_id = ?",
                    (agent_id,),
                )
                return int(cur.rowcount or 0)
            slash_prefix = clean + "/"
            cur = conn.execute(
                "DELETE FROM agent_workspace_files "
                "WHERE agent_id = ? AND (path = ? OR (path >= ? AND path < ?))",
                (agent_id, clean, slash_prefix, slash_prefix[:-1] + "0"),
            )
            return int(cur.rowcount or 0)

    def move_path(self, agent_id: str, src: str, dest: str) -> int:
        src_clean = src.strip("/")
        dest_clean = dest.strip("/")
        if not src_clean or not dest_clean:
            raise ValueError("cannot move workspace root")
        if dest_clean == src_clean or dest_clean.startswith(src_clean + "/"):
            raise ValueError(f"cannot move {src!r} into its own descendant")
        ts = now_ts()
        with self._write(agent_id) as conn:
            dest_prefix = dest_clean + "/"
            existing = conn.execute(
                "SELECT 1 FROM agent_workspace_files "
                "WHERE agent_id = ? AND (path = ? OR (path >= ? AND path < ?)) LIMIT 1",
                (agent_id, dest_clean, dest_prefix, dest_prefix[:-1] + "0"),
            ).fetchone()
            if existing is not None:
                raise FileExistsError(f"destination already exists: {dest!r}")
            self._check_destination(conn, agent_id, dest_clean, directory=False)
            cur = conn.execute(
                "UPDATE agent_workspace_files SET path=? || substr(path, ?), updated_at=? "
                "WHERE agent_id=? AND (path=? OR (path>=? AND path<?))",
                (
                    dest_clean,
                    len(src_clean) + 1,
                    ts,
                    agent_id,
                    src_clean,
                    src_clean + "/",
                    src_clean + "0",
                ),
            )
            return int(cur.rowcount or 0)
