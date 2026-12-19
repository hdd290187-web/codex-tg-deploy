"""Tests for WorkspaceManager (DM /cd & Topics isolation, strict auth), TaskScheduler, HealthServer, and engine helpers."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from codex_tg.config import Config
from codex_tg.engine import (
    AgentEngine,
    CompactOutcome,
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EngineRegistry,
    EventCallback,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    SessionHandle,
    SteerOutcome,
    SteerRequest,
    SteerResult,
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
from codex_tg.engine.claude import ClaudeEngine, ClaudeEngineConfig
from codex_tg.engine.codex import CodexEngine, CodexEngineConfig
from codex_tg.health import HealthServer
from codex_tg.models import ModelCatalog, ModelDiscoveryError
from codex_tg.scheduler import TaskScheduler
from codex_tg.storage import UnifiedStorage
from codex_tg.ui import Sanitizer
from codex_tg.workspace import WorkspaceManager


def _make_config(tmp_path: Path, *, user_id: int = 7, chat_id: int = 9) -> Config:
    return Config(
        telegram_token="123456:" + "T" * 28,
        allowed_user_id=user_id,
        allowed_chat_id=chat_id,
        model="gpt-6.2-sol",
        reasoning_effort="xhigh",
        plan_reasoning_effort="high",
        release_base_url="https://example.invalid",
        release_public_key_path=tmp_path / "pub.pem",
        database_path=tmp_path / "gateway.db",
        upload_dir=tmp_path / "uploads",
        log_dir=tmp_path / "logs",
        health_port=0,
        version="3.0.0-test",
        max_upload_bytes=1024 * 1024,
        upload_retention_days=7,
        claude_model="sonnet",
        claude_effort="high",
        config_public_key_path=tmp_path / "config.pub",
    )


class _StubEngine:
    """Deterministic polymorphic AgentEngine test double."""

    def __init__(
        self,
        engine_id: EngineId,
        *,
        display_name: str,
        efforts: tuple[str, ...],
        steer_outcome: SteerOutcome = SteerOutcome.INJECTED,
        turn_gate: asyncio.Event | None = None,
    ) -> None:
        self._engine_id: EngineId = engine_id
        self._caps = EngineCapabilities(
            engine_id=engine_id,
            display_name=display_name,
            baseline_version="1.0.0",
            supports_native_goal=engine_id == "codex",
            supports_live_steer=steer_outcome == SteerOutcome.INJECTED,
            supports_native_compact=engine_id == "codex",
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=engine_id == "codex",
            supports_mcp=True,
            supported_efforts=efforts,
        )
        self.steer_outcome = steer_outcome
        self.turn_gate = turn_gate
        self.created_sessions: list[SessionHandle] = []
        self.resumed_sessions: list[str] = []
        self.steered_requests: list[SteerRequest] = []
        self.interrupted_workspaces: list[str] = []
        self.compacted_sessions: list[str] = []
        self.active_started: dict[str, asyncio.Event] = {}
        self.active_interrupted: dict[str, asyncio.Event] = {}
        self.active_turns_count = 0
        self.max_concurrent_turns = 0
        self.healthy = True
        self.health_detail = f"{display_name} healthy"
        self.usage_by_session: dict[str, TokenUsage] = {}

    @property
    def engine_id(self) -> EngineId:
        return self._engine_id

    @property
    def capabilities(self) -> EngineCapabilities:
        return self._caps

    def latest_usage(self, session_id: str) -> TokenUsage | None:
        return self.usage_by_session.get(session_id)

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def health_check(self) -> EngineHealth:
        return EngineHealth(
            healthy=self.healthy,
            detail=self.health_detail,
            version="1.0.0",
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
        _ = developer_instructions
        sid = f"{self._engine_id}-{len(self.created_sessions) + 1}-{uuid.uuid4().hex[:6]}"
        handle = SessionHandle(
            engine_id=self._engine_id,
            session_id=sid,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
        )
        self.created_sessions.append(handle)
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
        _ = developer_instructions
        self.resumed_sessions.append(session_id)
        return SessionHandle(
            engine_id=self._engine_id,
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
        )

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        ws = request.workspace_key
        interrupt_ev = asyncio.Event()
        self.active_interrupted[ws] = interrupt_ev
        self.active_turns_count += 1
        self.max_concurrent_turns = max(self.max_concurrent_turns, self.active_turns_count)
        started_ev = self.active_started.setdefault(ws, asyncio.Event())
        started_ev.set()
        try:
            await dispatch_event(
                on_event,
                ToolActivityEvent(
                    session_id=request.session.session_id,
                    activity_id=f"act-{ws}",
                    kind=ToolActivityKind.COMMAND,
                    name="bash",
                    status=ToolActivityStatus.STARTED,
                    turn_id=f"turn-{ws}",
                    command=f"echo {request.prompt}",
                ),
            )
            if self.turn_gate is not None:
                gate_task = asyncio.create_task(self.turn_gate.wait())
                int_task = asyncio.create_task(interrupt_ev.wait())
                done, pending = await asyncio.wait(
                    {gate_task, int_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for p in pending:
                    p.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                _ = done

            usage = TokenUsage(
                input_tokens=1200,
                output_tokens=300,
                cached_input_tokens=400,
                total_tokens=1500 if self._engine_id == "codex" else None,
                context_window=200_000,
            )
            self.usage_by_session[request.session.session_id] = usage
            await dispatch_event(
                on_event,
                UsageEvent(session_id=request.session.session_id, usage=usage, turn_id=f"turn-{ws}"),
            )

            status = TurnStatus.INTERRUPTED if interrupt_ev.is_set() else TurnStatus.COMPLETED
            result = TurnResult(
                engine_id=self._engine_id,
                session_id=request.session.session_id,
                turn_id=f"turn-{ws}",
                status=status,
                final_text="" if status == TurnStatus.INTERRUPTED else f"done:{request.prompt}",
                usage=usage,
            )
            await dispatch_event(
                on_event,
                TurnCompletedEvent(
                    session_id=request.session.session_id, result=result, turn_id=result.turn_id
                ),
            )
            return result
        finally:
            self.active_turns_count -= 1
            self.active_interrupted.pop(ws, None)

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        return await self.run_turn(request, on_event=on_event)

    async def steer(self, request: SteerRequest) -> SteerResult:
        self.steered_requests.append(request)
        return SteerResult(
            outcome=self.steer_outcome,
            detail=f"steer:{self.steer_outcome.value}",
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=True,
        )

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        _ = session_id, turn_id
        self.interrupted_workspaces.append(workspace_key)
        ev = self.active_interrupted.get(workspace_key)
        if ev is not None:
            ev.set()
            return True
        return False

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        return GoalStateEvent(session_id=session_id, status=GoalStatus.PAUSED)

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        return GoalStateEvent(session_id=session_id, status=GoalStatus.CLEARED)

    async def compact(self, session_id: str, *, cwd: str | None = None) -> CompactResult:
        _ = cwd
        self.compacted_sessions.append(session_id)
        return CompactResult(
            outcome=CompactOutcome.COMPACTED,
            detail=f"compacted:{session_id}",
            session_id=session_id,
            usage=self.usage_by_session.get(session_id),
            auto_compact_enabled=True,
        )


class _StubTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, int | None]] = []
        self.keyboards: list[tuple[int, str, list[list[dict[str, str]]], int | None]] = []
        self.edits: list[tuple[int, int, str, list[list[dict[str, str]]]]] = []
        self._next_id = 100

    async def network_status(self) -> dict[str, str]:
        return {"network": "DIRECT", "state": "正常"}

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> list[int]:
        _ = reply_to_message_id
        self._next_id += 1
        self.sent.append((chat_id, text, message_thread_id))
        return [self._next_id]

    async def send_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        _ = reply_to_message_id
        self._next_id += 1
        self.keyboards.append((chat_id, text, keyboard, message_thread_id))
        return self._next_id

    async def edit_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        _ = raise_on_rate_limit
        self.edits.append((chat_id, message_id, text, keyboard))


# ---------------------------------------------------------------------------
# 1. DM /cd directory & engine session isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm_cd_and_engine_switch_full_session_isolation(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_c = tmp_path / "proj_c"
    for folder in (proj_a, proj_b, proj_c):
        folder.mkdir()

    cfg = _make_config(tmp_path)
    codex = _StubEngine("codex", display_name="Codex", efforts=("low", "medium", "high", "xhigh"))
    claude = _StubEngine("claude", display_name="Claude Code", efforts=("low", "medium", "high", "max"))
    assert isinstance(codex, AgentEngine)
    assert isinstance(claude, AgentEngine)
    registry = EngineRegistry([codex, claude])

    with UnifiedStorage(cfg.database_path) as storage:
        wm = WorkspaceManager(config=cfg, storage=storage, default_cwd=str(proj_a))
        dm = wm.resolve_workspace(chat_id=9, topic_id=None, chat_type="private")
        assert dm.workspace_key == "dm:9"
        assert dm.mode == "dm"
        assert dm.session_id is None

        # 1) Create Codex session in proj_a
        dm, h_codex_a = await wm.ensure_session(dm, registry)
        assert dm.session_id == h_codex_a.session_id
        assert h_codex_a.engine_id == "codex"

        # 2) /cd proj_b -> clears session_id (no cross-talk), creates distinct Codex session
        dm = wm.change_directory(dm.workspace_key, str(proj_b))
        assert dm.cwd == str(proj_b.resolve())
        assert dm.session_id is None
        dm, h_codex_b = await wm.ensure_session(dm, registry)
        assert h_codex_b.session_id != h_codex_a.session_id

        # 3) /cd proj_a -> restores historical Codex session for proj_a automatically!
        dm = wm.change_directory(dm.workspace_key, str(proj_a))
        assert dm.session_id == h_codex_a.session_id
        dm, resumed_a = await wm.ensure_session(dm, registry)
        assert resumed_a.session_id == h_codex_a.session_id
        assert h_codex_a.session_id in codex.resumed_sessions

        # 4) Switch engine to Claude in proj_a -> isolated from Codex session
        dm = wm.switch_engine(dm.workspace_key, "claude", registry=registry)
        assert dm.engine == "claude"
        assert dm.model == "sonnet"
        assert dm.effort == "high"
        assert dm.session_id is None
        dm, h_claude_a = await wm.ensure_session(dm, registry)
        assert h_claude_a.engine_id == "claude"

        # 5) /cd proj_b on Claude -> fresh Claude session for proj_b
        dm = wm.change_directory(dm.workspace_key, str(proj_b))
        assert dm.session_id is None
        dm, h_claude_b = await wm.ensure_session(dm, registry)
        assert h_claude_b.session_id != h_claude_a.session_id

        # 6) Switch back to Codex in proj_b -> restores h_codex_b!
        dm = wm.switch_engine(dm.workspace_key, "codex", registry=registry)
        assert dm.engine == "codex"
        assert dm.session_id == h_codex_b.session_id

        # 7) Switch back to Claude in proj_b -> restores h_claude_b; /cd proj_a -> restores h_claude_a!
        dm = wm.switch_engine(dm.workspace_key, "claude", registry=registry)
        assert dm.session_id == h_claude_b.session_id
        dm = wm.change_directory(dm.workspace_key, str(proj_a))
        assert dm.session_id == h_claude_a.session_id

        # 8) /cd proj_c -> untouched dir starts fresh
        dm = wm.change_directory(dm.workspace_key, str(proj_c))
        assert dm.session_id is None


# ---------------------------------------------------------------------------
# 2. Strict authorization: DM, /bindgroup bootstrap, unbind, non-admin denials
# ---------------------------------------------------------------------------


def test_workspace_strict_auth_bindgroup_unbind_and_non_admin_denials(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, user_id=7, chat_id=9)
    group_id = -100987654

    with UnifiedStorage(cfg.database_path) as storage:
        wm = WorkspaceManager(config=cfg, storage=storage, bot_username=lambda: "MyBot")

        # Admin DM allowed; wrong user or wrong DM chat denied
        assert wm.check_message_auth({"from": {"id": 7}, "chat": {"id": 9, "type": "private"}, "text": "hi"}).allowed
        assert not wm.check_message_auth({"from": {"id": 88}, "chat": {"id": 9, "type": "private"}, "text": "hi"}).allowed
        assert not wm.check_message_auth({"from": {"id": 7}, "chat": {"id": 999, "type": "private"}, "text": "hi"}).allowed
        assert not wm.check_message_auth({"from": {"id": 7}, "chat": {"id": -1001, "type": "channel"}, "text": "hi"}).allowed

        # Unauthorized group: regular message and callback denied
        assert not wm.check_message_auth(
            {"from": {"id": 7}, "chat": {"id": group_id, "type": "supergroup"}, "text": "hello"}
        ).allowed
        assert not wm.check_callback_auth(
            {"from": {"id": 7}, "message": {"chat": {"id": group_id, "type": "supergroup"}}, "data": "task:detail:1"}
        ).allowed

        # Non-admin attempting /bindgroup MUST be denied
        assert not wm.check_message_auth(
            {"from": {"id": 88}, "chat": {"id": group_id, "type": "supergroup"}, "text": "/bindgroup"}
        ).allowed
        with pytest.raises(PermissionError):
            wm.bind_group(group_id, bound_by_user_id=88, title="Intruder")

        # Admin sending /bindgroup (or /bindgroup@mybot) gets bootstrap permission
        boot = wm.check_message_auth(
            {"from": {"id": 7}, "chat": {"id": group_id, "type": "supergroup"}, "text": "/bindgroup@mybot"}
        )
        assert boot.allowed and boot.is_bindgroup_bootstrap

        # Bind group -> regular messages & callbacks from admin now allowed; non-admin still denied!
        rec = wm.bind_group(group_id, bound_by_user_id=7, title="Private Engineering")
        assert rec.active and rec.chat_id == group_id
        assert len(wm.list_authorized_groups()) == 1

        group_ok = wm.check_message_auth(
            {"from": {"id": 7}, "chat": {"id": group_id, "type": "supergroup"}, "text": "run tests"}
        )
        assert group_ok.allowed and not group_ok.is_bindgroup_bootstrap
        assert wm.check_callback_auth(
            {"from": {"id": 7}, "message": {"chat": {"id": group_id, "type": "supergroup"}}, "data": "task:stop:1"}
        ).allowed

        # Non-admin inside authorized group MUST still be denied!
        assert not wm.check_message_auth(
            {"from": {"id": 88}, "chat": {"id": group_id, "type": "supergroup"}, "text": "run tests"}
        ).allowed
        assert not wm.check_callback_auth(
            {"from": {"id": 88}, "message": {"chat": {"id": group_id, "type": "supergroup"}}, "data": "task:stop:1"}
        ).allowed

        # Unbind -> immediately denied!
        assert wm.unbind_group(group_id) is True
        assert not wm.check_message_auth(
            {"from": {"id": 7}, "chat": {"id": group_id, "type": "supergroup"}, "text": "run tests"}
        ).allowed
        assert not wm.check_callback_auth(
            {"from": {"id": 7}, "message": {"chat": {"id": group_id, "type": "supergroup"}}, "data": "task:stop:1"}
        ).allowed


# ---------------------------------------------------------------------------
# 3. Multi-Topic independent workspaces (cwd, engine, model, effort, sessions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_topic_independent_configurations_and_sessions(tmp_path: Path) -> None:
    dir_a = tmp_path / "svc_a"
    dir_b = tmp_path / "svc_b"
    dir_a.mkdir()
    dir_b.mkdir()

    cfg = _make_config(tmp_path)
    codex = _StubEngine("codex", display_name="Codex", efforts=("low", "medium", "high", "xhigh"))
    claude = _StubEngine("claude", display_name="Claude Code", efforts=("low", "medium", "high", "max"))
    registry = EngineRegistry([codex, claude])
    group_id = -100555666

    with UnifiedStorage(cfg.database_path) as storage:
        wm = WorkspaceManager(config=cfg, storage=storage, default_cwd=str(tmp_path))
        wm.bind_group(group_id, bound_by_user_id=7, title="Topics HQ")

        # General topic (topic_id=None in supergroup -> topic:chat_id:0)
        general = wm.resolve_workspace(group_id, topic_id=None, chat_type="supergroup")
        assert general.workspace_key == f"topic:{group_id}:0"
        assert general.topic_id == 0

        # Topic 101 & Topic 202
        t1 = wm.resolve_workspace(group_id, topic_id=101, chat_type="supergroup")
        t2 = wm.resolve_workspace(group_id, topic_id=202, chat_type="supergroup")
        assert t1.workspace_key == f"topic:{group_id}:101"
        assert t2.workspace_key == f"topic:{group_id}:202"

        t1 = wm.change_directory(t1.workspace_key, str(dir_a))
        t1 = wm.set_model(t1.workspace_key, "gpt-6.2-sol")
        t1 = wm.set_effort(t1.workspace_key, "xhigh", plan_effort="high", registry=registry)
        t1, t1_codex = await wm.ensure_session(t1, registry)

        t2 = wm.change_directory(t2.workspace_key, str(dir_b))
        t2 = wm.switch_engine(t2.workspace_key, "claude", registry=registry)
        t2 = wm.set_model(t2.workspace_key, "opus")
        t2 = wm.set_effort(t2.workspace_key, "max", registry=registry)
        t2, t2_claude = await wm.ensure_session(t2, registry)

        # Invalid effort rejected polymorphically via registry capabilities
        with pytest.raises(ValueError, match="不支持"):
            wm.set_effort(t2.workspace_key, "ultra", registry=registry)

        # Verify complete isolation
        cfg1 = wm.get_workspace_config(t1.workspace_key)
        cfg2 = wm.get_workspace_config(t2.workspace_key)
        assert cfg1["cwd"] == str(dir_a.resolve()) and cfg2["cwd"] == str(dir_b.resolve())
        assert cfg1["engine"] == "codex" and cfg2["engine"] == "claude"
        assert cfg1["model"] == "gpt-6.2-sol" and cfg2["model"] == "opus"
        assert cfg1["effort"] == "xhigh" and cfg2["effort"] == "max"
        assert cfg1["plan_effort"] == "high"
        assert cfg1["session_id"] == t1_codex.session_id
        assert cfg2["session_id"] == t2_claude.session_id

        # Switch engine inside Topic 101 -> stores codex session in metadata["sessions"], isolates claude session
        t1 = wm.switch_engine(t1.workspace_key, "claude", registry=registry)
        assert t1.session_id is None
        t1, t1_claude = await wm.ensure_session(t1, registry)
        t1 = wm.switch_engine(t1.workspace_key, "codex", registry=registry)
        assert t1.session_id == t1_codex.session_id
        t1 = wm.switch_engine(t1.workspace_key, "claude", registry=registry)
        assert t1.session_id == t1_claude.session_id

        # create_fresh_session & select_session
        t1, fresh = await wm.create_fresh_session(t1, registry)
        assert t1.session_id == fresh.session_id and fresh.session_id != t1_claude.session_id
        t1, selected = await wm.select_session(t1, t1_claude.session_id, registry)
        assert t1.session_id == selected.session_id == t1_claude.session_id


# ---------------------------------------------------------------------------
# 4. TaskScheduler: multi-Topic concurrency, per-workspace queueing, steer, fallback, compact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_scheduler_parallel_topics_steer_fallback_and_compact(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    gate = asyncio.Event()
    codex = _StubEngine(
        "codex",
        display_name="Codex",
        efforts=("low", "medium", "high", "xhigh"),
        steer_outcome=SteerOutcome.INJECTED,
        turn_gate=gate,
    )
    claude = _StubEngine(
        "claude",
        display_name="Claude Code",
        efforts=("low", "medium", "high", "max"),
        steer_outcome=SteerOutcome.UNSUPPORTED,
        turn_gate=gate,
    )
    registry = EngineRegistry([codex, claude])
    tg = _StubTelegram()
    sanitizer = Sanitizer(include_env_secrets=False)
    group_id = -100777888

    with UnifiedStorage(cfg.database_path) as storage:
        wm = WorkspaceManager(config=cfg, storage=storage, default_cwd=str(tmp_path))
        wm.bind_group(group_id, bound_by_user_id=7, title="Parallel Topics")
        t1 = wm.resolve_workspace(group_id, topic_id=11, chat_type="supergroup")
        t2 = wm.resolve_workspace(group_id, topic_id=22, chat_type="supergroup")
        t2 = wm.switch_engine(t2.workspace_key, "claude", registry=registry)

        scheduler = TaskScheduler(
            storage=storage,
            registry=registry,
            workspace_manager=wm,
            telegram=tg,
            sanitizer=sanitizer,
            board_min_edit_interval=0.0,
            worker_idle_timeout=0.1,
        )
        try:
            sub1 = await scheduler.submit_task(t1, user_id=7, text="topic1-job1")
            sub2 = await scheduler.submit_task(t2, user_id=7, text="topic2-job1")
            assert sub2.task_id != sub1.task_id

            await asyncio.wait_for(
                codex.active_started.setdefault(t1.workspace_key, asyncio.Event()).wait(),
                timeout=3.0,
            )
            await asyncio.wait_for(
                claude.active_started.setdefault(t2.workspace_key, asyncio.Event()).wait(),
                timeout=3.0,
            )

            # Both Topics MUST be running concurrently!
            assert scheduler.active_count() == 2
            run1 = scheduler.active_run(t1.workspace_key)
            run2 = scheduler.active_run(t2.workspace_key)
            assert run1 is not None and run2 is not None
            assert run1.board.message_id is not None

            # Reply-to-card resolves to Topic 1 workspace
            assert scheduler.resolve_reply_workspace(group_id, run1.board.message_id) == t1.workspace_key

            # Detail snapshot available live
            live_detail = scheduler.detail_for_task(sub1.task_id)
            assert live_detail is not None and "topic1-job1" in live_detail

            # Second message in Topic 1 enqueues without interrupting active run
            sub1_b = await scheduler.submit_task(t1, user_id=7, text="topic1-job2")
            assert sub1_b.queued_behind_active is True
            assert sub1_b.queue_position == 1

            # Steer Topic 1 -> INJECTED directly
            st1 = await scheduler.steer(t1.workspace_key, "adjust plan")
            assert st1.outcome == SteerOutcome.INJECTED
            assert st1.fallback_token is None

            # Steer Topic 2 -> UNSUPPORTED -> generates fallback_token
            st2 = await scheduler.steer(t2.workspace_key, "follow-up claude")
            assert st2.outcome == SteerOutcome.UNSUPPORTED
            assert st2.fallback_token is not None

            # Apply fallback as 'queue'
            fb_res = await scheduler.apply_steer_fallback(st2.fallback_token, "queue")
            assert fb_res.applied and fb_res.action == "queue" and fb_res.task_id is not None

            # Deferred /compact requested while Topic 1 is running
            deferred = await scheduler.request_compact(t1.workspace_key)
            assert deferred.deferred is True

            # Release gate so all tasks finish
            gate.set()
            await asyncio.wait_for(run1.done_event.wait(), timeout=3.0)
            await asyncio.wait_for(run2.done_event.wait(), timeout=3.0)

            # Wait for queued tasks and deferred compact to complete
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                sub1_b_row = storage.tasks.task(sub1_b.task_id, group_id)
                fb_row = storage.tasks.task(fb_res.task_id, group_id)
                if (
                    scheduler.active_count() == 0
                    and storage.tasks.active() is None
                    and storage.tasks.queue_count() == 0
                    and sub1_b_row is not None
                    and sub1_b_row["status"] == "DONE"
                    and fb_row is not None
                    and fb_row["status"] == "DONE"
                    and len(codex.compacted_sessions) >= 1
                ):
                    break
                await asyncio.sleep(0.05)

            sub1_b_done = storage.tasks.task(sub1_b.task_id, group_id)
            fb_done = storage.tasks.task(fb_res.task_id, group_id)
            assert sub1_b_done is not None and sub1_b_done["status"] == "DONE"
            assert fb_done is not None and fb_done["status"] == "DONE"
            assert len(codex.compacted_sessions) >= 1
            assert scheduler.latest_usage(t1.workspace_key, "codex") is not None
            assert scheduler.latest_usage(t2.workspace_key, "claude") is not None
            assert scheduler.detail_for_task(sub1.task_id) is not None

            # Idle /compact runs immediately
            idle_compact = await scheduler.request_compact(t2.workspace_key)
            assert idle_compact.deferred is False
            assert idle_compact.result is not None
            assert idle_compact.result.outcome == CompactOutcome.COMPACTED

            # Submit goal & stop_task works
            gate.clear()
            codex.active_started[t1.workspace_key].clear()
            g_sub = await scheduler.submit_goal(
                wm.get_workspace(t1.workspace_key) or t1,
                user_id=7,
                goal_spec=GoalSpec(objective="finish migration"),
            )
            await asyncio.wait_for(codex.active_started[t1.workspace_key].wait(), timeout=3.0)
            assert await scheduler.stop_task(g_sub.task_id) is True
            g_run = scheduler.active_run(t1.workspace_key)
            if g_run is not None:
                await asyncio.wait_for(g_run.done_event.wait(), timeout=3.0)
            assert t1.workspace_key in codex.interrupted_workspaces

            # Apply steer fallback as 'rerun' interrupts active turn and queues replacement
            claude.active_started[t2.workspace_key].clear()
            await scheduler.submit_task(wm.get_workspace(t2.workspace_key) or t2, user_id=7, text="initial-t2")
            await asyncio.wait_for(claude.active_started[t2.workspace_key].wait(), timeout=3.0)
            st_rerun = await scheduler.steer(t2.workspace_key, "replace-t2")
            assert st_rerun.outcome == SteerOutcome.UNSUPPORTED and st_rerun.fallback_token is not None
            rerun_res = await scheduler.apply_steer_fallback(st_rerun.fallback_token, "rerun")
            assert rerun_res.applied and rerun_res.action == "rerun" and rerun_res.task_id is not None
            assert t2.workspace_key in claude.interrupted_workspaces
            gate.set()
            deadline2 = time.monotonic() + 3.0
            while time.monotonic() < deadline2:
                if (
                    scheduler.active_count() == 0
                    and storage.tasks.active() is None
                    and storage.tasks.queue_count() == 0
                    # A claim can commit between active() and queue_count().
                    and (storage.tasks.task(rerun_res.task_id, group_id) or {}).get("status") == "DONE"
                ):
                    break
                await asyncio.sleep(0.05)
            rerun_row = storage.tasks.task(rerun_res.task_id, group_id)
            assert rerun_row is not None and rerun_row["status"] == "DONE"
        finally:
            await scheduler.shutdown()


# ---------------------------------------------------------------------------
# 5. HealthServer loopback JSON & secret scrubbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_server_loopback_sanitized_json(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    secret_tok = "sk-" + "health" * 6
    codex = _StubEngine("codex", display_name="Codex", efforts=("high",))
    codex.health_detail = f"ready with key {secret_tok} at /etc/codex-tg.env"
    claude = _StubEngine("claude", display_name="Claude Code", efforts=("high",))
    registry = EngineRegistry([codex, claude])
    tg = _StubTelegram()
    sanitizer = Sanitizer(static_secrets=[secret_tok], include_env_secrets=False)

    with UnifiedStorage(cfg.database_path) as storage:
        server = HealthServer(
            port=0,
            version="3.0.0-rc1",
            storage=storage,
            registry=registry,
            telegram=tg,
            active_tasks_provider=lambda: 2,
            sanitizer=sanitizer,
        )
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.bound_port)
            writer.write(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            await writer.drain()
            raw = await asyncio.wait_for(reader.read(), timeout=3.0)
            writer.close()
            await writer.wait_closed()

            header_bytes, _, body_bytes = raw.partition(b"\r\n\r\n")
            assert b"200 OK" in header_bytes
            data = json.loads(body_bytes.decode("utf-8"))
            assert data["gateway"] == "ok"
            assert data["db"] is True
            assert data["active_tasks"] == 2
            assert data["queue"] == 0
            assert data["version"] == "3.0.0-rc1"
            assert data["telegram_network"] == "DIRECT"
            assert set(data["engines"].keys()) == {"codex", "claude"}
            assert secret_tok not in body_bytes.decode("utf-8")
            assert "/etc/codex-tg.env" not in body_bytes.decode("utf-8")
        finally:
            await server.close()


# ---------------------------------------------------------------------------
# 6. Unified engine helper methods & data-driven ModelCatalog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_unified_helpers_and_data_driven_model_catalog(tmp_path: Path) -> None:
    # CodexEngine unified helpers
    fake_threads = [
        SimpleNamespace(id="th-1", name="Alpha", preview="p1", updated_at=200, ephemeral=False, parent_thread_id=None),
        SimpleNamespace(id="th-sub", name="Sub", preview="", updated_at=199, ephemeral=False, parent_thread_id="th-1"),
    ]
    starts = 0
    closes = 0

    class _FakeCodexClient:
        def __init__(self, sdk_cfg: Any) -> None:
            self.sdk_cfg = sdk_cfg
            self.metadata = SimpleNamespace(serverInfo=SimpleNamespace(name="codex", version="0.173.0"), userAgent="test")

        async def __aenter__(self) -> _FakeCodexClient:
            nonlocal starts
            starts += 1
            return self

        async def close(self) -> None:
            nonlocal closes
            closes += 1

        async def thread_list(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(data=fake_threads, next_cursor=None)

        async def thread_start(self, **_kwargs: Any) -> Any:
            async def _run(*_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(status=SimpleNamespace(value="completed"))

            return SimpleNamespace(id="ephemeral-1", run=_run)

    codex_engine = CodexEngine(
        CodexEngineConfig(default_cwd=str(tmp_path)),
        client_factory=_FakeCodexClient,
    )
    assert codex_engine.latest_usage("missing") is None
    codex_engine.set_delivery_mcp({"command": "python", "args": []})
    await codex_engine.start()
    assert starts == 1
    await codex_engine.apply_endpoint("https://relay.example/v1", "sk-" + "abc" * 8)
    assert starts == 2 and closes == 1
    page = await codex_engine.list_sessions(page=0, limit=8)
    assert [i["id"] for i in page["items"]] == ["th-1"]
    assert page["has_previous"] is False and page["has_next"] is False
    ok, _detail, auth = await codex_engine.probe_endpoint("https://relay.example/v1", "sk-" + "abc" * 8)
    assert ok is True and auth == "api_key"
    await codex_engine.close()

    # ClaudeEngine unified helpers
    claude_dir = tmp_path / "claude_data"
    proj_dir = claude_dir / "projects" / "demo"
    proj_dir.mkdir(parents=True)
    sid = str(uuid.uuid4())
    session_file = proj_dir / f"{sid}.jsonl"
    session_file.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": sid,
                "uuid": "u1",
                "message": {"role": "user", "content": "Hello Claude"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (claude_dir / "settings.json").write_text("{}", encoding="utf-8")

    async def _fake_claude_proc(*args: str, **kwargs: Any) -> Any:
        _ = args
        env: Mapping[str, str] = kwargs.get("env") or {}
        if "ANTHROPIC_API_KEY" in env:
            return SimpleNamespace(
                pid=1,
                returncode=1,
                communicate=lambda _inp=None: asyncio.sleep(0, result=(b"", b"HTTP 401 unauthorized")),
                terminate=lambda: None,
                kill=lambda: None,
                wait=lambda: asyncio.sleep(0, result=1),
            )
        line = json.dumps({"type": "result", "is_error": False, "result": "Reachable."}).encode("utf-8")
        return SimpleNamespace(
            pid=2,
            returncode=0,
            communicate=lambda _inp=None: asyncio.sleep(0, result=(line + b"\n", b"")),
            terminate=lambda: None,
            kill=lambda: None,
            wait=lambda: asyncio.sleep(0, result=0),
        )

    claude_engine = ClaudeEngine(
        ClaudeEngineConfig(command="claude-fake", data_dir=claude_dir),
        process_factory=_fake_claude_proc,
    )
    await claude_engine.apply_endpoint("https://claude.example", "sk-ant-" + "demo" * 6, auth="bearer")
    assert claude_engine.config.endpoint_auth == "bearer"
    claude_engine.set_delivery_mcp({"command": "python", "args": []})
    await claude_engine.reload_config()
    c_page = await claude_engine.list_sessions(page=0, limit=8)
    assert len(c_page["items"]) == 1 and c_page["items"][0]["id"] == sid
    assert c_page["items"][0]["title"] == "Hello Claude"
    c_ok, _c_detail, detected_auth = await claude_engine.probe_endpoint(
        "https://claude.example", "sk-ant-" + "demo" * 6
    )
    assert c_ok is True and detected_auth == "bearer"

    # ModelCatalog data-driven specs
    catalog = ModelCatalog()
    with pytest.raises(ModelDiscoveryError, match="未知引擎"):
        await catalog.options("unknown", {"base_url": "https://x.invalid", "api_key": "k"})
    with pytest.raises(ModelDiscoveryError, match="/settings"):
        await catalog.options("codex", {})
    assert catalog.urls("https://relay.example/v1") == [
        "https://relay.example/v1/models",
        "https://relay.example/models",
    ]
    _ = httpx  # keep import validated


@pytest.mark.asyncio
async def test_topic_switch_engine_cwd_isolation_steer_fallback_scope_and_batches_general_topic(
    tmp_path: Path,
) -> None:
    from codex_tg.batches import Batches

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    cfg = _make_config(tmp_path)
    gate = asyncio.Event()
    codex = _StubEngine("codex", display_name="Codex", efforts=("low", "medium", "high", "xhigh"))
    claude = _StubEngine(
        "claude",
        display_name="Claude Code",
        efforts=("low", "medium", "high", "max"),
        steer_outcome=SteerOutcome.UNSUPPORTED,
        turn_gate=gate,
    )
    registry = EngineRegistry([codex, claude])
    tg = _StubTelegram()
    group_id = -100888999

    with UnifiedStorage(cfg.database_path) as storage:
        wm = WorkspaceManager(config=cfg, storage=storage, default_cwd=str(dir_a))
        wm.bind_group(group_id, bound_by_user_id=7, title="RegLab")

        # 1) Non-blocking 2: Topic switch_engine after /cd to dir_b MUST NOT pull dir_a's Claude session
        t1 = wm.resolve_workspace(group_id, topic_id=10, chat_type="supergroup")
        t1 = wm.switch_engine(t1.workspace_key, "claude", registry=registry)
        t1, claude_a = await wm.ensure_session(t1, registry)
        t1 = wm.switch_engine(t1.workspace_key, "codex", registry=registry)
        t1 = wm.change_directory(t1.workspace_key, str(dir_b))
        t1 = wm.switch_engine(t1.workspace_key, "claude", registry=registry)
        assert t1.session_id is None
        assert t1.session_id != claude_a.session_id

        # 2) Non-blocking 6: apply_steer_fallback validates chat_id & workspace_key before popping token
        scheduler = TaskScheduler(
            storage=storage,
            registry=registry,
            workspace_manager=wm,
            telegram=tg,
            sanitizer=Sanitizer(include_env_secrets=False),
            board_min_edit_interval=0.0,
            worker_idle_timeout=0.1,
        )
        try:
            await scheduler.submit_task(t1, user_id=7, text="hold-claude")
            await asyncio.wait_for(
                claude.active_started.setdefault(t1.workspace_key, asyncio.Event()).wait(), timeout=3.0
            )
            st = await scheduler.steer(t1.workspace_key, "follow-up")
            assert st.fallback_token is not None

            # Wrong chat_id or wrong workspace_key MUST be rejected WITHOUT consuming the token
            wrong_chat = await scheduler.apply_steer_fallback(
                st.fallback_token, "queue", chat_id=9, workspace_key=t1.workspace_key
            )
            assert wrong_chat.applied is False
            wrong_ws = await scheduler.apply_steer_fallback(
                st.fallback_token, "queue", chat_id=group_id, workspace_key=f"topic:{group_id}:999"
            )
            assert wrong_ws.applied is False

            # Matching scope succeeds using the intact token!
            ok = await scheduler.apply_steer_fallback(
                st.fallback_token, "queue", chat_id=group_id, workspace_key=t1.workspace_key
            )
            assert ok.applied is True and ok.task_id is not None

            gate.set()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if (
                    scheduler.active_count() == 0
                    and storage.tasks.active() is None
                    and storage.tasks.queue_count() == 0
                ):
                    break
                await asyncio.sleep(0.05)
        finally:
            await scheduler.shutdown()

        # 3) Non-blocking 4: Batches._send_text omits message_thread_id when topic_id == 0 (General topic)
        dummy_gw = SimpleNamespace(
            config=cfg,
            store=storage,
            telegram=tg,
            stop_event=asyncio.Event(),
            sanitize=lambda s: s,
        )
        batches = Batches(dummy_gw)
        await batches._send_text(group_id, "general-topic-msg", topic_id=0)
        assert tg.sent[-1] == (group_id, "general-topic-msg", None)
        await batches._send_text(group_id, "threaded-topic-msg", topic_id=42)
        assert tg.sent[-1] == (group_id, "threaded-topic-msg", 42)

