from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

import codex_tg.engine as engine_pkg
from codex_tg.engine import (
    AgentEngine,
    AgentEvent,
    AttachmentRef,
    CompactEvent,
    CompactOutcome,
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    ErrorEvent,
    ErrorSeverity,
    EventCallback,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SessionHandle,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
    dispatch_event,
)


class _InMemoryFakeEngine:
    """Complete in-memory AgentEngine implementation for contract verification."""

    def __init__(self, engine_id: EngineId = "codex") -> None:
        self._engine_id: EngineId = engine_id
        self._started = False
        self._closed = False
        self._sessions: dict[str, SessionHandle] = {}
        self._active_turns: dict[str, str] = {}
        self._active_goals: dict[str, GoalSpec] = {}
        self._steer_log: list[SteerRequest] = []
        self._turn_seq = 0

    @property
    def engine_id(self) -> EngineId:
        return self._engine_id

    @property
    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(
            engine_id=self._engine_id,
            display_name="In-Memory Fake Codex",
            baseline_version="0.173.0",
            supports_native_goal=True,
            supports_live_steer=True,
            supports_native_compact=True,
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=True,
            supports_mcp=True,
            supported_efforts=("low", "medium", "high", "xhigh"),
        )

    async def start(self) -> None:
        self._started = True
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        self._started = False
        self._active_turns.clear()

    async def health_check(self) -> EngineHealth:
        return EngineHealth(
            healthy=self._started and not self._closed,
            detail="ready" if self._started else "stopped",
            version="0.173.0",
            metadata={"sessions": len(self._sessions)},
        )

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        session_id = f"sess-{len(self._sessions) + 1}"
        handle = SessionHandle(
            engine_id=self._engine_id,
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model or "gpt-5.6-sol",
            effort=effort or "xhigh",
            metadata={"has_dev_instructions": bool(developer_instructions)},
        )
        self._sessions[session_id] = handle
        return handle

    async def resume_session(
        self,
        session_id: str,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        existing = self._sessions.get(session_id)
        handle = SessionHandle(
            engine_id=self._engine_id,
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model or (existing.model if existing else "gpt-5.6-sol"),
            effort=effort or (existing.effort if existing else "xhigh"),
            metadata={"has_dev_instructions": bool(developer_instructions)},
        )
        self._sessions[session_id] = handle
        return handle

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        self._turn_seq += 1
        turn_id = f"turn-{self._turn_seq}"
        sid = request.session.session_id
        self._active_turns[request.workspace_key] = turn_id

        await dispatch_event(
            on_event,
            PlanStepEvent(
                session_id=sid,
                turn_id=turn_id,
                explanation="Execute requested task",
                steps=(
                    PlanStep(step="Inspect workspace", status=PlanStepStatus.COMPLETED, step_id="s1"),
                    PlanStep(step="Apply changes", status=PlanStepStatus.IN_PROGRESS, step_id="s2"),
                ),
            ),
        )
        await dispatch_event(
            on_event,
            ToolActivityEvent(
                session_id=sid,
                turn_id=turn_id,
                activity_id="act-1",
                kind=ToolActivityKind.COMMAND,
                name="shell",
                status=ToolActivityStatus.COMPLETED,
                summary="pytest -q",
                command="pytest -q",
                exit_code=0,
            ),
        )
        await dispatch_event(
            on_event,
            SubAgentEvent(
                session_id=sid,
                turn_id=turn_id,
                agent_id="sub-1",
                status=SubAgentStatus.RUNNING,
                label="reviewer",
                action="spawnAgent",
                model="gpt-5.6-sol",
                effort="high",
            ),
        )
        await dispatch_event(
            on_event,
            TextDeltaEvent(session_id=sid, turn_id=turn_id, delta="Thinking...", is_thinking=True),
        )
        await dispatch_event(
            on_event,
            TextDeltaEvent(session_id=sid, turn_id=turn_id, delta="Done."),
        )
        usage = TokenUsage(
            input_tokens=4_000,
            output_tokens=500,
            cached_input_tokens=2_000,
            reasoning_output_tokens=150,
            total_tokens=4_500,
            context_window=1_050_000,
        )
        await dispatch_event(on_event, UsageEvent(session_id=sid, turn_id=turn_id, usage=usage))
        result = TurnResult(
            engine_id=self._engine_id,
            session_id=sid,
            turn_id=turn_id,
            status=TurnStatus.COMPLETED,
            final_text=f"Completed: {request.prompt}",
            usage=usage,
        )
        await dispatch_event(on_event, TurnCompletedEvent(session_id=sid, turn_id=turn_id, result=result))
        return result

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        goal = request.goal or GoalSpec(objective=request.prompt)
        sid = request.session.session_id
        self._active_goals[sid] = goal
        self._turn_seq += 1
        turn_id = f"goal-turn-{self._turn_seq}"
        self._active_turns[request.workspace_key] = turn_id

        await dispatch_event(
            on_event,
            GoalStateEvent(
                session_id=sid,
                turn_id=turn_id,
                status=GoalStatus.ACTIVE,
                objective=goal.objective,
                goal_id=goal.goal_id or "goal-1",
                tokens_used=1_000,
                token_budget=goal.token_budget,
                turns_completed=0,
                max_turns=goal.max_turns,
            ),
        )
        await dispatch_event(
            on_event,
            GoalStateEvent(
                session_id=sid,
                turn_id=turn_id,
                status=GoalStatus.COMPLETED,
                objective=goal.objective,
                goal_id=goal.goal_id or "goal-1",
                tokens_used=5_000,
                token_budget=goal.token_budget,
                turns_completed=1,
                max_turns=goal.max_turns,
            ),
        )
        usage = TokenUsage(input_tokens=4_200, output_tokens=800, total_tokens=5_000, context_window=1_050_000)
        result = TurnResult(
            engine_id=self._engine_id,
            session_id=sid,
            turn_id=turn_id,
            status=TurnStatus.COMPLETED,
            final_text=f"Goal achieved: {goal.objective}",
            usage=usage,
            goal_status=GoalStatus.COMPLETED,
        )
        await dispatch_event(on_event, TurnCompletedEvent(session_id=sid, turn_id=turn_id, result=result))
        return result

    async def steer(self, request: SteerRequest) -> SteerResult:
        active = self._active_turns.get(request.workspace_key)
        if not active:
            return SteerResult(
                outcome=SteerOutcome.NO_ACTIVE_TURN,
                detail="No active turn in workspace",
                session_id=request.session_id,
            )
        self._steer_log.append(request)
        return SteerResult(
            outcome=SteerOutcome.INJECTED,
            detail="Injected into active turn",
            session_id=request.session_id,
            turn_id=active,
        )

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        return self._active_turns.pop(workspace_key, None) is not None

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        goal = self._active_goals.get(session_id)
        return GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.PAUSED,
            objective=goal.objective if goal else None,
            goal_id=goal.goal_id if goal else None,
        )

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        goal = self._active_goals.pop(session_id, None)
        return GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.CLEARED,
            objective=goal.objective if goal else None,
            goal_id=goal.goal_id if goal else None,
        )

    async def compact(self, session_id: str, *, cwd: str | None = None) -> CompactResult:
        return CompactResult(
            outcome=CompactOutcome.COMPACTED,
            detail=f"Compacted session {session_id}",
            session_id=session_id,
            usage=TokenUsage(input_tokens=1_000, output_tokens=100, total_tokens=1_100, context_window=1_050_000),
            auto_compact_enabled=True,
        )


class _IncompleteEngine:
    @property
    def engine_id(self) -> EngineId:
        return "codex"

    async def start(self) -> None:
        return None


def test_runtime_checkable_agent_engine_protocol() -> None:
    fake = _InMemoryFakeEngine()
    incomplete = _IncompleteEngine()
    assert isinstance(fake, AgentEngine)
    assert not isinstance(incomplete, AgentEngine)
    assert "AgentEngine" in engine_pkg.__all__
    assert "dispatch_event" in engine_pkg.__all__


def test_str_enums_format_consistently_across_python_versions() -> None:
    enum_classes = (
        PlanStepStatus,
        SubAgentStatus,
        ToolActivityKind,
        ToolActivityStatus,
        GoalStatus,
        SteerOutcome,
        CompactOutcome,
        TurnStatus,
        ErrorSeverity,
    )
    for enum_cls in enum_classes:
        for member in enum_cls:
            assert isinstance(member, str)
            assert str(member) == member.value
            assert f"{member}" == member.value


def test_events_immutability_unique_discriminants_and_pattern_matching() -> None:
    sample_result = TurnResult(
        engine_id="codex",
        session_id="s1",
        turn_id="t1",
        status=TurnStatus.COMPLETED,
        final_text="ok",
    )
    events: list[AgentEvent] = [
        TextDeltaEvent(session_id="s1", turn_id="t1", delta="hi"),
        PlanStepEvent(session_id="s1", turn_id="t1", steps=(PlanStep(step="a", status=PlanStepStatus.PENDING),)),
        SubAgentEvent(session_id="s1", turn_id="t1", agent_id="a1", status=SubAgentStatus.RUNNING),
        ToolActivityEvent(
            session_id="s1",
            turn_id="t1",
            activity_id="act1",
            kind=ToolActivityKind.FILE_EDIT,
            name="apply_patch",
            status=ToolActivityStatus.COMPLETED,
            file_paths=("a.py",),
        ),
        UsageEvent(session_id="s1", turn_id="t1", usage=TokenUsage(input_tokens=10, output_tokens=5)),
        GoalStateEvent(session_id="s1", turn_id="t1", status=GoalStatus.ACTIVE, objective="Ship v3.0"),
        CompactEvent(session_id="s1", turn_id="t1", outcome=CompactOutcome.COMPACTED),
        ErrorEvent(session_id="s1", turn_id="t1", message="transient", severity=ErrorSeverity.WARNING),
        TurnCompletedEvent(session_id="s1", turn_id="t1", result=sample_result),
    ]

    # Unique discriminant event_type tags
    tags = [ev.event_type for ev in events]
    assert len(tags) == 9
    assert len(set(tags)) == 9

    # Immutability check on frozen dataclasses
    for obj in [*events, sample_result]:
        with pytest.raises(FrozenInstanceError):
            obj_any: Any = obj
            obj_any.session_id = "mutated"

    immutable_values: list[tuple[Any, str, Any]] = [
        (AttachmentRef(path="/tmp/a.txt", filename="a.txt"), "filename", "b.txt"),
        (GoalSpec(objective="Ship v3.0"), "objective", "Changed"),
        (PlanStep(step="Run", status=PlanStepStatus.PENDING), "step", "Skip"),
        (TokenUsage(input_tokens=10, output_tokens=5), "input_tokens", 99),
    ]
    for obj, attr, val in immutable_values:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, attr, val)

    # Exhaustive structural pattern matching across all 9 variants
    matched: list[str] = []
    for ev in events:
        match ev:
            case TextDeltaEvent(delta=d):
                matched.append(f"text:{d}")
            case PlanStepEvent(steps=steps):
                matched.append(f"plan:{len(steps)}")
            case SubAgentEvent(agent_id=aid, status=st):
                matched.append(f"sub:{aid}:{st}")
            case ToolActivityEvent(name=name, file_paths=fps):
                matched.append(f"tool:{name}:{len(fps)}")
            case UsageEvent(usage=u):
                matched.append(f"usage:{u.effective_total_tokens}")
            case GoalStateEvent(status=st):
                matched.append(f"goal:{st}")
            case CompactEvent(outcome=oc):
                matched.append(f"compact:{oc}")
            case ErrorEvent(severity=sev):
                matched.append(f"error:{sev}")
            case TurnCompletedEvent(result=res):
                matched.append(f"done:{res.status}")
    assert matched == [
        "text:hi",
        "plan:1",
        "sub:a1:running",
        "tool:apply_patch:1",
        "usage:15",
        "goal:active",
        "compact:compacted",
        "error:warning",
        "done:completed",
    ]


def test_token_usage_codex_claude_and_boundary_cases() -> None:
    # Codex accounting: authoritative total_tokens (input_tokens already includes cached_input_tokens)
    codex_usage = TokenUsage(
        input_tokens=10_000,
        output_tokens=500,
        cached_input_tokens=8_000,
        reasoning_output_tokens=200,
        total_tokens=10_500,
        context_window=1_050_000,
    )
    assert codex_usage.effective_total_tokens == 10_500
    assert codex_usage.context_utilization_ratio == pytest.approx(0.01)

    # Claude accounting: total_tokens is None; uncached + cache_read + cache_creation + output
    claude_usage = TokenUsage(
        input_tokens=1_200,
        cached_input_tokens=8_000,
        cache_creation_input_tokens=500,
        output_tokens=300,
        total_tokens=None,
        context_window=200_000,
        total_cost_usd=0.042,
    )
    assert claude_usage.effective_total_tokens == 10_000
    assert claude_usage.context_utilization_ratio == pytest.approx(0.05)

    # Missing, zero, and negative context window return None
    assert TokenUsage(input_tokens=100, output_tokens=50, context_window=None).context_utilization_ratio is None
    assert TokenUsage(input_tokens=100, output_tokens=50, context_window=0).context_utilization_ratio is None
    assert TokenUsage(input_tokens=100, output_tokens=50, context_window=-10).context_utilization_ratio is None


@pytest.mark.asyncio
async def test_dispatch_event_sync_async_and_none() -> None:
    ev = TextDeltaEvent(session_id="s1", delta="hello")
    await dispatch_event(None, ev)

    sync_seen: list[AgentEvent] = []
    await dispatch_event(sync_seen.append, ev)
    assert sync_seen == [ev]

    async_seen: list[AgentEvent] = []

    async def on_async(event: AgentEvent) -> None:
        async_seen.append(event)

    await dispatch_event(on_async, ev)
    assert async_seen == [ev]


@pytest.mark.asyncio
async def test_full_in_memory_engine_workflow() -> None:
    engine = _InMemoryFakeEngine("codex")
    assert engine.capabilities.supports_native_goal is True
    assert engine.capabilities.supports_websockets is True

    await engine.start()
    health = await engine.health_check()
    assert health.healthy is True

    session = await engine.create_session(
        cwd="/srv/project",
        workspace_key="dm:/srv/project",
        model="gpt-5.6-sol",
        effort="xhigh",
        developer_instructions="Be thorough.",
    )
    resumed = await engine.resume_session(
        session.session_id,
        cwd="/srv/project",
        workspace_key="dm:/srv/project",
        developer_instructions="Keep strict safety.",
    )
    assert resumed.session_id == session.session_id
    assert resumed.metadata["has_dev_instructions"] is True

    turn_events: list[AgentEvent] = []
    turn_res = await engine.run_turn(
        TurnRequest(
            session=resumed,
            prompt="Run test suite",
            workspace_key=resumed.workspace_key,
            attachments=(AttachmentRef(path="/tmp/spec.md", filename="spec.md", size_bytes=128),),
        ),
        on_event=turn_events.append,
    )
    assert turn_res.status == TurnStatus.COMPLETED
    assert [ev.event_type for ev in turn_events] == [
        "plan_step",
        "tool_activity",
        "sub_agent",
        "text_delta",
        "text_delta",
        "usage",
        "turn_completed",
    ]

    steer_ok = await engine.steer(
        SteerRequest(
            workspace_key=resumed.workspace_key,
            session_id=resumed.session_id,
            instruction="Focus on config_audit.py",
        )
    )
    assert steer_ok.outcome == SteerOutcome.INJECTED

    goal_events: list[AgentEvent] = []

    async def collect_goal(ev: AgentEvent) -> None:
        goal_events.append(ev)

    goal_res = await engine.run_goal(
        TurnRequest(
            session=resumed,
            prompt="Finish phase 1",
            workspace_key=resumed.workspace_key,
            goal=GoalSpec(objective="Finish phase 1", max_turns=5, token_budget=100_000, goal_id="g1"),
        ),
        on_event=collect_goal,
    )
    assert goal_res.goal_status == GoalStatus.COMPLETED
    assert [ev.event_type for ev in goal_events] == ["goal_state", "goal_state", "turn_completed"]

    paused = await engine.pause_goal(resumed.session_id)
    assert paused.status == GoalStatus.PAUSED
    cleared = await engine.clear_goal(resumed.session_id)
    assert cleared.status == GoalStatus.CLEARED

    compacted = await engine.compact(resumed.session_id, cwd=resumed.cwd)
    assert compacted.outcome == CompactOutcome.COMPACTED
    assert compacted.auto_compact_enabled is True

    interrupted = await engine.interrupt(resumed.workspace_key, session_id=resumed.session_id)
    assert interrupted is True

    steer_none = await engine.steer(
        SteerRequest(
            workspace_key=resumed.workspace_key,
            session_id=resumed.session_id,
            instruction="Too late",
        )
    )
    assert steer_none.outcome == SteerOutcome.NO_ACTIVE_TURN

    await engine.close()
    assert (await engine.health_check()).healthy is False
