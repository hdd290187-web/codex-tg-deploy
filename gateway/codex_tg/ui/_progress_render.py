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
        return f"命令 `{cmd}`{suffix}"
    if item.kind == ToolActivityKind.FILE_EDIT:
        if item.file_paths:
            shown = ", ".join(_clean(p, sanitizer) for p in item.file_paths[:3])
            extra = f" 等 {len(item.file_paths)} 个文件" if len(item.file_paths) > 3 else ""
            return f"修改文件 {truncate_line(shown, max_len)}{extra}"
        return f"修改文件 {truncate_line(_clean(item.summary or item.name, sanitizer), max_len)}"
    if item.kind == ToolActivityKind.FILE_READ:
        if item.file_paths:
            shown = ", ".join(_clean(p, sanitizer) for p in item.file_paths[:3])
            extra = f" 等 {len(item.file_paths)} 个文件" if len(item.file_paths) > 3 else ""
            return f"读取文件 {truncate_line(shown, max_len)}{extra}"
        return f"读取文件 {truncate_line(_clean(item.summary or item.name, sanitizer), max_len)}"
    if item.kind == ToolActivityKind.MCP:
        name = _clean(item.name, sanitizer)
        desc = truncate_line(_clean(item.summary or item.detail or "", sanitizer), max_len)
        return f"MCP {name}：{desc}" if desc else f"MCP {name}"
    if item.kind == ToolActivityKind.WEB_SEARCH:
        query = truncate_line(_clean(item.summary or item.detail or item.name, sanitizer), max_len)
        return f"搜索 {query}"
    if item.kind == ToolActivityKind.SUBAGENT:
        desc = truncate_line(_clean(item.summary or item.name, sanitizer), max_len)
        return f"子代理 {desc}"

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
        return f"{name}：{truncate_line(' '.join(extra_parts), max_len)}"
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
    title = _clean(agent.label or f"子代理 {format_short_id(agent.agent_id)}", sanitizer)
    parts: list[str] = [f"{icon} {truncate_line(title, 48)}"]
    if agent.prompt_summary:
        parts.append(
            f"分工：{truncate_line(_clean(agent.prompt_summary, sanitizer), 80 if detail_mode else 48)}"
        )
    if agent.action:
        parts.append(
            f"动作：{truncate_line(_clean(agent.action, sanitizer), 90 if detail_mode else 56)}"
        )
    preview = agent.text_preview(140 if detail_mode else 64, sanitizer=sanitizer)
    if preview:
        parts.append(f"进展：{preview}")
    if agent.error:
        parts.append(f"异常：{truncate_line(_clean(agent.error, sanitizer), 80)}")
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
        header_icon, state_label = "🚀", "执行中"
    elif final_status == TurnStatus.COMPLETED.value:
        header_icon, state_label = "✅", "已完成"
    elif final_status == TurnStatus.INTERRUPTED.value:
        header_icon, state_label = "⏹️", "已中断"
    else:
        header_icon, state_label = "❌", "执行失败"

    lines: list[str] = [
        f"{header_icon} 任务 #{display_number} · {engine_name} · {state_label}（{elapsed}）"
    ]
    meta_parts: list[str] = []
    if model:
        meta_parts.append(f"模型 {model}")
    if effort:
        meta_parts.append(f"思考 {effort}")
    if cwd:
        meta_parts.append(f"目录 {truncate_line(sanitizer.sanitize(cwd), 52)}")
    elif workspace_label:
        meta_parts.append(workspace_label)
    if meta_parts:
        lines.append(" · ".join(meta_parts))

    if goal_state is not None:
        lines.extend(["", format_goal_summary(goal_state, sanitizer=sanitizer)])

    if steps:
        done = sum(1 for s in steps if s.status == PlanStepStatus.COMPLETED)
        lines.extend(["", f"📋 步骤清单（{done}/{len(steps)}）"])
        if plan_explanation:
            lines.append(truncate_line(sanitizer.sanitize(plan_explanation), 100))
        for step in steps[:10]:
            lines.append(
                f"{_PLAN_ICONS.get(step.status, '⏳')} "
                f"{truncate_line(sanitizer.sanitize(step.step), 96)}"
            )
        if len(steps) > 10:
            lines.append(f"… 其余 {len(steps) - 10} 步（点击「查看详情」）")

    has_active_subagent = False
    if subagents:
        active = [a for a in subagents if a.status in _SUBAGENT_ACTIVE_STATUSES]
        ended = [a for a in subagents if a.status not in _SUBAGENT_ACTIVE_STATUSES]
        has_active_subagent = bool(active)
        lines.extend(["", f"🤖 子代理看板（活跃 {len(active)} · 已结束 {len(ended)}）"])
        for agent in active[:4]:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer))
        if len(active) > 4:
            lines.append(f"… 另有 {len(active) - 4} 个活跃子代理")
        for agent in ended[-3:]:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer))

    has_active_tool = any(act.status in _ACTIVE_TOOL_STATUSES for act in activities)
    if activities:
        lines.extend(["", "🛠️ 最近执行"])
        for act in activities[-5:]:
            lines.append(format_activity_line(act, max_len=100, sanitizer=sanitizer))

    if not finished:
        if not has_active_tool and not has_active_subagent:
            if phase == "thinking":
                preview = format_thinking_preview(latest_thinking, sanitizer=sanitizer, max_len=80)
                if preview:
                    lines.extend(["", f"→ 💭 思考中：{preview}"])
                else:
                    lines.extend(["", "→ 💭 深度思考中…"])
            elif phase == "generating":
                if generated_chars > 0:
                    lines.extend(["", f"→ ✍️ 生成回复中…（约 {generated_chars} 字）"])
                else:
                    lines.extend(["", "→ ✍️ 生成回复中…"])
            elif not activities and status_line:
                lines.extend(["", f"→ {truncate_line(sanitizer.sanitize(status_line), 120)}"])
    elif not activities and status_line:
        lines.extend(["", f"→ {truncate_line(sanitizer.sanitize(status_line), 120)}"])

    if compact_note:
        lines.extend(["", f"🗜️ {truncate_line(sanitizer.sanitize(compact_note), 120)}"])
    if errors:
        lines.extend(["", f"⚠️ 最近异常：{truncate_line(sanitizer.sanitize(errors[-1]), 140)}"])
    if usage is not None:
        lines.extend(["", f"📊 上下文：{format_token_usage(usage)}"])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _CARD_MAX_CHARS:
        sanitized = sanitized[: _CARD_MAX_CHARS - 20].rstrip() + "\n…（更多见「查看详情」）"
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
    lines: list[str] = [f"🔎 任务 #{display_number} 执行详情 · {engine_name}（{elapsed}）"]
    if cwd:
        lines.append(f"目录：{sanitizer.sanitize(cwd)}")
    if model or effort:
        lines.append(f"配置：模型 {model or '默认'} · 思考 {effort or '默认'}")
    if goal_state is not None:
        lines.extend(["", format_goal_summary(goal_state, sanitizer=sanitizer)])
    if steps:
        lines.extend(["", f"📋 完整步骤（{len(steps)} 项）"])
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
        lines.extend(["", f"🤖 子代理记录（共 {len(subagents)} 个）"])
        for agent in subagents:
            lines.append(format_subagent_line(agent, sanitizer=sanitizer, detail_mode=True))
    if activities:
        recent_all = activities[-25:]
        lines.extend(["", f"🛠️ 执行明细（最近 {len(recent_all)} 条）"])
        for act in recent_all:
            lines.append(format_activity_line(act, max_len=140, sanitizer=sanitizer))
    if errors:
        lines.extend(["", "⚠️ 异常记录"])
        for err in errors[-5:]:
            lines.append(f"• {truncate_line(sanitizer.sanitize(err), 180)}")
    lines.extend(["", f"📊 上下文用量：{format_token_usage(usage)}"])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _DETAIL_MAX_CHARS:
        sanitized = sanitized[: _DETAIL_MAX_CHARS - 16].rstrip() + "\n…（内容已截断）"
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
