import pytest

from octop.infra.users.expert_access import ExpertAccess
from tests.unit.company_runtime.test_runtime import acquire, install_agent


@pytest.mark.asyncio
async def test_revoked_desktop_can_finish_but_cannot_start_or_call_model(company):
    server, client, _, owner = company
    install_agent(server)
    await acquire(client)
    admin = server.services.user_repo.create(username="admin-source", role="admin")
    server.services.agent_repo.create(agent_id="source", user_id=admin, name="Source")
    access = ExpertAccess(server.services)
    access.configure_source(admin, admin, 0)
    access.save(admin, owner, [], "assigned_only", 0, 1)
    status = await client.http.get("tasks/task1")
    assert status.status_code == 200
    assert status.json()["status"] == "cancel_requested"
    assert (
        await client.http.post(
            "tasks",
            json={
                "task_id": "new-task",
                "thread_id": "thread2",
                "agent_id": "expert",
                "text": "start",
                "recovery_token": "r" * 32,
                "installation_token": "i" * 32,
            },
        )
    ).status_code == 403
    assert (
        await client.http.post("tasks/task1/model", json={"model": "test/model", "messages": []})
    ).status_code == 403
    events = await client.http.post(
        "tasks/task1/events",
        json={
            "event_id": "final-receipt",
            "seq": 1,
            "payload": {"kind": "note", "text": "cancelled"},
        },
    )
    assert events.status_code == 200
    finished = await client.http.post("tasks/task1/status", json={"status": "cancelled"})
    assert finished.status_code == 200
    assert (await client.http.get("tasks/task1")).json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_owned_desktop_expert_uses_shared_models_and_workspace_without_server_executor(
    company,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from octop.config import DatabaseConfig, OctopConfig
    from octop.infra.company_runtime.service import CompanyRuntimeService
    from tests.unit.company_runtime.test_runtime import ToolModel

    server, client, _, owner = company
    server.config = OctopConfig(database=DatabaseConfig(driver="postgresql"))
    workspace = SimpleNamespace(
        aread_text=AsyncMock(side_effect=lambda path, **kw: {"SOUL.md": "Role text"}.get(path))
    )
    factory = SimpleNamespace(
        list_refs=lambda: ["test/model"], get_chat_model=lambda _: ToolModel()
    )
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def source_workspace(_):
        yield workspace

    registry = SimpleNamespace(
        source_workspace=source_workspace,
        skill_package_dirs=lambda _: [],
        resolve_fallback_model_ref=lambda: "test/model",
        get_agent=Mock(side_effect=AssertionError("personal executor accessed")),
        desktop_context_workspace=AsyncMock(return_value=workspace),
        workspace_for_agent=lambda _: workspace,
        list_skill_summaries=AsyncMock(return_value=[]),
        company_model_factory=lambda: factory,
    )
    server.app_runtime = SimpleNamespace(
        agent_registry=registry,
        gateway=SimpleNamespace(ws_hub=SimpleNamespace(is_turn_active=lambda _: False)),
    )
    try:
        task = await acquire(client)
        assert task["expert"]["models"] == ["test/model"]
        assert "Role text" in task["expert"]["instructions"]
        assert task["expert"]["skills"] == []
        svc = CompanyRuntimeService(server, {"owner_user_id": owner})
        assert await svc.media_workspace("expert") is workspace
        registry.get_agent.assert_not_called()
    finally:
        await client.close()
