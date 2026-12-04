"""Dynamic in-place Telegram commander progress card with throttling and 429 backoff."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..engine.protocol import (
    AgentEvent,
    CompactEvent,
    ErrorEvent,
    ErrorSeverity,
    GoalStateEvent,
    GoalStatus,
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
    TurnCompletedEvent,
    TurnStatus,
    UsageEvent,
)
from ..telegram import TelegramError, TelegramRateLimitError
from .formatters import (
    Sanitizer,
    format_duration,
    format_goal_summary,
    format_short_id,
    format_token_usage,
    humanize_error,
    truncate_line,
)

logger = logging.getLogger(__name__)

_PLAN_ICONS: dict[PlanStepStatus, str] = {
    PlanStepStatus.COMPLETED: "✅",
    PlanStepStatus.IN_PROGRESS: "🔄",
    PlanStepStatus.PENDING: "⏳",
    PlanStepStatus.BLOCKED: "⛔",
}

_SUBAGENT_ACTIVE_STATUSES: frozenset[SubAgentStatus] = frozenset(
    {SubAgentStatus.PENDING, SubAgentStatus.RUNNING}
)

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

_CRITICAL_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {GoalStatus.BLOCKED, GoalStatus.USAGE_LIMITED, GoalStatus.BUDGET_LIMITED}
)

_CARD_MAX_CHARS = 3800
_DETAIL_MAX_CHARS = 3800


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

    def append_text(self, delta: str) -> None:
        if not delta:
            return
        self.forwarded_chunks.append(delta)
        combined = "".join(self.forwarded_chunks)
        if len(combined) > 1200:
            self.forwarded_chunks = [combined[-1200:]]

    def text_preview(self, max_len: int = 80) -> str:
        if not self.forwarded_chunks:
            return ""
        return truncate_line("".join(self.forwarded_chunks), max_len)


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


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False


def _format_activity_description(item: ActivityTrack, *, max_len: int = 110) -> str:
    """Format a concrete tool/command/file description without vague placeholders."""
    if item.kind == ToolActivityKind.COMMAND:
        cmd = truncate_line(item.command or item.summary or item.name, max_len)
        suffix = f" (exit {item.exit_code})" if item.exit_code is not None else ""
        return f"命令 `{cmd}`{suffix}"
    if item.kind == ToolActivityKind.FILE_EDIT:
        if item.file_paths:
            shown = ", ".join(item.file_paths[:3])
            extra = f" 等 {len(item.file_paths)} 个文件" if len(item.file_paths) > 3 else ""
            return f"修改文件 {truncate_line(shown, max_len)}{extra}"
        return f"修改文件 {truncate_line(item.summary or item.name, max_len)}"
    if item.kind == ToolActivityKind.FILE_READ:
        if item.file_paths:
            shown = ", ".join(item.file_paths[:3])
            extra = f" 等 {len(item.file_paths)} 个文件" if len(item.file_paths) > 3 else ""
            return f"读取文件 {truncate_line(shown, max_len)}{extra}"
        return f"读取文件 {truncate_line(item.summary or item.name, max_len)}"
    if item.kind == ToolActivityKind.MCP:
        desc = truncate_line(item.summary or item.detail or "", max_len)
        return f"MCP {item.name}：{desc}" if desc else f"MCP {item.name}"
    if item.kind == ToolActivityKind.WEB_SEARCH:
        query = truncate_line(item.summary or item.detail or item.name, max_len)
        return f"搜索 {query}"
    if item.kind == ToolActivityKind.SUBAGENT:
        desc = truncate_line(item.summary or item.name, max_len)
        return f"子代理 {desc}"

    extra_parts: list[str] = []
    if item.command:
        extra_parts.append(item.command)
    elif item.file_paths:
        extra_parts.append(", ".join(item.file_paths[:3]))
    elif item.summary:
        extra_parts.append(item.summary)
    elif item.detail:
        extra_parts.append(item.detail)
    if extra_parts:
        return f"{item.name}：{truncate_line(' '.join(extra_parts), max_len)}"
    return item.name


def _format_activity_line(item: ActivityTrack, *, max_len: int = 110) -> str:
    icon = _ACTIVITY_STATUS_ICONS.get(item.status, "•")
    return f"{icon} {_format_activity_description(item, max_len=max_len)}"


def _format_subagent_line(agent: SubAgentTrack, *, detail_mode: bool = False) -> str:
    icon = _SUBAGENT_ICONS.get(agent.status, "•")
    title = agent.label or f"子代理 {format_short_id(agent.agent_id)}"
    parts: list[str] = [f"{icon} {truncate_line(title, 48)}"]
    if agent.prompt_summary:
        parts.append(f"分工：{truncate_line(agent.prompt_summary, 80 if detail_mode else 48)}")
    if agent.action:
        parts.append(f"动作：{truncate_line(agent.action, 90 if detail_mode else 56)}")
    preview = agent.text_preview(140 if detail_mode else 64)
    if preview:
        parts.append(f"进展：{preview}")
    if agent.error:
        parts.append(f"异常：{truncate_line(agent.error, 80)}")
    return " · ".join(parts)


def _render_card_text(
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
        meta_parts.append(f"目录 {truncate_line(cwd, 52)}")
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
            lines.append(truncate_line(plan_explanation, 100))
        for step in steps[:10]:
            lines.append(f"{_PLAN_ICONS.get(step.status, '⏳')} {truncate_line(step.step, 96)}")
        if len(steps) > 10:
            lines.append(f"… 其余 {len(steps) - 10} 步（点击「查看详情」）")

    if subagents:
        active = [a for a in subagents if a.status in _SUBAGENT_ACTIVE_STATUSES]
        ended = [a for a in subagents if a.status not in _SUBAGENT_ACTIVE_STATUSES]
        lines.extend(["", f"🤖 子代理看板（活跃 {len(active)} · 已结束 {len(ended)}）"])
        for agent in active[:4]:
            lines.append(_format_subagent_line(agent))
        if len(active) > 4:
            lines.append(f"… 另有 {len(active) - 4} 个活跃子代理")
        for agent in ended[-3:]:
            lines.append(_format_subagent_line(agent))

    if activities:
        lines.extend(["", "🛠️ 最近执行"])
        for act in activities[-5:]:
            lines.append(_format_activity_line(act, max_len=100))
    elif status_line:
        lines.extend(["", f"→ {truncate_line(status_line, 120)}"])

    if compact_note:
        lines.extend(["", f"🗜️ {truncate_line(compact_note, 120)}"])
    if errors:
        lines.extend(["", f"⚠️ 最近异常：{truncate_line(errors[-1], 140)}"])
    if usage is not None:
        lines.extend(["", f"📊 上下文：{format_token_usage(usage)}"])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _CARD_MAX_CHARS:
        sanitized = sanitized[: _CARD_MAX_CHARS - 20].rstrip() + "\n…（更多见「查看详情」）"
    return sanitized


def _render_detail_text(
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
        lines.append(f"目录：{cwd}")
    if model or effort:
        lines.append(f"配置：模型 {model or '默认'} · 思考 {effort or '默认'}")
    if goal_state is not None:
        lines.extend(["", format_goal_summary(goal_state, sanitizer=sanitizer)])
    if steps:
        lines.extend(["", f"📋 完整步骤（{len(steps)} 项）"])
        for idx, step in enumerate(steps, start=1):
            icon = _PLAN_ICONS.get(step.status, "⏳")
            suffix = f" — {truncate_line(step.detail, 80)}" if step.detail else ""
            lines.append(f"{idx}. {icon} {truncate_line(step.step, 120)}{suffix}")
    if subagents:
        lines.extend(["", f"🤖 子代理记录（共 {len(subagents)} 个）"])
        for agent in subagents:
            lines.append(_format_subagent_line(agent, detail_mode=True))
    if activities:
        recent_all = activities[-25:]
        lines.extend(["", f"🛠️ 执行明细（最近 {len(recent_all)} 条）"])
        for act in recent_all:
            lines.append(_format_activity_line(act, max_len=140))
    if errors:
        lines.extend(["", "⚠️ 异常记录"])
        for err in errors[-5:]:
            lines.append(f"• {truncate_line(err, 180)}")
    lines.extend(["", f"📊 上下文用量：{format_token_usage(usage)}"])

    sanitized = sanitizer.sanitize("\n".join(lines))
    if len(sanitized) > _DETAIL_MAX_CHARS:
        sanitized = sanitized[: _DETAIL_MAX_CHARS - 16].rstrip() + "\n…（内容已截断）"
    return sanitized


class ProgressBoard:
    """Single in-place edited Telegram commander card with throttling and 429 backoff."""

    def __init__(
        self,
        telegram: Any,
        *,
        chat_id: int,
        task_id: int,
        engine_name: str,
        workspace_label: str = "",
        cwd: str = "",
        model: str = "",
        effort: str = "",
        topic_id: int | None = None,
        display_number: int | None = None,
        sanitizer: Sanitizer | None = None,
        min_edit_interval: float = 1.5,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        alert_callback: Callable[[str], Awaitable[None]] | None = None,
        on_event_logged: Callable[[str, str], None] | None = None,
    ) -> None:
        self._telegram = telegram
        self.chat_id = int(chat_id)
        self.task_id = int(task_id)
        self.engine_name = engine_name
        self.workspace_label = workspace_label
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.topic_id = topic_id
        self.display_number = display_number if display_number is not None else task_id
        self._sanitizer = sanitizer if sanitizer is not None else Sanitizer()
        self._min_edit_interval = max(0.0, float(min_edit_interval))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleep: Callable[[float], Awaitable[None]] = sleeper or asyncio.sleep
        self._alert_callback = alert_callback
        self._on_event_logged = on_event_logged

        self.message_id: int | None = None
        self._started_at: float = self._clock()
        self._last_edit_at: float = 0.0
        self._backoff_until: float = 0.0
        self._last_sent_text: str | None = None
        self._last_sent_keyboard: list[list[dict[str, str]]] | None = None
        self._dirty: bool = False
        self._flush_task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()

        self._finished: bool = False
        self._final_status: str = TurnStatus.IN_PROGRESS.value
        self._status_line: str = "正在准备运行环境…"
        self._plan_explanation: str | None = None
        self._steps: list[PlanStep] = []
        self._subagents: dict[str, SubAgentTrack] = {}
        self._parent_to_agent: dict[str, str] = {}
        self._activities: dict[str, ActivityTrack] = {}
        self._usage: TokenUsage | None = None
        self._cumulative_usage: TokenUsage | None = None
        self._goal_state: GoalStateEvent | None = None
        self._compact_note: str | None = None
        self._latest_thinking: str = ""
        self._latest_text: str = ""
        self._errors: list[str] = []
        self._sent_alerts: set[str] = set()

        self._send_kb_has_thread = _accepts_kwarg(
            getattr(telegram, "send_keyboard", None), "message_thread_id"
        )
        self._edit_kb_has_rl = _accepts_kwarg(
            getattr(telegram, "edit_keyboard", None), "raise_on_rate_limit"
        )

    @property
    def usage(self) -> TokenUsage | None:
        return self._usage or self._cumulative_usage

    def _effective_thread_id(self) -> int | None:
        if self.topic_id is None or int(self.topic_id) == 0:
            return None
        return int(self.topic_id)

    def _keyboard(self) -> list[list[dict[str, str]]]:
        detail_btn = {"text": "查看详情", "callback_data": f"task:detail:{self.task_id}"}
        if self._finished:
            return [[detail_btn]]
        stop_btn = {"text": "停止", "callback_data": f"task:stop:{self.task_id}"}
        return [[detail_btn, stop_btn]]

    async def start(self, initial_status: str = "正在准备运行环境…") -> int:
        """Send the initial commander progress card and record its message id."""
        self._started_at = self._clock()
        self._status_line = initial_status
        text, keyboard = self.render_card()
        kwargs: dict[str, Any] = {}
        thread_id = self._effective_thread_id()
        if thread_id is not None and self._send_kb_has_thread:
            kwargs["message_thread_id"] = thread_id
        self.message_id = int(
            await self._telegram.send_keyboard(self.chat_id, text, keyboard, **kwargs)
        )
        self._last_sent_text = text
        self._last_sent_keyboard = keyboard
        self._last_edit_at = self._clock()
        self._dirty = False
        return self.message_id

    def _resolve_subagent(self, parent_tool_use_id: str | None) -> SubAgentTrack | None:
        if not parent_tool_use_id:
            return None
        direct = self._subagents.get(parent_tool_use_id)
        if direct is not None:
            return direct
        mapped_id = self._parent_to_agent.get(parent_tool_use_id)
        return self._subagents.get(mapped_id) if mapped_id is not None else None

    async def _emit_critical_alert(self, alert_key: str, text: str) -> None:
        if self._alert_callback is None or alert_key in self._sent_alerts:
            return
        self._sent_alerts.add(alert_key)
        try:
            await self._alert_callback(self._sanitizer.sanitize(text))
        except Exception:
            logger.warning("ProgressBoard alert callback failed for task %s", self.task_id, exc_info=True)

    def _apply_subagent_event(self, event: SubAgentEvent) -> None:
        track = self._subagents.get(event.agent_id)
        if track is None:
            track = SubAgentTrack(agent_id=event.agent_id)
            self._subagents[event.agent_id] = track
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
            track.append_text(event.text_delta)
        if event.error:
            track.error = event.error
        if event.parent_tool_use_id:
            track.parent_tool_use_id = event.parent_tool_use_id
            self._parent_to_agent[event.parent_tool_use_id] = event.agent_id
        track.updated_at = self._clock()
        if self._on_event_logged is not None:
            self._on_event_logged(
                "SUBAGENT", f"{track.label or event.agent_id}: {event.status.value}"
            )

    def _apply_tool_event(self, event: ToolActivityEvent) -> None:
        item = self._activities.get(event.activity_id)
        if item is None:
            item = ActivityTrack(
                activity_id=event.activity_id,
                kind=event.kind,
                name=event.name,
                status=event.status,
            )
            self._activities[event.activity_id] = item
            while len(self._activities) > 80:
                self._activities.pop(next(iter(self._activities)), None)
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

        linked = self._resolve_subagent(event.parent_tool_use_id)
        if linked is not None:
            linked.action = _format_activity_description(item, max_len=72)
            linked.updated_at = self._clock()

        self._status_line = _format_activity_description(item, max_len=96)
        if self._on_event_logged is not None:
            self._on_event_logged("TOOL", self._sanitizer.sanitize(self._status_line)[:200])

    async def handle_event(self, event: AgentEvent) -> None:
        """Ingest any unified AgentEvent and schedule a throttled in-place card update."""
        if isinstance(event, PlanStepEvent):
            if event.steps:
                self._steps = list(event.steps)
            if event.explanation:
                self._plan_explanation = event.explanation
            if self._on_event_logged is not None:
                self._on_event_logged("PLAN", f"{len(self._steps)} steps")
        elif isinstance(event, SubAgentEvent):
            self._apply_subagent_event(event)
        elif isinstance(event, ToolActivityEvent):
            self._apply_tool_event(event)
        elif isinstance(event, TextDeltaEvent):
            linked = self._resolve_subagent(event.parent_tool_use_id)
            if linked is not None:
                linked.append_text(event.delta)
                linked.updated_at = self._clock()
            elif event.is_thinking:
                self._latest_thinking = (self._latest_thinking + event.delta)[-600:]
            else:
                self._latest_text = (self._latest_text + event.delta)[-600:]
        elif isinstance(event, UsageEvent):
            if event.is_cumulative:
                self._cumulative_usage = event.usage
            else:
                self._usage = event.usage
        elif isinstance(event, GoalStateEvent):
            self._goal_state = event
            if event.status in _CRITICAL_GOAL_STATUSES:
                alert_key = f"goal:{event.goal_id or event.session_id}:{event.status.value}"
                summary = format_goal_summary(event, sanitizer=self._sanitizer)
                await self._emit_critical_alert(
                    alert_key, f"⚠️ 任务 #{self.display_number} 目标需要关注\n{summary}"
                )
        elif isinstance(event, CompactEvent):
            self._compact_note = event.detail or f"上下文压缩：{event.outcome.value}"
            if event.usage is not None:
                self._usage = event.usage
        elif isinstance(event, ErrorEvent):
            friendly = humanize_error(event.message, self._sanitizer)
            self._errors.append(friendly)
            self._errors = self._errors[-10:]
            if event.severity in {ErrorSeverity.ERROR, ErrorSeverity.CRITICAL}:
                alert_key = f"error:{event.severity.value}:{friendly[:80]}"
                await self._emit_critical_alert(
                    alert_key, f"❗ 任务 #{self.display_number} 出现异常：{friendly}"
                )
        elif isinstance(event, TurnCompletedEvent) and event.result.usage is not None:
            self._usage = event.result.usage

        await self.request_render()

    def render_card(self) -> tuple[str, list[list[dict[str, str]]]]:
        """Render the concise commander status card text and inline keyboard."""
        text = _render_card_text(
            display_number=self.display_number,
            engine_name=self.engine_name,
            finished=self._finished,
            final_status=self._final_status,
            elapsed=format_duration(self._clock() - self._started_at),
            model=self.model,
            effort=self.effort,
            cwd=self.cwd,
            workspace_label=self.workspace_label,
            goal_state=self._goal_state,
            steps=self._steps,
            plan_explanation=self._plan_explanation,
            subagents=list(self._subagents.values()),
            activities=list(self._activities.values()),
            status_line=self._status_line,
            compact_note=self._compact_note,
            errors=self._errors,
            usage=self.usage,
            sanitizer=self._sanitizer,
        )
        return text, self._keyboard()

    def render_detail(self) -> str:
        """Render the full sanitized detail view for the inline '查看详情' button."""
        return _render_detail_text(
            display_number=self.display_number,
            engine_name=self.engine_name,
            elapsed=format_duration(self._clock() - self._started_at),
            cwd=self.cwd,
            model=self.model,
            effort=self.effort,
            goal_state=self._goal_state,
            steps=self._steps,
            subagents=list(self._subagents.values()),
            activities=list(self._activities.values()),
            errors=self._errors,
            usage=self.usage,
            sanitizer=self._sanitizer,
        )

    async def request_render(self) -> None:
        """Throttle, coalesce, and schedule a card edit if content changed."""
        if self.message_id is None:
            return
        text, keyboard = self.render_card()
        if text == self._last_sent_text and keyboard == self._last_sent_keyboard:
            return
        self._dirty = True
        now = self._clock()
        earliest = max(self._last_edit_at + self._min_edit_interval, self._backoff_until)
        delay = earliest - now
        if delay <= 0.0 and not self._flush_lock.locked():
            if self._flush_task is not None and not self._flush_task.done():
                self._flush_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._flush_task
                self._flush_task = None
            await self.flush()
            return
        self._schedule_delayed_flush(max(0.0, delay))

    def _schedule_delayed_flush(self, delay: float) -> None:
        current = asyncio.current_task()
        if (
            self._flush_task is not None
            and not self._flush_task.done()
            and self._flush_task is not current
        ):
            return
        self._flush_task = asyncio.create_task(self._delayed_flush(delay))

    async def _delayed_flush(self, delay: float) -> None:
        try:
            before = self._clock()
            if delay > 0.0:
                await self._sleep(delay)
            if self._flush_task is asyncio.current_task():
                self._flush_task = None
            if (
                delay > 0.0
                and self._clock() == before
                and self._backoff_until <= before + delay + 1e-6
            ):
                self._backoff_until = 0.0
            await self.flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Delayed progress flush error for task %s", self.task_id, exc_info=True)

    async def flush(self) -> bool:
        """Attempt one in-place edit, honoring 429 Retry-After without raising."""
        async with self._flush_lock:
            if self.message_id is None:
                return False
            now = self._clock()
            if now < self._backoff_until:
                self._schedule_delayed_flush(self._backoff_until - now)
                return False
            text, keyboard = self.render_card()
            if text == self._last_sent_text and keyboard == self._last_sent_keyboard:
                self._dirty = False
                return True
            try:
                if self._edit_kb_has_rl:
                    await self._telegram.edit_keyboard(
                        self.chat_id,
                        self.message_id,
                        text,
                        keyboard,
                        raise_on_rate_limit=True,
                    )
                else:
                    await self._telegram.edit_keyboard(
                        self.chat_id,
                        self.message_id,
                        text,
                        keyboard,
                    )
                self._last_sent_text = text
                self._last_sent_keyboard = keyboard
                self._last_edit_at = self._clock()
                self._dirty = False
                return True
            except TelegramRateLimitError as exc:
                wait = max(0.0, exc.retry_after)
                self._backoff_until = max(self._backoff_until, self._clock() + wait)
                self._dirty = True
                logger.info(
                    "ProgressBoard rate-limited on task %s; backing off for %.2fs",
                    self.task_id,
                    wait,
                )
                self._schedule_delayed_flush(wait)
                return False
            except TelegramError as exc:
                logger.warning("ProgressBoard edit failed for task %s: %s", self.task_id, exc)
                return False

    async def finish(
        self,
        *,
        status: TurnStatus | str = TurnStatus.COMPLETED,
        summary: str = "",
    ) -> None:
        """Render final terminal state (keeping '查看详情', removing '停止')."""
        self._finished = True
        self._final_status = status.value if isinstance(status, TurnStatus) else str(status)
        if summary:
            self._status_line = summary
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        if self.message_id is None:
            return
        now = self._clock()
        if now < self._backoff_until:
            await self._sleep(self._backoff_until - now)
            if self._clock() == now:
                self._backoff_until = 0.0
        ok = await self.flush()
        if not ok and self._dirty and self._clock() < self._backoff_until:
            now_retry = self._clock()
            await self._sleep(self._backoff_until - now_retry)
            if self._clock() == now_retry:
                self._backoff_until = 0.0
            await self.flush()

    async def close(self) -> None:
        """Cancel any pending scheduled flush task cleanly."""
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
        self._flush_task = None


__all__ = [
    "ActivityTrack",
    "ProgressBoard",
    "SubAgentTrack",
]
