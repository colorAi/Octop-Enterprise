"""Exercise actual timer, device HTTP, local project tools and server receipts together."""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers.cron import router as management_routes
from octop.config import DatabaseConfig, OctopConfig
from octop.infra.agents.manager import AgentManager
from octop.infra.company_runtime.client import CompanyServiceError
from octop.infra.company_runtime.runtime import EnterpriseRuntime
from octop.infra.cron.delivery import CronDeliveryService
from octop.infra.cron.manager import CronManager
from tests.unit.company_runtime.test_runtime import ToolModel


@pytest.mark.postgresql
@pytest.mark.parametrize("company", ["postgresql"], indirect=True)
async def test_timer_real_device_api_and_local_project_file(company, tmp_path, monkeypatch):
    server, device, _, owner = company
    services = server.services
    config = OctopConfig(
        database=DatabaseConfig(
            driver="postgresql", url=os.environ["OCTOP_TEST_PROJECTS_DATABASE_URL"]
        )
    )
    server.config = config
    registry = AgentManager(repos=services.repos, paths=services.paths, config=config)
    factory = SimpleNamespace(
        list_refs=lambda: ["test/model"], get_chat_model=lambda _: ToolModel()
    )
    monkeypatch.setattr(registry, "company_model_factory", lambda: factory)
    monkeypatch.setattr(registry, "resolve_fallback_model_ref", lambda: "test/model")
    gateway = SimpleNamespace(ws_hub=SimpleNamespace(is_turn_active=lambda _: False))
    delivery = CronDeliveryService(gateway=gateway, agent_manager=registry, repos=services.repos)
    cron = CronManager(
        gateway=gateway, delivery_service=delivery, repos=services.repos, timezone="UTC"
    )
    server.app_runtime = SimpleNamespace(
        agent_registry=registry, gateway=gateway, cron_manager=cron
    )
    admin = FastAPI()
    admin.include_router(management_routes, prefix="/api")
    admin.dependency_overrides[get_server] = lambda: server
    admin.dependency_overrides[current_user] = lambda: SimpleNamespace(
        id=owner, username="employee", is_admin=False
    )
    _install_exception_handlers(admin)
    files = tmp_path / "approved project"
    files.mkdir()
    runtime = EnterpriseRuntime(lambda _: None)
    runtime.client = device
    runtime.state = tmp_path / "device state"
    runtime.project_capable = True
    runtime.tools = {"ffmpeg": "test", "openpyxl": "test", "python-docx": "test", "Pillow": "test"}
    runtime.tool_path = str(Path(sys.executable).parent)
    runtime.installation_token = "w" * 32
    ident = {"installation_token": runtime.installation_token}
    project = {**ident, "project_id": "personal"}
    try:
        await registry.boot(lazy=True)
        await device.request("projects", {**project, "name": "My reports"})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=admin), base_url="http://control.test"
        ) as browser:
            trigger = "date:" + (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
            prompt = "Write report.txt with the number 42"
            route = "/api/agents/expert/cron"
            created = await browser.post(
                route, json={"trigger": trigger, "prompt": prompt, "task_type": "agent"}
            )
            created.raise_for_status()
            job = created.json()["id"]
            assert created.json()["last_status"] == "needs_device"
            await device.request(
                "schedules/bind",
                {
                    **project,
                    "approval_id": uuid4().hex,
                    "agent_id": "expert",
                    "cron_id": job,
                    "prompt": prompt,
                    "trigger": trigger,
                },
            )
            assert await device.request("schedules/due", ident) == []
            await cron.boot()
            async with asyncio.timeout(8):
                while not (due := await device.request("schedules/due", ident)):
                    await asyncio.sleep(0.05)
            assert await device.request("schedules/due", {"installation_token": "x" * 32}) == []
            (first,) = due
            assert set(first) == {"task_id", "cron_id", "binding_id", "thread_id"}
            assert (await browser.get(f"{route}/{job}")).json()["last_status"] == "waiting_device"
            for thread_id in ["occupied_thread", first["thread_id"]]:
                await device.request(
                    "projects/personal/threads",
                    {**ident, "thread_id": thread_id, "agent_id": "expert"},
                )
            await device.request(
                "tasks",
                {
                    **project,
                    "agent_id": "expert",
                    "thread_id": "occupied_thread",
                    "task_id": "occupied",
                    "text": "occupied",
                    "recovery_token": "z" * 32,
                },
            )
            start = {
                "task_id": first["task_id"],
                "thread_id": first["thread_id"],
                "agent_id": "expert",
                "text": prompt,
                "project_id": "personal",
                "project_root": str(files.resolve()),
            }
            with pytest.raises(CompanyServiceError, match="project_already_running"):
                await runtime.start(start)
            assert await device.request("schedules/due", ident) == due
            services.company_runtime_repo.transition("occupied", "completed")
            await runtime.start(start)
            await asyncio.wait_for(runtime.work[first["thread_id"]], 30)
            assert runtime.tasks[first["thread_id"]]["status"] == "completed"
            assert (files / "report.txt").read_text() == "local report 42"
            assert (await browser.get(f"{route}/{job}")).json()["last_status"] == "ok"
            assert await device.request("schedules/due", ident) == []
            with pytest.raises(RuntimeError, match="task_identity_conflict"):
                await runtime.start(start)
            assert (await browser.post(f"{route}/{job}/run-now")).status_code == 204
            async with asyncio.timeout(5):
                while not await device.request("schedules/due", ident):
                    await asyncio.sleep(0.02)
            await device.request(
                "schedules/revoke", {**ident, "cron_id": job, "binding_id": first["binding_id"]}
            )
            assert await device.request("schedules/due", ident) == []
            assert registry._octop_harness_or_none("expert") is None
    finally:
        await cron.shutdown()
        await runtime.close()
        await registry.shutdown()
