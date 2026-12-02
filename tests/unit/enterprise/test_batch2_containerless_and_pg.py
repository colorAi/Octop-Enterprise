"""Fresh Enterprise installs, scoped PostgreSQL workspaces and worker leases."""

from __future__ import annotations

import io
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from click.testing import CliRunner
from octop_harness.backends.workspace import BackendWorkspace
from tests.support.app import octop_client
from tests.support.postgresql import requires_postgresql

from octop.cli.main import cli
from octop.config import DatabaseConfig, OctopConfig, load_config
from octop.infra.backend.pg_workspace import (
    PgWorkspaceBackend,
    backfill_source_workspaces_from_published_heads,
    import_legacy_workspace_source,
)
from octop.infra.db.factory import assert_postgresql_control_plane
from octop.infra.db.migrate import (
    SQLITE_MAX_SCHEMA_VERSION,
    _discover,
    _split_pg_sql,
    run_migrations,
)
from octop.infra.db.pool import PostgresPool, SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.execution.stop_verifier import confirm_worker_stopped, process_worker_identity
from octop.infra.server import OctopServer
from octop.infra.utils.immutable_files import store_object
from octop.infra.utils.paths import PathLayout


def _make_services(tmp_path: Path):
    home = tmp_path / ".octop"
    home.mkdir(parents=True, exist_ok=True)
    paths = PathLayout(home)
    db = SqlitePool(paths.db)
    run_migrations(db)
    cfg = load_config(paths.config)
    return build_shared_services(db=db, paths=paths, config=cfg)


def test_migration_037_is_postgresql_only_and_parses_cleanly() -> None:
    sqlite_versions = [v for v, _ in _discover("sqlite")]
    pg_discovered = dict(_discover("postgresql"))
    assert max(sqlite_versions) == SQLITE_MAX_SCHEMA_VERSION == 36
    assert 37 not in sqlite_versions
    assert 37 in pg_discovered
    sql = pg_discovered[37].read_text(encoding="utf-8")
    statements = _split_pg_sql(sql)
    assert any("CREATE TABLE IF NOT EXISTS agent_workspace_files" in s for s in statements)
    assert any(
        "CREATE OR REPLACE FUNCTION octop_source_workspace_file_dirty()" in s for s in statements
    )
    assert statements[-1] == "UPDATE _schema_version SET version = 37"


@pytest.mark.asyncio
async def test_production_server_init_and_setup_reject_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCTOP_ALLOW_SQLITE_FOR_TESTS", raising=False)
    home = tmp_path / ".octop"
    home.mkdir(parents=True)
    monkeypatch.setenv("OCTOP_HOME", str(home))

    with pytest.raises(ValueError, match="requires PostgreSQL"):
        assert_postgresql_control_plane(DatabaseConfig(driver="sqlite"))

    # CLI `octop init` must refuse SQLite in production.
    res = CliRunner().invoke(
        cli,
        ["init", "--admin-username", "admin", "--admin-password", "TestPass12", "--yes"],
    )
    assert res.exit_code != 0
    assert "requires PostgreSQL" in res.output

    # Explicit sqlite config in config.json must fail OctopServer.start() immediately.
    (home / "config.json").write_text(
        json.dumps({"database": {"driver": "sqlite", "sqlite_path": "octop.db"}}),
        encoding="utf-8",
    )
    srv = OctopServer(home=home, allow_sqlite=False)
    with pytest.raises(ValueError, match="requires PostgreSQL"):
        await srv.start()

    # Setup wizard HTTP endpoints must also reject driver='sqlite' in production.
    (home / "config.json").unlink()
    async with octop_client(home, bind_database=False) as (client, live_srv):
        live_srv._allow_sqlite = False  # noqa: SLF001
        r1 = await client.post("/api/setup/test-database", json={"driver": "sqlite"})
        assert r1.status_code == 400
        assert r1.json()["error"]["code"] == "SLASH_BAD_ARGS"
        assert r1.json()["error"]["details"]["reason"] == "postgresql_required"
        r2 = await client.post("/api/setup/database", json={"driver": "sqlite"})
        assert r2.status_code == 400
        assert r2.json()["error"]["details"]["reason"] == "postgresql_required"


@pytest.mark.asyncio
async def test_wizard_file_enforces_isolation_in_save_probe_and_shared_access(
    tmp_path, monkeypatch
):
    from octop.api.common.agent import assert_agent_access_row
    from octop.infra.backend.isolation import isolation_enabled
    from octop.infra.connectors.probe import probe_custom_mcp_server
    from octop.infra.connectors.service import ConnectorService
    from octop.infra.errors import OctopError

    svc = _make_services(tmp_path)
    monkeypatch.setenv("OCTOP_HOME", str(svc.paths.root))
    for name in ("OCTOP_DATABASE_URL", "OCTOP_DATABASE_DRIVER", "OCTOP_AGENT_ISOLATION"):
        monkeypatch.delenv(name, raising=False)
    svc.paths.config.write_text('{"database":{"driver":"postgresql"}}')
    config = load_config(svc.paths.config)
    try:
        assert isolation_enabled()
        connector = ConnectorService(
            repo=svc.repos.connector_repo,
            secret_repo=svc.secret_repo,
            settings_repo=svc.settings_repo,
            config=config,
        )
        spec = {"transport": "stdio", "command": "sample"}
        with pytest.raises((ValueError, OctopError)):
            connector.put_custom_servers(1, {"sample": spec})
        result = await probe_custom_mcp_server(spec, config=config)
        assert result["ok"] is False and "disabled" in result["error"].lower()
        with pytest.raises(OctopError):
            assert_agent_access_row(
                SimpleNamespace(user_id=1, is_shared=True),
                SimpleNamespace(id=2, is_admin=False),
                config,
            )
    finally:
        svc.db.close()


def test_cross_version_imports_are_not_public_commands() -> None:
    for args in (
        ["history", "migrate-v2"],
        ["agent", "import-legacy-volume"],
        ["channel", "list"],
    ):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 2
        assert "No such command" in result.output


@pytest.mark.asyncio
async def test_external_im_channels_router_is_not_mounted(tmp_path: Path) -> None:
    from tests.support.auth import bootstrap_admin, login

    from octop.api.app import build_app

    async with octop_client(tmp_path) as (client, server):
        app = build_app(server)
        assert not any(
            getattr(route, "path", "").startswith("/api/agents/{agent_id}/channels")
            for route in app.routes
        )
        await bootstrap_admin(client, tmp_path)
        token = await login(client)
        resp = await client.get(
            "/api/agents/nonexistent/channels",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 404


def test_optional_legacy_helpers_read_explicit_archive(tmp_path: Path) -> None:
    svc = _make_services(tmp_path)
    try:
        admin_id = svc.user_repo.create(username="admin", password_hash="x", role="admin")
        svc.agent_repo.create(agent_id="src_exp", user_id=admin_id, name="Policy Expert")
        with svc.db.transaction() as conn:
            conn.execute(
                "UPDATE expert_assignment_source SET source_user_id = ?, revision = 1",
                (admin_id,),
            )

        object_root = svc.paths.root / "company-runtime-skills"
        skill_md = b"---\nname: audit-check\ndescription: Check compliance\n---\n# Audit\n"
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        skill_sha = store_object(object_root, skill_md)
        avatar_sha = store_object(object_root, png_bytes)
        manifest = {
            "format": "octop.source-resources.v4",
            "source_user_id": admin_id,
            "catalog": {
                "experts": [
                    {
                        "agent_id": "src_exp",
                        "name": "Policy Expert",
                        "description": "Enterprise policy expert",
                        "skill_ids": ["workspace:src_exp:audit-check"],
                        "available": True,
                    }
                ],
                "skills": [
                    {
                        "id": "workspace:src_exp:audit-check",
                        "slug": "audit-check",
                        "kind": "workspace",
                        "_agent_id": "src_exp",
                        "_path": ".octop/skills/audit-check/SKILL.md",
                        "_published_files": [
                            {"path": "SKILL.md", "sha256": skill_sha, "size": len(skill_md)}
                        ],
                    }
                ],
                "defaults": [],
            },
            "definitions": {
                "src_exp": {
                    "fields": {"name": "Policy Expert"},
                    "files": {"SOUL.md": "# Enterprise Soul\nBe rigorous.\n"},
                    "presentation": {"task_examples": ["Review contract"]},
                    "avatar": {"sha256": avatar_sha, "media_type": "image/png"},
                    "source_row_id": "src_exp",
                }
            },
        }
        manifest_sha = store_object(object_root, json.dumps(manifest).encode("utf-8"))
        with svc.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resource_source_heads "
                "(user_id, generation, manifest_sha256, dirty_revision, published_revision, editing, failed, updated_at) "
                "VALUES (?, 1, ?, 3, 3, 0, 0, 1700000000)",
                (admin_id, manifest_sha),
            )

        stats = backfill_source_workspaces_from_published_heads(svc)
        assert stats["experts_backfilled"] == 1
        assert backfill_source_workspaces_from_published_heads(svc)["experts_backfilled"] == 0
        head = svc.source_publication_repo.head(admin_id)
        assert head is not None and head["published_revision"] == head["dirty_revision"]

        backend = PgWorkspaceBackend(
            agent_id="src_exp",
            repo=svc.agent_workspace_file_repo,
            object_root=object_root,
            allowed_host_ro_roots=(svc.paths.skill_packages_dir,),
        )
        ws = BackendWorkspace(
            backend,
            svc.paths.agents_dir / "src_exp",
            system_files_path=".octop",
        )
        assert ws.read_text("SOUL.md") == "# Enterprise Soul\nBe rigorous.\n"
        assert "Audit" in (ws.read_text("skills/audit-check/SKILL.md") or "")
        assert ws.download_bytes("avatar.png") == png_bytes
        assert not (svc.paths.agents_dir / "src_exp" / "SOUL.md").exists()

        # Test edit, glob, grep, move, delete through BackendWorkspace / PgWorkspaceBackend.
        edit_res = backend.edit("/SOUL.md", "Be rigorous.", "Be concise and rigorous.")
        assert edit_res.error is None and edit_res.occurrences == 1
        grep_res = backend.grep("concise", "/")
        assert grep_res.matches and grep_res.matches[0]["line"] == 2
        glob_res = backend.glob("*.md", "/")
        assert any(m["path"].endswith("/SOUL.md") for m in (glob_res.matches or []))

        # Test legacy tar archive import (skips symlinks and sqlite files).
        svc.agent_repo.create(agent_id="draft_exp", user_id=admin_id, name="Draft Expert")
        tar_path = tmp_path / "octop_workspace_abcdef0123456789abcdef01.tar"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for arc_name, data in [
                ("AGENTS.md", b"# Draft Agents\n"),
                (".octop/skills/helper/SKILL.md", b"---\nname: helper\n---\nBody\n"),
                (".octop/memory.sqlite", b"skip-me"),
            ]:
                ti = tarfile.TarInfo(arc_name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            sym = tarfile.TarInfo("evil-link")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)
        tar_path.write_bytes(buf.getvalue())

        imported = import_legacy_workspace_source(svc, "draft_exp", tar_path)
        assert imported == {"files_imported": 2, "entries_skipped": 2}
    finally:
        svc.db.close()


def test_unprivileged_worker_identity_and_lease_fenced_confirm_stop(tmp_path: Path) -> None:
    svc = _make_services(tmp_path)
    try:
        repo = svc.execution_repo
        cid1, inc1 = process_worker_identity("runtime-worker", "nonce1", hostname="node-a")
        cid2, inc2 = process_worker_identity("runtime-worker", "nonce1", hostname="node-a")
        assert cid1 != cid2 and inc1 != inc2
        assert cid1.startswith("process:node-a:")
        assert inc1.startswith("nonce1:boot:")

        repo.register("runtime-worker", inc1, "worker", container_id=cid1, ttl=300)
        # Live lease must refuse socketless confirm-stop!
        with pytest.raises(ValueError, match="executor_lease_still_active"):
            confirm_worker_stopped(repo, "runtime-worker", inc1)

        with pytest.raises(ValueError, match="executor_lease_still_active"):
            confirm_worker_stopped(repo, "runtime-worker", inc1, inspect_payload={"Id": cid2})
        assert repo.node("runtime-worker")["incarnation"] == inc1
        # Graceful relinquish expires lease immediately so confirm-stop succeeds without docker.sock.
        repo.relinquish_lease("runtime-worker", inc1)
        with pytest.raises(ValueError, match="executor_stop_unconfirmed"):
            confirm_worker_stopped(repo, "runtime-worker", inc1, inspect_payload={"Id": cid2})
        out = confirm_worker_stopped(repo, "runtime-worker", inc1, reason="maintenance_window")
        assert out["already_stopped"] is False
        node_row = repo.node("runtime-worker")
        assert node_row is not None and node_row["state"] == "stopped"
        evidence = json.loads(node_row["stop_evidence"])
        assert evidence["source"] == "lease_expired.operator_confirmed"
        assert evidence["reason"] == "maintenance_window"
        # Idempotent re-run:
        assert confirm_worker_stopped(repo, "runtime-worker", inc1)["already_stopped"] is True
    finally:
        svc.db.close()


def test_enterprise_compose_and_prepare_have_zero_docker_socket_mounts(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    for compose_rel in ("docker/enterprise/compose.yml", "docker/enterprise/compose.roles.yml"):
        raw = (repo_root / compose_rel).read_text(encoding="utf-8")
        assert "docker.sock" not in raw
        assert "OCTOP_DOCKER_GID" not in raw
        assert "OCTOP_SANDBOX_IMAGE" not in raw
        assert "OCTOP_SANDBOX_HOST_DATA_DIR" not in raw
        assert "OCTOP_AGENT_ISOLATION" not in raw
        parsed = yaml.safe_load(raw)
        for svc_name, svc_cfg in (parsed.get("services") or {}).items():
            assert "group_add" not in svc_cfg, f"{compose_rel}:{svc_name} still has group_add"
            for vol in svc_cfg.get("volumes") or []:
                assert "docker.sock" not in str(vol)

    for prof in ("4g.env", "8g.env", "16g.env"):
        prof_raw = (repo_root / "docker/enterprise/profiles" / prof).read_text(encoding="utf-8")
        assert "OCTOP_SANDBOX_MEMORY" not in prof_raw
        assert "OCTOP_SANDBOX_TOTAL_MEMORY" not in prof_raw

    from importlib.util import module_from_spec, spec_from_file_location

    prep_path = repo_root / "docker/enterprise/prepare.py"
    spec = spec_from_file_location("enterprise_prepare", prep_path)
    assert spec is not None and spec.loader is not None
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    env_out = tmp_path / "octop.env"
    mod.prepare(tmp_path / "data", env_out)
    env_text = env_out.read_text(encoding="utf-8")
    assert "OCTOP_DOCKER_SOCKET" not in env_text
    assert "OCTOP_DOCKER_GID" not in env_text


def test_agent_manager_containerless_employee_vs_admin_tool_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.agents.manager import AgentManager
    from octop.infra.backend.isolation import (
        CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED,
        HOST_TOOLS,
    )

    monkeypatch.setenv("OCTOP_AGENT_ISOLATION", "containerless")
    svc = _make_services(tmp_path)
    try:
        admin_id = svc.user_repo.create(username="admin", password_hash="x", role="admin")
        emp_id = svc.user_repo.create(username="emp1", password_hash="x", role="user")
        svc.agent_repo.create(
            agent_id="adm_exp",
            user_id=admin_id,
            name="Admin Source",
            system_prompt="Help with architecture.",
        )
        svc.agent_repo.create(
            agent_id="emp_exp",
            user_id=emp_id,
            name="Employee Web Bot",
            system_prompt="Help with policy.",
        )
        mgr = AgentManager(repos=svc.repos, paths=svc.paths, config=svc.config)
        fake_agent = MagicMock()
        monkeypatch.setattr(mgr, "get_agent", lambda _id: fake_agent)

        mgr.sync_tools_disabled("emp_exp", set())
        emp_disabled = fake_agent.set_tools_disabled.call_args.args[0]
        assert CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED.issubset(emp_disabled)

        fake_agent.reset_mock()
        mgr.sync_tools_disabled("adm_exp", set())
        adm_disabled = fake_agent.set_tools_disabled.call_args.args[0]
        assert HOST_TOOLS.issubset(adm_disabled)
        assert "write_file" not in adm_disabled

        emp_cfg = mgr._build_harness_config(svc.agent_repo.get("emp_exp"))  # noqa: SLF001
        assert isinstance(emp_cfg.backend, PgWorkspaceBackend)
        assert emp_cfg.bootstrap_enabled is False
        assert CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED.issubset(emp_cfg.tools_disabled)
    finally:
        svc.db.close()


@requires_postgresql
@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_postgresql_fresh_install_and_workspace_subtrees(tmp_path: Path) -> None:
    url = os.environ["OCTOP_TEST_DATABASE_URL"]
    pool = PostgresPool(url, min_size=1, max_size=2)
    try:
        with pool.connect() as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
        run_migrations(pool)
        with pool.connect() as conn:
            version = int(conn.execute("SELECT version FROM _schema_version").fetchone()[0])
        assert version == 37

        paths = PathLayout(tmp_path / ".octop")
        paths.ensure_root()
        cfg = OctopConfig(database=DatabaseConfig(driver="postgresql", url=url))
        services = build_shared_services(db=pool, paths=paths, config=cfg)
        admin_id = services.user_repo.create(username="pg_admin", password_hash="x", role="admin")
        services.agent_repo.create(agent_id="pg_src", user_id=admin_id, name="PG Source")
        services.source_publication_repo.begin(admin_id)
        before = services.source_publication_repo.head(admin_id)["dirty_revision"]
        services.agent_workspace_file_repo.put_text("pg_src", "SOUL.md", "# Updated in PG\n")
        after = services.source_publication_repo.head(admin_id)["dirty_revision"]
        assert after > before
        files = services.agent_workspace_file_repo
        for name in ("docs/one.txt", "Docs/two.txt", "docs+draft.txt"):
            files.put_text("pg_src", name, name)
        assert files.delete_path("pg_src", "docs") == 1
        assert files.get("pg_src", "Docs/two.txt") is not None
        assert files.get("pg_src", "docs+draft.txt") is not None
        files.put_text("pg_src", "docs/new.txt", "contents")
        assert files.move_path("pg_src", "docs", "target") == 1
        assert files.get("pg_src", "target/new.txt").content_text == "contents"
        assert files.get("pg_src", "Docs/two.txt") and files.get("pg_src", "docs+draft.txt")
        backend = PgWorkspaceBackend(agent_id="pg_src", repo=files, object_root=tmp_path)
        backend.mkdir_path("empty")
        assert any(e["path"] == "/empty" and e["is_dir"] for e in backend.ls("/").entries or [])
        backend.move_path("empty", "renamed")
        assert backend.read("/renamed").error == "is_directory"
        from octop.infra.agents.manager import AgentManager
        from octop.infra.skills.skill_package_store import SkillPackageStore
        from octop.infra.users.employee_resources import EmployeeResources
        from octop.infra.users.source_publication import SourcePublication

        mgr = AgentManager(repos=services.repos, paths=paths, config=cfg)
        reader = services.user_repo.create(username="employee", role="user")
        services.agent_repo.create(agent_id="employee-expert", user_id=reader, name="Reader")
        packages = SkillPackageStore(
            repo=services.skill_package_repo, root=paths.skill_packages_dir
        )
        package = packages.create(name="Assigned", description="", created_by=str(admin_id))
        package_file = packages.package_skills_dir(package.id) / "manual.txt"
        package_file.write_text("assigned instructions")
        services.agent_repo.update_config("pg_src", skill_package_ids=json.dumps([package.id]))
        editor = mgr.workspace_for_agent("pg_src")
        employee = mgr.workspace_for_agent("employee-expert")
        assert editor.backend.read(str(package_file)).error is None
        assert employee.backend.read(str(package_file)).error == "file_not_found"
        services.agent_repo.update_config("pg_src", skill_package_ids="[]")
        assert editor.backend.read(str(package_file)).error == "file_not_found"

        resources = EmployeeResources(
            SimpleNamespace(services=services, app_runtime=SimpleNamespace(agent_registry=mgr))
        )
        resources.access.configure_source(admin_id, admin_id, 0)
        publication = resources.publication = SourcePublication(resources)
        try:
            root = ".octop/skills/policy"
            for revision in ("one", "two"):
                content = (
                    f"---\nname: policy\ndescription: Policy\n---\nRevision {revision}\n".encode()
                )
                async with publication.mutation():
                    await editor.aupload_bytes(f"{root}/SKILL.md", content)
                    await editor.aupload_bytes(f"{root}/examples/note.txt", revision.encode())
                _, snapshot = await publication.current()
                record = next(s for s in snapshot["catalog"]["skills"] if s["slug"] == "policy")
                assert dict(await resources.files(record)) == {
                    "SKILL.md": content,
                    "examples/note.txt": revision.encode(),
                }
            from octop.infra.errors import OctopError

            missing = next(
                part for part in record["_published_files"] if part["path"] == "examples/note.txt"
            )
            (paths.root / "company-runtime-skills" / missing["sha256"]).unlink()
            with pytest.raises(OctopError, match="resource_snapshot_unavailable"):
                await resources.files(record)
        finally:
            await resources.drain()
        run_migrations(pool)
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_old_database_rejected_before_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = PostgresPool(os.environ["OCTOP_TEST_DATABASE_URL"], min_size=1, max_size=2)
    try:
        with pool.transaction() as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
            conn.execute("CREATE TABLE _schema_version(version INTEGER)")
            conn.execute("INSERT INTO _schema_version VALUES (36)")
        from octop.infra.db.rebind import assert_control_plane_database_empty
        from octop.infra.errors import ErrorCode, OctopError
        from octop.infra.execution.roles import initialize

        home = tmp_path / "new-home"
        paths = PathLayout(home)
        monkeypatch.setenv("OCTOP_HOME", str(home))
        monkeypatch.setenv("OCTOP_DATABASE_URL", os.environ["OCTOP_TEST_DATABASE_URL"])
        with pytest.raises(ValueError, match="fresh|installation"):
            run_migrations(pool)
        with pytest.raises(ValueError, match="fresh|installation"):
            await OctopServer(home=home).start()
        with pytest.raises(ValueError, match="fresh|installation"):
            initialize(home)
        for args in (["init", "--yes"], ["init", "--force", "--yes"], ["run", "--port", "0"]):
            result = CliRunner().invoke(cli, args)
            assert (
                result.exit_code != 0 and "fresh" in (result.output + str(result.exception)).lower()
            )
        with pytest.raises(OctopError) as err:
            assert_control_plane_database_empty(
                load_config(paths.config, write_defaults=False).database, paths
            )
        assert err.value.code is ErrorCode.INSTALLATION_MISMATCH
        assert not home.exists()

        with pool.connect() as conn:
            assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 36
            assert conn.execute("SELECT to_regclass('agent_workspace_files')").fetchone()[0] is None
    finally:
        pool.close()


def test_nonempty_unmarked_directory_is_preserved(tmp_path, monkeypatch):
    from octop.infra.db.installation import claim_home

    home = tmp_path / "existing"
    home.mkdir()
    old = home / "octop.db"
    old.write_bytes(b"previous installation")
    monkeypatch.delenv("OCTOP_ALLOW_SQLITE_FOR_TESTS", raising=False)
    monkeypatch.setenv("OCTOP_HOME", str(home))
    for args in (["init", "--yes"], ["init", "--force", "--yes"]):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code != 0
    with pytest.raises(ValueError, match="fresh installation"):
        claim_home(home)
    assert list(home.iterdir()) == [old] and old.read_bytes() == b"previous installation"
