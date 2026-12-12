"""Run a Codex goal subject to task budgets and guardrails."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from openai_codex._goal import _GoalStreamClosed
from openai_codex.generated.v2_all import (
    ThreadGoalClearedNotification,
    ThreadGoalSetResponse,
    ThreadGoalStatus,
    ThreadGoalUpdatedNotification,
    TurnCompletedNotification,
    TurnStartedNotification,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from ..storage.sanitize import sanitize_engine_goal_metadata
from ._codex_runtime import (
    ActiveRun,
    CodexRuntimeState,
    SessionState,
)
from ._codex_turn import (
    CodexUsageTracker,
    apply_mapped_notification,
)
from ._engine_secrets import (
    scrub_runtime_text,
)
from .codex_events import (
    TERMINAL_GOAL_STATUSES,
    extract_optional_int,
    map_codex_notification,
    map_goal_status,
    map_turn_status,
)
from .codex_ops import (
    _cleanup_goal_state,
    _emit_paused_goal,
    _stop_goal_for_guardrail,
)
from .protocol import (
    ErrorEvent,
    ErrorSeverity,
    EventCallback,
    GoalSpec,
    GoalStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    dispatch_event,
)

logger = logging.getLogger(__name__)


async def execute_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    request: TurnRequest,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute a native Codex ``ThreadGoal`` with full notification streaming and SQLite sync."""
    started_at = time.time()
    monotonic_start = time.monotonic()
    session = request.session
    session_id = session.session_id
    workspace_key = request.workspace_key
    goal_spec = request.goal or GoalSpec(objective=request.prompt)
    goal_id = goal_spec.goal_id or f"goal-{uuid.uuid4().hex[:12]}"

    chat_id = extract_optional_int(request.metadata, "chat_id") or 0
    topic_id = extract_optional_int(request.metadata, "topic_id")

    entry = runtime.sessions.get(session_id)
    if entry is None:
        entry = SessionState(handle=session)
        runtime.sessions[session_id] = entry
    entry.goal_id = goal_id

    if runtime.goal_store is not None:
        safe_metadata = sanitize_engine_goal_metadata(request.metadata)
        await runtime.goal_store.aupsert_goal(
            goal_id=goal_id,
            workspace_key=workspace_key,
            chat_id=chat_id,
            engine="codex",
            session_id=session_id,
            objective=goal_spec.objective,
            status=GoalStatus.ACTIVE,
            topic_id=topic_id,
            token_budget=goal_spec.token_budget,
            max_turns=goal_spec.max_turns,
            max_budget_usd=goal_spec.max_budget_usd,
            max_runtime_seconds=goal_spec.max_runtime_seconds,
            metadata=safe_metadata,
        )

    goal_state: Any | None = None
    try:
        goal_state, logical_turn_id = await raw_client.start_goal_operation(
            session_id, goal_spec.objective
        )
        if goal_spec.token_budget is not None:
            request_fn = getattr(raw_client, "request", None)
            if callable(request_fn):
                await request_fn(
                    "thread/goal/set",
                    {
                        "threadId": session_id,
                        "objective": goal_spec.objective,
                        "status": ThreadGoalStatus.active.value,
                        "tokenBudget": int(goal_spec.token_budget),
                    },
                    response_model=ThreadGoalSetResponse,
                )
    except BaseException as exc:
        if goal_state is not None:
            try:
                await _stop_goal_for_guardrail(raw_client, session_id, goal_state)
            finally:
                _cleanup_goal_state(raw_client, goal_state)
        if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
            raise
        error_detail = scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        if runtime.goal_store is not None:
            await runtime.goal_store.aupdate_progress(
                goal_id, status=GoalStatus.FAILED, detail=error_detail
            )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session_id,
                message=error_detail,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
        failed = TurnResult(
            engine_id="codex",
            session_id=session_id,
            turn_id="",
            status=TurnStatus.FAILED,
            final_text="",
            usage=runtime.get_session_usage(session_id),
            goal_status=GoalStatus.FAILED,
            error=error_detail,
            started_at=started_at,
            completed_at=time.time(),
            metadata={"goal_id": goal_id},
        )
        await dispatch_event(
            on_event,
            TurnCompletedEvent(session_id=session_id, result=failed, turn_id=None),
        )
        return failed

    initial_turn_id = getattr(goal_state, "current_turn_id", None) or logical_turn_id
    active_run = ActiveRun(
        workspace_key=workspace_key,
        session_id=session_id,
        kind="goal",
        turn_id=logical_turn_id,
        goal_state=goal_state,
        goal_id=goal_id,
        current_turn_id=initial_turn_id,
    )
    async with runtime.runs_lock:
        runtime.active_runs[workspace_key] = active_run
        runtime.active_goals[session_id] = active_run
        runtime.active_sessions[session_id] = active_run

    goal_status = GoalStatus.ACTIVE
    final_turn_status = TurnStatus.COMPLETED
    final_text = ""
    delta_chunks: list[str] = []
    usage_tracker = CodexUsageTracker(runtime, session_id)
    last_error: str | None = None
    guardrail_detail: str | None = None
    turns_completed = 0
    tokens_used = 0
    token_budget = goal_spec.token_budget
    time_used_seconds = 0
    current_physical_turn_id: str | None = initial_turn_id
    last_completed_turn_id: str | None = None
    has_completed_turn = False
    saw_goal_started = False

    try:
        while True:
            if goal_spec.max_runtime_seconds is not None:
                remaining = goal_spec.max_runtime_seconds - (
                    time.monotonic() - monotonic_start
                )
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    notification = await asyncio.wait_for(
                        raw_client.next_goal_notification(goal_state),
                        timeout=remaining,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    guardrail_detail = (
                        f"Goal reached max_runtime_seconds ({goal_spec.max_runtime_seconds}s); paused"
                    )
                    await _stop_goal_for_guardrail(raw_client, session_id, goal_state)
                    goal_status = GoalStatus.PAUSED
                    final_turn_status = TurnStatus.INTERRUPTED
                    elapsed_now = max(
                        time_used_seconds, int(time.monotonic() - monotonic_start)
                    )
                    time_used_seconds = elapsed_now
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=current_physical_turn_id or logical_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break
            else:
                notification = await raw_client.next_goal_notification(goal_state)

            payload: object = notification.payload

            if isinstance(payload, TurnStartedNotification):
                saw_goal_started = True
                current_physical_turn_id = payload.turn.id
                active_run.current_turn_id = payload.turn.id
                delta_chunks.clear()
                continue

            if isinstance(payload, ThreadGoalClearedNotification):
                if not saw_goal_started:
                    continue
                goal_status = GoalStatus.CLEARED
                mapped = map_codex_notification(
                    notification,
                    default_session_id=session_id,
                    default_turn_id=current_physical_turn_id or logical_turn_id,
                    latest_usage=runtime.get_session_usage(session_id),
                    goal_id=goal_id,
                    turns_completed=turns_completed,
                    max_turns=goal_spec.max_turns,
                )
                await apply_mapped_notification(
                    runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
                )
                for event in mapped.events:
                    await dispatch_event(on_event, event)
                if current_physical_turn_id is None:
                    break
                continue

            if isinstance(payload, ThreadGoalUpdatedNotification):
                saw_goal_started = True
                goal_status = map_goal_status(payload.goal.status)
                tokens_used = int(payload.goal.tokens_used)
                token_budget = payload.goal.token_budget
                time_used_seconds = int(payload.goal.time_used_seconds)
                mapped = map_codex_notification(
                    notification,
                    default_session_id=session_id,
                    default_turn_id=current_physical_turn_id or logical_turn_id,
                    latest_usage=runtime.get_session_usage(session_id),
                    goal_id=goal_id,
                    turns_completed=turns_completed,
                    max_turns=goal_spec.max_turns,
                )
                await apply_mapped_notification(
                    runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
                )
                for event in mapped.events:
                    await dispatch_event(on_event, event)
                if (
                    current_physical_turn_id is None
                    and has_completed_turn
                    and goal_status in TERMINAL_GOAL_STATUSES
                ):
                    break
                continue

            if isinstance(payload, TurnCompletedNotification):
                saw_goal_started = True
                turns_completed += 1
                has_completed_turn = True
                last_completed_turn_id = payload.turn.id
                current_physical_turn_id = None
                active_run.current_turn_id = None
                final_turn_status = map_turn_status(payload.turn.status)
                if payload.turn.status == SdkTurnStatus.failed:
                    raw_goal_err = (
                        payload.turn.error.message
                        if payload.turn.error is not None
                        else "Codex goal turn failed"
                    )
                    last_error = scrub_runtime_text(
                        raw_goal_err,
                        runtime.config.endpoint_api_key,
                        metadata=request.metadata,
                    )
                    await dispatch_event(
                        on_event,
                        ErrorEvent(
                            session_id=session_id,
                            message=last_error,
                            turn_id=payload.turn.id,
                            severity=ErrorSeverity.ERROR,
                            recoverable=False,
                        ),
                    )

                await runtime.sync_goal_update(
                    session_id=session_id,
                    goal_id=goal_id,
                    status=goal_status,
                    tokens_used=tokens_used,
                    token_budget=token_budget,
                    turns_completed=turns_completed,
                    time_used_seconds=time_used_seconds,
                    last_turn_id=last_completed_turn_id,
                )

                if active_run.interrupt_requested and goal_status == GoalStatus.ACTIVE:
                    goal_status = GoalStatus.PAUSED
                    guardrail_detail = "Goal interrupted by user"
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=last_completed_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break

                if (
                    goal_spec.max_turns is not None
                    and turns_completed >= goal_spec.max_turns
                    and goal_status == GoalStatus.ACTIVE
                ):
                    guardrail_detail = (
                        f"Goal reached max_turns ({goal_spec.max_turns}); paused"
                    )
                    try:
                        await raw_client.pause_goal(session_id)
                    except Exception as exc:
                        logger.warning(
                            "Failed to pause Codex goal %s after reaching max_turns: %s",
                            session_id,
                            scrub_runtime_text(
                                str(exc) or type(exc).__name__,
                                runtime.config.endpoint_api_key,
                                metadata=request.metadata,
                            ),
                        )
                    goal_status = GoalStatus.PAUSED
                    await _emit_paused_goal(
                        runtime,
                        on_event=on_event,
                        session_id=session_id,
                        goal_id=goal_id,
                        objective=goal_spec.objective,
                        turn_id=last_completed_turn_id,
                        tokens_used=tokens_used,
                        token_budget=token_budget,
                        time_used_seconds=time_used_seconds,
                        turns_completed=turns_completed,
                        max_turns=goal_spec.max_turns,
                        detail=guardrail_detail,
                    )
                    break

                if goal_status in TERMINAL_GOAL_STATUSES:
                    break
                continue

            if not usage_tracker.accept(payload):
                continue
            mapped = map_codex_notification(
                notification,
                default_session_id=session_id,
                default_turn_id=current_physical_turn_id or logical_turn_id,
                latest_usage=runtime.get_session_usage(session_id),
                goal_id=goal_id,
                turns_completed=turns_completed,
                max_turns=goal_spec.max_turns,
            )
            await apply_mapped_notification(
                runtime, mapped, goal_id=goal_id, turns_completed=turns_completed
            )
            if mapped.final_text is not None:
                final_text = mapped.final_text
            if mapped.assistant_delta:
                delta_chunks.append(mapped.assistant_delta)
            for event in mapped.events:
                await dispatch_event(on_event, event)
    except _GoalStreamClosed:
        if active_run.interrupt_requested and goal_status == GoalStatus.ACTIVE:
            goal_status = GoalStatus.PAUSED
            final_turn_status = TurnStatus.INTERRUPTED
    except Exception as exc:
        final_turn_status = TurnStatus.FAILED
        goal_status = GoalStatus.FAILED
        last_error = scrub_runtime_text(
            str(exc) or type(exc).__name__,
            runtime.config.endpoint_api_key,
            metadata=request.metadata,
        )
        await dispatch_event(
            on_event,
            ErrorEvent(
                session_id=session_id,
                message=last_error,
                turn_id=current_physical_turn_id or logical_turn_id,
                severity=ErrorSeverity.ERROR,
                recoverable=False,
            ),
        )
    finally:
        _cleanup_goal_state(raw_client, goal_state)
        async with runtime.runs_lock:
            if runtime.active_runs.get(workspace_key) is active_run:
                runtime.active_runs.pop(workspace_key, None)
            if runtime.active_goals.get(session_id) is active_run:
                runtime.active_goals.pop(session_id, None)
            if runtime.active_sessions.get(session_id) is active_run:
                runtime.active_sessions.pop(session_id, None)
            runtime.fail_compact_waiters_for_session(
                session_id,
                "活跃运行已结束，未收到上下文压缩确认通知",
            )

    if runtime.goal_store is not None:
        if goal_status == GoalStatus.CLEARED:
            await runtime.goal_store.aclear_goal(
                session_id, detail=guardrail_detail or last_error
            )
        else:
            await runtime.goal_store.aupdate_progress(
                goal_id,
                status=goal_status,
                tokens_used=tokens_used,
                token_budget=token_budget,
                turns_completed=turns_completed,
                time_used_seconds=time_used_seconds,
                last_turn_id=last_completed_turn_id or logical_turn_id,
                detail=guardrail_detail or last_error,
            )

    result = TurnResult(
        engine_id="codex",
        session_id=session_id,
        turn_id=logical_turn_id,
        status=final_turn_status,
        final_text=final_text or "".join(delta_chunks),
        usage=runtime.get_session_usage(session_id),
        context_usage=runtime.get_session_usage(session_id),
        goal_status=goal_status,
        error=last_error,
        started_at=started_at,
        completed_at=time.time(),
        metadata={
            "goal_id": goal_id,
            "turns_completed": turns_completed,
            "tokens_used": tokens_used,
            "token_budget": token_budget,
            "time_used_seconds": time_used_seconds,
        },
    )
    await dispatch_event(
        on_event,
        TurnCompletedEvent(
            session_id=session_id, result=result, turn_id=logical_turn_id
        ),
    )
    return result
