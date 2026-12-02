"""Shared typing contract for internal AgentManager mixins."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop_harness import HarnessAgent, HarnessAgentConfig, HarnessAgentManager
    from octop_harness.registry import AgentEntry

    from octop.config import OctopConfig
    from octop.infra.agents.experts.catalog import ExpertCatalog
    from octop.infra.agents.memory.slim import MemorySlimCoordinator
    from octop.infra.agents.plugins.manager import PluginManager
    from octop.infra.agents.providers import ProviderStore
    from octop.infra.agents.security import SecuritySettingsStore, ToolGuardRulesStore
    from octop.infra.agents.security.hitl_session import HitlSessionPolicyStore
    from octop.infra.agents.settings.acp import ACPSettingsStore
    from octop.infra.agents.settings.langfuse import LangfuseSettingsStore
    from octop.infra.agents.settings.media_generation import MediaGenerationSettingsStore
    from octop.infra.connectors.service import ConnectorService
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.repos.agents import AgentRow
    from octop.infra.db.services import RepoBundle
    from octop.infra.errors import OctopError
    from octop.infra.utils.paths import PathLayout


class _ManagerMixinBase:
    """Empty runtime base supplying shared attribute/method types under TYPE_CHECKING."""

    if TYPE_CHECKING:
        _repos: RepoBundle
        _paths: PathLayout
        _config: OctopConfig
        device_manager: Any
        employee_resources: Any
        execution: Any
        runtime_shards: Any
        runtime_last_used: dict[str, float]
        _runtime_config_dirty: set[str]
        _expert_catalog: ExpertCatalog | None
        _plugin_manager: PluginManager | None
        _cron_manager: CronManager | None
        _team_processor: Any | None
        _hitl_session_store: HitlSessionPolicyStore | None
        _team_jobs: Any
        _teams: Any
        _harness_manager: HarnessAgentManager | None
        memory_slim: MemorySlimCoordinator
        _lock: asyncio.Lock
        _shared_instance_lock: asyncio.Lock
        _agent_lifecycle_locks: dict[str, asyncio.Lock]
        _thread_execution_locks: dict[tuple[str, str], asyncio.Lock]
        _active_invocations: dict[str, int]
        _invocation_waiters: dict[str, int]
        _history_backfills: dict[str, asyncio.Event]
        _reload_dirty: set[str]
        _reload_worker_running: dict[str, bool]
        _reload_tasks: dict[str, asyncio.Task[None]]
        _bootstrap_graph_refresh_pending: set[str]
        _bootstrap_display: dict[str, bool]
        _connector_user_override: dict[str, int]
        _langfuse: LangfuseSettingsStore
        _media_generation: MediaGenerationSettingsStore
        _security: SecuritySettingsStore
        _acp_settings: ACPSettingsStore
        _tool_guard_rules: ToolGuardRulesStore
        _providers: ProviderStore
        _connector_svc: ConnectorService
        _mcp_tool_cache: dict[tuple[int, str, str], list[Any]]
        _mcp_tool_cache_locks: dict[tuple[int, str], asyncio.Lock]
        _mcp_tool_cache_guard: asyncio.Lock
        _plugin_tool_labels: dict[str, dict[str, str]]

        @property
        def paths(self) -> PathLayout: ...
        def _preserve_internal_layout(
            self,
            agent_id: str,
            cfg: dict[str, Any],
            *,
            pin_workspace_dir: bool = False,
        ) -> dict[str, Any]: ...
        async def start(self, agent_id: str) -> None: ...
        def _octop_harness_or_none(self, agent_id: str) -> HarnessAgent | None: ...
        async def stop(self, agent_id: str) -> None: ...
        def _quiesce_octop_memory(self, agent_id: str) -> None: ...
        def get_row(self, agent_id: str) -> AgentRow | None: ...
        def list_agents(self, user_id: int) -> list[AgentRow]: ...
        def list_rows(self) -> list[AgentRow]: ...
        def get_config(self, agent_id: str) -> dict[str, Any]: ...
        def find_agents_using_provider(self, provider_name: str) -> list[dict[str, str]]: ...
        def strip_team_host_runtime_tools(self, agent_id: str) -> None: ...
        def persist_harness_config(
            self, agent_id: str, cfg: dict[str, Any], **extra: Any
        ) -> None: ...
        def resolve_workspace_dir(
            self, agent_id: str, *, persist_if_missing: bool = True
        ) -> Path: ...
        def get_agent(self, agent_id: str) -> HarnessAgent: ...
        async def ensure_runtime(self, agent_id: str) -> HarnessAgent: ...
        def _unavailable_error(self, agent_id: str) -> OctopError: ...
        def get_thread_model(self, agent_id: str, thread_id: str) -> str | None: ...
        def resolve_fallback_model_ref(self) -> str | None: ...
        async def reload(self, agent_id: str) -> None: ...
        async def reload_all(self) -> None: ...
        def reload_octop_harnesss(self) -> None: ...
        async def _get_or_load_mcp_tools(
            self,
            user_id: int,
            server_name: str,
            spec: dict[str, Any],
        ) -> list[Any]: ...
        def default_mcp_servers(self, agent_id: str) -> list[str]: ...
        def default_knowledge_base_ids(self, agent_id: str) -> list[str]: ...
        async def _attach_gateway_tools(
            self,
            agent: HarnessAgent,
            *,
            agent_id: str,
            user_id: int,
            server_names: list[str],
        ) -> None: ...
        def sync_skill_package_dirs(self, agent_id: str) -> None: ...
        def validate_mcp_servers(self, user_id: int, mcp_servers: list[str]) -> list[str]: ...
        def sync_tools_disabled(self, agent_id: str, disabled: set[str]) -> None: ...
        def sync_effective_tools_disabled(self, agent_id: str) -> None: ...
        async def _start_agent(
            self, row: AgentRow, *, init_workspace: bool = True
        ) -> HarnessAgent | None: ...
        def _mark_bootstrap_graph_refresh_pending(
            self, agent_id: str, agent: HarnessAgent
        ) -> None: ...
        def _agent_config_dict(self, row: AgentRow) -> dict[str, Any]: ...
        def _backend_spec_for_row(
            self,
            row: AgentRow,
            *,
            cfg: dict[str, Any] | None = None,
            workspace_dir: Path | None = None,
        ) -> Any: ...
        def resolved_backend_spec(self, agent_id: str) -> Any: ...
        @staticmethod
        def _spec_is_opensandbox(spec: Any) -> bool: ...
        def _prepare_docker_backend(self, backend: Any, row: AgentRow) -> Any: ...
        def _backend_workspace_for_row(
            self,
            row: AgentRow,
            *,
            cfg: dict[str, Any] | None = None,
            workspace_dir: Path | None = None,
            allow_ephemeral_remote: bool = False,
            read_only: bool = False,
        ) -> Any: ...
        async def _seed_expert_template(self, row: AgentRow, template_name: str) -> None: ...
        async def _reload_agent(self, agent_id: str, *, except_run: str = "") -> None: ...
        def _schedule_reload(self, agent_id: str) -> None: ...
        def _refresh_peer_entry(self, entry: AgentEntry) -> None: ...
        def _connector_uid_for(
            self,
            row: AgentRow,
            *,
            connector_user_id: int | None = None,
        ) -> int | None: ...
        def _build_harness_config(self, row: AgentRow) -> HarnessAgentConfig: ...
        def _install_team_host_dispatch(self) -> None: ...
        def _agently_write_interrupts(self, user_id: int | None) -> dict[str, Any]: ...
        def _apply_team_host_config(
            self, cfg: HarnessAgentConfig, row: Any
        ) -> HarnessAgentConfig: ...
