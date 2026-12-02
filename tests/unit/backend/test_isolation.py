import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from octop.api.common.agent import assert_agent_access_row
from octop.config import DatabaseConfig, OctopConfig
from octop.infra.backend.isolation import (
    CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED,
    HOST_TOOLS,
    append_containerless_guidance,
    containerless_spec,
    external_sandbox_mcp_config,
    host_mcp,
    isolated_config,
    isolation_enabled,
)
from octop.infra.errors import OctopError
from octop.infra.utils.paths import PathLayout


def test_cannot_select_host_paths_or_credentials(monkeypatch):
    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    cfg = {
        "backend": {"type": "local_shell", "root_dir": "/"},
        "skills": ["/secret"],
        "acp": {"tool_enabled": True},
        "system_files_path": "../other",
        "memory": {"backend": {"type": "sqlite", "db_path": "/other/memory.sqlite"}},
    }
    safe = isolated_config(cfg)
    assert not {"backend", "skills", "acp"}.intersection(safe)
    assert safe["system_files_path"] == ".octop"
    assert safe["memory"]["backend"] == {"type": "sqlite"}
    pg_cfg = OctopConfig(database=DatabaseConfig(driver="postgresql", host="db", password="x"))
    pg_safe = isolated_config(cfg, config=pg_cfg)
    assert pg_safe["memory"]["backend"] == {"type": "postgres", "use_control_plane_dsn": True}
    assert cfg["memory"]["backend"]["db_path"] == "/other/memory.sqlite"
    assert host_mcp({"command": "sh"})
    assert host_mcp({"transport": "stdio"})
    assert not host_mcp({"transport": "streamable_http", "url": "https://example.test/mcp"})


def test_postgresql_config_enables_containerless_isolation_by_default(monkeypatch):
    monkeypatch.delenv("OCTOP_AGENT_ISOLATION", raising=False)
    monkeypatch.delenv("OCTOP_DATABASE_DRIVER", raising=False)
    monkeypatch.delenv("OCTOP_DATABASE_URL", raising=False)
    sqlite_cfg = OctopConfig(database=DatabaseConfig(driver="sqlite"))
    pg_cfg = OctopConfig(database=DatabaseConfig(driver="postgresql", host="db", password="x"))
    assert isolation_enabled(sqlite_cfg) is False
    assert isolation_enabled(pg_cfg) is True


def test_canonical_containerless_spec_rejects_mismatched_workspace(tmp_path: Path):
    paths = PathLayout(tmp_path.resolve())
    spec = containerless_spec(paths, "a", paths.agents_dir / "a")
    assert spec["type"] == "pg_workspace"
    assert spec["_octop_pg_workspace"] is True
    assert "volume" not in spec
    with pytest.raises(OctopError):
        containerless_spec(paths, "a", paths.agents_dir / "b")


@pytest.mark.skipif(os.name != "posix", reason="symlink semantics")
def test_symlink_workspace_is_rejected(tmp_path: Path):
    paths = PathLayout(tmp_path.resolve())
    paths.agents_dir.mkdir()
    (paths.agents_dir / "b").mkdir()
    (paths.agents_dir / "a").symlink_to(paths.agents_dir / "b")
    with pytest.raises(OctopError):
        containerless_spec(paths, "a", paths.agents_dir / "a")


def test_shared_expert_runtime_requires_private_instance(monkeypatch):
    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    row = SimpleNamespace(user_id=1, is_shared=1)
    with pytest.raises(OctopError):
        assert_agent_access_row(row, SimpleNamespace(id=2, is_admin=False))
    assert_agent_access_row(row, SimpleNamespace(id=1, is_admin=False))


def test_external_sandbox_mcp_hook_and_guidance(monkeypatch):
    monkeypatch.delenv("OCTOP_SANDBOX_MCP_URL", raising=False)
    monkeypatch.delenv("OCTOP_SANDBOX_MCP_TOKEN", raising=False)
    assert external_sandbox_mcp_config() == {}
    guided = append_containerless_guidance("You are a financial analyst.")
    assert "Octop Desktop Client" in guided
    assert append_containerless_guidance(guided) == guided

    monkeypatch.setenv("OCTOP_SANDBOX_MCP_URL", "http://sandbox-runner:9090/mcp")
    monkeypatch.setenv("OCTOP_SANDBOX_MCP_TOKEN", "secret-token")
    hook = external_sandbox_mcp_config()
    assert hook["sandbox_runner"]["transport"] == "streamable_http"
    assert hook["sandbox_runner"]["url"] == "http://sandbox-runner:9090/mcp"
    assert hook["sandbox_runner"]["headers"]["Authorization"] == "Bearer secret-token"
    assert append_containerless_guidance("You are a financial analyst.") == (
        "You are a financial analyst."
    )
    assert HOST_TOOLS.issubset(CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED)
    assert {"write_file", "edit_file", "delete_file"}.issubset(
        CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED
    )
