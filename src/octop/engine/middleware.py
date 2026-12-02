"""Middleware primitives for Octop's autonomous LangGraph runtime engine."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from langchain_core.messages import AnyMessage, SystemMessage


@dataclass
class ModelCallRequest:
    """Normalized request passed through ``EngineMiddleware.awrap_model_call``."""

    model: Any
    messages: list[AnyMessage]
    system_message: SystemMessage | None = None
    tools: list[Any] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    runtime: Any = None
    model_settings: dict[str, Any] = field(default_factory=dict)

    @property
    def system_prompt(self) -> str | None:
        """Return text of ``system_message`` when available."""
        if self.system_message is None:
            return None
        content = self.system_message.content
        return content if isinstance(content, str) else str(content)

    def override(self, **changes: Any) -> ModelCallRequest:
        """Return a shallow copy with the specified attributes replaced."""
        if "system_prompt" in changes and "system_message" not in changes:
            prompt = changes.pop("system_prompt")
            changes["system_message"] = (
                SystemMessage(content=prompt) if isinstance(prompt, str) else prompt
            )
        return replace(self, **changes)


@dataclass
class ModelCallResult:
    """Structured result emitted by the inner model handler."""

    messages: list[AnyMessage]
    state_updates: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCallRequest:
    """Normalized request passed through ``EngineMiddleware.awrap_tool_call``."""

    tool_call: dict[str, Any]
    tool: Any = None
    state: dict[str, Any] = field(default_factory=dict)
    runtime: Any = None

    def override(self, **changes: Any) -> ToolCallRequest:
        """Return a shallow copy with the specified attributes replaced."""
        return replace(self, **changes)


class EngineMiddleware:
    """Async middleware hooks around model and tool execution in ``RuntimeEngine``."""

    async def abefore_model(
        self,
        state: dict[str, Any],
        runtime: Any = None,
    ) -> dict[str, Any] | None:
        return None

    async def awrap_model_call(
        self,
        request: ModelCallRequest,
        handler: Callable[[ModelCallRequest], Awaitable[Any]],
    ) -> Any:
        return await handler(request)

    async def aafter_model(
        self,
        state: dict[str, Any],
        runtime: Any = None,
    ) -> dict[str, Any] | None:
        return None

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        return await handler(request)
