"""MCP schema sanitization and argument preparation without flattening complex types."""

from __future__ import annotations

import copy
import inspect
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

_LLM_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def sanitize_llm_tool_name(name: str) -> str:
    """Return a tool name accepted by strict LLM APIs (``^[a-zA-Z0-9_-]+$``)."""
    if _LLM_TOOL_NAME_RE.match(name):
        return name
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


def _is_null_variant(variant: dict[str, Any]) -> bool:
    if variant.get("type") != "null":
        return False
    return set(variant.keys()) <= {"type", "title", "description", "default"}


def _references_union_branch(value: Any) -> bool:
    if isinstance(value, list):
        return any(_references_union_branch(item) for item in value)
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"} and isinstance(child, str):
                if {"anyOf", "oneOf"}.intersection(unquote(child).split("/")):
                    return True
            elif _references_union_branch(child):
                return True
    return False


def _strip_node_nullable(node: dict[str, Any], keep_indices: bool) -> None:
    """Recursively clean nullable unions while keeping sibling constraints, ``$defs``, and nested schemas."""
    node_type = node.get("type")
    if isinstance(node_type, list) and "null" in node_type:
        non_null = [t for t in node_type if t != "null"]
        if len(non_null) == 1:
            node["type"] = non_null[0]
        elif non_null:
            node["type"] = non_null

    for key in ("anyOf", "oneOf"):
        variants = node.get(key)
        if not isinstance(variants, list):
            continue
        for variant in variants:
            if isinstance(variant, dict):
                _strip_node_nullable(variant, keep_indices)
        kept = [v for v in variants if not (isinstance(v, dict) and _is_null_variant(v))]
        if not kept or len(kept) == len(variants):
            continue
        if keep_indices:
            # JSON Pointers may name a branch by its original array index.
            node[key] = [
                False if isinstance(v, dict) and _is_null_variant(v) else v for v in variants
            ]
        elif (
            len(kept) == 1
            and isinstance(kept[0], dict)
            and kept[0].keys() == {"type"}
            and "type" not in node
        ):
            node["type"] = kept[0]["type"]
            node.pop(key, None)
        else:
            # The parent and surviving branches are independently applicable schemas.
            node[key] = kept

    if "default" in node and node["default"] is None:
        node.pop("default", None)

    for map_key in ("properties", "patternProperties", "dependentSchemas"):
        mapping = node.get(map_key)
        if isinstance(mapping, dict):
            for entry in mapping.values():
                if isinstance(entry, dict):
                    _strip_node_nullable(entry, keep_indices)

    for list_key in ("allOf", "prefixItems"):
        seq = node.get(list_key)
        if isinstance(seq, list):
            for item in seq:
                if isinstance(item, dict):
                    _strip_node_nullable(item, keep_indices)

    items = node.get("items")
    if isinstance(items, dict):
        _strip_node_nullable(items, keep_indices)
    elif isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                _strip_node_nullable(item, keep_indices)

    for sub_key in ("additionalProperties", "not", "if", "then", "else"):
        sub = node.get(sub_key)
        if isinstance(sub, dict):
            _strip_node_nullable(sub, keep_indices)

    for defs_key in ("$defs", "definitions"):
        defs = node.get(defs_key)
        if isinstance(defs, dict):
            for entry in defs.values():
                if isinstance(entry, dict):
                    _strip_node_nullable(entry, keep_indices)


def strip_nullables_from_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a clean deep copy of *schema* with nullable clutter removed."""
    cleaned = copy.deepcopy(schema)
    if isinstance(cleaned, dict):
        _strip_node_nullable(cleaned, _references_union_branch(cleaned))
    return cleaned


def _remap_tool_arguments(arguments: dict[str, Any], aliases: dict[str, str]) -> dict[str, Any]:
    remapped = dict(arguments)
    for alias, canonical in aliases.items():
        if alias not in remapped:
            continue
        alias_value = remapped.get(alias)
        if alias_value in (None, ""):
            continue
        if canonical not in remapped or remapped.get(canonical) in (None, ""):
            remapped[canonical] = alias_value
        remapped.pop(alias, None)
    return remapped


def _prepare_tool_arguments(
    arguments: dict[str, Any],
    aliases: dict[str, str] | None,
) -> dict[str, Any]:
    prepared = _remap_tool_arguments(arguments, aliases) if aliases else arguments
    return {key: value for key, value in prepared.items() if value is not None}


def _with_prepared_arguments(
    original: Callable[..., Any],
    aliases: dict[str, str] | None,
) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(original):

        async def _async_wrapped(**arguments: Any) -> Any:
            return await original(**_prepare_tool_arguments(arguments, aliases))

        return _async_wrapped

    def _sync_wrapped(**arguments: Any) -> Any:
        return original(**_prepare_tool_arguments(arguments, aliases))

    return _sync_wrapped


def wrap_mcp_tool_arguments(tool: Any, *, aliases: dict[str, str] | None = None) -> None:
    """Remap parameter aliases and strip ``None`` values while keeping full nested schemas."""
    for attr in ("coroutine", "func"):
        original = getattr(tool, attr, None)
        if original is None or not callable(original):
            continue
        setattr(tool, attr, _with_prepared_arguments(original, aliases))
    raw_schema = getattr(tool, "args_schema", None)
    if isinstance(raw_schema, dict):
        tool.args_schema = strip_nullables_from_json_schema(raw_schema)
