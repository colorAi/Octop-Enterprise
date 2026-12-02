"""Agent-scoped settings: stores, profile columns, runtime knobs, tool catalog."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.agents.settings.acp import ACPSettingsStore
    from octop.infra.agents.settings.langfuse import (
        LangfuseSettings,
        LangfuseSettingsStore,
        verify_langfuse_credentials,
    )
    from octop.infra.agents.settings.media_generation import (
        MEDIA_PROVIDER_PRESETS,
        MediaGenerationSettings,
        MediaGenerationSettingsStore,
        MediaProviderName,
        MediaProviderSettings,
        MediaProviderUpdate,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ACPSettingsStore": ("octop.infra.agents.settings.acp", "ACPSettingsStore"),
    "LangfuseSettings": ("octop.infra.agents.settings.langfuse", "LangfuseSettings"),
    "LangfuseSettingsStore": ("octop.infra.agents.settings.langfuse", "LangfuseSettingsStore"),
    "verify_langfuse_credentials": (
        "octop.infra.agents.settings.langfuse",
        "verify_langfuse_credentials",
    ),
    "MEDIA_PROVIDER_PRESETS": (
        "octop.infra.agents.settings.media_generation",
        "MEDIA_PROVIDER_PRESETS",
    ),
    "MediaGenerationSettings": (
        "octop.infra.agents.settings.media_generation",
        "MediaGenerationSettings",
    ),
    "MediaGenerationSettingsStore": (
        "octop.infra.agents.settings.media_generation",
        "MediaGenerationSettingsStore",
    ),
    "MediaProviderName": ("octop.infra.agents.settings.media_generation", "MediaProviderName"),
    "MediaProviderSettings": (
        "octop.infra.agents.settings.media_generation",
        "MediaProviderSettings",
    ),
    "MediaProviderUpdate": (
        "octop.infra.agents.settings.media_generation",
        "MediaProviderUpdate",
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
    "ACPSettingsStore",
    "MEDIA_PROVIDER_PRESETS",
    "LangfuseSettings",
    "LangfuseSettingsStore",
    "MediaGenerationSettings",
    "MediaGenerationSettingsStore",
    "MediaProviderName",
    "MediaProviderSettings",
    "MediaProviderUpdate",
    "verify_langfuse_credentials",
]
