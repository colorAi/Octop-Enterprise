from pathlib import Path

import pytest
from octop_harness.backends.workspace import BackendWorkspace

from octop.config import OctopConfig
from octop.infra.backend.context_snapshot import CONTEXT_FILES, snapshot_context_workspace
from octop.infra.backend.pg_workspace import PgWorkspaceBackend
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.utils.paths import PathLayout


@pytest.fixture
def pg_workspace(tmp_path: Path):
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    services = build_shared_services(db=db, paths=PathLayout(tmp_path), config=OctopConfig())
    services.agent_repo.create(agent_id="expert", user_id=None, name="Expert")
    services.agent_workspace_file_repo.ensure_table()
    backend = PgWorkspaceBackend(
        agent_id="expert",
        repo=services.agent_workspace_file_repo,
        object_root=services.paths.root / "company-runtime-skills",
    )
    workspace = BackendWorkspace(
        backend,
        services.paths.agents_dir / "expert",
        system_files_path=".octop",
    )
    yield services, workspace
    db.close()


@pytest.mark.asyncio
async def test_snapshot_context_workspace_reads_only_bounded_context_files(pg_workspace) -> None:
    services, workspace = pg_workspace
    services.agent_workspace_file_repo.put_text("expert", "USER.md", "employee context")
    services.agent_workspace_file_repo.put_text("expert", "SOUL.md", "expert soul")
    services.agent_workspace_file_repo.put_text("expert", "SECRET.txt", "do not snapshot")

    snap = snapshot_context_workspace(workspace)
    assert set(CONTEXT_FILES) == {"AGENTS.md", "SOUL.md", "USER.md", "MEMORY.md"}
    assert await snap.aread_text("USER.md") == "employee context"
    assert await snap.aread_text("SOUL.md") == "expert soul"
    assert await snap.aread_text("MEMORY.md") is None
    assert await snap.aread_text("SECRET.txt") is None
    assert snap.materialize_local("USER.md") is None


@pytest.mark.asyncio
async def test_new_expert_without_context_files_returns_empty_snapshot(pg_workspace) -> None:
    _, workspace = pg_workspace
    snap = snapshot_context_workspace(workspace)
    assert await snap.aread_text("USER.md") is None
    assert await snap.aread_text("SOUL.md") is None


def test_snapshot_context_workspace_rejects_oversized_content(pg_workspace) -> None:
    services, workspace = pg_workspace
    services.agent_workspace_file_repo.put_text("expert", "USER.md", "x" * 262145)
    with pytest.raises(ValueError, match="expert_context_too_large"):
        snapshot_context_workspace(workspace)
