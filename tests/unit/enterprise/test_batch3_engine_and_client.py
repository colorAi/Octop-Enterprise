"""Batch 3 verification: manager split, autonomous octop.engine, reliability, and slim packaging."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import jsonschema
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool, tool
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel

from octop.engine import (
    ENGINE_VERSION,
    CompositeWorkspaceBackend,
    ContextCompactor,
    EngineMiddleware,
    EngineModelRetryMiddleware,
    LocalWorkspaceBackend,
    ModelCallRequest,
    ModelCallResult,
    RuntimeEngine,
    RuntimeEngineConfig,
    ToolCallRequest,
    ToolFailureTracker,
    ToolOutputOffloader,
    strip_nullables_from_json_schema,
    wrap_mcp_tool_arguments,
)
from octop.engine.runtime import is_allowed_plan_path
from octop.engine.workspace import _PLAN_DIRECTORY, build_workspace_tools
from octop.infra.company_runtime.client import (
    CompanyChatModel,
    CompanyClient,
    CompanyModelError,
)
from octop.infra.company_runtime.local import OperationJournal, ProjectBackend, ReceiptMiddleware
from octop.infra.utils import harness_compat

ROOT = Path(__file__).resolve().parents[3]


def test_manager_split_line_budget_and_monkeypatch_symbols() -> None:
    manager_path = ROOT / "src/octop/infra/agents/manager.py"
    line_count = len(manager_path.read_text(encoding="utf-8").splitlines())
    assert line_count < 1200, f"manager.py expected < 1200 lines, got {line_count}"

    import octop.infra.agents.manager as mgr

    assert hasattr(mgr, "HarnessAgentManager")
    assert hasattr(mgr, "HarnessAgentConfig")
    assert hasattr(mgr, "_AGENT_BOOT_START_TIMEOUT")


def test_engine_and_client_runtime_zero_forbidden_imports() -> None:
    forbidden_roots = frozenset(
        {
            "octop_harness",
            "deepagents",
            "octop_gateway",
            "fastapi",
            "psycopg",
            "playwright",
        }
    )
    client_files = list((ROOT / "src/octop/engine").rglob("*.py")) + [
        ROOT / "src/octop/infra/company_runtime" / name
        for name in (
            "approvals.py",
            "capabilities_middleware.py",
            "checkpoints.py",
            "client.py",
            "history.py",
            "local.py",
            "memory_middleware.py",
            "model_context.py",
            "runtime.py",
            "steer.py",
            "ui_stream.py",
        )
    ]
    violations: list[str] = []
    for path in client_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in forbidden_roots or name.startswith("langchain.agents"):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno} imports {name}")
    assert not violations, "Forbidden imports found:\n" + "\n".join(violations)


@pytest.mark.asyncio
async def test_mcp_schema_preserves_nested_objects_and_arrays() -> None:
    captured: list[dict[str, Any]] = []

    class DummyTool:
        name = "crm_query"
        args_schema = {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "object",
                    "properties": {
                        "tags": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["vip", "enterprise"]},
                        },
                        "limit": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}],
                            "default": None,
                        },
                    },
                },
                "query": {"type": "string"},
            },
            "required": ["query"],
        }

        async def coroutine(self, **kwargs: Any) -> dict[str, Any]:
            captured.append(kwargs)
            return kwargs

    tool_obj = DummyTool()
    wrap_mcp_tool_arguments(tool_obj, aliases={"q": "query"})
    assert tool_obj.args_schema["properties"]["filter"]["type"] == "object"
    assert tool_obj.args_schema["properties"]["filter"]["properties"]["tags"]["type"] == "array"
    assert tool_obj.args_schema["properties"]["filter"]["properties"]["tags"]["items"]["enum"] == [
        "vip",
        "enterprise",
    ]
    limit_prop = tool_obj.args_schema["properties"]["filter"]["properties"]["limit"]
    assert limit_prop["type"] == "integer"
    assert "default" not in limit_prop

    res = await tool_obj.coroutine(q="accounts", extra=None)
    assert res == {"query": "accounts"}
    assert captured == [{"query": "accounts"}]


@pytest.mark.asyncio
async def test_tool_output_offloader_and_failure_circuit_breaker(tmp_path: Path) -> None:
    offloader = ToolOutputOffloader(offload_dir=tmp_path / "tool-outputs", threshold_bytes=200)
    big = "X" * 500
    msg = await offloader.awrap_tool_call(
        ToolCallRequest(tool_call={"id": "call-big", "name": "execute", "args": {"command": "ls"}}),
        lambda _req: _async_return(
            ToolMessage(content=big, tool_call_id="call-big", name="execute")
        ),
    )
    assert "/.runtime/tool-outputs/call-big.txt" in str(msg.content)
    assert (tmp_path / "tool-outputs" / "call-big.txt").read_text(encoding="utf-8") == big

    read_msg = await offloader.awrap_tool_call(
        ToolCallRequest(
            tool_call={
                "id": "call-read",
                "name": "read_file",
                "args": {"file_path": "/.runtime/tool-outputs/call-big.txt"},
            }
        ),
        lambda _req: _async_return(
            ToolMessage(content=big, tool_call_id="call-read", name="read_file")
        ),
    )
    assert len(str(read_msg.content).encode()) <= 200
    assert len(list((tmp_path / "tool-outputs").iterdir())) == 1

    tracker = ToolFailureTracker(max_consecutive_failures=3)
    calls = 0

    async def failing_handler(req: ToolCallRequest) -> ToolMessage:
        nonlocal calls
        calls += 1
        return ToolMessage(
            content="Error: exit_code=1",
            tool_call_id=str(req.tool_call["id"]),
            name=str(req.tool_call["name"]),
            status="error",
        )

    for idx in range(5):
        req = ToolCallRequest(
            tool_call={"id": f"c{idx}", "name": "execute", "args": {"command": "bad"}}
        )
        out = await tracker.awrap_tool_call(req, failing_handler)
    assert calls == 3
    assert "Circuit breaker open" in str(out.content)


async def _async_return(value: Any) -> Any:
    return value


@pytest.mark.asyncio
async def test_company_chat_model_truncation_continuation() -> None:
    turn = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        turn += 1
        if turn == 1:
            chunks = [
                AIMessageChunk(content="Part1-", response_metadata={"finish_reason": "length"})
            ]
        elif turn == 2:
            chunks = [
                AIMessageChunk(content="Part2-", response_metadata={"finish_reason": "length"})
            ]
        else:
            chunks = [AIMessageChunk(content="Part3", response_metadata={"finish_reason": "stop"})]
        from langchain_core.messages import messages_to_dict

        lines = "\n".join(json.dumps(item) for item in messages_to_dict(chunks)) + "\n"
        return httpx.Response(200, text=lines)

    client = CompanyClient("http://company.test", "cred", transport=httpx.MockTransport(handle))
    try:
        model = CompanyChatModel(
            client=client,
            task_id="t1",
            model_ref="test/model",
            allow_truncation_continuation=True,
        )
        parts: list[str] = []
        async for chunk in model._astream([HumanMessage(content="write long text")]):
            parts.append(str(chunk.message.content))
        assert "".join(parts) == "Part1-Part2-Part3"
        assert turn == 3

        # Truncated tool call arguments must still fail closed.
        def tool_trunc(_req: httpx.Request) -> httpx.Response:
            from langchain_core.messages import messages_to_dict

            c = AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {"name": "write_file", "args": '{"file_path":', "id": "tc1", "index": 0}
                ],
                response_metadata={"finish_reason": "length"},
            )
            return httpx.Response(200, text=json.dumps(messages_to_dict([c])[0]) + "\n")

        client2 = CompanyClient(
            "http://company.test", "cred", transport=httpx.MockTransport(tool_trunc)
        )
        try:
            model2 = CompanyChatModel(
                client=client2,
                task_id="t2",
                model_ref="test/model",
                allow_truncation_continuation=True,
            )
            with pytest.raises(CompanyModelError, match="company_model_output_truncated"):
                async for _ in model2._astream([HumanMessage(content="call tool")]):
                    pass
        finally:
            await client2.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_runtime_engine_chat_mode_and_65_step_endurance(tmp_path: Path) -> None:
    step = 0

    class StepModel:
        profile = {"max_input_tokens": 128_000}

        def bind(self, **_kwargs: Any) -> StepModel:
            return self

        async def astream(self, messages: list[Any]) -> Any:
            nonlocal step
            step += 1
            if step <= 65:
                yield AIMessageChunk(
                    content="",
                    id=f"ai-{step}",
                    tool_call_chunks=[
                        {
                            "name": "write_file",
                            "args": json.dumps(
                                {"file_path": f"/step_{step}.txt", "content": f"ok-{step}"}
                            ),
                            "id": f"call-{step}",
                            "index": 0,
                        }
                    ],
                )
            else:
                yield AIMessageChunk(content="finished 65 steps", id="ai-final")

    class Factory:
        def get_chat_model(self, _ref: str) -> StepModel:
            return StepModel()

    backend = LocalWorkspaceBackend(tmp_path / "work", virtual_mode=True)
    saver = MemorySaver()
    engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="endurance",
            workspace_dir=tmp_path / "work",
            backend=backend,
            model_factory=Factory(),
            default_model="test/model",
            checkpointer=saver,
            recursion_limit=200,
            state_dir=tmp_path / "state",
        )
    )
    chunks: list[dict[str, Any]] = []
    async for ch in engine.stream(
        {"messages": [HumanMessage(content="run 65 steps", id="u-1")], "thread_id": "t-65"}
    ):
        chunks.append(ch)
    assert step == 66
    assert (tmp_path / "work/step_65.txt").read_text(encoding="utf-8") == "ok-65"
    # Default aget_history() without explicit limit must return ALL 132 messages in order.
    history = await engine.aget_history("t-65")
    assert len(history) == 132
    assert history[0].id == "u-1"
    assert history[1].id == "ai-1"
    assert isinstance(history[2], ToolMessage)
    assert history[2].tool_call_id == "call-1"
    assert any("finished 65 steps" in str(m.content) for m in history)

    # Chat mode strips write/edit/execute from model tools and blocks mutation calls.
    seen_tools: list[str] = []

    class InspectModel:
        profile = {"max_input_tokens": 128_000}

        def bind(self, **kwargs: Any) -> InspectModel:
            for item in kwargs.get("tools", []):
                name = item.get("function", {}).get("name") or item.get("name")
                if name:
                    seen_tools.append(name)
            return self

        async def astream(self, _messages: list[Any]) -> Any:
            yield AIMessageChunk(content="chat ok")

    class ChatFactory:
        def get_chat_model(self, _ref: str) -> InspectModel:
            return InspectModel()

    chat_engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="chat",
            workspace_dir=tmp_path / "work",
            backend=backend,
            model_factory=ChatFactory(),
            default_model="test/model",
            checkpointer=MemorySaver(),
            conversation_mode="chat",
        )
    )
    async for _ in chat_engine.stream(
        {
            "messages": [HumanMessage(content="hi")],
            "thread_id": "t-chat",
            "conversation_mode": "chat",
        }
    ):
        pass
    assert "read_file" in seen_tools
    assert not ({"write_file", "edit_file", "execute"} & set(seen_tools))


@pytest.mark.asyncio
async def test_company_client_honors_system_proxy_env() -> None:
    client = CompanyClient("https://company.example.com", "cred")
    try:
        assert getattr(client.http, "_trust_env", True) is True
    finally:
        await client.close()


def test_prune_client_packages_strips_server_assets(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "prune_client_packages", ROOT / "desktop/portable/prune_client_packages.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    pkg = tmp_path / "packages"
    (pkg / "octop/dashboard/assets").mkdir(parents=True)
    (pkg / "octop/dashboard/assets/app.js").write_bytes(b"js" * 1000)
    (pkg / "octop/engine").mkdir(parents=True)
    (pkg / "octop/engine/__init__.py").write_text(f'ENGINE_VERSION = "{ENGINE_VERSION}"\n')
    (pkg / "pandas/tests").mkdir(parents=True)
    (pkg / "pandas/tests/test_big.py").write_text("x" * 1000)
    (pkg / "pandas-2.2.0.dist-info/licenses").mkdir(parents=True)
    (pkg / "pandas-2.2.0.dist-info/licenses/LICENSE").write_text("BSD-3-Clause")

    stats = mod.prune_packages(pkg)
    assert stats["removed_files"] >= 2
    assert not (pkg / "octop/dashboard").exists()
    assert not (pkg / "pandas/tests").exists()
    assert (pkg / "octop/engine/__init__.py").is_file()
    assert (pkg / "pandas-2.2.0.dist-info/licenses/LICENSE").is_file()

    (pkg / "octop_harness").mkdir()
    with pytest.raises(ValueError, match="Forbidden"):
        mod.prune_packages(pkg)


def test_harness_compat_accepts_only_supported_patch_versions() -> None:
    with patch.object(harness_compat, "version", return_value="1.0.3"):
        harness_compat.require_supported_harness()
    with patch.object(harness_compat, "version", return_value="1.0.4"):
        harness_compat.require_supported_harness()
    for unsupported in ("1.0.2", "1.1.0rc1", "1.1.0", "2.0"):
        with (
            patch.object(harness_compat, "version", return_value=unsupported),
            pytest.raises(RuntimeError, match=">=1.0.3,<1.1"),
        ):
            harness_compat.require_supported_harness()
    assert isinstance(BaseModel, type)
    assert EngineMiddleware is not None


def test_slim_client_imports_and_ipc_status_without_harness_or_server_packages() -> None:
    probe = """
import importlib, importlib.abc, json, sys

BLOCKED = {
    "octop_harness", "deepagents", "octop_gateway", "octop_memory",
    "fastapi", "uvicorn", "starlette", "psycopg", "psycopg_pool",
    "playwright", "browser_use", "litellm", "openai", "anthropic",
    "sqlalchemy", "scalar_fastapi", "typer", "langchain",
}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"blocked:{fullname}", name=fullname)
        return None

sys.meta_path.insert(0, Blocker())
for mod in [
    "octop.company_runtime",
    "octop.engine",
    "octop.infra.company_runtime.runtime",
    "octop.infra.company_runtime.steer",
    "octop.infra.company_runtime.local",
    "octop.infra.company_runtime.client",
    "octop.infra.company_runtime.checkpoints",
    "octop.infra.company_runtime.approvals",
    "octop.infra.company_runtime.capabilities_middleware",
    "octop.infra.company_runtime.memory_middleware",
    "octop.infra.company_runtime.ui_stream",
    "octop.infra.company_runtime.model_context",
]:
    importlib.import_module(mod)
from octop.infra.company_runtime.runtime import EnterpriseRuntime
emitted = []
rt = EnterpriseRuntime(emitted.append)
print(json.dumps(rt.status()))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    status = json.loads(proc.stdout.strip().splitlines()[-1])
    assert status["protocol_version"] == 1


def test_workspace_search_checks_link_targets(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret = outside_dir / "secret.txt"
    secret.write_text("TOP_SECRET_TOKEN", encoding="utf-8")

    project = tmp_path / "project"
    project.mkdir()
    (project / "inside.txt").write_text("hello_inside", encoding="utf-8")
    try:
        (project / "escape_file.txt").symlink_to(secret)
        (project / "escape_dir").symlink_to(outside_dir, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"Cannot create a symbolic link on this Windows host: {exc}")

    backend = LocalWorkspaceBackend(project, virtual_mode=True)
    listed_paths = [item["path"] for item in backend.ls_info("/")]
    assert "/inside.txt" in listed_paths
    assert not any("escape" in p for p in listed_paths)

    globbed_paths = [item["path"] for item in backend.glob_info("*")]
    assert "/inside.txt" in globbed_paths
    assert not any("escape" in p or "secret" in p for p in globbed_paths)

    grep_hits = backend.grep_raw("TOP_SECRET_TOKEN")
    assert grep_hits == []
    assert "Error:" in backend.read("escape_file.txt")


@pytest.mark.asyncio
async def test_workspace_readonly_skill_cache(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = LocalWorkspaceBackend(project, virtual_mode=True)
    skill_cache = tmp_path / "skills_cache"
    (skill_cache / "skills/demo").mkdir(parents=True)
    skill_md = skill_cache / "skills/demo/SKILL.md"
    skill_md.write_text("demo skill", encoding="utf-8")

    composite = CompositeWorkspaceBackend(
        default=backend,
        routes={
            "/company-skills/": LocalWorkspaceBackend(
                root_dir=skill_cache, virtual_mode=True, read_only=True
            )
        },
    )
    assert "demo skill" in composite.read("/company-skills/skills/demo/SKILL.md")
    assert "demo skill" in composite.read("company-skills/skills/demo/SKILL.md")
    for attempt_path in (
        "/company-skills/skills/demo/evil.txt",
        "company-skills/skills/demo/evil.txt",
        "/foo/../company-skills/skills/demo/evil.txt",
    ):
        write_res = composite.write(attempt_path, "tamper")
        assert write_res.error is not None
        edit_res = composite.edit(attempt_path, "demo", "tamper")
        assert edit_res.error is not None
    assert not (skill_cache / "skills/demo/evil.txt").exists()

    # ReceiptMiddleware also normalizes relative/dotted skill paths consistently.
    class DummySaver:
        def pack(self, value: Any) -> Any:
            return value

        def unpack(self, value: Any) -> Any:
            return value

    async def noop_auth() -> None:
        return None

    receipt_mw = ReceiptMiddleware(OperationJournal(tmp_path / "ops"), DummySaver(), noop_auth)
    for bad_path in (
        "company-skills/skills/demo/evil.txt",
        "/company-skills/skills/demo/evil.txt",
        "/a/../company-skills/skills/demo/evil.txt",
    ):
        with pytest.raises(RuntimeError, match="company_skill_cache_read_only"):
            await receipt_mw.awrap_tool_call(
                ToolCallRequest(
                    tool_call={
                        "id": "tc-1",
                        "name": "write_file",
                        "args": {"file_path": bad_path, "content": "x"},
                    }
                ),
                lambda _r: _async_return(None),
            )


@pytest.mark.asyncio
async def test_ask_and_plan_modes_filter_tools_and_enforce_plan_writes(tmp_path: Path) -> None:
    @tool
    def remember(assertion: str) -> str:
        """Save memory."""
        return assertion

    @tool
    def load_company_skill(name: str) -> str:
        """Load skill."""
        return name

    @tool
    def company_generate_image(prompt: str) -> str:
        """Generate image."""
        return prompt

    @tool
    def search_knowledge(query: str) -> str:
        """Read-only knowledge search."""
        return query

    @tool
    def send_local_file(file_path: str) -> str:
        """Deliver existing local file."""
        return file_path

    seen_by_mode: dict[str, set[str]] = {}
    calls_made: list[str] = []

    class ModeProbeModel:
        profile = {"max_input_tokens": 128_000}

        def __init__(self, label: str, scripted_calls: list[dict[str, Any]]) -> None:
            self.label = label
            self.scripted_calls = list(scripted_calls)
            self.turn = 0

        def bind(self, **kwargs: Any) -> ModeProbeModel:
            names = {
                str(t.get("function", {}).get("name") or t.get("name") or "")
                for t in kwargs.get("tools", [])
            }
            seen_by_mode[self.label] = names
            return self

        async def astream(self, _messages: list[Any]) -> Any:
            self.turn += 1
            if self.turn <= len(self.scripted_calls):
                tc = self.scripted_calls[self.turn - 1]
                calls_made.append(tc["name"])
                yield AIMessageChunk(
                    content="",
                    id=f"{self.label}-ai-{self.turn}",
                    tool_call_chunks=[
                        {
                            "name": tc["name"],
                            "args": json.dumps(tc["args"]),
                            "id": f"{self.label}-tc-{self.turn}",
                            "index": 0,
                        }
                    ],
                )
            else:
                yield AIMessageChunk(content=f"{self.label}-done", id=f"{self.label}-final")

    work = tmp_path / "project"
    work.mkdir()
    backend = LocalWorkspaceBackend(work, virtual_mode=True)

    # 1. Ask mode: strictly read-only, no remember/load_company_skill/media/write/execute.
    ask_model = ModeProbeModel(
        "ask",
        [
            {"name": "remember", "args": {"assertion": "secret"}},
            {"name": "load_company_skill", "args": {"name": "demo"}},
            {"name": "company_generate_image", "args": {"prompt": "cat"}},
            {"name": "write_file", "args": {"file_path": "plans/acceptance.md", "content": "no"}},
        ],
    )
    ask_engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="ask-test",
            workspace_dir=work,
            backend=backend,
            model_factory=type("F", (), {"get_chat_model": lambda _s, _r: ask_model})(),
            default_model="test/model",
            checkpointer=MemorySaver(),
            tools=[
                remember,
                load_company_skill,
                company_generate_image,
                search_knowledge,
                send_local_file,
            ],
        )
    )
    async for _ in ask_engine.stream(
        {
            "messages": [HumanMessage(content="check ask")],
            "thread_id": "t-ask",
            "conversation_mode": "ask",
            "configurable": {
                "conversation_mode_extra_read_tools": ["send_local_file", "search_knowledge"]
            },
        }
    ):
        pass
    assert {"read_file", "ls", "grep", "search_knowledge", "send_local_file"} <= seen_by_mode["ask"]
    assert not (
        {
            "remember",
            "load_company_skill",
            "company_generate_image",
            "write_file",
            "edit_file",
            "execute",
        }
        & seen_by_mode["ask"]
    )
    ask_tool_msgs = [
        m for m in await ask_engine.aget_history("t-ask") if isinstance(m, ToolMessage)
    ]
    assert len(ask_tool_msgs) == 4
    assert all(m.status == "error" for m in ask_tool_msgs)
    assert not (work / "plans/acceptance.md").exists()

    # 2. Plan mode: allows writing plans/acceptance.md, denies ordinary project files.
    plan_model = ModeProbeModel(
        "plan",
        [
            {
                "name": "write_file",
                "args": {"file_path": "plans/acceptance.md", "content": "# Plan\n"},
            },
            {"name": "write_file", "args": {"file_path": "ordinary.txt", "content": "forbidden"}},
            {
                "name": "edit_file",
                "args": {
                    "file_path": (work / "plans/acceptance.md").as_posix(),
                    "old_string": "Plan",
                    "new_string": "Approved plan",
                },
            },
        ],
    )
    plan_engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="plan-test",
            workspace_dir=work,
            backend=backend,
            model_factory=type("F", (), {"get_chat_model": lambda _s, _r: plan_model})(),
            default_model="test/model",
            checkpointer=MemorySaver(),
            tools=[
                remember,
                load_company_skill,
                company_generate_image,
                search_knowledge,
                send_local_file,
            ],
        )
    )
    async for _ in plan_engine.stream(
        {
            "messages": [HumanMessage(content="make plan")],
            "thread_id": "t-plan",
            "conversation_mode": "plan",
            "configurable": {
                "conversation_mode_extra_read_tools": ["send_local_file", "search_knowledge"]
            },
        }
    ):
        pass
    assert {"write_file", "edit_file", "read_file"} <= seen_by_mode["plan"]
    assert not (
        {"remember", "load_company_skill", "company_generate_image", "execute"}
        & seen_by_mode["plan"]
    )
    assert (work / "plans/acceptance.md").read_text(encoding="utf-8") == "# Approved plan\n"
    assert not (work / "ordinary.txt").exists()
    plan_tool_msgs = [
        m for m in await plan_engine.aget_history("t-plan") if isinstance(m, ToolMessage)
    ]
    assert plan_tool_msgs[0].status != "error"
    assert plan_tool_msgs[1].status == "error"
    assert plan_tool_msgs[2].status == "success"


@pytest.mark.asyncio
async def test_multi_compaction_preserves_ai_tool_call_pairs(tmp_path: Path) -> None:
    class SummaryModel:
        profile = {"max_input_tokens": 1200}

        async def ainvoke(self, _messages: list[Any]) -> AIMessage:
            return AIMessage(content="compact summary")

    compactor = ContextCompactor(
        archive_dir=tmp_path / "archive",
        max_input_tokens=1200,
        trigger_fraction=0.1,
        keep_recent_messages=2,
    )
    raw_messages: list[Any] = [HumanMessage(content="start " + "A" * 800, id="h0")]
    state: dict[str, Any] = {}
    observed_batches: list[list[Any]] = []

    async def capture_handler(req: ModelCallRequest) -> ModelCallResult:
        observed_batches.append(list(req.messages))
        return ModelCallResult(messages=[AIMessage(content="ok")])

    for round_idx in range(1, 5):
        call_id = f"tc-{round_idx}"
        raw_messages.append(
            AIMessage(
                content="",
                id=f"ai-{round_idx}",
                tool_calls=[{"name": "read_file", "args": {"file_path": "a.txt"}, "id": call_id}],
            )
        )
        raw_messages.append(
            ToolMessage(
                content=("B" * 900) + f"-{round_idx}", tool_call_id=call_id, name="read_file"
            )
        )
        req = ModelCallRequest(
            model=SummaryModel(),
            messages=list(raw_messages),
            state=dict(state),
        )
        res = await compactor.awrap_model_call(req, capture_handler)
        if "_summarization_event" in res.state_updates:
            state["_summarization_event"] = res.state_updates["_summarization_event"]

    # After 2+ compactions, inspect EVERY model call's input messages:
    # every ToolMessage MUST have its corresponding AIMessage tool_call earlier in the same request!
    assert len(observed_batches) == 4
    for batch in observed_batches:
        seen_call_ids: set[str] = set()
        for msg in batch:
            if isinstance(msg, AIMessage):
                for tc in getattr(msg, "tool_calls", None) or ():
                    if tc.get("id"):
                        seen_call_ids.add(str(tc["id"]))
            elif isinstance(msg, ToolMessage):
                assert msg.tool_call_id in seen_call_ids, (
                    f"Orphaned ToolMessage {msg.tool_call_id} in batch {[type(m).__name__ for m in batch]}"
                )


@pytest.mark.asyncio
async def test_nonzero_exit_code_trips_circuit_breaker_on_real_project_backend(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    counter_file = tmp_path / "runs.log"
    cmd = (
        f'{sys.executable} -c "import pathlib, sys; '
        f"p = pathlib.Path({str(counter_file)!r}); "
        f"p.write_text((p.read_text() if p.exists() else '') + 'run\\n'); "
        f'sys.exit(2)"'
    )

    step = 0

    class RepeatFailModel:
        profile = {"max_input_tokens": 128_000}

        def bind(self, **_kwargs: Any) -> RepeatFailModel:
            return self

        async def astream(self, _messages: list[Any]) -> Any:
            nonlocal step
            step += 1
            if step <= 4:
                yield AIMessageChunk(
                    content="",
                    id=f"fail-ai-{step}",
                    tool_call_chunks=[
                        {
                            "name": "execute",
                            "args": json.dumps({"command": cmd}),
                            "id": f"fail-tc-{step}",
                            "index": 0,
                        }
                    ],
                )
            else:
                yield AIMessageChunk(content="stopped after breaker", id="fail-final")

    backend = ProjectBackend(
        project,
        tmp_path / "state",
        lambda _ev: None,
        tool_path=str(Path(sys.executable).parent),
    )
    engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="breaker-test",
            workspace_dir=project,
            backend=backend,
            model_factory=type("F", (), {"get_chat_model": lambda _s, _r: RepeatFailModel()})(),
            default_model="test/model",
            checkpointer=MemorySaver(),
            middleware=[ToolFailureTracker(max_consecutive_failures=3)],
        )
    )
    async for _ in engine.stream({"messages": [HumanMessage(content="run")], "thread_id": "t-brk"}):
        pass
    runs = counter_file.read_text(encoding="utf-8").splitlines()
    assert len(runs) == 3, (
        f"Expected process to start 3 times before circuit breaker, got {len(runs)}"
    )
    tool_msgs = [m for m in await engine.aget_history("t-brk") if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 4
    assert all(m.status == "error" for m in tool_msgs)
    assert "Circuit breaker open" in str(tool_msgs[3].content)


@pytest.mark.asyncio
async def test_large_project_read_file_offloads_and_reads_in_segments(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    lines = [f"LINE-{i:04d}-" + ("X" * 50) for i in range(1, 451)]
    big_file = project / "big.txt"
    big_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert big_file.stat().st_size > 24_000

    offload_dir = tmp_path / "context-cache/tool-outputs"
    backend = CompositeWorkspaceBackend(
        default=LocalWorkspaceBackend(project, virtual_mode=True),
        routes={
            "/.runtime/": LocalWorkspaceBackend(
                root_dir=tmp_path / "context-cache", virtual_mode=True
            )
        },
        artifacts_root="/.runtime/",
    )

    turn = 0
    offloaded_path: str | None = None
    observed_tool_msgs: list[ToolMessage] = []

    class BigReadModel:
        profile = {"max_input_tokens": 128_000}

        def bind(self, **_kwargs: Any) -> BigReadModel:
            return self

        async def astream(self, messages: list[Any]) -> Any:
            nonlocal turn, offloaded_path
            turn += 1
            if turn == 1:
                yield AIMessageChunk(
                    content="",
                    id="big-ai-1",
                    tool_call_chunks=[
                        {
                            "name": "read_file",
                            "args": json.dumps({"file_path": "big.txt"}),
                            "id": "call-big-read",
                            "index": 0,
                        }
                    ],
                )
            elif turn == 2:
                last_tool = next(m for m in reversed(messages) if isinstance(m, ToolMessage))
                observed_tool_msgs.append(last_tool)
                offloaded_path = "/.runtime/tool-outputs/call-big-read.txt"
                yield AIMessageChunk(
                    content="",
                    id="big-ai-2",
                    tool_call_chunks=[
                        {
                            "name": "read_file",
                            "args": json.dumps(
                                {"file_path": offloaded_path, "offset": 400, "limit": 5}
                            ),
                            "id": "call-seg-read",
                            "index": 0,
                        }
                    ],
                )
            else:
                last_tool = next(m for m in reversed(messages) if isinstance(m, ToolMessage))
                observed_tool_msgs.append(last_tool)
                yield AIMessageChunk(content="read done", id="big-ai-3")

    engine = RuntimeEngine(
        RuntimeEngineConfig(
            name="offload-read-test",
            workspace_dir=project,
            backend=backend,
            model_factory=type("F", (), {"get_chat_model": lambda _s, _r: BigReadModel()})(),
            default_model="test/model",
            checkpointer=MemorySaver(),
            middleware=[ToolOutputOffloader(offload_dir=offload_dir)],
        )
    )
    async for _ in engine.stream(
        {"messages": [HumanMessage(content="read")], "thread_id": "t-off"}
    ):
        pass
    assert len(observed_tool_msgs) == 2
    first_content = str(observed_tool_msgs[0].content)
    assert len(first_content.encode("utf-8")) < 12 * 1024
    assert "/.runtime/tool-outputs/call-big-read.txt" in first_content
    assert (offload_dir / "call-big-read.txt").is_file()
    second_content = str(observed_tool_msgs[1].content)
    assert "LINE-0401-" in second_content
    assert "LINE-0405-" in second_content
    assert len(list(offload_dir.glob("*.txt"))) == 1


@pytest.mark.asyncio
async def test_truncation_continuation_503_retries_only_second_segment(tmp_path: Path) -> None:
    from langchain_core.messages import messages_to_dict

    calls = 0

    def handle(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            chunks = [AIMessageChunk(content="A", response_metadata={"finish_reason": "length"})]
            return httpx.Response(200, text=json.dumps(messages_to_dict(chunks)[0]) + "\n")
        if calls == 2:
            return httpx.Response(503, text="upstream busy")
        chunks = [AIMessageChunk(content="B", response_metadata={"finish_reason": "stop"})]
        return httpx.Response(200, text=json.dumps(messages_to_dict(chunks)[0]) + "\n")

    client = CompanyClient("http://company.test", "cred", transport=httpx.MockTransport(handle))
    try:
        model = CompanyChatModel(
            client=client,
            task_id="t-cont",
            model_ref="test/model",
            allow_truncation_continuation=True,
            continuation_retry_attempts=3,
            continuation_retry_delay=0.01,
        )
        engine = RuntimeEngine(
            RuntimeEngineConfig(
                name="cont-503",
                workspace_dir=tmp_path,
                backend=LocalWorkspaceBackend(tmp_path, virtual_mode=True),
                model_factory=type("F", (), {"get_chat_model": lambda _s, _r: model})(),
                default_model="test/model",
                checkpointer=MemorySaver(),
                middleware=[
                    EngineModelRetryMiddleware(
                        max_retries=3,
                        initial_delay=0.01,
                        retry_on=lambda exc: isinstance(exc, CompanyModelError) and exc.retryable,
                    )
                ],
            )
        )
        streamed_tokens: list[str] = []
        async for ev in engine.stream(
            {"messages": [HumanMessage(content="long reply")], "thread_id": "t-503"}
        ):
            if ev.get("type") == "token":
                streamed_tokens.append(str(ev["content"]))
        assert "".join(streamed_tokens) == "AB"
        history = await engine.aget_history("t-503")
        ai_msgs = [m for m in history if isinstance(m, AIMessage)]
        assert ai_msgs[-1].content == "AB"
        assert calls == 3
    finally:
        await client.close()


def test_mcp_schema_preserves_bounds_and_defs_with_jsonschema_validator() -> None:
    # 1. Nullable union with sibling bounds and local $defs pointer.
    raw_schema = {
        "type": "object",
        "properties": {
            "count": {
                "anyOf": [{"type": "integer"}, {"type": "null"}],
                "minimum": 1,
                "maximum": 100,
                "default": None,
                "description": "Positive page size",
            },
            "filter": {
                "$defs": {
                    "FilterSpec": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "minimum": 1},
                        },
                        "required": ["id"],
                    }
                },
                "anyOf": [{"$ref": "#/properties/filter/$defs/FilterSpec"}, {"type": "null"}],
            },
        },
        "required": ["count"],
    }
    cleaned = strip_nullables_from_json_schema(raw_schema)
    validator = jsonschema.Draft202012Validator(cleaned)
    assert list(validator.iter_errors({"count": 5, "filter": {"id": 42}})) == []
    # Bound minimum=1 must still reject 0!
    assert list(validator.iter_errors({"count": 0})) != []
    # $ref to sibling $defs must still resolve and reject invalid nested id=0!
    assert list(validator.iter_errors({"count": 5, "filter": {"id": 0}})) != []

    # 2. Root node combining $defs with nullable anyOf([$ref, null]) keeps $defs intact.
    root_ref_schema = {
        "$defs": {
            "Payload": {
                "type": "object",
                "properties": {
                    "limit": {
                        "anyOf": [{"type": "integer"}, {"type": "null"}],
                        "minimum": 1,
                        "maximum": 50,
                    }
                },
                "required": ["limit"],
            }
        },
        "anyOf": [{"$ref": "#/$defs/Payload"}, {"type": "null"}],
    }
    cleaned_root = strip_nullables_from_json_schema(root_ref_schema)
    root_validator = jsonschema.Draft202012Validator(cleaned_root)
    assert list(root_validator.iter_errors({"limit": 10})) == []
    assert list(root_validator.iter_errors({"limit": 0})) != []


@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
@pytest.mark.asyncio
async def test_connector_preserves_intersecting_schemas_and_branch_references(union: str) -> None:
    from unittest.mock import AsyncMock

    from octop.infra.connectors.mcp_tool_cache import load_tools_with_remote_schema

    spec = {
        "type": "object",
        "required": ["count", "filter"],
        "properties": {
            "count": {"minimum": 0, union: [{"type": "null"}, {"type": "integer", "minimum": 10}]},
            "filter": {
                "required": ["order"],
                "properties": {"order": {"type": "integer"}},
                union: [
                    {
                        "type": "object",
                        "required": ["region"],
                        "properties": {"region": {"type": "string"}},
                    },
                    {"type": "null"},
                ],
            },
        },
    }
    inputs = [
        ({"count": 10, "filter": {"order": 1, "region": "north"}}, True),
        ({"count": 5, "filter": {"order": 1, "region": "north"}}, False),
        ({"count": 10, "filter": {"order": 1}}, False),
        ({"count": 10, "filter": {"region": "north"}}, False),
    ]
    for with_pointer in (False, True):
        if with_pointer:
            spec["properties"]["copy"] = {"$ref": f"#/properties/count/{union}/1"}
            inputs.append(
                ({"count": 10, "filter": {"order": 1, "region": "north"}, "copy": 2}, False)
            )
        remote = StructuredTool(
            name="sample_report", description="Report", args_schema=spec, coroutine=AsyncMock()
        )
        with patch(
            "langchain_mcp_adapters.client.MultiServerMCPClient.get_tools",
            new=AsyncMock(return_value=[remote]),
        ):
            tools = await load_tools_with_remote_schema(
                "sample", {"url": "http://company.test", "headers": {}, "allowed_tools": ["report"]}
            )
        original = jsonschema.Draft202012Validator(spec)
        cleaned = jsonschema.Draft202012Validator(tools[0].args_schema)
        for value, valid in inputs:
            assert original.is_valid(value) == cleaned.is_valid(value) == valid


def test_plan_uses_the_resolved_markdown_file_and_parent(tmp_path: Path) -> None:
    plans = tmp_path / "plans"
    plans.mkdir()
    ordinary = tmp_path / "ordinary.md"
    ordinary.touch()
    plan = plans / "draft.md"
    plan.touch()
    assert is_allowed_plan_path(plan.as_posix(), tmp_path)
    assert is_allowed_plan_path("/plans/new.md", tmp_path)
    try:
        (plans / "alias.md").symlink_to(ordinary)
    except OSError as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"Cannot create a symbolic link on this Windows host: {exc}")
    assert not is_allowed_plan_path("plans/alias.md", tmp_path)
    plans.rename(tmp_path / "old-plans")
    plans.symlink_to(tmp_path / "old-plans", target_is_directory=True)
    assert not is_allowed_plan_path("plans/new.md", tmp_path)


def test_plan_checks_the_open_file_before_changing_its_contents(tmp_path: Path) -> None:
    plans = tmp_path / "plans"
    plans.mkdir()
    draft = plans / "draft.md"
    draft.write_text("first draft", encoding="utf-8")
    try:
        (plans / "second-name.md").hardlink_to(draft)
    except OSError as exc:
        if os.name != "nt":
            raise
        pytest.skip(f"Cannot create a hard link on this Windows host: {exc}")
    backend = LocalWorkspaceBackend(tmp_path)
    token = _PLAN_DIRECTORY.set(plans.resolve())
    try:
        assert backend.write("plans/draft.md", "new draft").error
        assert backend.edit("plans/draft.md", "first", "second").error
        assert draft.read_text(encoding="utf-8") == "first draft"
    finally:
        _PLAN_DIRECTORY.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ['{"result":"' + "a" * 48_000 + '"}', "报📦" * 9000])
async def test_read_one_long_line_returns_bounded_lossless_pages(tmp_path: Path, line: str) -> None:
    budget = 12 * 1024
    work = tmp_path / "work"
    work.mkdir()
    (work / "report.txt").write_bytes(line.encode())
    cache = tmp_path / "context-cache"
    backend = CompositeWorkspaceBackend(
        default=LocalWorkspaceBackend(work), routes={"/.runtime/": LocalWorkspaceBackend(cache)}
    )
    read = next(t for t in build_workspace_tools(backend) if t.name == "read_file")
    assert "byte_offset" in read.tool_call_schema.model_fields
    assert "page_bytes" not in read.tool_call_schema.model_fields
    middleware = ToolOutputOffloader(offload_dir=cache / "tool-outputs")

    async def invoke(key: str, args: dict[str, Any]) -> str:
        async def call(request: ToolCallRequest) -> ToolMessage:
            return await read.ainvoke({"type": "tool_call", **request.tool_call})

        result = await middleware.awrap_tool_call(
            ToolCallRequest(tool_call={"id": key, "name": "read_file", "args": args}), call
        )
        assert result.status == "success"
        assert len(result.content.encode()) <= budget
        return result.content

    pointer = "/.runtime/tool-outputs/save.txt"
    assert pointer in await invoke("save", {"file_path": "report.txt"})
    saved = (cache / "tool-outputs/save.txt").read_bytes()
    assert saved.endswith(line.encode())
    page = await invoke("first", {"file_path": pointer, "offset": 0, "limit": 1})
    collected = bytearray()
    while match := re.search(r"\n\[next_byte_offset=(\d+)\]$", page):
        collected.extend(page[: match.start()].encode())
        assert int(match[1]) == len(collected)
        page = await invoke("next", {"file_path": pointer, "byte_offset": int(match[1])})
    collected.extend(page.encode())
    assert collected == saved
    assert len(list((cache / "tool-outputs").iterdir())) == 1
