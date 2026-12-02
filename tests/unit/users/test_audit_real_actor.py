"""Tests that admin audit entries record the real actor username (no ACTOR_ADMIN)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import octop.infra.db.repos.audit as audit_repo_mod
from octop.api.deps import get_server
from octop.api.routers import security as security_router
from octop.api.routers import users as users_router
from octop.config import OctopConfig
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.users.identity import Role
from octop.infra.users.manager import UserManager
from octop.infra.utils.paths import PathLayout


def test_actor_admin_constant_removed() -> None:
    assert not hasattr(audit_repo_mod, "ACTOR_ADMIN")
    assert not hasattr(audit_repo_mod.AuditRepo, "admin_event")


@pytest.mark.asyncio
async def test_user_and_security_audit_logs_real_admin_username(tmp_path) -> None:
    db = SqlitePool(tmp_path / "audit.db")
    run_migrations(db)
    services = build_shared_services(paths=PathLayout(tmp_path), config=OctopConfig(), db=db)
    user_manager = UserManager(services)
    admin_user = await user_manager.create(
        username="alice_admin",
        password="AdminPass123",
        role=Role.ADMIN,
    )
    target_user = await user_manager.create(
        username="bob_staff",
        password="StaffPass123",
        role=Role.USER,
    )

    class _PolicyStore:
        def load(self):
            from octop_harness.security.models import SecurityPolicy

            return SecurityPolicy()

    class _RulesStore:
        def display_path(self) -> str:
            return "rules.yaml"

        def save_text(self, content: str):
            return 1, []

        def reset_to_bundled(self) -> str:
            return "rules: []"

    registry = SimpleNamespace(
        security=_PolicyStore(),
        tool_guard_rules=_RulesStore(),
        save_security=lambda _payload: _PolicyStore().load(),
        reload_octop_harnesss=lambda: None,
    )
    server = SimpleNamespace(
        services=services,
        user_manager=user_manager,
        app_runtime=SimpleNamespace(
            agent_registry=registry,
            gateway=SimpleNamespace(ws_hub=SimpleNamespace(push_to_user=AsyncMock())),
        ),
        paths=PathLayout(tmp_path),
    )

    app = FastAPI()
    app.include_router(users_router.router, prefix="/api/users")
    app.include_router(security_router.router, prefix="/api/admin/security")
    app.dependency_overrides[get_server] = lambda: server

    # Inject alice_admin via request.state.octop_user so require_permission passes.
    @app.middleware("http")
    async def _inject_actor(request, call_next):
        request.state.octop_user = admin_user
        return await call_next(request)

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            r = await client.post(
                "/api/users",
                json={"username": "carol_staff", "password": "StaffPass123", "role": "user"},
            )
            assert r.status_code == 201
            r = await client.post(
                f"/api/users/{target_user.id}/reset-password",
                json={"new_password": "NewStaffPass123"},
            )
            assert r.status_code == 204
            r = await client.patch(
                f"/api/users/{target_user.id}",
                json={"disabled": True, "permissions": ["experts"]},
            )
            assert r.status_code == 200
            r = await client.put("/api/admin/security", json={"hitl": {"enabled": True}})
            assert r.status_code == 200
            r = await client.put(
                "/api/admin/security/tool-guard/rules/raw",
                json={"content": "rules: []"},
            )
            assert r.status_code == 200
            r = await client.post("/api/admin/security/tool-guard/rules/reset")
            assert r.status_code == 200

        rows = services.audit_repo.query(limit=50)
        create_rows = [
            row for row in rows if row.action == "user.create" and row.target == "carol_staff"
        ]
        assert len(create_rows) == 1 and create_rows[0].actor == "alice_admin"
        by_action = {row.action: row.actor for row in rows}
        assert by_action["user.password_reset"] == "alice_admin"
        assert by_action["user.disable"] == "alice_admin"
        assert by_action["user.set_permissions"] == "alice_admin"
        assert by_action["security.policy.update"] == "alice_admin"
        assert by_action["security.tool_guard_rules.update"] == "alice_admin"
        assert by_action["security.tool_guard_rules.reset"] == "alice_admin"
        assert all(row.actor != "_admin" for row in rows)
    finally:
        db.close()
