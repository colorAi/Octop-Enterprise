"""Internal AgentManager mixin extracted for responsibility separation."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from octop_harness import HarnessAgent

from octop.infra.agents._manager_base import _ManagerMixinBase
from octop.infra.agents.security.hitl_session import apply_session_bypass
from octop.infra.agents.settings.profile import (
    dump_id_list,
    id_list_from_row,
)
from octop.infra.backend.isolation import isolation_enabled
from octop.infra.connectors.builder import (
    gateway_mcp_server_names,
    inject_missing_gateway_tools,
)
from octop.infra.errors import ErrorCode, OctopError

if TYPE_CHECKING:
    from octop.infra.db.repos.agents import AgentRow

logger = logging.getLogger(__name__)
_PROVIDER_RELOAD_CONCURRENCY = 6
_MEMORY_NS_PREFIX = "agent_"
_AGENT_STATES_NEEDING_MODEL_RELOAD = frozenset({"failed", "created"})


def _mgr_mod() -> Any:
    from octop.infra.agents import manager as mod

    return mod


class AgentMcpMixin(_ManagerMixinBase):
    async def reload_connectors(
        self,
        agent_id: str,
        *,
        connector_user_id: int | None = None,
    ) -> None:
        """Refresh connector OAuth tokens and reload harness MCP tool registrations."""
        from octop.infra.agents.teams import is_team_agent

        row = self.get_row(agent_id)
        if row is None or is_team_agent(row):
            return
        uid = self._connector_uid_for(row, connector_user_id=connector_user_id)
        if uid is None:
            logger.warning(
                "agent %s: skip connector reload — agent.user_id is NULL and no connector_user_id",
                agent_id,
            )
            return
        self._connector_user_override[agent_id] = uid
        try:
            svc = self._connector_svc
            for inst in self._repos.connector_repo.list_visible(uid):
                if inst.status != "active":
                    continue
                await svc.ensure_fresh_credentials(inst.instance_id, inst.kind)
                if inst.kind == "tencent-docs":
                    for cache_key in list(self._mcp_tool_cache):
                        if cache_key[:2] == (uid, inst.mcp_server_name):
                            self._mcp_tool_cache.pop(cache_key, None)
            await self._reload_agent(agent_id)
        finally:
            self._connector_user_override.pop(agent_id, None)

    async def reload_connectors_for_user(self, user_id: int) -> None:
        self.invalidate_mcp_tool_cache(user_id)
        reloaded: set[str] = set()
        for row in self._repos.agent_repo.list_by_user(user_id, include_disabled=False):
            await self.reload_connectors(row.agent_id, connector_user_id=user_id)
            reloaded.add(row.agent_id)
        # Shared agents (user_id IS NULL) still need this user's connector MCP configs.
        for row in self._repos.agent_repo.list_all(include_disabled=False):
            if row.user_id is not None or row.agent_id in reloaded:
                continue
            await self.reload_connectors(row.agent_id, connector_user_id=user_id)

    def invalidate_mcp_tool_cache(self, user_id: int | None = None) -> None:
        """Drop cached custom MCP tools (one user, or all users when ``user_id`` is None)."""
        if user_id is None:
            self._mcp_tool_cache.clear()
            self._mcp_tool_cache_locks.clear()
            return
        for cache_key in [k for k in self._mcp_tool_cache if k[0] == user_id]:
            del self._mcp_tool_cache[cache_key]
        for lock_key in [k for k in self._mcp_tool_cache_locks if k[0] == user_id]:
            del self._mcp_tool_cache_locks[lock_key]

    def mcp_server_labels_for_user(self, user_id: int) -> dict[str, str]:
        labels: dict[str, str] = {}
        for inst in self._connector_svc.list_instances_for_api(user_id):
            name = str(inst["mcp_server_name"])
            display_name = str(inst.get("display_name") or name)
            labels[name] = display_name.strip() or name
        return labels

    def resolve_tool_display_name_for_chat(
        self,
        *,
        agent_id: str,
        user_id: int | None,
        tool_name: str,
        locale: str,
    ) -> str:
        from octop.i18n.domains.tools import resolve_tool_display_name

        uid = user_id
        if uid is None:
            row = self.get_row(agent_id)
            uid = self._connector_uid_for(row) if row is not None else None
        mcp_labels = self.mcp_server_labels_for_user(uid) if uid is not None else {}
        return resolve_tool_display_name(
            tool_name,
            locale,
            mcp_server_labels=mcp_labels,
            plugin_labels=self._plugin_tool_labels.get(agent_id, {}),
        )

    async def _server_lock(self, user_id: int, server_name: str) -> asyncio.Lock:
        key = (user_id, server_name)
        async with self._mcp_tool_cache_guard:
            lock = self._mcp_tool_cache_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._mcp_tool_cache_locks[key] = lock
            return lock

    async def _get_or_load_mcp_tools(
        self,
        user_id: int,
        server_name: str,
        spec: dict[str, Any],
    ) -> list[Any]:
        """Load custom MCP tools once per user/server/fingerprint; share across agents."""
        from octop_harness.mcp import aload_mcp_tools

        from octop.infra.backend.isolation import host_mcp
        from octop.infra.connectors.mcp_tool_cache import (
            fingerprint_mcp_spec,
            load_tools_with_remote_schema,
            wrap_tools_for_shared_use,
        )

        if isolation_enabled(getattr(self, "_config", None)) and host_mcp(spec):
            raise OctopError(
                ErrorCode.FORBIDDEN, "host stdio connectors are disabled for isolated agents"
            )
        fp = fingerprint_mcp_spec(spec)
        cache_key = (user_id, server_name, fp)
        cached = self._mcp_tool_cache.get(cache_key)
        if cached is not None:
            return cached

        async with self._mcp_tool_cache_guard:
            cached = self._mcp_tool_cache.get(cache_key)
            if cached is not None:
                return cached
            load_lock = self._mcp_tool_cache_locks.get((user_id, server_name))
            if load_lock is None:
                load_lock = asyncio.Lock()
                self._mcp_tool_cache_locks[(user_id, server_name)] = load_lock

        async with load_lock:
            cached = self._mcp_tool_cache.get(cache_key)
            if cached is not None:
                return cached
            from octop.infra.utils.env_file import (  # noqa: PLC0415
                env_file_path,
                load_env_file,
                overlay_stdio_spec_env,
            )

            global_env = load_env_file(env_file_path(self._paths.root))
            load_spec = overlay_stdio_spec_env(spec, global_env)
            if load_spec.get("preserve_args_schema"):
                raw = await load_tools_with_remote_schema(server_name, load_spec)
                if not raw:
                    return []
            else:
                raw = await aload_mcp_tools({server_name: load_spec})
            from octop.infra.agents.plugins.plugin_tool_names import (  # noqa: PLC0415
                sanitize_plugin_tool_names,
            )

            sanitize_plugin_tool_names(raw)
            server_lock = await self._server_lock(user_id, server_name)
            wrapped = wrap_tools_for_shared_use(raw, server_lock)
            self._mcp_tool_cache[cache_key] = wrapped
            stale = [
                key
                for key in self._mcp_tool_cache
                if key[0] == user_id and key[1] == server_name and key[2] != fp
            ]
            for key in stale:
                del self._mcp_tool_cache[key]
            logger.info(
                "mcp tool cache store user=%s server=%s fingerprint=%s tools=%d",
                user_id,
                server_name,
                fp,
                len(wrapped),
            )
            return wrapped

    async def desktop_mcp_tools(self, user_id: int, names: list[str]) -> dict[str, list[Any]]:
        """Resolve only HTTP tools currently visible to this employee."""
        from urllib.parse import urlsplit

        from octop.infra.backend.isolation import host_mcp

        configs = await self._connector_svc.mcp_configs_for_user(user_id, names=set(names))
        selected: dict[str, list[Any]] = {}
        for name in dict.fromkeys(names):
            spec = configs.get(name)
            if (
                not spec
                or host_mcp(spec)
                or spec.get("transport") not in {"http", "streamable_http"}
                or urlsplit(spec.get("url", "")).scheme not in {"http", "https"}
            ):
                raise OctopError(
                    ErrorCode.CONNECTOR_NOT_BOUND,
                    "company_mcp_not_available",
                    status=403,
                    details={"reason": "company_mcp_not_available"},
                )
            try:
                tools = await self._get_or_load_mcp_tools(
                    user_id, name, {**spec, "preserve_args_schema": True}
                )
            except Exception as exc:
                raise OctopError(
                    ErrorCode.CONNECTOR_NOT_BOUND,
                    "company_mcp_unavailable",
                    status=503,
                    details={"reason": "company_mcp_unavailable"},
                ) from exc
            if not tools:
                raise OctopError(
                    ErrorCode.CONNECTOR_NOT_BOUND,
                    "company_mcp_unavailable",
                    status=503,
                    details={"reason": "company_mcp_unavailable"},
                )
            selected[name] = tools
        return selected

    def merge_turn_mcp_servers(
        self,
        user_id: int,
        explicit: list[str] | None,
        *,
        apply_defaults: bool | None = None,
        extra_defaults: list[str] | None = None,
    ) -> list[str] | None:
        """Resolve turn MCP servers vs default_open plus optional expert defaults."""
        return self._connector_svc.merge_turn_mcp_servers(
            user_id,
            explicit,
            apply_defaults=apply_defaults,
            extra_defaults=extra_defaults,
        )

    def default_mcp_servers(self, agent_id: str) -> list[str]:
        """Composer MCP servers selected on the expert for new sessions."""
        from octop.infra.agents.teams import is_team_agent

        row = self._repos.agent_repo.get(agent_id)
        if row is None or is_team_agent(row):
            return []
        return id_list_from_row(row, "mcp_servers")

    async def prepare_chat_mcp(
        self,
        agent_id: str,
        names: list[str] | None,
        *,
        connector_user_id: int | None = None,
    ) -> list[str]:
        """Ensure requested MCP servers are configured and tools are loaded before chat.

        Custom MCP tools are loaded on demand and shared via a user-level cache.
        Built-in connectors still use reload_connectors when missing.

        Returns server names that still have no loaded tools after reload/retry.
        """
        if not names:
            return []
        from octop.infra.agents.teams import is_team_agent

        if is_team_agent(self.get_row(agent_id)):
            return []
        agent = self.get_agent(agent_id)
        row = self.get_row(agent_id)
        uid = self._connector_uid_for(row, connector_user_id=connector_user_id) if row else None
        if uid is None and connector_user_id is not None:
            uid = connector_user_id

        tool_set: frozenset[str] = getattr(agent, "_mcp_tool_name_set", frozenset())
        missing_tools = [n for n in names if not any(t.startswith(f"{n}_") for t in tool_set)]
        logger.info(
            "prepare_chat_mcp agent=%s connector_user_id=%s requested=%s tool_count=%d missing=%s",
            agent_id,
            connector_user_id,
            names,
            len(tool_set),
            missing_tools,
        )
        if not missing_tools:
            matched = sorted(t for t in tool_set if any(t.startswith(f"{n}_") for n in names))
            logger.info(
                "prepare_chat_mcp agent=%s: MCP already ready, matching_tools=%s",
                agent_id,
                matched,
            )
            return []

        custom_configs: dict[str, Any] = {}
        if uid is not None:
            custom_configs = self._connector_svc.custom_harness_configs(uid)

        custom_missing = [n for n in missing_tools if n in custom_configs]
        builtin_missing = [n for n in missing_tools if n not in custom_configs]

        if custom_missing and uid is not None:
            for name in custom_missing:
                spec = custom_configs[name]
                if not isinstance(spec, dict) or not spec.get("transport"):
                    continue
                try:
                    tools = await self._get_or_load_mcp_tools(uid, name, spec)
                except Exception:
                    logger.exception(
                        "prepare_chat_mcp agent=%s: failed loading custom MCP %s",
                        agent_id,
                        name,
                    )
                    continue
                if tools:
                    try:
                        agent.append_mcp_tools(tools)
                    except Exception:
                        logger.exception(
                            "prepare_chat_mcp agent=%s: append_mcp_tools failed for %s",
                            agent_id,
                            name,
                        )
                        continue
                agent.config.mcp_server_configs[name] = dict(spec)

        gateway_missing: list[str] = []
        if builtin_missing and uid is not None:
            gateway_names = gateway_mcp_server_names(
                connector_repo=self._repos.connector_repo,
                user_id=uid,
            )
            gateway_missing = [n for n in builtin_missing if n in gateway_names]
            builtin_missing = [n for n in builtin_missing if n not in gateway_names]

        if gateway_missing and uid is not None:
            await self._attach_gateway_tools(
                agent,
                agent_id=agent_id,
                user_id=uid,
                server_names=gateway_missing,
            )

        if builtin_missing:
            logger.info(
                "Reloading agent %s MCP tools (builtin_missing=%s)",
                agent_id,
                builtin_missing,
            )
            await self.reload_connectors(agent_id, connector_user_id=connector_user_id)
            agent = self.get_agent(agent_id)
            tool_set = getattr(agent, "_mcp_tool_name_set", frozenset())
            still_builtin = [
                n
                for n in builtin_missing
                if n in agent.config.mcp_server_configs
                and not any(t.startswith(f"{n}_") for t in tool_set)
            ]
            still_builtin.extend(
                n for n in builtin_missing if n not in agent.config.mcp_server_configs
            )
            still_builtin = sorted(set(still_builtin))
            if still_builtin:
                from octop_harness.mcp import aload_mcp_tools

                from octop.infra.utils.env_file import (
                    env_file_path,
                    load_env_file,
                    overlay_stdio_mcp_configs,
                )

                subset = {
                    n: agent.config.mcp_server_configs[n]
                    for n in still_builtin
                    if isinstance(agent.config.mcp_server_configs.get(n), dict)
                    and agent.config.mcp_server_configs[n].get("transport")
                }
                if subset:
                    logger.info(
                        "prepare_chat_mcp agent=%s: targeted MCP reload for %s",
                        agent_id,
                        sorted(subset),
                    )
                    global_env = load_env_file(env_file_path(self._paths.root))
                    extra = await aload_mcp_tools(overlay_stdio_mcp_configs(subset, global_env))
                    if extra:
                        from octop.infra.agents.plugins.plugin_tool_names import (  # noqa: PLC0415
                            sanitize_plugin_tool_names,
                        )

                        sanitize_plugin_tool_names(extra)
                        agent.append_mcp_tools(extra)

            # Full reload drops previously appended custom tools — re-inject from cache.
            if custom_configs and uid is not None:
                agent = self.get_agent(agent_id)
                tool_set = getattr(agent, "_mcp_tool_name_set", frozenset())
                for name in names:
                    if name not in custom_configs:
                        continue
                    if any(t.startswith(f"{name}_") for t in tool_set):
                        continue
                    spec = custom_configs[name]
                    if not isinstance(spec, dict) or not spec.get("transport"):
                        continue
                    try:
                        tools = await self._get_or_load_mcp_tools(uid, name, spec)
                    except Exception:
                        logger.exception(
                            "prepare_chat_mcp agent=%s: re-inject custom MCP %s failed",
                            agent_id,
                            name,
                        )
                        continue
                    if tools:
                        agent.append_mcp_tools(tools)
                        agent.config.mcp_server_configs[name] = dict(spec)
                    tool_set = getattr(agent, "_mcp_tool_name_set", frozenset())

        agent = self.get_agent(agent_id)
        tool_set = getattr(agent, "_mcp_tool_name_set", frozenset())
        still_missing = sorted(n for n in names if not any(t.startswith(f"{n}_") for t in tool_set))
        if still_missing:
            logger.warning(
                "prepare_chat_mcp agent=%s: tools still missing for %s",
                agent_id,
                still_missing,
            )
        return still_missing

    async def _attach_gateway_tools(
        self,
        agent: HarnessAgent,
        *,
        agent_id: str,
        user_id: int,
        server_names: list[str],
    ) -> None:
        """Add gateway connector tools to the running agent without rebuilding it.

        A rebuild would drop the harness instance (and with it the checkpointer
        pool an in-flight turn still writes to) only to run the very same
        in-process injection at the end of ``_post_start_agent``.
        """
        repo = self._repos.connector_repo
        for inst in repo.list_visible(user_id):
            if inst.status != "active" or inst.mcp_server_name not in server_names:
                continue
            try:
                await self._connector_svc.ensure_fresh_credentials(inst.instance_id, inst.kind)
            except Exception:
                logger.exception(
                    "prepare_chat_mcp agent=%s: credential refresh failed for %s",
                    agent_id,
                    inst.mcp_server_name,
                )
        for name in server_names:
            agent.config.mcp_server_configs.setdefault(name, {})
        extra = self._agently_write_interrupts(user_id)
        if extra:
            current = {**(getattr(agent.config, "interrupt_on", None) or {}), **extra}
            store = getattr(self, "_hitl_session_store", None)
            if store is not None:
                current = apply_session_bypass(current, store) or current
            agent.config.interrupt_on = current
        inject_missing_gateway_tools(
            agent,
            svc=self._connector_svc,
            connector_repo=repo,
            user_id=user_id,
            agent_id=agent_id,
            mcp_server_configs=agent.config.mcp_server_configs,
        )

    def persist_mcp_servers(self, agent_id: str, mcp_servers: list[str]) -> None:
        """Persist composer connector defaults without reloading harness."""
        from octop.infra.agents.teams import is_team_agent

        row = self._repos.agent_repo.get(agent_id)
        if row is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
        if is_team_agent(row):
            self._repos.agent_repo.update_config(agent_id, mcp_servers=dump_id_list([]))
            return
        normalized = (
            self.validate_mcp_servers(row.user_id, mcp_servers)
            if row.user_id is not None
            else _mgr_mod().skill_package_ids_list({"skill_package_ids": mcp_servers})
        )
        self._repos.agent_repo.update_config(
            agent_id,
            mcp_servers=dump_id_list(normalized),
        )

    def validate_mcp_servers(self, user_id: int, mcp_servers: list[str]) -> list[str]:
        """Normalize MCP server names and ensure they are available to *user_id*."""
        normalized = _mgr_mod().skill_package_ids_list({"skill_package_ids": mcp_servers})
        if not normalized:
            return []
        try:
            return list(self._connector_svc.validate_mcp_servers_for_user(user_id, normalized))
        except ValueError as exc:
            raise OctopError(ErrorCode.CONNECTOR_NOT_BOUND, str(exc)) from exc

    def _connector_uid_for(
        self,
        row: AgentRow,
        *,
        connector_user_id: int | None = None,
    ) -> int | None:
        override = self._connector_user_override.get(row.agent_id)
        if override is not None:
            return override
        if connector_user_id is not None:
            return connector_user_id
        return row.user_id
