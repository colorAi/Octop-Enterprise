"""Internal AgentManager mixin extracted for responsibility separation."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from octop_harness import HarnessAgentConfig
from octop_harness.security.models import SecurityPolicy

from octop.i18n.domains.agents import (
    NO_MODELS_CONFIGURED,
)
from octop.infra.agents._manager_base import _ManagerMixinBase
from octop.infra.agents.memory.backend import (
    preserve_memory_layout,
)
from octop.infra.agents.providers import sync_providers_to_harness
from octop.infra.agents.security.hitl_session import apply_session_bypass
from octop.infra.agents.settings.langfuse import LangfuseSettings
from octop.infra.agents.settings.media_generation import (
    MediaGenerationSettings,
    MediaProviderUpdate,
)
from octop.infra.agents.settings.profile import (
    dump_id_list,
    dumps_config,
    extract_profile_from_config,
    id_list_from_row,
    overlay_skill_package_ids,
    parse_config_json,
)
from octop.infra.agents.settings.runtime_limits import (
    merge_agent_runtime_values,
)
from octop.infra.agents.settings.runtime_limits import (
    resolve_context_max_tokens as config_context_max_tokens,
)
from octop.infra.backend.docker_spec import (
    enrich_docker_backend_spec,
    inject_docker_global_environment,
)
from octop.infra.backend.isolation import isolation_enabled
from octop.infra.backend.resolver import (
    default_agent_backend_spec,
    resolve_agent_backend_spec,
    windows_neutralize_host_root,
)
from octop.infra.connectors.builder import (
    build_mcp_server_configs_for_user,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.skills.presentation import apply_skill_presentation, localize_skill_summary
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.skills.workspace_catalog import (
    list_workspace_skill_summaries,
    repair_workspace_skill_manifests,
)
from octop.infra.utils.locale import Locale

if TYPE_CHECKING:
    from octop.infra.db.repos.agents import AgentRow

logger = logging.getLogger(__name__)
_PROVIDER_RELOAD_CONCURRENCY = 6
_MEMORY_NS_PREFIX = "agent_"
_AGENT_STATES_NEEDING_MODEL_RELOAD = frozenset({"failed", "created"})


def _mgr_mod() -> Any:
    from octop.infra.agents import manager as mod

    return mod


class AgentResourcesMixin(_ManagerMixinBase):
    def _preserve_internal_layout(
        self,
        agent_id: str,
        cfg: dict[str, Any],
        *,
        pin_workspace_dir: bool = False,
    ) -> dict[str, Any]:
        """Keep the internal layout keys that user-facing config updates must not rewrite.

        ``system_files_path`` stays exactly as stored: a legacy agent without it keeps the root
        layout, so a value a client invents is dropped.

        ``pin_workspace_dir`` additionally pins ``workspace_dir`` to the stored value. User-facing
        updates need it — rewriting the directory silently relocates the agent's workspace, so a
        scoped or container agent would resolve to the classic layout and lose sight of its
        skills, sessions and generated files. Internal persists do not: the resolver and the
        create path must still be able to write it.
        """
        out = dict(cfg)
        row = self._repos.agent_repo.get(agent_id)
        current_raw = parse_config_json(row.config_json) if row and row.config_json else {}
        if "system_files_path" in current_raw:
            out["system_files_path"] = current_raw["system_files_path"]
        else:
            out.pop("system_files_path", None)
        if pin_workspace_dir and "workspace_dir" in current_raw:
            out["workspace_dir"] = current_raw["workspace_dir"]
        if pin_workspace_dir:
            from octop.infra.backend.isolation import isolation_enabled

            if isolation_enabled(self._config):
                # Preserve any stored backend config rather than persisting the
                # synthetic runtime backend marker sent back by the UI.
                if "backend" in current_raw:
                    out["backend"] = current_raw["backend"]
                else:
                    out.pop("backend", None)
        return out

    def workspace_for_agent(self, agent_id: str) -> Any | None:
        """Return the agent's :class:`BackendWorkspace`.

        Reuses the live harness agent's workspace when the agent is running;
        only falls back to building a fresh backend from the row's spec when
        no live handle exists (agent stopped, failed, or harness not booted).
        """
        row = self.get_row(agent_id)
        if row is None:
            return None
        self.runtime_last_used[agent_id] = time.monotonic()
        if self._harness_manager is not None:
            try:
                return self._harness_manager.get_agent(agent_id).agent.workspace
            except KeyError:
                pass
        return self._backend_workspace_for_row(row)

    @asynccontextmanager
    async def source_workspace(self, agent_id: str) -> AsyncIterator[Any]:
        """Read one source workspace in-process from PG + object storage (zero containers)."""
        from octop.infra.backend.isolation import isolation_enabled

        if not isolation_enabled(self._config):
            yield self.get_agent(agent_id).workspace
            return

        row = self.get_row(agent_id)
        if row is None:
            raise KeyError(agent_id)
        if self.runtime_shards is not None:
            await asyncio.to_thread(self.runtime_shards.assert_user, row.user_id)
        workspace = await asyncio.to_thread(self._backend_workspace_for_row, row, read_only=True)
        yield workspace

    def get_config(self, agent_id: str) -> dict[str, Any]:
        """Return harness config for agent_id, overlaying column skill_package_ids."""
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            return {}
        return self._agent_config_dict(row)

    def persist_harness_config(self, agent_id: str, cfg: dict[str, Any], **extra: Any) -> None:
        """Write harness keys to ``config_json`` and lift leftover profile fields.

        ``dumps_config`` strips profile keys (including ``skill_package_ids``). If those
        still only live in the dict, copy them onto empty columns so a later overlay
        does not drop mounts.
        """
        cfg = self._preserve_internal_layout(agent_id, cfg)
        lifted = extract_profile_from_config(cfg)
        row = self._repos.agent_repo.get(agent_id)
        kwargs: dict[str, Any] = {"config_json": dumps_config(cfg)}
        if row is not None:
            for key, value in lifted.items():
                current = getattr(row, key, None)
                if current is None or (isinstance(current, str) and not str(current).strip()):
                    kwargs[key] = value
        kwargs.update(extra)
        self._repos.agent_repo.update_config(agent_id, **kwargs)

    def resolve_workspace_dir(self, agent_id: str, *, persist_if_missing: bool = True) -> Path:
        """On-disk workspace for Octop host FS ops (delete, memory path, …).

        May map agent-facing ``/.octop/workspaces/…`` onto scoped ``root_dir``.
        ``_build_harness_config`` parses the persisted string directly from
        config — do not route harness through this host join.
        """
        from octop.infra.agents.workspace.dir import (  # noqa: PLC0415
            neutralize_unwritable_local_root,
            resolve_workspace_host_path,
            workspace_dir_from_config,
        )
        from octop.infra.backend.isolation import containerless_spec, isolation_enabled

        cfg = self.get_config(agent_id)
        if isolation_enabled(self._config):
            expected = self._paths.agents_dir / agent_id
            containerless_spec(self._paths, agent_id, expected)
            return expected
        raw = cfg.get("workspace_dir")
        if isinstance(raw, str) and raw.strip():
            out = workspace_dir_from_config(cfg, paths=self._paths, agent_id=agent_id)
            try:
                intended = resolve_workspace_host_path(raw, cfg)
            except ValueError:
                intended = out
            if persist_if_missing and out.resolve() != intended.resolve():
                logger.warning(
                    "Agent %s: workspace %s is not writable; remapping to %s",
                    agent_id,
                    intended,
                    out,
                )
                new_cfg = neutralize_unwritable_local_root(dict(cfg))
                new_cfg["workspace_dir"] = str(out.resolve())
                if self._repos.agent_repo.get(agent_id) is not None:
                    self.persist_harness_config(agent_id, new_cfg)
            return out

        # Legacy / incomplete row: classic Octop layout only (not scoped create default).
        out = self._paths.ensure_agent_workspace(agent_id)
        if persist_if_missing and self._repos.agent_repo.get(agent_id) is not None:
            new_cfg = dict(cfg)
            new_cfg["workspace_dir"] = str(out.resolve())
            self.persist_harness_config(agent_id, new_cfg)
        return out

    def is_bootstrapped_for_display(self, agent_id: str) -> bool:
        """Lifecycle projection only; never use this for authorization or execution."""
        if isolation_enabled(self._config):
            return True
        if self.runtime_shards is not None:
            mapping = self._repos.expert_assignment_repo.instance(agent_id)
            if mapping is not None and mapping["state"] == "ready":
                return True
        return self._bootstrap_display.get(agent_id, False)

    def is_bootstrapped(self, agent_id: str) -> bool:
        """Whether onboarding has completed for a running agent."""
        if isolation_enabled(self._config):
            return True
        from octop.infra.agents.teams import is_team_agent  # noqa: PLC0415

        if self.runtime_shards is not None and self._octop_harness_or_none(agent_id) is None:
            return self.is_bootstrapped_for_display(agent_id)

        # Team hosts skip BOOTSTRAP.md; they are ready as soon as the row exists.
        if is_team_agent(self.get_row(agent_id)):
            return True
        try:
            return self.get_agent(agent_id).is_bootstrapped()
        except OctopError:
            return False
        except Exception:
            logger.warning(
                "bootstrap check failed for agent %s; assuming bootstrapped",
                agent_id,
                exc_info=True,
            )
            return True

    def find_agents_using_provider(self, provider_name: str) -> list[dict[str, str]]:
        """Return agents referencing *provider_name* in config or default_model."""
        return self._providers.find_agents_using_provider(
            agent_repo=self._repos.agent_repo,
            get_config=self.get_config,
            provider_name=provider_name,
        )

    def find_agents_using_storage_backend(self, backend_name: str) -> list[dict[str, str]]:
        """Return agents whose ``config.backend`` references a storage backend by name."""
        from octop.infra.backend.resolver import find_agents_using_storage_backend  # noqa: PLC0415

        return find_agents_using_storage_backend(
            agent_repo=self._repos.agent_repo,
            get_config=self.get_config,
            backend_name=backend_name,
        )

    def company_model_factory(self) -> Any:
        """Company model proxy shares providers, never an agent tool runtime."""
        assert self._harness_manager is not None
        sync_providers_to_harness(
            self._harness_manager,
            self._providers.build_harness_configs(),
            shared_factory=self._harness_manager.shared_factory,
        )
        factory = self._harness_manager.shared_factory
        if factory is None:
            raise OctopError(ErrorCode.AGENT_NOT_RUNNING, NO_MODELS_CONFIGURED)
        return factory

    async def desktop_context_workspace(self, agent_id: str) -> Any:
        """Read personal prompt files without starting a server tool executor."""
        from octop.infra.backend.context_snapshot import snapshot_context_workspace
        from octop.infra.backend.isolation import isolation_enabled

        row = self.get_row(agent_id)
        if row is None:
            raise self._unavailable_error(agent_id)
        if self.runtime_shards is not None:
            await asyncio.to_thread(self.runtime_shards.assert_user, row.user_id)
        if isolation_enabled(self._config):
            ws = await asyncio.to_thread(self._backend_workspace_for_row, row, read_only=True)
            return await asyncio.to_thread(snapshot_context_workspace, ws)
        return self.workspace_for_agent(agent_id)

    def default_knowledge_base_ids(self, agent_id: str) -> list[str]:
        """Composer knowledge bases selected on the expert for new sessions."""
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            return []
        return id_list_from_row(row, "knowledge_base_ids")

    def save_langfuse(
        self,
        *,
        enabled: bool,
        public_key: str,
        host: str,
        secret_key: str | None = None,
    ) -> LangfuseSettings:
        """Persist Langfuse settings and push them into the harness runtime."""
        view = self._langfuse.save(
            enabled=enabled,
            public_key=public_key,
            host=host,
            secret_key=secret_key,
        )
        if self._harness_manager is not None:
            self._harness_manager.set_langfuse(self._langfuse.harness_config())
        return view

    async def save_media_generation(
        self,
        *,
        enabled: bool,
        providers: list[MediaProviderUpdate],
        default_image_provider: str | None,
        default_video_provider: str | None,
    ) -> MediaGenerationSettings:
        """Persist media settings and rebuild running harness agents."""
        view = self._media_generation.save(
            enabled=enabled,
            providers=providers,
            default_image_provider=default_image_provider,
            default_video_provider=default_video_provider,
        )
        await self.reload_all()
        return view

    def save_security(self, policy: SecurityPolicy | dict[str, Any]) -> SecurityPolicy:
        """Persist security policy and push it into harness agents."""
        resolved = self._security.save(policy)
        if self._harness_manager is not None:
            try:
                self._harness_manager.set_security_policy(self._security.harness_policy())
            except Exception:
                logger.exception("failed to apply security policy to running harness agents")
        return resolved

    async def update_config_json(self, agent_id: str, config_json: str) -> AgentRow:
        """Patch ``config_json`` and reload the harness runtime in the background."""
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        parsed = self._preserve_internal_layout(
            agent_id, parse_config_json(config_json), pin_workspace_dir=True
        )
        lifted = extract_profile_from_config(parsed)
        self._repos.agent_repo.update_config(
            agent_id,
            config_json=dumps_config(parsed),
            **lifted,
        )
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        self._schedule_reload(agent_id)
        return row

    async def sync_managed_definition(
        self, agent_id: str, fields: dict[str, Any], runtime_settings: dict[str, Any]
    ) -> None:
        """Apply an authorized source definition before starting an invocation.

        Called only by EmployeeResources while its per-agent preparation lock is
        held and no other invocation is active. Never copy source runtime config.
        """
        from octop.infra.users.managed_resources import DEFINITION_FIELDS

        if self._repos.expert_assignment_repo.instance(agent_id) is None:
            raise OctopError(ErrorCode.FORBIDDEN, "managed instance required")
        values = {key: fields[key] for key in DEFINITION_FIELDS if key in fields}
        # Keep a stable, unique display name if this employee already has another
        # expert with the administrator's chosen name.
        row = self._repos.agent_repo.get(agent_id)
        assert row is not None and row.user_id is not None
        if any(
            r.agent_id != agent_id and r.name == values["name"]
            for r in self.list_agents(row.user_id)
        ):
            values["name"] = f"{values['name']} ({agent_id[-6:]})"
        cfg = merge_agent_runtime_values(self.get_config(agent_id), runtime_settings)
        self._repos.agent_repo.update_config(
            agent_id, **values, config_json=dumps_config(cfg), skill_package_ids="[]"
        )
        if self.runtime_shards is not None and self._octop_harness_or_none(agent_id) is None:
            return
        await self._reload_agent(agent_id)
        self.get_agent(agent_id)  # Propagate an unsuccessful rebuild; never run stale config.

    async def persist_skills_disabled(self, agent_id: str, disabled: set[str]) -> None:
        """Persist ``skills_disabled`` and hot-sync the running agent (no rebuild).

        Unlike :meth:`update_config_json`, this does not schedule a harness reload.
        Skill enable/disable and marketplace install only need the filter set updated.
        """
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        cfg = self.get_config(agent_id)
        cfg["skills_disabled"] = sorted(disabled)
        self.persist_harness_config(agent_id, cfg)
        self.sync_skills_disabled(agent_id, disabled)

    async def persist_tools_disabled(self, agent_id: str, disabled: set[str]) -> None:
        """Persist builtin ``tools_disabled`` and hot-sync the effective denylist."""
        from octop.infra.agents.settings.tool_catalog import normalize_tools_disabled
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        cfg = self.get_config(agent_id)
        cleaned = normalize_tools_disabled(sorted(disabled))
        cfg["tools_disabled"] = cleaned
        self.persist_harness_config(agent_id, cfg)
        self.sync_effective_tools_disabled(agent_id)

    async def persist_plugin_tools_config(
        self,
        agent_id: str,
        plugins: dict[str, Any],
    ) -> None:
        """Persist ``config.plugins`` and hot-sync tool denylist (no harness reload)."""
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        cfg = self.get_config(agent_id)
        cfg["plugins"] = plugins
        self.persist_harness_config(agent_id, cfg)
        self.sync_effective_tools_disabled(agent_id)

    def skill_package_dirs(self, agent_id: str) -> list[str]:
        """Resolve persisted package ids to existing absolute package skill directories."""
        store = SkillPackageStore(
            repo=self._repos.skill_package_repo,
            root=self._paths.skill_packages_dir,
        )
        roots: list[str] = []
        root = self._paths.skill_packages_dir.resolve()
        for package_id in _mgr_mod().skill_package_ids_list(self.get_config(agent_id)):
            if self._repos.skill_package_repo.get(package_id) is None:
                continue
            folder = store.package_skills_dir(package_id)
            resolved = folder.resolve()
            if resolved == root / package_id / "skills":
                roots.append(str(resolved))
        return roots

    @staticmethod
    def _normalize_skills_dir_config(value: Any) -> list[str]:
        if isinstance(value, str | bytes):
            text = str(value).strip()
            return [text] if text else []
        if isinstance(value, Sequence):
            out: list[str] = []
            for item in value:
                text = str(item).strip()
                if text:
                    out.append(text)
            return out
        return []

    @staticmethod
    def _backend_supports_host_skill_packages(
        spec: Any,
        *,
        workspace_dir: Path | None = None,
    ) -> bool:
        """Local backends that can mount global package host paths via skills_dir.

        POSIX defaults use ``root_dir='/'``. Windows defaults scope the backend to
        the agent workspace (``root_dir='/'`` is unsafe across drives) — both are
        local host backends and may attach absolute ``skills_dir`` package roots.
        """
        if not isinstance(spec, dict):
            return False
        kind = str(spec.get("type") or "").lower()
        if spec.get("_octop_pg_workspace") or spec.get("_octop_isolated"):
            return True
        if kind not in {"local_shell", "filesystem"}:
            return False
        root_dir = str(spec.get("root_dir") or "").strip()
        if not root_dir:
            return False
        if root_dir == "/":
            return True
        if workspace_dir is None:
            return False
        try:
            return Path(root_dir).resolve() == Path(workspace_dir).resolve()
        except OSError:
            return False

    @staticmethod
    def _backend_blocks_acp_outbound(
        spec: Any,
        *,
        workspace_dir: Path | None = None,
    ) -> bool:
        """True when a scoped directory sandbox is active for this backend.

        Used by the dashboard ACP page (via the mirrored TS helper) to lock
        runner enable/edit while viewing a jailed agent. Host-rooted local
        backends (``/``, ``\\``, or empty) and the agent workspace root are
        not treated as a jail. Non-local backends count as blocked for that
        UI. Inbound ``octop acp`` and the per-agent ``acp_runner`` tool toggle
        are unaffected.
        """
        if not isinstance(spec, dict):
            return True
        kind = str(spec.get("type") or "").lower()
        if kind not in {"local_shell", "filesystem"}:
            return True
        root_dir = str(spec.get("root_dir") or "").strip()
        if root_dir in {"", "/", "\\"}:
            return False
        if workspace_dir is not None:
            try:
                if Path(root_dir).resolve() == Path(workspace_dir).resolve():
                    return False
            except OSError:
                pass
        return True

    async def persist_skill_package_ids(self, agent_id: str, package_ids: list[str]) -> None:
        """Persist package ids after validation and hot-sync a running agent.

        Unlike :meth:`update_config_json`, this does not schedule a harness rebuild.
        Mounting packages only needs ``skills_dir`` updated so list/enable keep working.
        """
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        normalized_ids = self.validate_skill_package_ids(package_ids)
        workspace_dir = self.resolve_workspace_dir(agent_id)
        if normalized_ids and not self._backend_supports_host_skill_packages(
            self._backend_spec_for_row(row),
            workspace_dir=workspace_dir,
        ):
            raise OctopError(
                ErrorCode.SKILL_PACKAGE_BACKEND_UNSUPPORTED,
                "skill packages currently support only local_shell/filesystem backends "
                "with host root '/' or the agent workspace root",
            )
        cfg = self.get_config(agent_id)
        self._repos.agent_repo.update_config(
            agent_id,
            skill_package_ids=dump_id_list(normalized_ids),
            config_json=dumps_config(cfg),
        )
        from octop.infra.backend.isolation import isolation_enabled

        if isolation_enabled(self._config):
            self._schedule_reload(agent_id)
        else:
            self.sync_skill_package_dirs(agent_id)

    def sync_skill_package_dirs(self, agent_id: str) -> None:
        """Hot-update ``skills_dir`` on the running harness agent (no rebuild)."""
        try:
            agent = self.get_agent(agent_id)
        except OctopError:
            return
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            return
        cfg = self.get_config(agent_id)
        backend = self._backend_spec_for_row(row)
        workspace_dir = self.resolve_workspace_dir(agent_id)
        supports_packages = self._backend_supports_host_skill_packages(
            backend,
            workspace_dir=workspace_dir,
        )
        configured = self._normalize_skills_dir_config(cfg.get("skills"))
        package_dirs = self.skill_package_dirs(agent_id) if supports_packages else []
        skill_dirs = configured + package_dirs
        config = getattr(agent, "config", None)
        if config is None:
            config = getattr(agent, "_config", None)
        if config is not None and hasattr(config, "skills_dir"):
            config.skills_dir = skill_dirs or None
        reload = getattr(agent, "reload_subagents", None)
        if callable(reload):
            reload()
        else:
            init_graph = getattr(agent, "_init_graph", None)
            if callable(init_graph):
                init_graph()

    def validate_skill_package_ids(self, package_ids: list[str]) -> list[str]:
        """Normalize package ids and ensure each package still exists."""
        normalized_ids = cast(
            list[str],
            _mgr_mod().skill_package_ids_list({"skill_package_ids": package_ids}),
        )
        for package_id in normalized_ids:
            if self._repos.skill_package_repo.get(package_id) is None:
                raise OctopError(
                    ErrorCode.SKILL_PACKAGE_NOT_FOUND,
                    f"skill package {package_id!r} not found",
                )
        return normalized_ids

    def persist_knowledge_base_ids(self, agent_id: str, knowledge_base_ids: list[str]) -> None:
        """Persist composer knowledge-base defaults without reloading harness."""
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        normalized = (
            self.validate_knowledge_base_ids(row.user_id, knowledge_base_ids)
            if row.user_id is not None
            else _mgr_mod().skill_package_ids_list({"skill_package_ids": knowledge_base_ids})
        )
        self._repos.agent_repo.update_config(
            agent_id,
            knowledge_base_ids=dump_id_list(normalized),
        )

    def validate_knowledge_base_ids(self, user_id: int, knowledge_base_ids: list[str]) -> list[str]:
        """Normalize ids and ensure each knowledge base is visible to *user_id*."""
        normalized = cast(
            list[str],
            _mgr_mod().skill_package_ids_list({"skill_package_ids": knowledge_base_ids}),
        )
        if not normalized:
            return []
        visible = {base.id for base in self._repos.knowledge_repo.list_visible(user_id)}
        unknown = [kb_id for kb_id in normalized if kb_id not in visible]
        if unknown:
            raise OctopError(
                ErrorCode.KNOWLEDGE_NOT_FOUND,
                f"knowledge base(s) not found: {', '.join(unknown)}",
            )
        return normalized

    def assert_backend_supports_skill_packages(
        self,
        backend_spec: Any | None,
        *,
        workspace_dir: Path | None = None,
    ) -> None:
        """Raise when *backend_spec* cannot mount host skill-package paths."""
        from octop.infra.backend.isolation import isolation_enabled

        if isolation_enabled(self._config):
            return  # The actual PostgreSQL workspace supports skill packages.
        resolved_workspace = workspace_dir or self._paths.agent_workspace("_probe")
        if backend_spec is None:
            resolved = default_agent_backend_spec(resolved_workspace)
        else:
            resolved = resolve_agent_backend_spec(
                backend_spec,
                repo=self._repos.storage_backend_repo,
            )
        if self._backend_supports_host_skill_packages(
            resolved,
            workspace_dir=resolved_workspace,
        ):
            return
        raise OctopError(
            ErrorCode.SKILL_PACKAGE_BACKEND_UNSUPPORTED,
            "skill packages currently support only local_shell/filesystem backends "
            "with host root '/' or the agent workspace root",
        )

    async def refresh_agents_for_package(self, package_id: str) -> None:
        """Hot-sync running agents that mount a changed package."""
        for row in self._repos.agent_repo.list_all(include_disabled=False):
            if package_id not in _mgr_mod().skill_package_ids_list(self.get_config(row.agent_id)):
                continue
            self.sync_skill_package_dirs(row.agent_id)

    async def strip_skill_package_id(self, package_id: str) -> None:
        """Remove a deleted package id from every agent and hot-sync running agents."""
        for row in self._repos.agent_repo.list_all():
            cfg = self.get_config(row.agent_id)
            package_ids = _mgr_mod().skill_package_ids_list(cfg)
            if package_id not in package_ids:
                continue
            remaining = [item for item in package_ids if item != package_id]
            self._repos.agent_repo.update_config(
                row.agent_id,
                skill_package_ids=dump_id_list(remaining),
                config_json=dumps_config(cfg),
            )
            self.sync_skill_package_dirs(row.agent_id)

    def resolve_context_max_tokens(self, agent_id: str, *, fallback: int = 128_000) -> int:
        """Return the configured context cap for *agent_id* (``max_input_length``)."""
        return config_context_max_tokens(self.get_config(agent_id), fallback=fallback)

    async def list_skill_summaries(
        self,
        agent_id: str,
        *,
        locale: Locale | None = None,
        workspace: Any = None,
    ) -> list[dict[str, Any]]:
        """Installed skills for *agent_id* (harness catalog + package ``kind`` labels).

        Harness lists builtin / workspace / ``skills_dir`` entries (all non-builtin as
        ``kind="workspace"``). Octop relabels mounted skill-package slugs to
        ``kind="package"`` unless the agent workspace has its own copy.
        """
        from octop.infra.backend.isolation import isolation_enabled
        from octop.infra.utils.frontmatter import parse_frontmatter

        if workspace is None and isolation_enabled(self._config):
            workspace = await asyncio.to_thread(self.workspace_for_agent, agent_id)
            if workspace is None:
                raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        agent = await self.ensure_runtime(agent_id) if workspace is None else None
        cfg = self.get_config(agent_id)
        workspace_dir = self.resolve_workspace_dir(agent_id)
        local_workspace = not isolation_enabled(self._config)
        repaired = repair_workspace_skill_manifests(workspace_dir) if local_workspace else []
        if repaired:
            logger.warning(
                "repaired invalid UTF-8 skill manifests for agent %s: %s",
                agent_id,
                ", ".join(repaired),
            )

        try:
            if agent is not None:
                harness_rows = list(await agent.list_skill_summaries())
            else:
                from octop_harness.skills.catalog import list_skill_summaries

                harness_rows = await list_skill_summaries(
                    workspace, skills_disabled=_mgr_mod().skills_disabled_set(cfg)
                )
        except (OSError, PermissionError, UnicodeDecodeError, UnicodeError) as exc:
            if not local_workspace:
                raise
            logger.warning(
                "harness list_skill_summaries failed for agent %s; using workspace fallback: %s",
                agent_id,
                exc,
            )
            harness_rows = list_workspace_skill_summaries(
                workspace_dir,
                skills_disabled=_mgr_mod().skills_disabled_set(cfg),
            )
        except ExceptionGroup as exc:
            # Starlette/anyio may wrap a single UnicodeDecodeError in a group.
            if not local_workspace or not any(
                isinstance(inner, (OSError, PermissionError, UnicodeDecodeError, UnicodeError))
                for inner in exc.exceptions
            ):
                raise
            logger.warning(
                "harness list_skill_summaries failed for agent %s; using workspace fallback: %s",
                agent_id,
                exc,
            )
            harness_rows = list_workspace_skill_summaries(
                workspace_dir,
                skills_disabled=_mgr_mod().skills_disabled_set(cfg),
            )
        if local_workspace:
            # Surface unrepairable manifests that harness silently skipped.
            present = {
                str(row.get("slug") or "").strip()
                for row in harness_rows
                if str(row.get("slug") or "").strip()
            }
            for row in list_workspace_skill_summaries(
                workspace_dir,
                skills_disabled=_mgr_mod().skills_disabled_set(cfg),
                include_corrupt=True,
            ):
                if not row.get("corrupt"):
                    continue
                slug = str(row.get("slug") or "").strip()
                if not slug or slug in present:
                    continue
                harness_rows.append(row)
                logger.warning(
                    "agent %s skill %s skipped: %s",
                    agent_id,
                    slug,
                    row.get("error") or "corrupt",
                )
        from octop_harness.skills import catalog as harness_skill_catalog  # noqa: PLC0415

        if getattr(harness_skill_catalog, "SKILL_PRESENTATION_METADATA_VERSION", 0) < 1:
            workspace = workspace if workspace is not None else getattr(agent, "workspace", None)
            aread = getattr(workspace, "aread_text", None)
            if callable(aread):
                for index, row in enumerate(harness_rows):
                    if row.get("label") or row.get("display_name"):
                        continue
                    slug = str(row.get("slug") or "").strip()
                    if not slug:
                        continue
                    root = "_builtin_skills" if row.get("kind") == "builtin" else "skills"
                    manifest = await aread(f"{root}/{slug}/SKILL.md")
                    if manifest is None:
                        continue
                    meta, _body = parse_frontmatter(manifest)
                    harness_rows[index] = apply_skill_presentation(row, meta)
        package_ids = _mgr_mod().skill_package_ids_list(cfg)
        if not package_ids:
            if locale is not None:
                return [localize_skill_summary(row, locale) for row in harness_rows]
            return harness_rows

        disabled = _mgr_mod().skills_disabled_set(cfg)
        store = SkillPackageStore(
            repo=self._repos.skill_package_repo,
            root=self._paths.skill_packages_dir,
        )
        package_by_slug: dict[str, dict[str, Any]] = {}
        for package_id in package_ids:
            if self._repos.skill_package_repo.get(package_id) is None:
                continue
            for summary in store.list_skill_summaries(package_id):
                slug = str(summary.get("slug") or "").strip()
                if not slug:
                    continue
                name = str(summary.get("name") or slug)
                package_by_slug[slug] = {
                    **summary,
                    "kind": "package",
                    "package_id": package_id,
                    "enabled": slug not in disabled and name not in disabled,
                }

        merged: dict[str, dict[str, Any]] = {}
        for row in harness_rows:
            slug = str(row.get("slug") or "").strip()
            if slug:
                merged[slug] = dict(row)

        workspace = workspace if workspace is not None else getattr(agent, "workspace", None)
        for slug, package_row in package_by_slug.items():
            has_workspace = False
            if workspace is not None:
                aread = getattr(workspace, "aread_text", None)
                if callable(aread):
                    manifest = await aread(f"skills/{slug}/SKILL.md")
                    if manifest is not None:
                        meta, _body = parse_frontmatter(manifest)
                        has_workspace = not bool(meta.get("removed"))
            if has_workspace:
                if slug in merged:
                    merged[slug]["kind"] = "workspace"
                continue
            merged[slug] = package_row

        kind_order = {"builtin": 0, "package": 1, "workspace": 2}
        rows = sorted(
            merged.values(),
            key=lambda row: (
                kind_order.get(str(row.get("kind")), 99),
                str(row.get("slug", "")),
            ),
        )
        if locale is not None:
            return [localize_skill_summary(row, locale) for row in rows]
        return rows

    async def list_subagent_summaries(self, agent_id: str) -> list[dict[str, Any]]:
        """Installed subagents for *agent_id* (delegates to octop-harness catalog)."""
        if isolation_enabled(self._config):
            from octop_harness.subagents.catalog import list_subagent_summaries

            workspace = await asyncio.to_thread(self.workspace_for_agent, agent_id)
            if workspace is None:
                raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
            rows = await list_subagent_summaries(workspace)
        else:
            agent = await self.ensure_runtime(agent_id)
            workspace = agent.workspace
            rows = [dict(row) for row in await agent.list_subagent_summaries()]
        await _mgr_mod()._fill_missing_subagent_colors(workspace, rows)
        return rows

    def sync_skills_disabled(self, agent_id: str, disabled: set[str]) -> None:
        """Push ``skills_disabled`` to the running harness agent (hot update)."""
        if not isolation_enabled(self._config):
            self.get_agent(agent_id).set_skills_disabled(disabled)

    def sync_tools_disabled(self, agent_id: str, disabled: set[str]) -> None:
        """Push ``tools_disabled`` to the running harness agent (hot update).

        No-op when the agent is not loaded — persisted config still applies on
        the next start via ``_build_harness_config``.
        """
        try:
            agent = self.get_agent(agent_id)
        except OctopError:
            return
        setter = getattr(agent, "set_tools_disabled", None)
        if callable(setter):
            from octop.infra.backend.isolation import (
                CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED,
                HOST_TOOLS,
                isolation_enabled,
            )

            if isolation_enabled(self._config):
                row = self.get_row(agent_id)
                owner = (
                    self._repos.user_repo.get(row.user_id)
                    if row is not None and row.user_id is not None
                    else None
                )
                is_admin_owner = bool(owner is not None and owner.role == "admin")
                is_managed = self._repos.expert_assignment_repo.instance(agent_id) is not None
                if is_managed or not is_admin_owner:
                    disabled = set(disabled) | CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED
                else:
                    disabled = set(disabled) | HOST_TOOLS
            setter(disabled)

    def strip_team_host_runtime_tools(self, agent_id: str) -> None:
        """Drop leftover MCP / connector tools on a running team host."""
        from octop.infra.agents.teams import is_team_agent

        if not is_team_agent(self.get_row(agent_id)):
            return
        try:
            agent = self.get_agent(agent_id)
        except OctopError:
            return
        configs = getattr(agent.config, "mcp_server_configs", None)
        mcp_tools = getattr(agent, "_mcp_tools", None)
        if configs:
            agent.config.mcp_server_configs = {}
        if mcp_tools:
            replace = getattr(agent, "replace_mcp_tools", None)
            if callable(replace):
                replace([])
        self.sync_effective_tools_disabled(agent_id)

    def sync_effective_tools_disabled(self, agent_id: str) -> None:
        """Hot-sync builtin + plugin denylist derived from current agent config."""
        from octop_harness.plugins import PluginRegistry

        from octop.infra.agents.settings.tool_catalog import effective_tools_disabled
        from octop.infra.agents.teams import host_tools_disabled, is_team_agent

        cfg = self.get_config(agent_id)
        global_plugins = (
            self._plugin_manager.global_enabled_map() if self._plugin_manager is not None else {}
        )
        registered = [(reg.plugin_id, reg.name) for reg in PluginRegistry().all_tools()]
        disabled = effective_tools_disabled(
            cfg,
            registered_plugin_tools=registered,
            global_plugins=global_plugins,
        )
        if is_team_agent(self.get_row(agent_id)):
            disabled = set(host_tools_disabled(disabled))
        self.sync_tools_disabled(agent_id, disabled)

    def _assert_agent_name_available(
        self,
        user_id: int | None,
        name: str,
        *,
        exclude_agent_id: str | None = None,
    ) -> None:
        if user_id is None:
            return
        for row in self._repos.agent_repo.list_by_user(user_id):
            if row.name == name and row.agent_id != exclude_agent_id:
                raise OctopError(
                    ErrorCode.AGENT_NAME_TAKEN,
                    f"agent name {name!r} already in use",
                )

    def _agent_config_dict(self, row: AgentRow) -> dict[str, Any]:
        cfg = parse_config_json(row.config_json)
        from octop.infra.backend.isolation import isolated_config, isolation_enabled

        cfg = isolated_config(overlay_skill_package_ids(cfg, row), config=self._config)
        if isolation_enabled(self._config):
            cfg["workspace_dir"] = str(self._paths.agents_dir / row.agent_id)
            cfg["backend"] = {"type": "pg_workspace"}
        return cfg

    def _backend_spec_for_row(
        self,
        row: AgentRow,
        *,
        cfg: dict[str, Any] | None = None,
        workspace_dir: Path | None = None,
    ) -> Any:
        if cfg is None:
            cfg = self._agent_config_dict(row)
        backend_spec = cfg.get("backend")
        if workspace_dir is None:
            workspace_dir = self.resolve_workspace_dir(row.agent_id)
        from octop.infra.backend.isolation import containerless_spec, isolation_enabled

        if isolation_enabled(self._config):
            return containerless_spec(self._paths, row.agent_id, workspace_dir)
        if backend_spec is None:
            return default_agent_backend_spec(workspace_dir)
        resolved = resolve_agent_backend_spec(
            backend_spec,
            repo=self._repos.storage_backend_repo,
        )
        # Windows: the dashboard defaults local backends to root_dir "/", which
        # resolves to a drive other than the workspace and breaks path checks.
        return windows_neutralize_host_root(resolved, workspace_dir=workspace_dir)

    def resolved_backend_spec(self, agent_id: str) -> Any:
        """Backend spec for *agent_id* with Octop docker enrichments applied."""
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            return None
        return self._prepare_docker_backend(self._backend_spec_for_row(row), row)

    def _owner_username(self, row: AgentRow) -> str | None:
        if row.user_id is None:
            return None
        owner = self._repos.user_repo.get(row.user_id)
        if owner is None:
            return None
        return owner.username or None

    @staticmethod
    def _spec_is_opensandbox(spec: Any) -> bool:
        return isinstance(spec, dict) and str(spec.get("type") or "").lower() == "opensandbox"

    def _prepare_docker_backend(self, backend: Any, row: AgentRow) -> Any:
        """Inject Octop docker defaults (prefix / agent_id / username) without overwrite."""
        if (
            not isinstance(backend, dict)
            or backend.get("type") != "docker"
            or backend.get("_octop_isolated")
        ):
            return backend
        from octop.infra.utils.env_file import env_file_path  # noqa: PLC0415

        enriched = enrich_docker_backend_spec(
            backend,
            agent_id=row.agent_id,
            username=self._owner_username(row),
        )
        return inject_docker_global_environment(enriched, env_file_path(self._paths.root))

    def _backend_workspace_for_row(
        self,
        row: AgentRow,
        *,
        cfg: dict[str, Any] | None = None,
        workspace_dir: Path | None = None,
        allow_ephemeral_remote: bool = False,
        read_only: bool = False,
    ) -> Any:
        """Resolve :class:`BackendWorkspace` for *row* without a running harness agent."""
        if self.runtime_shards is not None:
            self.runtime_shards.assert_user(row.user_id)
        self.runtime_last_used[row.agent_id] = time.monotonic()
        from octop_harness.backends import resolve_backend  # noqa: PLC0415
        from octop_harness.backends.workspace import BackendWorkspace  # noqa: PLC0415

        from octop.infra.agents.workspace.dir import system_files_path_from_config  # noqa: PLC0415
        from octop.infra.backend.opensandbox_deps import ensure_opensandbox_deps  # noqa: PLC0415

        if cfg is None:
            cfg = self._agent_config_dict(row)
        if workspace_dir is None:
            workspace_dir = self.resolve_workspace_dir(row.agent_id)
        backend = self._prepare_docker_backend(
            self._backend_spec_for_row(row, cfg=cfg, workspace_dir=workspace_dir),
            row,
        )
        if isinstance(backend, dict) and backend.get("_octop_pg_workspace"):
            from octop.infra.backend.pg_workspace import PgWorkspaceBackend

            pg_backend = PgWorkspaceBackend(
                agent_id=row.agent_id,
                repo=self._repos.agent_workspace_file_repo,
                object_root=self._paths.root / "company-runtime-skills",
                allowed_host_ro_roots=lambda: [
                    Path(root) for root in self.skill_package_dirs(row.agent_id)
                ],
                read_only=read_only,
            )
            return BackendWorkspace(
                pg_backend,
                workspace_dir,
                system_files_path=system_files_path_from_config(cfg),
            )
        if self._spec_is_opensandbox(backend) and not allow_ephemeral_remote:
            # Stopped-agent / seed fallback: do not create a throwaway remote sandbox.
            backend = {
                "type": "filesystem",
                "root_dir": str(workspace_dir),
                "virtual_mode": True,
            }
        elif self._spec_is_opensandbox(backend):
            ensure_opensandbox_deps(allow_install=True)
        from octop.infra.backend.compat import adapt_backend_protocol  # noqa: PLC0415

        return BackendWorkspace(
            adapt_backend_protocol(resolve_backend(backend, workspace_dir=workspace_dir)),
            workspace_dir,
            system_files_path=system_files_path_from_config(cfg),
        )

    async def _seed_expert_template(self, row: AgentRow, template_name: str) -> None:
        """Copy bundled expert files into the agent workspace before harness start."""
        if self._expert_catalog is None:
            logger.warning(
                "Agent %s: template_name=%r set but no expert_catalog configured; skipping",
                row.agent_id,
                template_name,
            )
            return

        expert = self._expert_catalog.get(template_name)
        if expert is None:
            logger.warning(
                "Agent %s: expert %r not found in catalog; skipping template copy",
                row.agent_id,
                template_name,
            )
            return

        from octop.infra.agents.experts.catalog import (  # noqa: PLC0415
            MANIFEST_FILENAME,
            seed_expert_directory,
        )

        expert_dir = self._expert_catalog.expert_dir(template_name)
        if not expert.files and not (expert_dir / MANIFEST_FILENAME).is_file():
            return

        if self._spec_is_opensandbox(self._backend_spec_for_row(row)):
            if self._harness_manager is None:
                logger.info(
                    "Agent %s: skip expert template seed until runtime (ephemeral OpenSandbox)",
                    row.agent_id,
                )
                return
            try:
                workspace = self._harness_manager.get_agent(row.agent_id).agent.workspace
            except KeyError:
                logger.info(
                    "Agent %s: skip expert template seed until runtime (ephemeral OpenSandbox)",
                    row.agent_id,
                )
                return
        else:
            workspace = self._backend_workspace_for_row(row)
        try:
            count = await seed_expert_directory(
                expert_dir=expert_dir,
                workspace=workspace,
                seed_paths=expert.files,
            )
        except Exception as exc:
            logger.warning(
                "Agent %s: expert template %r seed failed: %s",
                row.agent_id,
                template_name,
                exc,
            )
            return
        logger.info(
            "Agent %s: seeded expert template %r (%d files)",
            row.agent_id,
            template_name,
            count,
        )

    def _build_harness_config(self, row: AgentRow) -> HarnessAgentConfig:
        """Convert an AgentRow into a HarnessAgentConfig."""
        from octop_harness.middleware.bootstrap import bootstrap_marker_exists  # noqa: PLC0415

        from octop.infra.agents.workspace.dir import (  # noqa: PLC0415
            harness_workspace_path,
            resolve_workspace_host_path,
            system_files_path_from_config,
        )

        cfg = self._agent_config_dict(row)
        raw = cfg.get("workspace_dir")
        stored = self._repos.agent_repo.get(row.agent_id) is not None
        if isinstance(raw, str) and raw.strip() and stored:
            # Host mkdir may remap an unwritable leftover (e.g. /root/.octop/…)
            # and persist the new path; re-read so harness gets that string.
            workspace_dir = self.resolve_workspace_dir(row.agent_id)
            persisted = self.get_config(row.agent_id)
            if persisted:
                cfg = persisted
            raw = cfg.get("workspace_dir")
            if isinstance(raw, str) and raw.strip():
                harness_workspace = harness_workspace_path(raw, cfg)
            else:
                harness_workspace = workspace_dir
        elif isinstance(raw, str) and raw.strip():
            # Unit tests pass an in-memory row that is not in the repo.
            from octop.infra.backend.isolation import isolation_enabled

            harness_workspace = harness_workspace_path(raw, cfg)
            workspace_dir = resolve_workspace_host_path(raw, cfg)
            if not isolation_enabled(self._config):
                workspace_dir.mkdir(parents=True, exist_ok=True)
        else:
            # Legacy / incomplete row: backfill classic host workspace (also
            # lifts profile keys such as skill_package_ids into columns).
            workspace_dir = self.resolve_workspace_dir(row.agent_id)
            harness_workspace = workspace_dir
            persisted = self.get_config(row.agent_id)
            if persisted:
                cfg = persisted

        backend = self._backend_spec_for_row(row, cfg=cfg, workspace_dir=workspace_dir)
        ws = self._backend_workspace_for_row(
            row,
            cfg=cfg,
            workspace_dir=workspace_dir,
            allow_ephemeral_remote=self._spec_is_opensandbox(backend),
        )

        from octop.infra.agents.teams import is_team_agent  # noqa: PLC0415

        team_host = is_team_agent(row)

        cron_tools: list[Any] | None = None
        if not team_host and self._cron_manager is not None:
            from octop.infra.cron.tools import build_cronjob_tools  # noqa: PLC0415

            cron_tools = build_cronjob_tools(self._cron_manager)

        from types import SimpleNamespace  # noqa: PLC0415

        from octop.infra.knowledge.tools import build_knowledge_tools  # noqa: PLC0415

        knowledge_tools: list[Any] = []
        if not team_host:
            knowledge_tools = build_knowledge_tools(
                SimpleNamespace(
                    knowledge_repo=self._repos.knowledge_repo,
                    settings_repo=self._repos.settings_repo,
                    provider_repo=self._repos.provider_repo,
                )
            )

        from octop_harness.plugins import PluginRegistry, build_plugin_tools  # noqa: PLC0415

        from octop.infra.agents.plugins.plugin_tool_defaults import (  # noqa: PLC0415
            agent_plugin_enabled,
            expand_plugin_tools_default_on,
        )

        global_plugins = (
            self._plugin_manager.global_enabled_map() if self._plugin_manager is not None else {}
        )
        registered = [(reg.plugin_id, reg.name) for reg in PluginRegistry().all_tools()]
        agent_plugins = cfg.get("plugins")
        agent_plugins_map = agent_plugins if isinstance(agent_plugins, dict) else {}
        effective_plugins = dict(global_plugins)
        plugin_tools: list[Any] = []
        if not team_host:
            for plugin in PluginRegistry().list_plugins():
                if not agent_plugin_enabled(agent_plugins_map, plugin.manifest.id):
                    effective_plugins[plugin.manifest.id] = False
            mount_plugins = expand_plugin_tools_default_on(
                agent_plugins_map,
                registered_tools=registered,
                global_plugins=effective_plugins,
            )
            plugin_tools = build_plugin_tools(
                agent_plugins=mount_plugins,
                global_plugins=effective_plugins,
            )
        else:
            for plugin in PluginRegistry().list_plugins():
                effective_plugins[plugin.manifest.id] = False
        # Plugin authors may register tools with non-ASCII (e.g. Chinese) names,
        # which strict LLM tool-name APIs reject. Rewrite them to legal names
        # before binding, keeping the original in the description. Config keys
        # and the plugin-side closures still use the original names.
        from octop.infra.agents.plugins.plugin_tool_names import (  # noqa: PLC0415
            extract_original_plugin_label,
            sanitize_plugin_tool_names,
        )

        sanitize_plugin_tool_names(
            plugin_tools,
            reserved={str(getattr(t, "name", "")) for t in [*(cron_tools or []), *knowledge_tools]},
        )
        self._plugin_tool_labels[row.agent_id] = {
            str(getattr(tool, "name", "")): label
            for tool in plugin_tools
            if (label := extract_original_plugin_label(str(getattr(tool, "description", "") or "")))
        }
        plugin_middleware = PluginRegistry().build_middleware_chain(
            global_enabled=effective_plugins
        )
        global_policy = self._security.harness_policy()
        agent_override = cfg.get("security") if isinstance(cfg.get("security"), dict) else None
        policy = SecurityPolicy.merge(global_policy, agent_override)

        from octop.infra.agents.middleware.binary_read_guard import BinaryReadGuardMiddleware
        from octop.infra.agents.middleware.browser_profile import BrowserProfileMiddleware
        from octop.infra.agents.middleware.device_tools import (
            DeviceToolGuardMiddleware,
            DeviceToolsMiddleware,
        )
        from octop.infra.agents.middleware.execution_budget import ExecutionBudgetMiddleware
        from octop.infra.agents.middleware.expert_access import ExpertAccessMiddleware
        from octop.infra.agents.middleware.history_roles import HistoryRolesMiddleware
        from octop.infra.agents.middleware.model_access import ModelAccessMiddleware
        from octop.infra.agents.middleware.octop_ui_offload import OctopUiOffloadMiddleware
        from octop.infra.agents.middleware.reasoning import ReasoningRequestMiddleware
        from octop.infra.agents.middleware.thread_artifacts import ThreadArtifactsMiddleware
        from octop.infra.agents.middleware.token_quota import TokenQuotaMiddleware
        from octop.infra.agents.middleware.workspace_image import (
            WorkspaceImageMaterializeMiddleware,
        )
        from octop.infra.db.repos.devices import DeviceRepo
        from octop.infra.knowledge.hint import KnowledgeSearchHintMiddleware

        # FilesystemGuard + ModelSettings live in octop-harness (auto-mounted).
        # BinaryReadGuard stays Octop-specific (inbound/attachment product policy).
        # ThreadArtifacts writes workspace paths onto threads after successful tools.
        # WorkspaceImageMaterialize expands path-only vision refs at model-call time.
        # OctopUiOffload stays innermost so every outer middleware observes the
        # slimmed content consistently; it only touches octop_ui plugin envelopes,
        # disjoint from the file-tool results ThreadArtifacts cares about.
        device_policy = DeviceToolsMiddleware(
            lambda: self.device_manager, lambda: DeviceRepo(self._repos.db)
        )
        agent_middleware: list[Any] = [
            DeviceToolGuardMiddleware(device_policy),
            *plugin_middleware,
            ExpertAccessMiddleware(
                self._repos, row.agent_id, lambda: getattr(self, "employee_resources", None)
            ),
            ModelAccessMiddleware(self._repos, row.agent_id),
            TokenQuotaMiddleware(
                policy_repo=self._repos.user_policy_repo,
                usage_repo=self._repos.usage_repo,
            ),
            ExecutionBudgetMiddleware(),
            ReasoningRequestMiddleware(),
            device_policy,
            HistoryRolesMiddleware(),
            KnowledgeSearchHintMiddleware(),
            BrowserProfileMiddleware(),
            BinaryReadGuardMiddleware(),
            WorkspaceImageMaterializeMiddleware(workspace=ws),
            ThreadArtifactsMiddleware(
                thread_repo=self._repos.thread_repo,
                workspace_dir=harness_workspace,
                agent_id=row.agent_id,
            ),
            OctopUiOffloadMiddleware(),
        ]

        merged_tools: list[Any] = []
        if cron_tools:
            merged_tools.extend(cron_tools)
        merged_tools.extend(knowledge_tools)
        merged_tools.extend(plugin_tools)
        # agent_list / ask_agent: PeerAgentMiddleware (team_enabled=True), not config.tools.

        acp_section = cfg.get("acp")
        acp_raw: dict[str, Any] = acp_section if isinstance(acp_section, dict) else {}
        from octop_harness.acp.models import ACPConfig

        if team_host:
            acp_raw = {}
            acp_config = ACPConfig.from_dict({"runners": {}})
        else:
            acp_user_id = row.user_id
            if acp_user_id is None:
                acp_user_id = self._connector_user_override.get(row.agent_id)
            runners_dict = (
                self._acp_settings.load_runners(acp_user_id) if acp_user_id is not None else {}
            )
            acp_config = ACPConfig.from_dict({"runners": runners_dict})

        system_prompt = row.system_prompt
        memory: tuple[str, ...] | None = None
        if not team_host and not bootstrap_marker_exists(ws):
            system_prompt = None
            memory = ()

        mcp_server_configs: dict[str, Any] = {}
        if not team_host:
            uid = self._connector_uid_for(row)
            if uid is not None:
                mcp_server_configs = build_mcp_server_configs_for_user(
                    svc=self._connector_svc,
                    connector_repo=self._repos.connector_repo,
                    user_id=uid,
                    agent_id=row.agent_id,
                    agent_user_id=row.user_id,
                    config=self._config,
                )
            elif row.user_id is None:
                logger.warning(
                    "_build_harness_config agent=%s agent.user_id=NULL and no "
                    "connector_user_override — mcp_server_configs will be empty "
                    "(shared agent needs chat user id)",
                    row.agent_id,
                )

            from octop.infra.utils.env_file import (  # noqa: PLC0415
                env_file_path,
                load_env_file,
                overlay_stdio_mcp_configs,
            )

            mcp_server_configs = overlay_stdio_mcp_configs(
                mcp_server_configs,
                load_env_file(env_file_path(self._paths.root)),
            )

        skill_dirs: list[str] = []
        plugin_skills_disabled: set[str] = set()
        if not team_host:
            configured_skill_dirs = self._normalize_skills_dir_config(cfg.get("skills"))
            package_skill_dirs = (
                self.skill_package_dirs(row.agent_id)
                if self._backend_supports_host_skill_packages(
                    backend,
                    workspace_dir=workspace_dir,
                )
                else []
            )
            skill_dirs = configured_skill_dirs + package_skill_dirs
            if self._plugin_manager is not None:
                for plugin_item in self._plugin_manager.list_installed():
                    plugin_id = str(plugin_item.get("id") or "")
                    if plugin_id and (
                        plugin_item.get("enabled", True) is False
                        or not agent_plugin_enabled(agent_plugins_map, plugin_id)
                    ):
                        plugin_skills_disabled.update(
                            self._plugin_manager.plugin_skill_names(plugin_id)
                        )

        from octop.infra.agents.workspace.execute_env import (
            inject_agent_execute_env,  # noqa: PLC0415
        )

        backend = inject_agent_execute_env(
            self._prepare_docker_backend(backend, row),
            paths=self._paths,
            row=row,
            workspace_dir=workspace_dir,
            cfg=cfg,
        )
        # OpenSandbox.create is not idempotent — reuse the instance already
        # wrapped by ``ws`` so start does not spawn a second remote sandbox.
        # The same reuse applies when the workspace wrap adapted an older
        # read/ls surface (S3 / Postgres / COS / …) to ReadResult/LsResult.
        from octop.infra.backend.compat import (  # noqa: PLC0415
            is_adapted_backend,
            is_remote_backend_spec,
        )

        harness_backend: Any = (
            ws.backend
            if (
                (
                    isinstance(backend, dict)
                    and (backend.get("_octop_pg_workspace") or backend.get("_octop_isolated"))
                )
                or self._spec_is_opensandbox(backend)
                or is_adapted_backend(ws.backend)
                or is_remote_backend_spec(backend)
            )
            else backend
        )

        from octop.infra.backend.isolation import (
            CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED,
            HOST_TOOLS,
            append_containerless_guidance,
            external_sandbox_mcp_config,
            isolation_enabled,
        )

        containerless = isolation_enabled(self._config)
        effective_system_prompt = (
            append_containerless_guidance(system_prompt)
            if containerless and not team_host and system_prompt is not None
            else system_prompt
        )

        harness_cfg = _mgr_mod().HarnessAgentConfig(
            name=_mgr_mod()._memory_namespace(row.agent_id),
            workspace_dir=harness_workspace,
            system_files_path=system_files_path_from_config(cfg),
            # Memory aux LLM (extraction / promotion) needs a concrete ref; fall
            # back to the same resolution AUTO chat routing uses (active model
            # first, else first usable) — so promotion works whenever chat does.
            # Per-turn AUTO routing is unaffected: the gateway resolves models via
            # ``resolve_explicit_default_model`` directly.
            default_model=(
                self._providers.resolve_explicit_default_model(row, cfg)
                or self.resolve_fallback_model_ref()
            ),
            system_prompt=effective_system_prompt,
            memory=memory,
            backend=harness_backend,  # spec, or live PgWorkspaceBackend / OpenSandbox instance
            mcp_server_configs=mcp_server_configs,
            tools=merged_tools or None,
            middleware=agent_middleware or None,
            bootstrap_enabled=not team_host and not containerless,
            acp_runners=acp_config.runners,
            acp_delegate_enabled=bool(acp_raw.get("tool_enabled", False)),
            skills_disabled=frozenset(_mgr_mod().skills_disabled_set(cfg) | plugin_skills_disabled),
            skills_dir=skill_dirs or None,
            default_timezone=self._config.default_timezone,
            log_dir=str(self.paths.logs_dir),
            media_generation=self._media_generation.harness_config(),
            **_mgr_mod()._memory_extract_settings(
                cfg, is_ref_usable=self._providers.is_model_ref_usable
            ),
            **_mgr_mod()._resolve_memory_backend_kwargs(
                preserve_memory_layout(cfg, parse_config_json(row.config_json)),
                workspace_dir=workspace_dir,
                config=self._config,
            ),
        )
        if "tools_disabled" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            from octop.infra.agents.settings.tool_catalog import effective_tools_disabled
            from octop.infra.agents.teams import host_tools_disabled

            disabled = effective_tools_disabled(
                cfg,
                registered_plugin_tools=registered,
                global_plugins=global_plugins,
            )
            is_managed = self._repos.expert_assignment_repo.instance(row.agent_id) is not None
            if is_managed:
                # The initial assignment mode executes only the selected expert.
                disabled = set(disabled) | {"ask_agent", "agent_list", "task"}
            if team_host:
                disabled = set(host_tools_disabled(disabled))

            if containerless:
                owner = self._repos.user_repo.get(row.user_id) if row.user_id is not None else None
                is_admin_owner = bool(owner is not None and owner.role == "admin")
                if is_managed or not is_admin_owner:
                    disabled = set(disabled) | CONTAINERLESS_EMPLOYEE_TOOLS_DISABLED
                else:
                    disabled = set(disabled) | HOST_TOOLS
                harness_cfg.acp_runners = {}
                harness_cfg.acp_delegate_enabled = False
                filtered_mcp = {
                    key: value
                    for key, value in mcp_server_configs.items()
                    if isinstance(value, dict)
                    and value.get("transport") != "stdio"
                    and not value.get("command")
                }
                if not team_host:
                    for key, value in external_sandbox_mcp_config().items():
                        filtered_mcp.setdefault(key, value)
                harness_cfg.mcp_server_configs = filtered_mcp
            harness_cfg.tools_disabled = frozenset(disabled)
        applied = policy.apply_to_config(harness_cfg)
        applied = self._apply_team_host_config(applied, row)
        applied = self._merge_agently_write_interrupts(
            applied, self._connector_uid_for(row) if not team_host else None
        )
        interrupt_on = apply_session_bypass(applied.interrupt_on, self._hitl_session_store)
        if interrupt_on is not applied.interrupt_on:
            applied = replace(applied, interrupt_on=interrupt_on)
        if applied.model_retry_enabled:
            from langchain.agents.middleware import ModelRetryMiddleware

            bound_agent_id = row.agent_id

            def _on_model_retry_failure(exc: Exception) -> str:
                return cast(
                    str,
                    _mgr_mod()._model_retry_on_failure(exc, agent_id=bound_agent_id, manager=self),
                )

            applied = replace(
                applied,
                model_retry_enabled=False,
                middleware=[
                    ModelRetryMiddleware(
                        max_retries=applied.model_retry_max_retries,
                        initial_delay=applied.model_retry_initial_delay,
                        max_delay=applied.model_retry_max_delay,
                        on_failure=_on_model_retry_failure,
                    ),
                    *(applied.middleware or []),
                ],
            )
        return replace(
            applied,
            tool_guard_rules_dir=str(self._tool_guard_rules.rules_dir),
        )

    def _install_team_host_dispatch(self) -> None:
        """Team hosts always enqueue inbox work, even on harness 1.0.8 (default sync)."""
        from octop.infra.agents.teams import is_team_agent
        from octop.infra.agents.teams.team_manager import wire_host_dispatch

        team = getattr(self._harness_manager, "team", None)
        if team is None:
            return
        proc = self._team_processor
        room = getattr(proc, "teams", proc)
        installer = getattr(room, "install_host_dispatch", None)
        if callable(installer):
            installer(team)
            return
        wire_host_dispatch(
            team,
            is_team=lambda agent_id: is_team_agent(self.get_row(agent_id)),
            stream_peer=getattr(room, "stream_peer_to_room", None)
            or getattr(proc, "stream_team_peer_to_room", None),
            stream_host=getattr(room, "stream_host_followup_to_room", None),
            take_prompt=getattr(room, "take_peer_prompt", None)
            or getattr(proc, "take_team_peer_prompt", None),
        )

    def _agently_write_interrupts(self, user_id: int | None) -> dict[str, Any]:
        from octop.infra.connectors.gateway.adapters.agently_cli import write_interrupt_on

        if user_id is None:
            return {}
        return write_interrupt_on(
            [
                inst.mcp_server_name
                for inst in self._repos.connector_repo.list_visible(user_id)
                if inst.kind == "agently-cli" and inst.status == "active"
            ]
        )

    def _merge_agently_write_interrupts(
        self, cfg: HarnessAgentConfig, user_id: int | None
    ) -> HarnessAgentConfig:
        extra = self._agently_write_interrupts(user_id)
        if not extra:
            return cfg
        return replace(cfg, interrupt_on={**(cfg.interrupt_on or {}), **extra})

    def _apply_team_host_config(self, cfg: HarnessAgentConfig, row: Any) -> HarnessAgentConfig:
        from octop.infra.agents.teams import host_system_prompt, host_tools_disabled, is_team_agent

        if not is_team_agent(row):
            if "peer_invoke_mode" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
                return replace(cfg, peer_invoke_mode="sync")
            return cfg
        updates: dict[str, Any] = {}
        if "tools_disabled" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["tools_disabled"] = host_tools_disabled(
                frozenset(getattr(cfg, "tools_disabled", ()) or ())
            )
        if "team_peers" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["team_peers"] = tuple(self._teams.member_ids(row.agent_id))
        if "peer_invoke_mode" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["peer_invoke_mode"] = "async"
        if "mcp_server_configs" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["mcp_server_configs"] = {}
        if "skills_dir" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["skills_dir"] = None
        if "tools" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["tools"] = None
        if "subagents_auto_load" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["subagents_auto_load"] = False
        if "bootstrap_enabled" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["bootstrap_enabled"] = False
        if "system_prompt" in _mgr_mod()._HARNESS_AGENT_CONFIG_FIELDS:
            updates["system_prompt"] = host_system_prompt(row, self._repos.user_repo)
        return replace(cfg, **updates) if updates else cfg
