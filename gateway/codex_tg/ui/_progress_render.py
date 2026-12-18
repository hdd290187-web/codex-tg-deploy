"""Pure rendering and tracking data models for :class:`ProgressBoard`."""
from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..engine.protocol import (
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepStatus,
    SubAgentEvent,
    SubAgentStatus,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnStatus,
)
from ..i18n import t
from ._stream_buffer import (
    append_sanitized_tail,
    append_stream_text,
    format_thinking_preview,
    is_duplicate_thinking_tail,
)
from .formatters import (
    Sanitizer,
    format_goal_summary,
    format_short_id,
    format_token_usage,
    truncate_line,
)

BoardPhase = Literal["status", "thinking", "generating"]

_PLAN_ICONS: dict[PlanStepStatus, str] = {
    PlanStepStatus.COMPLETED: "✅",
    PlanStepStatus.IN_PROGRESS: "🔄",
    PlanStepStatus.PENDING: "⏳",
    PlanStepStatus.BLOCKED: "⛔",
}

_SUBAGENT_ACTIVE_STATUSES: frozenset[SubAgentStatus] = frozenset(
    {SubAgentStatus.PENDING, SubAgentStatus.RUNNING}
)

_ACTIVE_TOOL_STATUSES: frozenset[ToolActivityStatus] = frozenset(
    {ToolActivityStatus.STARTED, ToolActivityStatus.IN_PROGRESS}
)
CRITICAL_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {GoalStatus.BLOCKED, GoalStatus.USAGE_LIMITED, GoalStatus.BUDGET_LIMITED}
)
ACTIVE_TOOL_STATUSES = _ACTIVE_TOOL_STATUSES

_SUBAGENT_ICONS: dict[SubAgentStatus, str] = {
    SubAgentStatus.PENDING: "⏳",
    SubAgentStatus.RUNNING: "🔄",
    SubAgentStatus.COMPLETED: "✅",
    SubAgentStatus.FAILED: "❌",
    SubAgentStatus.INTERRUPTED: "⏹️",
    SubAgentStatus.SHUTDOWN: "⏹️",
}

_ACTIVITY_STATUS_ICONS: dict[ToolActivityStatus, str] = {
    ToolActivityStatus.STARTED: "🔄",
    ToolActivityStatus.IN_PROGRESS: "🔄",
    ToolActivityStatus.COMPLETED: "✅",
    ToolActivityStatus.FAILED: "❌",
    ToolActivityStatus.INTERRUPTED: "⏹️",
}

_CARD_MAX_CHARS = 3800
_DETAIL_MAX_CHARS = 3800


def accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == kwarg_name
        for p in sig.parameters.values()
    )


def _clean(value: str, sanitizer: Sanitizer | None) -> str:
    return sanitizer.sanitize(value) if sanitizer is not None else value


@dataclass(slots=True)
class SubAgentTrack:
    """Aggregated runtime view of a single Codex or Claude sub-agent."""

    agent_id: str
    status: SubAgentStatus = SubAgentStatus.RUNNING
    label: str | None = None
    prompt_summary: str | None = None
    action: str | None = None
    model: str | None = None
    effort: str | None = None
    forwarded_chunks: list[str] = field(default_factory=list)
    error: str | None = None
    parent_tool_use_id: str | None = None
    updated_at: float = 0.0
    in_pem_block: bool = False
    _pem_line_buf: str = ""

    def append_text(self, delta: str, sanitizer: Sanitizer | None = None) -> None:
        if not delta:
            return
        current = "".join(self.forwarded_chunks)
        updated, self.in_pem_block, self._pem_line_buf = append_stream_text(
            current,
            delta,
            sanitizer=sanitizer,
            in_pem_block=self.in_pem_block,
            pem_line_buf=self._pem_line_buf,
        )
        self.forwarded_chunks = [updated] if updated else []

    def text_preview(self, max_len: int = 80, sanitizer: Sanitizer | None = None) -> str:
        if not self.forwarded_chunks:
            return ""
        raw = "".join(self.forwarded_chunks)
        return truncate_line(_clean(raw, sanitizer), max_len)


@dataclass(slots=True)
class ActivityTrack:
    """Concrete tool, command, file edit/read, MCP, or search activity item."""

    activity_id: str
    kind: ToolActivityKind
    name: str
    status: ToolActivityStatus
    summary: str | None = None
    command: str | None = None
    file_paths: tuple[str, ...] = ()
    exit_code: int | None = None
    detail: str | None = None
    parent_tool_use_id: str | None = None


def resolve_subagent_track(
    subagents: dict[str, SubAgentTrack],
    parent_to_agent: dict[str, str],
    parent_tool_use_id: str | None,
) -> SubAgentTrack | None:
    if not parent_tool_use_id:
        return None
    direct = subagents.get(parent_tool_use_id)
    if direct is not None:
        return direct
    mapped_id = parent_to_agent.get(parent_tool_use_id)
    return subagents.get(mapped_id) if mapped_id is not None else None


def update_subagent_track(
    subagents: dict[str, SubAgentTrack],
    parent_to_agent: dict[str, str],
    event: SubAgentEvent,
    *,
    now: float,
    sanitizer: Sanitizer | None = None,
) -> SubAgentTrack:
    track = subagents.get(event.agent_id)
    if track is None:
        track = SubAgentTrack(agent_id=event.agent_id)
        subagents[event.agent_id] = track
    track.status = event.status
    if event.label:
        track.label = event.label
    if event.prompt_summary:
        track.prompt_summary = event.prompt_summary
    if event.action:
        track.action = event.action
    if event.model:
        track.model = event.model
    if event.effort:
        track.effort = event.effort
    if event.text_delta:
        track.append_text(event.text_delta, sanitizer=sanitizer)
    if event.error:
        track.error = event.error
    if event.parent_tool_use_id:
        track.parent_tool_use_id = event.parent_tool_use_id
        parent_to_agent[event.parent_tool_use_id] = event.agent_id
    track.updated_at = now
    return track


def update_activity_track(
    activities: dict[str, ActivityTrack],
    event: ToolActivityEvent,
) -> ActivityTrack:
    item = activities.get(event.activity_id)
    if item is None:
        item = ActivityTrack(
            activity_id=event.activity_id,
            kind=event.kind,
            name=event.name,
            status=event.status,
        )
        activities[event.activity_id] = item
        while len(activities) > 80:
            activities.pop(next(iter(activities)), None)
    item.kind = event.kind
    item.name = event.name
    item.status = event.status
    if event.summary:
        item.summary = event.summary
    if event.command:
        item.command = event.command
    if event.file_paths:
        item.file_paths = tuple(event.file_paths)
    if event.exit_code is not None:
        item.exit_code = event.exit_code
    if event.detail:
        item.detail = event.detail
    if event.parent_tool_use_id:
        item.parent_tool_use_id = event.parent_tool_use_id
    return item


def format_activity_description(
    item: ActivityTrack,
    *,
    max_len: int = 110,
    sanitizer: Sanitizer | None = None,
) -> str:
    """Format a concrete tool/command/file description (sanitizing BEFORE truncation)."""
    if item.kind == ToolActivityKind.COMMAND:
        cmd = truncate_line(_clean(item.command or item.summary or item.name, sanitizer), max_len)
        suffix = f" (exit {item.exit_code})" if item.exit_code is not None else ""
        return t("activity.command", command=cmd, exit_note=suffix)
    if item.kind == ToolActivityKind.FILE_EDIT:
        if item.file_paths:
            shown = ", ".join(_clean(p, sanitizer) for p in item.file_paths[:3])
            extra = t("activity.file_count", count=len(item.file_paths)) if len(item.file_paths) > 3 else ""
            return t("activity.edits", files=truncate_line(shown, max_len), extra=extra)
        return t("activity.edit", file=truncate_line(_clean(item.summary or item.name, sanitizer), max_len))
    if item.kind == ToolActivityKind.FILE_READ:
        if item.file_paths:
            shown = ", ".join(_clean(p, sanitizer) for p in item.file_paths[:3])
            extra = t("activity.file_count", count=len(item.file_paths)) if len(item.file_paths) > 3 else ""
            return t("activity.reads", files=truncate_line(shown, max_len), extra=extra)
        return t("activity.read", file=truncate_line(_clean(item.summary or item.name, sanitizer), max_len))
    if item.kind == ToolActivityKind.MCP:
        name = _clean(item.name, sanitizer)
        desc = truncate_line(_clean(item.summary or item.detail or "", sanitizer), max_len)
        return t("activity.mcp", name=name, description=desc) if desc else f"MCP {name}"
    if item.kind == ToolActivityKind.WEB_SEARCH:
        query = truncate_line(_clean(item.summary or item.detail or item.name, sanitizer), max_len)
        return t("activity.search", query=query)
    if item.kind == ToolActivityKind.SUBAGENT:
        desc = truncate_line(_clean(item.summary or item.name, sanitizer), max_len)
        return t("activity.agent", name=desc)

    name = _clean(item.name, sanitizer)
    extra_parts: list[str] = []
    if item.command:
        extra_parts.append(_clean(item.command, sanitizer))
    elif item.file_paths:
        extra_parts.append(", ".join(_clean(p, sanitizer) for p in item.file_paths[:3]))
    elif item.summary:
        extra_parts.append(_clean(item.summary, sanitizer))
    elif item.detail:
        extra_parts.append(_clean(item.detail, sanitizer))
    if extra_parts:
        return t("common.pair", name=name, value=truncate_line(" ".join(extra_parts), max_len))
    return name


def format_activity_line(
    item: ActivityTrack,
    *,
    max_len: int = 110,
    sanitizer: Sanitizer | None = None,
) -> str:
    icon = _ACTIVITY_STATUS_ICONS.get(item.status, "•")
    return f"{icon} {format_activity_description(item, max_len=max_len, sanitizer=sanitizer)}"


def format_subagent_line(
    agent: SubAgentTrack,
    *,
    sanitizer: Sanitizer | None = None,
    detail_mode: bool = False,
) -> str:
    icon = _SUBAGENT_ICONS.get(agent.status, "•")
    title = _clean(agent.label or t("activity.agent", name=format_short_id(agent.agent_id)), sanitizer)
    parts: list[str] = [f"{icon} {truncate_line(title, 48)}"]
    if agent.prompt_summary:
        parts.append(
            t(
                "activity.assignment",
                assignment=truncate_line(_clean(agent.prompt_summary, sanitizer), 80 if detail_mode else 48),
            )
        )
    if agent.action:
        parts.append(
            t("activity.action", action=truncate_line(_clean(agent.action, sanitizer), 90 if detail_mode else 56))
        )
    preview = agent.text_preview(140 if detail_mode else 64, sanitizer=sanitizer)
    if preview:
        parts.append(t("activity.progress", preview=preview))
    if agent.error:
        parts.append(t("common.error", detail=truncate_line(_clean(agent.error, sanitizer), 80)))
    return " · ".join(parts)


def render_card_text(
    *,
    display_number: int,
    engine_name: str,
    finished: bool,
    final_status: str,
    elapsed: str,
    model: str,
    effort: str,
    cwd: str,
    workspace_label: str,
    goal_state: GoalStateEvent | None,
    steps: Sequence[PlanStep],
    plan_explanation: str | None,
    subagents: Sequence[SubAgentTrack],
    activities: Sequence[ActivityTrack],
    status_line: str,
    phase: BoardPhase,
    latest_thinking: str,
    generated_chars: int,
    compact_note: str | None,
    errors: Sequence[str],
    usage: TokenUsage | None,
    sanitizer: Sanitizer,
) -> str:
    if not finished:
        header_icon, state_label = "🚀", t("progress.running")
    elif final_status == TurnStatus.COMPLETED.value:
        header_icon, state_label = "✅", t("progress.completed")
    elif final_status == TurnStatus.INTERRUPTED.value:
        header_icon, state_label = "⏹️", t("progress.interrupted")
    else:
        header_icon, state_label = "❌", t("progress.failed")

    lines: list[str] = [
        t(
            "progress.header",
            icon=header_icon,
            number=display_number,
            engine=engine_name,
            state=state_label,
            elapsed=elapsed,
        )
    ]
    meta_parts: list[str] = []
    if model:
        meta_parts.append(t("progress.model", model=model))
    if effort:
        meta_parts.append(t("progress.effort", effort=effort))
    if cwd:
        meta_parts.append(t("progress.cwd", cwd=truncate_line(sanitizer.sanitize(cwd), 52)))
    elif workspace_label:
        meta_parts.append(workspace_label)
    if meta_parts:
        lines.append(" · ".join(meta_parts))

    if goal_state is not None:
        lines.extend(["", format_goal_summary(goal_state, sanitizer=sanitizer)])

    if steps:
        done = sum(1 for s in steps if s.status == PlanStepStatus.COMPLETED)
        lines.extend(["", t("progress.steps", done=done, total=len(steps))])
        if plan_explanation:
            lines.append(truncate_line(sanitizer.sanitize(plan_explanation), 100))
        for step in steps[:10]:
            lines.append(
                f"{_PLAN_ICONS.get(step.status, '⏳')} "
                f"{truncate_line(sanitizer.sanitize(step.step), 96)}"
            )
        if len(steps) > 10:
            lines.append(t("progress.more_steps", count=len(steps) - 10))

    has_active_subagent = False
    if subagents:
        active = [a for a in subagents if a.status in _SUBAGENT_ACTIVE_STATUSES]
        ended = [a for a in subagents if a.status not in _SUBAGENT_ACTIVE_STATUSES]
        has_active_subagent = bool(active)
        lines.extend(["", t("progress.agents", active=len(active), finished=len(ended))])
        for agent in active[:4]:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer))
        if len(active) > 4:
            lines.append(t("progress.more_agents", count=len(active) - 4))
        for agent in ended[-3:]:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer))

    has_active_tool = any(act.status in _ACTIVE_TOOL_STATUSES for act in activities)
    if activities:
        lines.extend(["", t("progress.recent")])
        for act in activities[-5:]:
            lines.append(format_activity_line(act, max_len=100, sanitizer=sanitizer))

    if not finished:
        if not has_active_tool and not has_active_subagent:
            if phase == "thinking":
                preview = format_thinking_preview(latest_thinking, sanitizer=sanitizer, max_len=80)
                if preview:
                    lines.extend(["", t("progress.thought", preview=preview)])
                else:
                    lines.extend(["", t("progress.thinking")])
            elif phase == "generating":
                if generated_chars > 0:
                    lines.extend(["", t("progress.writing_count", count=generated_chars)])
                else:
                    lines.extend(["", t("progress.writing")])
            elif not activities and status_line:
                lines.extend(["", f"→ {truncate_line(sanitizer.sanitize(status_line), 120)}"])
    elif not activities and status_line:
        lines.extend(["", f"→ {truncate_line(sanitizer.sanitize(status_line), 120)}"])

    if compact_note:
        lines.extend(["", f"🗜️ {truncate_line(sanitizer.sanitize(compact_note), 120)}"])
    if errors:
        lines.extend(["", t("progress.error", error=truncate_line(sanitizer.sanitize(errors[-1]), 140))])
    if usage is not None:
        lines.extend(["", t("progress.context", usage=format_token_usage(usage))])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _CARD_MAX_CHARS:
        suffix = t("progress.more")
        sanitized = sanitized[: _CARD_MAX_CHARS - len(suffix)].rstrip() + suffix
    return sanitized


def render_detail_text(
    *,
    display_number: int,
    engine_name: str,
    elapsed: str,
    cwd: str,
    model: str,
    effort: str,
    goal_state: GoalStateEvent | None,
    steps: Sequence[PlanStep],
    subagents: Sequence[SubAgentTrack],
    activities: Sequence[ActivityTrack],
    errors: Sequence[str],
    usage: TokenUsage | None,
    sanitizer: Sanitizer,
) -> str:
    lines: list[str] = [t("progress.detail", number=display_number, engine=engine_name, elapsed=elapsed)]
    if cwd:
        lines.append(t("common.cwd", cwd=sanitizer.sanitize(cwd)))
    if model or effort:
        lines.append(t("progress.config", model=model or t("common.default"), effort=effort or t("common.default")))
    if goal_state is not None:
        lines.extend(["", format_goal_summary(goal_state, sanitizer=sanitizer)])
    if steps:
        lines.extend(["", t("progress.all_steps", count=len(steps))])
        for idx, step in enumerate(steps, start=1):
            icon = _PLAN_ICONS.get(step.status, "⏳")
            suffix = (
                f" — {truncate_line(sanitizer.sanitize(step.detail), 80)}"
                if step.detail
                else ""
            )
            lines.append(
                f"{idx}. {icon} {truncate_line(sanitizer.sanitize(step.step), 120)}{suffix}"
            )
    if subagents:
        lines.extend(["", t("progress.agent_history", count=len(subagents))])
        for agent in subagents:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer, detail_mode=True))
    if activities:
        recent_all = activities[-25:]
        lines.extend(["", t("progress.activity", count=len(recent_all))])
        for act in recent_all:
            lines.append(format_activity_line(act, max_len=140, sanitizer=sanitizer))
    if errors:
        lines.extend(["", t("progress.errors")])
        for err in errors[-5:]:
            lines.append(f"• {truncate_line(sanitizer.sanitize(err), 180)}")
    lines.extend(["", t("progress.usage", usage=format_token_usage(usage))])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _DETAIL_MAX_CHARS:
        suffix = t("progress.truncated")
        sanitized = sanitized[: _DETAIL_MAX_CHARS - len(suffix)].rstrip() + suffix
    return sanitized


__all__ = [
    "ACTIVE_TOOL_STATUSES",
    "CRITICAL_GOAL_STATUSES",
    "ActivityTrack",
    "BoardPhase",
    "SubAgentTrack",
    "accepts_kwarg",
    "append_sanitized_tail",
    "append_stream_text",
    "format_activity_description",
    "format_activity_line",
    "format_subagent_line",
    "format_thinking_preview",
    "is_duplicate_thinking_tail",
    "render_card_text",
    "render_detail_text",
    "resolve_subagent_track",
    "update_activity_track",
    "update_subagent_track",
]
