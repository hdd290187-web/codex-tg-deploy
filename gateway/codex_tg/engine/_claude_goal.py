"""Advance Claude goals and enforce task budgets."""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Mapping
from typing import Any

from ..storage.goals import GoalRecord
from ..storage.sanitize import sanitize_engine_goal_metadata
from ._claude_command import (
    build_goal_continuation_prompt,
    build_goal_instructions,
)
from ._claude_runtime import (
    GOAL_BLOCKED_MARKER,
    GOAL_COMPLETE_MARKER,
    ClaudeRuntimeState,
    GoalContext,
    build_goal_event,
)
from ._claude_turn import (
    execute_claude_turn,
)
from .claude_ops import (
    interrupt_active_work,
)
from .claude_parser import opt_int, opt_str
from .protocol import (
    EventCallback,
    GoalSpec,
    GoalStatus,
    TokenUsage,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    dispatch_event,
)


async def persist_goal_progress(
    state: ClaudeRuntimeState,
    goal_ctx: GoalContext,
    *,
    chat_id: int,
    topic_id: int | None,
    status: GoalStatus,
    detail: str | None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    goal_ctx.status = status
    state.session_goals[goal_ctx.session_id] = goal_ctx
    if state.goal_store is None:
        return
    safe_metadata = (
        sanitize_engine_goal_metadata(metadata) or {}
        if metadata is not None
        else None
    )
    await state.goal_store.aupsert_goal(
        goal_ctx.goal_id,
        goal_ctx.workspace_key,
        chat_id,
        "claude",
        goal_ctx.session_id,
        goal_ctx.objective,
        status=status,
        topic_id=topic_id,
        tokens_used=goal_ctx.tokens_used,
        token_budget=goal_ctx.token_budget,
        max_turns=goal_ctx.max_turns,
        turns_completed=goal_ctx.turns_completed,
        max_budget_usd=goal_ctx.max_budget_usd,
        cost_usd=goal_ctx.cost_usd,
        time_used_seconds=goal_ctx.time_used_seconds,
        max_runtime_seconds=goal_ctx.max_runtime_seconds,
        last_turn_id=goal_ctx.last_turn_id,
        detail=detail,
        metadata=safe_metadata,
    )


def check_goal_guardrails(
    goal_ctx: GoalContext,
    *,
    check_max_turns: bool = True,
) -> str | None:
    if goal_ctx.token_budget is not None and goal_ctx.tokens_used >= goal_ctx.token_budget:
        return f"已达到 Token 预算护栏（{goal_ctx.tokens_used}/{goal_ctx.token_budget}）"
    if goal_ctx.max_budget_usd is not None and goal_ctx.cost_usd >= goal_ctx.max_budget_usd:
        return (
            f"已达到费用预算护栏（${goal_ctx.cost_usd:.4f}/${goal_ctx.max_budget_usd:.4f}）"
        )
    if (
        goal_ctx.max_runtime_seconds is not None
        and goal_ctx.time_used_seconds >= goal_ctx.max_runtime_seconds
    ):
        return (
            f"已达到最大运行时间护栏"
            f"（{goal_ctx.time_used_seconds}s/{goal_ctx.max_runtime_seconds}s）"
        )
    if check_max_turns and goal_ctx.turns_completed >= goal_ctx.max_turns:
        return f"已达到最大轮次护栏（{goal_ctx.turns_completed}/{goal_ctx.max_turns}）"
    return None


async def run_claude_goal(
    state: ClaudeRuntimeState,
    request: TurnRequest,
    *,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute Claude Code continuous ``/goal`` loop with guardrails and persistence."""
    started_at = time.time()
    started_mono = time.monotonic()
    session_id = request.session.session_id
    spec = request.goal or GoalSpec(objective=request.prompt)
    goal_id = spec.goal_id or f"goal-{uuid.uuid4().hex[:12]}"
    max_turns = (
        spec.max_turns if spec.max_turns is not None else state.config.default_goal_max_turns
    )
    if max_turns <= 0:
        raise ValueError(f"goal max_turns must be positive, got {max_turns}")

    chat_id = (
        opt_int(
            request.metadata.get("chat_id")
            if "chat_id" in request.metadata
            else request.session.metadata.get("chat_id")
        )
        or 0
    )
    topic_id = opt_int(
        request.metadata.get("topic_id")
        if "topic_id" in request.metadata
        else request.session.metadata.get("topic_id")
    )

    existing_record: GoalRecord | None = None
    if state.goal_store is not None:
        existing_record = await state.goal_store.aget_goal(goal_id)

    prior_time_used = existing_record.time_used_seconds if existing_record is not None else 0
    goal_ctx = GoalContext(
        goal_id=goal_id,
        workspace_key=request.workspace_key,
        session_id=session_id,
        objective=spec.objective,
        max_turns=max_turns,
        token_budget=spec.token_budget,
        max_budget_usd=spec.max_budget_usd,
        max_runtime_seconds=spec.max_runtime_seconds,
        status=GoalStatus.ACTIVE,
        turns_completed=existing_record.turns_completed if existing_record is not None else 0,
        tokens_used=existing_record.tokens_used if existing_record is not None else 0,
        cost_usd=existing_record.cost_usd if existing_record is not None else 0.0,
        time_used_seconds=prior_time_used,
        last_turn_id=existing_record.last_turn_id if existing_record is not None else None,
    )

    state.active_goals[session_id] = goal_ctx
    state.session_goals[session_id] = goal_ctx

    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    total_cache_create_tokens = 0
    last_final_text = ""
    base_dev_instructions = (
        request.developer_instructions
        if request.developer_instructions is not None
        else opt_str(request.session.metadata.get("developer_instructions"))
    )
    goal_dev_instructions = build_goal_instructions(
        spec.objective,
        base_instructions=base_dev_instructions,
    )

    def _build_cumulative_usage() -> TokenUsage | None:
        if (
            goal_ctx.tokens_used == 0
            and goal_ctx.cost_usd == 0.0
            and total_input_tokens == 0
            and total_output_tokens == 0
        ):
            return state.session_usage.get(session_id)
        return TokenUsage(
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            cached_input_tokens=total_cached_tokens,
            cache_creation_input_tokens=total_cache_create_tokens,
            total_tokens=goal_ctx.tokens_used,
            context_window=state.session_context_windows.get(session_id),
            total_cost_usd=goal_ctx.cost_usd if goal_ctx.cost_usd > 0 else None,
        )

    async def _finalize(
        *,
        turn_status: TurnStatus,
        goal_status: GoalStatus,
        detail: str,
        error: str | None = None,
        min_time_used_seconds: int | None = None,
    ) -> TurnResult:
        computed_time = prior_time_used + int(max(0.0, time.monotonic() - started_mono))
        goal_ctx.time_used_seconds = (
            max(computed_time, min_time_used_seconds)
            if min_time_used_seconds is not None
            else computed_time
        )
        await persist_goal_progress(
            state,
            goal_ctx,
            chat_id=chat_id,
            topic_id=topic_id,
            status=goal_status,
            detail=detail,
        )
        await dispatch_event(
            on_event,
            build_goal_event(goal_ctx, status=goal_status, detail=detail),
        )
        final_turn_id = goal_ctx.last_turn_id or f"goal-{uuid.uuid4().hex[:12]}"
        result = TurnResult(
            engine_id="claude",
            session_id=session_id,
            turn_id=final_turn_id,
            status=turn_status,
            final_text=last_final_text,
            usage=_build_cumulative_usage(),
            context_usage=state.session_usage.get(session_id),
            goal_status=goal_status,
            error=error,
            started_at=started_at,
            completed_at=time.time(),
            metadata={
                "goal_id": goal_id,
                "turns_completed": goal_ctx.turns_completed,
                "max_turns": goal_ctx.max_turns,
                "detail": detail,
            },
        )
        await dispatch_event(
            on_event,
            TurnCompletedEvent(
                session_id=session_id,
                result=result,
                turn_id=final_turn_id,
            ),
        )
        return result

    try:
        safe_goal_metadata = sanitize_engine_goal_metadata(request.metadata)
        await persist_goal_progress(
            state,
            goal_ctx,
            chat_id=chat_id,
            topic_id=topic_id,
            status=GoalStatus.ACTIVE,
            detail="已启动 Claude /goal 持续推进。",
            metadata=safe_goal_metadata,
        )
        await dispatch_event(
            on_event,
            build_goal_event(
                goal_ctx,
                status=GoalStatus.ACTIVE,
                detail="已启动 Claude /goal 持续推进。",
            ),
        )

        iteration = 0
        while True:
            elapsed_float = prior_time_used + max(0.0, time.monotonic() - started_mono)
            goal_ctx.time_used_seconds = int(elapsed_float)
            if goal_ctx.is_clear_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.CLEARED,
                    detail="目标已被清除。",
                )
            if goal_ctx.is_pause_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.PAUSED,
                    detail="目标已暂停。",
                )

            pre_limit = check_goal_guardrails(goal_ctx, check_max_turns=True)
            if pre_limit is not None:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BUDGET_LIMITED,
                    detail=pre_limit,
                )

            remaining_runtime: float | None = None
            if spec.max_runtime_seconds is not None:
                remaining_runtime = float(spec.max_runtime_seconds) - elapsed_float
                if remaining_runtime <= 0.0:
                    return await _finalize(
                        turn_status=TurnStatus.INTERRUPTED,
                        goal_status=GoalStatus.BUDGET_LIMITED,
                        detail=(
                            f"已达到最大运行时间护栏"
                            f"（{spec.max_runtime_seconds}s/{spec.max_runtime_seconds}s）"
                        ),
                        min_time_used_seconds=spec.max_runtime_seconds,
                    )

            iteration += 1
            next_turn_number = goal_ctx.turns_completed + 1
            if iteration == 1 and goal_ctx.turns_completed == 0:
                step_prompt = request.prompt
                step_attachments = request.attachments
            else:
                step_prompt = build_goal_continuation_prompt(
                    spec.objective,
                    turn_index=next_turn_number,
                    max_turns=goal_ctx.max_turns,
                    previous_summary=last_final_text,
                )
                step_attachments = ()

            step_request = TurnRequest(
                session=request.session,
                prompt=step_prompt,
                workspace_key=request.workspace_key,
                model=request.model,
                effort=request.effort,
                attachments=step_attachments,
                goal=spec,
                developer_instructions=goal_dev_instructions,
                metadata=request.metadata,
            )

            if remaining_runtime is not None and spec.max_runtime_seconds is not None:
                turn_task: asyncio.Task[TurnResult] = asyncio.create_task(
                    execute_claude_turn(
                        state,
                        step_request,
                        on_event=on_event,
                        emit_turn_completed=False,
                        force_auto_compact=True,
                    )
                )
                try:
                    turn_result = await asyncio.wait_for(
                        asyncio.shield(turn_task),
                        timeout=remaining_runtime,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    await interrupt_active_work(
                        state,
                        request.workspace_key,
                        session_id=session_id,
                    )
                    with contextlib.suppress(
                        asyncio.TimeoutError, TimeoutError, asyncio.CancelledError
                    ):
                        await asyncio.wait_for(turn_task, timeout=5.0)
                    if not turn_task.done():
                        turn_task.cancel()
                        await asyncio.gather(turn_task, return_exceptions=True)
                    elif not turn_task.cancelled() and turn_task.exception() is None:
                        partial = turn_task.result()
                        goal_ctx.last_turn_id = partial.turn_id
                        if partial.final_text:
                            last_final_text = partial.final_text
                        if partial.usage is not None:
                            goal_ctx.tokens_used += partial.usage.effective_total_tokens
                            total_input_tokens += partial.usage.input_tokens
                            total_output_tokens += partial.usage.output_tokens
                            total_cached_tokens += partial.usage.cached_input_tokens
                            total_cache_create_tokens += (
                                partial.usage.cache_creation_input_tokens
                            )
                            if partial.usage.total_cost_usd is not None:
                                goal_ctx.cost_usd += partial.usage.total_cost_usd
                    effective_used = max(
                        spec.max_runtime_seconds,
                        prior_time_used + int(max(0.0, time.monotonic() - started_mono)),
                    )
                    return await _finalize(
                        turn_status=TurnStatus.INTERRUPTED,
                        goal_status=GoalStatus.BUDGET_LIMITED,
                        detail=(
                            f"单轮执行超出最大运行时间护栏"
                            f"（{effective_used}s/{spec.max_runtime_seconds}s），已中止子进程。"
                        ),
                        min_time_used_seconds=spec.max_runtime_seconds,
                    )
                except BaseException:
                    await interrupt_active_work(
                        state,
                        request.workspace_key,
                        session_id=session_id,
                    )
                    if not turn_task.done():
                        turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
            else:
                turn_result = await execute_claude_turn(
                    state,
                    step_request,
                    on_event=on_event,
                    emit_turn_completed=False,
                    force_auto_compact=True,
                )

            goal_ctx.last_turn_id = turn_result.turn_id
            if turn_result.final_text:
                last_final_text = turn_result.final_text
            goal_ctx.time_used_seconds = prior_time_used + int(
                max(0.0, time.monotonic() - started_mono)
            )

            if turn_result.usage is not None:
                goal_ctx.tokens_used += turn_result.usage.effective_total_tokens
                total_input_tokens += turn_result.usage.input_tokens
                total_output_tokens += turn_result.usage.output_tokens
                total_cached_tokens += turn_result.usage.cached_input_tokens
                total_cache_create_tokens += turn_result.usage.cache_creation_input_tokens
                if turn_result.usage.total_cost_usd is not None:
                    goal_ctx.cost_usd += turn_result.usage.total_cost_usd

            if goal_ctx.is_clear_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.CLEARED,
                    detail="目标已被清除。",
                )
            if (
                turn_result.status == TurnStatus.INTERRUPTED
                or goal_ctx.is_pause_requested()
            ):
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.PAUSED,
                    detail="收到中断或暂停指令，目标已暂停。",
                )
            if turn_result.status == TurnStatus.FAILED:
                err = turn_result.error or "Claude /goal 推进轮次执行失败"
                return await _finalize(
                    turn_status=TurnStatus.FAILED,
                    goal_status=GoalStatus.FAILED,
                    detail=err,
                    error=err,
                )

            goal_ctx.turns_completed += 1

            if GOAL_COMPLETE_MARKER in turn_result.final_text:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.COMPLETED,
                    detail=f"目标已完成（共推进 {goal_ctx.turns_completed} 轮）。",
                )
            if GOAL_BLOCKED_MARKER in turn_result.final_text:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BLOCKED,
                    detail=f"目标在第 {goal_ctx.turns_completed} 轮进入阻塞状态，等待用户处理。",
                )

            post_limit = check_goal_guardrails(goal_ctx, check_max_turns=True)
            if post_limit is not None:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BUDGET_LIMITED,
                    detail=post_limit,
                )

            progress_detail = (
                f"已完成第 {goal_ctx.turns_completed}/{goal_ctx.max_turns} 轮推进，继续下一轮。"
            )
            await persist_goal_progress(
                state,
                goal_ctx,
                chat_id=chat_id,
                topic_id=topic_id,
                status=GoalStatus.ACTIVE,
                detail=progress_detail,
            )
            await dispatch_event(
                on_event,
                build_goal_event(
                    goal_ctx,
                    status=GoalStatus.ACTIVE,
                    detail=progress_detail,
                ),
            )
    finally:
        if state.active_goals.get(session_id) is goal_ctx:
            state.active_goals.pop(session_id, None)
