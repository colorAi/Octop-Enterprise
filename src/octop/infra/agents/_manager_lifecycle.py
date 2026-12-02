"""Internal AgentManager mixin extracted for responsibility separation."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from octop_harness import HarnessAgent, HarnessAgentConfig
from octop_harness.registry import AgentEntry

from octop.i18n.domains.agents import (
    NO_MODELS_CONFIGURED,
    format_agent_start_error,
)
from octop.infra.agents._manager_base import _ManagerMixinBase
from octop.infra.agents.providers import sync_providers_to_harness
from octop.infra.agents.settings.runtime_limits import (
    apply_agent_runtime_to_stream_request,
)
from octop.infra.backend.isolation import isolation_enabled, require_personal_server_execution
from octop.infra.connectors.builder import (
    inject_missing_gateway_tools,
)
from octop.infra.errors import ErrorCode, OctopError

if TYPE_CHECKING:
    from octop.infra.db.repos.agents import AgentRow

logger = logging.getLogger(__name__)
_PROVIDER_RELOAD_CONCURRENCY = 6
_MEMORY_NS_PREFIX = "agent_"
_AGENT_STATES_NEEDING_MODEL_RELOAD = frozenset({"failed", "created"})


class AgentLifecycleMixin(_ManagerMixinBase):
    def _mgr(self) -> Any:
        from octop.infra.agents import manager as _mgr_mod

        return _mgr_mod

    async def shutdown(self) -> None:
        await self.memory_slim.close()
        if (dirty := getattr(self, "_reload_dirty", None)) is not None:
            dirty.clear()
        for task in tuple(getattr(self, "_reload_tasks", {}).values()):
            task.cancel()
        await asyncio.gather(*getattr(self, "_reload_tasks", {}).values(), return_exceptions=True)
        async with self._lock:
            if self._harness_manager:
                try:
                    # Drain SQLite workers before the owning event loop can close.
                    await self._harness_manager.aclose()
                except Exception:
                    logger.exception("harness_manager.aclose() failed")
                self._harness_manager = None

    async def start(self, agent_id: str) -> None:
        """Load agent into harness runtime (no-op config merge)."""
        require_personal_server_execution(getattr(self, "_config", None))
        if self.runtime_shards is not None:
            row = self.get_row(agent_id)
            if row is not None:
                async with self.runtime_shards.activity(row.user_id, agent_id):
                    await self.runtime_shards.retry_sandbox(lambda: self._start_runtime(agent_id))
                return
        await self._start_runtime(agent_id)

    async def _start_runtime(self, agent_id: str) -> None:
        async with self._lock:
            row = self._repos.agent_repo.get(agent_id)
            if row is None:
                raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
            await self._start_agent(row, init_workspace=False)

    def _lifecycle_lock_for(self, agent_id: str) -> asyncio.Lock:
        lock = self._agent_lifecycle_locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._agent_lifecycle_locks[agent_id] = lock
        return lock

    def _thread_execution_lock(self, agent_id: str, thread_id: str) -> asyncio.Lock:
        key = (agent_id, thread_id)
        lock = self._thread_execution_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._thread_execution_locks[key] = lock
        return lock

    @staticmethod
    def _is_already_registered_error(exc: BaseException) -> bool:
        return "already exists in the registry" in str(exc)

    def _octop_harness_or_none(self, agent_id: str) -> HarnessAgent | None:
        if self._harness_manager is None:
            return None
        try:
            return self._harness_manager.get_agent(agent_id).agent
        except KeyError:
            return None

    async def stop(self, agent_id: str) -> None:
        """Unload agent from harness runtime and persist ``last_state=stopped``."""
        require_personal_server_execution(getattr(self, "_config", None))
        async with self._lock:
            row = self._repos.agent_repo.get(agent_id)
            if row is None:
                raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
            async with self._lifecycle_lock_for(agent_id):
                await asyncio.to_thread(self._quiesce_octop_memory, agent_id)
                await self._harness_manager.aremove_agent(agent_id)  # type: ignore[union-attr]
                self._repos.agent_repo.set_state(agent_id, "stopped", error=None)

    async def evict_idle(self, agent_id: str, *, before: float) -> bool:
        """Unload only quiescent runtimes; keep enabled/last_state and private volumes."""
        async with self._lock, self._lifecycle_lock_for(agent_id):
            if (
                self.runtime_last_used.get(agent_id, float("inf")) > before
                or self.is_agent_active(agent_id)
                or self._invocation_waiters.get(agent_id, 0)
                or agent_id in self._history_backfills
                or agent_id in self._reload_tasks
                or agent_id in self._reload_dirty
                or await asyncio.to_thread(
                    self._repos.execution_repo.agent_busy, agent_id, workspace_only=True
                )
            ):
                return False
            if not self.try_begin_history_backfill(agent_id):
                return False
            try:
                await asyncio.to_thread(self._quiesce_octop_memory, agent_id)
                if self._octop_harness_or_none(agent_id) is not None:
                    await self._harness_manager.aremove_agent(agent_id)  # type: ignore[union-attr]
                self.runtime_last_used.pop(agent_id, None)
                logger.info("Idle runtime reclaimed: %s", agent_id)
                return True
            finally:
                self.end_history_backfill(agent_id)

    def _quiesce_octop_memory(self, agent_id: str) -> None:
        """Stop memory GC before the harness closes the SQLite backend.

        ``octop-memory`` runs lifecycle GC on a daemon thread. Closing the
        store while ``list_candidates`` is in flight segfaults (Linux live CI
        and Windows unit tests with a real HarnessAgentManager).
        """
        hm = self._harness_manager
        if hm is None:
            return
        try:
            entry = hm.get_agent(agent_id)
        except KeyError:
            return
        agent = getattr(entry, "agent", entry)
        runtime = getattr(agent, "_memory_runtime", None)
        mw = getattr(runtime, "_middleware", None) if runtime is not None else None
        if mw is None:
            return
        shutdown = getattr(mw, "shutdown", None)
        if callable(shutdown):
            with suppress(Exception):
                shutdown()
        self._wait_memory_maintenance_idle(mw)

    @staticmethod
    def _wait_memory_maintenance_idle(mw: object, *, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        lock = getattr(mw, "_maintenance_running", None)
        while time.monotonic() < deadline:
            named_busy = any(
                thread.is_alive() and thread.name == "hm-maintenance"
                for thread in threading.enumerate()
            )
            lock_busy = isinstance(lock, type(threading.Lock())) and lock.locked()
            if not named_busy and not lock_busy:
                return
            time.sleep(0.05)
        if isinstance(lock, type(threading.Lock())):
            acquired = lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
            if acquired:
                lock.release()

    async def ensure_runtime(self, agent_id: str) -> HarnessAgent:
        """Reload an enabled, idle-evicted runtime only on its owning worker."""
        require_personal_server_execution(getattr(self, "_config", None))
        if self.runtime_shards is None:
            return self.get_agent(agent_id)
        row = self.get_row(agent_id)
        if row is None:
            raise self._unavailable_error(agent_id)
        await asyncio.to_thread(self.runtime_shards.assert_user, row.user_id)
        from octop.infra.users.expert_access import ExpertAccess

        ExpertAccess(self._repos).assert_owner_execution(agent_id)
        if self._octop_harness_or_none(agent_id) is None:
            if not row.enabled or row.last_state != "running":
                raise self._unavailable_error(agent_id)
            await self.start(agent_id)
        return self.get_agent(agent_id)

    def _unavailable_error(self, agent_id: str) -> OctopError:
        """Map a missing live harness handle to the right public error code."""
        row = self.get_row(agent_id)
        if row is None:
            return OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        state = (row.last_state or "").strip().lower()
        if state in ("failed", "error"):
            return OctopError(ErrorCode.AGENT_FAILED, f"agent {agent_id!r} failed to start")
        return OctopError(ErrorCode.AGENT_NOT_RUNNING, f"agent {agent_id!r} not running")

    async def delete_thread_checkpoint(self, agent_id: str, thread_id: str) -> bool:
        """Best-effort delete of a thread's actual conversation data.

        Octop's own ``thread_registry`` only tracks UI metadata (title,
        pinned, last_active) — the real message content lives in the
        agent's LangGraph checkpointer. Deleting only the registry row
        makes "delete conversation" cosmetic: the content stays in the
        checkpoint store forever. Callers should call this *before*
        removing their own thread row, so a checkpoint-delete failure
        leaves the thread visible/retryable instead of orphaning data
        with no remaining handle to it.

        Returns ``True`` when checkpoint data was actually deleted,
        ``False`` when there was nothing to delete (agent not currently
        running, or no checkpointer configured for it) — both are normal,
        expected states, not errors.
        """
        try:
            harness = self.get_agent(agent_id)
        except OctopError:
            logger.warning(
                "delete_thread_checkpoint: agent %r not running; skipping checkpoint cleanup for thread %r",
                agent_id,
                thread_id,
            )
            return False
        adelete = getattr(harness, "adelete_thread", None)
        if adelete is None:
            return False
        return bool(await adelete(thread_id))

    def is_agent_active(self, agent_id: str) -> bool:
        """Whether the agent is currently executing a user-visible invocation."""
        return self._active_invocations.get(agent_id, 0) > 0

    def try_begin_history_backfill(self, agent_id: str) -> bool:
        """Reserve an idle agent for one history backfill without racing a new turn."""
        if (
            self.is_agent_active(agent_id)
            or self._invocation_waiters.get(agent_id, 0) > 0
            or agent_id in self._history_backfills
        ):
            return False
        self._history_backfills[agent_id] = asyncio.Event()
        return True

    def end_history_backfill(self, agent_id: str) -> None:
        """Release one history-backfill reservation and wake waiting invocations."""
        event = self._history_backfills.pop(agent_id, None)
        if event is not None:
            event.set()

    async def _begin_invocation(self, agent_id: str) -> None:
        self._invocation_waiters[agent_id] = self._invocation_waiters.get(agent_id, 0) + 1
        try:
            while event := self._history_backfills.get(agent_id):
                await event.wait()
        finally:
            waiting = self._invocation_waiters.get(agent_id, 1) - 1
            if waiting > 0:
                self._invocation_waiters[agent_id] = waiting
            else:
                self._invocation_waiters.pop(agent_id, None)
        self._active_invocations[agent_id] = self._active_invocations.get(agent_id, 0) + 1

    def _end_invocation(self, agent_id: str) -> None:
        if (last_used := getattr(self, "runtime_last_used", None)) is not None:
            last_used[agent_id] = time.monotonic()
        active = self._active_invocations.get(agent_id, 1) - 1
        if active > 0:
            self._active_invocations[agent_id] = active
        else:
            self._active_invocations.pop(agent_id, None)

    @asynccontextmanager
    async def _track_invocation(self, agent_id: str) -> AsyncIterator[None]:
        await self._begin_invocation(agent_id)
        try:
            if getattr(self, "_repos", None) is not None:
                from octop.infra.users.expert_access import ExpertAccess

                ExpertAccess(self._repos).assert_owner_execution(agent_id)
            resources = getattr(self, "employee_resources", None)
            if resources is not None:
                await resources.prepare(agent_id, invocation=True)
            yield
        finally:
            self._end_invocation(agent_id)

    async def reload(self, agent_id: str) -> None:
        """Rebuild harness runtime for one agent (e.g. after plugin install)."""
        await self._reload_agent(agent_id)

    async def reload_all(self) -> None:
        """Rebuild harness runtime for every enabled agent (bounded parallel)."""
        agent_ids = [
            row.agent_id for row in self._repos.agent_repo.list_all(include_disabled=False)
        ]
        await self._reload_agents(agent_ids)

    def reload_octop_harnesss(self) -> None:
        """Rebuild harness agents in place (e.g. after tool-guard rules changed on disk).

        Does not rebuild Octop-side agent config from the DB — use :meth:`reload` for that.
        """
        if self._harness_manager is not None:
            self._harness_manager.rebuild_all_agents()

    def _agent_uses_auto_default(self, row: AgentRow) -> bool:
        cfg = self.get_config(row.agent_id)
        return self._providers.resolve_explicit_default_model(row, cfg) is None

    def _provider_reload_impact_ids(
        self,
        *,
        provider_name: str | None = None,
        active_model_changed: bool = False,
    ) -> list[str]:
        """Agent IDs that must be rebuilt after a provider / active-model change."""
        rows = self._repos.agent_repo.list_all(include_disabled=False)
        if provider_name is None and not active_model_changed:
            return [row.agent_id for row in rows]

        enabled_ids = {row.agent_id for row in rows}
        impact: set[str] = set()
        include_auto = active_model_changed
        if provider_name and not include_auto:
            active_name, active_model = self._repos.settings_repo.get_active_model()
            # Without a usable global pin, AUTO follows the enabled catalog.
            # Any provider edit can replace that fallback, including disabling it.
            include_auto = active_name == provider_name or not self._providers.is_model_ref_usable(
                f"{active_name}/{active_model}"
            )

        for row in rows:
            if row.last_state in _AGENT_STATES_NEEDING_MODEL_RELOAD or (
                include_auto and self._agent_uses_auto_default(row)
            ):
                impact.add(row.agent_id)

        if provider_name:
            for ref in self.find_agents_using_provider(provider_name):
                aid = ref.get("agent_id")
                if isinstance(aid, str) and aid in enabled_ids:
                    impact.add(aid)

        return sorted(impact)

    async def _reload_agents(self, agent_ids: list[str]) -> None:
        """Reload agents concurrently with a fixed concurrency cap."""
        if not agent_ids:
            return
        sem = asyncio.Semaphore(_PROVIDER_RELOAD_CONCURRENCY)

        async def _one(agent_id: str) -> None:
            async with sem:
                try:
                    await self._reload_agent(agent_id)
                except Exception:
                    logger.exception("Parallel reload failed for agent %s", agent_id)

        await asyncio.gather(*(_one(agent_id) for agent_id in agent_ids))

    async def on_provider_changed(
        self,
        *,
        provider_name: str | None = None,
        active_model_changed: bool = False,
    ) -> None:
        """Sync harness factory from DB, then reload impacted agents (awaited).

        When *provider_name* or *active_model_changed* is set, only the impact set
        is rebuilt. With neither set (backup restore, OAuth, unknown), all enabled
        agents are rebuilt in parallel.
        """
        if self._harness_manager is None:
            return
        providers = self._providers.build_harness_configs()
        sync_providers_to_harness(
            self._harness_manager,
            providers,
            shared_factory=self._harness_manager.shared_factory,
        )
        if self._harness_manager.shared_factory is None:
            return
        await self._reload_agents(
            self._provider_reload_impact_ids(
                provider_name=provider_name,
                active_model_changed=active_model_changed,
            )
        )

    async def _complete_create_bootstrap(self, row: AgentRow) -> None:
        """Start harness runtime after create (expert files are already seeded on disk)."""
        try:
            fresh = self._repos.agent_repo.get(row.agent_id)
            if fresh is None:
                return
            agent = await self._start_agent(fresh, init_workspace=True)
            if agent is not None and fresh.template_name:
                reload = getattr(agent, "reload_subagents", None)
                if callable(reload):
                    await asyncio.to_thread(reload)
        except Exception:
            logger.exception("Deferred bootstrap failed for agent %s", row.agent_id)

    async def _start_agent(
        self, row: AgentRow, *, init_workspace: bool = True
    ) -> HarnessAgent | None:
        require_personal_server_execution(getattr(self, "_config", None))
        assert self._harness_manager is not None, "_start_agent called before boot()"
        if self.runtime_shards is not None:
            await asyncio.to_thread(self.runtime_shards.assert_user, row.user_id)
            sync_providers_to_harness(
                self._harness_manager,
                self._providers.build_harness_configs(),
                shared_factory=self._harness_manager.shared_factory,
            )
        self.runtime_last_used[row.agent_id] = time.monotonic()
        if self._harness_manager.shared_factory is None:
            self._repos.agent_repo.set_state(row.agent_id, "failed", error=NO_MODELS_CONFIGURED)
            return None
        async with self._lifecycle_lock_for(row.agent_id):
            existing = self._octop_harness_or_none(row.agent_id)
            if existing is not None:
                # Idempotent: a concurrent reload/boot may have already registered.
                self._repos.agent_repo.set_state(row.agent_id, "running", error=None)
                logger.info(
                    "Agent %s (%s) already in harness registry — skip create",
                    row.agent_id,
                    row.name,
                )
                return existing
            try:
                from octop.infra.agents.teams import is_team_agent  # noqa: PLC0415

                resources = getattr(self, "employee_resources", None)
                if resources is not None:
                    await resources.initialize_workspace(row.agent_id)
                cfg, metadata, tags, user_display = self._agent_runtime_bundle(row)
                # Team hosts already have AGENTS/SOUL/MEMORY from seed_team_template.
                # Never let harness copy builtin skills just to strip them later.
                seed_workspace = init_workspace and not is_team_agent(row)
                entry = await self._harness_manager.acreate_agent(
                    cfg,
                    agent_id=row.agent_id,
                    metadata=metadata,
                    tags=tags,
                    init_workspace=seed_workspace,
                )
                await self._post_start_agent(row, entry.agent, cfg, user_display=user_display)
                self._repos.agent_repo.set_state(row.agent_id, "running", error=None)
                logger.info("Agent %s (%s) started", row.agent_id, row.name)
                return entry.agent
            except Exception as exc:
                recovered = self._octop_harness_or_none(row.agent_id)
                if recovered is not None and self._is_already_registered_error(exc):
                    self._repos.agent_repo.set_state(row.agent_id, "running", error=None)
                    logger.warning(
                        "Agent %s create raced with another loader; using existing registry entry",
                        row.agent_id,
                    )
                    return recovered
                from octop.infra.db.repos.execution import ExecutionConflict

                if isinstance(exc, ExecutionConflict) and str(exc) == "sandbox_memory_exhausted":
                    # Temporary admission failure must not mark an enabled agent broken.
                    raise
                logger.exception("Failed to start agent %s", row.agent_id)
                self._repos.agent_repo.set_state(
                    row.agent_id,
                    "failed",
                    error=format_agent_start_error(exc),
                )
                return None

    async def _post_start_agent(
        self,
        row: AgentRow,
        agent: HarnessAgent,
        cfg: HarnessAgentConfig,
        *,
        user_display: str = "User",
    ) -> None:
        from octop.infra.agents.teams import is_team_agent  # noqa: PLC0415

        team_host = is_team_agent(row)
        uid = self._connector_uid_for(row)
        if uid is not None and not team_host:
            inject_missing_gateway_tools(
                agent,
                svc=self._connector_svc,
                connector_repo=self._repos.connector_repo,
                user_id=uid,
                agent_id=row.agent_id,
                mcp_server_configs=cfg.mcp_server_configs,
            )
            for name, spec in cfg.mcp_server_configs.items():
                if not isinstance(spec, dict) or not spec.get("preserve_args_schema"):
                    continue
                try:
                    tools = await self._get_or_load_mcp_tools(
                        uid, name, {**spec, "transport": "http"}
                    )
                    if tools:
                        agent.append_mcp_tools(tools)
                except Exception:
                    logger.warning("Failed to load MCP tools from server %r", name, exc_info=True)
        if not team_host:
            self._mgr()._sanitize_bound_mcp_tools(agent)
        if team_host:
            self.strip_team_host_runtime_tools(row.agent_id)
        tool_set: frozenset[str] = getattr(agent, "_mcp_tool_name_set", frozenset())
        logger.info(
            "Agent %s started with mcp_servers=%s mcp_tool_count=%d tools_sample=%s",
            row.agent_id,
            sorted(agent.config.mcp_server_configs.keys()),
            len(tool_set),
            sorted(tool_set)[:8],
        )
        if not team_host:
            ws = agent.workspace
            try:
                from octop.infra.agents.builtin_skills import (  # noqa: PLC0415
                    sync_octop_builtin_skills,
                )

                synced_skills = await sync_octop_builtin_skills(ws)
                logger.info(
                    "Agent %s: synced Octop built-in skills=%s",
                    row.agent_id,
                    synced_skills,
                )
            except Exception:
                logger.warning(
                    "Agent %s: failed to sync Octop built-in skills",
                    row.agent_id,
                    exc_info=True,
                )
            if self._plugin_manager is not None:
                agent_plugins = self.get_config(row.agent_id).get("plugins")
                await asyncio.to_thread(
                    self._plugin_manager.sync_skills_to_workspace,
                    ws,
                    agent_plugins=agent_plugins,
                )

        # Patch config when bootstrap finishes, but defer graph recompile until
        # the in-flight turn has fully drained (sync _init_graph mid-stream segfaults).
        bootstrapped = team_host or await asyncio.to_thread(agent.is_bootstrapped)
        self._bootstrap_display[row.agent_id] = bootstrapped
        if not bootstrapped:
            agent_id = row.agent_id

            def _on_bootstrap_complete() -> None:
                self._mark_bootstrap_graph_refresh_pending(agent_id, agent)

            agent.on_bootstrap_complete = _on_bootstrap_complete

    def _mark_bootstrap_graph_refresh_pending(self, agent_id: str, agent: HarnessAgent) -> None:
        """Record DB-backed config updates; graph rebuild runs on the next turn."""
        self._bootstrap_display[agent_id] = True
        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            return
        agent._config.system_prompt = row.system_prompt
        if agent._config.memory == ():
            agent._config.memory = None
        self._bootstrap_graph_refresh_pending.add(agent_id)
        logger.info(
            "Bootstrap complete for agent %s — graph refresh deferred to next turn",
            agent_id,
        )

    def _apply_pending_bootstrap_graph_refresh(self, agent_id: str) -> None:
        """Recompile harness graph after bootstrap once no stream is in progress."""
        if agent_id not in self._bootstrap_graph_refresh_pending:
            return
        if self._harness_manager is None:
            return
        try:
            entry = self._harness_manager.get_agent(agent_id)
        except KeyError:
            return
        self._bootstrap_graph_refresh_pending.discard(agent_id)
        try:
            entry.agent._init_graph()
            logger.info("Bootstrap graph refresh applied for agent %s", agent_id)
        except Exception:
            logger.exception("Bootstrap graph refresh failed for agent %s", agent_id)
            self._bootstrap_graph_refresh_pending.add(agent_id)

    async def _reload_agent(self, agent_id: str, *, except_run: str = "") -> None:
        if isolation_enabled(self._config):
            return
        assert self._harness_manager is not None
        if self.runtime_shards is not None:
            row = self._repos.agent_repo.get(agent_id)
            if row is None or not self.runtime_shards.owns_user(row.user_id):
                return
            # Configuration changes do not eagerly rehydrate every employee.
            if self._octop_harness_or_none(agent_id) is None:
                self._runtime_config_dirty.discard(agent_id)
                return
            if self.is_agent_active(agent_id) or await asyncio.to_thread(
                self._repos.execution_repo.agent_busy, agent_id, except_run=except_run
            ):
                self._runtime_config_dirty.add(agent_id)
                return
            self._runtime_config_dirty.discard(agent_id)
        async with self._lifecycle_lock_for(agent_id):
            self._bootstrap_graph_refresh_pending.discard(agent_id)
            row = self._repos.agent_repo.get(agent_id)
            if not row or not row.enabled or row.last_state == "stopped":
                await asyncio.to_thread(self._quiesce_octop_memory, agent_id)
                await self._harness_manager.aremove_agent(agent_id)
                return
            if self._harness_manager.shared_factory is None:
                return
            try:
                cfg, metadata, tags, user_display = self._agent_runtime_bundle(row)
                entry = await self._harness_manager.arebuild_agent(
                    agent_id,
                    cfg,
                    metadata=metadata,
                    tags=tags,
                )
                await self._post_start_agent(row, entry.agent, cfg, user_display=user_display)
                self._repos.agent_repo.set_state(agent_id, "running", error=None)
            except Exception as exc:
                recovered = self._octop_harness_or_none(agent_id)
                if recovered is not None and self._is_already_registered_error(exc):
                    self._repos.agent_repo.set_state(agent_id, "running", error=None)
                    logger.warning(
                        "Agent %s reload raced; keeping existing registry entry",
                        agent_id,
                    )
                    return
                from octop.infra.db.repos.execution import ExecutionConflict

                if isinstance(exc, ExecutionConflict) and str(exc) == "sandbox_memory_exhausted":
                    self._runtime_config_dirty.add(agent_id)
                    raise
                logger.exception("Background reload failed for agent %s", agent_id)
                self._repos.agent_repo.set_state(
                    agent_id,
                    "failed",
                    error=format_agent_start_error(exc),
                )

    def _schedule_reload(self, agent_id: str) -> None:
        """Queue a background harness reload; coalesces rapid successive updates."""
        if isolation_enabled(self._config):
            return
        self._reload_dirty.add(agent_id)
        if self._reload_worker_running.get(agent_id):
            return
        self._reload_worker_running[agent_id] = True
        task = asyncio.create_task(self._reload_worker(agent_id), name=f"reload-agent-{agent_id}")
        self._reload_tasks[agent_id] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._reload_tasks.get(agent_id) is done:
                self._reload_tasks.pop(agent_id, None)

        task.add_done_callback(finished)

    async def wait_source_updates(self, user_id: int) -> None:
        """A source save includes workspace writes performed by queued reloads."""
        while True:
            rows = await asyncio.to_thread(self._repos.agent_repo.list_by_user, user_id)
            tasks = [
                self._reload_tasks[row.agent_id]
                for row in rows
                if row.agent_id in self._reload_tasks
            ]
            if not tasks:
                return
            await asyncio.gather(*tasks)

    async def _reload_worker(self, agent_id: str) -> None:
        try:
            while agent_id in self._reload_dirty:
                self._reload_dirty.discard(agent_id)
                try:
                    await self._reload_agent(agent_id)
                except Exception:
                    logger.exception("Background reload failed for agent %s", agent_id)
                if agent_id not in self._reload_dirty:
                    break
        finally:
            self._reload_worker_running[agent_id] = False
            if agent_id in self._reload_dirty:
                self._schedule_reload(agent_id)

    def _agent_runtime_bundle(
        self, row: AgentRow
    ) -> tuple[HarnessAgentConfig, dict[str, Any], list[str], str]:
        from octop.infra.utils.browser_media import (  # noqa: PLC0415
            agent_outbound_screenshots_dir,
            configure_browser_profiles_dir,
            configure_browser_screenshots_dir,
            octop_browser_profiles_dir,
        )

        configure_browser_screenshots_dir(
            agent_outbound_screenshots_dir(self.resolve_workspace_dir(row.agent_id)),
        )
        # Shared across agents — not under a single agent workspace.
        configure_browser_profiles_dir(octop_browser_profiles_dir(self._paths))
        user_display = "User"
        if row.user_id is not None:
            owner = self._repos.user_repo.get(row.user_id)
            if owner is not None:
                user_display = owner.display_name or owner.username or user_display
        cfg = self._build_harness_config(row)
        metadata: dict[str, Any] = {
            "user_id": row.user_id,
            "description": row.description,
            "display_name": row.name,
            "icon": row.icon,
            "template_name": row.template_name,
        }
        self._apply_peer_profile_metadata(metadata, row.agent_id, row.description)
        tags: list[str] = []
        if getattr(row, "kind", None) == "team":
            tags.append("team")
        if row.template_name:
            tags.append(row.template_name)
        return cfg, metadata, tags, user_display

    def _refresh_peer_entry(self, entry: AgentEntry) -> None:
        """Re-read description / guidance cards into a running registry entry."""
        row = self._repos.agent_repo.get(entry.agent_id)
        row_desc = row.description if row is not None else None
        if row is not None and str(row.name or "").strip():
            entry.metadata["display_name"] = row.name
        self._apply_peer_profile_metadata(entry.metadata, entry.agent_id, row_desc)

    def _apply_peer_profile_metadata(
        self,
        metadata: dict[str, Any],
        agent_id: str,
        row_description: str | None,
    ) -> None:
        extra = self._peer_manifest_metadata(agent_id, row_description)
        if row_description and str(row_description).strip():
            metadata["description"] = row_description
        elif extra.get("description"):
            metadata["description"] = extra["description"]
        if "quick_prompts" not in extra:
            return
        prompts = extra["quick_prompts"]
        if isinstance(prompts, list) and prompts:
            metadata["quick_prompts"] = prompts
        else:
            metadata.pop("quick_prompts", None)

    def _peer_manifest_metadata(
        self,
        agent_id: str,
        row_description: str | None,
    ) -> dict[str, Any]:
        """Guidance cards (and fallback description) from workspace ``manifest.json``."""
        extra: dict[str, Any] = {}
        try:
            host = self.resolve_workspace_dir(agent_id, persist_if_missing=False)
        except Exception:
            return extra
        for rel in (Path(".octop") / "manifest.json", Path("manifest.json")):
            path = host / rel
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                break
            if not isinstance(data, dict):
                break
            prompts = data.get("quick_prompts")
            extra["quick_prompts"] = prompts if isinstance(prompts, list) else []
            if not (row_description or "").strip():
                desc = data.get("description")
                if isinstance(desc, (str, dict)) and desc:
                    extra["description"] = desc
            break
        return extra

    def _prepare_stream_request(self, agent_id: str, request: dict[str, Any]) -> dict[str, Any]:
        from octop_harness.plugins import collect_plugin_tool_configs  # noqa: PLC0415

        req = dict(request)
        from octop.infra.users.expert_access import ExpertAccess

        caller_id = str(req.get("user") or "")
        if caller_id.isdigit():
            access = ExpertAccess(self._repos)
            if access.assigned_only(int(caller_id)) or access.repo.instance(agent_id) is not None:
                access.assert_use(int(caller_id), agent_id)
        from octop.infra.backend.isolation import isolation_enabled

        if isolation_enabled(self._config) and req.get("user") is not None:
            row = self.get_row(agent_id)
            caller = str(req["user"])
            if row is not None and str(row.user_id) != caller:
                user = self._repos.user_repo.get(int(caller)) if caller.isdigit() else None
                if user is None or user.role != "admin":
                    raise OctopError(ErrorCode.FORBIDDEN, "isolated expert is not owned by caller")
        if req.get("agent_id") is None:
            req["agent_id"] = agent_id
        agent_cfg = self.get_config(agent_id)
        plugins_cfg = agent_cfg.get("plugins")
        tool_configs = collect_plugin_tool_configs(
            plugins_cfg if isinstance(plugins_cfg, dict) else None
        )
        if tool_configs:
            configurable = dict(req.get("configurable") or {})
            configurable["plugin_tool_configs"] = tool_configs
            req["configurable"] = configurable
        return apply_agent_runtime_to_stream_request(req, agent_cfg)

    def _stream_model_label(self, agent_id: str, request: dict[str, Any], thread_id: str) -> str:
        raw = request.get("model")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        cfg = request.get("configurable")
        if isinstance(cfg, dict):
            nested = cfg.get("model")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
        if thread_id:
            with suppress(Exception):
                override = self.get_thread_model(agent_id, thread_id)
                if override:
                    return override
        with suppress(Exception):
            row = self.get_row(agent_id)
            if row is not None and (row.default_model or "").strip():
                return str(row.default_model).strip()
        return ""
