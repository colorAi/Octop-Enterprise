"""Security policy persistence for the agent runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.agents.security.hitl_session import (
        HitlSessionPolicy,
        HitlSessionPolicyStore,
        apply_session_bypass,
        parse_hitl_session_policy,
    )
    from octop.infra.agents.security.policy_store import (
        SecuritySettingsStore,
        tool_execution_may_pause,
    )
    from octop.infra.agents.security.tool_guard_rules import ToolGuardRulesStore

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "HitlSessionPolicy": ("octop.infra.agents.security.hitl_session", "HitlSessionPolicy"),
    "HitlSessionPolicyStore": (
        "octop.infra.agents.security.hitl_session",
        "HitlSessionPolicyStore",
    ),
    "apply_session_bypass": ("octop.infra.agents.security.hitl_session", "apply_session_bypass"),
    "parse_hitl_session_policy": (
        "octop.infra.agents.security.hitl_session",
        "parse_hitl_session_policy",
    ),
    "SecuritySettingsStore": ("octop.infra.agents.security.policy_store", "SecuritySettingsStore"),
    "tool_execution_may_pause": (
        "octop.infra.agents.security.policy_store",
        "tool_execution_may_pause",
    ),
    "ToolGuardRulesStore": (
        "octop.infra.agents.security.tool_guard_rules",
        "ToolGuardRulesStore",
    ),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        import importlib

        module = importlib.import_module(target[0])
        return getattr(module, target[1])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "HitlSessionPolicy",
    "HitlSessionPolicyStore",
    "SecuritySettingsStore",
    "ToolGuardRulesStore",
    "tool_execution_may_pause",
    "apply_session_bypass",
    "parse_hitl_session_policy",
]
