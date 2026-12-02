"""The enterprise server exposes desktop expert settings and remote storage management."""

from dataclasses import replace

import httpx

from octop.api.app import build_app
from octop.infra.users.identity import User
from octop.infra.users.permissions import effective_permissions, permission_keys_for_edit


async def test_enterprise_openapi_omits_retired_surfaces(env, monkeypatch):
    legacy_client, server, auth = env
    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    config = replace(server.services.config, enable_api_docs=True)
    monkeypatch.setattr(server, "services", replace(server.services, config=config))
    application = build_app(server)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        docs = await client.get("/api/docs")
        assert docs.status_code == 200 and "scalar" in docs.text.lower()
        retired = await client.get("/api/teams", headers=auth)
        assert retired.status_code == 404
    assert (await legacy_client.get("/api/teams", headers=auth)).status_code == 404
    schema = application.openapi()
    paths = schema["paths"]
    assert not {"terminal", "filesystem", "teams"} & {tag["name"] for tag in schema["tags"]}
    assert "/api/teams" not in paths
    assert not any(
        path.startswith("/api/filesystem/")
        or "/acp" in path
        or path.startswith("/api/agents/{agent_id}/terminal/")
        for path in paths
    )
    assert "/api/devices/pairing" in paths
    assert "/api/admin/storage-backends/{backend_id}/tree" in paths


async def test_enterprise_tool_catalog_and_storage_kinds(env, monkeypatch):
    client, server, auth = env
    created = await client.post("/api/agents", headers=auth, json={"name": "Tool settings"})
    assert created.status_code == 201
    agent_id = created.json()["agent_id"]
    legacy = server.services.storage_backend_repo.create(name="local", kind="shell")
    server.services.storage_backend_repo.create(name="objects", kind="s3")
    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    result = await client.get(f"/api/agents/{agent_id}/tool-settings", headers=auth)
    assert result.status_code == 200
    names = {item["name"] for item in result.json()["tools"]}
    assert "execute" in names
    assert (
        not {"desktop_screenshot", "browser_use", "acp_runner", "read_env_file", "write_env_file"}
        & names
    )
    endpoint = f"/api/agents/{agent_id}/tool-settings"
    changed = await client.patch(f"{endpoint}/execute", headers=auth, json={"enabled": False})
    assert not next(
        item["enabled"] for item in changed.json()["tools"] if item["name"] == "execute"
    )
    stale = await client.patch(
        f"{endpoint}/desktop_screenshot", headers=auth, json={"enabled": True}
    )
    assert stale.status_code == 404
    owner = server.services.agent_repo.get(agent_id).user_id
    assignments = server.services.expert_assignment_repo
    assignments.set_source(owner, assignments.source()["revision"], "admin")
    source = await client.get(endpoint, headers=auth)
    assert any(
        item["name"] == "generate_image" and item["category"] == "group_expert"
        for item in source.json()["tools"]
    )
    for endpoint in ("/api/admin/storage-backends", "/api/storage-backends"):
        rows = await client.get(endpoint, headers=auth)
        assert [row["name"] for row in rows.json()] == ["objects"]
    response = await client.post(
        "/api/admin/storage-backends", headers=auth, json={"name": "local2", "kind": "filesystem"}
    )
    assert response.status_code == 422
    response = await client.get(f"/api/admin/storage-backends/{legacy}/tree", headers=auth)
    assert response.status_code == 404


def test_retired_terminal_grants_are_discarded():
    assert permission_keys_for_edit(["terminal", "browser"]) == ["browser"]
    assert "terminal" not in effective_permissions(User(1, "admin", "admin", None))
