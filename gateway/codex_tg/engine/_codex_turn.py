"""Stream and apply Codex notifications during normal and goal turns."""
from __future__ import annotations

import time
from typing import Any

from openai_codex import ApprovalMode
from openai_codex.generated.v2_all import (
    ContextCompactedNotification,
    ContextCompactionThreadItem,
    ItemCompletedNotification,
    ItemStartedNotification,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from ._codex_runtime import (
    ActiveRun,
    CodexRuntimeState,
    sdk_model,
)
from ._engine_secrets import (
    scrub_runtime_text,
)
from .codex_events import (
    MappedNotification,
    build_turn_inputs,
    map_codex_notification,
    map_turn_status,
    parse_reasoning_effort,
    unwrap_thread_item,
)
from .protocol import (
    CompactOutcome,
    CompactResult,
    ErrorEvent,
    ErrorSeverity,
    EventCallback,
    GoalStateEvent,
    SessionHandle,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    dispatch_event,
)


class CodexUsageTracker:
    """Filter repeat samples and pair legacy and item confirmations per physical turn."""

    def __init__(self, runtime: CodexRuntimeState, session_id: str) -> None:
        self.runtime = runtime
        self.session_id = session_id
        self._confirmed: dict[str, set[str]] = {}
        self._has_sample: dict[str, bool] = {}
        self._last_usage: ThreadTokenUsageUpdatedNotification | None = None

    def accept(self, payload: object) -> bool:
        if isinstance(payload, ThreadTokenUsageUpdatedNotification):
            if payload.thread_id != self.session_id or payload == self._last_usage:
                return False
            self._last_usage = payload
            if payload.turn_id in self._has_sample:
                self._has_sample[payload.turn_id] = True
            return True

        if isinstance(payload, ItemStartedNotification | ItemCompletedNotification):
            item = unwrap_thread_item(payload.item)
            if not isinstance(item, ContextCompactionThreadItem):
                return True
            if payload.thread_id != self.session_id:
                return False
            if isinstance(payload, ItemStartedNotification):
                self._last_usage = None
                self._has_sample[payload.turn_id] = False
                return True
            item_id: str | None = item.id
        elif isinstance(payload, ContextCompactedNotification):
            if payload.thread_id != self.session_id:
                return False
            item_id = None
        else:
            return True

        turn_id = payload.turn_id
        known = self._confirmed.get(turn_id)
        if known is None:
            self._confirmed[turn_id] = {item_id} if item_id is not None else set()
        elif item_id is None or item_id in known:
            return False
        elif not known:
            # The legacy confirmation arrived first and had no item ID.
            known.add(item_id)
            return False
        else:
            known.add(item_id)

        if not self._has_sample.pop(turn_id, False):
            self._last_usage = None
            self.runtime.clear_session_usage(self.session_id)
        return True


async def apply_mapped_notification(
    runtime: CodexRuntimeState,
    mapped: MappedNotification,
    *,
    goal_id: str | None = None,
    turns_completed: int | None = None,
) -> None:
    """Apply side effects (usage cache, compact waiters, GoalStore) for a mapped notification."""
    if mapped.usage_session_id is not None:
        runtime.record_session_usage(
            mapped.usage_session_id,
            last_usage=mapped.usage,
            cumulative_usage=mapped.cumulative_usage,
        )

    if mapped.compacted_session_id is not None:
        session_id = mapped.compacted_session_id
        runtime.wake_compact_waiters(
            session_id,
            CompactResult(
                outcome=CompactOutcome.COMPACTED,
                detail="Context compacted",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            ),
        )

    if mapped.goal_update is not None:
        info = mapped.goal_update
        resolved_id = await runtime.sync_goal_update(
            session_id=info.session_id,
            goal_id=goal_id,
            status=info.status,
            tokens_used=info.tokens_used,
            token_budget=info.token_budget,
            time_used_seconds=info.time_used_seconds,
            turns_completed=turns_completed,
            last_turn_id=info.turn_id,
        )
        if resolved_id is not None and goal_id is None:
            mapped.events = [
                GoalStateEvent(
                    session_id=evt.session_id,
                    status=evt.status,
                    turn_id=evt.turn_id,
                    objective=evt.objective,
                    goal_id=resolved_id,
                    tokens_used=evt.tokens_used,
                    token_budget=evt.token_budget,
                    time_used_seconds=evt.time_used_seconds,
                    turns_completed=evt.turns_completed,
                    max_turns=evt.max_turns,
                    detail=evt.detail,
                    timestamp=evt.timestamp,
                )
                if isinstance(evt, GoalStateEvent)
                else evt
                for evt in mapped.events
            ]

    if mapped.goal_cleared_session_id is not None:
        resolved_id = await runtime.sync_goal_clear(
            session_id=mapped.goal_cleared_session_id,
            goal_id=goal_id,
        )
        if resolved_id is not None and goal_id is None:
            mapped.events = [
                GoalStateEvent(
                    session_id=evt.session_id,
                    status=evt.status,
                    turn_id=evt.turn_id,
                    objective=evt.objective,
                    goal_id=resolved_id,
                    tokens_used=evt.tokens_used,
                    token_budget=evt.token_budget,
                    time_used_seconds=evt.time_used_seconds,
                    turns_completed=evt.turns_completed,
                    max_turns=evt.max_turns,
                    detail=evt.detail,
                    timestamp=evt.timestamp,
                )
                if isinstance(evt, GoalStateEvent)
                else evt
                for evt in mapped.events
            ]


async def execute_turn(
    runtime: CodexRuntimeState,
    *,
    session: SessionHandle,
    thread: Any,
    request: TurnRequest,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute one workspace-isolated Codex turn and stream unified AgentEvents."""
    started_at = time.time()
    resolved_model = request.model or session.model or runtime.config.default_model
    effort_str = request.effort or session.effort or runtime.config.default_effort
    sdk_effort = parse_reasoning_effort(effort_str)
    inputs = build_turn_inputs(request.prompt, request.attachments)

    handle = await thread.turn(
        inputs,
        approval_mode=ApprovalMode.deny_all,
        cwd=request.session.cwd,
        effort=sdk_effort,
        model=sdk_model(resolved_model),
        # Inherit the policy established by thread/start or thread/resume. In
        # 0.173.0 the turn preset explicitly resets both tmp exclusions to false.
        sandbox=None,
    )
    turn_id = str(handle.id)
    active_run = ActiveRun(
        workspace_key=request.workspace_key,
        session_id=session.session_id,
        kind="turn",
        turn_id=turn_id,
        handle=handle,
        current_turn_id=turn_id,
    )
    async with runtime.runs_lock:
        runtime.active_runs[request.workspace_key] = active_run
        runtime.active_sessions[session.session_id] = active_run

    final_text = ""
    delta_chunks: list[str] = []
    usage_tracker = CodexUsageTracker(runtime, session.session_id)
    turn_status = TurnStatus.COMPLETED
    error_message: str | None = None

    try:
        async for notification in handle.stream():
            payload: object = notification.payload
            if isinstance(payload, TurnCompletedNotification):
                turn_status = map_turn_status(payload.turn.status)
                if payload.turn.status == SdkTurnStatus.failed:
                    raw_error = (
                        payload.turn.error.message
                        if payload.turn.error is not None
                        else "Codex turn failed"
                    )
                    error_message = scrub_runtime_text(
                        raw_error,
                        runtime.config.endpoint_api_key,
                        metadata=request.metadata,
                    )
                    await dispatch_event(
                        on_event,
                        ErrorEvent(
                            session_id=session.session_id,
                            message=error_message,
                            turn_id=payload.turn.id,
                            severity=ErrorSeverity.ERROR,
                            recoverable=False,
                        ),
                    )
                continue

            if not usage_tracker.accept(payload):
                continue
            mapped = map_codex_notification(
                notification,
                default_session_id=session.session_id,
                default_turn_id=turn_id,
                latest_usage=runtime.get_session_usage(session.session_id),
            )
            await apply_mapped_notification(runtime, mapped)
            if mapped.final_text is not None:
                final_text = mapped.final_text
            if mapped.assistant_delta:
                delta_chunks.append(mapped.assistant_delta)
            for event in mapped.events:
                await dispatch_event(on_event, event)
    except Exception as exc:
        turn_status = TurnStatus.FAILED
        error_message = scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session.session_id,
                message=error_message,
                turn_id=turn_id,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
    finally:
        async with runtime.runs_lock:
            if runtime.active_runs.get(request.workspace_key) is active_run:
                runtime.active_runs.pop(request.workspace_key, None)
            if runtime.active_sessions.get(session.session_id) is active_run:
                runtime.active_sessions.pop(session.session_id, None)
            runtime.fail_compact_waiters_for_session(
                session.session_id,
                "活跃运行已结束，未收到上下文压缩确认通知",
            )

    result = TurnResult(
        engine_id="codex",
        session_id=session.session_id,
        turn_id=turn_id,
        status=turn_status,
        final_text=final_text or "".join(delta_chunks),
        usage=runtime.get_session_usage(session.session_id),
        context_usage=runtime.get_session_usage(session.session_id),
        error=error_message,
        started_at=started_at,
        completed_at=time.time(),
    )
    await dispatch_event(
        on_event,
        TurnCompletedEvent(
            session_id=session.session_id,
            result=result,
            turn_id=turn_id,
        ),
    )
    return result
