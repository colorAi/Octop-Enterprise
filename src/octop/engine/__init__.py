"""Autonomous Octop Enterprise runtime engine (independent of ``octop-harness`` / ``deepagents``)."""

from __future__ import annotations

from octop.engine.guard import (
    GuardFinding,
    GuardRule,
    GuardSeverity,
    GuardThreatCategory,
    RuleBasedToolGuardian,
    ToolGuardEngine,
    ToolGuardMode,
    ToolGuardResult,
    build_tool_guard_hitl_request,
    bundled_rules_yaml_path,
    format_block_message,
    list_guard_rule_catalog,
    read_bundled_rules_yaml,
    validate_rules_yaml,
)
from octop.engine.mcp_schema import (
    sanitize_llm_tool_name,
    strip_nullables_from_json_schema,
    wrap_mcp_tool_arguments,
)
from octop.engine.memory_recall import (
    RECALL_SNAPSHOT_KEY,
    count_tokens_with_recall,
    has_recall_snapshot,
    replay_recall_snapshots,
    stamp_recall_snapshot,
)
from octop.engine.middleware import (
    EngineMiddleware,
    ModelCallRequest,
    ModelCallResult,
    ToolCallRequest,
)
from octop.engine.resilience import (
    OFFLOAD_THRESHOLD_BYTES,
    ContextCompactor,
    EngineModelRetryMiddleware,
    ToolFailureTracker,
    ToolOutputOffloader,
    estimate_prompt_tokens,
)
from octop.engine.runtime import RuntimeEngine, RuntimeEngineConfig, setup_engine_logging
from octop.engine.workspace import (
    CompositeWorkspaceBackend,
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileData,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LocalWorkspaceBackend,
    LsResult,
    ReadResult,
    WorkspaceBackendProtocol,
    WriteResult,
    build_workspace_tools,
)

ENGINE_VERSION = "1.1.0"
SEGMENT_KEYS: tuple[str, ...] = (
    "system_prompt",
    "tool_definitions",
    "rules",
    "skills",
    "mcp",
    "subagent_definitions",
    "conversation",
)
INBOUND_ATTACHMENTS_KEY = "octop_inbound_attachments"
CHECKPOINT_TS_KEY = "checkpoint_ts"
COMPOSER_CTX_KEY = "octop_composer_context"
CONFIGURABLE_MODEL_SETTINGS = "model_settings"
CONFIGURABLE_MAX_INPUT_TOKENS = "max_input_tokens"

__all__ = [
    "CHECKPOINT_TS_KEY",
    "COMPOSER_CTX_KEY",
    "CONFIGURABLE_MAX_INPUT_TOKENS",
    "CONFIGURABLE_MODEL_SETTINGS",
    "ENGINE_VERSION",
    "INBOUND_ATTACHMENTS_KEY",
    "OFFLOAD_THRESHOLD_BYTES",
    "RECALL_SNAPSHOT_KEY",
    "SEGMENT_KEYS",
    "CompositeWorkspaceBackend",
    "ContextCompactor",
    "DeleteResult",
    "EditResult",
    "EngineMiddleware",
    "EngineModelRetryMiddleware",
    "ExecuteResponse",
    "FileData",
    "FileDownloadResponse",
    "FileInfo",
    "FileUploadResponse",
    "GlobResult",
    "GrepMatch",
    "GrepResult",
    "GuardFinding",
    "GuardRule",
    "GuardSeverity",
    "GuardThreatCategory",
    "LocalWorkspaceBackend",
    "LsResult",
    "ModelCallRequest",
    "ModelCallResult",
    "ReadResult",
    "RuleBasedToolGuardian",
    "RuntimeEngine",
    "RuntimeEngineConfig",
    "ToolCallRequest",
    "ToolFailureTracker",
    "ToolGuardEngine",
    "ToolGuardMode",
    "ToolGuardResult",
    "ToolOutputOffloader",
    "WorkspaceBackendProtocol",
    "WriteResult",
    "build_tool_guard_hitl_request",
    "build_workspace_tools",
    "bundled_rules_yaml_path",
    "count_tokens_with_recall",
    "estimate_prompt_tokens",
    "format_block_message",
    "has_recall_snapshot",
    "list_guard_rule_catalog",
    "read_bundled_rules_yaml",
    "replay_recall_snapshots",
    "sanitize_llm_tool_name",
    "setup_engine_logging",
    "stamp_recall_snapshot",
    "strip_nullables_from_json_schema",
    "validate_rules_yaml",
    "wrap_mcp_tool_arguments",
]
