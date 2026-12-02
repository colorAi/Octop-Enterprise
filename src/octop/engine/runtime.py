"""Autonomous LangGraph-native ``RuntimeEngine`` replacing ``HarnessAgent``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import posixpath
import time
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, TypedDict, cast
from uuid import uuid4

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    BaseMessage,
    SystemMessage,
    ToolMessage,
    message_chunk_to_message,
)
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from octop.engine.middleware import (
    EngineMiddleware,
    ModelCallRequest,
    ModelCallResult,
    ToolCallRequest,
)
from octop.engine.resilience import _SUPPRESS_STREAM_TOKENS
from octop.engine.workspace import _PLAN_DIRECTORY, _PLAN_FILENAME, build_workspace_tools

logger = logging.getLogger(__name__)

ASK_READ_TOOLS: frozenset[str] = frozenset(
    {
        "ls",
        "read_file",
        "glob",
        "grep",
        "web_fetch",
        "tavily_search",
        "brave_search",
        "google_search",
        "kimi_search",
        "searchfree_search",
        "current_time",
    }
)
PLAN_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file"})
_PATH_ARG_KEYS = ("file_path", "path", "directory", "glob")
_SKILL_DIR_ROOTS = frozenset({"/skills", "/_builtin_skills", "/company-skills"})
_SKILL_DIR_MARKERS = ("/skills/", "/_builtin_skills/", "/company-skills/")

_ASK_HINT = (
    "\n\nYou are in Ask mode: answer with read-only tools only. "
    "Do not create, edit, delete, execute commands, write memories, generate media, or load skills. "
    "If the user needs changes, say they can switch to Plan or Craft mode."
)
_PLAN_HINT = (
    "\n\nYou are in Plan mode: explore with read-only tools, then write a step-by-step plan "
    "to plans/<english-slug>.md (ASCII slug, e.g. plans/add-ask-plan-modes.md). "
    "You may create or edit only that plans/*.md file. Do not execute commands, edit other files, "
    "write memories, generate media, or load skills. When the plan file is written, stop and wait for confirmation."
)


def _normalize_mode(value: object | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"ask", "chat"}:
        return "ask"
    if raw == "plan":
        return "plan"
    return "craft"


def is_allowed_plan_path(path: str, workspace_dir: Path | None = None) -> bool:
    """True when *path* targets a single ``plans/<ascii-slug>.md`` file inside the workspace."""
    raw = (path or "").strip().replace("\\", "/")
    if not raw or ".." in raw.split("/"):
        return False
    if workspace_dir is not None:
        ws = workspace_dir.as_posix().rstrip("/")
        if raw.startswith(ws + "/"):
            raw = raw[len(ws) + 1 :]
    parts = [p for p in raw.lstrip("/").split("/") if p and p != "."]
    if len(parts) != 2 or parts[0] != "plans":
        return False
    filename = parts[1]
    if not _PLAN_FILENAME.fullmatch(filename):
        return False
    if workspace_dir is None:
        return True
    try:
        plans = workspace_dir.resolve() / "plans"
        target = (plans / filename).resolve()
        return target.parent == plans and bool(_PLAN_FILENAME.fullmatch(target.name))
    except (OSError, RuntimeError, ValueError):
        return False


def _mentions_skill_dir(args: dict[str, Any]) -> bool:
    for key in _PATH_ARG_KEYS:
        val = args.get(key)
        if not isinstance(val, str):
            continue
        text = val.strip().replace("\\", "/")
        if not text:
            continue
        normalized = posixpath.normpath("/" + text.lstrip("/"))
        if normalized in _SKILL_DIR_ROOTS or any(
            marker in normalized + "/" for marker in _SKILL_DIR_MARKERS
        ):
            return True
    return False


def setup_engine_logging(log_dir: Path) -> None:
    """Configure local rotating file logs for the embedded engine."""
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    engine_logger = logging.getLogger("octop.engine")
    engine_logger.setLevel(logging.INFO)
    if any(isinstance(h, RotatingFileHandler) for h in engine_logger.handlers):
        return
    handler = RotatingFileHandler(
        log_dir / "engine.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    engine_logger.addHandler(handler)


class _EngineState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    _summarization_event: dict[str, Any] | None


@dataclass
class RuntimeEngineConfig:
    """Configuration for constructing an autonomous ``RuntimeEngine``."""

    name: str
    workspace_dir: Path
    backend: Any
    model_factory: Any
    default_model: str
    checkpointer: Any
    system_prompt: str = ""
    tools: list[Any] = field(default_factory=list)
    middleware: list[EngineMiddleware] = field(default_factory=list)
    tools_disabled: frozenset[str] = field(default_factory=frozenset)
    conversation_mode: str = "agent"
    recursion_limit: int = 200
    state_dir: Path | None = None
    agent_id: str | None = None


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        return str(tool.get("name") or "")
    return str(getattr(tool, "name", "") or "")


def _normalize_chunk_events(chunk: AIMessageChunk, node: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    reasoning = chunk.additional_kwargs.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        out.append({"type": "reasoning", "content": reasoning, "node": node})
    content = chunk.content
    if isinstance(content, str) and content:
        out.append({"type": "token", "content": content, "node": node})
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str) and block:
                out.append({"type": "token", "content": block, "node": node})
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype == "thinking" and block.get("thinking"):
                    out.append(
                        {"type": "reasoning", "content": str(block["thinking"]), "node": node}
                    )
                elif btype == "text" and block.get("text"):
                    out.append({"type": "token", "content": str(block["text"]), "node": node})
    for tc_chunk in getattr(chunk, "tool_call_chunks", None) or ():
        out.append(
            {
                "type": "tool_call_chunk",
                "name": tc_chunk.get("name"),
                "args": tc_chunk.get("args"),
                "id": tc_chunk.get("id"),
                "index": tc_chunk.get("index"),
                "node": node,
            }
        )
    usage = getattr(chunk, "usage_metadata", None)
    if isinstance(usage, dict) and usage:
        out.append({"type": "usage", "usage": dict(usage), "node": node})
    return out


class RuntimeEngine:
    """LangGraph ``StateGraph`` engine preserving Octop stream/checkpoint/HITL contracts."""

    def __init__(self, config: RuntimeEngineConfig) -> None:
        self.config = config
        self._workspace_root = config.workspace_dir.resolve()
        self._checkpointer = config.checkpointer
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._todos: list[dict[str, Any]] = []
        self._tools = self._assemble_tools()
        self._tool_map = {_tool_name(t): t for t in self._tools if _tool_name(t)}
        self._middlewares = list(config.middleware)
        self._graph = self._compile_graph()

    def _assemble_tools(self) -> list[Any]:
        builtin = build_workspace_tools(
            self.config.backend,
            todos_sink=lambda items: setattr(self, "_todos", list(items)),
        )
        combined: list[Any] = []
        seen: set[str] = set()
        for tool_obj in [*builtin, *self.config.tools]:
            name = _tool_name(tool_obj)
            if not name or name in seen or name in self.config.tools_disabled:
                continue
            seen.add(name)
            combined.append(tool_obj)
        return combined

    def _compile_graph(self) -> Any:
        builder: StateGraph[Any] = StateGraph(_EngineState)

        def _mode_for_config(configurable: dict[str, Any]) -> str:
            raw = (
                configurable.get("_conversation_mode")
                or configurable.get("conversation_mode")
                or self.config.conversation_mode
                or "craft"
            )
            return _normalize_mode(raw)

        def _allowed_for_mode(configurable: dict[str, Any]) -> set[str] | None:
            mode = _mode_for_config(configurable)
            if mode == "craft":
                return None
            raw_extra = configurable.get("conversation_mode_extra_read_tools") or ()
            extra = {str(x).strip() for x in raw_extra if str(x).strip()}
            allowed = set(ASK_READ_TOOLS) | extra
            if mode == "plan":
                allowed |= set(PLAN_WRITE_TOOLS)
            return allowed & set(self._tool_map)

        async def agent_node(state: _EngineState, config: RunnableConfig) -> dict[str, Any]:
            configurable = config.get("configurable", {}) or {}
            mutable_state: dict[str, Any] = {
                **state,
                "_engine_state_dir": str(self.config.state_dir) if self.config.state_dir else None,
                "_engine_thread_id": configurable.get("thread_id"),
            }
            before_messages: list[AnyMessage] = []
            for mw in self._middlewares:
                update = await mw.abefore_model(mutable_state, self)
                if isinstance(update, dict):
                    for key, value in update.items():
                        if key == "messages" and isinstance(value, list):
                            mutable_state["messages"] = add_messages(
                                list(mutable_state.get("messages", [])), value
                            )
                            before_messages.extend(value)
                        else:
                            mutable_state[key] = value

            model_ref = configurable.get("model") or self.config.default_model
            model = self.config.model_factory.get_chat_model(model_ref)
            model_settings = configurable.get("model_settings")
            if isinstance(model_settings, dict) and model_settings:
                model = model.bind(**model_settings)
            max_input = configurable.get("max_input_tokens")
            if isinstance(max_input, int) and max_input > 0:
                merged_profile = dict(getattr(model, "profile", None) or {})
                merged_profile["max_input_tokens"] = max_input
                object.__setattr__(model, "profile", merged_profile)

            mode = _mode_for_config(configurable)
            allowed_names = _allowed_for_mode(configurable)
            visible_tools = (
                list(self._tools)
                if allowed_names is None
                else [t for t in self._tools if _tool_name(t) in allowed_names]
            )
            mode_hint = _ASK_HINT if mode == "ask" else _PLAN_HINT if mode == "plan" else ""
            request = ModelCallRequest(
                model=model,
                messages=list(mutable_state.get("messages", [])),
                system_message=SystemMessage(content=(self.config.system_prompt or "") + mode_hint),
                tools=visible_tools,
                state=mutable_state,
                runtime=self,
                model_settings=dict(model_settings) if isinstance(model_settings, dict) else {},
            )

            writer = get_stream_writer()

            async def inner_handler(req: ModelCallRequest) -> ModelCallResult:
                call_messages: list[AnyMessage] = []
                if req.system_message is not None and req.system_message.content:
                    call_messages.append(req.system_message)
                call_messages.extend(req.messages)
                run_model = req.model
                openai_tools: list[Any] = []
                if req.tools and hasattr(run_model, "bind"):
                    openai_tools = [
                        t if isinstance(t, dict) else convert_to_openai_tool(t) for t in req.tools
                    ]
                    if openai_tools:
                        run_model = run_model.bind(tools=openai_tools)
                accumulated: AIMessageChunk | None = None
                message_id: str | None = None
                suppress = _SUPPRESS_STREAM_TOKENS.get()
                async for raw_chunk in run_model.astream(call_messages):
                    if isinstance(raw_chunk, AIMessageChunk):
                        if message_id is None:
                            message_id = raw_chunk.id or str(uuid4())
                        accumulated = raw_chunk if accumulated is None else accumulated + raw_chunk
                        if not suppress:
                            for ev in _normalize_chunk_events(raw_chunk, "agent"):
                                if ev["type"] in {"token", "reasoning"}:
                                    ev["message_id"] = message_id
                                writer(ev)
                    elif isinstance(raw_chunk, AIMessage):
                        ai_msg = raw_chunk
                        accumulated = AIMessageChunk(
                            content=ai_msg.content,
                            additional_kwargs=dict(ai_msg.additional_kwargs),
                            response_metadata=dict(ai_msg.response_metadata),
                            usage_metadata=ai_msg.usage_metadata,
                            id=ai_msg.id,
                        )
                sys_text = req.system_prompt or ""
                sys_tokens = (
                    max(1, int(count_tokens_approximately([SystemMessage(content=sys_text)])))
                    if sys_text
                    else 0
                )
                tool_tokens = (
                    max(1, len(json.dumps(openai_tools, ensure_ascii=False, default=str)) // 4)
                    if openai_tools
                    else 0
                )
                conv_tokens = int(count_tokens_approximately(req.messages)) if req.messages else 0
                model_profile = getattr(req.model, "profile", None) or {}
                profile_limit = int(model_profile.get("max_input_tokens", 128_000))
                if accumulated is None:
                    final_msg: BaseMessage = AIMessage(
                        content="",
                        additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                    )
                else:
                    converted = message_chunk_to_message(accumulated)
                    extra_kwargs = dict(getattr(converted, "additional_kwargs", {}) or {})
                    extra_kwargs.setdefault("checkpoint_ts", int(time.time() * 1000))
                    usage = getattr(converted, "usage_metadata", None) or {}
                    measured_in = int(usage.get("input_tokens") or 0)
                    input_tokens = measured_in or (sys_tokens + tool_tokens + conv_tokens)
                    used_tokens = int(usage.get("total_tokens") or 0) or input_tokens
                    extra_kwargs["context_usage"] = {
                        "source": "model_request",
                        "input_tokens": input_tokens,
                        "used_tokens": used_tokens,
                        "max_tokens": profile_limit,
                        "segments": {
                            "system_prompt": sys_tokens,
                            "tool_definitions": tool_tokens,
                            "rules": 0,
                            "skills": 0,
                            "mcp": 0,
                            "subagent_definitions": 0,
                            "conversation": conv_tokens,
                        },
                    }
                    final_msg = converted.model_copy(
                        update={"id": message_id or converted.id, "additional_kwargs": extra_kwargs}
                    )
                return ModelCallResult(messages=[cast(AnyMessage, final_msg)])

            chain = inner_handler
            for mw in reversed(self._middlewares):
                prev = chain

                async def wrapped(
                    req: ModelCallRequest,
                    middleware: EngineMiddleware = mw,
                    nxt: Any = prev,
                ) -> Any:
                    return await middleware.awrap_model_call(req, nxt)

                chain = wrapped

            result = await chain(request)
            out_messages = (
                list(result.messages)
                if isinstance(result, ModelCallResult)
                else list(getattr(result, "result", None) or [result])
            )
            state_update: dict[str, Any] = {"messages": [*before_messages, *out_messages]}
            if isinstance(result, ModelCallResult) and result.state_updates:
                state_update.update(result.state_updates)
            post_state = {**mutable_state, "messages": [*mutable_state["messages"], *out_messages]}
            for mw in self._middlewares:
                after_update = await mw.aafter_model(post_state, self)
                if isinstance(after_update, dict):
                    state_update.update(after_update)
            return state_update

        async def tools_node(state: _EngineState, config: RunnableConfig) -> dict[str, Any]:
            configurable = config.get("configurable", {}) or {}
            messages = list(state.get("messages", []))
            if not messages or not isinstance(messages[-1], AIMessage):
                return {"messages": []}
            tool_calls = list(getattr(messages[-1], "tool_calls", None) or [])
            writer = get_stream_writer()
            results: list[ToolMessage] = []
            node_state = {
                **state,
                "_engine_state_dir": str(self.config.state_dir) if self.config.state_dir else None,
                "_engine_thread_id": configurable.get("thread_id"),
            }
            for call in tool_calls:
                name = str(call.get("name") or "")
                call_id = str(call.get("id") or "")
                tool_obj = self._tool_map.get(name)
                req = ToolCallRequest(
                    tool_call=dict(call),
                    tool=tool_obj,
                    state=node_state,
                    runtime=self,
                )

                async def exec_tool(r: ToolCallRequest) -> ToolMessage:
                    tc = r.tool_call
                    t_name = str(tc.get("name") or "")
                    t_id = str(tc.get("id") or "")
                    args = dict(tc.get("args") or {})
                    target = self._tool_map.get(t_name)
                    if target is None:
                        return ToolMessage(
                            content=f"Error: unknown tool '{t_name}'",
                            tool_call_id=t_id,
                            name=t_name,
                            status="error",
                        )
                    mode = _mode_for_config(configurable)
                    allowed_names = _allowed_for_mode(configurable)
                    if allowed_names is not None and t_name not in allowed_names:
                        return ToolMessage(
                            content=f"Error: tool '{t_name}' is not permitted in {mode} mode",
                            tool_call_id=t_id,
                            name=t_name,
                            status="error",
                        )
                    if mode in {"ask", "plan"} and _mentions_skill_dir(args):
                        return ToolMessage(
                            content=f"Error: skill access is not permitted in {mode} mode",
                            tool_call_id=t_id,
                            name=t_name,
                            status="error",
                        )
                    plan_token = None
                    if mode == "plan" and t_name in PLAN_WRITE_TOOLS:
                        raw_path = str(args.get("file_path") or args.get("path") or "")
                        if not await asyncio.to_thread(
                            is_allowed_plan_path, raw_path, self._workspace_root
                        ):
                            return ToolMessage(
                                content=(
                                    f"Error: Plan mode may only write `plans/<ascii-slug>.md` "
                                    f"(got {raw_path!r}). Do not edit other workspace files."
                                ),
                                tool_call_id=t_id,
                                name=t_name,
                                status="error",
                            )
                        filename = Path(raw_path.strip().replace("\\", "/")).name
                        args["file_path"] = f"plans/{filename}"
                        plan_token = _PLAN_DIRECTORY.set(self._workspace_root / "plans")
                    try:
                        raw_output = await target.ainvoke(
                            {"type": "tool_call", "name": t_name, "args": args, "id": t_id}
                        )
                        if isinstance(raw_output, ToolMessage):
                            return raw_output.model_copy(
                                update={
                                    "additional_kwargs": {
                                        **(raw_output.additional_kwargs or {}),
                                        "checkpoint_ts": int(time.time() * 1000),
                                    }
                                }
                            )
                        text = (
                            raw_output
                            if isinstance(raw_output, str)
                            else json.dumps(raw_output, ensure_ascii=False, default=str)
                        )
                        return ToolMessage(
                            content=text,
                            tool_call_id=t_id,
                            name=t_name,
                            additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                        )
                    except ToolException as exc:
                        return ToolMessage(
                            content=str(exc),
                            tool_call_id=t_id,
                            name=t_name,
                            status="error",
                            additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                        )
                    except Exception as exc:
                        return ToolMessage(
                            content=f"Error: {exc}",
                            tool_call_id=t_id,
                            name=t_name,
                            status="error",
                            additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                        )
                    finally:
                        if plan_token is not None:
                            _PLAN_DIRECTORY.reset(plan_token)

                chain = exec_tool
                for mw in reversed(self._middlewares):
                    prev = chain

                    async def wrapped_tool(
                        r: ToolCallRequest,
                        middleware: EngineMiddleware = mw,
                        nxt: Any = prev,
                    ) -> Any:
                        return await middleware.awrap_tool_call(r, nxt)

                    chain = wrapped_tool

                try:
                    out = await chain(req)
                except Exception as exc:
                    out = ToolMessage(
                        content=f"Error: {exc}",
                        tool_call_id=call_id,
                        name=name,
                        status="error",
                        additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                    )
                if not isinstance(out, ToolMessage):
                    out = ToolMessage(
                        content=str(out),
                        tool_call_id=call_id,
                        name=name,
                        additional_kwargs={"checkpoint_ts": int(time.time() * 1000)},
                    )
                elif "checkpoint_ts" not in (out.additional_kwargs or {}):
                    out = out.model_copy(
                        update={
                            "additional_kwargs": {
                                **(out.additional_kwargs or {}),
                                "checkpoint_ts": int(time.time() * 1000),
                            }
                        }
                    )
                results.append(out)
                writer({"type": "tool_result", "messages": [out], "node": "tools"})
            return {"messages": results}

        def should_continue(state: _EngineState) -> str:
            messages = state.get("messages") or []
            if not messages:
                return END
            last = messages[-1]
            if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
                return "tools"
            return END

        builder.add_node("agent", agent_node)
        builder.add_node("tools", tools_node)
        builder.add_edge(START, "agent")
        builder.add_conditional_edges("agent", should_continue, {"tools": "tools", END: END})
        builder.add_edge("tools", "agent")
        return builder.compile(checkpointer=self._checkpointer)

    def cancel(self, thread_id: str) -> None:
        if event := self._cancel_events.get(thread_id):
            event.set()

    async def _iter_until_cancelled(
        self,
        source: AsyncIterator[Any],
        cancel_event: asyncio.Event,
    ) -> AsyncIterator[Any]:
        it = source.__aiter__()
        try:
            while not cancel_event.is_set():
                next_task: asyncio.Task[Any] = asyncio.create_task(
                    cast("Coroutine[Any, Any, Any]", it.__anext__())
                )
                cancel_task = asyncio.create_task(cancel_event.wait())
                try:
                    done, pending = await asyncio.wait(
                        {next_task, cancel_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except BaseException:
                    next_task.cancel()
                    cancel_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await next_task
                    with contextlib.suppress(asyncio.CancelledError):
                        await cancel_task
                    raise
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                if cancel_event.is_set() and next_task not in done:
                    return
                try:
                    yield next_task.result()
                except StopAsyncIteration:
                    return
        finally:
            aclose = getattr(it, "aclose", None)
            if callable(aclose):
                await aclose()

    async def stream(
        self,
        request: dict[str, Any],
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        thread_id = str(request.get("thread_id") or "")
        messages = list(request.get("messages") or [])
        configurable = dict(request.get("configurable") or {})
        configurable.setdefault("thread_id", thread_id)
        if request.get("conversation_mode"):
            configurable["_conversation_mode"] = str(request["conversation_mode"])
        if request.get("model"):
            configurable["model"] = request["model"]
        recursion_limit = int(request.get("recursion_limit") or self.config.recursion_limit or 200)
        run_config: dict[str, Any] = {
            "configurable": configurable,
            "recursion_limit": recursion_limit,
        }
        cancel_event = asyncio.Event()
        if thread_id:
            self._cancel_events[thread_id] = cancel_event

        async def _raw_chunks() -> AsyncIterator[dict[str, Any]]:
            async for item in self._graph.astream(
                {"messages": messages},
                config=run_config,
                stream_mode=["custom", "updates", "values"],
                version="v2",
                **kwargs,
            ):
                if isinstance(item, dict) and "type" in item:
                    kind = item["type"]
                    data = item.get("data")
                elif isinstance(item, tuple) and len(item) == 2:
                    kind, data = item
                elif isinstance(item, tuple) and len(item) == 3:
                    _, kind, data = item
                else:
                    continue
                if kind == "custom" and isinstance(data, dict):
                    yield data
                elif kind == "updates" and isinstance(data, dict):
                    for node_name, update in data.items():
                        if isinstance(update, dict):
                            yield {
                                "type": "state_update",
                                "node": node_name,
                                "data": update,
                            }
                elif kind == "values" and isinstance(data, dict):
                    yield {"type": "state_snapshot", "data": data}

        try:
            async for ev in self._iter_until_cancelled(_raw_chunks(), cancel_event):
                yield ev
        finally:
            if thread_id:
                self._cancel_events.pop(thread_id, None)

    async def aget_history(
        self,
        thread_id: str,
        *,
        limit: int | None = None,
        before: str | None = None,
    ) -> list[BaseMessage]:
        if not self._checkpointer:
            return []
        cfg = {
            "configurable": {
                "thread_id": thread_id,
                **({"checkpoint_id": before} if before else {}),
            }
        }
        tup = await self._checkpointer.aget_tuple(cfg)
        if not tup:
            return []
        msgs = list((tup.checkpoint.get("channel_values") or {}).get("messages") or [])
        filtered: list[BaseMessage] = [m for m in msgs if isinstance(m, BaseMessage)]
        if limit is not None and limit > 0 and len(filtered) > limit:
            return filtered[-limit:]
        return filtered

    async def aclose(self) -> None:
        for event in self._cancel_events.values():
            event.set()
