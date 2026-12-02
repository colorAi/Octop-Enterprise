"""Containerless server isolation policy and external sandbox-runner MCP hook.

Server-side personal Docker containers (``octop_private_*``) and named volumes
(``octop_workspace_*``) are retired. The control plane stores expert definitions
and skills in PostgreSQL and content-addressed objects. Personal turns run on
the desktop. Group mentions use the dedicated group expert executor.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.paths import PathLayout

if TYPE_CHECKING:
    from octop.config import OctopConfig

# Tools that touch the control-plane host process/filesystem or retired local shell.
HOST_TOOLS: frozenset[str] = frozenset(
    {
        "browser_use",
        "desktop_screenshot",
        "acp_runner",
        "read_env_file",
        "write_env_file",
        "execute",
        "bash",
    }
)

# Strip host tools when assembling restricted harness configurations.
CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED: frozenset[str] = HOST_TOOLS | frozenset(
    {"write_file", "edit_file", "delete_file"}
)

_ISOLATION_TRUTHY = frozenset(
    {"containerless", "pg", "postgres", "postgresql", "1", "true", "docker"}
)

_CONTAINERLESS_GUIDANCE = (
    "\n\n[Enterprise Containerless Runtime]\n"
    "Personal expert conversations, local project files, and command execution belong in "
    "the Octop Desktop Client. Direct employees there for these tasks."
)


def isolation_enabled(config: OctopConfig | None = None) -> bool:
    """True when server containerless isolation is active.

    Automatically enabled on PostgreSQL server deployments, or when
    ``OCTOP_AGENT_ISOLATION`` is explicitly set to ``containerless`` (or legacy ``docker``).
    """
    raw = os.environ.get("OCTOP_AGENT_ISOLATION", "").strip().lower()
    if raw in _ISOLATION_TRUTHY:
        return True
    if config is None:
        from octop.config import load_config

        config = load_config(PathLayout.from_env().config, write_defaults=False)
    return config.database.is_postgresql


def require_personal_server_execution(config: OctopConfig | None = None) -> None:
    """Enterprise personal turns run on the employee device, including for admins."""
    if isolation_enabled(config) is True:
        raise OctopError.localized(ErrorCode.PERSONAL_EXPERT_DESKTOP_ONLY)


def host_mcp(spec: Any) -> bool:
    """True when an MCP server spec spawns a local stdio subprocess."""
    return isinstance(spec, dict) and (
        spec.get("transport") == "stdio" or bool(spec.get("command"))
    )


def isolated_config(cfg: dict[str, Any], *, config: OctopConfig | None = None) -> dict[str, Any]:
    """Strip host-path and host-runner overrides from an agent config dict."""
    if not isolation_enabled(config):
        return cfg
    out = {
        key: value
        for key, value in cfg.items()
        if key not in {"skills", "acp", "system_files_path", "backend"}
    }
    out["system_files_path"] = ".octop"
    if isinstance(out.get("memory"), dict):
        out["memory"] = {key: value for key, value in out["memory"].items() if key != "backend"}
        prior = cfg["memory"].get("backend")
        if isinstance(prior, dict) and prior.get("type") in {"postgres", "sqlite"}:
            if config is None:
                from octop.config import load_config

                config = load_config(PathLayout.from_env().config, write_defaults=False)
            if config.database.is_postgresql:
                out["memory"]["backend"] = {"type": "postgres", "use_control_plane_dsn": True}
            elif prior.get("type") == "sqlite":
                out["memory"]["backend"] = {"type": "sqlite"}
    return out


def containerless_spec(
    paths: PathLayout, agent_id: str, workspace: Path | None = None
) -> dict[str, Any]:
    """Return the canonical PG-backed containerless workspace spec for *agent_id*."""
    expected = paths.agents_dir / agent_id
    if workspace is not None and (
        expected.is_symlink() or workspace.resolve() != expected.resolve()
    ):
        raise OctopError(
            ErrorCode.WORKSPACE_ROOT_RESTRICTED,
            "containerless agents require their own canonical workspace identifier",
        )
    return {
        "type": "pg_workspace",
        "_octop_pg_workspace": True,
        "agent_id": agent_id,
        "workspace_path": str(expected.absolute()),
    }


# Backward-compatible alias for internal callers expecting ``isolated_spec``.
def isolated_spec(
    paths: PathLayout,
    agent_id: str,
    workspace: Path,
    *,
    instance_key: str = "",
) -> dict[str, Any]:
    del instance_key
    return containerless_spec(paths, agent_id, workspace)


def external_sandbox_mcp_config() -> dict[str, dict[str, Any]]:
    """Optional extension hook for an external HTTP ``sandbox-runner`` MCP service.

    Operators may set ``OCTOP_SANDBOX_MCP_URL`` (and optional ``OCTOP_SANDBOX_MCP_TOKEN``)
    to attach a remote sandbox execution service without mounting ``/var/run/docker.sock``.
    """
    url = os.environ.get("OCTOP_SANDBOX_MCP_URL", "").strip()
    if not url:
        return {}
    headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
    token = os.environ.get("OCTOP_SANDBOX_MCP_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return {
        "sandbox_runner": {
            "transport": "streamable_http",
            "url": url,
            "headers": headers,
        }
    }


def append_containerless_guidance(system_prompt: str | None) -> str:
    """Append lightweight containerless runtime instructions when no remote sandbox MCP is set."""
    base = (system_prompt or "").strip()
    if external_sandbox_mcp_config():
        return base
    if "[Enterprise Containerless Runtime]" in base:
        return base
    return f"{base}{_CONTAINERLESS_GUIDANCE}" if base else _CONTAINERLESS_GUIDANCE.strip()
