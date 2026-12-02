"""Reliability middlewares: output offloading, 3-failure breaker, retry, compaction."""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from octop.engine.middleware import (
    EngineMiddleware,
    ModelCallRequest,
    ModelCallResult,
    ToolCallRequest,
)

OFFLOAD_THRESHOLD_BYTES = 12 * 1024
_DEFAULT_HEAD_BYTES = 3000
_DEFAULT_TAIL_BYTES = 1500

_SUPPRESS_STREAM_TOKENS: ContextVar[bool] = ContextVar(
    "octop_engine_suppress_stream", default=False
)


def estimate_prompt_tokens(messages: list[AnyMessage], tools: list[Any] | None = None) -> int:
    """Estimate prompt size including last measured input token calibration when higher."""
    approx = int(count_tokens_approximately(messages))
    if tools:
        try:
            approx += max(1, len(json.dumps(tools, ensure_ascii=False, default=str)) // 4)
        except TypeError:
            approx += len(tools) * 64
    measured = 0
    latest_ai_index = -1
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, AIMessage) and isinstance(msg.usage_metadata, dict):
            measured = int(msg.usage_metadata.get("input_tokens") or 0)
            latest_ai_index = idx
            break
    if measured > 0 and latest_ai_index >= 0:
        tail_tokens = int(count_tokens_approximately(messages[latest_ai_index + 1 :]))
        calibrated = measured + tail_tokens
        return max(approx, calibrated)
    return approx


class ToolOutputOffloader(EngineMiddleware):
    """Offload tool outputs exceeding 12 KiB into ``/.runtime/tool-outputs/``."""

    def __init__(
        self,
        offload_dir: Path | None = None,
        *,
        threshold_bytes: int = OFFLOAD_THRESHOLD_BYTES,
        virtual_prefix: str = "/.runtime/tool-outputs",
    ) -> None:
        self._offload_dir = offload_dir
        self._threshold_bytes = threshold_bytes
        self._virtual_prefix = virtual_prefix.rstrip("/")

    def _resolve_dir(self, state: dict[str, Any]) -> Path | None:
        if self._offload_dir is not None:
            return self._offload_dir
        state_dir = state.get("_engine_state_dir")
        thread_id = state.get("_engine_thread_id") or "default"
        if state_dir:
            return Path(state_dir) / "threads" / str(thread_id) / "context-cache" / "tool-outputs"
        return None

    def _is_offloaded_read(self, call: dict[str, Any]) -> bool:
        if call.get("name") != "read_file":
            return False
        args = call.get("args") or {}
        raw_path = str(args.get("file_path") or args.get("path") or "").strip().replace("\\", "/")
        if not raw_path:
            return False
        normalized = posixpath.normpath("/" + raw_path.lstrip("/"))
        prefix = posixpath.normpath("/" + self._virtual_prefix.lstrip("/"))
        return normalized == prefix or normalized.startswith(prefix + "/")

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        call = request.tool_call
        reading_output = self._is_offloaded_read(call)
        if reading_output:
            args = {**call.get("args", {}), "page_bytes": self._threshold_bytes}
            request = request.override(tool_call={**call, "args": args})
        result = await handler(request)
        if not isinstance(result, ToolMessage):
            return result
        content = result.content
        if not isinstance(content, str):
            return result
        encoded = content.encode("utf-8", errors="ignore")
        if len(encoded) <= self._threshold_bytes:
            return result
        if reading_output:
            # An alternate backend may not have applied the requested page budget.
            return result.model_copy(
                update={"content": "Use read_file with byte_offset=0 to read a bounded page."}
            )
        target_dir = self._resolve_dir(request.state)
        if target_dir is None:
            return result
        call_id = re_safe_name(str(call.get("id") or secrets.token_hex(6)))
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        file_path = target_dir / f"{call_id}.txt"
        await asyncio.to_thread(file_path.write_bytes, encoded)
        virtual_path = f"{self._virtual_prefix}/{call_id}.txt"
        hint = (
            f"\n\n[Full output saved at {virtual_path} ({len(encoded)} bytes). "
            "Read lines with offset/limit or page from byte_offset=0.]\n\n"
        )
        available = max(0, self._threshold_bytes - len(hint.encode()))
        head_size = min(_DEFAULT_HEAD_BYTES, available * 2 // 3)
        tail_size = min(_DEFAULT_TAIL_BYTES, available - head_size)
        head = encoded[:head_size].decode("utf-8", errors="ignore")
        tail = encoded[-tail_size:].decode("utf-8", errors="ignore") if tail_size else ""
        summary = head + hint + tail
        return result.model_copy(update={"content": summary})


def re_safe_name(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in value)
    return cleaned[:96] or "output"


_NONZERO_EXIT_RE = re.compile(r"^\[exit_code=(-?[1-9]\d*)\]")


class ToolFailureTracker(EngineMiddleware):
    """Trip a per-(tool, args) circuit breaker after 3 consecutive identical failures."""

    def __init__(self, *, max_consecutive_failures: int = 3) -> None:
        self.max_consecutive_failures = max(1, max_consecutive_failures)
        self._counts: dict[tuple[str, str], int] = {}

    @staticmethod
    def _signature(tool_call: dict[str, Any]) -> tuple[str, str]:
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}
        canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        return name, canonical

    @staticmethod
    def _is_error_result(result: Any) -> bool:
        if isinstance(result, ToolMessage):
            if getattr(result, "status", None) == "error":
                return True
            text = result.content if isinstance(result.content, str) else ""
            return (
                text.startswith("Error:")
                or text.startswith("Error ")
                or bool(_NONZERO_EXIT_RE.match(text))
            )
        return False

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        call = request.tool_call
        sig = self._signature(call)
        failures = self._counts.get(sig, 0)
        if failures >= self.max_consecutive_failures:
            return ToolMessage(
                content=(
                    f"Circuit breaker open: tool '{sig[0]}' failed {failures} consecutive times "
                    f"with identical arguments. Do not repeat the exact same call; inspect the error or change approach."
                ),
                tool_call_id=str(call.get("id") or ""),
                name=sig[0],
                status="error",
            )
        try:
            result = await handler(request)
        except Exception as exc:
            self._counts[sig] = failures + 1
            raise exc
        if self._is_error_result(result):
            new_count = failures + 1
            self._counts[sig] = new_count
            if new_count >= self.max_consecutive_failures and isinstance(result, ToolMessage):
                note = (
                    f"\n[Circuit breaker: '{sig[0]}' has failed {new_count} consecutive times "
                    f"with identical arguments; further identical retries will be blocked.]"
                )
                return result.model_copy(update={"content": str(result.content) + note})
            return result
        self._counts.pop(sig, None)
        return result


class EngineModelRetryMiddleware(EngineMiddleware):
    """Retry transient provider failures with exponential backoff; never swallow overflow."""

    def __init__(
        self,
        *,
        max_retries: int = 3,
        initial_delay: float = 1.0,
        max_delay: float = 10.0,
        backoff_factor: float = 2.0,
        retry_on: Callable[[BaseException], bool] | None = None,
    ) -> None:
        self.max_retries = max(0, max_retries)
        self.initial_delay = initial_delay
        self.max_delay = max_delay
        self.backoff_factor = backoff_factor
        self.retry_on = retry_on or (lambda _exc: False)

    async def awrap_model_call(
        self,
        request: ModelCallRequest,
        handler: Callable[[ModelCallRequest], Awaitable[Any]],
    ) -> Any:
        attempt = 0
        delay = self.initial_delay
        while True:
            try:
                return await handler(request)
            except (ContextOverflowError, asyncio.CancelledError):
                raise
            except Exception as exc:
                if attempt >= self.max_retries or not self.retry_on(exc):
                    raise
                attempt += 1
                await asyncio.sleep(min(self.max_delay, delay))
                delay = min(self.max_delay, delay * self.backoff_factor)


def _format_transcript_markdown(messages: list[AnyMessage]) -> str:
    lines = ["# Archived Conversation Context", ""]
    for idx, msg in enumerate(messages, start=1):
        role = type(msg).__name__
        content = (
            msg.content
            if isinstance(msg.content, str)
            else json.dumps(msg.content, ensure_ascii=False)
        )
        lines.append(f"## {idx}. {role}")
        lines.append("")
        lines.append(content or "(empty)")
        lines.append("")
    return "\n".join(lines)


def _safe_split_index(
    messages: list[AnyMessage],
    keep_recent: int,
    *,
    min_cutoff: int = 1,
) -> int:
    """Return cutoff index in ``[min_cutoff, n-1]`` that never orphans ``ToolMessage``s."""
    n = len(messages)
    if n <= min_cutoff:
        return 0
    valid = [i for i in range(min_cutoff, n) if not isinstance(messages[i], ToolMessage)]
    if not valid:
        return 0
    target = max(min_cutoff, n - max(1, keep_recent))
    le_target = [i for i in valid if i <= target]
    if le_target:
        return le_target[-1]
    return valid[0]


class ContextCompactor(EngineMiddleware):
    """Proactive 85% budget + 1x reactive overflow compaction with disk archive."""

    def __init__(
        self,
        *,
        archive_dir: Path | None = None,
        max_input_tokens: int = 128_000,
        trigger_fraction: float = 0.85,
        keep_recent_messages: int = 2,
    ) -> None:
        self._archive_dir = archive_dir
        self.max_input_tokens = max_input_tokens
        self.trigger_fraction = trigger_fraction
        self.keep_recent_messages = keep_recent_messages

    def _effective_limit(self, request: ModelCallRequest) -> int:
        profile = getattr(request.model, "profile", None)
        if isinstance(profile, dict) and isinstance(profile.get("max_input_tokens"), int):
            return max(1000, int(profile["max_input_tokens"]))
        return max(1000, self.max_input_tokens)

    def _resolve_archive_dir(self, state: dict[str, Any]) -> Path | None:
        if self._archive_dir is not None:
            return self._archive_dir
        state_dir = state.get("_engine_state_dir")
        thread_id = state.get("_engine_thread_id") or "default"
        if state_dir:
            return Path(state_dir) / "threads" / str(thread_id) / "context-cache"
        return None

    async def _compact(
        self,
        request: ModelCallRequest,
        prior_cutoff: int,
        *,
        has_prior_summary: bool = False,
        allow_noop: bool = False,
    ) -> tuple[ModelCallRequest, dict[str, Any] | None]:
        messages = list(request.messages)
        min_cutoff = 2 if has_prior_summary else 1
        rel_cutoff = _safe_split_index(
            messages,
            self.keep_recent_messages,
            min_cutoff=min_cutoff,
        )
        if rel_cutoff <= 0:
            if allow_noop:
                return request, None
            raise ContextOverflowError("Cannot compact remaining messages cleanly")
        older = messages[:rel_cutoff]
        recent = messages[rel_cutoff:]
        archive_dir = self._resolve_archive_dir(request.state)
        virtual_path = "/.runtime/conversation_history.md"
        if archive_dir is not None:
            archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            filename = f"compaction_{int(time.time() * 1000)}_{secrets.token_hex(4)}.md"
            archive_file = archive_dir / filename
            await asyncio.to_thread(
                archive_file.write_text,
                _format_transcript_markdown(older),
                encoding="utf-8",
            )
            virtual_path = f"/.runtime/{filename}"

        rendered_older = (
            "\n\n".join(
                f"[{type(m).__name__}] {m.content}" for m in older if getattr(m, "content", None)
            )
            or "(tool history omitted)"
        )
        summary_prompt = [
            SystemMessage(
                content="Summarize the earlier conversation turns concisely, preserving all file paths, completed steps, decisions, and pending work."
            ),
            HumanMessage(content=f"<messages>\n{rendered_older}\n</messages>"),
        ]
        token = _SUPPRESS_STREAM_TOKENS.set(True)
        try:
            summary_response = await request.model.ainvoke(summary_prompt)
        finally:
            _SUPPRESS_STREAM_TOKENS.reset(token)
        summary_text = (
            summary_response.content
            if isinstance(getattr(summary_response, "content", None), str)
            else str(getattr(summary_response, "content", ""))
        )
        summary_message = HumanMessage(
            content=(
                f"Summary of earlier conversation (full transcript saved at {virtual_path}):\n\n"
                f"{summary_text}"
            )
        )
        # When a prior synthetic summary sits at index 0, exclude it from raw index advancement.
        raw_consumed = rel_cutoff - 1 if has_prior_summary else rel_cutoff
        absolute_cutoff = prior_cutoff + raw_consumed
        event = {
            "cutoff_index": absolute_cutoff,
            "summary_message": summary_message,
            "file_path": virtual_path,
        }
        return request.override(messages=[summary_message, *recent]), event

    async def awrap_model_call(
        self,
        request: ModelCallRequest,
        handler: Callable[[ModelCallRequest], Awaitable[Any]],
    ) -> Any:
        state_event = request.state.get("_summarization_event")
        effective_request = request
        prior_cutoff = 0
        has_prior_summary = False
        if isinstance(state_event, dict) and isinstance(state_event.get("cutoff_index"), int):
            cutoff = int(state_event["cutoff_index"])
            summary_msg = state_event.get("summary_message")
            if cutoff > 0 and cutoff <= len(request.messages) and summary_msg is not None:
                while (
                    cutoff > 0
                    and cutoff < len(request.messages)
                    and isinstance(request.messages[cutoff], ToolMessage)
                ):
                    cutoff -= 1
                if cutoff > 0:
                    prior_cutoff = cutoff
                    has_prior_summary = True
                    effective_request = request.override(
                        messages=[summary_msg, *request.messages[cutoff:]]
                    )

        new_event: dict[str, Any] | None = None
        limit = self._effective_limit(effective_request)
        if len(effective_request.messages) >= 3 and estimate_prompt_tokens(
            effective_request.messages, effective_request.tools
        ) >= int(limit * self.trigger_fraction):
            effective_request, new_event = await self._compact(
                effective_request,
                prior_cutoff,
                has_prior_summary=has_prior_summary,
                allow_noop=True,
            )

        try:
            result = await handler(effective_request)
        except ContextOverflowError:
            if new_event is not None or len(effective_request.messages) < 3:
                raise
            compacted_req, new_event = await self._compact(
                effective_request,
                prior_cutoff,
                has_prior_summary=has_prior_summary,
                allow_noop=False,
            )
            result = await handler(compacted_req)

        if new_event is not None and isinstance(result, ModelCallResult):
            result.state_updates["_summarization_event"] = new_event
        return result
