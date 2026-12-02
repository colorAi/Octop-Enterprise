"""Safe local workspace and composite backends with standard workspace tools."""

from __future__ import annotations

import asyncio
import fnmatch
import os
import posixpath
import re
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NotRequired, Protocol

from langchain_core.tools import InjectedToolArg, ToolException, tool
from typing_extensions import TypedDict

from octop.engine.resilience import OFFLOAD_THRESHOLD_BYTES

DEFAULT_GREP_TIMEOUT = 15
_MAX_FILE_BYTES_DEFAULT = 10 * 1024 * 1024
_MAX_LINE_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_VIRTUAL_FS_PREFIXES_POSIX = ("/proc", "/sys", "/dev")
_VIRTUAL_FS_NAMES = frozenset({"proc", "sys", "dev"})
_PLAN_FILENAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,120}\.md")
_PLAN_DIRECTORY: ContextVar[Path | None] = ContextVar("octop_plan_directory", default=None)


class FileInfo(TypedDict):
    path: str
    is_dir: NotRequired[bool]
    size: NotRequired[int]
    modified_at: NotRequired[str]


class ContextLine(TypedDict):
    line: int
    text: str


class GrepMatch(TypedDict):
    path: str
    line: int
    text: str


class FileData(TypedDict):
    content: str
    encoding: str


@dataclass
class ReadResult:
    error: str | None = None
    file_data: FileData | None = None
    total_lines: int | None = None
    start_line: int | None = None
    end_line: int | None = None
    next_offset: int | None = None


@dataclass
class WriteResult:
    error: str | None = None
    path: str | None = None


@dataclass
class EditResult:
    error: str | None = None
    path: str | None = None
    occurrences: int | None = None


@dataclass
class DeleteResult:
    error: str | None = None
    path: str | None = None


@dataclass
class LsResult:
    error: str | None = None
    entries: list[FileInfo] | None = None


@dataclass
class GrepResult:
    error: str | None = None
    matches: list[GrepMatch] | None = None
    truncated: bool = False


@dataclass
class GlobResult:
    error: str | None = None
    matches: list[FileInfo] | None = None
    truncated: bool = False


@dataclass
class ExecuteResponse:
    output: str = ""
    exit_code: int | None = 0
    truncated: bool = False


@dataclass
class FileDownloadResponse:
    path: str
    content: bytes | None = None
    error: str | None = None


@dataclass
class FileUploadResponse:
    path: str
    error: str | None = None


class WorkspaceBackendProtocol(Protocol):
    def ls_info(self, path: str = ".") -> list[FileInfo]: ...

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> str: ...

    def write(self, file_path: str, content: str) -> WriteResult: ...

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult: ...

    def glob_info(self, pattern: str, path: str = ".") -> list[FileInfo]: ...

    def grep_raw(
        self, pattern: str, path: str | None = None, glob: str | None = None
    ) -> list[GrepMatch] | str: ...

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse: ...

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse: ...


def _posix_logical_path(path: Path) -> str:
    text = path.as_posix()
    if text == "/private" or text.startswith("/private/"):
        return text[len("/private") :] or "/"
    return text


def is_virtual_fs_path(path: Path) -> bool:
    """True for POSIX ``/proc``, ``/sys``, ``/dev`` (including macOS ``/private`` aliases)."""
    if os.name != "posix":
        return False
    text = _posix_logical_path(path)
    return any(
        text == prefix or text.startswith(f"{prefix}/") for prefix in _VIRTUAL_FS_PREFIXES_POSIX
    )


class LocalWorkspaceBackend:
    """Path-jailed local filesystem and shell backend replacing ``HarnessLocalShellBackend``."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        workspace_dir: str | Path | None = None,
        virtual_mode: bool = True,
        read_only: bool = False,
        inherit_env: bool = False,
        env: dict[str, str] | None = None,
        timeout: int = 120,
        max_output_bytes: int = 128_000,
        max_file_size_mb: int = 10,
    ) -> None:
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.cwd = str(self.root_dir)
        self._workspace_dir = (
            Path(workspace_dir).expanduser().resolve()
            if workspace_dir is not None
            else self.root_dir
        )
        self.virtual_mode = virtual_mode
        self.read_only = read_only
        self._inherit_env = inherit_env
        self._extra_env = dict(env or {})
        self._default_timeout = timeout
        self._max_output_bytes = max_output_bytes
        self._max_file_bytes = max(1, max_file_size_mb) * 1024 * 1024
        self._env: dict[str, str] = dict(os.environ) if inherit_env else {}
        self._env.update(self._extra_env)

    def _within_root(self, candidate: Path) -> Path | None:
        """Return *candidate*'s resolved path only if it stays inside ``self.root_dir``."""
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if not resolved.is_relative_to(self.root_dir):
            return None
        return resolved

    def _resolve_path(self, key: str) -> Path:
        raw = str(key or ".").strip() or "."
        root = self.root_dir
        if ".." in Path(raw.replace("\\", "/")).parts:
            candidate = (root / raw.lstrip("/")).resolve()
            if not candidate.is_relative_to(root):
                raise ValueError(f"Path escapes workspace root: {key}")
            return candidate
        if raw in {".", "/"}:
            return root
        if raw.startswith("/"):
            if self.virtual_mode:
                candidate = (root / raw.lstrip("/")).resolve()
                if not candidate.is_relative_to(root):
                    raise ValueError(f"Path escapes workspace root: {key}")
                return candidate
            native = Path(raw).expanduser().resolve()
            if native.is_relative_to(root):
                return native
            raise ValueError(f"Path escapes workspace root: {key}")
        candidate = (root / raw).resolve()
        if not candidate.is_relative_to(root):
            raise ValueError(f"Path escapes workspace root: {key}")
        return candidate

    def _display_path(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.root_dir).as_posix()
        except ValueError:
            try:
                rel = path.resolve().relative_to(self.root_dir).as_posix()
            except ValueError:
                return path.as_posix()
        if not rel or rel == ".":
            return "/"
        return "/" + rel if self.virtual_mode else rel

    def ls_info(self, path: str = ".") -> list[FileInfo]:
        try:
            target = self._resolve_path(path)
        except ValueError:
            return []
        resolved_target = self._within_root(target)
        if resolved_target is None:
            return []
        if resolved_target.is_file():
            st = resolved_target.stat()
            return [
                FileInfo(
                    path=self._display_path(resolved_target),
                    is_dir=False,
                    size=st.st_size,
                    modified_at=datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
                )
            ]
        entries: list[FileInfo] = []
        try:
            children = sorted(resolved_target.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        for child in children:
            resolved_child = self._within_root(child)
            if resolved_child is None:
                continue
            try:
                st = resolved_child.stat()
            except OSError:
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            info: FileInfo = {
                "path": self._display_path(child) + ("/" if is_dir else ""),
                "is_dir": is_dir,
                "size": 0 if is_dir else st.st_size,
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
            }
            entries.append(info)
        return entries

    async def als_info(self, path: str = ".") -> list[FileInfo]:
        return await asyncio.to_thread(self.ls_info, path)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> str:
        try:
            target = self._resolve_path(file_path)
        except ValueError as exc:
            return f"Error: {exc}"
        resolved = self._within_root(target)
        if resolved is None:
            return f"Error: File '{file_path}' not found"
        if resolved.is_dir():
            return f"Error: '{file_path}' is a directory"
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"Error reading file '{file_path}': {exc}"
        lines = text.splitlines()
        start = max(0, int(offset))
        count = max(1, int(limit))
        window = lines[start : start + count]
        if not window:
            return ""
        return "\n".join(f"{idx:6d}\t{line}" for idx, line in enumerate(window, start=start + 1))

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> str:
        return await asyncio.to_thread(self.read, file_path, offset, limit)

    def read_page(
        self, file_path: str, offset: int, limit: int, byte_offset: int | None, budget: int
    ) -> str:
        target = self._resolve_path(file_path)
        if not target.is_file():
            raise ValueError("Expected a regular file")
        with target.open("rb") as stream:
            if byte_offset is not None:
                stream.seek(byte_offset)
            else:
                for _ in range(max(0, offset)):
                    # Skip whole lines without allocating an arbitrarily long one.
                    chunk = stream.readline(_READ_CHUNK_BYTES)
                    while chunk and not chunk.endswith(b"\n"):
                        chunk = stream.readline(_READ_CHUNK_BYTES)
                    if not chunk:
                        return ""
            start = stream.tell()
            raw = stream.read(budget + 1)
        if byte_offset is None:
            raw = b"".join(raw.splitlines(keepends=True)[: max(1, limit)])
            if len(raw) <= budget:
                numbered = "\n".join(
                    f"{i:6d}\t{line}"
                    for i, line in enumerate(raw.decode().splitlines(), max(0, offset) + 1)
                )
                if len(numbered.encode()) <= budget:
                    return numbered
        if len(raw) <= budget:
            return raw.decode()
        # The cursor is an absolute byte position in the stored UTF-8 file.
        stop = budget - len(f"\n[next_byte_offset={start + budget}]")
        if stop < 4:
            raise ValueError("Page budget is too small for a UTF-8 character and cursor")
        while stop > 0 and raw[stop] & 0xC0 == 0x80:
            stop -= 1
        if stop == 0:
            raise ValueError("Expected UTF-8 text at the requested byte offset")
        return raw[:stop].decode() + f"\n[next_byte_offset={start + stop}]"

    def _write_target(self, file_path: str) -> Path:
        target = self._resolve_path(file_path)
        plans = _PLAN_DIRECTORY.get()
        if plans is not None and (
            target.parent != plans or not _PLAN_FILENAME.fullmatch(target.name)
        ):
            raise ValueError("Plan mode may only write plans/<ascii-slug>.md")
        return target

    @staticmethod
    def _write_text(target: Path, content: str) -> None:
        plans = _PLAN_DIRECTORY.get()
        if plans is None:
            target.write_text(content, encoding="utf-8")
            return
        # Pin the directory where supported. Open without truncating, then check
        # the actual file handle before changing any bytes (also on Windows).
        if plans.resolve(strict=True) != plans:
            raise ValueError("Plan directory changed")
        directory_fd = None
        if os.open in os.supports_dir_fd:
            directory_fd = os.open(plans, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            fd = os.open(
                target if directory_fd is None else target.name, flags, 0o666, dir_fd=directory_fd
            )
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or target.resolve(strict=True) != target
                    or not os.path.samestat(info, target.stat())
                ):
                    raise ValueError("Plan file changed or has multiple links")
                output.truncate(0)
                output.write(content)
        finally:
            if directory_fd is not None:
                os.close(directory_fd)

    def write(self, file_path: str, content: str) -> WriteResult:
        if self.read_only:
            return WriteResult(error="Workspace mount is read-only")
        try:
            target = self._write_target(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._write_text(target, content)
            return WriteResult(path=self._display_path(target))
        except (OSError, ValueError, RuntimeError) as exc:
            return WriteResult(error=str(exc))

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return await asyncio.to_thread(self.write, file_path, content)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        if self.read_only:
            return EditResult(error="Workspace mount is read-only")
        try:
            target = self._write_target(file_path)
        except (OSError, ValueError, RuntimeError) as exc:
            return EditResult(error=str(exc))
        resolved = self._within_root(target)
        if resolved is None or not resolved.is_file():
            return EditResult(error=f"File '{file_path}' not found")
        try:
            original = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            return EditResult(error=str(exc))
        if not old_string:
            return EditResult(error="old_string must be non-empty")
        count = original.count(old_string)
        if count == 0:
            return EditResult(error=f"old_string not found in '{file_path}'")
        if count > 1 and not replace_all:
            return EditResult(
                error=f"old_string appears {count} times in '{file_path}'; set replace_all=True or provide more context"
            )
        updated = (
            original.replace(old_string, new_string)
            if replace_all
            else original.replace(old_string, new_string, 1)
        )
        try:
            self._write_text(target, updated)
        except (OSError, ValueError, RuntimeError) as exc:
            return EditResult(error=str(exc))
        return EditResult(
            path=self._display_path(resolved), occurrences=count if replace_all else 1
        )

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return await asyncio.to_thread(self.edit, file_path, old_string, new_string, replace_all)

    def glob_info(self, pattern: str, path: str = ".") -> list[FileInfo]:
        try:
            base = self._resolve_path(path)
        except ValueError:
            return []
        resolved_base = self._within_root(base)
        if resolved_base is None or not resolved_base.is_dir():
            return []
        normalized = pattern.lstrip("/")
        matches: list[FileInfo] = []
        for root_walk, dirnames, filenames in os.walk(resolved_base, followlinks=False):
            walk_path = Path(root_walk)
            if is_virtual_fs_path(walk_path) or self._within_root(walk_path) is None:
                dirnames[:] = []
                continue
            safe_dirs: list[str] = []
            for d in sorted(dirnames):
                child_dir = walk_path / d
                if child_dir.is_symlink():
                    continue
                resolved_dir = self._within_root(child_dir)
                if resolved_dir is None or is_virtual_fs_path(resolved_dir):
                    continue
                safe_dirs.append(d)
                rel_dir = child_dir.relative_to(resolved_base).as_posix()
                if fnmatch.fnmatch(rel_dir, normalized) or fnmatch.fnmatch(d, normalized):
                    matches.append(
                        {
                            "path": self._display_path(child_dir),
                            "is_dir": True,
                            "size": 0,
                        }
                    )
            dirnames[:] = safe_dirs
            for fname in sorted(filenames):
                candidate = walk_path / fname
                resolved = self._within_root(candidate)
                if resolved is None or is_virtual_fs_path(resolved):
                    continue
                try:
                    rel = candidate.relative_to(resolved_base).as_posix()
                except ValueError:
                    continue
                if fnmatch.fnmatch(rel, normalized) or fnmatch.fnmatch(fname, normalized):
                    try:
                        st = resolved.stat()
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(st.st_mode)
                    matches.append(
                        {
                            "path": self._display_path(candidate),
                            "is_dir": is_dir,
                            "size": 0 if is_dir else st.st_size,
                        }
                    )
        return matches

    async def aglob_info(self, pattern: str, path: str = ".") -> list[FileInfo]:
        return await asyncio.to_thread(self.glob_info, pattern, path)

    def _python_search(
        self,
        pattern: str,
        base_full: Path,
        include_glob: str | None = None,
    ) -> tuple[dict[str, list[tuple[int, str]]], bool, str | None]:
        """Bounded literal search skipping POSIX virtual filesystems, symlinks escaping root, and oversized files."""
        results: dict[str, list[tuple[int, str]]] = {}
        truncated = False
        deadline = time.monotonic() + DEFAULT_GREP_TIMEOUT
        try:
            regex = re.compile(re.escape(pattern))
        except re.error as exc:
            return results, False, f"Invalid pattern: {exc}"

        resolved_base = self._within_root(base_full)
        if resolved_base is None:
            return results, False, f"Path escapes workspace root: {base_full}"

        if resolved_base.is_file():
            files_iter: Sequence[Path] = [resolved_base]
        else:
            collected: list[Path] = []
            for root_walk, dirnames, filenames in os.walk(resolved_base, followlinks=False):
                walk_path = Path(root_walk)
                if is_virtual_fs_path(walk_path) or self._within_root(walk_path) is None:
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _VIRTUAL_FS_NAMES
                    and not (walk_path / d).is_symlink()
                    and not is_virtual_fs_path(walk_path / d)
                    and self._within_root(walk_path / d) is not None
                ]
                for fname in sorted(filenames):
                    fpath = walk_path / fname
                    if include_glob and not fnmatch.fnmatch(fname, include_glob):
                        continue
                    collected.append(fpath)
            files_iter = collected

        for candidate in files_iter:
            if time.monotonic() >= deadline:
                truncated = True
                break
            resolved = self._within_root(candidate)
            if resolved is None or is_virtual_fs_path(resolved):
                continue
            try:
                st = resolved.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > self._max_file_bytes:
                continue
            try:
                with resolved.open("rb") as stream:
                    raw = stream.read(self._max_file_bytes + 1)
            except OSError:
                continue
            if len(raw) > self._max_file_bytes or b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", errors="replace")
            display = self._display_path(candidate)
            for line_no, line in enumerate(text.splitlines(), start=1):
                if len(line.encode("utf-8", errors="ignore")) > _MAX_LINE_BYTES:
                    continue
                if regex.search(line):
                    results.setdefault(display, []).append((line_no, line))
        return results, truncated, None

    def grep_raw(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
    ) -> list[GrepMatch] | str:
        try:
            base = self._resolve_path(path or ".")
        except ValueError as exc:
            return f"Error: {exc}"
        if not base.exists():
            return f"Error: Path '{path}' not found"
        results, _truncated, error = self._python_search(pattern, base, glob)
        if error:
            return f"Error: {error}"
        matches: list[GrepMatch] = []
        for file_path, hits in results.items():
            for line_no, text in hits:
                matches.append({"path": file_path, "line": line_no, "text": text})
        return matches

    async def agrep_raw(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
    ) -> list[GrepMatch] | str:
        return await asyncio.to_thread(self.grep_raw, pattern, path, glob)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        if self.read_only:
            return ExecuteResponse(
                output="Error: Workspace mount is read-only",
                exit_code=1,
                truncated=False,
            )
        effective = timeout if timeout is not None else self._default_timeout
        if effective <= 0:
            return ExecuteResponse(
                output=f"Error: timeout must be positive, got {effective}",
                exit_code=1,
                truncated=False,
            )
        try:
            completed = subprocess.run(
                command,
                shell=True,
                check=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=effective,
                env=self._env,
                cwd=str(self._workspace_dir),
            )
            combined = completed.stdout + (
                ("\n" if completed.stdout and completed.stderr else "") + completed.stderr
            )
            truncated = len(combined.encode("utf-8", errors="ignore")) > self._max_output_bytes
            if truncated:
                combined = combined[: self._max_output_bytes] + "\n... [output truncated]"
            return ExecuteResponse(
                output=combined,
                exit_code=completed.returncode,
                truncated=truncated,
            )
        except subprocess.TimeoutExpired:
            return ExecuteResponse(
                output=f"Error: Command timed out after {effective} seconds.",
                exit_code=124,
                truncated=False,
            )
        except Exception as exc:
            return ExecuteResponse(
                output=f"Error executing command ({type(exc).__name__}): {exc}",
                exit_code=1,
                truncated=False,
            )

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return await asyncio.to_thread(self.execute, command, timeout=timeout)

    async def shutdown(self) -> None:
        return None


class CompositeWorkspaceBackend:
    """Route virtual prefixes (``/.runtime/``, ``/company-skills/``) onto mounted backends."""

    def __init__(
        self,
        default: Any,
        *,
        routes: dict[str, Any] | None = None,
        artifacts_root: str = "/.runtime/",
    ) -> None:
        self.default = default
        self.routes = dict(routes or {})
        self.artifacts_root = artifacts_root
        self._sorted_routes = sorted(
            self.routes.items(), key=lambda item: len(item[0]), reverse=True
        )

    def _route(self, path: str) -> tuple[Any, str]:
        raw = str(path or "").strip()
        if not raw:
            return self.default, path
        normalized = posixpath.normpath("/" + raw.replace("\\", "/").lstrip("/"))
        for prefix, backend in self._sorted_routes:
            clean_prefix = posixpath.normpath("/" + prefix.replace("\\", "/").strip("/"))
            if normalized == clean_prefix or normalized.startswith(clean_prefix + "/"):
                remainder = normalized[len(clean_prefix) :]
                return backend, remainder or "/"
        return self.default, path

    def ls_info(self, path: str = ".") -> list[FileInfo]:
        backend, sub = self._route(path)
        return list(backend.ls_info(sub))

    async def als_info(self, path: str = ".") -> list[FileInfo]:
        return await asyncio.to_thread(self.ls_info, path)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> str:
        backend, sub = self._route(file_path)
        return str(backend.read(sub, offset=offset, limit=limit))

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> str:
        return await asyncio.to_thread(self.read, file_path, offset, limit)

    def read_page(
        self, file_path: str, offset: int, limit: int, byte_offset: int | None, budget: int
    ) -> str:
        backend, sub = self._route(file_path)
        return str(backend.read_page(sub, offset, limit, byte_offset, budget))

    def write(self, file_path: str, content: str) -> WriteResult:
        backend, sub = self._route(file_path)
        res: WriteResult = backend.write(sub, content)
        return res

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return await asyncio.to_thread(self.write, file_path, content)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        backend, sub = self._route(file_path)
        res: EditResult = backend.edit(sub, old_string, new_string, replace_all)
        return res

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return await asyncio.to_thread(self.edit, file_path, old_string, new_string, replace_all)

    def glob_info(self, pattern: str, path: str = ".") -> list[FileInfo]:
        backend, sub = self._route(path)
        return list(backend.glob_info(pattern, path=sub))

    async def aglob_info(self, pattern: str, path: str = ".") -> list[FileInfo]:
        return await asyncio.to_thread(self.glob_info, pattern, path)

    def grep_raw(
        self, pattern: str, path: str | None = None, glob: str | None = None
    ) -> list[GrepMatch] | str:
        if path:
            backend, sub = self._route(path)
            result: list[GrepMatch] | str = backend.grep_raw(pattern, path=sub, glob=glob)
            return result
        default_result: list[GrepMatch] | str = self.default.grep_raw(pattern, path=path, glob=glob)
        return default_result

    async def agrep_raw(
        self, pattern: str, path: str | None = None, glob: str | None = None
    ) -> list[GrepMatch] | str:
        return await asyncio.to_thread(self.grep_raw, pattern, path, glob)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        res: ExecuteResponse = self.default.execute(command, timeout=timeout)
        return res

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        res: ExecuteResponse = await self.default.aexecute(command, timeout=timeout)
        return res

    async def shutdown(self) -> None:
        close = getattr(self.default, "shutdown", None)
        if callable(close):
            await close()
        for backend in self.routes.values():
            sub_close = getattr(backend, "shutdown", None)
            if callable(sub_close):
                await sub_close()


def build_workspace_tools(
    backend: Any,
    *,
    todos_sink: Callable[[list[dict[str, Any]]], None] | None = None,
) -> list[Any]:
    """Build standard file, search, shell, todo, and time tools bound to *backend*."""

    @tool
    async def ls(path: str = "/") -> str:
        """List files and subdirectories in the workspace path."""
        entries = await backend.als_info(path)
        if not entries:
            return "(empty directory)"
        lines = []
        for entry in entries:
            kind = "dir" if entry.get("is_dir") else f"{entry.get('size', 0)}B"
            lines.append(f"{entry['path']} ({kind})")
        return "\n".join(lines)

    @tool
    async def read_file(
        file_path: str,
        offset: int = 0,
        limit: int = 2000,
        byte_offset: int | None = None,
        page_bytes: Annotated[int | None, InjectedToolArg] = None,
    ) -> str:
        """Read numbered lines, or raw UTF-8 from byte_offset. Continue a page at next_byte_offset."""
        if byte_offset is not None or page_bytes is not None:
            budget = OFFLOAD_THRESHOLD_BYTES
            if page_bytes is not None:
                budget = min(page_bytes, budget)
            if budget < 1 or (byte_offset is not None and byte_offset < 0):
                raise ToolException("Page size must be positive and byte offset nonnegative")
            return str(
                await asyncio.to_thread(
                    backend.read_page, file_path, offset, limit, byte_offset, budget
                )
            )
        return str(await backend.aread(file_path, offset=offset, limit=limit))

    @tool
    async def write_file(file_path: str, content: str) -> str:
        """Write UTF-8 text content to a file inside the workspace."""
        result = await backend.awrite(file_path, content)
        if result.error:
            raise ToolException(result.error)
        return f"Wrote {result.path or file_path}"

    @tool
    async def edit_file(
        file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> str:
        """Replace occurrences of ``old_string`` with ``new_string`` in a file."""
        result = await backend.aedit(file_path, old_string, new_string, replace_all=replace_all)
        if result.error:
            raise ToolException(result.error)
        return f"Updated {result.path or file_path} ({result.occurrences or 1} replacement(s))"

    @tool
    async def glob(pattern: str, path: str = "/") -> str:
        """Find files matching a glob pattern inside the workspace."""
        matches = await backend.aglob_info(pattern, path=path)
        if not matches:
            return "(no matching files)"
        return "\n".join(item["path"] for item in matches[:500])

    @tool
    async def grep(pattern: str, path: str | None = None, glob: str | None = None) -> str:
        """Search workspace files for literal substring matches."""
        matches = await backend.agrep_raw(pattern, path=path, glob=glob)
        if isinstance(matches, str):
            return matches
        if not matches:
            return "(no matches found)"
        return "\n".join(f"{m['path']}:{m['line']}: {m['text']}" for m in matches[:200])

    @tool
    async def execute(command: str, timeout: int | None = None) -> str:
        """Execute a shell command in the local workspace directory."""
        result = await backend.aexecute(command, timeout=timeout)
        header = f"[exit_code={result.exit_code}]"
        if result.truncated:
            header += " [truncated]"
        output = result.output or ""
        formatted = f"{header}\n{output}" if output else header
        if result.exit_code is not None and result.exit_code != 0:
            raise ToolException(formatted)
        return formatted

    @tool
    def write_todos(todos: list[dict[str, Any]]) -> str:
        """Update the structured task plan list."""
        if todos_sink is not None:
            todos_sink(todos)
        return f"Updated {len(todos)} todo item(s)."

    @tool
    def current_time() -> str:
        """Return the current local and UTC ISO timestamps."""
        now_utc = datetime.now(UTC)
        now_local = datetime.now().astimezone()
        return f"local={now_local.isoformat()} utc={now_utc.isoformat()}"

    return [ls, read_file, write_file, edit_file, glob, grep, execute, write_todos, current_time]
