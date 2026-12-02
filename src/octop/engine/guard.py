"""L1 tool-call parameter guard engine and bundled shell/path rules."""

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml

logger = logging.getLogger(__name__)

ToolGuardMode = Literal["block", "warn", "require_approval"]

_DEFAULT_RULES_DIR = Path(__file__).resolve().parent / "rules"
_DEFAULT_RULE_FILES = ("dangerous_shell_commands.yaml",)


class GuardSeverity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"
    SAFE = "SAFE"


class GuardThreatCategory(StrEnum):
    COMMAND_INJECTION = "command_injection"
    DATA_EXFILTRATION = "data_exfiltration"
    PATH_TRAVERSAL = "path_traversal"
    SENSITIVE_FILE_ACCESS = "sensitive_file_access"
    NETWORK_ABUSE = "network_abuse"
    CREDENTIAL_EXPOSURE = "credential_exposure"
    RESOURCE_ABUSE = "resource_abuse"
    PROMPT_INJECTION = "prompt_injection"
    CODE_EXECUTION = "code_execution"
    PRIVILEGE_ESCALATION = "privilege_escalation"


@dataclass
class GuardFinding:
    id: str
    rule_id: str
    category: GuardThreatCategory
    severity: GuardSeverity
    title: str
    description: str
    tool_name: str
    param_name: str | None = None
    matched_pattern: str | None = None
    snippet: str | None = None
    remediation: str | None = None
    guardian: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "category": self.category.value,
            "severity": self.severity.value,
            "title": self.title,
            "description": self.description,
            "tool_name": self.tool_name,
            "param_name": self.param_name,
            "matched_pattern": self.matched_pattern,
            "snippet": self.snippet,
            "remediation": self.remediation,
            "guardian": self.guardian,
        }


@dataclass
class ToolGuardResult:
    tool_name: str
    params: dict[str, Any]
    findings: list[GuardFinding] = field(default_factory=list)
    guard_duration_seconds: float = 0.0
    guardians_used: list[str] = field(default_factory=list)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_safe(self) -> bool:
        return not any(
            f.severity in (GuardSeverity.CRITICAL, GuardSeverity.HIGH, GuardSeverity.MEDIUM)
            for f in self.findings
        )

    @property
    def max_severity(self) -> GuardSeverity:
        if not self.findings:
            return GuardSeverity.SAFE
        order = (
            GuardSeverity.CRITICAL,
            GuardSeverity.HIGH,
            GuardSeverity.MEDIUM,
            GuardSeverity.LOW,
            GuardSeverity.INFO,
        )
        for sev in order:
            if any(f.severity == sev for f in self.findings):
                return sev
        return GuardSeverity.SAFE

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "is_safe": self.is_safe,
            "max_severity": self.max_severity.value,
            "findings": [f.to_dict() for f in self.findings],
            "guard_duration_seconds": self.guard_duration_seconds,
            "guardians_used": list(self.guardians_used),
            "timestamp": self.timestamp.isoformat(),
        }


class GuardRule:
    """Single regex-based guard detection rule."""

    __slots__ = (
        "category",
        "compiled_exclude_patterns",
        "compiled_patterns",
        "description",
        "exclude_patterns",
        "id",
        "params",
        "patterns",
        "remediation",
        "severity",
        "tools",
    )

    def __init__(self, rule_data: dict[str, Any]) -> None:
        self.id: str = str(rule_data["id"])
        raw_tool = rule_data.get("tool", rule_data.get("tools", []))
        if isinstance(raw_tool, str):
            self.tools: list[str] = [raw_tool] if raw_tool else []
        else:
            self.tools = [str(x) for x in (raw_tool or [])]
        raw_params = rule_data.get("params", rule_data.get("param", []))
        if isinstance(raw_params, str):
            self.params: list[str] = [raw_params] if raw_params else []
        else:
            self.params = [str(x) for x in (raw_params or [])]
        self.category = GuardThreatCategory(rule_data["category"])
        self.severity = GuardSeverity(rule_data["severity"])
        self.patterns: list[str] = list(rule_data.get("patterns", []))
        self.exclude_patterns: list[str] = list(rule_data.get("exclude_patterns", []))
        self.description: str = str(rule_data.get("description", ""))
        self.remediation: str = str(rule_data.get("remediation", ""))
        self.compiled_patterns: list[re.Pattern[str]] = []
        for pat in self.patterns:
            try:
                self.compiled_patterns.append(re.compile(pat, re.IGNORECASE))
            except re.error as exc:
                logger.warning("Bad regex in guard rule %s: %s", self.id, exc)
        self.compiled_exclude_patterns: list[re.Pattern[str]] = []
        for pat in self.exclude_patterns:
            try:
                self.compiled_exclude_patterns.append(re.compile(pat, re.IGNORECASE))
            except re.error as exc:
                logger.warning("Bad exclude regex in guard rule %s: %s", self.id, exc)

    def applies_to_tool(self, tool_name: str) -> bool:
        return not self.tools or tool_name in self.tools

    def applies_to_param(self, param_name: str) -> bool:
        return not self.params or param_name in self.params

    def match(self, value: str) -> tuple[re.Match[str] | None, str | None]:
        if any(ep.search(value) for ep in self.compiled_exclude_patterns):
            return None, None
        for pattern in self.compiled_patterns:
            m = pattern.search(value)
            if m:
                return m, pattern.pattern
        return None, None


def bundled_rules_yaml_path() -> Path:
    """Return path to the bundled ``dangerous_shell_commands.yaml``."""
    return _DEFAULT_RULES_DIR / _DEFAULT_RULE_FILES[0]


def read_bundled_rules_yaml() -> str:
    """Return the bundled guard rules YAML text."""
    return bundled_rules_yaml_path().read_text(encoding="utf-8")


def validate_rules_yaml(content: str) -> tuple[list[GuardRule], list[str]]:
    """Parse and validate YAML rule definitions."""
    errors: list[str] = []
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        return [], [str(exc)]
    if data is None:
        return [], ["YAML document is empty"]
    if not isinstance(data, list):
        return [], ["Root must be a YAML list of rules"]
    rules: list[GuardRule] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"Rule #{index + 1}: expected a mapping")
            continue
        try:
            rules.append(GuardRule(item))
        except (KeyError, TypeError, ValueError) as exc:
            rule_id = item.get("id", index + 1)
            errors.append(f"Rule {rule_id}: {exc}")
    return rules, errors


def load_rules_from_yaml(yaml_path: Path) -> list[GuardRule]:
    try:
        with yaml_path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        if not isinstance(data, list):
            return []
        rules: list[GuardRule] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                rules.append(GuardRule(item))
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Skipping invalid rule %r in %s: %s", item.get("id"), yaml_path, exc)
        return rules
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Failed to load guard rules from %s: %s", yaml_path, exc)
        return []


def load_rules_from_directory(rules_dir: Path | None = None) -> list[GuardRule]:
    directory = rules_dir or _DEFAULT_RULES_DIR
    if not directory.is_dir():
        logger.warning("Guard rules directory not found: %s", directory)
        return []
    rules: list[GuardRule] = []
    for filename in _DEFAULT_RULE_FILES:
        yaml_file = directory / filename
        if yaml_file.is_file():
            rules.extend(load_rules_from_yaml(yaml_file))
    return rules


class RuleBasedToolGuardian:
    """Match tool parameter strings against bundled YAML regex rules."""

    name = "rule_based_tool_guardian"

    def __init__(self, *, rules_dir: Path | None = None) -> None:
        self._rules_dir = rules_dir
        self._rules: list[GuardRule] = load_rules_from_directory(rules_dir)

    @property
    def rule_count(self) -> int:
        return len(self._rules)

    def reload(self) -> None:
        self._rules = load_rules_from_directory(self._rules_dir)

    def guard(self, tool_name: str, params: dict[str, Any]) -> list[GuardFinding]:
        findings: list[GuardFinding] = []
        applicable = [r for r in self._rules if r.applies_to_tool(tool_name)]
        if not applicable:
            return findings
        for param_name, param_value in params.items():
            value_str = str(param_value) if param_value is not None else ""
            if not value_str:
                continue
            for rule in applicable:
                if not rule.applies_to_param(param_name):
                    continue
                m, pattern_str = rule.match(value_str)
                if not m:
                    continue
                start = max(0, m.start() - 40)
                end = min(len(value_str), m.end() + 40)
                findings.append(
                    GuardFinding(
                        id=str(uuid.uuid4()),
                        rule_id=rule.id,
                        category=rule.category,
                        severity=rule.severity,
                        title=rule.description or rule.id,
                        description=f"Rule {rule.id} matched parameter '{param_name}' of tool '{tool_name}'.",
                        tool_name=tool_name,
                        param_name=param_name,
                        matched_pattern=pattern_str,
                        snippet=value_str[start:end],
                        remediation=rule.remediation,
                        guardian=self.name,
                    )
                )
        return findings


def list_guard_rule_catalog(*, rules_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return built-in guard rules for read-only inspection."""
    rules = load_rules_from_directory(rules_dir)
    return [
        {
            "id": rule.id,
            "tools": list(rule.tools),
            "params": list(rule.params),
            "category": rule.category.value,
            "severity": rule.severity.value,
            "description": rule.description,
            "remediation": rule.remediation,
            "patterns": list(rule.patterns),
            "exclude_patterns": list(rule.exclude_patterns),
        }
        for rule in rules
    ]


_BLOCKING_SEVERITIES: dict[ToolGuardMode, frozenset[GuardSeverity]] = {
    "block": frozenset({GuardSeverity.CRITICAL, GuardSeverity.HIGH}),
    "require_approval": frozenset(
        {GuardSeverity.CRITICAL, GuardSeverity.HIGH, GuardSeverity.MEDIUM}
    ),
    "warn": frozenset(),
}


class ToolGuardEngine:
    """Scan tool parameters against registered rule guardians before execution."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        mode: ToolGuardMode = "block",
        rules_dir: Path | str | None = None,
    ) -> None:
        self._enabled = enabled
        self._mode: ToolGuardMode = mode
        resolved = Path(rules_dir) if rules_dir is not None else None
        self._guardians = [RuleBasedToolGuardian(rules_dir=resolved)]

    def reload_rules(self) -> None:
        for guardian in self._guardians:
            guardian.reload()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def mode(self) -> ToolGuardMode:
        return self._mode

    def configure(
        self,
        *,
        enabled: bool | None = None,
        mode: ToolGuardMode | None = None,
    ) -> None:
        if enabled is not None:
            self._enabled = enabled
        if mode is not None:
            self._mode = mode

    def should_block(self, result: ToolGuardResult) -> bool:
        blocking = _BLOCKING_SEVERITIES.get(self._mode, frozenset())
        if not blocking:
            return False
        return any(f.severity in blocking for f in result.findings)

    def guard(self, tool_name: str, params: dict[str, Any]) -> ToolGuardResult | None:
        if not self._enabled:
            return None
        t0 = time.monotonic()
        result = ToolGuardResult(tool_name=tool_name, params=params)
        for guardian in self._guardians:
            try:
                result.findings.extend(guardian.guard(tool_name, params))
                result.guardians_used.append(guardian.name)
            except (OSError, RuntimeError, TypeError, ValueError, re.error) as exc:
                logger.warning("Tool guardian %s failed on %s: %s", guardian.name, tool_name, exc)
        result.guard_duration_seconds = time.monotonic() - t0
        return result


def format_block_message(result: ToolGuardResult, *, mode: ToolGuardMode) -> str:
    """Format a human-readable denial or approval message for flagged tool calls."""
    header = (
        "Tool call blocked by security policy (command guard)."
        if mode == "block"
        else "Tool call requires approval (command guard detected risky parameters)."
    )
    lines = [header, f"Tool: {result.tool_name}", ""]
    for finding in result.findings[:5]:
        lines.append(f"- [{finding.severity.value}] {finding.title}")
        if finding.snippet:
            lines.append(f"  snippet: {finding.snippet!r}")
        if finding.remediation:
            lines.append(f"  remediation: {finding.remediation}")
    if len(result.findings) > 5:
        lines.append(f"... and {len(result.findings) - 5} more finding(s)")
    return "\n".join(lines)


def build_tool_guard_hitl_request(result: ToolGuardResult) -> dict[str, Any]:
    """Build a structured HITL approval request payload for unsafe tool parameters."""
    tool_name = result.tool_name
    return {
        "action_requests": [
            {
                "name": tool_name,
                "args": dict(result.params),
                "description": format_block_message(result, mode="require_approval"),
            }
        ],
        "review_configs": [
            {
                "action_name": tool_name,
                "allowed_decisions": ["approve", "reject"],
            }
        ],
    }
