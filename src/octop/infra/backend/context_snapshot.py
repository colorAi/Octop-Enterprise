"""Read fixed context files from a containerless workspace without starting a tool runtime."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from deepagents.backends.protocol import BackendProtocol, ReadResult
from octop_harness.backends.workspace import BackendWorkspace

CONTEXT_FILES = frozenset({"AGENTS.md", "SOUL.md", "USER.md", "MEMORY.md"})
_LIMIT = 262144


class _ContextBackend(BackendProtocol):
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def read(self, file_path: str, offset: int = 0, limit: int = _LIMIT) -> ReadResult:
        key = str(PurePosixPath(file_path))
        if key.startswith("/context/"):
            key = key.removeprefix("/context/")
        else:
            key = key.removeprefix("/")
        content = self.files.get(key)
        if content is None:
            return ReadResult(error="file_not_found")
        return ReadResult(
            file_data={"content": content[offset : offset + limit], "encoding": "utf-8"}
        )


class _ContextWorkspace(BackendWorkspace):
    def materialize_local(self, path: str, *, map_system_paths: bool = True) -> Any:
        del path, map_system_paths
        return None


def snapshot_context_workspace(workspace: BackendWorkspace) -> BackendWorkspace:
    """Capture bounded ``CONTEXT_FILES`` from *workspace* into an immutable read-only view."""
    files: dict[str, str] = {}
    for name in sorted(CONTEXT_FILES):
        text = workspace.read_text(name, limit=_LIMIT + 1)
        if text is None:
            continue
        if len(text) > _LIMIT:
            raise ValueError("expert_context_too_large")
        files[name] = text
    return _ContextWorkspace(_ContextBackend(files), "/context")
