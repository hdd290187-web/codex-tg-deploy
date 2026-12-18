"""Dynamic in-place Telegram commander progress card with heartbeat & per-chat 429 gate."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..engine.protocol import (
    AgentEvent,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    GoalStateEvent,
    PlanStep,
    PlanStepEvent,
    SubAgentEvent,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    TurnCompletedEvent,
    TurnStatus,
    UsageEvent,
)
from ..i18n import current_locale, current_timezone, locale_scope, localize_internal, t
from ..telegram import TelegramError, TelegramRateLimitError
from ._progress_render import (
    ACTIVE_TOOL_STATUSES,
    CRITICAL_GOAL_STATUSES,
    ActivityTrack,
    BoardPhase,
    SubAgentTrack,
    accepts_kwarg,
    format_activity_description,
    is_duplicate_thinking_tail,
    render_card_text,
    render_detail_text,
    resolve_subagent_track,
    update_activity_track,
    update_subagent_track,
)
from ._stream_buffer import SanitizedStreamBuffer
from .edit_gate import ChatEditGate, ChatEditGateRegistry, EditPriority
from .formatters import Sanitizer, format_duration, format_goal_summary, humanize_error

logger = logging.getLogger(__name__)
_TERMINAL_MAX_ATTEMPTS = 4


class ProgressBoard:
    """Single in-place edited Telegram commander card with heartbeat and per-chat 429 gate."""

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
        min_edit_interval: float = 2.0,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        alert_callback: Callable[[str], Awaitable[None]] | None = None,
        can_deliver: Callable[[], bool] | None = None,
        on_event_logged: Callable[[str, str], None] | None = None,
        edit_gate: ChatEditGate | None = None,
        heartbeat_interval: float = 5.0,
        heartbeat_sleeper: Callable[[float], Awaitable[None]] | None = None,
        jitter_fn: Callable[[], float] | None = None,
    ) -> None:
        self._telegram = telegram
        self._locale = current_locale()
        self._zone = current_timezone()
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
        self._heartbeat_interval = max(0.0, float(heartbeat_interval))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleep: Callable[[float], Awaitable[None]] = sleeper or asyncio.sleep
        self._heartbeat_sleep: Callable[[float], Awaitable[None]] = (
            heartbeat_sleeper or asyncio.sleep
        )
        self._alert_callback = alert_callback
        self._can_deliver = can_deliver or (lambda: True)
        self._on_event_logged = on_event_logged
        self._edit_gate: ChatEditGate = (
            edit_gate
            if edit_gate is not None
            else ChatEditGate(self.chat_id, clock=self._clock, jitter_fn=jitter_fn)
        )
        self._board_id = id(self)
        self._registered_in_gate = False

        self.message_id: int | None = None
        self._started_at: float = self._clock()
        self._last_edit_at: float = 0.0
        self._last_sent_text: str | None = None
        self._last_sent_keyboard: list[list[dict[str, str]]] | None = None
        self._dirty: bool = False
        self._flush_task: asyncio.Task[None] | None = None
        self._ticker_task: asyncio.Task[None] | None = None
        self._flush_lock = asyncio.Lock()

        self._finished: bool = False
        self._final_status: str = TurnStatus.IN_PROGRESS.value
        self._phase: BoardPhase = "status"
        self._status_line: str = t("progress.preparing")
        self._plan_explanation: str | None = None
        self._steps: list[PlanStep] = []
        self._subagents: dict[str, SubAgentTrack] = {}
        self._parent_to_agent: dict[str, str] = {}
        self._activities: dict[str, ActivityTrack] = {}
        self._usage: TokenUsage | None = None
        self._cumulative_usage: TokenUsage | None = None
        self._goal_state: GoalStateEvent | None = None
        self._compact_note: str | None = None
        self._thinking_buf = SanitizedStreamBuffer()
        self._text_buf = SanitizedStreamBuffer()
        self._generated_chars: int = 0
        self._errors: list[str] = []
        self._sent_alerts: set[str] = set()

        self._send_kb_has_thread = accepts_kwarg(
            getattr(telegram, "send_keyboard", None), "message_thread_id"
        )
        self._edit_kb_has_rl = accepts_kwarg(
            getattr(telegram, "edit_keyboard", None), "raise_on_rate_limit"
        )

    @property
    def usage(self) -> TokenUsage | None:
        return self._usage

    @property
    def cumulative_usage(self) -> TokenUsage | None:
        """Session totals can include earlier turns and cannot measure available context."""
        return self._cumulative_usage

    @property
    def edit_gate(self) -> ChatEditGate:
        return self._edit_gate

    def _effective_thread_id(self) -> int | None:
        return int(self.topic_id) if self.topic_id and int(self.topic_id) != 0 else None

    def _effective_heartbeat_interval(self) -> float:
        return self._edit_gate.effective_heartbeat_interval(
            self._heartbeat_interval, base_edit_interval=self._min_edit_interval
        )

    def _keyboard(self) -> list[list[dict[str, str]]]:
        detail_btn = {"text": t("button.details"), "callback_data": f"task:detail:{self.task_id}"}
        if self._finished:
            return [[detail_btn]]
        return [[detail_btn, {"text": t("button.stop"), "callback_data": f"task:stop:{self.task_id}"}]]

    async def start(self, initial_status: str | None = None) -> int:
        """Send the initial commander progress card, register gate, and start heartbeat."""
        if not self._can_deliver():
            with locale_scope(self._locale, self._zone):
                raise TelegramError(t("runtime.revoked"))
        self._started_at = self._clock()
        self._phase = "status"
        if initial_status is not None:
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
        self._edit_gate.register_board(self._board_id)
        self._registered_in_gate = True
        await self._cancel_task("_ticker_task")
        if self._heartbeat_interval > 0.0 and not self._finished:
            self._ticker_task = asyncio.create_task(
                self._heartbeat_loop(), name=f"progress-heartbeat:{self.task_id}"
            )
        return self.message_id

    async def set_status(self, status: str) -> None:
        """Update fallback status line and schedule a throttled refresh in status phase."""
        if self._finished:
            return
        self._status_line = status
        if self._phase == "status":
            await self.request_render()

    async def _emit_critical_alert(self, alert_key: str, text: str) -> None:
        if self._alert_callback is None or alert_key in self._sent_alerts or not self._can_deliver():
            return
        self._sent_alerts.add(alert_key)
        try:
            await self._alert_callback(self._sanitizer.sanitize(text))
        except Exception:
            logger.warning(
                "ProgressBoard alert callback failed for task %s", self.task_id, exc_info=True
            )

    def _apply_text_delta(self, event: TextDeltaEvent) -> None:
        linked = resolve_subagent_track(
            self._subagents, self._parent_to_agent, event.parent_tool_use_id
        )
        if linked is not None:
            linked.append_text(event.delta, sanitizer=self._sanitizer)
            linked.updated_at = self._clock()
            return
        if event.parent_tool_use_id is not None:
            return
        if event.is_thinking:
            if self._phase != "thinking":
                self._thinking_buf.reset()
                self._phase = "thinking"
            if event.delta and not is_duplicate_thinking_tail(
                self._thinking_buf.text, event.delta
            ):
                self._thinking_buf.append(event.delta, self._sanitizer)
        else:
            self._phase = "generating"
            if event.delta:
                self._generated_chars += len(event.delta)
                self._text_buf.append(event.delta, self._sanitizer)

    async def handle_event(self, event: AgentEvent) -> None:
        """Events may arrive on a different task from the one that created the board."""
        with locale_scope(self._locale, self._zone):
            await self._handle_event(event)

    async def _handle_event(self, event: AgentEvent) -> None:
        if self._finished:
            return
        if isinstance(event, PlanStepEvent):
            if event.steps:
                self._steps = list(event.steps)
            if event.explanation:
                self._plan_explanation = event.explanation
            if self._on_event_logged is not None:
                self._on_event_logged("PLAN", f"{len(self._steps)} steps")
        elif isinstance(event, SubAgentEvent):
            track = update_subagent_track(
                self._subagents,
                self._parent_to_agent,
                event,
                now=self._clock(),
                sanitizer=self._sanitizer,
            )
            if self._on_event_logged is not None:
                self._on_event_logged(
                    "SUBAGENT",
                    self._sanitizer.sanitize(
                        f"{track.label or event.agent_id}: {event.status.value}"
                    ),
                )
        elif isinstance(event, ToolActivityEvent):
            item = update_activity_track(self._activities, event)
            if not event.parent_tool_use_id and event.status in ACTIVE_TOOL_STATUSES:
                self._phase = "status"
            linked = resolve_subagent_track(
                self._subagents, self._parent_to_agent, event.parent_tool_use_id
            )
            if linked is not None:
                linked.action = format_activity_description(
                    item, max_len=72, sanitizer=self._sanitizer
                )
                linked.updated_at = self._clock()
            self._status_line = format_activity_description(
                item, max_len=96, sanitizer=self._sanitizer
            )
            if self._on_event_logged is not None:
                self._on_event_logged("TOOL", self._sanitizer.sanitize(self._status_line)[:200])
        elif isinstance(event, TextDeltaEvent):
            self._apply_text_delta(event)
        elif isinstance(event, UsageEvent):
            if event.is_cumulative:
                self._cumulative_usage = event.usage
            else:
                self._usage = event.usage
        elif isinstance(event, GoalStateEvent):
            self._goal_state = event
            if event.status in CRITICAL_GOAL_STATUSES:
                alert_key = f"goal:{event.goal_id or event.session_id}:{event.status.value}"
                summary = format_goal_summary(event, sanitizer=self._sanitizer)
                await self._emit_critical_alert(
                    alert_key, t("progress.goal_alert", number=self.display_number, summary=summary)
                )
        elif isinstance(event, CompactEvent):
            self._compact_note = localize_internal(event.detail or "") or t(
                "progress.compaction", outcome=event.outcome.value
            )
            if event.usage is not None or event.outcome == CompactOutcome.COMPACTED:
                self._usage = event.usage
        elif isinstance(event, ErrorEvent):
            friendly = humanize_error(event.message, self._sanitizer)
            self._errors = [*self._errors[-9:], friendly]
            if event.severity in {ErrorSeverity.ERROR, ErrorSeverity.CRITICAL}:
                alert_key = f"error:{event.severity.value}:{friendly[:80]}"
                await self._emit_critical_alert(
                    alert_key, t("progress.error_alert", number=self.display_number, error=friendly)
                )
        elif isinstance(event, TurnCompletedEvent):
            current = event.result.context_usage
            if current is None and event.result.engine_id == "codex":
                current = event.result.usage
            if current is not None:
                self._usage = current
            return

        await self.request_render()

    def render_card(self) -> tuple[str, list[list[dict[str, str]]]]:
        """Keep the active task's language even during shared-gate and terminal edits."""
        with locale_scope(self._locale, self._zone):
            return self._render_card()

    def _render_card(self) -> tuple[str, list[list[dict[str, str]]]]:
        elapsed = format_duration(self._clock() - self._started_at)
        text = render_card_text(
            display_number=self.display_number, engine_name=self.engine_name,
            finished=self._finished, final_status=self._final_status, elapsed=elapsed,
            model=self.model, effort=self.effort, cwd=self.cwd,
            workspace_label=self.workspace_label, goal_state=self._goal_state,
            steps=self._steps, plan_explanation=self._plan_explanation,
            subagents=list(self._subagents.values()), activities=list(self._activities.values()),
            status_line=self._status_line, phase=self._phase,
            latest_thinking=self._thinking_buf.text,
            generated_chars=self._generated_chars, compact_note=self._compact_note,
            errors=self._errors, usage=self.usage, sanitizer=self._sanitizer,
        )
        return text, self._keyboard()

    def render_detail(self) -> str:
        """Keep language consistent when a background worker requests the detail view."""
        with locale_scope(self._locale, self._zone):
            return self._render_detail()

    def _render_detail(self) -> str:
        elapsed = format_duration(self._clock() - self._started_at)
        return render_detail_text(
            display_number=self.display_number, engine_name=self.engine_name, elapsed=elapsed,
            cwd=self.cwd, model=self.model, effort=self.effort, goal_state=self._goal_state,
            steps=self._steps, subagents=list(self._subagents.values()),
            activities=list(self._activities.values()), errors=self._errors,
            usage=self.usage, sanitizer=self._sanitizer,
        )

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._finished and self.message_id is not None:
                hb_interval = self._effective_heartbeat_interval()
                if hb_interval <= 0.0:
                    return
                elapsed_since_edit = max(0.0, self._clock() - self._last_edit_at)
                sleep_for = (
                    hb_interval - elapsed_since_edit
                    if elapsed_since_edit < hb_interval
                    else hb_interval
                )
                await self._heartbeat_sleep(sleep_for)
                if self._finished or self.message_id is None:
                    return
                now = self._clock()
                current_hb = self._effective_heartbeat_interval()
                if self._edit_gate.is_backed_off(now) or now - self._last_edit_at < current_hb:
                    continue
                await self.flush(priority="heartbeat")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("ProgressBoard heartbeat error for task %s", self.task_id, exc_info=True)

    async def request_render(self) -> None:
        """Throttle, coalesce, and schedule an event-priority card edit if content changed."""
        if self.message_id is None or self._finished:
            return
        text, keyboard = self.render_card()
        if text == self._last_sent_text and keyboard == self._last_sent_keyboard:
            return
        self._dirty = True
        now = self._clock()
        earliest = max(
            self._last_edit_at + self._min_edit_interval,
            self._edit_gate.next_allowed_edit_at(self._min_edit_interval),
        )
        delay = earliest - now
        if (
            delay <= 0.0
            and not self._flush_lock.locked()
            and not self._edit_gate.edit_lock.locked()
        ):
            await self._cancel_task("_flush_task")
            await self.flush(priority="event")
            return
        self._schedule_delayed_flush(max(0.0, delay))

    def _schedule_delayed_flush(self, delay: float) -> None:
        if self._finished:
            return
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
            if self._finished:
                return
            self._edit_gate.clear_backoff_if_stalled(before, delay)
            await self.flush(priority="event")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Delayed progress flush error for task %s", self.task_id, exc_info=True)

    async def _edit_telegram(self, text: str, keyboard: list[list[dict[str, str]]]) -> None:
        assert self.message_id is not None
        if self._edit_kb_has_rl:
            await self._telegram.edit_keyboard(
                self.chat_id, self.message_id, text, keyboard, raise_on_rate_limit=True
            )
        else:
            await self._telegram.edit_keyboard(self.chat_id, self.message_id, text, keyboard)

    async def flush(self, *, priority: EditPriority = "event") -> bool:
        """Attempt one in-place edit obeying per-chat gate, priority, and 429 backoff."""
        if priority == "heartbeat":
            now = self._clock()
            if (
                self._finished
                or self.message_id is None
                or self._flush_lock.locked()
                or self._edit_gate.edit_lock.locked()
                or now < self._last_edit_at + self._min_edit_interval
                or not self._edit_gate.can_attempt_heartbeat(self._min_edit_interval, now)
            ):
                return False

        async with self._flush_lock, self._edit_gate.edit_lock:
            if self.message_id is None or (priority != "terminal" and self._finished):
                return False
            now = self._clock()
            if priority == "terminal":
                if self._edit_gate.is_backed_off(now):
                    return False
            elif priority == "heartbeat":
                if self._edit_gate.is_backed_off(now) or now < self._edit_gate.next_allowed_edit_at(
                    self._min_edit_interval
                ):
                    return False
            else:
                earliest = max(
                    self._last_edit_at + self._min_edit_interval,
                    self._edit_gate.next_allowed_edit_at(self._min_edit_interval),
                )
                if now + 1e-6 < earliest:
                    self._schedule_delayed_flush(earliest - now)
                    return False

            text, keyboard = self.render_card()
            if text == self._last_sent_text and keyboard == self._last_sent_keyboard:
                self._dirty = False
                return True
            if not self._can_deliver():
                return False
            try:
                await self._edit_telegram(text, keyboard)
                edit_now = self._clock()
                self._last_sent_text = text
                self._last_sent_keyboard = keyboard
                self._last_edit_at = edit_now
                self._edit_gate.record_success(edit_now)
                self._dirty = False
                return True
            except TelegramRateLimitError as exc:
                wait = self._edit_gate.record_rate_limit(exc.retry_after, self._clock())
                logger.info(
                    "ProgressBoard rate-limited on task %s (%s); backing off for %.2fs",
                    self.task_id,
                    priority,
                    wait,
                )
                if priority == "event" and not self._finished:
                    self._dirty = True
                    self._schedule_delayed_flush(wait)
                elif priority == "terminal":
                    self._dirty = True
                return False
            except TelegramError as exc:
                logger.warning("ProgressBoard edit failed for task %s: %s", self.task_id, type(exc).__name__)
                return False

    async def _cancel_task(self, attr_name: str) -> None:
        task: asyncio.Task[None] | None = getattr(self, attr_name)
        setattr(self, attr_name, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _unregister_gate(self) -> None:
        if self._registered_in_gate:
            self._edit_gate.unregister_board(self._board_id)
            self._registered_in_gate = False

    async def finish(
        self, *, status: TurnStatus | str = TurnStatus.COMPLETED, summary: str = ""
    ) -> None:
        """Render final terminal state reliably (highest priority, respects 429 backoff)."""
        self._finished = True
        self._final_status = status.value if isinstance(status, TurnStatus) else str(status)
        self._status_line = summary
        await self._cancel_task("_ticker_task")
        await self._cancel_task("_flush_task")
        try:
            if self.message_id is None or not self._can_deliver():
                return
            sent = False
            for _ in range(_TERMINAL_MAX_ATTEMPTS):
                now = self._clock()
                wait = self._edit_gate.backoff_remaining(now)
                if wait > 0.0:
                    await self._sleep(wait)
                    self._edit_gate.clear_backoff_if_stalled(now, wait)
                sent = await self.flush(priority="terminal")
                if sent or not self._edit_gate.is_backed_off(self._clock()):
                    break
            if not sent:
                await self._replace_terminal_card()
        finally:
            self._unregister_gate()

    async def _replace_terminal_card(self) -> None:
        """If the original message disappeared, send one terminal card to the same topic."""
        wait = self._edit_gate.backoff_remaining(self._clock())
        if wait > 0:
            await self._sleep(wait)
        if not self._can_deliver() or (self._effective_thread_id() is not None and not self._send_kb_has_thread):
            return
        text, keyboard = self.render_card()
        kwargs = {}
        if self._send_kb_has_thread and self._effective_thread_id() is not None:
            kwargs["message_thread_id"] = self._effective_thread_id()
        try:
            self.message_id = int(await self._telegram.send_keyboard(self.chat_id, text, keyboard, **kwargs))
        except TelegramError as exc:
            logger.warning("Terminal card delivery failed for task %s: %s", self.task_id, type(exc).__name__)
            if self._on_event_logged is not None:
                self._on_event_logged("CARD_DELIVERY_FAILED", type(exc).__name__)
        else:
            self._last_sent_text = text
            self._last_sent_keyboard = keyboard
            self._dirty = False

    async def close(self) -> None:
        """Cancel heartbeat and pending flush tasks and unregister from edit gate."""
        self._finished = True
        await self._cancel_task("_ticker_task")
        await self._cancel_task("_flush_task")
        self._unregister_gate()


__all__ = [
    "ActivityTrack",
    "ChatEditGate",
    "ChatEditGateRegistry",
    "ProgressBoard",
    "SubAgentTrack",
]
