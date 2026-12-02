"""Company-side MCP discovery and invocation for one employee task."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from octop.engine.mcp_schema import sanitize_llm_tool_name
from octop.infra.company_runtime.service import CompanyRuntimeService, denied
from octop.infra.db.repos.company_runtime import RuntimeConflict, encode
from octop.infra.utils.asyncio import offload


async def describe_tools(svc: CompanyRuntimeService, names: list[str]) -> list[dict[str, Any]]:
    registry = svc.server.app_runtime.agent_registry
    result = []
    seen: set[str] = set()
    try:
        async with asyncio.timeout(20):
            selected = await registry.desktop_mcp_tools(svc.owner, names)
    except TimeoutError as exc:
        raise denied("company_mcp_unavailable", 503) from exc
    for server, tools in selected.items():
        for tool in tools:
            qualified = tool.name if tool.name.startswith(server + "_") else f"{server}_{tool.name}"
            name = "mcp_" + sanitize_llm_tool_name(qualified)
            if len(name) > 64:
                name = name[:47] + "_" + hashlib.sha256(qualified.encode()).hexdigest()[:16]
            if name in seen:
                raise denied("company_mcp_tool_name_conflict")
            if len(seen) >= 160:
                raise denied("company_mcp_too_many_tools", 422)
            seen.add(name)
            schema = convert_to_openai_tool(tool)["function"]
            result.append(
                {
                    "name": name,
                    "server": server,
                    "tool": tool.name,
                    "description": schema.get("description", ""),
                    "parameters": schema.get("parameters", {"type": "object", "properties": {}}),
                }
            )
    if len(encode(result).encode()) > 1024**2:
        raise denied("company_mcp_schema_too_large", 413)
    return result


async def invoke_tool(
    svc: CompanyRuntimeService,
    task_id: str,
    name: str,
    arguments: dict[str, Any],
    operation_id: str,
) -> dict[str, Any]:
    task = await svc.task(task_id, active=True)
    selected = json.loads(task["expert_json"]).get("mcp_tools", [])
    spec = next((item for item in selected if item["name"] == name), None)
    if not spec:
        raise denied("company_mcp_not_selected", 403)
    registry = svc.server.app_runtime.agent_registry
    tools = await registry.desktop_mcp_tools(svc.owner, [spec["server"]])
    tool = next((t for t in tools.get(spec["server"], []) if t.name == spec["tool"]), None)
    if tool is None:
        raise denied("company_mcp_not_available", 403)
    payload = encode([name, arguments]).encode()
    if len(payload) > 1024**2:
        raise denied("company_mcp_input_too_large", 413)
    operation = "mcp:" + operation_id
    try:
        old = await offload(
            svc.repo.begin_operation,
            task_id,
            operation,
            hashlib.sha256(payload).hexdigest(),
            require_active=True,
        )
    except RuntimeConflict as exc:
        raise denied(str(exc)) from exc
    if old:
        if old["status"] == "completed":
            return dict(json.loads(old["result_json"]))
        raise denied(
            "company_mcp_operation_pending"
            if old["status"] == "running"
            else "company_mcp_result_unknown"
        )
    try:
        value = await tool.ainvoke(arguments)
        content = value.content if isinstance(value, ToolMessage) else value
        if not isinstance(content, (list, str)):
            content = encode(content)
        result = {"content": content}
        if len(encode(result).encode()) > 4 * 1024**2:
            raise ValueError("company_mcp_result_too_large")
        await offload(svc.repo.finish_operation, task_id, operation, result)
        return result
    except (Exception, asyncio.CancelledError) as exc:
        await offload(svc.repo.fail_operation, task_id, operation, "company_mcp_result_unknown")
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise denied("company_mcp_result_unknown", 502) from exc
