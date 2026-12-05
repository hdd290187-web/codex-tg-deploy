"""Stateful stream-json parser and event normalizers for Claude Code 2.1.332+.

Translates NDJSON ``system``, ``stream_event``, ``assistant``, ``user``
(``tool_result``), and ``result`` records into unified :data:`AgentEvent`
instances while tracking sub-agents, plan checklists, and token usage.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ._claude_blocks import (
    handle_content_block_start,
    handle_task_create,
    handle_task_update,
    handle_todo_write,
    handle_tool_use_block,
    handle_user_event,
)
from ._claude_helpers import (
    _CHECKLIST_TOOLS,
    _COMPACT_SYSTEM_SUBTYPES,
    _FILE_EDIT_TOOLS,
    _FILE_READ_TOOLS,
    _WEB_TOOLS,
    SubAgentTracker,
    ToolTracker,
    classify_claude_tool_kind,
    extract_context_window,
    extract_file_paths,
    extract_tool_result_text,
    handle_result_event,
    handle_system_event,
    int_field,
    opt_float,
    opt_int,
    opt_str,
    parse_claude_usage,
    parse_plan_step_status,
    truncate_summary,
)
from .protocol import (
    AgentEvent,
    PlanStep,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    UsageEvent,
)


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

    if inner_type == "content_block_start":
        return handle_content_block_start(
            parser, inner, parent_tool_use_id=parent_tool_use_id
        )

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


__all__ = [
    "_CHECKLIST_TOOLS",
    "_COMPACT_SYSTEM_SUBTYPES",
    "_FILE_EDIT_TOOLS",
    "_FILE_READ_TOOLS",
    "_WEB_TOOLS",
    "ClaudeStreamParser",
    "SubAgentTracker",
    "ToolTracker",
    "classify_claude_tool_kind",
    "extract_context_window",
    "extract_file_paths",
    "extract_tool_result_text",
    "handle_assistant_event",
    "handle_content_block_start",
    "handle_result_event",
    "handle_stream_event",
    "handle_system_event",
    "handle_task_create",
    "handle_task_update",
    "handle_todo_write",
    "handle_tool_use_block",
    "handle_user_event",
    "int_field",
    "opt_float",
    "opt_int",
    "opt_str",
    "parse_claude_usage",
    "parse_plan_step_status",
    "truncate_summary",
]
