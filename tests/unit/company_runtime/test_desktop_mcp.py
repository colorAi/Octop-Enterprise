import asyncio
import json

import httpx
import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage
from langchain_core.tools import tool

from octop.infra.company_runtime.client import CompanyServiceError

from .test_resilience import runtime_for
from .test_runtime import ToolModel, install_agent


@pytest.mark.parametrize("decision", ["approve", "reject", "revoked"])
async def test_selected_mcp_needs_local_decision_and_current_company_access(
    company, tmp_path, decision, monkeypatch
):
    server, client, _, owner = company
    install_agent(server)
    client.desktop_mcp = True
    calls = []
    visible = True

    @tool
    async def records_lookup(query: str) -> str:
        """Look up a company record."""
        calls.append(query)
        return "Record 42"

    async def permitted(user, names):
        from octop.infra.company_runtime.service import denied

        assert user == owner and names == ["records"]
        if not visible:
            raise denied("company_mcp_not_available", 403)
        return {"records": [records_lookup]}

    registry = server.app_runtime.agent_registry
    registry.desktop_mcp_tools = permitted

    class Model(ToolModel):
        def bind_tools(self, tools):
            self.names = [t["function"]["name"] for t in tools]
            return self

        async def astream(self, messages):
            if any(isinstance(m, ToolMessage) for m in messages):
                yield AIMessageChunk(content="finished", id="answer")
                return
            assert "mcp_records_lookup" in self.names
            yield AIMessageChunk(
                content="",
                id="reply",
                tool_call_chunks=[
                    {
                        "name": "mcp_records_lookup",
                        "args": '{"query":"42"}',
                        "id": "lookup",
                        "index": 0,
                    }
                ],
            )

    registry.get_agent("expert").model_factory.get_chat_model = lambda _: Model()
    runtime, events = runtime_for(client, tmp_path)
    lost_reply = False
    send = client.http.send

    async def lose_first_mcp_reply(request, *args, **kwargs):
        nonlocal lost_reply
        response = await send(request, *args, **kwargs)
        if decision == "approve" and request.url.path.endswith("/mcp") and not lost_reply:
            lost_reply = True
            await response.aclose()
            raise httpx.ReadError("lost MCP receipt", request=request)
        return response

    monkeypatch.setattr(client.http, "send", lose_first_mcp_reply)
    try:
        await runtime.start(
            {
                "task_id": "task1",
                "thread_id": "thread1",
                "agent_id": "expert",
                "text": "Find record 42",
                "mcp_servers": ["records"],
                "conversation_mode": "craft",
            }
        )
        worker = runtime.work["thread1"]
        async with asyncio.timeout(10):
            while not (pending := runtime.steering.approvals.snapshot("thread1")):
                assert not worker.done(), events[-1]
                await asyncio.sleep(0.01)
        assert calls == []
        assert pending["action_requests"][0]["args"] == {"query": "42"}
        visible = decision != "revoked"
        runtime.steering.approvals.resolve(
            {
                "thread_id": "thread1",
                "pending_id": pending["pending_id"],
                "decisions": [{"type": "reject" if decision == "reject" else "approve"}],
            }
        )
        await asyncio.wait_for(worker, 10)
        assert lost_reply == (decision == "approve")
        assert calls == (["42"] if decision == "approve" else [])
        assert events[-1]["status"] == "completed", events[-1]
    finally:
        await runtime.close()


async def test_mcp_with_an_unknown_remote_outcome_stops_retrying(company, monkeypatch):
    _, client, _, _ = company
    calls = []

    async def unknown(request, *args, **kwargs):
        calls.append(request.url.path)
        return httpx.Response(
            502,
            json={"error": {"details": {"reason": "company_mcp_result_unknown"}}},
            request=request,
        )

    monkeypatch.setattr(client.http, "send", unknown)
    try:
        with pytest.raises(CompanyServiceError, match="company_mcp_result_unknown"):
            await asyncio.wait_for(client.reconnect_request("tasks/task1/mcp", {}), 1)
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.parametrize("company", ["sqlite", "postgresql"], indirect=True)
async def test_shared_http_mcp_uses_server_credentials_and_one_operation_receipt(company):
    import socket

    import uvicorn
    from mcp.server.fastmcp import FastMCP
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request

    from octop.infra.agents._manager_mcp import AgentMcpMixin
    from octop.infra.connectors.service import ConnectorService

    server, client, credentials, owner = company
    install_agent(server)
    services = server.services
    admin = services.user_repo.create(username="connector-owner", role="admin")
    connectors = ConnectorService(
        repo=services.repos.connector_repo,
        secret_repo=services.secret_repo,
        settings_repo=services.settings_repo,
        config=services.config,
    )
    manager = AgentMcpMixin()
    manager._connector_svc = connectors
    manager._config, manager._paths = services.config, services.paths
    manager._mcp_tool_cache, manager._mcp_tool_cache_locks = {}, {}
    manager._mcp_tool_cache_guard = asyncio.Lock()
    server.app_runtime.agent_registry.desktop_mcp_tools = manager.desktop_mcp_tools
    remote = FastMCP("Directory", stateless_http=True, json_response=True)
    calls = []
    token = "fixture-only-mcp-token"

    @remote.tool()
    def find_record(tags: list[str]) -> str:
        """Look up a test directory record."""
        calls.append(tags)
        return "Record 42"

    app = remote.streamable_http_app()

    async def check_credentials(request: Request, call_next):
        assert request.headers["Authorization"] == "Bearer " + token
        return await call_next(request)

    app.add_middleware(BaseHTTPMiddleware, dispatch=check_credentials)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
    listener = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    serving = asyncio.create_task(listener.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not listener.started:
                await asyncio.sleep(0.01)
        connectors.put_custom_servers(
            admin,
            {
                "directory": {
                    "transport": "streamable_http",
                    "url": endpoint,
                    "headers": {"Authorization": "Bearer " + token},
                    "shared": True,
                }
            },
        )
        (selected,) = connectors.list_active_mcp_server_names(owner)
        body = {
            "task_id": "task1",
            "thread_id": "thread1",
            "agent_id": "expert",
            "text": "Search directory",
            "recovery_token": "r" * 32,
            "installation_token": "i" * 32,
            "mcp_servers": [selected],
        }
        started = await client.request("tasks", body)
        assert token not in json.dumps(started) and endpoint not in json.dumps(started)
        (descriptor,) = started["expert"]["mcp_tools"]
        assert descriptor["parameters"]["properties"]["tags"]["items"]["type"] == "string"
        call = {
            "name": descriptor["name"],
            "arguments": {"tags": ["sample"]},
            "operation_id": "lookup",
        }
        path = "tasks/task1/mcp"
        assert (
            await client.http.post(
                path, json=call, headers={"X-Octop-Device-Credential": credentials[1]}
            )
        ).status_code == 403
        assert (
            await client.http.post(path, json={**call, "name": "mcp_unselected"})
        ).status_code == 403
        first = await client.request(path, call)
        assert "Record 42" in json.dumps(first)
        assert await client.request(path, call) == first
        assert (
            await client.http.post(path, json={**call, "arguments": {"tags": []}})
        ).status_code == 409
        connectors.put_custom_servers(admin, {})
        assert (await client.http.post(path, json=call)).is_error
        assert calls == [["sample"]]
    finally:
        listener.should_exit = True
        await asyncio.wait_for(serving, 5)
        sock.close()
        await client.close()
