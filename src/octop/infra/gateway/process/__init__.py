"""Gateway message processing — GlobalProcessor and harness turn helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.gateway.process.agent_resolve import (
        harness_workspace_for_agent,
        media_backend_for_agent,
    )
    from octop.infra.gateway.process.harness_request import (
        build_content,
        build_content_from_message,
        build_harness_request,
        content_from_parts,
    )
    from octop.infra.gateway.process.processor import GlobalProcessor

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "GlobalProcessor": ("octop.infra.gateway.process.processor", "GlobalProcessor"),
    "harness_workspace_for_agent": (
        "octop.infra.gateway.process.agent_resolve",
        "harness_workspace_for_agent",
    ),
    "media_backend_for_agent": (
        "octop.infra.gateway.process.agent_resolve",
        "media_backend_for_agent",
    ),
    "build_content": ("octop.infra.gateway.process.harness_request", "build_content"),
    "build_content_from_message": (
        "octop.infra.gateway.process.harness_request",
        "build_content_from_message",
    ),
    "build_harness_request": (
        "octop.infra.gateway.process.harness_request",
        "build_harness_request",
    ),
    "content_from_parts": ("octop.infra.gateway.process.harness_request", "content_from_parts"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        import importlib

        module = importlib.import_module(target[0])
        return getattr(module, target[1])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "GlobalProcessor",
    "build_content",
    "build_content_from_message",
    "build_harness_request",
    "content_from_parts",
    "harness_workspace_for_agent",
    "media_backend_for_agent",
]
