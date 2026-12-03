"""Stateful stream-json parser and event normalizers for Claude Code 2.1.332+.

Translates NDJSON ``system``, ``stream_event``, ``assistant``, ``user``
(``tool_result``), and ``result`` records into unified :data:`AgentEvent`
instances while tracking sub-agents, plan checklists, and token usage.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from .protocol import (
    AgentEvent,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    UsageEvent,
)

_FILE_EDIT_TOOLS: Final[frozenset[str]] = frozenset(
    {"Edit", "Write", "MultiEdit", "NotebookEdit"}
)
_FILE_READ_TOOLS: Final[frozenset[str]] = frozenset({"Read", "Glob", "Grep"})
_WEB_TOOLS: Final[frozenset[str]] = frozenset({"WebSearch", "WebFetch"})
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


class ClaudeStreamParser:
    """Stateful per-turn parser translating Claude Code 2.1.332 ``stream-json`` lines."""

    def __init__(
        self,
        *,
        session_id: str,
        turn_id: str,
        model: str | None = None,
        context_window: int | None = None,
    ) -> None:
        self.session_id: str = session_id
        self.turn_id: str = turn_id
        self.model: str | None = model
        self.tools: tuple[str, ...] = ()
        self.context_window: int | None = context_window

        self.latest_usage: TokenUsage | None = None
        self.final_usage: TokenUsage | None = None
        self.total_cost_usd: float | None = None

        self.got_result: bool = False
        self.result_text: str = ""
        self.is_error: bool = False
        self.error_message: str = ""
        self.result_subtype: str | None = None
        self.returned_session_id: str | None = None

        self.streamed_main_text_chunks: list[str] = []
        self.assistant_main_text_chunks: list[str] = []
        self.current_stream_text_by_scope: dict[str | None, list[str]] = {}
        self.streamed_text_scopes: set[str | None] = set()
        self.streamed_thinking_scopes: set[str | None] = set()
        self.stream_msg_usage_by_scope: dict[str | None, TokenUsage] = {}

        self.active_subagents: dict[str, SubAgentTracker] = {}
        self.active_tools: dict[str, ToolTracker] = {}
        self.task_steps: dict[str, PlanStep] = {}
        self.task_step_order: list[str] = []
        self.next_synthetic_task_id: int = 0

    @property
    def final_text(self) -> str:
        if self.result_text:
            return self.result_text
        if self.streamed_main_text_chunks:
            return "".join(self.streamed_main_text_chunks)
        if self.assistant_main_text_chunks:
            return "\n".join(self.assistant_main_text_chunks)
        return ""

    def subagent_text(self, agent_id: str) -> str:
        """Return all forwarded text aggregated for ``agent_id``."""
        tracker = self.active_subagents.get(agent_id)
        return "".join(tracker.forwarded_chunks) if tracker is not None else ""

    def current_plan_steps(self) -> tuple[PlanStep, ...]:
        """Return the latest structured checklist snapshot."""
        return tuple(
            self.task_steps[step_id]
            for step_id in self.task_step_order
            if step_id in self.task_steps
        )

    def parse_usage(
        self,
        raw: Mapping[str, Any],
        *,
        base: TokenUsage | None = None,
        total_cost_usd: float | None = None,
    ) -> TokenUsage:
        return parse_claude_usage(
            raw,
            context_window=self.context_window,
            base=base,
            total_cost_usd=total_cost_usd,
        )

    def get_or_create_subagent(
        self,
        agent_id: str,
        *,
        parent_tool_use_id: str | None = None,
    ) -> SubAgentTracker:
        tracker = self.active_subagents.get(agent_id)
        if tracker is None:
            tracker = SubAgentTracker(
                agent_id=agent_id,
                parent_tool_use_id=parent_tool_use_id,
            )
            self.active_subagents[agent_id] = tracker
        return tracker

    def feed_line(self, raw_line: bytes | str) -> list[AgentEvent]:
        """Parse a single NDJSON line from Claude Code stdout."""
        text = (
            raw_line.decode("utf-8", errors="replace").strip()
            if isinstance(raw_line, bytes)
            else raw_line.strip()
        )
        if not text:
            return []
        try:
            parsed: object = json.loads(text)
        except ValueError:
            return []
        if not isinstance(parsed, Mapping):
            return []
        return self.feed_event(parsed)

    def feed_event(self, event: Mapping[str, Any]) -> list[AgentEvent]:
        """Normalize a single decoded Claude ``stream-json`` event object."""
        event_type = str(event.get("type") or "").strip().lower()
        if event_type == "system":
            return handle_system_event(self, event)
        if event_type == "stream_event":
            return handle_stream_event(self, event)
        if event_type == "assistant":
            return handle_assistant_event(self, event)
        if event_type == "user":
            return handle_user_event(self, event)
        if event_type == "result":
            return handle_result_event(self, event)
        return []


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


def handle_stream_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle Claude ``--include-partial-messages`` ``stream_event`` records."""
    inner = event.get("event")
    if not isinstance(inner, Mapping):
        return []
    parent_tool_use_id = opt_str(event.get("parent_tool_use_id"))
    inner_type = str(inner.get("type") or "").strip().lower()
    emitted: list[AgentEvent] = []

    if inner_type == "message_start":
        parser.streamed_text_scopes.discard(parent_tool_use_id)
        parser.streamed_thinking_scopes.discard(parent_tool_use_id)
        parser.current_stream_text_by_scope[parent_tool_use_id] = []
        parser.stream_msg_usage_by_scope.pop(parent_tool_use_id, None)

        msg = inner.get("message")
        if isinstance(msg, Mapping):
            usage_raw = msg.get("usage")
            if isinstance(usage_raw, Mapping) and usage_raw:
                usage = parser.parse_usage(usage_raw)
                parser.stream_msg_usage_by_scope[parent_tool_use_id] = usage
                if parent_tool_use_id is None or parser.latest_usage is None:
                    parser.latest_usage = usage
                emitted.append(
                    UsageEvent(
                        session_id=parser.session_id,
                        usage=usage,
                        turn_id=parser.turn_id,
                        is_cumulative=False,
                    )
                )
        return emitted

    if inner_type == "message_delta":
        usage_raw = inner.get("usage")
        if isinstance(usage_raw, Mapping) and usage_raw:
            base = parser.stream_msg_usage_by_scope.get(parent_tool_use_id)
            usage = parser.parse_usage(usage_raw, base=base)
            parser.stream_msg_usage_by_scope[parent_tool_use_id] = usage
            if parent_tool_use_id is None or parser.latest_usage is None:
                parser.latest_usage = usage
            emitted.append(
                UsageEvent(
                    session_id=parser.session_id,
                    usage=usage,
                    turn_id=parser.turn_id,
                    is_cumulative=False,
                )
            )
        return emitted

    if inner_type == "content_block_delta":
        delta_obj = inner.get("delta")
        if not isinstance(delta_obj, Mapping):
            return []
        delta_type = str(delta_obj.get("type") or "").strip().lower()
        if delta_type == "text_delta":
            text = str(delta_obj.get("text") or "")
            if not text:
                return []
            parser.streamed_text_scopes.add(parent_tool_use_id)
            parser.current_stream_text_by_scope.setdefault(parent_tool_use_id, []).append(text)
            if parent_tool_use_id is None:
                parser.streamed_main_text_chunks.append(text)
            emitted.append(
                TextDeltaEvent(
                    session_id=parser.session_id,
                    delta=text,
                    turn_id=parser.turn_id,
                    is_thinking=False,
                    parent_tool_use_id=parent_tool_use_id,
                )
            )
            if parent_tool_use_id is not None:
                tracker = parser.get_or_create_subagent(parent_tool_use_id)
                tracker.forwarded_chunks.append(text)
                emitted.append(
                    SubAgentEvent(
                        session_id=parser.session_id,
                        agent_id=parent_tool_use_id,
                        status=SubAgentStatus.RUNNING,
                        turn_id=parser.turn_id,
                        label=tracker.label,
                        action=tracker.action,
                        model=tracker.model,
                        prompt_summary=tracker.prompt_summary,
                        text_delta=text,
                        parent_tool_use_id=parent_tool_use_id,
                    )
                )
            return emitted

        if delta_type == "thinking_delta":
            thinking = str(delta_obj.get("thinking") or delta_obj.get("text") or "")
            if not thinking:
                return []
            parser.streamed_thinking_scopes.add(parent_tool_use_id)
            emitted.append(
                TextDeltaEvent(
                    session_id=parser.session_id,
                    delta=thinking,
                    turn_id=parser.turn_id,
                    is_thinking=True,
                    parent_tool_use_id=parent_tool_use_id,
                )
            )
            return emitted

    return emitted


def handle_assistant_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle Claude ``assistant`` message records (usage, text, thinking, tools)."""
    message = event.get("message")
    if not isinstance(message, Mapping):
        return []
    parent_tool_use_id = opt_str(event.get("parent_tool_use_id"))
    emitted: list[AgentEvent] = []

    if parent_tool_use_id is None:
        model = opt_str(message.get("model"))
        if model:
            parser.model = model

    usage_raw = message.get("usage")
    if isinstance(usage_raw, Mapping) and usage_raw:
        usage = parser.parse_usage(usage_raw)
        if parent_tool_use_id is None or parser.latest_usage is None:
            parser.latest_usage = usage
        emitted.append(
            UsageEvent(
                session_id=parser.session_id,
                usage=usage,
                turn_id=parser.turn_id,
                is_cumulative=False,
            )
        )

    streamed_chunks = parser.current_stream_text_by_scope.get(parent_tool_use_id, [])
    streamed_joined = "".join(streamed_chunks)
    had_streamed_text = parent_tool_use_id in parser.streamed_text_scopes
    had_streamed_thinking = parent_tool_use_id in parser.streamed_thinking_scopes

    blocks = message.get("content")
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            block_type = str(block.get("type") or "").strip().lower()
            if block_type == "text":
                text = str(block.get("text") or "")
                if not text:
                    continue
                if parent_tool_use_id is not None:
                    if had_streamed_text and streamed_joined == text:
                        continue
                    tracker = parser.get_or_create_subagent(parent_tool_use_id)
                    tracker.forwarded_chunks.append(text)
                    emitted.append(
                        SubAgentEvent(
                            session_id=parser.session_id,
                            agent_id=parent_tool_use_id,
                            status=SubAgentStatus.RUNNING,
                            turn_id=parser.turn_id,
                            label=tracker.label,
                            action=tracker.action,
                            model=tracker.model,
                            prompt_summary=tracker.prompt_summary,
                            text_delta=text,
                            parent_tool_use_id=parent_tool_use_id,
                        )
                    )
                    emitted.append(
                        TextDeltaEvent(
                            session_id=parser.session_id,
                            delta=text,
                            turn_id=parser.turn_id,
                            is_thinking=False,
                            parent_tool_use_id=parent_tool_use_id,
                        )
                    )
                else:
                    if had_streamed_text and streamed_joined == text:
                        continue
                    parser.assistant_main_text_chunks.append(text)
                    emitted.append(
                        TextDeltaEvent(
                            session_id=parser.session_id,
                            delta=text,
                            turn_id=parser.turn_id,
                            is_thinking=False,
                            parent_tool_use_id=None,
                        )
                    )
            elif block_type == "thinking":
                thinking = str(block.get("thinking") or block.get("text") or "")
                if thinking and not had_streamed_thinking:
                    emitted.append(
                        TextDeltaEvent(
                            session_id=parser.session_id,
                            delta=thinking,
                            turn_id=parser.turn_id,
                            is_thinking=True,
                            parent_tool_use_id=parent_tool_use_id,
                        )
                    )
            elif block_type == "tool_use":
                emitted.extend(
                    handle_tool_use_block(
                        parser,
                        block,
                        parent_tool_use_id=parent_tool_use_id,
                    )
                )

    parser.streamed_text_scopes.discard(parent_tool_use_id)
    parser.streamed_thinking_scopes.discard(parent_tool_use_id)
    parser.current_stream_text_by_scope.pop(parent_tool_use_id, None)
    parser.stream_msg_usage_by_scope.pop(parent_tool_use_id, None)
    return emitted


def handle_tool_use_block(
    parser: ClaudeStreamParser,
    block: Mapping[str, Any],
    *,
    parent_tool_use_id: str | None,
) -> list[AgentEvent]:
    """Classify and record a Claude ``tool_use`` block."""
    tool_id = opt_str(block.get("id")) or f"tool-{uuid.uuid4().hex[:8]}"
    name = opt_str(block.get("name")) or "unknown"
    raw_input = block.get("input")
    tool_input: Mapping[str, Any] = raw_input if isinstance(raw_input, Mapping) else {}

    if name == "TodoWrite":
        return handle_todo_write(parser, tool_input)
    if name == "TaskCreate":
        return handle_task_create(parser, tool_input)
    if name == "TaskUpdate":
        return handle_task_update(parser, tool_input)

    is_subagent = name == "Agent" or (
        name == "Task"
        and any(k in tool_input for k in ("subagent_type", "prompt", "description"))
    )
    if is_subagent:
        label = opt_str(
            tool_input.get("description")
            or tool_input.get("subagent_type")
            or tool_input.get("name")
        )
        model = opt_str(tool_input.get("model"))
        prompt_summary = truncate_summary(opt_str(tool_input.get("prompt")), 300)
        parser.active_subagents[tool_id] = SubAgentTracker(
            agent_id=tool_id,
            label=label,
            action=name,
            model=model,
            prompt_summary=prompt_summary,
            parent_tool_use_id=parent_tool_use_id,
        )
        return [
            SubAgentEvent(
                session_id=parser.session_id,
                agent_id=tool_id,
                status=SubAgentStatus.RUNNING,
                turn_id=parser.turn_id,
                label=label,
                action=name,
                model=model,
                prompt_summary=prompt_summary,
                parent_tool_use_id=parent_tool_use_id,
            )
        ]

    kind: ToolActivityKind
    summary: str | None = None
    command: str | None = None
    file_paths: tuple[str, ...] = ()

    if name == "Bash":
        kind = ToolActivityKind.COMMAND
        command = opt_str(tool_input.get("command"))
        summary = opt_str(tool_input.get("description")) or truncate_summary(command, 200)
    elif name in _FILE_EDIT_TOOLS:
        kind = ToolActivityKind.FILE_EDIT
        file_paths = extract_file_paths(tool_input)
        summary = opt_str(tool_input.get("description")) or (
            ", ".join(file_paths) if file_paths else name
        )
    elif name in _FILE_READ_TOOLS:
        kind = ToolActivityKind.FILE_READ
        file_paths = extract_file_paths(tool_input)
        pattern = opt_str(tool_input.get("pattern"))
        if pattern and file_paths:
            summary = f"{pattern} ({file_paths[0]})"
        elif pattern:
            summary = pattern
        elif file_paths:
            summary = ", ".join(file_paths)
        else:
            summary = name
    elif name in _WEB_TOOLS:
        kind = ToolActivityKind.WEB_SEARCH
        summary = opt_str(tool_input.get("query") or tool_input.get("url")) or name
    elif name.startswith("mcp__"):
        kind = ToolActivityKind.MCP
        file_paths = extract_file_paths(tool_input)
        summary = (
            opt_str(
                tool_input.get("description")
                or tool_input.get("caption")
                or tool_input.get("path")
                or tool_input.get("file_path")
                or tool_input.get("query")
            )
            or name
        )
    else:
        kind = ToolActivityKind.OTHER
        file_paths = extract_file_paths(tool_input)
        summary = (
            opt_str(
                tool_input.get("description")
                or tool_input.get("query")
                or tool_input.get("path")
            )
            or name
        )

    parser.active_tools[tool_id] = ToolTracker(
        activity_id=tool_id,
        kind=kind,
        name=name,
        summary=summary,
        command=command,
        file_paths=file_paths,
        parent_tool_use_id=parent_tool_use_id,
    )
    return [
        ToolActivityEvent(
            session_id=parser.session_id,
            activity_id=tool_id,
            kind=kind,
            name=name,
            status=ToolActivityStatus.STARTED,
            turn_id=parser.turn_id,
            summary=summary,
            command=command,
            file_paths=file_paths,
            parent_tool_use_id=parent_tool_use_id,
        )
    ]


def handle_todo_write(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Normalize a ``TodoWrite`` checklist payload into :class:`PlanStepEvent`."""
    raw_todos = tool_input.get("todos")
    if not isinstance(raw_todos, list):
        return []
    steps: list[PlanStep] = []
    new_map: dict[str, PlanStep] = {}
    new_order: list[str] = []
    for idx, item in enumerate(raw_todos, start=1):
        if not isinstance(item, Mapping):
            continue
        step_text = str(
            item.get("content") or item.get("subject") or item.get("activeForm") or ""
        ).strip()
        if not step_text:
            continue
        step_id = opt_str(item.get("id")) or str(idx)
        status = parse_plan_step_status(item.get("status"))
        active_form = opt_str(item.get("activeForm"))
        detail = active_form if active_form and active_form != step_text else None
        plan_step = PlanStep(
            step=step_text,
            status=status,
            step_id=step_id,
            detail=detail,
        )
        steps.append(plan_step)
        new_map[step_id] = plan_step
        new_order.append(step_id)
    parser.task_steps = new_map
    parser.task_step_order = new_order
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=tuple(steps),
            turn_id=parser.turn_id,
        )
    ]


def handle_task_create(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Incrementally append a ``TaskCreate`` entry to the parser's checklist."""
    task_id = opt_str(tool_input.get("taskId") or tool_input.get("id"))
    if task_id is None:
        parser.next_synthetic_task_id += 1
        task_id = str(parser.next_synthetic_task_id)
    subject = str(
        tool_input.get("subject")
        or tool_input.get("content")
        or tool_input.get("description")
        or ""
    ).strip()
    step_text = subject or f"Task {task_id}"
    detail = opt_str(tool_input.get("activeForm") or tool_input.get("description"))
    if detail == step_text:
        detail = None
    status = parse_plan_step_status(tool_input.get("status"))
    parser.task_steps[task_id] = PlanStep(
        step=step_text,
        status=status,
        step_id=task_id,
        detail=detail,
    )
    if task_id not in parser.task_step_order:
        parser.task_step_order.append(task_id)
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=parser.current_plan_steps(),
            turn_id=parser.turn_id,
        )
    ]


def handle_task_update(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Incrementally update or delete a ``TaskUpdate`` checklist entry."""
    task_id = opt_str(tool_input.get("taskId") or tool_input.get("id"))
    if task_id is None:
        return []
    raw_status = opt_str(tool_input.get("status"))
    if raw_status and raw_status.lower() == "deleted":
        parser.task_steps.pop(task_id, None)
        if task_id in parser.task_step_order:
            parser.task_step_order.remove(task_id)
        return [
            PlanStepEvent(
                session_id=parser.session_id,
                steps=parser.current_plan_steps(),
                turn_id=parser.turn_id,
            )
        ]

    existing = parser.task_steps.get(task_id)
    step_text = opt_str(tool_input.get("subject") or tool_input.get("content")) or (
        existing.step if existing is not None else f"Task {task_id}"
    )
    status = (
        parse_plan_step_status(raw_status)
        if raw_status is not None
        else (existing.status if existing is not None else PlanStepStatus.PENDING)
    )
    detail = opt_str(tool_input.get("activeForm") or tool_input.get("description"))
    if detail is None and existing is not None:
        detail = existing.detail
    if detail == step_text:
        detail = None

    parser.task_steps[task_id] = PlanStep(
        step=step_text,
        status=status,
        step_id=task_id,
        detail=detail,
    )
    if task_id not in parser.task_step_order:
        parser.task_step_order.append(task_id)
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=parser.current_plan_steps(),
            turn_id=parser.turn_id,
        )
    ]


def handle_user_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle ``user`` ``tool_result`` blocks completing tools and sub-agents."""
    message = event.get("message")
    if not isinstance(message, Mapping):
        return []
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return []
    parent_tool_use_id = opt_str(event.get("parent_tool_use_id"))
    emitted: list[AgentEvent] = []

    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if str(block.get("type") or "").strip().lower() != "tool_result":
            continue
        tool_use_id = opt_str(block.get("tool_use_id"))
        if tool_use_id is None:
            continue
        is_error = bool(block.get("is_error", False))
        summary = truncate_summary(extract_tool_result_text(block.get("content")), 400)

        subagent = parser.active_subagents.get(tool_use_id)
        if subagent is not None:
            emitted.append(
                SubAgentEvent(
                    session_id=parser.session_id,
                    agent_id=tool_use_id,
                    status=SubAgentStatus.FAILED if is_error else SubAgentStatus.COMPLETED,
                    turn_id=parser.turn_id,
                    label=subagent.label,
                    action=subagent.action,
                    model=subagent.model,
                    prompt_summary=subagent.prompt_summary,
                    text_delta=summary,
                    parent_tool_use_id=subagent.parent_tool_use_id or parent_tool_use_id,
                    error=(summary or "Sub-agent failed") if is_error else None,
                )
            )
            continue

        tool = parser.active_tools.get(tool_use_id)
        if tool is not None:
            exit_code = opt_int(block.get("exit_code") or block.get("exitCode"))
            emitted.append(
                ToolActivityEvent(
                    session_id=parser.session_id,
                    activity_id=tool_use_id,
                    kind=tool.kind,
                    name=tool.name,
                    status=(
                        ToolActivityStatus.FAILED
                        if is_error
                        else ToolActivityStatus.COMPLETED
                    ),
                    turn_id=parser.turn_id,
                    summary=tool.summary,
                    command=tool.command,
                    file_paths=tool.file_paths,
                    exit_code=exit_code,
                    parent_tool_use_id=tool.parent_tool_use_id or parent_tool_use_id,
                    detail=summary,
                )
            )

    return emitted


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
