"""Agent backend configuration — Octop DB rows → harness specs + probes.

- :mod:`adapter` — ``storage_backends`` row → harness spec (no I/O)
- :mod:`resolver` — agent config ``named`` / ``composite`` expansion
- :mod:`probe` — admin connectivity checks (delegates round-trip to octop-harness)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.backend.adapter import row_to_backend_spec
    from octop.infra.backend.probe import probe_storage_backend
    from octop.infra.backend.resolver import (
        default_agent_backend_spec,
        resolve_agent_backend_spec,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "row_to_backend_spec": ("octop.infra.backend.adapter", "row_to_backend_spec"),
    "default_agent_backend_spec": (
        "octop.infra.backend.resolver",
        "default_agent_backend_spec",
    ),
    "resolve_agent_backend_spec": (
        "octop.infra.backend.resolver",
        "resolve_agent_backend_spec",
    ),
    "probe_storage_backend": ("octop.infra.backend.probe", "probe_storage_backend"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        import importlib

        module = importlib.import_module(target[0])
        return getattr(module, target[1])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "default_agent_backend_spec",
    "probe_storage_backend",
    "resolve_agent_backend_spec",
    "row_to_backend_spec",
]
