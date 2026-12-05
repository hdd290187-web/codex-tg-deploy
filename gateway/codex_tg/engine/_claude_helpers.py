"""Pure parsing helpers, trackers, and classifiers for Claude Code stream-json."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from .protocol import (
    AgentEvent,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    PlanStepStatus,
    TokenUsage,
    ToolActivityKind,
    UsageEvent,
)

if TYPE_CHECKING:
    from .claude_parser import ClaudeStreamParser

_FILE_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {"Edit", "Write", "MultiEdit", "NotebookEdit"}
)
_FILE_READ_TOOLS: Final[frozenset[str]] = frozenset({"Read", "Glob", "Grep"})
_WEB_TOOLS: Final[frozenset[str]] = frozenset({"WebSearch", "WebFetch"})
_CHECKLIST_TOOLS: Final[frozenset[str]] = frozenset(
    {"TodoWrite", "TaskCreate", "TaskUpdate"}
)
_COMPACT_SYSTEM_SUBTYPES: Final[frozenset[str]] = frozenset(
    {"compact_boundary", "compacted", "auto_compact"}
)


def opt_str(value: object) -> str | None:
    """Return a stripped non-empty string or ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def opt_int(value: object) -> int | None:
    """Coerce a non-bool numeric/string value to ``int``, or return ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def opt_float(value: object) -> float | None:
    """Coerce a non-bool numeric/string value to ``float``, or return ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def int_field(mapping: Mapping[str, Any], key: str, default: int = 0) -> int:
    parsed = opt_int(mapping.get(key))
    return max(0, parsed) if parsed is not None else default


def truncate_summary(text: str | None, limit: int = 300) -> str | None:
    """Collapse whitespace and truncate a summary string safely."""
    if not text:
        return None
    compact = " ".join(text.split())
    if not compact:
        return None
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def parse_plan_step_status(raw: object) -> PlanStepStatus:
    text = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text in {"completed", "done", "finished"}:
        return PlanStepStatus.COMPLETED
    if text in {"in_progress", "running", "active", "working"}:
        return PlanStepStatus.IN_PROGRESS
    if text in {"blocked", "failed", "error", "cancelled", "canceled"}:
        return PlanStepStatus.BLOCKED
    return PlanStepStatus.PENDING


def classify_claude_tool_kind(name: str) -> ToolActivityKind:
    """Classify a Claude Code tool name into a unified :class:`ToolActivityKind`."""
    if name == "Bash":
        return ToolActivityKind.COMMAND
    if name in _FILE_EDIT_TOOLS:
        return ToolActivityKind.FILE_EDIT
    if name in _FILE_READ_TOOLS:
        return ToolActivityKind.FILE_READ
    if name in _WEB_TOOLS:
        return ToolActivityKind.WEB_SEARCH
    if name.startswith("mcp__"):
        return ToolActivityKind.MCP
    return ToolActivityKind.OTHER


def extract_file_paths(tool_input: Mapping[str, Any]) -> tuple[str, ...]:
    paths: list[str] = []
    for key in ("file_path", "notebook_path", "path"):
        val = opt_str(tool_input.get(key))
        if val and val not in paths:
            paths.append(val)
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for entry in edits:
            if isinstance(entry, Mapping):
                val = opt_str(entry.get("file_path") or entry.get("path"))
                if val and val not in paths:
                    paths.append(val)
    return tuple(paths)


def extract_tool_result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
                elif item.get("type") == "text" and item.get("content"):
                    parts.append(str(item["content"]))
        return "\n".join(parts)
    if isinstance(content, Mapping):
        text = content.get("text")
        if isinstance(text, str):
            return text
        return json.dumps(dict(content), ensure_ascii=False)
    if content is None:
        return ""
    return str(content)


def extract_context_window(
    model_usage: object,
    preferred_model: str | None = None,
) -> int | None:
    if not isinstance(model_usage, Mapping):
        return None
    if preferred_model and preferred_model in model_usage:
        preferred_entry = model_usage[preferred_model]
        if isinstance(preferred_entry, Mapping):
            cw = opt_int(
                preferred_entry.get("contextWindow")
                or preferred_entry.get("context_window")
            )
            if cw is not None and cw > 0:
                return cw
    best: int | None = None
    for entry in model_usage.values():
        if not isinstance(entry, Mapping):
            continue
        cw = opt_int(entry.get("contextWindow") or entry.get("context_window"))
        if cw is not None and cw > 0 and (best is None or cw > best):
            best = cw
    return best


def parse_claude_usage(
    raw: Mapping[str, Any],
    *,
    context_window: int | None = None,
    base: TokenUsage | None = None,
    total_cost_usd: float | None = None,
) -> TokenUsage:
    """Normalize a Claude ``usage`` object into :class:`TokenUsage`."""
    input_tokens = (
        int_field(raw, "input_tokens")
        if "input_tokens" in raw
        else (base.input_tokens if base is not None else 0)
    )
    output_tokens = (
        int_field(raw, "output_tokens")
        if "output_tokens" in raw
        else (base.output_tokens if base is not None else 0)
    )
    cached_input_tokens = (
        int_field(raw, "cache_read_input_tokens")
        if "cache_read_input_tokens" in raw
        else (base.cached_input_tokens if base is not None else 0)
    )
    cache_creation_input_tokens = (
        int_field(raw, "cache_creation_input_tokens")
        if "cache_creation_input_tokens" in raw
        else (base.cache_creation_input_tokens if base is not None else 0)
    )
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        total_tokens=None,
        context_window=context_window,
        total_cost_usd=total_cost_usd,
    )


@dataclass(slots=True)
class SubAgentTracker:
    """In-flight sub-agent metadata and aggregated forwarded text."""

    agent_id: str
    label: str | None = None
    action: str | None = None
    model: str | None = None
    prompt_summary: str | None = None
    parent_tool_use_id: str | None = None
    forwarded_chunks: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ToolTracker:
    """In-flight concrete tool metadata matched against ``tool_result`` blocks."""

    activity_id: str
    kind: ToolActivityKind
    name: str
    summary: str | None = None
    command: str | None = None
    file_paths: tuple[str, ...] = ()
    parent_tool_use_id: str | None = None


def handle_system_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle Claude ``system`` records (``init`` and compaction boundaries)."""
    subtype = str(event.get("subtype") or "").strip().lower()
    if subtype == "init":
        sid = opt_str(event.get("session_id"))
        if sid:
            parser.returned_session_id = sid
        model = opt_str(event.get("model"))
        if model:
            parser.model = model
        raw_tools = event.get("tools")
        if isinstance(raw_tools, list):
            parser.tools = tuple(str(tool) for tool in raw_tools if tool)
        cw = opt_int(event.get("contextWindow") or event.get("context_window"))
        if cw is not None and cw > 0:
            parser.context_window = cw
        return []

    compact_meta = event.get("compactMetadata") or event.get("compact_metadata")
    has_compact_marker = (
        subtype in _COMPACT_SYSTEM_SUBTYPES
        or "compact" in subtype
        or isinstance(compact_meta, Mapping)
        or bool(event.get("compaction"))
        or bool(event.get("isCompactSummary"))
    )
    if not has_compact_marker:
        return []

    detail_parts: list[str] = []
    if isinstance(compact_meta, Mapping):
        trigger = opt_str(compact_meta.get("trigger"))
        pre_tokens = opt_int(
            compact_meta.get("pre_tokens") or compact_meta.get("preTokens")
        )
        post_tokens = opt_int(
            compact_meta.get("post_tokens") or compact_meta.get("postTokens")
        )
        if trigger:
            detail_parts.append(f"trigger={trigger}")
        if pre_tokens is not None:
            detail_parts.append(f"pre_tokens={pre_tokens}")
        if post_tokens is not None:
            detail_parts.append(f"post_tokens={post_tokens}")

    message = opt_str(event.get("detail") or event.get("message") or event.get("summary"))
    if message:
        detail = f"{message}（{', '.join(detail_parts)}）" if detail_parts else message
    elif detail_parts:
        detail = f"Claude 自动压缩已完成（{', '.join(detail_parts)}）"
    else:
        detail = f"Claude 自动压缩边界（{subtype or 'compact'}）"

    usage_raw = event.get("usage")
    usage = (
        parser.parse_usage(usage_raw)
        if isinstance(usage_raw, Mapping) and usage_raw
        else parser.latest_usage
    )
    return [
        CompactEvent(
            session_id=parser.session_id,
            outcome=CompactOutcome.COMPACTED,
            turn_id=parser.turn_id,
            detail=detail,
            usage=usage,
        )
    ]


def handle_result_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle terminal Claude ``result`` records (cost, modelUsage, errors)."""
    parser.got_result = True
    emitted: list[AgentEvent] = []

    sid = opt_str(event.get("session_id"))
    if sid:
        parser.returned_session_id = sid

    parser.result_subtype = opt_str(event.get("subtype"))
    parser.result_text = str(event.get("result") or "")
    parser.is_error = bool(event.get("is_error", False))
    if parser.is_error:
        raw_errors = event.get("errors")
        if isinstance(raw_errors, list) and raw_errors:
            joined = "; ".join(str(item) for item in raw_errors if item)
        else:
            joined = ""
        parser.error_message = (
            joined or parser.result_text or parser.result_subtype or "Claude Code error"
        )

    cost = opt_float(event.get("total_cost_usd"))
    if cost is not None:
        parser.total_cost_usd = cost

    cw = extract_context_window(
        event.get("modelUsage") or event.get("model_usage"),
        preferred_model=parser.model,
    )
    if cw is not None:
        parser.context_window = cw

    usage_raw = event.get("usage")
    if isinstance(usage_raw, Mapping) and usage_raw:
        usage = parser.parse_usage(usage_raw, total_cost_usd=parser.total_cost_usd)
        parser.final_usage = usage
        parser.latest_usage = usage
        emitted.append(
            UsageEvent(
                session_id=parser.session_id,
                usage=usage,
                turn_id=parser.turn_id,
                is_cumulative=True,
            )
        )
    elif parser.latest_usage is not None:
        enriched = TokenUsage(
            input_tokens=parser.latest_usage.input_tokens,
            output_tokens=parser.latest_usage.output_tokens,
            cached_input_tokens=parser.latest_usage.cached_input_tokens,
            cache_creation_input_tokens=parser.latest_usage.cache_creation_input_tokens,
            reasoning_output_tokens=parser.latest_usage.reasoning_output_tokens,
            total_tokens=parser.latest_usage.total_tokens,
            context_window=parser.context_window or parser.latest_usage.context_window,
            total_cost_usd=(
                parser.total_cost_usd
                if parser.total_cost_usd is not None
                else parser.latest_usage.total_cost_usd
            ),
        )
        parser.final_usage = enriched
        parser.latest_usage = enriched
        emitted.append(
            UsageEvent(
                session_id=parser.session_id,
                usage=enriched,
                turn_id=parser.turn_id,
                is_cumulative=True,
            )
        )

    if parser.is_error:
        emitted.append(
            ErrorEvent(
                session_id=parser.session_id,
                message=parser.error_message,
                turn_id=parser.turn_id,
                severity=ErrorSeverity.ERROR,
                code=parser.result_subtype,
                recoverable=False,
            )
        )

    return emitted


__all__ = [
    "_CHECKLIST_TOOLS",
    "_COMPACT_SYSTEM_SUBTYPES",
    "_FILE_EDIT_TOOLS",
    "_FILE_READ_TOOLS",
    "_WEB_TOOLS",
    "SubAgentTracker",
    "ToolTracker",
    "classify_claude_tool_kind",
    "extract_context_window",
    "extract_file_paths",
    "extract_tool_result_text",
    "handle_result_event",
    "handle_system_event",
    "int_field",
    "opt_float",
    "opt_int",
    "opt_str",
    "parse_claude_usage",
    "parse_plan_step_status",
    "truncate_summary",
]
