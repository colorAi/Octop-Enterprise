"""PostgreSQL + content-addressed object workspace backend for containerless server agents."""

from __future__ import annotations

import base64
import fnmatch
import mimetypes
import posixpath
import re
import tarfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from deepagents.backends.protocol import (
    FILE_NOT_FOUND,
    INVALID_PATH,
    IS_DIRECTORY,
    PERMISSION_DENIED,
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileData,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)

from octop.infra.db.repos.agent_workspace_files import AgentWorkspaceFileRepo, WorkspaceFileRow
from octop.infra.utils.immutable_files import read_object, store_object

if TYPE_CHECKING:
    from octop.infra.db.services import SharedServices

MAX_INLINE_TEXT_BYTES = 256 * 1024
MAX_WORKSPACE_FILE_BYTES = 64 * 1024 * 1024
_SKIPPED_IMPORT_DIRS = frozenset({".git", "node_modules", "__pycache__", ".harness-materialize"})
_SKIPPED_IMPORT_FILES = frozenset(
    {"checkpoints.sqlite", "checkpoints.sqlite-wal", "checkpoints.sqlite-shm"}
)
_AVATAR_EXT_BY_MEDIA_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


def _iso_ts(epoch: int) -> str:
    return datetime.fromtimestamp(max(0, epoch), tz=UTC).isoformat()


def _normalize_virtual_key(raw_path: str) -> str | None:
    """Normalize a virtual ``/...`` path into a clean relative key (``""`` for root ``"/"``).

    Returns ``None`` when the path is malformed, contains NUL bytes, or attempts ``..`` traversal.
    """
    if not isinstance(raw_path, str) or "\x00" in raw_path:
        return None
    text = raw_path.strip().replace("\\", "/")
    if not text or text in {"/", "."}:
        return ""
    raw_parts = [p for p in text.lstrip("/").split("/") if p and p != "."]
    if any(p == ".." for p in raw_parts):
        return None
    return "/".join(raw_parts)


def _to_virtual_abs(rel_key: str) -> str:
    clean = rel_key.strip("/")
    return "/" if not clean else f"/{clean}"


def _glob_segment_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path-aware glob pattern with ``*``, ``?``, ``[...]``, and ``**`` support."""
    i = 0
    n = len(pattern)
    out = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:[^/.][^/]*/)*")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _expand_braces(pattern: str, *, limit: int = 64) -> list[str]:
    """Expand simple ``{a,b}`` groups up to *limit* variants."""
    results = [pattern]
    while True:
        next_results: list[str] = []
        changed = False
        for item in results:
            m = re.search(r"\{([^{}]*)\}", item)
            if not m:
                next_results.append(item)
                continue
            changed = True
            choices = m.group(1).split(",")
            prefix, suffix = item[: m.start()], item[m.end() :]
            for choice in choices:
                next_results.append(prefix + choice + suffix)
                if len(next_results) > limit:
                    raise ValueError("glob brace expansion exceeded limit")
        results = next_results
        if not changed:
            return results


def _match_glob(rel_path: str, pattern: str) -> bool:
    anchored = pattern.startswith("/")
    pat = pattern.lstrip("/")
    if not pat:
        return False
    for variant in _expand_braces(pat):
        if not anchored and "/" not in variant:
            basename = posixpath.basename(rel_path)
            if basename.startswith(".") and not variant.startswith("."):
                continue
            if fnmatch.fnmatchcase(basename, variant):
                return True
        else:
            parts = rel_path.split("/")
            pat_parts = variant.split("/")
            if (
                parts
                and parts[0].startswith(".")
                and pat_parts
                and not pat_parts[0].startswith(".")
            ):
                continue
            if _glob_segment_regex(variant).match(rel_path):
                return True
    return False


class PgWorkspaceBackend(BackendProtocol):
    """Containerless virtual workspace backed by PostgreSQL + immutable object storage.

    Intentionally inherits :class:`BackendProtocol` (NOT ``SandboxBackendProtocol``) so
    no host/container shell ``execute`` capability exists. Sets ``sandbox_fs = True`` so
    ``BackendWorkspace`` never falls back to reading or mutating host agent directories.
    """

    sandbox_fs = True
    _octop_pg_workspace = True

    def __init__(
        self,
        *,
        agent_id: str,
        repo: AgentWorkspaceFileRepo,
        object_root: Path,
        allowed_host_ro_roots: Callable[[], Sequence[Path]] | Sequence[Path] = (),
        read_only: bool = False,
    ) -> None:
        self.agent_id = agent_id
        self._repo = repo
        self._object_root = object_root
        self._ro_roots = allowed_host_ro_roots
        self._read_only = read_only
        self._repo.ensure_table()

    def _resolve_ro_host_path(self, raw_path: str) -> Path | None:
        if not self._ro_roots or not raw_path:
            return None
        candidate_raw = Path(raw_path)
        if not candidate_raw.is_absolute():
            return None
        try:
            resolved = candidate_raw.resolve()
        except OSError:
            return None
        roots = self._ro_roots() if callable(self._ro_roots) else self._ro_roots
        for root in roots:
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            if candidate_raw.is_symlink() or resolved.is_symlink():
                return None
            return resolved
        return None

    def _row_bytes(self, row: WorkspaceFileRow) -> bytes:
        if row.content_text is not None:
            return row.content_text.encode("utf-8")
        if row.blob_sha256 is not None:
            return read_object(self._object_root, row.blob_sha256, limit=MAX_WORKSPACE_FILE_BYTES)
        return b""

    def _put_bytes(self, rel_key: str, data: bytes) -> None:
        if len(data) > MAX_WORKSPACE_FILE_BYTES:
            raise ValueError("workspace file exceeds maximum allowed size")
        guessed_mime, _ = mimetypes.guess_type(rel_key)
        if len(data) <= MAX_INLINE_TEXT_BYTES and b"\x00" not in data:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                self._repo.put_text(
                    self.agent_id,
                    rel_key,
                    text,
                    media_type=guessed_mime or "text/plain; charset=utf-8",
                )
                return
        digest = store_object(self._object_root, data)
        self._repo.put_blob(
            self.agent_id,
            rel_key,
            digest,
            byte_size=len(data),
            media_type=guessed_mime or "application/octet-stream",
        )

    # ----- BackendProtocol: ls -----

    def ls(self, path: str) -> LsResult:
        ro_host = self._resolve_ro_host_path(path)
        if ro_host is not None:
            if not ro_host.exists():
                return LsResult(error=FILE_NOT_FOUND)
            if not ro_host.is_dir():
                return LsResult(error="not_a_directory")
            entries: list[FileInfo] = []
            for child in sorted(ro_host.iterdir()):
                if child.is_symlink():
                    continue
                info: FileInfo = {
                    "path": child.as_posix(),
                    "is_dir": child.is_dir(),
                }
                if child.is_file():
                    try:
                        st = child.stat()
                        info["size"] = st.st_size
                        info["modified_at"] = _iso_ts(int(st.st_mtime))
                    except OSError:
                        pass
                entries.append(info)
            return LsResult(entries=entries)

        rel = _normalize_virtual_key(path)
        if rel is None:
            return LsResult(error=INVALID_PATH)
        rows = self._repo.list_by_prefix(self.agent_id, rel)
        if (
            rel
            and any(r.path == rel for r in rows)
            and not any(r.path.startswith(rel + "/") for r in rows)
        ):
            return LsResult(error="not_a_directory")
        if rel and not rows:
            return LsResult(entries=[])

        prefix = f"{rel}/" if rel else ""
        seen_dirs: set[str] = set()
        out: list[FileInfo] = []
        for row in rows:
            if rel and not row.path.startswith(prefix):
                continue
            remainder = row.path[len(prefix) :]
            if not remainder:
                continue
            if "/" in remainder:
                dir_name = remainder.split("/", 1)[0]
                dir_key = f"{prefix}{dir_name}"
                if dir_key not in seen_dirs:
                    seen_dirs.add(dir_key)
                    out.append({"path": _to_virtual_abs(dir_key), "is_dir": True})
            else:
                out.append(
                    {
                        "path": _to_virtual_abs(row.path),
                        "is_dir": False,
                        "size": row.byte_size,
                        "modified_at": _iso_ts(row.updated_at),
                    }
                )
        out.sort(key=lambda item: str(item["path"]))
        return LsResult(entries=out)

    # ----- BackendProtocol: read -----

    def _slice_text_read(
        self,
        text: str,
        *,
        offset: int,
        limit: int,
        created_at: str | None = None,
        modified_at: str | None = None,
    ) -> ReadResult:
        if limit <= 0:
            return ReadResult(
                file_data={"content": "", "encoding": "utf-8"},
                no_lines_requested=True,
            )
        start_idx = max(0, offset)
        if not text:
            data: FileData = {"content": "", "encoding": "utf-8"}
            if created_at:
                data["created_at"] = created_at
            if modified_at:
                data["modified_at"] = modified_at
            return ReadResult(file_data=data)
        lines = text.splitlines(keepends=True)
        total = len(lines)
        if start_idx >= total:
            data = {"content": "", "encoding": "utf-8"}
            if created_at:
                data["created_at"] = created_at
            if modified_at:
                data["modified_at"] = modified_at
            return ReadResult(file_data=data)
        end_idx = min(total, start_idx + limit)
        window = "".join(lines[start_idx:end_idx])
        data = {"content": window, "encoding": "utf-8"}
        if created_at:
            data["created_at"] = created_at
        if modified_at:
            data["modified_at"] = modified_at
        return ReadResult(
            file_data=data,
            total_lines=total,
            start_line=start_idx + 1,
            end_line=end_idx,
            next_offset=end_idx,
        )

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        ro_host = self._resolve_ro_host_path(file_path)
        if ro_host is not None:
            if not ro_host.exists():
                return ReadResult(error=FILE_NOT_FOUND)
            if ro_host.is_dir():
                return ReadResult(error=IS_DIRECTORY)
            raw = ro_host.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return ReadResult(
                    file_data={
                        "content": base64.b64encode(raw).decode("ascii"),
                        "encoding": "base64",
                    }
                )
            return self._slice_text_read(text, offset=offset, limit=limit)

        rel = _normalize_virtual_key(file_path)
        if rel is None or not rel:
            return ReadResult(error=IS_DIRECTORY if rel == "" else INVALID_PATH)
        row = self._repo.get(self.agent_id, rel)
        if row is None:
            if self._repo.exists_file_or_dir(self.agent_id, rel):
                return ReadResult(error=IS_DIRECTORY)
            return ReadResult(error=FILE_NOT_FOUND)
        created = _iso_ts(row.created_at)
        modified = _iso_ts(row.updated_at)
        if row.content_text is not None:
            return self._slice_text_read(
                row.content_text,
                offset=offset,
                limit=limit,
                created_at=created,
                modified_at=modified,
            )
        try:
            raw = self._row_bytes(row)
        except (OSError, ValueError) as exc:
            return ReadResult(error=str(exc))
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ReadResult(
                file_data={
                    "content": base64.b64encode(raw).decode("ascii"),
                    "encoding": "base64",
                    "created_at": created,
                    "modified_at": modified,
                }
            )
        return self._slice_text_read(
            text,
            offset=offset,
            limit=limit,
            created_at=created,
            modified_at=modified,
        )

    # ----- BackendProtocol: write / edit / delete -----

    def write(self, file_path: str, content: str) -> WriteResult:
        if self._read_only or self._resolve_ro_host_path(file_path) is not None:
            return WriteResult(error=PERMISSION_DENIED)
        rel = _normalize_virtual_key(file_path)
        if rel is None or not rel:
            return WriteResult(error=INVALID_PATH)
        try:
            self._put_bytes(rel, content.encode("utf-8"))
        except (OSError, ValueError) as exc:
            return WriteResult(error=str(exc))
        return WriteResult(path=_to_virtual_abs(rel))

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        if self._read_only or self._resolve_ro_host_path(file_path) is not None:
            return EditResult(error=PERMISSION_DENIED)
        rel = _normalize_virtual_key(file_path)
        if rel is None or not rel:
            return EditResult(error=INVALID_PATH)
        row = self._repo.get(self.agent_id, rel)
        if row is None:
            return EditResult(error=FILE_NOT_FOUND)
        try:
            current = (
                row.content_text
                if row.content_text is not None
                else self._row_bytes(row).decode("utf-8")
            )
        except (OSError, UnicodeDecodeError, ValueError):
            return EditResult(error="cannot edit binary file")
        if not old_string:
            return EditResult(error="old_string must not be empty")
        count = current.count(old_string)
        if count == 0:
            return EditResult(error="old_string not found in file")
        if count > 1 and not replace_all:
            return EditResult(error="old_string appears multiple times; set replace_all=True")
        updated = (
            current.replace(old_string, new_string)
            if replace_all
            else current.replace(old_string, new_string, 1)
        )
        self._put_bytes(rel, updated.encode("utf-8"))
        return EditResult(path=_to_virtual_abs(rel), occurrences=count if replace_all else 1)

    def delete(self, file_path: str) -> DeleteResult:
        if self._read_only or self._resolve_ro_host_path(file_path) is not None:
            return DeleteResult(error=PERMISSION_DENIED)
        rel = _normalize_virtual_key(file_path)
        if rel is None or not rel:
            return DeleteResult(error=INVALID_PATH)
        removed = self._repo.delete_path(self.agent_id, rel)
        if removed == 0:
            return DeleteResult(error=FILE_NOT_FOUND)
        return DeleteResult(path=_to_virtual_abs(rel))

    # BackendWorkspace helper hooks for non-mounted backends:
    def mkdir_path(self, key: str) -> None:
        if self._read_only or self._resolve_ro_host_path(key) is not None:
            raise PermissionError(PERMISSION_DENIED)
        rel = _normalize_virtual_key(key)
        if rel is None:
            raise ValueError(INVALID_PATH)
        if rel:
            self._repo.mkdir(self.agent_id, rel)

    def delete_path(self, key: str) -> None:
        if self._read_only or self._resolve_ro_host_path(key) is not None:
            raise PermissionError(PERMISSION_DENIED)
        rel = _normalize_virtual_key(key)
        if rel is None or not rel:
            raise ValueError(f"invalid delete path: {key!r}")
        self._repo.delete_path(self.agent_id, rel)

    def move_path(self, src_key: str, dest_key: str) -> None:
        if (
            self._read_only
            or self._resolve_ro_host_path(src_key) is not None
            or self._resolve_ro_host_path(dest_key) is not None
        ):
            raise PermissionError(PERMISSION_DENIED)
        src_rel = _normalize_virtual_key(src_key)
        dest_rel = _normalize_virtual_key(dest_key)
        if not src_rel or not dest_rel:
            raise ValueError("invalid move path")
        moved = self._repo.move_path(self.agent_id, src_rel, dest_rel)
        if moved == 0:
            raise FileNotFoundError(src_key)

    # ----- BackendProtocol: upload_files / download_files -----

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        responses: list[FileUploadResponse] = []
        for raw_path, content in files:
            if self._read_only or self._resolve_ro_host_path(raw_path) is not None:
                responses.append(FileUploadResponse(path=raw_path, error=PERMISSION_DENIED))
                continue
            rel = _normalize_virtual_key(raw_path)
            if rel is None or not rel:
                responses.append(FileUploadResponse(path=raw_path, error=INVALID_PATH))
                continue
            try:
                self._put_bytes(rel, bytes(content))
            except (OSError, ValueError) as exc:
                responses.append(FileUploadResponse(path=raw_path, error=str(exc)))
            else:
                responses.append(FileUploadResponse(path=raw_path, error=None))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        responses: list[FileDownloadResponse] = []
        for raw_path in paths:
            ro_host = self._resolve_ro_host_path(raw_path)
            if ro_host is not None:
                if not ro_host.exists():
                    responses.append(FileDownloadResponse(path=raw_path, error=FILE_NOT_FOUND))
                elif ro_host.is_dir():
                    responses.append(FileDownloadResponse(path=raw_path, error=IS_DIRECTORY))
                else:
                    try:
                        responses.append(
                            FileDownloadResponse(path=raw_path, content=ro_host.read_bytes())
                        )
                    except OSError as exc:
                        responses.append(FileDownloadResponse(path=raw_path, error=str(exc)))
                continue

            rel = _normalize_virtual_key(raw_path)
            if rel is None:
                responses.append(FileDownloadResponse(path=raw_path, error=INVALID_PATH))
                continue
            if not rel:
                responses.append(FileDownloadResponse(path=raw_path, error=IS_DIRECTORY))
                continue
            row = self._repo.get(self.agent_id, rel)
            if row is None:
                err = (
                    IS_DIRECTORY
                    if self._repo.exists_file_or_dir(self.agent_id, rel)
                    else FILE_NOT_FOUND
                )
                responses.append(FileDownloadResponse(path=raw_path, error=err))
                continue
            try:
                responses.append(FileDownloadResponse(path=raw_path, content=self._row_bytes(row)))
            except (OSError, ValueError) as exc:
                responses.append(FileDownloadResponse(path=raw_path, error=str(exc)))
        return responses

    # ----- BackendProtocol: glob / grep -----

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        if not pattern or ".." in PurePosixPath(pattern).parts:
            return GlobResult(error=INVALID_PATH)
        ro_host = self._resolve_ro_host_path(path or "")
        if ro_host is not None:
            if not ro_host.is_dir():
                return GlobResult(matches=[])
            try:
                matches: list[FileInfo] = []
                for p in sorted(ro_host.rglob("*")):
                    if not p.is_file() or p.is_symlink():
                        continue
                    rel_to_root = p.relative_to(ro_host).as_posix()
                    if _match_glob(rel_to_root, pattern):
                        matches.append({"path": p.as_posix(), "is_dir": False})
                return GlobResult(matches=matches)
            except ValueError as exc:
                return GlobResult(error=str(exc))

        base_rel = _normalize_virtual_key(path or "/")
        if base_rel is None:
            return GlobResult(error=INVALID_PATH)
        rows = self._repo.list_by_prefix(self.agent_id, base_rel)
        prefix = f"{base_rel}/" if base_rel else ""
        try:
            out: list[FileInfo] = []
            for row in rows:
                if row.path.endswith("/"):
                    continue
                if base_rel and not row.path.startswith(prefix):
                    continue
                rel_to_base = row.path[len(prefix) :]
                if not rel_to_base:
                    continue
                if _match_glob(rel_to_base, pattern):
                    out.append(
                        {
                            "path": _to_virtual_abs(row.path),
                            "is_dir": False,
                            "size": row.byte_size,
                            "modified_at": _iso_ts(row.updated_at),
                        }
                    )
            return GlobResult(matches=out)
        except ValueError as exc:
            return GlobResult(error=str(exc))

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
    ) -> GrepResult:
        if not pattern:
            return GrepResult(matches=[])
        base_rel = _normalize_virtual_key(path or "/")
        if base_rel is None:
            return GrepResult(error=INVALID_PATH)
        rows = self._repo.list_by_prefix(self.agent_id, base_rel)
        prefix = f"{base_rel}/" if base_rel else ""
        matches: list[GrepMatch] = []
        for row in rows:
            if base_rel and row.path != base_rel and not row.path.startswith(prefix):
                continue
            rel_to_base = row.path[len(prefix) :] if row.path.startswith(prefix) else row.path
            if glob and not _match_glob(rel_to_base, glob):
                continue
            text = row.content_text
            if text is None:
                continue
            abs_path = _to_virtual_abs(row.path)
            for idx, line in enumerate(text.splitlines(), start=1):
                if pattern in line:
                    if max_count is not None and len(matches) >= max_count:
                        return GrepResult(matches=matches, truncated=True)
                    matches.append({"path": abs_path, "line": idx, "text": line})
        return GrepResult(matches=matches, truncated=False)


def backfill_source_workspaces_from_published_heads(services: SharedServices) -> dict[str, int]:
    """Idempotently populate ``agent_workspace_files`` from committed ``resource_source_heads``.

    Used during ``v36 -> v37`` upgrades so existing published source experts and workspace
    skills work immediately in containerless PG mode without opening Docker volumes.
    """
    import json

    repo = services.agent_workspace_file_repo
    repo.ensure_table()
    object_root = services.paths.root / "company-runtime-skills"
    if not object_root.is_dir():
        return {"experts_backfilled": 0, "files_backfilled": 0}

    policy = services.expert_assignment_repo.source()
    source_user_id = policy.get("source_user_id")
    if not source_user_id:
        return {"experts_backfilled": 0, "files_backfilled": 0}
    head = services.source_publication_repo.head(int(source_user_id))
    digest = head.get("manifest_sha256") if head else None
    if not digest:
        return {"experts_backfilled": 0, "files_backfilled": 0}

    try:
        raw_manifest = read_object(object_root, str(digest), limit=32 * 1024 * 1024)
        manifest_data = json.loads(raw_manifest)
    except (OSError, ValueError):
        return {"experts_backfilled": 0, "files_backfilled": 0}

    definitions = manifest_data.get("definitions") or {}
    skills = (manifest_data.get("catalog") or {}).get("skills") or []
    skills_by_agent: dict[str, list[dict[str, Any]]] = {}
    for skill in skills:
        if not isinstance(skill, dict) or skill.get("kind") != "workspace":
            continue
        owner_agent = str(skill.get("_agent_id") or "")
        if owner_agent and skill.get("_published_files"):
            skills_by_agent.setdefault(owner_agent, []).append(skill)

    was_clean = bool(head and head.get("published_revision") == head.get("dirty_revision"))
    experts_backfilled = 0
    files_backfilled = 0

    for agent_id, defn in definitions.items():
        if not isinstance(defn, dict):
            continue
        if services.agent_repo.get(agent_id) is None:
            continue
        if repo.count_for_agent(agent_id) > 0:
            continue

        batch: list[tuple[str, str | None, str | None, str | None, int]] = []
        defn_files = defn.get("files") or {}
        if isinstance(defn_files, dict):
            for name, text in defn_files.items():
                if isinstance(name, str) and isinstance(text, str):
                    batch.append(
                        (
                            name.lstrip("/"),
                            text,
                            None,
                            "text/markdown; charset=utf-8",
                            len(text.encode("utf-8")),
                        )
                    )

        presentation = defn.get("presentation")
        if isinstance(presentation, dict) and (
            presentation.get("task_examples") or presentation.get("welcome_message")
        ):
            manifest_json = json.dumps(presentation, ensure_ascii=False, indent=2) + "\n"
            batch.append(
                (
                    "manifest.json",
                    manifest_json,
                    None,
                    "application/json; charset=utf-8",
                    len(manifest_json.encode("utf-8")),
                )
            )

        avatar = defn.get("avatar")
        if isinstance(avatar, dict) and avatar.get("sha256"):
            media_type = str(avatar.get("media_type") or "image/png")
            ext = _AVATAR_EXT_BY_MEDIA_TYPE.get(media_type, "png")
            try:
                avatar_bytes = read_object(
                    object_root, str(avatar["sha256"]), limit=8 * 1024 * 1024
                )
            except (OSError, ValueError):
                avatar_bytes = None
            if avatar_bytes is not None:
                batch.append(
                    (f"avatar.{ext}", None, str(avatar["sha256"]), media_type, len(avatar_bytes))
                )

        for skill in skills_by_agent.get(agent_id, []):
            slug = str(skill.get("slug") or "").strip("/")
            if not slug:
                continue
            for entry in skill.get("_published_files") or []:
                rel_name = str(entry.get("path") or "").strip("/")
                file_sha = str(entry.get("sha256") or "")
                if not rel_name or not file_sha:
                    continue
                target_rel = f".octop/skills/{slug}/{rel_name}"
                try:
                    blob = read_object(object_root, file_sha, limit=MAX_WORKSPACE_FILE_BYTES)
                except (OSError, ValueError):
                    continue
                if len(blob) <= MAX_INLINE_TEXT_BYTES and b"\x00" not in blob:
                    try:
                        decoded = blob.decode("utf-8")
                    except UnicodeDecodeError:
                        batch.append(
                            (target_rel, None, file_sha, "application/octet-stream", len(blob))
                        )
                    else:
                        batch.append(
                            (target_rel, decoded, None, "text/plain; charset=utf-8", len(blob))
                        )
                else:
                    batch.append(
                        (target_rel, None, file_sha, "application/octet-stream", len(blob))
                    )

        boot_marker = "backfilled from published source snapshot\n"
        batch.append(
            (
                ".octop/.bootstrapped",
                boot_marker,
                None,
                "text/plain; charset=utf-8",
                len(boot_marker),
            )
        )
        repo.put_many(agent_id, batch)
        experts_backfilled += 1
        files_backfilled += len(batch)

    if experts_backfilled > 0 and was_clean and head is not None:
        # Backfilling the exact committed manifest must not mark the published head dirty.
        with services.db.transaction() as conn:
            conn.execute(
                "UPDATE resource_source_heads SET published_revision = dirty_revision "
                "WHERE user_id = ? AND manifest_sha256 = ?",
                (int(source_user_id), str(digest)),
            )

    return {
        "experts_backfilled": experts_backfilled,
        "files_backfilled": files_backfilled,
    }


def _should_skip_import_path(rel_posix: str) -> bool:
    parts = PurePosixPath(rel_posix).parts
    if not parts or any(p == ".." for p in parts):
        return True
    if any(p in _SKIPPED_IMPORT_DIRS for p in parts):
        return True
    basename = parts[-1]
    return basename in _SKIPPED_IMPORT_FILES or basename.startswith("memory.sqlite")


def import_legacy_workspace_source(
    services: SharedServices,
    agent_id: str,
    source_path: Path,
) -> dict[str, int]:
    """Import regular files from an archived ``octop_workspace_*.tar`` or directory into PG."""
    if services.agent_repo.get(agent_id) is None:
        raise ValueError(f"agent not found: {agent_id}")
    if not source_path.exists():
        raise FileNotFoundError(f"source path does not exist: {source_path}")

    repo = services.agent_workspace_file_repo
    repo.ensure_table()
    backend = PgWorkspaceBackend(
        agent_id=agent_id,
        repo=repo,
        object_root=services.paths.root / "company-runtime-skills",
    )

    imported = 0
    skipped = 0
    if source_path.is_dir():
        root = source_path.resolve()
        for entry in sorted(root.rglob("*")):
            if entry.is_symlink():
                skipped += 1
                continue
            if not entry.is_file():
                continue
            rel = entry.relative_to(root).as_posix()
            if _should_skip_import_path(rel):
                skipped += 1
                continue
            backend._put_bytes(rel, entry.read_bytes())
            imported += 1
    else:
        with tarfile.open(source_path, mode="r:*") as archive:
            for member in archive.getmembers():
                if not member.isreg():
                    if member.issym() or member.islnk():
                        skipped += 1
                    continue
                norm = _normalize_virtual_key(member.name)
                if not norm or _should_skip_import_path(norm):
                    skipped += 1
                    continue
                extracted = archive.extractfile(member)
                if extracted is None:
                    skipped += 1
                    continue
                backend._put_bytes(norm, extracted.read())
                imported += 1

    return {"files_imported": imported, "entries_skipped": skipped}
