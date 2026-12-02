"""A desktop identity and its editable definition do not need a server-side executor."""

import os
import uuid
from types import SimpleNamespace

import pytest
from tests.support.postgresql import requires_postgresql

from octop.config import DatabaseConfig, OctopConfig
from octop.infra.agents.experts.published_creation import publish_agent_expert, unpublish_expert
from octop.infra.agents.manager import AgentCreateSpec, AgentManager
from octop.infra.company_runtime.skills import snapshot_workspace_skills
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.services import build_shared_services
from octop.infra.errors import OctopError
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.users.employee_resources import EmployeeResources
from octop.infra.users.identity import User
from octop.infra.utils.paths import PathLayout


@requires_postgresql
@pytest.mark.postgresql
async def test_source_definition_stays_editable_across_cold_boot_without_personal_executor(
    tmp_path,
):
    url = os.environ["OCTOP_TEST_DATABASE_URL"]
    config = OctopConfig(database=DatabaseConfig(driver="postgresql", url=url))
    db = PostgresPool(url)
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=config)
    manager = AgentManager(repos=services.repos, paths=paths, config=config)
    owner = services.user_repo.create(username=f"source_{uuid.uuid4().hex}", role="admin")
    admin = User(owner, "publisher", "admin", None)
    agent_id = "s" + uuid.uuid4().hex
    resources = EmployeeResources(
        SimpleNamespace(
            services=services, config=config, app_runtime=SimpleNamespace(agent_registry=manager)
        )
    )

    package_id = uuid.uuid4().hex
    services.skill_package_repo.create(id=package_id, name=package_id, created_by=admin.username)

    async def seed(row, workspace):
        await workspace.aupload_many(
            [
                ("SOUL.md", b"Role from administrator"),
                ("skills/report/SKILL.md", b"---\nname: report\ndescription: Reports\n---\nReport"),
            ]
        )

    try:
        await manager.boot(lazy=True)
        row = await manager.create(
            AgentCreateSpec(
                name="Source",
                user_id=owner,
                agent_id=agent_id,
                config={"backend": {"type": "filesystem"}},
                skill_package_ids=[package_id],
            ),
            defer_bootstrap=True,
            workspace_initializer=seed,
        )
        assert row.last_state == "ready"
        assert manager.workspace_for_agent(agent_id).read_text("AGENTS.md")
        manager.assert_backend_supports_skill_packages({"type": "filesystem"})
        await manager.persist_skill_package_ids(agent_id, [package_id])
        assert manager.get_config(agent_id)["backend"]["type"] == "pg_workspace"
        assert manager.get_config(agent_id)["skill_package_ids"] == [package_id]
        await manager.update(agent_id, name="Edited source")
        await manager.wait_source_updates(owner)
        await manager.persist_tools_disabled(agent_id, {"execute"})
        definition = await resources.definition(agent_id)
        assert definition["tools_disabled"] == ["execute"]
        assert definition["files"]["SOUL.md"] == "Role from administrator"
        assert definition["fields"]["name"] == "Edited source"
        async with manager.source_workspace(agent_id) as workspace:
            skills = await snapshot_workspace_skills(
                workspace,
                await manager.list_skill_summaries(agent_id),
                tmp_path / "assets",
                extra=[],
            )
            assert "skills/report/SKILL.md" in {asset["path"] for asset in skills}
            published = await publish_agent_expert(
                services=services,
                registry=manager,
                user=admin,
                source=row,
                workspace=workspace,
                name="Published source",
                slug=agent_id,
            )
            try:
                assert (
                    paths.published_experts_dir / published.id / "SOUL.md"
                ).read_text() == "Role from administrator"
            finally:
                await unpublish_expert(services=services, user=admin, expert_id=published.id)
        await manager.persist_skills_disabled(agent_id, {"report"})
        assert manager.get_config(agent_id)["skills_disabled"] == ["report"]
        await manager.shutdown()
        await manager.boot()
        assert manager.get_row(agent_id).last_state == "ready"
        for start in (manager.start, manager.stop, manager.ensure_runtime):
            with pytest.raises(OctopError) as denied:
                await start(agent_id)
            assert denied.value.code.value == "PERSONAL_EXPERT_DESKTOP_ONLY"
        assert manager._octop_harness_or_none(agent_id) is None
    finally:
        await resources.drain()
        await manager.shutdown()
        services.agent_repo.delete(agent_id)
        services.skill_package_repo.delete(package_id)
        services.user_repo.delete(owner)
        db.close()


@pytest.mark.parametrize("mode", ["dashboard", "channel", "cron", "call", "harness"])
async def test_personal_worker_rejects_queued_work_before_waking_an_expert(mode):
    from unittest.mock import AsyncMock, Mock

    registry = SimpleNamespace(
        cancel_stream=Mock(), _octop_harness_or_none=lambda _: None, start=AsyncMock()
    )
    server = SimpleNamespace(
        config=OctopConfig(database=DatabaseConfig(driver="postgresql")),
        app_runtime=SimpleNamespace(
            agent_registry=registry, gateway=SimpleNamespace(processor=None)
        ),
        employee_resources=SimpleNamespace(authorize=AsyncMock()),
    )
    gateway = GatewayExecution(server, SimpleNamespace())
    run = {"run_id": "r", "agent_id": "e", "user_id": 1, "request_json": '{"mode":"' + mode + '"}'}
    with pytest.raises(OctopError) as denied:
        _ = [frame async for frame in gateway.execute(run, None)]
    assert denied.value.code.value == "PERSONAL_EXPERT_DESKTOP_ONLY"
    registry.start.assert_not_awaited()


async def test_pending_personal_approval_cannot_wake_a_server_turn():
    from unittest.mock import AsyncMock, Mock

    read = AsyncMock(return_value=None)
    gateway = GatewayExecution(
        SimpleNamespace(
            config=OctopConfig(database=DatabaseConfig(driver="postgresql")),
            app_runtime=SimpleNamespace(
                agent_registry=SimpleNamespace(cancel_stream=Mock()),
                gateway=SimpleNamespace(processor=None),
            ),
        ),
        SimpleNamespace(io=SimpleNamespace(run=read), repo=SimpleNamespace(active=Mock())),
    )
    with pytest.raises(OctopError) as denied:
        _ = [
            frame
            async for frame in gateway.resume(
                agent_id="agent", thread_id="thread", user_id=1, decisions=[]
            )
        ]
    assert denied.value.code.value == "PERSONAL_EXPERT_DESKTOP_ONLY"
    read.assert_not_awaited()
