"""Claude process lifecycle, live steer and interruption."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from typing import Any

from ..storage.goals import GoalRecord
from ._claude_command import (
    build_user_content,
)
from ._claude_runtime import (
    ActiveTurn,
    ClaudeRuntimeState,
    SubprocessProtocol,
    build_goal_event,
)
from .protocol import (
    GoalStateEvent,
    GoalStatus,
    SteerOutcome,
    SteerRequest,
    SteerResult,
)


async def default_process_factory(*args: str, **kwargs: Any) -> SubprocessProtocol:
    return await asyncio.create_subprocess_exec(*args, **kwargs)


async def terminate_process(proc: SubprocessProtocol | None) -> None:
    """Gracefully terminate a child subprocess across POSIX and Windows."""
    if proc is None or proc.returncode is not None:
        return
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if (
        os.name == "posix"
        and callable(killpg)
        and isinstance(proc, asyncio.subprocess.Process)
        and proc.pid > 0
    ):
        sent_pg_term = False
        try:
            killpg(proc.pid, signal.SIGTERM)
            sent_pg_term = True
        except (ProcessLookupError, PermissionError, OSError):
            pass
        if not sent_pg_term and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                proc.terminate()
        if proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=3.0)
        if proc.returncode is None:
            sent_pg_kill = False
            if sigkill is not None:
                try:
                    killpg(proc.pid, sigkill)
                    sent_pg_kill = True
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if not sent_pg_kill and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    proc.kill()
            if proc.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
        return

    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=3.0)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.kill()
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=3.0)


async def close_turn_stdin(active: ActiveTurn) -> None:
    async with active.stdin_lock:
        if active.stdin_closed:
            return
        active.stdin_closed = True
        proc = active.process
        stdin = proc.stdin if proc is not None else None
        if stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                stdin.close()


def find_active_turn(
    state: ClaudeRuntimeState,
    *,
    workspace_key: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> ActiveTurn | None:
    if session_id:
        candidate = state.active_turns.get(session_id)
        if candidate is not None and (turn_id is None or candidate.turn_id == turn_id):
            return candidate
        return None
    for candidate in state.active_turns.values():
        if candidate.workspace_key != workspace_key:
            continue
        if turn_id is not None and candidate.turn_id != turn_id:
            continue
        return candidate
    return None


async def steer_active_turn(
    state: ClaudeRuntimeState,
    request: SteerRequest,
) -> SteerResult:
    """Dynamically inject a mid-turn user instruction over stream-json stdin."""
    active = find_active_turn(
        state,
        workspace_key=request.workspace_key,
        session_id=request.session_id,
        turn_id=None,
    )
    if active is None or active.completed or active.is_interrupted():
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="当前没有运行中的 Claude 轮次。",
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=False,
        )
    if request.turn_id is not None and active.turn_id != request.turn_id:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail=f"目标轮次 {request.turn_id} 未处于运行状态。",
            session_id=active.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=False,
        )

    unsupported_detail = "当前 Claude 轮次无法动态注入纠偏，建议加入下一轮排队或中断重跑。"
    async with active.stdin_lock:
        proc = active.process
        stdin = proc.stdin if proc is not None else None
        if (
            not state.config.allow_live_steer
            or not active.allow_live_steer
            or active.stdin_closed
            or proc is None
            or proc.returncode is not None
            or stdin is None
            or stdin.is_closing()
        ):
            return SteerResult(
                outcome=SteerOutcome.UNSUPPORTED,
                detail=unsupported_detail,
                session_id=active.session_id,
                turn_id=active.turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )

        content = build_user_content(request.instruction, request.attachments)
        payload = {
            "type": "user",
            "message": {"role": "user", "content": content},
            "session_id": active.session_id,
        }
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            stdin.write(encoded)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
            active.stdin_closed = True
            return SteerResult(
                outcome=SteerOutcome.UNSUPPORTED,
                detail=unsupported_detail,
                session_id=active.session_id,
                turn_id=active.turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )

    return SteerResult(
        outcome=SteerOutcome.INJECTED,
        detail="已通过 stream-json 协议向当前 Claude 轮次动态注入纠偏指令。",
        session_id=active.session_id,
        turn_id=active.turn_id,
        can_queue=False,
        can_interrupt_and_rerun=True,
    )


async def interrupt_active_work(
    state: ClaudeRuntimeState,
    workspace_key: str,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> bool:
    """Gracefully interrupt active Claude turn(s) and pause matching ``/goal`` loops."""
    interrupted_any = False

    for goal_ctx in list(state.active_goals.values()):
        if session_id is not None:
            if goal_ctx.session_id != session_id:
                continue
        elif goal_ctx.workspace_key != workspace_key:
            continue
        # last_turn_id belongs to the previous step while the next one is running.
        if turn_id is not None:
            current = state.active_turns.get(goal_ctx.session_id)
            if current is None or current.turn_id != turn_id:
                continue
        goal_ctx.request_pause()
        interrupted_any = True

    targets: list[ActiveTurn] = []
    if session_id is not None:
        found = state.active_turns.get(session_id)
        if found is not None and (turn_id is None or found.turn_id == turn_id):
            targets.append(found)
    else:
        for active in list(state.active_turns.values()):
            if active.workspace_key != workspace_key:
                continue
            if turn_id is not None and active.turn_id != turn_id:
                continue
            targets.append(active)

    for active in targets:
        active.request_interrupt()
        await close_turn_stdin(active)
        await terminate_process(active.process)
        interrupted_any = True

    return interrupted_any


async def pause_claude_goal(state: ClaudeRuntimeState, session_id: str) -> GoalStateEvent:
    """Pause an active or persisted ``/goal`` for ``session_id``."""
    active_goal = state.active_goals.get(session_id)
    if active_goal is not None:
        active_goal.request_pause()
        await interrupt_active_work(state, active_goal.workspace_key, session_id=session_id)
        if state.goal_store is not None:
            await state.goal_store.aset_status(
                active_goal.goal_id,
                GoalStatus.PAUSED,
                detail="目标已暂停。",
            )
        active_goal.status = GoalStatus.PAUSED
        return build_goal_event(active_goal, status=GoalStatus.PAUSED, detail="目标已暂停。")

    if state.goal_store is not None:
        record = await state.goal_store.aget_active_goal_for_session(
            session_id,
            include_paused=True,
        )
        if record is not None:
            updated = (
                await state.goal_store.aset_status(
                    record.goal_id,
                    GoalStatus.PAUSED,
                    detail="目标已暂停。",
                )
                or record
            )
            return GoalStateEvent(
                session_id=session_id,
                status=GoalStatus.PAUSED,
                turn_id=updated.last_turn_id,
                objective=updated.objective,
                goal_id=updated.goal_id,
                tokens_used=updated.tokens_used,
                token_budget=updated.token_budget,
                time_used_seconds=updated.time_used_seconds,
                turns_completed=updated.turns_completed,
                max_turns=updated.max_turns,
                detail="目标已暂停。",
            )

    cached = state.session_goals.get(session_id)
    if cached is not None:
        cached.status = GoalStatus.PAUSED
        return build_goal_event(cached, status=GoalStatus.PAUSED, detail="目标已暂停。")

    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.PAUSED,
        detail="当前会话没有运行中的目标。",
    )


async def clear_claude_goal(state: ClaudeRuntimeState, session_id: str) -> GoalStateEvent:
    """Clear and terminate any active or paused ``/goal`` for ``session_id``."""
    active_goal = state.active_goals.get(session_id)
    if active_goal is not None:
        active_goal.request_clear()
        await interrupt_active_work(state, active_goal.workspace_key, session_id=session_id)

    existing_record: GoalRecord | None = None
    if state.goal_store is not None:
        existing_record = await state.goal_store.aget_active_goal_for_session(
            session_id,
            include_paused=True,
        )
        await state.goal_store.aclear_goal(session_id, detail="目标已清除。")

    cached = state.session_goals.pop(session_id, None)
    if active_goal is not None:
        active_goal.status = GoalStatus.CLEARED
        return build_goal_event(active_goal, status=GoalStatus.CLEARED, detail="目标已清除。")
    if existing_record is not None:
        return GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.CLEARED,
            turn_id=existing_record.last_turn_id,
            objective=existing_record.objective,
            goal_id=existing_record.goal_id,
            tokens_used=existing_record.tokens_used,
            token_budget=existing_record.token_budget,
            time_used_seconds=existing_record.time_used_seconds,
            turns_completed=existing_record.turns_completed,
            max_turns=existing_record.max_turns,
            detail="目标已清除。",
        )
    if cached is not None:
        cached.status = GoalStatus.CLEARED
        return build_goal_event(cached, status=GoalStatus.CLEARED, detail="目标已清除。")

    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.CLEARED,
        detail="目标已清除。",
    )
