"""AgentManager — process-wide singleton managing all HarnessAgent instances."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, cast

from octop_harness import HarnessAgent, HarnessAgentConfig, HarnessAgentManager

from octop.i18n.domains.agents import (
    AGENT_START_TIMEOUT,
)
from octop.infra.agents.memory.backend import (
    memory_backend_from_agent_config,
)
from octop.infra.agents.memory.slim import MemorySlimCoordinator
from octop.infra.agents.providers import ProviderStore
from octop.infra.agents.security import SecuritySettingsStore, ToolGuardRulesStore
from octop.infra.agents.security.hitl_session import (
    HitlSessionPolicyStore,
    hitl_thread_scope,
    thread_id_from_request,
)
from octop.infra.agents.settings.acp import ACPSettingsStore
from octop.infra.agents.settings.langfuse import LangfuseSettingsStore
from octop.infra.agents.settings.media_generation import (
    MediaGenerationSettingsStore,
)
from octop.infra.agents.settings.profile import (
    dump_id_list,
    dumps_config,
    extract_profile_from_config,
    parse_config_json,
    strip_profile_config,
)
from octop.infra.agents.settings.runtime_limits import (
    AGENT_RUNTIME_CONFIG_KEYS,
    merge_agent_runtime_values,
)
from octop.infra.backend.isolation import (
    isolated_config,
    isolation_enabled,
    require_personal_server_execution,
)
from octop.infra.connectors.service import ConnectorService
from octop.infra.db.repos.audit import ACTOR_SYSTEM
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.turn_failure import turn_model_scope
from octop.infra.utils.ulid import new_short_id

if TYPE_CHECKING:
    from octop.config import OctopConfig
    from octop.infra.agents.experts.catalog import ExpertCatalog
    from octop.infra.agents.plugins.manager import PluginManager
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.repos.agents import AgentRow
    from octop.infra.db.services import RepoBundle
    from octop.infra.utils.paths import PathLayout

from octop.infra.agents._manager_lifecycle import AgentLifecycleMixin
from octop.infra.agents._manager_mcp import AgentMcpMixin
from octop.infra.agents._manager_resources import AgentResourcesMixin

logger = logging.getLogger(__name__)


def _model_retry_on_failure(
    exc: Exception,
    *,
    agent_id: str = "",
    manager: AgentManager | None = None,
) -> str:
    # Feed a specific, model-visible prompt instead of raising. Inbox jobs still
    # mark failed when the reply carries MODEL_RETRY_FAILURE_MARK.
    from octop.i18n.domains.stream import exception_display_message, model_retry_failure_prompt
    from octop.infra.agents.security.hitl_session import current_hitl_thread_id
    from octop.infra.metrics import METRICS
    from octop.infra.utils.turn_failure import current_turn_model, log_turn_failure

    thread_id = current_hitl_thread_id() or ""
    model = current_turn_model()
    if not model and manager is not None and agent_id and thread_id:
        with suppress(Exception):
            model = manager.get_thread_model(agent_id, thread_id) or ""
    if not model and manager is not None and agent_id:
        with suppress(Exception):
            row = manager.get_row(agent_id)
            if row is not None:
                model = (row.default_model or "").strip()
    log_turn_failure(
        "model_retry",
        detail=exception_display_message(exc),
        agent_id=agent_id,
        thread_id=thread_id,
        model=model,
        exc=exc,
        level=logging.ERROR,
    )
    METRICS.inc("stream_errors_total")
    return model_retry_failure_prompt(exc, "en")


# Bounded parallelism for awaited provider/active-model reload batches.
_PROVIDER_RELOAD_CONCURRENCY = 6
# One hung remote backend must not block ``octop run`` from serving HTTP.
_AGENT_BOOT_START_TIMEOUT = 60.0

# octop-memory builds SQLite table names as ``{namespace}_*``. The namespace
# must be a valid bare SQL identifier: start with a letter, only [A-Za-z0-9_].
_MEMORY_NS_PREFIX = "agent_"

_AGENT_STATES_NEEDING_MODEL_RELOAD = frozenset({"failed", "created"})

_HARNESS_AGENT_CONFIG_FIELDS = frozenset(item.name for item in fields(HarnessAgentConfig))


def _memory_namespace(agent_id: str) -> str:
    return f"{_MEMORY_NS_PREFIX}{agent_id}"


def skills_disabled_set(cfg: dict[str, Any]) -> set[str]:
    """Return the set of disabled skill slugs from agent config."""
    raw = cfg.get("skills_disabled")
    if isinstance(raw, list):
        return {str(x) for x in raw}
    return set()


def tools_disabled_set(cfg: dict[str, Any]) -> set[str]:
    """Return disabled built-in tool names from agent config (critical stripped)."""
    from octop.infra.agents.settings.tool_catalog import tools_disabled_set as _tools_disabled_set

    return _tools_disabled_set(cfg)


def skill_package_ids_list(cfg: dict[str, Any]) -> list[str]:
    """Return non-empty skill package ids from agent config."""
    raw = cfg.get("skill_package_ids")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]


def _memory_aux_model_settings(
    mem: dict[str, Any],
    supported_fields: frozenset[str],
    is_ref_usable: Callable[[str], bool] | None,
) -> dict[str, Any]:
    """Map the ``memory.aux_model`` ref onto both harness extraction tiers.

    A stale ref (provider deleted / model disabled since it was saved) is
    dropped with a warning so extraction falls back to the default model
    instead of failing at call time.
    """
    aux_model = mem.get("aux_model")
    if (
        not isinstance(aux_model, str)
        or not aux_model.strip()
        or "memory_aux_light_model" not in supported_fields
        or "memory_aux_heavy_model" not in supported_fields
    ):
        return {}
    ref = aux_model.strip()
    if is_ref_usable is not None and not is_ref_usable(ref):
        logger.warning(
            "memory aux_model %r no longer usable; falling back to the default model",
            ref,
        )
        return {}
    # One user-chosen model drives both extraction tiers.
    return {"memory_aux_light_model": ref, "memory_aux_heavy_model": ref}


def _memory_extract_settings(
    cfg: dict[str, Any],
    *,
    supported_fields: frozenset[str] = _HARNESS_AGENT_CONFIG_FIELDS,
    is_ref_usable: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Extract the ``memory`` config section into HarnessAgentConfig kwargs.

    Mirrors the shape written by the dashboard's ``PUT .../memory/extract-config``
    endpoint. Only recognized keys are forwarded; anything missing falls through
    to HarnessAgentConfig's own defaults, so an agent with no ``memory`` section
    behaves exactly as before.
    """
    mem = cfg.get("memory")
    if not isinstance(mem, dict):
        return {}
    out: dict[str, Any] = _memory_aux_model_settings(mem, supported_fields, is_ref_usable)
    if "memory_enabled" in supported_fields and isinstance(mem.get("memory_enabled"), bool):
        out["memory_enabled"] = mem["memory_enabled"]
    if "memory_extract_on_session_end" in supported_fields and isinstance(
        mem.get("extract_on_session_end"), bool
    ):
        out["memory_extract_on_session_end"] = mem["extract_on_session_end"]
    mode = mem.get("extract_trigger_mode")
    if mode in ("idle", "interval") and "memory_extract_trigger_mode" in supported_fields:
        out["memory_extract_trigger_mode"] = mode
    for src, dst in (
        ("extract_idle_seconds", "memory_extract_idle_seconds"),
        ("extract_interval_seconds", "memory_extract_interval_seconds"),
    ):
        val = mem.get(src)
        if (
            dst in supported_fields
            and isinstance(val, int | float)
            and not isinstance(val, bool)
            and val > 0
        ):
            out[dst] = float(val)

    # Aux-call options (#1360): read timeouts per tier, a default completion
    # budget, and vendor request extras for the aux LLM. Forward-compat: only
    # forwarded when the installed octop-harness knows the field.
    for src, dst in (
        ("extract_light_timeout_s", "memory_aux_light_timeout_s"),
        ("extract_heavy_timeout_s", "memory_aux_heavy_timeout_s"),
    ):
        val = mem.get(src)
        if (
            dst in supported_fields
            and isinstance(val, int | float)
            and not isinstance(val, bool)
            and val > 0
        ):
            out[dst] = float(val)
    max_tokens = mem.get("extract_max_tokens")
    # Harness 1.0.2 applies the extraction budget through this field; the
    # auxiliary-client fallback does not override the extractor's own budget.
    budget_field = (
        "memory_extract_max_tokens"
        if "memory_extract_max_tokens" in supported_fields
        else "memory_aux_max_tokens"
    )
    if (
        budget_field in supported_fields
        and isinstance(max_tokens, int)
        and not isinstance(max_tokens, bool)
        and max_tokens > 0
    ):
        out[budget_field] = max_tokens
    extra_body = mem.get("extract_extra_body")
    if "memory_aux_extra_body" in supported_fields and isinstance(extra_body, dict) and extra_body:
        out["memory_aux_extra_body"] = dict(extra_body)
    elif "memory_aux_thinking" in supported_fields and isinstance(extra_body, dict):
        template = extra_body.get("chat_template_kwargs")
        if isinstance(template, dict) and isinstance(template.get("enable_thinking"), bool):
            out["memory_aux_thinking"] = "on" if template["enable_thinking"] else "off"

    # octop-harness 0.9.5 predates the interval trigger fields. Keep
    # hot reload working against that release and approximate interval mode
    # with its per-session idle watchdog until a newer harness is installed.
    if (
        mode == "interval"
        and "memory_extract_trigger_mode" not in supported_fields
        and "memory_extract_idle_seconds" in supported_fields
    ):
        interval = mem.get("extract_interval_seconds")
        if isinstance(interval, int | float) and not isinstance(interval, bool) and interval > 0:
            out["memory_extract_idle_seconds"] = float(interval)
        logger.warning(
            "Installed octop-harness lacks interval memory extraction; "
            "falling back to the idle watchdog for this agent"
        )
    return out


def _resolve_memory_backend_kwargs(
    cfg: dict[str, Any],
    *,
    workspace_dir: Any,
    config: Any,
) -> dict[str, Any]:
    return memory_backend_from_agent_config(cfg, octop_config=config, workspace_dir=workspace_dir)


async def _fill_missing_subagent_colors(workspace: Any, rows: list[dict[str, Any]]) -> None:
    """Copy ``color`` from workspace frontmatter when harness omitted it."""
    missing = [row for row in rows if not str(row.get("color") or "").strip() and row.get("path")]
    if not missing:
        return
    aread = getattr(workspace, "aread_text", None)
    if not callable(aread):
        return
    from octop.infra.utils.frontmatter import parse_frontmatter

    for row in missing:
        path = str(row.get("path") or "")
        try:
            text = await aread(path)
        except (OSError, TypeError, ValueError):
            continue
        if not isinstance(text, str) or not text:
            continue
        meta, _body = parse_frontmatter(text)
        color = str(meta.get("color") or "").strip()
        if color:
            row["color"] = color


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

# Custom agent ids become workspace directory names (~/.octop/agents/<id>/),
# so restrict to a conservative slug charset — no separators, dots, or
# unicode — to keep every downstream path/URL usage safe.
_CUSTOM_AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{1,62}[a-zA-Z0-9]$")


def validate_custom_agent_id(agent_id: str) -> str:
    """Validate a user-supplied agent id; raise ``OctopError`` when invalid."""
    if not _CUSTOM_AGENT_ID_RE.fullmatch(agent_id):
        raise OctopError(
            ErrorCode.AGENT_ID_INVALID,
            "agent id must be 3-64 chars of letters/digits/underscore/hyphen, "
            "starting and ending with a letter or digit",
        )
    lowered = agent_id.lower()
    if lowered in _RESERVED_AGENT_IDS:
        raise OctopError(ErrorCode.AGENT_ID_INVALID, f"agent id {agent_id!r} is reserved")
    return agent_id


# Lowercase names that would collide with workspace-adjacent directories or
# well-known URL/route segments.
_RESERVED_AGENT_IDS = frozenset({"api", "admin", "agents", "experts"})


@dataclass
class AgentCreateSpec:
    """Input for :meth:`AgentManager.create`."""

    name: str
    agent_id: str | None = None
    user_id: int | None = None
    description: str | None = None
    persona_mbti: str | None = None
    default_model: str | None = None
    system_prompt: str | None = None
    icon: str | None = None
    template_name: str | None = None
    is_shared: bool = False
    icon_name: str | None = None
    icon_url: str | None = None
    color: str | None = None
    skill_package_ids: list[str] | None = None
    published_expert_id: str | None = None
    welcome_message: str | None = None
    knowledge_base_ids: list[str] | None = None
    mcp_servers: list[str] | None = None
    runtime_config: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    kind: str = "expert"
    member_ids: list[str] = field(default_factory=list)


def _sanitize_bound_mcp_tools(agent: Any) -> None:
    """Clamp MCP tool names already bound on *agent* to the 64-char LLM limit."""
    from octop.infra.agents.plugins.plugin_tool_names import sanitize_plugin_tool_names

    tools = list(getattr(agent, "_mcp_tools", []) or [])
    if not tools:
        return
    before = [str(getattr(t, "name", "")) for t in tools]
    sanitize_plugin_tool_names(tools)
    if before != [str(getattr(t, "name", "")) for t in tools]:
        agent.replace_mcp_tools(tools)


# ---------------------------------------------------------------------------
# AgentManager
# ---------------------------------------------------------------------------


class AgentManager(AgentLifecycleMixin, AgentMcpMixin, AgentResourcesMixin):
    """Thread-safe / async-safe registry and orchestrator for Octop agents."""

    def __init__(
        self,
        *,
        repos: RepoBundle,
        paths: PathLayout,
        config: OctopConfig | None = None,
        expert_catalog: ExpertCatalog | None = None,
        plugin_manager: PluginManager | None = None,
    ) -> None:
        self._repos = repos
        self._paths = paths
        from octop.config import OctopConfig as _OctopConfig  # noqa: PLC0415

        self._config = config or _OctopConfig()
        self.device_manager: Any = None
        self.employee_resources: Any = None
        self.execution: Any = None
        self.runtime_shards: Any = None
        self.runtime_last_used: dict[str, float] = {}
        self._runtime_config_dirty: set[str] = set()
        self._expert_catalog = expert_catalog
        self._plugin_manager = plugin_manager
        self._cron_manager: CronManager | None = None
        self._team_processor: Any | None = None
        self._hitl_session_store: HitlSessionPolicyStore | None = None
        from octop.infra.agents.teams import TeamJobTracker, TeamService

        self._team_jobs = TeamJobTracker()
        self._teams = TeamService(
            repos,
            self._team_jobs,
            config=self._config,
            workspace_for=self.workspace_for_agent,
        )
        self._harness_manager: HarnessAgentManager | None = None
        self.memory_slim = MemorySlimCoordinator(self)
        self._lock = asyncio.Lock()
        self._shared_instance_lock = asyncio.Lock()
        # Serialize start/reload per agent so parallel provider reloads cannot
        # double-register the same harness id ("already exists in the registry").
        self._agent_lifecycle_locks: dict[str, asyncio.Lock] = {}
        # Serialize harness execution per thread. Dashboard turns are queued by
        # the channel debounce lock, but POST /chat/hitl/resume (and cron)
        # drive the same checkpoint without it — two concurrent executions on
        # one thread interleave LangGraph checkpoint writes.
        self._thread_execution_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._active_invocations: dict[str, int] = {}
        self._invocation_waiters: dict[str, int] = {}
        self._history_backfills: dict[str, asyncio.Event] = {}
        self._reload_dirty: set[str] = set()
        self._reload_worker_running: dict[str, bool] = {}
        self._reload_tasks: dict[str, asyncio.Task[None]] = {}
        self._bootstrap_graph_refresh_pending: set[str] = set()
        self._bootstrap_display: dict[str, bool] = {}
        # Chat user id used to resolve connectors when agent.user_id is NULL (shared agents).
        self._connector_user_override: dict[str, int] = {}
        self._langfuse = LangfuseSettingsStore(
            settings_repo=repos.settings_repo,
            secret_repo=repos.secret_repo,
        )
        self._media_generation = MediaGenerationSettingsStore(
            settings_repo=repos.settings_repo,
            secret_repo=repos.secret_repo,
        )
        self._security = SecuritySettingsStore(settings_repo=repos.settings_repo)
        self._acp_settings = ACPSettingsStore(
            settings_repo=repos.settings_repo,
            agents_repo=repos.agent_repo,
        )
        self._tool_guard_rules = ToolGuardRulesStore(paths=paths)
        self._providers = ProviderStore(
            provider_repo=repos.provider_repo,
        )
        self._connector_svc = ConnectorService(
            repo=repos.connector_repo,
            secret_repo=repos.secret_repo,
            settings_repo=repos.settings_repo,
            config=self._config,
        )
        # User-scoped custom MCP tools: (user_id, server_name, fingerprint) -> tools
        self._mcp_tool_cache: dict[tuple[int, str, str], list[Any]] = {}
        self._mcp_tool_cache_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._mcp_tool_cache_guard = asyncio.Lock()
        # Sanitized plugin tool name → original label (per agent, rebuilt on reload).
        self._plugin_tool_labels: dict[str, dict[str, str]] = {}

    def replace_persistence(self, repos: RepoBundle, config: OctopConfig) -> None:
        """Retarget repos/config and rebuild settings stores after control-plane rebind."""
        self._repos = repos
        self._config = config
        self._teams.config = config
        self._langfuse = LangfuseSettingsStore(
            settings_repo=repos.settings_repo,
            secret_repo=repos.secret_repo,
        )
        self._media_generation = MediaGenerationSettingsStore(
            settings_repo=repos.settings_repo,
            secret_repo=repos.secret_repo,
        )
        self._security = SecuritySettingsStore(settings_repo=repos.settings_repo)
        self._acp_settings = ACPSettingsStore(
            settings_repo=repos.settings_repo,
            agents_repo=repos.agent_repo,
        )
        self._providers = ProviderStore(provider_repo=repos.provider_repo)
        self._connector_svc = ConnectorService(
            repo=repos.connector_repo,
            secret_repo=repos.secret_repo,
            settings_repo=repos.settings_repo,
            config=self._config,
        )

    def set_cron_manager(self, cron_manager: CronManager) -> None:
        """Attach the process-wide CronManager (must be set before boot())."""
        self._cron_manager = cron_manager

    def set_team_processor(self, team_processor: Any | None) -> None:
        """Attach harness TeamProcessor (GlobalProcessor); required before boot()."""
        self._team_processor = team_processor
        if self._harness_manager is not None:
            self._install_team_host_dispatch()

    def set_hitl_session_store(self, store: HitlSessionPolicyStore | None) -> None:
        """Attach the thread-scoped HITL bypass store (set before boot())."""
        self._hitl_session_store = store

    @property
    def teams(self) -> Any:
        return self._teams

    async def boot(self, *, lazy: bool = False) -> None:
        self._tool_guard_rules.ensure_seeded()
        providers = self._providers.build_harness_configs()
        self._harness_manager = HarnessAgentManager(
            providers=providers,
            langfuse=self._langfuse.harness_config(),
            team_processor=self._team_processor,
            log_dir=str(self.paths.logs_dir),
        )
        if self._harness_manager is not None:
            self._harness_manager.team.bind_peer_enrich(self._refresh_peer_entry)
            proc = self._team_processor
            if proc is not None:
                prepare = getattr(proc, "prepare_peer_session", None)
                after = getattr(proc, "record_peer_turn", None)
                if prepare is not None or after is not None:
                    self._harness_manager.team.bind_peer_session(prepare=prepare, after=after)
            self._install_team_host_dispatch()
            self._harness_manager.set_security_policy(self._security.harness_policy())

        # Source publication reads workspaces without starting every source expert.
        rows = (
            []
            if lazy or isolation_enabled(self._config)
            else self._repos.agent_repo.list_all(include_disabled=False)
        )
        if self.runtime_shards is not None:
            rows = [row for row in rows if self.runtime_shards.owns_user(row.user_id)]
        for row in rows:
            if row.last_state == "stopped":
                continue
            try:
                await asyncio.wait_for(
                    self._start_agent(row),
                    timeout=_AGENT_BOOT_START_TIMEOUT,
                )
            except TimeoutError:
                if self._octop_harness_or_none(row.agent_id) is not None:
                    self._repos.agent_repo.set_state(row.agent_id, "running", error=None)
                    logger.warning(
                        "Agent %s start exceeded %.0fs but is already registered",
                        row.agent_id,
                        _AGENT_BOOT_START_TIMEOUT,
                    )
                    continue
                logger.error(
                    "Agent %s start timed out after %.0fs; continuing boot",
                    row.agent_id,
                    _AGENT_BOOT_START_TIMEOUT,
                )
                self._repos.agent_repo.set_state(
                    row.agent_id,
                    "failed",
                    error=AGENT_START_TIMEOUT,
                )

    @property
    def providers(self) -> ProviderStore:
        return self._providers

    @property
    def security(self) -> SecuritySettingsStore:
        return self._security

    @property
    def acp_settings(self) -> ACPSettingsStore:
        return self._acp_settings

    @property
    def tool_guard_rules(self) -> ToolGuardRulesStore:
        return self._tool_guard_rules

    @property
    def langfuse(self) -> LangfuseSettingsStore:
        return self._langfuse

    @property
    def media_generation(self) -> MediaGenerationSettingsStore:
        return self._media_generation

    @property
    def paths(self) -> PathLayout:
        return self._paths

    @property
    def harness_manager(self) -> HarnessAgentManager | None:
        return self._harness_manager

    @property
    def octop_config(self) -> OctopConfig:
        return self._config

    async def create(
        self,
        spec: AgentCreateSpec,
        *,
        actor: str = ACTOR_SYSTEM,
        defer_bootstrap: bool = False,
        initialize_runtime: bool = True,
        workspace_initializer: Callable[[AgentRow, Any], Awaitable[None]] | None = None,
    ) -> AgentRow:
        """Create a new agent, persist to DB, and register with harness."""
        resources = getattr(self, "employee_resources", None)
        if (
            resources is not None
            and resources.publication is not None
            and spec.user_id == await resources.publication._source()
        ):
            defer_bootstrap = False
        async with self._lock:
            from octop.infra.users.expert_access import ExpertAccess

            if spec.agent_id:
                validate_custom_agent_id(spec.agent_id)
            managed_creation = (
                ExpertAccess(self._repos).assert_create(spec.user_id, spec.agent_id)
                if spec.user_id is not None
                else False
            )
            if not initialize_runtime and (not managed_creation or self.runtime_shards is None):
                raise ValueError("lazy creation requires a managed worker instance")
            self._assert_agent_name_available(spec.user_id, spec.name)
            if spec.agent_id:
                if self._repos.agent_repo.get(spec.agent_id) is not None:
                    raise OctopError(
                        ErrorCode.AGENT_ID_TAKEN,
                        f"agent_id {spec.agent_id!r} already exists",
                    )
                agent_id = spec.agent_id
            else:
                for _ in range(16):
                    agent_id = new_short_id()
                    if self._repos.agent_repo.get(agent_id) is None:
                        break
                else:
                    raise RuntimeError("failed to allocate unique agent_id")
            config = merge_agent_runtime_values(
                spec.config,
                spec.runtime_config,
            )
            from octop.infra.agents.workspace.dir import (  # noqa: PLC0415
                DEFAULT_SYSTEM_FILES_PATH,
                seed_workspace_dir_on_create,
            )
            from octop.infra.users.resource_policy import (
                assert_agent_quota_available,
                raise_if_backend_outside_user_root,
            )

            if isolation_enabled(self._config):
                if spec.kind == "team":
                    raise OctopError.localized(ErrorCode.TEAM_UNAVAILABLE)
                config = isolated_config(config, config=self._config)
                config["workspace_dir"] = str(self._paths.agents_dir / agent_id)

            if spec.user_id is not None:
                kind = spec.kind if spec.kind in {"expert", "team"} else "expert"
                if kind == "expert" and not managed_creation:
                    assert_agent_quota_available(
                        self._repos.user_policy_repo,
                        self._repos.agent_repo,
                        spec.user_id,
                    )
                raise_if_backend_outside_user_root(
                    self._repos.user_policy_repo,
                    spec.user_id,
                    config.get("backend"),
                )

            # Create-time: user-assigned workspace_dir wins; otherwise default+encode.
            # After insert, resolve_workspace_dir reads the DB value as source of truth.
            seed_workspace_dir_on_create(config, paths=self._paths, agent_id=agent_id)
            # ``system_files_path`` is an internal layout control and must not
            # be user-configurable. New agents always use the default prefix.
            config.pop("system_files_path", None)
            config["system_files_path"] = DEFAULT_SYSTEM_FILES_PATH
            if spec.is_shared and spec.kind == "team":
                raise OctopError(
                    ErrorCode.TEAM_NOT_SHAREABLE,
                    "teams cannot be shared",
                )
            profile = extract_profile_from_config(config)
            config = strip_profile_config(config)
            package_ids_json = (
                dump_id_list(spec.skill_package_ids)
                if spec.skill_package_ids is not None
                else profile.get("skill_package_ids")
            )
            knowledge_ids_json = (
                dump_id_list(spec.knowledge_base_ids)
                if spec.knowledge_base_ids is not None
                else profile.get("knowledge_base_ids")
            )
            if spec.kind == "team":
                mcp_servers_json: str | None = dump_id_list([])
            elif spec.mcp_servers is not None:
                mcp_servers_json = dump_id_list(spec.mcp_servers)
            else:
                raw_mcp = profile.get("mcp_servers")
                mcp_servers_json = raw_mcp if isinstance(raw_mcp, str) else None
            self._repos.agent_repo.create(
                agent_id=agent_id,
                user_id=spec.user_id,
                name=spec.name,
                description=spec.description,
                persona_mbti=spec.persona_mbti,
                default_model=spec.default_model,
                system_prompt=spec.system_prompt,
                config_json=json.dumps(config) if config else None,
                icon=spec.icon,
                template_name=spec.template_name or profile.get("template_name"),
                color=spec.color or profile.get("color"),
                icon_name=spec.icon_name or profile.get("icon_name"),
                icon_url=spec.icon_url or profile.get("icon_url"),
                skill_package_ids=package_ids_json,
                published_expert_id=spec.published_expert_id or profile.get("published_expert_id"),
                welcome_message=(
                    spec.welcome_message
                    if spec.welcome_message is not None
                    else profile.get("welcome_message")
                ),
                knowledge_base_ids=knowledge_ids_json,
                mcp_servers=mcp_servers_json,
                kind=spec.kind if spec.kind in {"expert", "team"} else "expert",
            )
            row = self._repos.agent_repo.get(agent_id)
            assert row is not None
            if not initialize_runtime:
                # Assigned definitions and skills already exist in immutable
                # publications. Browsing needs an identity, not a tool executor.
                self._repos.agent_repo.set_state(
                    agent_id, "ready" if isolation_enabled(self._config) else "running", error=None
                )
                self._repos.audit_repo.write(
                    actor=actor, action="agent.create", target=agent_id, payload=spec.name
                )
                row = self._repos.agent_repo.get(agent_id)
                assert row is not None
                return row
            if spec.is_shared:
                self._repos.agent_repo.set_shared(agent_id, True)
                row = self._repos.agent_repo.get(agent_id)
                assert row is not None
            if spec.kind == "team":
                from octop.infra.agents.teams.service import seed_team_template

                try:
                    workspace = self._backend_workspace_for_row(row)
                    await seed_team_template(
                        workspace,
                        member_ids=list(spec.member_ids or []),
                    )
                except Exception:
                    await self._abort_incomplete_create(agent_id)
                    raise
            elif spec.template_name:
                await self._seed_expert_template(row, spec.template_name)
            if workspace_initializer is not None:
                try:
                    workspace = self._backend_workspace_for_row(row)
                    await workspace_initializer(row, workspace)
                    row = self._repos.agent_repo.get(agent_id)
                    assert row is not None
                except Exception:
                    await self._abort_incomplete_create(agent_id)
                    raise
            if isolation_enabled(self._config):
                if not managed_creation and spec.kind != "team":
                    from octop.infra.agents.builtin_skills import sync_octop_builtin_skills

                    try:
                        workspace = await asyncio.to_thread(self._backend_workspace_for_row, row)
                        await asyncio.to_thread(workspace.init_workspace)
                        await sync_octop_builtin_skills(workspace)
                        if self._plugin_manager is not None:
                            await asyncio.to_thread(
                                self._plugin_manager.sync_skills_to_workspace,
                                workspace,
                                agent_plugins=config.get("plugins"),
                            )
                    except Exception:
                        await self._abort_incomplete_create(agent_id)
                        raise
                # The desktop consumes the saved definition; no personal executor is registered.
                self._repos.agent_repo.set_state(agent_id, "ready")
                row = self._repos.agent_repo.get(agent_id)
                assert row is not None
            elif defer_bootstrap:
                self._repos.agent_repo.set_state(agent_id, "starting")
                row = self._repos.agent_repo.get(agent_id)
                assert row is not None
                asyncio.create_task(
                    self._complete_create_bootstrap(row),
                    name=f"bootstrap-agent-{agent_id}",
                )
            else:
                try:
                    agent = await self._start_agent(row, init_workspace=True)
                except Exception:
                    if spec.kind == "team":
                        await self._abort_incomplete_create(agent_id)
                    raise
                if agent is not None and spec.kind == "team":
                    if self._spec_is_opensandbox(self._backend_spec_for_row(row)):
                        from octop.infra.agents.teams.service import seed_team_template

                        workspace = self._backend_workspace_for_row(row)
                        await seed_team_template(
                            workspace,
                            member_ids=list(spec.member_ids or []),
                        )
                elif agent is not None and spec.template_name:
                    if self._spec_is_opensandbox(self._backend_spec_for_row(row)):
                        await self._seed_expert_template(row, spec.template_name)
                    reload = getattr(agent, "reload_subagents", None)
                    if callable(reload):
                        await asyncio.to_thread(reload)
            self._repos.audit_repo.write(
                actor=actor, action="agent.create", target=agent_id, payload=spec.name
            )
            return row

    async def _abort_incomplete_create(self, agent_id: str) -> None:
        """Best-effort rollback after a failed create. Caller holds ``_lock``."""
        try:
            if self._harness_manager is not None:
                await self._harness_manager.aremove_agent(agent_id)
        except Exception:
            logger.exception("abort team create: harness remove failed for %s", agent_id)
        try:
            workspace_dir = self.resolve_workspace_dir(agent_id, persist_if_missing=False)
            if await asyncio.to_thread(workspace_dir.exists):
                await asyncio.to_thread(shutil.rmtree, workspace_dir)
        except OSError:
            logger.exception("abort team create: rmtree failed for %s", agent_id)
        try:
            self._repos.agent_repo.delete(agent_id)
        except Exception:
            logger.exception("abort team create: db delete failed for %s", agent_id)

    async def update(self, agent_id: str, **kwargs: Any) -> AgentRow:
        """Update agent config in DB and reload harness agent in the background."""
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        runtime_updates = {
            key: kwargs.pop(key) for key in AGENT_RUNTIME_CONFIG_KEYS if key in kwargs
        }
        if runtime_updates:
            raw_config = kwargs.get("config_json")
            if raw_config is None:
                current_row = self._repos.agent_repo.get(agent_id)
                if current_row is None:
                    raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
                raw_config = current_row.config_json
            try:
                parsed_config = json.loads(raw_config or "{}")
            except (json.JSONDecodeError, TypeError):
                parsed_config = {}
            if not isinstance(parsed_config, dict):
                parsed_config = {}
            kwargs["config_json"] = json.dumps(
                merge_agent_runtime_values(parsed_config, runtime_updates),
            )
        if "config_json" in kwargs:
            parsed_profile_cfg = parse_config_json(
                kwargs["config_json"] if isinstance(kwargs["config_json"], str) else None
            )
            parsed_profile_cfg = self._preserve_internal_layout(
                agent_id, parsed_profile_cfg, pin_workspace_dir=True
            )
            owner_row = self._repos.agent_repo.get(agent_id)
            if (
                owner_row is not None
                and owner_row.user_id is not None
                and not isolation_enabled(self._config)
            ):
                from octop.infra.users.resource_policy import raise_if_backend_outside_user_root

                raise_if_backend_outside_user_root(
                    self._repos.user_policy_repo,
                    owner_row.user_id,
                    parsed_profile_cfg.get("backend"),
                )
            lifted = extract_profile_from_config(parsed_profile_cfg)
            kwargs["config_json"] = dumps_config(parsed_profile_cfg)
            for key, value in lifted.items():
                kwargs.setdefault(key, value)
        new_name = kwargs.get("name")
        if isinstance(new_name, str):
            row = self._repos.agent_repo.get(agent_id)
            if row is None:
                raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
            if new_name != row.name:
                self._assert_agent_name_available(
                    row.user_id,
                    new_name,
                    exclude_agent_id=agent_id,
                )
        self._repos.agent_repo.update_config(agent_id, **kwargs)
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        self._schedule_reload(agent_id)
        return row

    async def set_shared(self, agent_id: str, shared: bool) -> AgentRow:
        """Persist whether other users may access this agent."""
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        existing = self._repos.agent_repo.get(agent_id)
        if existing is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        from octop.infra.agents.teams import is_team_agent

        if shared and is_team_agent(existing):
            raise OctopError(ErrorCode.TEAM_NOT_SHAREABLE, "teams cannot be shared")
        self._repos.agent_repo.set_shared(agent_id, shared)
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        return row

    def set_icon_url(self, agent_id: str, icon_url: str | None) -> AgentRow:
        """Persist display avatar URL without reloading the harness agent."""
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        self._repos.agent_repo.update_config(agent_id, icon_url=icon_url)
        updated = self._repos.agent_repo.get(agent_id)
        if updated is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        return updated

    async def delete(self, agent_id: str, *, actor: str = ACTOR_SYSTEM) -> None:
        """Remove agent from DB, harness runtime, and workspace directory."""
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_manage(agent_id)
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        self._teams.assert_can_delete_agent(agent_id)
        from octop.infra.agents.teams import is_team_agent

        affected_teams: list[str] = []
        workspace_dir = self.resolve_workspace_dir(agent_id, persist_if_missing=False)
        async with self._lock:
            if not is_team_agent(row):
                try:
                    affected_teams = self._teams.drop_member(agent_id)
                except Exception:
                    logger.exception("failed to drop deleted expert %s from team rosters", agent_id)
            await asyncio.to_thread(self._quiesce_octop_memory, agent_id)
            await self._harness_manager.aremove_agent(agent_id)  # type: ignore[union-attr]
        self._plugin_tool_labels.pop(agent_id, None)
        try:
            if await asyncio.to_thread(workspace_dir.exists):
                await asyncio.to_thread(shutil.rmtree, workspace_dir)
        except OSError:
            logger.exception("rmtree failed for %s; agent removed from DB anyway", workspace_dir)
        from contextlib import suppress as _suppress

        with _suppress(Exception):
            self._repos.agent_workspace_file_repo.delete_path(agent_id, "")
        self._repos.agent_repo.delete(agent_id)
        self._bootstrap_display.pop(agent_id, None)
        self._repos.audit_repo.write(actor=actor, action="agent.delete", target=agent_id)
        for team_id in affected_teams:
            try:
                await self.reload(team_id)
            except Exception:
                logger.exception("failed to reload team %s after dropping %s", team_id, agent_id)

    def get_row(self, agent_id: str) -> AgentRow | None:
        """Look up an agent row by its public agent_id (ULID). Returns None if absent."""
        return self._repos.agent_repo.get(agent_id)

    def list_agents(self, user_id: int) -> list[AgentRow]:
        return self._repos.agent_repo.list_by_user(user_id, include_disabled=False)

    def list_rows(self) -> list[AgentRow]:
        """Return all enabled agent rows (all users), sorted by creation time."""
        return self._repos.agent_repo.list_all(include_disabled=False)

    def resolve_user_agent(self, user_id: int, query: str) -> AgentRow | None:
        """Match an agent owned by *user_id* by id suffix, full id, or name."""
        q = query.strip()
        if not q:
            return None
        rows = self.list_agents(user_id)
        ql = q.lower()
        for row in rows:
            if row.agent_id == q or row.agent_id.endswith(q):
                return row
        for row in rows:
            if row.name.lower() == ql:
                return row
        partial = [r for r in rows if ql in r.name.lower()]
        return partial[0] if len(partial) == 1 else None

    def get_agent(self, agent_id: str) -> HarnessAgent:
        """Return the live HarnessAgent for agent_id (ULID).

        Raises:
            AGENT_NOT_FOUND — no such agent row
            AGENT_FAILED — agent exists but last start failed
            AGENT_NOT_RUNNING — agent exists but is not loaded in harness
        """
        self.runtime_last_used[agent_id] = time.monotonic()
        if self._harness_manager is None:
            raise self._unavailable_error(agent_id)
        try:
            return self._harness_manager.get_agent(agent_id).agent
        except KeyError:
            raise self._unavailable_error(agent_id) from None

    async def stream(self, agent_id: str, request: dict[str, Any]) -> AsyncIterator[Any]:
        """Stream harness chunks (Langfuse tracing handled inside octop-harness)."""
        require_personal_server_execution(getattr(self, "_config", None))
        if self.execution is not None and self.execution.should_submit:
            async for chunk in self.execution.manager_stream(agent_id, request):
                yield chunk
            return
        if self._harness_manager is None:
            raise self._unavailable_error(agent_id)

        thread_id = str(request.get("thread_id") or "")
        async with (
            self._thread_execution_lock(agent_id, thread_id),
            self._track_invocation(agent_id),
        ):
            self._apply_pending_bootstrap_graph_refresh(agent_id)
            req = self._prepare_stream_request(agent_id, request)
            device_manager = getattr(self, "device_manager", None)
            if device_manager is not None:
                device_manager.paused.pop((agent_id, thread_id), None)
            with (
                hitl_thread_scope(thread_id_from_request(req)),
                turn_model_scope(self._stream_model_label(agent_id, req, thread_id)),
            ):
                async for chunk in self._harness_manager.stream(agent_id, cast(Any, req)):
                    if (
                        device_manager is not None
                        and isinstance(chunk, dict)
                        and chunk.get("type") == "hitl_required"
                    ):
                        from octop.infra.devices.tasks import CONFIG_KEY

                        context = dict(req.get("configurable") or {})
                        if context.get(CONFIG_KEY):
                            device_manager.paused[(agent_id, thread_id)] = {
                                **context,
                                "user": req.get("user"),
                                "agent_id": agent_id,
                                "thread_id": thread_id,
                            }
                    yield chunk
            self._apply_pending_bootstrap_graph_refresh(agent_id)

    async def call(self, agent_id: str, request: dict[str, Any]) -> dict[str, Any]:
        """Non-streaming harness invocation (one-shot agent call)."""
        require_personal_server_execution(getattr(self, "_config", None))
        if self.execution is not None and self.execution.should_submit:
            async for chunk in self.execution.manager_stream(agent_id, request, call=True):
                if chunk.get("type") == "execution.result":
                    return cast(dict[str, Any], chunk["result"])
            raise RuntimeError("execution result unavailable; inspect the durable task")
        if self._harness_manager is None:
            raise self._unavailable_error(agent_id)
        async with self._track_invocation(agent_id):
            self._apply_pending_bootstrap_graph_refresh(agent_id)
            req = self._prepare_stream_request(agent_id, request)
            thread_id = str(req.get("thread_id") or thread_id_from_request(req) or "")
            with (
                hitl_thread_scope(thread_id_from_request(req)),
                turn_model_scope(self._stream_model_label(agent_id, req, thread_id)),
            ):
                result = await self._harness_manager.call(agent_id, cast(Any, req))
            self._apply_pending_bootstrap_graph_refresh(agent_id)
        if not isinstance(result, dict):
            return {"result": result}
        return result

    async def resume_hitl(
        self,
        agent_id: str,
        thread_id: str,
        decisions: list[dict[str, Any]],
    ) -> AsyncIterator[Any]:
        """Resume a paused HITL interrupt for *thread_id*."""
        from octop.infra.devices.tasks import resumed_device_task

        require_personal_server_execution(getattr(self, "_config", None))

        if self._harness_manager is None:
            raise self._unavailable_error(agent_id)
        async with (
            self._thread_execution_lock(agent_id, thread_id),
            self._track_invocation(agent_id),
        ):
            self._apply_pending_bootstrap_graph_refresh(agent_id)
            with (
                hitl_thread_scope(thread_id),
                resumed_device_task(
                    self.device_manager.paused.get((agent_id, thread_id))
                    if getattr(self, "device_manager", None) is not None
                    else None
                ),
                turn_model_scope(self._stream_model_label(agent_id, {}, thread_id)),
            ):
                async for chunk in self._harness_manager.resume_hitl(
                    agent_id, thread_id, decisions
                ):
                    yield chunk
            self._apply_pending_bootstrap_graph_refresh(agent_id)

    def cancel_stream(self, agent_id: str, thread_id: str) -> None:
        """Signal octop-harness to stop the active stream for *(agent_id, thread_id)*."""
        if self._harness_manager is not None:
            self._harness_manager.cancel(agent_id, thread_id)

    def get_thread_model(self, agent_id: str, thread_id: str) -> str | None:
        if self._harness_manager is None:
            return None
        return self._harness_manager.get_thread_model(agent_id, thread_id)

    def set_thread_model(self, agent_id: str, thread_id: str, model: str) -> None:
        if self._harness_manager is not None:
            self._harness_manager.set_thread_model(agent_id, thread_id, model)

    def clear_thread_model(self, agent_id: str, thread_id: str) -> None:
        if self._harness_manager is not None:
            self._harness_manager.clear_thread_model(agent_id, thread_id)

    def resolve_fallback_model_ref(self) -> str | None:
        """Settings active model when usable, else the first enabled catalog model."""
        name, model_id = self._repos.settings_repo.get_active_model()
        if name and model_id:
            ref = f"{name}/{model_id}"
            if self._providers.is_model_ref_usable(ref):
                return ref
        return self._providers.resolve_first_model_ref()

    async def instantiate_shared(self, source_id: str, user_id: int) -> AgentRow:
        from octop.infra.agents.experts.private_instance import instantiate_shared

        return cast("AgentRow", await instantiate_shared(self, source_id, user_id))
