"""Codex runtime controls: steer, interrupt, pause and compact."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from openai_codex import CodexError
from openai_codex._goal import _GoalStreamClosed
from openai_codex.generated.v2_all import (
    ContextCompactedNotification,
    ContextCompactionThreadItem,
    ItemCompletedNotification,
    ThreadTokenUsageUpdatedNotification,
    TurnCompletedNotification,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from ..storage.sanitize import redact_secret_patterns
from ._codex_runtime import (
    CodexRuntimeState,
)
from .codex_events import (
    breakdown_to_token_usage,
    build_turn_inputs,
    classify_steer_error,
    inputs_to_wire,
    map_goal_status,
    unwrap_thread_item,
)
from .protocol import (
    CompactOutcome,
    CompactResult,
    EventCallback,
    GoalStateEvent,
    GoalStatus,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    dispatch_event,
)

logger = logging.getLogger(__name__)


async def _stop_goal_for_guardrail(
    raw_client: Any, session_id: str, goal_state: Any
) -> None:
    cancel_fn = getattr(raw_client, "cancel_goal_operation", None)
    if callable(cancel_fn):
        try:
            await cancel_fn(goal_state)
            return
        except Exception as exc:
            logger.warning(
                "cancel_goal_operation failed during guardrail stop for %s: %s",
                session_id,
                redact_secret_patterns(str(exc) or type(exc).__name__),
            )
    try:
        await raw_client.pause_goal(session_id)
    except Exception as exc:
        logger.warning(
            "pause_goal failed during guardrail stop for %s: %s",
            session_id,
            redact_secret_patterns(str(exc) or type(exc).__name__),
        )


def _cleanup_goal_state(raw_client: Any, goal_state: Any) -> None:
    finish_fn = getattr(goal_state, "finish", None)
    if callable(finish_fn):
        finish_fn()
    wake_fn = getattr(goal_state, "wake_notification_reader", None)
    if callable(wake_fn):
        wake_fn()
    unregister_fn = getattr(raw_client, "unregister_goal_operation", None)
    if callable(unregister_fn):
        unregister_fn(goal_state)


async def _emit_paused_goal(
    runtime: CodexRuntimeState,
    *,
    on_event: EventCallback | None,
    session_id: str,
    goal_id: str,
    objective: str,
    turn_id: str | None,
    tokens_used: int,
    token_budget: int | None,
    time_used_seconds: int,
    turns_completed: int,
    max_turns: int | None,
    detail: str,
) -> None:
    await runtime.sync_goal_update(
        session_id=session_id,
        goal_id=goal_id,
        status=GoalStatus.PAUSED,
        tokens_used=tokens_used,
        token_budget=token_budget,
        turns_completed=turns_completed,
        time_used_seconds=time_used_seconds,
        last_turn_id=turn_id,
        detail=detail,
    )
    await dispatch_event(
        on_event,
        GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.PAUSED,
            turn_id=turn_id,
            objective=objective,
            goal_id=goal_id,
            tokens_used=tokens_used,
            token_budget=token_budget,
            time_used_seconds=time_used_seconds,
            turns_completed=turns_completed,
            max_turns=max_turns,
            detail=detail,
        ),
    )


async def execute_steer(
    runtime: CodexRuntimeState,
    *,
    raw_client_getter: Any,
    request: SteerRequest,
) -> SteerResult:
    """Inject a mid-turn steering instruction into an active Codex turn or goal."""
    async with runtime.runs_lock:
        active_run = runtime.active_runs.get(request.workspace_key)
        if active_run is None or (
            request.session_id and active_run.session_id != request.session_id
        ):
            active_run = runtime.active_sessions.get(request.session_id)

    if active_run is None:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="No active Codex turn for this workspace or session.",
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    inputs = build_turn_inputs(request.instruction, request.attachments)

    if active_run.kind == "turn" and active_run.handle is not None:
        target_turn_id = request.turn_id or str(
            getattr(active_run.handle, "id", active_run.turn_id)
        )
        try:
            response = await active_run.handle.steer(inputs)
            steered_turn_id = str(getattr(response, "turn_id", target_turn_id))
            return SteerResult(
                outcome=SteerOutcome.INJECTED,
                detail="Steer instruction injected into active Codex turn.",
                session_id=active_run.session_id,
                turn_id=steered_turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )
        except Exception as exc:
            return classify_steer_error(
                exc, session_id=active_run.session_id, turn_id=target_turn_id
            )

    physical_turn_id = request.turn_id or active_run.current_turn_id
    if physical_turn_id is None and active_run.goal_state is not None:
        current_turn_fn = getattr(active_run.goal_state, "current_turn", None)
        if callable(current_turn_fn):
            candidate = current_turn_fn()
            if isinstance(candidate, str) and candidate:
                physical_turn_id = candidate

    if not physical_turn_id:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="Active goal is between physical turns; no steerable turn is currently running.",
            session_id=active_run.session_id,
            turn_id=None,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    try:
        raw_client = raw_client_getter()
        response = await raw_client.turn_steer(
            active_run.session_id,
            physical_turn_id,
            inputs_to_wire(inputs),
        )
        steered_turn_id = str(getattr(response, "turn_id", physical_turn_id))
        return SteerResult(
            outcome=SteerOutcome.INJECTED,
            detail="Steer instruction injected into active Codex goal turn.",
            session_id=active_run.session_id,
            turn_id=steered_turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )
    except Exception as exc:
        return classify_steer_error(
            exc, session_id=active_run.session_id, turn_id=physical_turn_id
        )


async def execute_interrupt(
    runtime: CodexRuntimeState,
    *,
    raw_client_getter: Any,
    workspace_key: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> bool:
    """Interrupt the active turn or goal running in ``workspace_key``."""
    async with runtime.runs_lock:
        active_run = runtime.active_runs.get(workspace_key)
        if active_run is None and session_id is not None:
            active_run = runtime.active_sessions.get(session_id)
        if active_run is None:
            return False
        if (
            turn_id is not None
            and active_run.turn_id != turn_id
            and active_run.current_turn_id != turn_id
        ):
            return False
        active_run.interrupt_requested = True

    if active_run.kind == "turn" and active_run.handle is not None:
        await active_run.handle.interrupt()
        return True

    if active_run.kind == "goal":
        raw_client = raw_client_getter()
        cancel_fn = getattr(raw_client, "cancel_goal_operation", None)
        if active_run.goal_state is not None and callable(cancel_fn):
            await cancel_fn(active_run.goal_state)
        else:
            try:
                await raw_client.pause_goal(active_run.session_id)
            finally:
                if active_run.current_turn_id:
                    await raw_client.turn_interrupt(
                        active_run.session_id, active_run.current_turn_id
                    )
        return True

    return False


async def execute_pause_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
) -> GoalStateEvent:
    """Pause a persisted Codex ``ThreadGoal`` via ``thread/goal/set`` and sync ``GoalStore``."""
    response = await raw_client.pause_goal(session_id)
    goal = getattr(response, "goal", None)
    if goal is not None:
        status = map_goal_status(goal.status)
        objective: str | None = goal.objective
        tokens_used: int | None = int(goal.tokens_used)
        token_budget: int | None = goal.token_budget
        time_used_seconds: int | None = int(goal.time_used_seconds)
    else:
        status = GoalStatus.PAUSED
        objective = None
        tokens_used = None
        token_budget = None
        time_used_seconds = None

    goal_id = await runtime.sync_goal_update(
        session_id=session_id,
        goal_id=None,
        status=status,
        tokens_used=tokens_used,
        token_budget=token_budget,
        time_used_seconds=time_used_seconds,
    )
    return GoalStateEvent(
        session_id=session_id,
        status=status,
        objective=objective,
        goal_id=goal_id,
        tokens_used=tokens_used,
        token_budget=token_budget,
        time_used_seconds=time_used_seconds,
    )


async def execute_clear_goal(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
) -> GoalStateEvent:
    """Clear a persisted Codex ``ThreadGoal`` via ``thread/goal/clear`` and sync ``GoalStore``."""
    response = await raw_client.thread_goal_clear(session_id)
    cleared = bool(getattr(response, "cleared", True))
    detail = "Goal cleared" if cleared else "No persisted goal to clear"
    goal_id = await runtime.sync_goal_clear(session_id=session_id, detail=detail)
    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.CLEARED,
        goal_id=goal_id,
        detail=detail,
    )


_COMPACT_POST_ITEM_GRACE_SECONDS: float = 1.0


async def _wait_for_idle_compact(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    goal_state: Any,
    session_id: str,
    timeout: float,
) -> CompactResult:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    saw_compaction_item = False
    saw_usage = False
    grace_deadline: float | None = None

    def _compacted() -> CompactResult:
        if not saw_usage:
            runtime.clear_session_usage(session_id)
        return CompactResult(
            outcome=CompactOutcome.COMPACTED,
            detail="Context compacted",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )

    while True:
        now = loop.time()
        remaining = deadline - now
        if grace_deadline is not None:
            grace_remaining = grace_deadline - now
            if grace_remaining <= 0:
                return _compacted()
            wait_timeout = min(remaining, grace_remaining)
        else:
            wait_timeout = remaining

        if wait_timeout <= 0:
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        try:
            notification = await asyncio.wait_for(
                raw_client.next_goal_notification(goal_state),
                timeout=wait_timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        except _GoalStreamClosed:
            if saw_compaction_item:
                return _compacted()
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail="Compaction event stream closed before confirmation",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )

        payload: object = notification.payload
        if (
            isinstance(payload, ThreadTokenUsageUpdatedNotification)
            and payload.thread_id == session_id
        ):
            saw_usage = True
            window = payload.token_usage.model_context_window
            runtime.record_session_usage(
                session_id,
                last_usage=breakdown_to_token_usage(
                    payload.token_usage.last, context_window=window
                ),
                cumulative_usage=breakdown_to_token_usage(
                    payload.token_usage.total, context_window=window
                ),
            )
            continue

        if (
            isinstance(payload, ContextCompactedNotification)
            and payload.thread_id == session_id
        ):
            return _compacted()

        if (
            isinstance(payload, ItemCompletedNotification)
            and payload.thread_id == session_id
            and isinstance(unwrap_thread_item(payload.item), ContextCompactionThreadItem)
        ):
            saw_compaction_item = True
            if grace_deadline is None:
                grace_deadline = loop.time() + max(0.0, float(_COMPACT_POST_ITEM_GRACE_SECONDS))
            continue

        if (
            isinstance(payload, TurnCompletedNotification)
            and payload.thread_id == session_id
        ):
            if payload.turn.status == SdkTurnStatus.failed:
                err = (
                    payload.turn.error.message
                    if payload.turn.error is not None
                    else "Compaction turn failed"
                )
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail=err,
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            if payload.turn.status == SdkTurnStatus.interrupted:
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail="Context compaction interrupted",
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            if payload.turn.status == SdkTurnStatus.completed:
                return _compacted()


async def execute_compact(
    runtime: CodexRuntimeState,
    *,
    raw_client: Any,
    session_id: str,
    ensure_session: Callable[[bool], Awaitable[None]] | None = None,
) -> CompactResult:
    """Trigger native ``thread/compact/start`` and wait via event routing for confirmation."""
    timeout = max(0.05, float(runtime.config.compact_timeout_seconds))
    loop = asyncio.get_running_loop()

    goal_waiter: asyncio.Future[CompactResult] | None = None
    existing_inflight: asyncio.Future[CompactResult] | None = None
    owned_inflight: asyncio.Future[CompactResult] | None = None

    async with runtime.runs_lock:
        active_run = runtime.active_sessions.get(session_id)
        if active_run is not None:
            if active_run.kind == "turn":
                return CompactResult(
                    outcome=CompactOutcome.FAILED,
                    detail="当前会话有运行中的普通轮次，请等待本轮结束或先 /stop 后再执行 /compact。",
                    session_id=session_id,
                    usage=runtime.get_session_usage(session_id),
                    auto_compact_enabled=True,
                )
            goal_waiter = loop.create_future()
            runtime.compact_waiters.setdefault(session_id, []).append(goal_waiter)
        else:
            existing = runtime.inflight_compacts.get(session_id)
            if existing is not None and not existing.done():
                existing_inflight = existing
            else:
                owned_inflight = loop.create_future()
                runtime.inflight_compacts[session_id] = owned_inflight

    if goal_waiter is not None:
        try:
            await raw_client.thread_compact(session_id)
            return await asyncio.wait_for(goal_waiter, timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        except Exception as exc:
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction failed: {exc}",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        finally:
            async with runtime.runs_lock:
                waiters = runtime.compact_waiters.get(session_id)
                if waiters is not None:
                    with contextlib.suppress(ValueError):
                        waiters.remove(goal_waiter)
                    if not waiters:
                        runtime.compact_waiters.pop(session_id, None)

    if existing_inflight is not None:
        try:
            return await asyncio.wait_for(
                asyncio.shield(existing_inflight), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            return CompactResult(
                outcome=CompactOutcome.FAILED,
                detail=f"Context compaction timed out after {timeout:.1f}s",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )

    assert owned_inflight is not None
    goal_state: Any | None = None
    result: CompactResult | None = None
    try:
        if ensure_session is not None:
            await ensure_session(False)
        goal_state = raw_client.register_goal_operation(session_id)
        try:
            await raw_client.thread_compact(session_id)
        except CodexError as exc:
            if ensure_session is None or "thread not found" not in str(exc).lower():
                raise
            _cleanup_goal_state(raw_client, goal_state)
            goal_state = None
            await ensure_session(True)
            goal_state = raw_client.register_goal_operation(session_id)
            await raw_client.thread_compact(session_id)
        result = await _wait_for_idle_compact(
            runtime,
            raw_client=raw_client,
            goal_state=goal_state,
            session_id=session_id,
            timeout=timeout,
        )
    except CodexError as exc:
        result = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=f"Context compaction RPC error: {exc}",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
    except Exception as exc:
        result = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=f"Context compaction failed: {exc}",
            session_id=session_id,
            usage=runtime.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
    finally:
        if goal_state is not None:
            _cleanup_goal_state(raw_client, goal_state)
        final_result = (
            result
            if result is not None
            else CompactResult(
                outcome=CompactOutcome.FAILED,
                detail="Context compaction cancelled",
                session_id=session_id,
                usage=runtime.get_session_usage(session_id),
                auto_compact_enabled=True,
            )
        )
        async with runtime.runs_lock:
            if runtime.inflight_compacts.get(session_id) is owned_inflight:
                runtime.inflight_compacts.pop(session_id, None)
        if not owned_inflight.done():
            owned_inflight.set_result(final_result)
    return final_result
