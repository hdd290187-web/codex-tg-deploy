"""Comprehensive tests for CodexEngine (0.173.0) and EngineRegistry."""
from __future__ import annotations

import ast
import asyncio
import inspect
import time
from collections.abc import AsyncIterator
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

import pytest
from openai_codex import (
    ApprovalMode,
    CodexConfig,
    CodexRpcError,
    InvalidRequestError,
    LocalImageInput,
    MethodNotFoundError,
    Sandbox,
    TextInput,
    TransportClosedError,
)
from openai_codex._goal import _GoalStreamClosed
from openai_codex.generated import v2_all as v2
from openai_codex.models import InitializeResponse, Notification, ServerInfo

from codex_tg.config_defaults import CODEX_BASELINE_VERSION, CODEX_REASONING_EFFORTS
from codex_tg.credentials import workspace_root
from codex_tg.engine import _codex_inspect
from codex_tg.engine import codex as codex_module
from codex_tg.engine import codex_events as codex_events_module
from codex_tg.engine import codex_ops as codex_ops_module
from codex_tg.engine.codex import CodexEngine, CodexEngineConfig
from codex_tg.engine.protocol import (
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
    PlanStepEvent,
    PlanStepStatus,
    SessionHandle,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
)
from codex_tg.engine.registry import EngineRegistry
from codex_tg.pre_instructions import (
    AGENTS_MD_END_MARKER,
    AGENTS_MD_START_MARKER,
    PromptStore,
)
from codex_tg.storage.db import StorageDB
from codex_tg.storage.goals import GoalStore


def _notif(method: str, payload: Any) -> Notification:
    return Notification(method=method, payload=payload)


class FakeGoalState:
    """Async-queue-backed stand-in for openai_codex._goal._GoalOperationState."""

    def __init__(self, thread_id: str, current_turn_id: str | None = None) -> None:
        self.thread_id = thread_id
        self.current_turn_id = current_turn_id
        self.queue: asyncio.Queue[Notification | BaseException] = asyncio.Queue()
        self.finished = False
        self.woken = False

    def push(self, notification: Notification) -> None:
        self.queue.put_nowait(notification)

    def current_turn(self) -> str | None:
        return self.current_turn_id

    def finish(self) -> None:
        self.finished = True

    def wake_notification_reader(self) -> None:
        self.woken = True
        self.queue.put_nowait(_GoalStreamClosed())


class FakeTurnHandle:
    """Fake AsyncTurnHandle that replays scripted Notifications."""

    def __init__(
        self,
        *,
        thread_id: str,
        turn_id: str,
        notifications: list[Notification],
        gate: asyncio.Event | None = None,
        after_first_event: asyncio.Event | None = None,
        steer_error: Exception | None = None,
        stream_error: Exception | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.id = turn_id
        self._notifications = list(notifications)
        self._gate = gate
        self._after_first_event = after_first_event
        self._steer_error = steer_error
        self._stream_error = stream_error
        self.steer_calls: list[tuple[str, Any]] = []
        self.interrupted = False

    async def steer(self, input_items: Any) -> v2.TurnSteerResponse:
        # Records (expectedTurnId=self.id, input_items) matching SDK AsyncTurnHandle.steer
        self.steer_calls.append((self.id, input_items))
        if self._steer_error is not None:
            raise self._steer_error
        return v2.TurnSteerResponse(turn_id=self.id)

    async def interrupt(self) -> v2.TurnInterruptResponse:
        self.interrupted = True
        if self._gate is not None:
            self._gate.set()
        return v2.TurnInterruptResponse()

    async def stream(self) -> AsyncIterator[Notification]:
        for idx, notif in enumerate(self._notifications):
            if idx == 0:
                yield notif
                if self._after_first_event is not None:
                    self._after_first_event.set()
                if self._gate is not None:
                    await self._gate.wait()
            else:
                yield notif
        if self._stream_error is not None:
            raise self._stream_error


class FakeThread:
    """Fake AsyncThread recording turn invocations and guarding against blind read()."""

    def __init__(self, thread_id: str, client: FakeCodexClient) -> None:
        self.id = thread_id
        self._client = client
        self.turn_calls: list[dict[str, Any]] = []
        self.read_calls = 0

    async def read(self, *, include_turns: bool = False) -> Any:
        self.read_calls += 1
        raise AssertionError("Blind polling via thread.read() must never be called!")

    async def turn(
        self,
        input_items: Any,
        *,
        approval_mode: Any = None,
        cwd: str | None = None,
        effort: Any = None,
        model: str | None = None,
        sandbox: Any = None,
        **kwargs: Any,
    ) -> FakeTurnHandle:
        self.turn_calls.append(
            {
                "input": input_items,
                "approval_mode": approval_mode,
                "cwd": cwd,
                "effort": effort,
                "model": model,
                "sandbox": sandbox,
                **kwargs,
            }
        )
        handle = self._client.next_turn_handle(self.id)
        return handle


class FakeRawClient:
    """Fake AsyncCodexClient supporting ThreadGoal, steer, and event-driven compact."""

    def __init__(self) -> None:
        self.events_log: list[tuple[str, Any]] = []
        self.request_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.steer_calls: list[tuple[str, str, Any]] = []
        self.pause_calls: list[str] = []
        self.clear_calls: list[str] = []
        self.interrupt_calls: list[tuple[str, str]] = []
        self.cancel_calls: list[FakeGoalState] = []
        self.compact_calls: list[str] = []
        self.registered_states: list[FakeGoalState] = []
        self.unregistered_states: list[FakeGoalState] = []
        self.goal_scripts: dict[str, list[Notification]] = {}
        self.compact_scripts: dict[str, list[Notification]] = {}
        self.goal_active_states: dict[str, FakeGoalState] = {}
        self.goal_started_gate: asyncio.Event | None = None
        self.goal_release_gate: asyncio.Event | None = None
        self.compact_started_gate: asyncio.Event | None = None
        self.compact_release_gate: asyncio.Event | None = None
        self.on_cancel_push: list[Notification] | None = None
        self.start_goal_error: Exception | None = None
        self.register_goal_error: Exception | None = None
        self.request_error: Exception | None = None
        self.compact_error: Exception | None = None
        self.compact_errors: list[Exception] = []

    def register_goal_operation(self, thread_id: str) -> FakeGoalState:
        self.events_log.append(("register_goal_operation", thread_id))
        if self.register_goal_error is not None:
            raise self.register_goal_error
        if thread_id in self.goal_active_states:
            raise RuntimeError(
                f"goal operation already active for thread: {thread_id}"
            )
        state = FakeGoalState(thread_id=thread_id)
        self.registered_states.append(state)
        self.goal_active_states[thread_id] = state
        return state

    def unregister_goal_operation(self, state: FakeGoalState) -> None:
        self.events_log.append(("unregister_goal_operation", state.thread_id))
        self.unregistered_states.append(state)
        if self.goal_active_states.get(state.thread_id) is state:
            self.goal_active_states.pop(state.thread_id, None)

    async def start_goal_operation(
        self, thread_id: str, objective: str
    ) -> tuple[FakeGoalState, str]:
        self.events_log.append(("start_goal_operation", (thread_id, objective)))
        if self.start_goal_error is not None:
            raise self.start_goal_error
        if thread_id in self.goal_active_states:
            raise RuntimeError(
                f"goal operation already active for thread: {thread_id}"
            )
        logical_turn_id = f"goal-turn-{thread_id}"
        state = FakeGoalState(thread_id=thread_id, current_turn_id=logical_turn_id)
        self.registered_states.append(state)
        self.goal_active_states[thread_id] = state
        for notif in self.goal_scripts.get(thread_id, []):
            state.push(notif)
        return state, logical_turn_id

    async def next_goal_notification(self, state: FakeGoalState) -> Notification:
        if (
            self.goal_started_gate is not None
            and self.goal_started_gate.is_set()
            and self.goal_release_gate is not None
        ):
            await self.goal_release_gate.wait()
        item = await state.queue.get()
        if isinstance(item, BaseException):
            raise item
        if self.goal_started_gate is not None and isinstance(
            item.payload, v2.TurnStartedNotification
        ):
            state.current_turn_id = item.payload.turn.id
            self.goal_started_gate.set()
        return item

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        response_model: type[Any],
    ) -> Any:
        self.events_log.append(("request", (method, params)))
        self.request_calls.append((method, params))
        if self.request_error is not None:
            raise self.request_error
        if response_model is v2.ThreadGoalSetResponse:
            assert params is not None
            return v2.ThreadGoalSetResponse(
                goal=v2.ThreadGoal(
                    created_at=100,
                    objective=str(params.get("objective", "")),
                    status=v2.ThreadGoalStatus(params.get("status", "active")),
                    thread_id=str(params["threadId"]),
                    time_used_seconds=0,
                    token_budget=params.get("tokenBudget"),
                    tokens_used=0,
                    updated_at=100,
                )
            )
        raise AssertionError(f"Unexpected request model: {response_model}")

    async def pause_goal(self, thread_id: str) -> v2.ThreadGoalSetResponse:
        self.events_log.append(("pause_goal", thread_id))
        self.pause_calls.append(thread_id)
        return v2.ThreadGoalSetResponse(
            goal=v2.ThreadGoal(
                created_at=100,
                objective="paused objective",
                status=v2.ThreadGoalStatus.paused,
                thread_id=thread_id,
                time_used_seconds=25,
                token_budget=500_000,
                tokens_used=4200,
                updated_at=125,
            )
        )

    async def thread_goal_clear(self, thread_id: str) -> v2.ThreadGoalClearResponse:
        self.events_log.append(("thread_goal_clear", thread_id))
        self.clear_calls.append(thread_id)
        return v2.ThreadGoalClearResponse(cleared=True)

    async def cancel_goal_operation(self, state: FakeGoalState) -> None:
        self.events_log.append(("cancel_goal_operation", state.thread_id))
        self.cancel_calls.append(state)
        if self.goal_release_gate is not None:
            self.goal_release_gate.set()
        if self.on_cancel_push:
            for notif in self.on_cancel_push:
                state.push(notif)

    async def turn_steer(
        self, thread_id: str, expected_turn_id: str, input_items: Any
    ) -> v2.TurnSteerResponse:
        self.events_log.append(("turn_steer", (thread_id, expected_turn_id, input_items)))
        self.steer_calls.append((thread_id, expected_turn_id, input_items))
        return v2.TurnSteerResponse(turn_id=expected_turn_id)

    async def turn_interrupt(
        self, thread_id: str, turn_id: str
    ) -> v2.TurnInterruptResponse:
        self.interrupt_calls.append((thread_id, turn_id))
        return v2.TurnInterruptResponse()

    async def thread_compact(self, thread_id: str) -> v2.ThreadCompactStartResponse:
        self.events_log.append(("thread_compact", thread_id))
        self.compact_calls.append(thread_id)
        if self.compact_errors:
            raise self.compact_errors.pop(0)
        if self.compact_error is not None:
            raise self.compact_error
        if self.compact_started_gate is not None:
            self.compact_started_gate.set()
        if self.compact_release_gate is not None:
            await self.compact_release_gate.wait()
        state = self.goal_active_states.get(thread_id)
        if state is not None and thread_id in self.compact_scripts:
            for notif in self.compact_scripts[thread_id]:
                state.push(notif)
        return v2.ThreadCompactStartResponse()


class FakeCodexClient:
    """Fake AsyncCodex recording config, thread_start, thread_resume, and exposing _client."""

    def __init__(self, sdk_config: CodexConfig) -> None:
        self.sdk_config = sdk_config
        self._client = FakeRawClient()
        self.entered = False
        self.closed = False
        self._init: InitializeResponse | None = None
        self.metadata_error: Exception | None = None
        self.thread_start_calls: list[dict[str, Any]] = []
        self.thread_resume_calls: list[dict[str, Any]] = []
        self.resume_errors: dict[str, Exception] = {}
        self.resume_started_gate: asyncio.Event | None = None
        self.resume_release_gate: asyncio.Event | None = None
        self.threads: dict[str, FakeThread] = {}
        self._turn_handles: dict[str, list[FakeTurnHandle]] = {}
        self._next_id = 1

    async def __aenter__(self) -> FakeCodexClient:
        self.entered = True
        self._init = InitializeResponse(
            serverInfo=ServerInfo(name="codex-app-server", version=CODEX_BASELINE_VERSION),
            userAgent=f"codex/{CODEX_BASELINE_VERSION}",
        )
        return self

    async def close(self) -> None:
        self.closed = True
        self._init = None

    @property
    def metadata(self) -> InitializeResponse:
        if self.metadata_error is not None:
            raise self.metadata_error
        if self._init is None:
            raise RuntimeError("FakeCodexClient not initialized")
        return self._init

    def enqueue_handle(self, thread_id: str, handle: FakeTurnHandle) -> None:
        self._turn_handles.setdefault(thread_id, []).append(handle)

    def next_turn_handle(self, thread_id: str) -> FakeTurnHandle:
        queue = self._turn_handles.get(thread_id)
        if not queue:
            raise AssertionError(f"No FakeTurnHandle enqueued for thread {thread_id}")
        return queue.pop(0)

    async def thread_start(self, **kwargs: Any) -> FakeThread:
        self.thread_start_calls.append(kwargs)
        thread_id = f"thread-{self._next_id}"
        self._next_id += 1
        thread = FakeThread(thread_id, self)
        self.threads[thread_id] = thread
        return thread

    async def thread_resume(self, thread_id: str, **kwargs: Any) -> FakeThread:
        self._client.events_log.append(("thread_resume", thread_id))
        self.thread_resume_calls.append({"thread_id": thread_id, **kwargs})
        if self.resume_started_gate is not None:
            self.resume_started_gate.set()
        if self.resume_release_gate is not None:
            await self.resume_release_gate.wait()
        err = self.resume_errors.pop(thread_id, None)
        if err is not None:
            raise err
        thread = self.threads.get(thread_id) or FakeThread(thread_id, self)
        self.threads[thread_id] = thread
        return thread


class StubClaudeEngine:
    """Minimal AgentEngine-compliant stub for multi-engine EngineRegistry tests."""

    def __init__(
        self,
        *,
        fail_start: bool = False,
        fail_close: bool = False,
        fail_health: bool = False,
    ) -> None:
        self.started = False
        self.closed = False
        self._fail_start = fail_start
        self._fail_close = fail_close
        self._fail_health = fail_health

    @property
    def engine_id(self) -> EngineId:
        return "claude"

    @property
    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(
            engine_id="claude",
            display_name="Claude Code",
            baseline_version="2.1.332",
            supports_native_goal=False,
            supports_live_steer=False,
            supports_native_compact=False,
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=False,
            supports_mcp=True,
            supported_efforts=("low", "medium", "high", "xhigh", "max"),
        )

    async def start(self) -> None:
        if self._fail_start:
            raise RuntimeError("claude startup failed")
        self.started = True

    async def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise RuntimeError("claude close failed")

    async def health_check(self) -> EngineHealth:
        if self._fail_health:
            raise RuntimeError("claude health probe crashed")
        return EngineHealth(healthy=self.started, detail="ok", version="2.1.332")

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        return SessionHandle(
            engine_id="claude",
            session_id="claude-1",
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
        )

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
        return SessionHandle(
            engine_id="claude",
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=model,
            effort=effort,
        )

    async def run_turn(
        self, request: TurnRequest, *, on_event: EventCallback | None = None
    ) -> TurnResult:
        return TurnResult(
            engine_id="claude",
            session_id=request.session.session_id,
            turn_id="t1",
            status=TurnStatus.COMPLETED,
            final_text="",
        )

    async def run_goal(
        self, request: TurnRequest, *, on_event: EventCallback | None = None
    ) -> TurnResult:
        return await self.run_turn(request, on_event=on_event)

    async def steer(self, request: SteerRequest) -> SteerResult:
        return SteerResult(outcome=SteerOutcome.UNSUPPORTED, detail="unsupported")

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        return False

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        return GoalStateEvent(session_id=session_id, status=GoalStatus.PAUSED)

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        return GoalStateEvent(session_id=session_id, status=GoalStatus.CLEARED)

    async def compact(
        self, session_id: str, *, cwd: str | None = None
    ) -> CompactResult:
        return CompactResult(
            outcome=CompactOutcome.AUTO_MANAGED, detail="auto", session_id=session_id
        )


@pytest.fixture(autouse=True)
def isolate_workspaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("CODEX_TG_EXECUTION_MODE", raising=False)


def _workspace(relative: str) -> str:
    path = workspace_root() / relative
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _make_engine(
    config: CodexEngineConfig | None = None,
    *,
    goal_store: GoalStore | None = None,
) -> tuple[CodexEngine, list[FakeCodexClient]]:
    created: list[FakeCodexClient] = []

    def factory(sdk_config: CodexConfig) -> FakeCodexClient:
        client = FakeCodexClient(sdk_config)
        created.append(client)
        return client

    config = config or CodexEngineConfig()
    if not config.endpoint_api_key and config.codex_home is None:
        config.endpoint_api_key = "synthetic-fake-client-key"
    engine = CodexEngine(
        config,
        goal_store=goal_store,
        client_factory=factory,
    )
    return engine, created


# ---------------------------------------------------------------------------
# 1. Protocol conformance, Capabilities, Health Check, and EngineRegistry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protocol_conformance_capabilities_and_health() -> None:
    engine, clients = _make_engine()
    assert isinstance(engine, AgentEngine)
    typed_ref: AgentEngine = engine
    assert typed_ref.engine_id == "codex"

    caps = engine.capabilities
    assert caps.engine_id == "codex"
    assert caps.display_name == "Codex"
    assert caps.baseline_version == CODEX_BASELINE_VERSION
    assert caps.supports_native_goal is True
    assert caps.supports_live_steer is True
    assert caps.supports_native_compact is True
    assert caps.supports_auto_compact is True
    assert caps.supports_subagent_tracking is True
    assert caps.supports_plan_steps is True
    assert caps.supports_websockets is True
    assert caps.supports_mcp is True
    assert caps.supported_efforts == CODEX_REASONING_EFFORTS

    # Before start: unhealthy
    before = await engine.health_check()
    assert before.healthy is False

    # After start: healthy with version metadata (default HTTP SSE -> websockets_enabled=False)
    await engine.start()
    ready = await engine.health_check()
    assert ready.healthy is True
    assert ready.version == CODEX_BASELINE_VERSION
    assert ready.metadata["websockets_enabled"] is False

    # Metadata failure reports unhealthy safely
    clients[0].metadata_error = RuntimeError(f"broken pipe {engine.config.endpoint_api_key}")
    degraded = await engine.health_check()
    assert degraded.healthy is False
    assert "broken pipe" in degraded.detail
    assert "synthetic-fake-client-key" not in degraded.detail and "[REDACTED]" in degraded.detail

    # After close: unhealthy again
    await engine.close()
    assert clients[0].closed is True
    after = await engine.health_check()
    assert after.healthy is False


@pytest.mark.asyncio
async def test_health_uses_server_then_installed_sdk_or_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, clients = _make_engine()
    await engine.start()

    def installed_version(name: str) -> str:
        assert name == "openai-codex"
        return "0.172.0"

    def unavailable(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(_codex_inspect, "distribution_version", installed_version)
    clients[0]._init = InitializeResponse(serverInfo=ServerInfo(version="0.171.0"))
    assert (await engine.health_check()).version == "0.171.0"
    clients[0]._init = InitializeResponse()
    assert (await engine.health_check()).version == "0.172.0"
    monkeypatch.setattr(_codex_inspect, "distribution_version", unavailable)
    health = await engine.health_check()
    assert health.healthy and health.version is None
    assert health.metadata["baseline_version"] == CODEX_BASELINE_VERSION
    await engine.close()


@pytest.mark.asyncio
async def test_engine_registry_lifecycle_and_fault_isolated_health() -> None:
    codex_engine, clients = _make_engine()
    claude_engine = StubClaudeEngine(fail_health=True)
    registry = EngineRegistry()

    with pytest.raises(TypeError):
        registry.register(object())  # type: ignore[arg-type]

    registry.register(codex_engine)
    assert len(registry) == 1
    assert "codex" in registry
    assert "CODEX" in registry
    assert registry.has(" codex ")
    assert registry.get("codex") is codex_engine
    assert registry.get("unknown") is None
    assert registry.require("codex") is codex_engine

    with pytest.raises(KeyError):
        registry.require("claude")

    # Duplicate blocked unless replace=True
    with pytest.raises(ValueError, match="already registered"):
        registry.register(codex_engine)
    registry.register(codex_engine, replace=True)

    registry.register(claude_engine)
    assert registry.engine_ids() == ("codex", "claude")
    assert list(registry) == ["codex", "claude"]
    assert registry.all() == (codex_engine, claude_engine)
    assert registry.capabilities("codex").supports_websockets is True
    assert set(registry.capabilities().keys()) == {"codex", "claude"}
    assert set(registry.all_capabilities().keys()) == {"codex", "claude"}

    await registry.start_all()
    assert clients[0].entered is True
    assert claude_engine.started is True

    # Health check isolates failing Claude probe while Codex still reports healthy
    report = await registry.health_check_all()
    assert report["codex"].healthy is True
    assert report["claude"].healthy is False
    assert "claude health probe crashed" in report["claude"].detail

    await registry.close_all()
    assert clients[0].closed is True
    assert claude_engine.closed is True

    removed = registry.unregister("claude")
    assert removed is claude_engine
    assert registry.unregister("missing") is None


@pytest.mark.asyncio
async def test_engine_registry_start_rollback_and_close_all_resilience() -> None:
    codex_engine, clients = _make_engine()
    failing_claude = StubClaudeEngine(fail_start=True)
    registry = EngineRegistry([codex_engine, failing_claude])

    with pytest.raises(RuntimeError, match="claude startup failed"):
        await registry.start_all()
    # Codex was rolled back and closed after Claude failed to start
    assert clients[0].closed is True

    # close_all still closes Codex even if Claude raises during close
    codex2, clients2 = _make_engine()
    flaky_close_claude = StubClaudeEngine(fail_close=True)
    reg2 = EngineRegistry([codex2, flaky_close_claude])
    await reg2.start_all()
    with pytest.raises(RuntimeError, match="claude close failed"):
        await reg2.close_all()
    assert clients2[0].closed is True
    assert flaky_close_claude.closed is True


# ---------------------------------------------------------------------------
# 2. Startup Config: WebSockets, Delivery MCP, AGENTS.md, developer_instructions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_config_websockets_mcp_agents_md_and_dev_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure no legacy local HTTP proxy symbol, import, or attribute exists across codex modules
    forbidden_proxy_symbol = "Responses" + "Adapter"
    for mod in (codex_module, codex_ops_module, codex_events_module):
        tree = ast.parse(inspect.getsource(mod))
        referenced_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                referenced_names.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced_names.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    referenced_names.add(alias.name)
            elif isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                referenced_names.add(node.name)
        assert forbidden_proxy_symbol not in referenced_names
        assert not hasattr(mod, forbidden_proxy_symbol)

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-tg")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-openai")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    agents_file = codex_home / "AGENTS.md"
    agents_file.write_text("# User Rules\nKeep commits small.\n", encoding="utf-8")

    prompt_store = PromptStore(tmp_path / "state" / "pre-instructions.txt")
    prompt_store.save("Always reply in concise Chinese.")

    config = CodexEngineConfig(
        default_model="gpt-6.2-sol",
        default_effort="xhigh",
        plan_reasoning_effort="max",
        endpoint_base_url="https://relay.example.com/v1",
        endpoint_api_key="sk-relay-secret",
        codex_home=codex_home,
        default_cwd=str(tmp_path),
        delivery_mcp={
            "command": "/usr/bin/python3",
            "args": ["-m", "codex_tg.delivery_mcp"],
            "env": {"CHAT_ID": "12345"},
        },
        prompt_store=prompt_store,
        prompt_enabled=True,
        auto_compact_token_limit=850_000,
    )
    engine, clients = _make_engine(config)
    await engine.start()

    sdk_cfg = clients[0].sdk_config
    assert sdk_cfg.env is not None
    assert "TELEGRAM_BOT_TOKEN" not in sdk_cfg.env
    assert "OPENAI_API_KEY" not in sdk_cfg.env
    assert "HTTP_PROXY" not in sdk_cfg.env
    assert sdk_cfg.env["CODEX_TG_API_KEY"] == "sk-relay-secret"
    assert sdk_cfg.env["CODEX_HOME"] == str(codex_home)

    overrides = set(sdk_cfg.config_overrides)
    # v3.0.1: build_sdk_config never injects supports_websockets=true; config.toml governs transport.
    assert not any("supports_websockets" in item for item in overrides)
    assert 'model_providers.codex_tg.wire_api="responses"' in overrides
    assert 'model_providers.codex_tg.requires_openai_auth=false' in overrides
    assert 'model_providers.codex_tg.base_url="https://relay.example.com/v1"' in overrides
    assert not any("model_catalog_url" in value for value in overrides)
    assert 'mcp_servers.telegram.command="/usr/bin/python3"' in overrides
    assert 'mcp_servers.telegram.args=["-m", "codex_tg.delivery_mcp"]' in overrides
    assert "mcp_servers.telegram.required=false" in overrides
    assert "mcp_servers.telegram.tool_timeout_sec=120" in overrides
    assert 'mcp_servers.telegram.env.CHAT_ID="12345"' in overrides
    assert "model_auto_compact_token_limit=850000" in overrides

    # Without endpoint_base_url, build_sdk_config also never injects supports_websockets=true
    no_ep_engine, _ = _make_engine(CodexEngineConfig(codex_home=codex_home))
    no_ep_overrides = no_ep_engine.build_sdk_config().config_overrides
    assert not any("supports_websockets" in item for item in no_ep_overrides)

    # AGENTS.md preserves user content and syncs managed block
    synced_agents = agents_file.read_text(encoding="utf-8")
    assert "# User Rules" in synced_agents
    assert AGENTS_MD_START_MARKER in synced_agents
    assert "Always reply in concise Chinese." in synced_agents
    assert AGENTS_MD_END_MARKER in synced_agents

    # create_session injects composed developer_instructions and plan_mode_reasoning_effort
    session = await engine.create_session(
        cwd=_workspace("workspace/alpha"),
        workspace_key="chat:1:topic:10",
        developer_instructions="Run pytest before replying.",
    )
    start_call = clients[0].thread_start_calls[0]
    assert start_call["cwd"] == _workspace("workspace/alpha")
    assert start_call["sandbox"] == Sandbox.workspace_write
    assert start_call["approval_mode"] == ApprovalMode.deny_all
    assert start_call["model"] == "gpt-6.2-sol"
    assert start_call["model_provider"] == "codex_tg"
    assert start_call["config"] == {"plan_mode_reasoning_effort": "max"}
    assert start_call["developer_instructions"] == (
        "Always reply in concise Chinese.\n\nRun pytest before replying."
    )

    # resume_session passes official developer_instructions too
    resumed = await engine.resume_session(
        session.session_id,
        cwd=_workspace("workspace/alpha"),
        workspace_key="chat:1:topic:10",
    )
    assert resumed.session_id == session.session_id
    resume_call = clients[0].thread_resume_calls[0]
    assert resume_call["developer_instructions"] == "Always reply in concise Chinese."

    # Missing rollout safely falls back to a fresh session
    clients[0].resume_errors["stale-thread"] = RuntimeError(
        "No rollout found for thread id stale-thread"
    )
    fallback = await engine.resume_session(
        "stale-thread",
        cwd=_workspace("workspace/alpha"),
        workspace_key="chat:1:topic:10",
    )
    assert fallback.session_id != "stale-thread"
    assert fallback.metadata["resumed_fallback_from"] == "stale-thread"

    # Explicit extra_config_overrides for supports_websockets=false / true pass through verbatim
    ws_false_engine, _ = _make_engine(
        CodexEngineConfig(
            codex_home=codex_home,
            extra_config_overrides=("model_providers.codex_tg.supports_websockets=false",),
        )
    )
    assert (
        "model_providers.codex_tg.supports_websockets=false"
        in ws_false_engine.build_sdk_config().config_overrides
    )
    ws_true_engine, _ = _make_engine(
        CodexEngineConfig(
            codex_home=codex_home,
            extra_config_overrides=("model_providers.codex_tg.supports_websockets=true",),
        )
    )
    assert (
        "model_providers.codex_tg.supports_websockets=true"
        in ws_true_engine.build_sdk_config().config_overrides
    )

    # health_check().metadata["websockets_enabled"] accurately reflects config.toml & overrides
    cfg_file = codex_home / "config.toml"
    cfg_file.write_text(
        'model_provider = "codex_tg"\n[model_providers.codex_tg]\nname = "Relay"\nbase_url = "https://relay.example.com/v1"\n',
        encoding="utf-8",
    )
    assert (await engine.health_check()).metadata["websockets_enabled"] is False

    cfg_file.write_text(
        'model_provider = "codex_tg"\n[model_providers.codex_tg]\nname = "Relay"\nbase_url = "https://relay.example.com/v1"\nsupports_websockets = true\n',
        encoding="utf-8",
    )
    assert (await engine.health_check()).metadata["websockets_enabled"] is True

    # Override supports_websockets=false takes precedence over config.toml=true
    await ws_false_engine.start()
    assert (await ws_false_engine.health_check()).metadata["websockets_enabled"] is False
    await ws_false_engine.close()

    # Override supports_websockets=true takes precedence over config.toml=false
    cfg_file.write_text(
        'model_provider = "codex_tg"\n[model_providers.codex_tg]\nname = "Relay"\nbase_url = "https://relay.example.com/v1"\nsupports_websockets = false\n',
        encoding="utf-8",
    )
    assert (await engine.health_check()).metadata["websockets_enabled"] is False
    await ws_true_engine.start()
    assert (await ws_true_engine.health_check()).metadata["websockets_enabled"] is True
    await ws_true_engine.close()

    # Non-matching provider override, custom model_provider fallback, and malformed config.toml
    other_prov_engine, _ = _make_engine(
        CodexEngineConfig(
            codex_home=codex_home,
            extra_config_overrides=(
                "",
                "model_providers.other.supports_websockets=true",
            ),
        )
    )
    await other_prov_engine.start()
    assert (await other_prov_engine.health_check()).metadata["websockets_enabled"] is False

    # When endpoint_base_url is unset and default provider_id is absent, fall back to config.toml's model_provider
    cfg_file.write_text(
        'model_provider = "custom_relay"\n[model_providers.custom_relay]\nname = "Custom"\nbase_url = "https://custom.example.com/v1"\nsupports_websockets = true\n',
        encoding="utf-8",
    )
    assert (await other_prov_engine.health_check()).metadata["websockets_enabled"] is True

    cfg_file.write_text("broken = [toml", encoding="utf-8")
    assert (await other_prov_engine.health_check()).metadata["websockets_enabled"] is False
    await other_prov_engine.close()


# ---------------------------------------------------------------------------
# 3. Full run_turn Event Stream Replay with Real v2_all Pydantic Models
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_turn_full_v2_event_mapping_and_attachments() -> None:
    engine, clients = _make_engine()
    await engine.start()
    session = await engine.create_session(
        cwd=_workspace("repo/main"), workspace_key="chat:1:main"
    )

    notifications = [
        _notif(
            "item/reasoning/summaryTextDelta",
            v2.ReasoningSummaryTextDeltaNotification(
                delta="Analyzing architecture...",
                item_id="reason-1",
                summary_index=0,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/reasoning/textDelta",
            v2.ReasoningTextDeltaNotification(
                content_index=0,
                delta="Checking invariants.",
                item_id="reason-1",
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "turn/plan/updated",
            v2.TurnPlanUpdatedNotification(
                explanation="Execution checklist",
                plan=[
                    v2.TurnPlanStep(
                        step="Inspect files", status=v2.TurnPlanStepStatus.completed
                    ),
                    v2.TurnPlanStep(
                        step="Implement engine",
                        status=v2.TurnPlanStepStatus.in_progress,
                    ),
                    v2.TurnPlanStep(
                        step="Run pytest", status=v2.TurnPlanStepStatus.pending
                    ),
                ],
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/plan/delta",
            v2.PlanDeltaNotification(
                delta="- Verify mypy strict",
                item_id="plan-1",
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                item=v2.ThreadItem(
                    root=v2.CommandExecutionThreadItem(
                        id="cmd-1",
                        command="pytest -q",
                        command_actions=[],
                        cwd=v2.LegacyAppPathString(root=_workspace("repo/main")),
                        status=v2.CommandExecutionStatus.in_progress,
                        type="commandExecution",
                    )
                ),
                started_at_ms=1000,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.CommandExecutionThreadItem(
                        id="cmd-1",
                        command="pytest -q",
                        command_actions=[],
                        cwd=v2.LegacyAppPathString(root=_workspace("repo/main")),
                        exit_code=0,
                        aggregated_output="12 passed",
                        status=v2.CommandExecutionStatus.completed,
                        type="commandExecution",
                    )
                ),
                completed_at_ms=1100,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.FileChangeThreadItem(
                        id="fc-1",
                        changes=[
                            v2.FileUpdateChange(
                                diff="+1",
                                kind=v2.PatchChangeKind(
                                    root=v2.UpdatePatchChangeKind(
                                        move_path=None, type="update"
                                    )
                                ),
                                path="gateway/codex_tg/engine/codex.py",
                            ),
                            v2.FileUpdateChange(
                                diff="+2",
                                kind=v2.PatchChangeKind(
                                    root=v2.AddPatchChangeKind(type="add")
                                ),
                                path="gateway/codex_tg/engine/registry.py",
                            ),
                        ],
                        status=v2.PatchApplyStatus.completed,
                        type="fileChange",
                    )
                ),
                completed_at_ms=1200,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.McpToolCallThreadItem(
                        id="mcp-1",
                        arguments={"path": "report.pdf"},
                        server="telegram",
                        tool="send_document",
                        status=v2.McpToolCallStatus.completed,
                        result=v2.McpToolCallResult(
                            content=["ok"], structured_content={"delivered": True}
                        ),
                        type="mcpToolCall",
                    )
                ),
                completed_at_ms=1250,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.WebSearchThreadItem(
                        id="ws-1",
                        query="openai codex 0.173 websocket",
                        type="webSearch",
                    )
                ),
                completed_at_ms=1300,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.DynamicToolCallThreadItem(
                        id="dt-1",
                        arguments={},
                        status=v2.DynamicToolCallStatus.completed,
                        success=True,
                        tool="repo_audit",
                        type="dynamicToolCall",
                    )
                ),
                completed_at_ms=1320,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.CollabAgentToolCallThreadItem(
                        id="collab-1",
                        agents_states={
                            "sub-a": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.pending_init,
                                message="booting",
                            ),
                            "sub-b": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.running,
                                message="checking tests",
                            ),
                            "sub-c": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.completed,
                                message="all green",
                            ),
                            "sub-d": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.errored,
                                message="syntax error",
                            ),
                            "sub-e": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.interrupted,
                                message=None,
                            ),
                            "sub-f": v2.CollabAgentState(
                                status=v2.CollabAgentStatus.shutdown,
                                message="done",
                            ),
                        },
                        model="gpt-6.2-sol",
                        prompt="parallel review",
                        reasoning_effort=v2.ReasoningEffort.high,
                        receiver_thread_ids=[
                            "sub-a",
                            "sub-b",
                            "sub-c",
                            "sub-d",
                            "sub-e",
                            "sub-f",
                        ],
                        sender_thread_id=session.session_id,
                        status=v2.CollabAgentToolCallStatus.in_progress,
                        tool=v2.CollabAgentTool.spawn_agent,
                        type="collabAgentToolCall",
                    )
                ),
                completed_at_ms=1350,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        # Empty CollabAgent fallback produces summary SubAgentEvent using item.id
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                item=v2.ThreadItem(
                    root=v2.CollabAgentToolCallThreadItem(
                        id="collab-summary",
                        agents_states={},
                        model="gpt-6.2-sol",
                        prompt="list agents",
                        reasoning_effort=None,
                        receiver_thread_ids=[],
                        sender_thread_id=session.session_id,
                        status=v2.CollabAgentToolCallStatus.completed,
                        tool=v2.CollabAgentTool.list_agents,
                        type="collabAgentToolCall",
                    )
                ),
                started_at_ms=1360,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                item=v2.ThreadItem(
                    root=v2.SubAgentActivityThreadItem(
                        id="subact-1",
                        agent_path="agents/reviewer",
                        agent_thread_id="sub-rev-1",
                        kind=v2.SubAgentActivityKind.started,
                        model="gpt-6.2-sol",
                        reasoning_effort=v2.ReasoningEffort.medium,
                        type="subAgentActivity",
                    )
                ),
                started_at_ms=1370,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.ContextCompactionThreadItem(
                        id="compact-item-1",
                        type="contextCompaction",
                    )
                ),
                completed_at_ms=1380,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "thread/compacted",
            v2.ContextCompactedNotification(thread_id=session.session_id, turn_id="turn-1"),
        ),
        _notif(
            "thread/tokenUsage/updated",
            v2.ThreadTokenUsageUpdatedNotification(
                thread_id=session.session_id,
                turn_id="turn-1",
                token_usage=v2.ThreadTokenUsage(
                    last=v2.TokenUsageBreakdown(
                        input_tokens=12_000,
                        output_tokens=1_500,
                        cached_input_tokens=4_000,
                        cache_write_input_tokens=600,
                        reasoning_output_tokens=450,
                        total_tokens=13_500,
                    ),
                    total=v2.TokenUsageBreakdown(
                        input_tokens=42_000,
                        output_tokens=5_000,
                        cached_input_tokens=10_000,
                        cache_write_input_tokens=1_200,
                        reasoning_output_tokens=1_500,
                        total_tokens=47_000,
                    ),
                    model_context_window=1_050_000,
                ),
            ),
        ),
        _notif(
            "error",
            v2.ErrorNotification(
                thread_id=session.session_id,
                turn_id="turn-1",
                will_retry=True,
                error=v2.TurnError(message="transient rate limit"),
            ),
        ),
        _notif(
            "item/agentMessage/delta",
            v2.AgentMessageDeltaNotification(
                delta="Implemented ",
                item_id="msg-1",
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        # Commentary must NOT overwrite final_answer
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.AgentMessageThreadItem(
                        id="msg-commentary",
                        phase=v2.MessagePhase.commentary,
                        text="Interim commentary",
                        type="agentMessage",
                    )
                ),
                completed_at_ms=1450,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.AgentMessageThreadItem(
                        id="msg-final",
                        phase=v2.MessagePhase.final_answer,
                        text="Implemented CodexEngine cleanly.",
                        type="agentMessage",
                    )
                ),
                completed_at_ms=1500,
                thread_id=session.session_id,
                turn_id="turn-1",
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="turn-1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    handle = FakeTurnHandle(
        thread_id=session.session_id,
        turn_id="turn-1",
        notifications=notifications,
    )
    clients[0].enqueue_handle(session.session_id, handle)

    events: list[AgentEvent] = []
    request = TurnRequest(
        session=session,
        prompt="Build CodexEngine",
        workspace_key="chat:1:main",
        effort="xhigh",
        attachments=(
            AttachmentRef(
                path="/tmp/arch.png",
                filename="arch.png",
                mime_type="image/png",
                caption="diagram",
            ),
            AttachmentRef(
                path="/tmp/spec.md",
                filename="spec.md",
                mime_type="text/markdown",
            ),
        ),
    )
    result = await engine.run_turn(request, on_event=events.append)

    # Verify attachment conversion (LocalImageInput + TextInput)
    turn_inputs = clients[0].threads[session.session_id].turn_calls[0]["input"]
    assert isinstance(turn_inputs[0], TextInput)
    assert isinstance(turn_inputs[1], LocalImageInput)
    assert turn_inputs[1].path == "/tmp/arch.png"
    assert any(
        isinstance(item, TextInput) and "/tmp/spec.md" in item.text
        for item in turn_inputs
    )

    assert result.status == TurnStatus.COMPLETED
    assert result.final_text == "Implemented CodexEngine cleanly."
    assert result.usage is not None
    assert result.usage.input_tokens == 12_000
    assert result.usage.output_tokens == 1_500
    assert result.usage.cached_input_tokens == 4_000
    assert result.usage.cache_creation_input_tokens == 600
    assert result.usage.reasoning_output_tokens == 450
    assert result.usage.total_tokens == 13_500
    assert result.usage.context_window == 1_050_000

    cumulative = engine.get_cumulative_usage(session.session_id)
    assert cumulative is not None
    assert cumulative.total_tokens == 47_000

    # Verify all unified event categories were emitted accurately
    thinking_deltas = [
        e for e in events if isinstance(e, TextDeltaEvent) and e.is_thinking
    ]
    assert [e.delta for e in thinking_deltas] == [
        "Analyzing architecture...",
        "Checking invariants.",
    ]

    text_deltas = [
        e for e in events if isinstance(e, TextDeltaEvent) and not e.is_thinking
    ]
    assert [e.delta for e in text_deltas] == ["Implemented "]

    plan_events = [e for e in events if isinstance(e, PlanStepEvent)]
    assert len(plan_events) == 2
    assert plan_events[0].explanation == "Execution checklist"
    assert [(s.step, s.status) for s in plan_events[0].steps] == [
        ("Inspect files", PlanStepStatus.COMPLETED),
        ("Implement engine", PlanStepStatus.IN_PROGRESS),
        ("Run pytest", PlanStepStatus.PENDING),
    ]
    assert plan_events[1].delta == "- Verify mypy strict"

    tool_events = [e for e in events if isinstance(e, ToolActivityEvent)]
    by_kind = {(e.kind, e.status): e for e in tool_events}
    assert by_kind[(ToolActivityKind.COMMAND, ToolActivityStatus.STARTED)].command == "pytest -q"
    assert by_kind[(ToolActivityKind.COMMAND, ToolActivityStatus.COMPLETED)].exit_code == 0
    assert by_kind[(ToolActivityKind.FILE_EDIT, ToolActivityStatus.COMPLETED)].file_paths == (
        "gateway/codex_tg/engine/codex.py",
        "gateway/codex_tg/engine/registry.py",
    )
    assert by_kind[(ToolActivityKind.MCP, ToolActivityStatus.COMPLETED)].name == "telegram/send_document"
    assert by_kind[(ToolActivityKind.WEB_SEARCH, ToolActivityStatus.COMPLETED)].summary == "openai codex 0.173 websocket"
    assert by_kind[(ToolActivityKind.OTHER, ToolActivityStatus.COMPLETED)].name == "repo_audit"

    sub_events = [e for e in events if isinstance(e, SubAgentEvent)]
    sub_by_id = {e.agent_id: e for e in sub_events}
    assert sub_by_id["sub-a"].status == SubAgentStatus.PENDING
    assert sub_by_id["sub-b"].status == SubAgentStatus.RUNNING
    assert sub_by_id["sub-b"].text_delta == "checking tests"
    assert sub_by_id["sub-b"].effort == "high"
    assert sub_by_id["sub-b"].action == "spawnAgent"
    assert sub_by_id["sub-c"].status == SubAgentStatus.COMPLETED
    assert sub_by_id["sub-d"].status == SubAgentStatus.FAILED
    assert sub_by_id["sub-d"].error == "syntax error"
    assert sub_by_id["sub-e"].status == SubAgentStatus.INTERRUPTED
    assert sub_by_id["sub-f"].status == SubAgentStatus.SHUTDOWN
    assert sub_by_id["collab-summary"].action == "listAgents"
    assert sub_by_id["sub-rev-1"].label == "agents/reviewer"
    assert sub_by_id["sub-rev-1"].status == SubAgentStatus.RUNNING
    assert sub_by_id["sub-rev-1"].effort == "medium"

    usage_events = [e for e in events if isinstance(e, UsageEvent)]
    assert len(usage_events) == 1
    assert usage_events[0].is_cumulative is False
    assert usage_events[0].usage.total_tokens == 13_500
    assert result.context_usage == usage_events[0].usage

    compact_events = [e for e in events if isinstance(e, CompactEvent)]
    assert len(compact_events) == 1
    assert compact_events[0].outcome == CompactOutcome.COMPACTED

    error_events = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(error_events) == 1
    assert error_events[0].severity == ErrorSeverity.WARNING
    assert error_events[0].recoverable is True

    assert isinstance(events[-1], TurnCompletedEvent)
    assert events[-1].result == result


# ---------------------------------------------------------------------------
# 4. Concurrent Multi-Topic Isolation (No Shared cwd / active_handle Mixup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_topics_keep_isolated_cwd_and_handles() -> None:
    engine, clients = _make_engine()
    await engine.start()

    session_a = await engine.create_session(
        cwd=_workspace("repos/topic-alpha"), workspace_key="chat:1:topic:101"
    )
    session_b = await engine.create_session(
        cwd=_workspace("repos/topic-beta"), workspace_key="chat:1:topic:202"
    )

    started_a = asyncio.Event()
    started_b = asyncio.Event()
    gate_a = asyncio.Event()
    gate_b = asyncio.Event()

    handle_a = FakeTurnHandle(
        thread_id=session_a.session_id,
        turn_id="turn-alpha",
        notifications=[
            _notif(
                "item/agentMessage/delta",
                v2.AgentMessageDeltaNotification(
                    delta="Alpha reply",
                    item_id="m-a",
                    thread_id=session_a.session_id,
                    turn_id="turn-alpha",
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session_a.session_id,
                    turn=v2.Turn(
                        id="turn-alpha", items=[], status=v2.TurnStatus.completed
                    ),
                ),
            ),
        ],
        gate=gate_a,
        after_first_event=started_a,
    )
    handle_b = FakeTurnHandle(
        thread_id=session_b.session_id,
        turn_id="turn-beta",
        notifications=[
            _notif(
                "item/agentMessage/delta",
                v2.AgentMessageDeltaNotification(
                    delta="Beta reply",
                    item_id="m-b",
                    thread_id=session_b.session_id,
                    turn_id="turn-beta",
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session_b.session_id,
                    turn=v2.Turn(
                        id="turn-beta", items=[], status=v2.TurnStatus.interrupted
                    ),
                ),
            ),
        ],
        gate=gate_b,
        after_first_event=started_b,
    )
    clients[0].enqueue_handle(session_a.session_id, handle_a)
    clients[0].enqueue_handle(session_b.session_id, handle_b)

    events_a: list[AgentEvent] = []
    events_b: list[AgentEvent] = []

    task_a = asyncio.create_task(
        engine.run_turn(
            TurnRequest(
                session=session_a,
                prompt="Work on alpha",
                workspace_key="chat:1:topic:101",
            ),
            on_event=events_a.append,
        )
    )
    task_b = asyncio.create_task(
        engine.run_turn(
            TurnRequest(
                session=session_b,
                prompt="Work on beta",
                workspace_key="chat:1:topic:202",
            ),
            on_event=events_b.append,
        )
    )

    await asyncio.gather(started_a.wait(), started_b.wait())

    # Steer ONLY topic alpha; interrupt ONLY topic beta
    steer_res = await engine.steer(
        SteerRequest(
            workspace_key="chat:1:topic:101",
            session_id=session_a.session_id,
            instruction="Focus on alpha tests",
        )
    )
    assert steer_res.outcome == SteerOutcome.INJECTED
    assert steer_res.turn_id == "turn-alpha"
    assert len(handle_a.steer_calls) == 1
    assert handle_a.steer_calls[0][0] == "turn-alpha"
    assert handle_b.steer_calls == []

    interrupted = await engine.interrupt("chat:1:topic:202")
    assert interrupted is True
    assert handle_b.interrupted is True
    assert handle_a.interrupted is False

    gate_a.set()
    res_a, res_b = await asyncio.gather(task_a, task_b)

    assert res_a.status == TurnStatus.COMPLETED
    assert res_a.final_text == "Alpha reply"
    assert res_b.status == TurnStatus.INTERRUPTED
    assert res_b.final_text == "Beta reply"

    assert clients[0].threads[session_a.session_id].turn_calls[0]["cwd"] == _workspace("repos/topic-alpha")
    assert clients[0].threads[session_b.session_id].turn_calls[0]["cwd"] == _workspace("repos/topic-beta")
    assert all(e.session_id == session_a.session_id for e in events_a)
    assert all(e.session_id == session_b.session_id for e in events_b)


# ---------------------------------------------------------------------------
# 5. Steer & Interrupt Error Classification (No Silent Swallowing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_steer_no_active_turn_and_structured_error_fallbacks() -> None:
    engine, clients = _make_engine()
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:1")

    # Idle workspace -> NO_ACTIVE_TURN
    idle_res = await engine.steer(
        SteerRequest(
            workspace_key="ws:1",
            session_id=session.session_id,
            instruction="adjust",
        )
    )
    assert idle_res.outcome == SteerOutcome.NO_ACTIVE_TURN
    assert idle_res.can_queue is True
    assert idle_res.can_interrupt_and_rerun is True
    assert await engine.interrupt("ws:1") is False

    # Case 1: ActiveTurnNotSteerable -> UNSUPPORTED
    started1 = asyncio.Event()
    gate1 = asyncio.Event()
    handle1 = FakeTurnHandle(
        thread_id=session.session_id,
        turn_id="turn-unsteerable",
        notifications=[
            _notif(
                "item/agentMessage/delta",
                v2.AgentMessageDeltaNotification(
                    delta="working",
                    item_id="m1",
                    thread_id=session.session_id,
                    turn_id="turn-unsteerable",
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="turn-unsteerable",
                        items=[],
                        status=v2.TurnStatus.completed,
                    ),
                ),
            ),
        ],
        gate=gate1,
        after_first_event=started1,
        steer_error=InvalidRequestError(-32600, "ActiveTurnNotSteerable: waiting on tool"),
    )
    clients[0].enqueue_handle(session.session_id, handle1)
    task1 = asyncio.create_task(
        engine.run_turn(
            TurnRequest(session=session, prompt="go", workspace_key="ws:1")
        )
    )
    await started1.wait()
    unsupported = await engine.steer(
        SteerRequest(
            workspace_key="ws:1",
            session_id=session.session_id,
            instruction="pivot",
        )
    )
    assert unsupported.outcome == SteerOutcome.UNSUPPORTED
    assert "ActiveTurnNotSteerable" in unsupported.detail
    assert unsupported.can_queue is True
    assert unsupported.can_interrupt_and_rerun is True
    assert await engine.interrupt("ws:1", turn_id="wrong-id") is False
    gate1.set()
    await task1

    # Case 2: MethodNotFoundError -> UNSUPPORTED; generic CodexRpcError -> FAILED
    for exc, expected_outcome in (
        (MethodNotFoundError(-32601, "turn/steer not found"), SteerOutcome.UNSUPPORTED),
        (CodexRpcError(-32001, "expectedTurnId mismatch"), SteerOutcome.FAILED),
    ):
        started = asyncio.Event()
        gate = asyncio.Event()
        handle = FakeTurnHandle(
            thread_id=session.session_id,
            turn_id="turn-err",
            notifications=[
                _notif(
                    "item/agentMessage/delta",
                    v2.AgentMessageDeltaNotification(
                        delta="ok",
                        item_id="m2",
                        thread_id=session.session_id,
                        turn_id="turn-err",
                    ),
                ),
                _notif(
                    "turn/completed",
                    v2.TurnCompletedNotification(
                        thread_id=session.session_id,
                        turn=v2.Turn(
                            id="turn-err", items=[], status=v2.TurnStatus.completed
                        ),
                    ),
                ),
            ],
            gate=gate,
            after_first_event=started,
            steer_error=exc,
        )
        clients[0].enqueue_handle(session.session_id, handle)
        t = asyncio.create_task(
            engine.run_turn(
                TurnRequest(session=session, prompt="go", workspace_key="ws:1")
            )
        )
        await started.wait()
        res = await engine.steer(
            SteerRequest(
                workspace_key="ws:1",
                session_id=session.session_id,
                instruction="steer",
            )
        )
        assert res.outcome == expected_outcome
        assert res.can_queue is True
        assert res.can_interrupt_and_rerun is True
        gate.set()
        await t


# ---------------------------------------------------------------------------
# 6. Native ThreadGoal Lifecycle + SQLite Persistence & Restart Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_native_goal_lifecycle_sqlite_persistence_and_recovery(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "codex_tg.sqlite3"
    db = StorageDB(db_path)
    goal_store = GoalStore(db)
    engine, clients = _make_engine(goal_store=goal_store)
    await engine.start()

    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="chat:7:topic:3")
    raw = clients[0]._client

    # Multi-turn goal script including a stale pre-start ThreadGoalClearedNotification
    raw.goal_scripts[session.session_id] = [
        _notif(
            "thread/goal/cleared",
            v2.ThreadGoalClearedNotification(thread_id=session.session_id),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="phys-1",
                goal=v2.ThreadGoal(
                    created_at=100,
                    objective="Refactor storage and pass all tests",
                    status=v2.ThreadGoalStatus.active,
                    thread_id=session.session_id,
                    time_used_seconds=10,
                    token_budget=500_000,
                    tokens_used=5_000,
                    updated_at=110,
                ),
            ),
        ),
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-1", items=[], status=v2.TurnStatus.in_progress),
            ),
        ),
        _notif(
            "turn/plan/updated",
            v2.TurnPlanUpdatedNotification(
                explanation="Turn 1 plan",
                plan=[
                    v2.TurnPlanStep(
                        step="Refactor module",
                        status=v2.TurnPlanStepStatus.in_progress,
                    )
                ],
                thread_id=session.session_id,
                turn_id="phys-1",
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-1", items=[], status=v2.TurnStatus.completed),
            ),
        ),
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-2", items=[], status=v2.TurnStatus.in_progress),
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                item=v2.ThreadItem(
                    root=v2.AgentMessageThreadItem(
                        id="msg-goal-final",
                        phase=v2.MessagePhase.final_answer,
                        text="Goal achieved across 2 turns.",
                        type="agentMessage",
                    )
                ),
                completed_at_ms=2000,
                thread_id=session.session_id,
                turn_id="phys-2",
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="phys-2",
                goal=v2.ThreadGoal(
                    created_at=100,
                    objective="Refactor storage and pass all tests",
                    status=v2.ThreadGoalStatus.complete,
                    thread_id=session.session_id,
                    time_used_seconds=45,
                    token_budget=500_000,
                    tokens_used=18_400,
                    updated_at=145,
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-2", items=[], status=v2.TurnStatus.completed),
            ),
        ),
    ]

    events: list[AgentEvent] = []
    result = await engine.run_goal(
        TurnRequest(
            session=session,
            prompt="Refactor storage and pass all tests",
            workspace_key="chat:7:topic:3",
            goal=GoalSpec(
                objective="Refactor storage and pass all tests",
                token_budget=500_000,
                max_turns=5,
                goal_id="goal-refactor-1",
            ),
            metadata={"chat_id": 7, "topic_id": 3},
        ),
        on_event=events.append,
    )

    assert result.status == TurnStatus.COMPLETED
    assert result.goal_status == GoalStatus.COMPLETED
    assert result.final_text == "Goal achieved across 2 turns."
    assert result.metadata["turns_completed"] == 2
    assert result.metadata["tokens_used"] == 18_400

    # Verify tokenBudget was pushed via thread/goal/set
    assert any(
        method == "thread/goal/set" and params and params.get("tokenBudget") == 500_000
        for method, params in raw.request_calls
    )

    # Verify ThreadGoalUpdatedNotification events were surfaced (not swallowed)
    goal_events = [e for e in events if isinstance(e, GoalStateEvent)]
    assert [e.status for e in goal_events] == [GoalStatus.ACTIVE, GoalStatus.COMPLETED]
    assert goal_events[-1].tokens_used == 18_400
    assert goal_events[-1].time_used_seconds == 45

    # Verify SQLite persistence and reopening DB
    saved = goal_store.get_goal("goal-refactor-1")
    assert saved is not None
    assert saved.status == "completed"
    assert saved.chat_id == 7
    assert saved.topic_id == 3
    assert saved.tokens_used == 18_400
    assert saved.token_budget == 500_000
    assert saved.turns_completed == 2
    assert saved.time_used_seconds == 45
    assert saved.completed_at is not None

    # Test budgetLimited transition
    raw.goal_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-b1", items=[], status=v2.TurnStatus.in_progress),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-b1", items=[], status=v2.TurnStatus.completed),
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="phys-b1",
                goal=v2.ThreadGoal(
                    created_at=200,
                    objective="Long task",
                    status=v2.ThreadGoalStatus.budget_limited,
                    thread_id=session.session_id,
                    time_used_seconds=60,
                    token_budget=10_000,
                    tokens_used=10_500,
                    updated_at=260,
                ),
            ),
        ),
    ]
    budget_res = await engine.run_goal(
        TurnRequest(
            session=session,
            prompt="Long task",
            workspace_key="chat:7:topic:3",
            goal=GoalSpec(objective="Long task", token_budget=10_000, goal_id="goal-budget-1"),
        )
    )
    assert budget_res.goal_status == GoalStatus.BUDGET_LIMITED
    saved_budget = goal_store.get_goal("goal-budget-1")
    assert saved_budget is not None
    assert saved_budget.status == "budget_limited"

    # Test mid-goal ThreadGoalClearedNotification
    raw.goal_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-c1", items=[], status=v2.TurnStatus.in_progress),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(id="phys-c1", items=[], status=v2.TurnStatus.completed),
            ),
        ),
        _notif(
            "thread/goal/cleared",
            v2.ThreadGoalClearedNotification(thread_id=session.session_id),
        ),
    ]
    cleared_events: list[AgentEvent] = []
    cleared_res = await engine.run_goal(
        TurnRequest(
            session=session,
            prompt="Will be cleared",
            workspace_key="chat:7:topic:3",
            goal=GoalSpec(objective="Will be cleared", goal_id="goal-clear-1"),
        ),
        on_event=cleared_events.append,
    )
    assert cleared_res.goal_status == GoalStatus.CLEARED
    assert any(
        isinstance(e, GoalStateEvent) and e.status == GoalStatus.CLEARED
        for e in cleared_events
    )
    saved_cleared = goal_store.get_goal("goal-clear-1")
    assert saved_cleared is not None
    assert saved_cleared.status == "cleared"

    # Test direct pause_goal and clear_goal + SQLite restart recovery
    goal_store.upsert_goal(
        goal_id="goal-in-flight",
        workspace_key="chat:7:topic:3",
        chat_id=7,
        engine="codex",
        session_id=session.session_id,
        objective="Survive restart",
        status=GoalStatus.ACTIVE,
    )
    paused_evt = await engine.pause_goal(session.session_id)
    assert paused_evt.status == GoalStatus.PAUSED
    assert paused_evt.tokens_used == 4200
    assert raw.pause_calls[-1] == session.session_id
    assert goal_store.get_goal("goal-in-flight").status == "paused"  # type: ignore[union-attr]

    clear_evt = await engine.clear_goal(session.session_id)
    assert clear_evt.status == GoalStatus.CLEARED
    assert raw.clear_calls[-1] == session.session_id
    assert goal_store.get_goal("goal-in-flight").status == "cleared"  # type: ignore[union-attr]

    # Simulate crash while a Codex goal is active, reopen DB, and recover_goals()
    goal_store.upsert_goal(
        goal_id="goal-crash-recovery",
        workspace_key="chat:7:topic:9",
        chat_id=7,
        engine="codex",
        session_id="thread-before-crash",
        objective="Resume after reboot",
        status=GoalStatus.ACTIVE,
    )
    db.close()

    reopened_db = StorageDB(db_path)
    try:
        reopened_store = GoalStore(reopened_db)
        restarted_engine, _ = _make_engine(goal_store=reopened_store)
        recovered = await restarted_engine.recover_goals()
        assert len(recovered) == 1
        assert recovered[0].goal_id == "goal-crash-recovery"
        assert recovered[0].status == "paused"
    finally:
        reopened_db.close()


@pytest.mark.asyncio
async def test_goal_mid_run_steer_interrupt_and_max_turns_guardrail(
    tmp_path: Path,
) -> None:
    db = StorageDB(tmp_path / "goal_ctrl.sqlite3")
    try:
        goal_store = GoalStore(db)
        engine, clients = _make_engine(goal_store=goal_store)
        await engine.start()
        session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:goal")
        raw = clients[0]._client

        raw.goal_started_gate = asyncio.Event()
        raw.goal_release_gate = asyncio.Event()
        raw.goal_scripts[session.session_id] = [
            _notif(
                "turn/started",
                v2.TurnStartedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="phys-live-1", items=[], status=v2.TurnStatus.in_progress
                    ),
                ),
            ),
        ]
        raw.on_cancel_push = [
            _notif(
                "thread/goal/updated",
                v2.ThreadGoalUpdatedNotification(
                    thread_id=session.session_id,
                    turn_id="phys-live-1",
                    goal=v2.ThreadGoal(
                        created_at=100,
                        objective="Controlled goal",
                        status=v2.ThreadGoalStatus.paused,
                        thread_id=session.session_id,
                        time_used_seconds=5,
                        token_budget=None,
                        tokens_used=120,
                        updated_at=105,
                    ),
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="phys-live-1", items=[], status=v2.TurnStatus.interrupted
                    ),
                ),
            ),
        ]

        goal_task = asyncio.create_task(
            engine.run_goal(
                TurnRequest(
                    session=session,
                    prompt="Controlled goal",
                    workspace_key="ws:goal",
                    goal=GoalSpec(objective="Controlled goal", goal_id="goal-ctrl-1"),
                )
            )
        )
        await raw.goal_started_gate.wait()

        # Mid-goal steer calls raw_client.turn_steer with explicit expectedTurnId
        steer_res = await engine.steer(
            SteerRequest(
                workspace_key="ws:goal",
                session_id=session.session_id,
                instruction="Prioritize unit tests",
            )
        )
        assert steer_res.outcome == SteerOutcome.INJECTED
        assert steer_res.turn_id == "phys-live-1"
        assert raw.steer_calls == [
            (
                session.session_id,
                "phys-live-1",
                [{"type": "text", "text": "Prioritize unit tests"}],
            )
        ]

        # Mid-goal interrupt calls cancel_goal_operation
        stopped = await engine.interrupt("ws:goal")
        assert stopped is True
        assert len(raw.cancel_calls) == 1

        goal_res = await goal_task
        assert goal_res.status == TurnStatus.INTERRUPTED
        assert goal_res.goal_status == GoalStatus.PAUSED
        assert goal_store.get_goal("goal-ctrl-1").status == "paused"  # type: ignore[union-attr]

        # max_turns guardrail pauses goal after turn 1
        raw.goal_started_gate = None
        raw.goal_release_gate = None
        raw.on_cancel_push = None
        raw.goal_scripts[session.session_id] = [
            _notif(
                "turn/started",
                v2.TurnStartedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(id="g-t1", items=[], status=v2.TurnStatus.in_progress),
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(id="g-t1", items=[], status=v2.TurnStatus.completed),
                ),
            ),
        ]
        guard_res = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Bounded goal",
                workspace_key="ws:goal",
                goal=GoalSpec(objective="Bounded goal", max_turns=1, goal_id="goal-max-1"),
            )
        )
        assert guard_res.goal_status == GoalStatus.PAUSED
        assert session.session_id in raw.pause_calls
        assert goal_store.get_goal("goal-max-1").status == "paused"  # type: ignore[union-attr]

        # max_runtime_seconds guardrail pauses goal cleanly when deadline elapses
        raw.goal_scripts[session.session_id] = []
        runtime_events: list[AgentEvent] = []
        runtime_res = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Timed goal",
                workspace_key="ws:goal",
                goal=GoalSpec(
                    objective="Timed goal",
                    max_runtime_seconds=0,
                    goal_id="goal-runtime-1",
                ),
            ),
            on_event=runtime_events.append,
        )
        assert runtime_res.status == TurnStatus.INTERRUPTED
        assert runtime_res.goal_status == GoalStatus.PAUSED
        assert any(
            isinstance(e, GoalStateEvent)
            and e.status == GoalStatus.PAUSED
            and e.detail
            and "max_runtime_seconds" in e.detail
            for e in runtime_events
        )
        assert goal_store.get_goal("goal-runtime-1").status == "paused"  # type: ignore[union-attr]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. Event-Driven Native compact() (Zero Blind Polling!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_driven_compact_success_failure_timeout_and_active_waiter() -> None:
    engine, clients = _make_engine(
        CodexEngineConfig(compact_timeout_seconds=0.15)
    )
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:compact")
    raw = clients[0]._client
    thread = clients[0].threads[session.session_id]

    # 7a. Idle session: register_goal_operation BEFORE thread_compact, updates usage, confirms on ContextCompactedNotification
    raw.compact_scripts[session.session_id] = [
        _notif(
            "thread/tokenUsage/updated",
            v2.ThreadTokenUsageUpdatedNotification(
                thread_id=session.session_id,
                turn_id="compact-t1",
                token_usage=v2.ThreadTokenUsage(
                    last=v2.TokenUsageBreakdown(
                        input_tokens=4_000,
                        output_tokens=200,
                        cached_input_tokens=1_000,
                        cache_write_input_tokens=0,
                        reasoning_output_tokens=0,
                        total_tokens=4_200,
                    ),
                    total=v2.TokenUsageBreakdown(
                        input_tokens=100_000,
                        output_tokens=8_000,
                        cached_input_tokens=20_000,
                        cache_write_input_tokens=0,
                        reasoning_output_tokens=0,
                        total_tokens=108_000,
                    ),
                    model_context_window=1_050_000,
                ),
            ),
        ),
        _notif(
            "thread/compacted",
            v2.ContextCompactedNotification(
                thread_id=session.session_id, turn_id="compact-t1"
            ),
        ),
    ]
    res = await engine.compact(session.session_id)
    assert res.outcome == CompactOutcome.COMPACTED
    assert res.session_id == session.session_id
    assert res.auto_compact_enabled is True
    assert res.usage is not None
    assert res.usage.total_tokens == 4_200
    assert thread.read_calls == 0  # Zero blind polling!

    # Verify ordering: register -> compact -> unregister
    op_names = [name for name, _ in raw.events_log]
    assert op_names == [
        "register_goal_operation",
        "thread_compact",
        "unregister_goal_operation",
    ]
    assert raw.registered_states[-1].finished is True

    # 7b. Failed compaction turn returns FAILED immediately
    raw.compact_scripts[session.session_id] = [
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="compact-fail",
                    items=[],
                    status=v2.TurnStatus.failed,
                    error=v2.TurnError(message="compaction rejected by server"),
                ),
            ),
        ),
    ]
    failed_res = await engine.compact(session.session_id)
    assert failed_res.outcome == CompactOutcome.FAILED
    assert "compaction rejected by server" in failed_res.detail

    # 7c. Timeout returns FAILED cleanly and wakes/unregisters state
    raw.compact_scripts[session.session_id] = []
    timeout_res = await engine.compact(session.session_id)
    assert timeout_res.outcome == CompactOutcome.FAILED
    assert "timed out" in timeout_res.detail
    assert raw.registered_states[-1].finished is True
    assert raw.registered_states[-1].woken is True

    # A successful compaction without a fresh sample invalidates the old context only.
    assert engine.latest_usage(session.session_id) == res.usage
    billed = engine.get_cumulative_usage(session.session_id)
    raw.compact_scripts[session.session_id] = [
        _notif(
            "thread/compacted",
            v2.ContextCompactedNotification(thread_id=session.session_id, turn_id="compact-t2"),
        ),
    ]
    unmeasured = await engine.compact(session.session_id)
    assert unmeasured.outcome == CompactOutcome.COMPACTED and unmeasured.usage is None
    assert engine.latest_usage(session.session_id) is None
    assert billed is not None and engine.get_cumulative_usage(session.session_id) == billed

    # 7d. Active regular turn rejects compact() immediately instead of blocking on mismatched turn_id
    started = asyncio.Event()
    gate = asyncio.Event()
    handle = FakeTurnHandle(
        thread_id=session.session_id,
        turn_id="turn-live-compact",
        notifications=[
            _notif(
                "item/agentMessage/delta",
                v2.AgentMessageDeltaNotification(
                    delta="working",
                    item_id="m-c",
                    thread_id=session.session_id,
                    turn_id="turn-live-compact",
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="turn-live-compact",
                        items=[],
                        status=v2.TurnStatus.completed,
                    ),
                ),
            ),
        ],
        gate=gate,
        after_first_event=started,
    )
    clients[0].enqueue_handle(session.session_id, handle)
    turn_task = asyncio.create_task(
        engine.run_turn(
            TurnRequest(session=session, prompt="work", workspace_key="ws:compact"),
        )
    )
    await started.wait()

    compact_calls_before = len(raw.compact_calls)
    t0 = time.monotonic()
    active_turn_compact_res = await engine.compact(session.session_id)
    elapsed = time.monotonic() - t0
    assert active_turn_compact_res.outcome == CompactOutcome.FAILED
    assert "普通轮次" in active_turn_compact_res.detail
    assert elapsed < 0.08
    assert len(raw.compact_calls) == compact_calls_before

    gate.set()
    turn_res = await turn_task
    assert turn_res.status == TurnStatus.COMPLETED


@pytest.mark.asyncio
async def test_compact_during_active_goal_confirmed_and_unconfirmed_exit() -> None:
    # Large timeout proves waiter wakes immediately on goal exit (never hangs 120s)
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=120.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:goal-compact")
    raw = clients[0]._client

    # Scenario A: Active goal receives ContextCompactedNotification -> wakes compact() with COMPACTED
    raw.goal_started_gate = asyncio.Event()
    raw.goal_release_gate = asyncio.Event()
    raw.goal_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-compact-t1", items=[], status=v2.TurnStatus.in_progress
                ),
            ),
        ),
    ]
    raw.compact_scripts[session.session_id] = [
        _notif(
            "thread/compacted",
            v2.ContextCompactedNotification(
                thread_id=session.session_id, turn_id="compact-separate-turn-id"
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="goal-compact-t1",
                goal=v2.ThreadGoal(
                    created_at=100,
                    objective="Goal with compact",
                    status=v2.ThreadGoalStatus.complete,
                    thread_id=session.session_id,
                    time_used_seconds=5,
                    token_budget=None,
                    tokens_used=2_000,
                    updated_at=105,
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-compact-t1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    goal_events: list[AgentEvent] = []
    goal_task = asyncio.create_task(
        engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Goal with compact",
                workspace_key="ws:goal-compact",
                goal=GoalSpec(objective="Goal with compact"),
            ),
            on_event=goal_events.append,
        )
    )
    await raw.goal_started_gate.wait()

    compact_task = asyncio.create_task(engine.compact(session.session_id))
    await asyncio.sleep(0.02)
    raw.goal_release_gate.set()

    compact_res, goal_res = await asyncio.gather(compact_task, goal_task)
    assert compact_res.outcome == CompactOutcome.COMPACTED
    assert goal_res.goal_status == GoalStatus.COMPLETED
    assert any(
        isinstance(e, CompactEvent) and e.outcome == CompactOutcome.COMPACTED
        for e in goal_events
    )

    # Scenario B: Active goal finishes BEFORE any ContextCompactedNotification -> wakes immediately with FAILED
    raw.goal_started_gate = asyncio.Event()
    raw.goal_release_gate = asyncio.Event()
    raw.compact_scripts[session.session_id] = []  # Server never sends ContextCompactedNotification
    raw.goal_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-compact-t2", items=[], status=v2.TurnStatus.in_progress
                ),
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="goal-compact-t2",
                goal=v2.ThreadGoal(
                    created_at=200,
                    objective="Goal exits before compact",
                    status=v2.ThreadGoalStatus.complete,
                    thread_id=session.session_id,
                    time_used_seconds=3,
                    token_budget=None,
                    tokens_used=800,
                    updated_at=203,
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-compact-t2", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    goal_task2 = asyncio.create_task(
        engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Goal exits before compact",
                workspace_key="ws:goal-compact",
                goal=GoalSpec(objective="Goal exits before compact"),
            )
        )
    )
    await raw.goal_started_gate.wait()

    compact_task2 = asyncio.create_task(engine.compact(session.session_id))
    await asyncio.sleep(0.02)
    t0 = time.monotonic()
    raw.goal_release_gate.set()

    compact_res2, goal_res2 = await asyncio.gather(compact_task2, goal_task2)
    elapsed2 = time.monotonic() - t0
    assert goal_res2.goal_status == GoalStatus.COMPLETED
    assert compact_res2.outcome == CompactOutcome.FAILED
    assert "未收到上下文压缩确认通知" in compact_res2.detail
    assert elapsed2 < 1.0


@pytest.mark.asyncio
async def test_concurrent_idle_compact_coalescing_and_register_error_handling() -> None:
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=2.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:idle-compact")
    raw = clients[0]._client

    # Two concurrent idle compact() calls coalesce onto one register_goal_operation + thread_compact
    raw.compact_started_gate = asyncio.Event()
    raw.compact_release_gate = asyncio.Event()
    raw.compact_scripts[session.session_id] = [
        _notif(
            "thread/compacted",
            v2.ContextCompactedNotification(
                thread_id=session.session_id, turn_id="compact-shared"
            ),
        ),
    ]

    t1 = asyncio.create_task(engine.compact(session.session_id))
    await raw.compact_started_gate.wait()
    t2 = asyncio.create_task(engine.compact(session.session_id))
    await asyncio.sleep(0.02)
    raw.compact_release_gate.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.outcome == CompactOutcome.COMPACTED
    assert r2.outcome == CompactOutcome.COMPACTED
    assert raw.compact_calls == [session.session_id]
    assert len(raw.registered_states) == 1
    assert session.session_id not in raw.goal_active_states

    # register_goal_operation raising RuntimeError returns structured CompactOutcome.FAILED
    raw.compact_started_gate = None
    raw.compact_release_gate = None
    raw.register_goal_error = RuntimeError("goal route already occupied")
    err_res = await engine.compact(session.session_id)
    assert err_res.outcome == CompactOutcome.FAILED
    assert "goal route already occupied" in err_res.detail


@pytest.mark.asyncio
async def test_goal_token_budget_failure_cleans_up_router_for_recovery(
    tmp_path: Path,
) -> None:
    db = StorageDB(tmp_path / "budget_cleanup.sqlite3")
    try:
        goal_store = GoalStore(db)
        engine, clients = _make_engine(
            CodexEngineConfig(compact_timeout_seconds=1.0),
            goal_store=goal_store,
        )
        await engine.start()
        session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:recover")
        raw = clients[0]._client

        # Secondary thread/goal/set (with tokenBudget) fails AFTER start_goal_operation succeeded
        raw.request_error = CodexRpcError(-32000, "tokenBudget rejected")
        fail_res = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Budgeted goal",
                workspace_key="ws:recover",
                goal=GoalSpec(
                    objective="Budgeted goal",
                    token_budget=50_000,
                    goal_id="goal-budget-err",
                ),
            )
        )
        assert fail_res.status == TurnStatus.FAILED
        assert fail_res.goal_status == GoalStatus.FAILED
        assert "tokenBudget rejected" in (fail_res.error or "")
        # Verify cancel_goal_operation AND unregister_goal_operation ran so router is clean
        assert len(raw.cancel_calls) == 1
        assert len(raw.unregistered_states) == 1
        assert session.session_id not in raw.goal_active_states
        saved_failed = goal_store.get_goal("goal-budget-err")
        assert saved_failed is not None
        assert saved_failed.status == "failed"

        # Subsequent run_goal() on the exact same session_id succeeds cleanly
        raw.request_error = None
        raw.goal_scripts[session.session_id] = [
            _notif(
                "turn/started",
                v2.TurnStartedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="recover-t1", items=[], status=v2.TurnStatus.in_progress
                    ),
                ),
            ),
            _notif(
                "thread/goal/updated",
                v2.ThreadGoalUpdatedNotification(
                    thread_id=session.session_id,
                    turn_id="recover-t1",
                    goal=v2.ThreadGoal(
                        created_at=300,
                        objective="Retry goal",
                        status=v2.ThreadGoalStatus.complete,
                        thread_id=session.session_id,
                        time_used_seconds=4,
                        token_budget=None,
                        tokens_used=900,
                        updated_at=304,
                    ),
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(
                        id="recover-t1", items=[], status=v2.TurnStatus.completed
                    ),
                ),
            ),
        ]
        ok_goal = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Retry goal",
                workspace_key="ws:recover",
                goal=GoalSpec(objective="Retry goal", goal_id="goal-retry-ok"),
            )
        )
        assert ok_goal.status == TurnStatus.COMPLETED
        assert ok_goal.goal_status == GoalStatus.COMPLETED

        # Subsequent compact() on the exact same session_id also succeeds cleanly
        raw.compact_scripts[session.session_id] = [
            _notif(
                "thread/compacted",
                v2.ContextCompactedNotification(
                    thread_id=session.session_id, turn_id="compact-after-recover"
                ),
            ),
        ]
        ok_compact = await engine.compact(session.session_id)
        assert ok_compact.outcome == CompactOutcome.COMPACTED
    finally:
        db.close()


@pytest.mark.asyncio
async def test_run_goal_after_restart_resumes_uncached_session_first(
    tmp_path: Path,
) -> None:
    prompt_store = PromptStore(tmp_path / "pre-instructions.txt")
    prompt_store.save("Global pre-instruction")
    config = CodexEngineConfig(
        default_model="gpt-6.2-sol",
        plan_reasoning_effort="max",
        prompt_store=prompt_store,
        prompt_enabled=True,
    )
    engine, clients = _make_engine(config)
    await engine.start()
    raw = clients[0]._client

    # Simulate a SessionHandle loaded from SQLite after gateway restart (not cached in engine)
    restored_session = SessionHandle(
        engine_id="codex",
        session_id="thread-restored-42",
        cwd=_workspace("repos/restored"),
        workspace_key="chat:9:topic:4",
        model="gpt-6.2-sol",
        effort="xhigh",
    )
    raw.goal_scripts["thread-restored-42"] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id="thread-restored-42",
                turn=v2.Turn(
                    id="restored-t1", items=[], status=v2.TurnStatus.in_progress
                ),
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id="thread-restored-42",
                turn_id="restored-t1",
                goal=v2.ThreadGoal(
                    created_at=400,
                    objective="Continue after restart",
                    status=v2.ThreadGoalStatus.complete,
                    thread_id="thread-restored-42",
                    time_used_seconds=6,
                    token_budget=None,
                    tokens_used=1_100,
                    updated_at=406,
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id="thread-restored-42",
                turn=v2.Turn(
                    id="restored-t1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    result = await engine.run_goal(
        TurnRequest(
            session=restored_session,
            prompt="Continue after restart",
            workspace_key="chat:9:topic:4",
            developer_instructions="Extra task rule",
            goal=GoalSpec(objective="Continue after restart"),
        )
    )
    assert result.status == TurnStatus.COMPLETED
    assert result.goal_status == GoalStatus.COMPLETED
    assert result.session_id == "thread-restored-42"

    # Verify thread_resume was triggered BEFORE start_goal_operation with full settings
    assert len(clients[0].thread_resume_calls) == 1
    resume_call = clients[0].thread_resume_calls[0]
    assert resume_call["thread_id"] == "thread-restored-42"
    assert resume_call["cwd"] == _workspace("repos/restored")
    assert resume_call["approval_mode"] == ApprovalMode.deny_all
    assert resume_call["sandbox"] == Sandbox.workspace_write
    assert resume_call["model"] == "gpt-6.2-sol"
    assert resume_call["config"] == {"plan_mode_reasoning_effort": "max"}
    assert resume_call["developer_instructions"] == (
        "Global pre-instruction\n\nExtra task rule"
    )
    assert raw.events_log[0] == ("thread_resume", "thread-restored-42")
    assert raw.events_log[1] == (
        "start_goal_operation",
        ("thread-restored-42", "Continue after restart"),
    )


@pytest.mark.asyncio
async def test_turn_failure_transport_error_and_goal_start_failure(
    tmp_path: Path,
) -> None:
    db = StorageDB(tmp_path / "errors.sqlite3")
    try:
        goal_store = GoalStore(db)
        engine, clients = _make_engine(goal_store=goal_store)
        await engine.start()
        session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:err")

        # Turn completed with failed status
        clients[0].enqueue_handle(
            session.session_id,
            FakeTurnHandle(
                thread_id=session.session_id,
                turn_id="turn-fail-1",
                notifications=[
                    _notif(
                        "turn/completed",
                        v2.TurnCompletedNotification(
                            thread_id=session.session_id,
                            turn=v2.Turn(
                                id="turn-fail-1",
                                items=[],
                                status=v2.TurnStatus.failed,
                                error=v2.TurnError(message="upstream 502"),
                            ),
                        ),
                    )
                ],
            ),
        )
        fail_events: list[AgentEvent] = []
        fail_res = await engine.run_turn(
            TurnRequest(session=session, prompt="hi", workspace_key="ws:err"),
            on_event=fail_events.append,
        )
        assert fail_res.status == TurnStatus.FAILED
        assert fail_res.error == "upstream 502"
        assert any(isinstance(e, ErrorEvent) and "upstream 502" in e.message for e in fail_events)
        assert isinstance(fail_events[-1], TurnCompletedEvent)

        # Stream raising TransportClosedError yields structured TurnStatus.FAILED
        clients[0].enqueue_handle(
            session.session_id,
            FakeTurnHandle(
                thread_id=session.session_id,
                turn_id="turn-drop-1",
                notifications=[],
                stream_error=TransportClosedError("websocket disconnected"),
            ),
        )
        drop_res = await engine.run_turn(
            TurnRequest(session=session, prompt="hi", workspace_key="ws:err"),
        )
        assert drop_res.status == TurnStatus.FAILED
        assert drop_res.error == "websocket disconnected"

        # Goal start failure marks SQLite record as FAILED cleanly
        clients[0]._client.start_goal_error = InvalidRequestError(
            -32600, "thread must be persisted before starting a goal"
        )
        goal_fail = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="bad goal",
                workspace_key="ws:err",
                goal=GoalSpec(objective="bad goal", goal_id="goal-start-fail"),
            )
        )
        assert goal_fail.status == TurnStatus.FAILED
        assert goal_fail.goal_status == GoalStatus.FAILED
        saved = goal_store.get_goal("goal-start-fail")
        assert saved is not None
        assert saved.status == "failed"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_apply_endpoint_defers_reload_while_turn_active_and_flushes_when_idle() -> None:
    engine, clients = _make_engine(
        CodexEngineConfig(
            endpoint_base_url="https://old-relay.invalid/v1",
            endpoint_api_key="sk-old-" + "1" * 24,
        )
    )
    await engine.start()
    assert len(clients) == 1
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:live-reload")

    after_first = asyncio.Event()
    gate = asyncio.Event()
    clients[0].enqueue_handle(
        session.session_id,
        FakeTurnHandle(
            thread_id=session.session_id,
            turn_id="turn-live-1",
            after_first_event=after_first,
            gate=gate,
            notifications=[
                _notif(
                    "turn/started",
                    v2.TurnStartedNotification(
                        thread_id=session.session_id,
                        turn=v2.Turn(id="turn-live-1", items=[], status=v2.TurnStatus.in_progress),
                    ),
                ),
                _notif(
                    "turn/completed",
                    v2.TurnCompletedNotification(
                        thread_id=session.session_id,
                        turn=v2.Turn(id="turn-live-1", items=[], status=v2.TurnStatus.completed),
                    ),
                ),
            ],
        ),
    )

    turn_task = asyncio.create_task(
        engine.run_turn(TurnRequest(session=session, prompt="stay alive", workspace_key="ws:live-reload"))
    )
    await asyncio.wait_for(after_first.wait(), timeout=3.0)
    assert engine.has_active_runs() is True

    # Calling apply_endpoint while a turn is active MUST NOT close/restart the shared client!
    new_key = "sk-new-" + "2" * 24
    await engine.apply_endpoint("https://new-relay.invalid/v1", new_key)
    assert clients[0].closed is False
    assert len(clients) == 1
    assert await engine.flush_pending_reload() is False

    # Let active turn complete cleanly
    gate.set()
    result = await asyncio.wait_for(turn_task, timeout=3.0)
    assert result.status == TurnStatus.COMPLETED
    assert engine.has_active_runs() is False

    # Once idle, flush_pending_reload restarts client with the new endpoint cleanly
    flushed = await engine.flush_pending_reload()
    assert flushed is True
    assert clients[0].closed is True
    assert len(clients) == 2
    assert clients[1].sdk_config.env is not None
    assert clients[1].sdk_config.env["CODEX_TG_API_KEY"] == new_key
    assert 'model_providers.codex_tg.base_url="https://new-relay.invalid/v1"' in clients[1].sdk_config.config_overrides
    assert not any("model_catalog_url" in value for value in clients[1].sdk_config.config_overrides)
    await engine.close()


# ---------------------------------------------------------------------------
# 8. Codex 0.174.0 Native Compaction & Cold-Session Resume Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compact_v0174_item_completed_and_turn_completed_without_legacy_notification() -> None:
    """Codex 0.174.0 emits ContextCompactionThreadItem + turn/completed (no legacy thread/compacted)."""
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=10.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:compact-0174")
    raw = clients[0]._client

    raw.compact_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="cmp-turn-1", items=[], status=v2.TurnStatus.in_progress
                ),
            ),
        ),
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                thread_id=session.session_id,
                turn_id="cmp-turn-1",
                started_at_ms=1000,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="cmp-item-1",
                        type="contextCompaction",
                        started_at_ms=1000,
                    )
                ),
            ),
        ),
        _notif(
            "thread/tokenUsage/updated",
            v2.ThreadTokenUsageUpdatedNotification(
                thread_id=session.session_id,
                turn_id="cmp-turn-1",
                token_usage=v2.ThreadTokenUsage(
                    last=v2.TokenUsageBreakdown(
                        input_tokens=3_100,
                        output_tokens=150,
                        cached_input_tokens=900,
                        cache_write_input_tokens=0,
                        reasoning_output_tokens=0,
                        total_tokens=3_250,
                    ),
                    total=v2.TokenUsageBreakdown(
                        input_tokens=80_000,
                        output_tokens=5_000,
                        cached_input_tokens=12_000,
                        cache_write_input_tokens=0,
                        reasoning_output_tokens=0,
                        total_tokens=85_000,
                    ),
                    model_context_window=1_050_000,
                ),
            ),
        ),
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id=session.session_id,
                turn_id="cmp-turn-1",
                completed_at_ms=2500,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="cmp-item-1",
                        type="contextCompaction",
                        started_at_ms=1000,
                        completed_at_ms=2500,
                    )
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="cmp-turn-1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    t0 = time.monotonic()
    res = await engine.compact(session.session_id)
    elapsed = time.monotonic() - t0

    assert res.outcome == CompactOutcome.COMPACTED
    assert res.session_id == session.session_id
    assert res.auto_compact_enabled is True
    assert res.usage is not None
    assert res.usage.total_tokens == 3_250
    assert elapsed < 1.0
    assert len(clients[0].thread_resume_calls) == 0  # Hot cached session: zero extra RPC
    assert [name for name, _ in raw.events_log] == [
        "register_goal_operation",
        "thread_compact",
        "unregister_goal_operation",
    ]
    await engine.close()


@pytest.mark.asyncio
async def test_compact_v0174_item_completed_grace_period_without_turn_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only receiving item/completed(ContextCompactionThreadItem) resolves COMPACTED after short grace."""
    monkeypatch.setattr(codex_ops_module, "_COMPACT_POST_ITEM_GRACE_SECONDS", 0.03)
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=10.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:compact-grace")
    raw = clients[0]._client

    raw.compact_scripts[session.session_id] = [
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id=session.session_id,
                turn_id="cmp-turn-grace",
                completed_at_ms=1500,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="cmp-item-grace",
                        type="contextCompaction",
                        started_at_ms=1000,
                        completed_at_ms=1500,
                    )
                ),
            ),
        ),
    ]

    t0 = time.monotonic()
    res = await engine.compact(session.session_id)
    elapsed = time.monotonic() - t0

    assert res.outcome == CompactOutcome.COMPACTED
    assert res.session_id == session.session_id
    assert elapsed < 1.0
    assert session.session_id not in raw.goal_active_states
    await engine.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_first", [False, True])
async def test_compact_during_active_goal_wakes_on_context_compaction_thread_item(
    legacy_first: bool,
) -> None:
    """Active Goal waiter wakes immediately on ItemCompletedNotification(ContextCompactionThreadItem)."""
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=120.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:goal-compact-item")
    raw = clients[0]._client

    raw.goal_started_gate = asyncio.Event()
    raw.goal_release_gate = asyncio.Event()
    raw.goal_scripts[session.session_id] = [
        _notif(
            "turn/started",
            v2.TurnStartedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-cmp-item-t1", items=[], status=v2.TurnStatus.in_progress
                ),
            ),
        ),
    ]
    raw.compact_scripts[session.session_id] = [
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id=session.session_id,
                turn_id="goal-cmp-item-t1",
                completed_at_ms=2800,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="cmp-goal-item-1",
                        type="contextCompaction",
                        started_at_ms=2000,
                        completed_at_ms=2800,
                    )
                ),
            ),
        ),
        _notif(
            "thread/goal/updated",
            v2.ThreadGoalUpdatedNotification(
                thread_id=session.session_id,
                turn_id="goal-cmp-item-t1",
                goal=v2.ThreadGoal(
                    created_at=100,
                    objective="Goal with 0.174 compact item",
                    status=v2.ThreadGoalStatus.complete,
                    thread_id=session.session_id,
                    time_used_seconds=4,
                    token_budget=None,
                    tokens_used=1_500,
                    updated_at=104,
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="goal-cmp-item-t1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]
    if legacy_first:
        legacy = v2.ContextCompactedNotification(
            thread_id=session.session_id, turn_id="goal-cmp-item-t1"
        )
        raw.compact_scripts[session.session_id].insert(0, _notif("thread/compacted", legacy))

    goal_events: list[AgentEvent] = []
    goal_task = asyncio.create_task(
        engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Goal with 0.174 compact item",
                workspace_key="ws:goal-compact-item",
                goal=GoalSpec(objective="Goal with 0.174 compact item"),
            ),
            on_event=goal_events.append,
        )
    )
    await raw.goal_started_gate.wait()

    t0 = time.monotonic()
    compact_task = asyncio.create_task(engine.compact(session.session_id))
    await asyncio.sleep(0.02)
    raw.goal_release_gate.set()

    compact_res, goal_res = await asyncio.gather(compact_task, goal_task)
    elapsed = time.monotonic() - t0

    assert compact_res.outcome == CompactOutcome.COMPACTED
    assert goal_res.goal_status == GoalStatus.COMPLETED
    assert elapsed < 2.0
    assert [e.outcome for e in goal_events if isinstance(e, CompactEvent)] == [
        CompactOutcome.COMPACTED
    ]
    await engine.close()


@pytest.mark.asyncio
async def test_repeated_compactions_preserve_only_fresh_main_thread_samples() -> None:
    engine, clients = _make_engine()
    await engine.start()
    session = await engine.create_session(cwd=_workspace("repo"), workspace_key="ws:compact-stream")
    sid = session.session_id
    turn = "turn-compact"
    first = v2.ThreadItem(v2.ContextCompactionThreadItem(id="first", type="contextCompaction"))
    second = v2.ThreadItem(v2.ContextCompactionThreadItem(id="second", type="contextCompaction"))
    sample = v2.TokenUsageBreakdown(
        input_tokens=1200, output_tokens=100, cached_input_tokens=800,
        cache_write_input_tokens=0, reasoning_output_tokens=0, total_tokens=1300,
    )
    usage = v2.ThreadTokenUsageUpdatedNotification(
        thread_id=sid, turn_id=turn,
        token_usage=v2.ThreadTokenUsage(
            last=sample, total=sample.model_copy(update={"total_tokens": 86_000}),
            model_context_window=200_000,
        ),
    )

    def completed(item: v2.ThreadItem) -> Notification:
        return _notif("item/completed", v2.ItemCompletedNotification(
            thread_id=sid, turn_id=turn, item=item, completed_at_ms=2000,
        ))

    script = [
        _notif("item/started", v2.ItemStartedNotification(
            thread_id=sid, turn_id=turn, item=first, started_at_ms=1000,
        )),
        _notif("thread/tokenUsage/updated", usage),
        _notif("thread/tokenUsage/updated", usage),
        completed(first),
        completed(first),
        completed(second),
        _notif("thread/tokenUsage/updated", usage.model_copy(update={"thread_id": "child"})),
        _notif("thread/compacted", v2.ContextCompactedNotification(thread_id="child", turn_id=turn)),
    ]
    clients[0].enqueue_handle(sid, FakeTurnHandle(thread_id=sid, turn_id=turn, notifications=script))
    events: list[AgentEvent] = []
    result = await engine.run_turn(
        TurnRequest(session=session, prompt="work", workspace_key=session.workspace_key),
        on_event=events.append,
    )
    samples = [event.usage for event in events if isinstance(event, UsageEvent)]
    assert len(samples) == 1 and samples[0].effective_total_tokens == 1300
    assert [event.usage for event in events if isinstance(event, CompactEvent)] == [samples[0], None]
    assert result.context_usage is None and engine.latest_usage(sid) is None
    billed = engine.get_cumulative_usage(sid)
    assert billed is not None and billed.effective_total_tokens == 86_000
    await engine.close()


@pytest.mark.asyncio
async def test_compact_cold_session_resumes_first_and_coalesces_concurrent_calls(
    tmp_path: Path,
) -> None:
    """Cold/uncached session resumes before compacting, and concurrent calls share one resume + compact."""
    prompt_store = PromptStore(tmp_path / "pre-instructions.txt")
    prompt_store.save("Keep answers concise.")
    engine, clients = _make_engine(
        CodexEngineConfig(
            default_model="gpt-6.2-sol",
            plan_reasoning_effort="max",
            endpoint_base_url="https://relay.example.com/v1",
            endpoint_api_key="sk-test-" + "a" * 24,
            prompt_store=prompt_store,
            prompt_enabled=True,
            compact_timeout_seconds=5.0,
        )
    )
    await engine.start()
    client = clients[0]
    raw = client._client
    cold_sid = "thread-cold-after-restart"

    client.resume_started_gate = asyncio.Event()
    client.resume_release_gate = asyncio.Event()
    raw.compact_scripts[cold_sid] = [
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id=cold_sid,
                turn_id="cold-cmp-t1",
                completed_at_ms=3000,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="cold-cmp-1", type="contextCompaction"
                    )
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=cold_sid,
                turn=v2.Turn(
                    id="cold-cmp-t1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    t1 = asyncio.create_task(engine.compact(cold_sid, cwd=_workspace("workspace/proj-a")))
    await asyncio.wait_for(client.resume_started_gate.wait(), timeout=2.0)
    t2 = asyncio.create_task(engine.compact(cold_sid, cwd=_workspace("workspace/proj-a")))
    await asyncio.sleep(0.02)
    client.resume_release_gate.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.outcome == CompactOutcome.COMPACTED
    assert r2.outcome == CompactOutcome.COMPACTED
    assert len(client.thread_resume_calls) == 1
    assert len(client.thread_start_calls) == 0
    resume_call = client.thread_resume_calls[0]
    assert resume_call["thread_id"] == cold_sid
    assert resume_call["cwd"] == _workspace("workspace/proj-a")
    assert resume_call["approval_mode"] == ApprovalMode.deny_all
    assert resume_call["sandbox"] == Sandbox.workspace_write
    assert resume_call["model"] == "gpt-6.2-sol"
    assert resume_call["model_provider"] == "codex_tg"
    assert resume_call["developer_instructions"] == "Keep answers concise."
    assert resume_call["config"] == {"plan_mode_reasoning_effort": "max"}
    assert raw.compact_calls == [cold_sid]
    assert [name for name, _ in raw.events_log] == [
        "thread_resume",
        "register_goal_operation",
        "thread_compact",
        "unregister_goal_operation",
    ]
    await engine.close()


@pytest.mark.asyncio
async def test_compact_cold_session_missing_rollout_fails_without_creating_orphan_thread() -> None:
    """Missing rollout during cold compact must fail honestly and never call thread_start."""
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=5.0))
    await engine.start()
    client = clients[0]
    raw = client._client
    missing_sid = "thread-rollout-missing"
    client.resume_errors[missing_sid] = InvalidRequestError(
        -32600, f"no rollout found for thread id {missing_sid}"
    )

    res = await engine.compact(missing_sid, cwd=_workspace("workspace/proj-missing"))
    assert res.outcome == CompactOutcome.FAILED
    assert "no rollout found" in res.detail.lower()
    assert len(client.thread_resume_calls) == 1
    assert len(client.thread_start_calls) == 0
    assert raw.compact_calls == []
    assert raw.registered_states == []
    await engine.close()


@pytest.mark.asyncio
async def test_compact_cached_session_retries_once_with_force_resume_on_thread_not_found() -> None:
    """Cached session evicted by app-server retries once with force_resume on 'thread not found'."""
    engine, clients = _make_engine(CodexEngineConfig(compact_timeout_seconds=5.0))
    await engine.start()
    session = await engine.create_session(cwd=_workspace("workspace/proj-evicted"), workspace_key="ws:evicted")
    client = clients[0]
    raw = client._client

    # First thread_compact fails with 'thread not found'; retry after force_resume succeeds.
    raw.compact_errors.append(
        InvalidRequestError(-32600, f"thread not found: {session.session_id}")
    )
    raw.compact_scripts[session.session_id] = [
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id=session.session_id,
                turn_id="evicted-cmp-t1",
                completed_at_ms=4000,
                item=v2.ThreadItem(
                    v2.ContextCompactionThreadItem(
                        id="evicted-cmp-1", type="contextCompaction"
                    )
                ),
            ),
        ),
        _notif(
            "turn/completed",
            v2.TurnCompletedNotification(
                thread_id=session.session_id,
                turn=v2.Turn(
                    id="evicted-cmp-t1", items=[], status=v2.TurnStatus.completed
                ),
            ),
        ),
    ]

    res = await engine.compact(session.session_id)
    assert res.outcome == CompactOutcome.COMPACTED
    assert len(client.thread_resume_calls) == 1
    assert client.thread_resume_calls[0]["thread_id"] == session.session_id
    assert client.thread_resume_calls[0]["cwd"] == _workspace("workspace/proj-evicted")
    assert raw.compact_calls == [session.session_id, session.session_id]
    assert [name for name, _ in raw.events_log] == [
        "register_goal_operation",
        "thread_compact",
        "unregister_goal_operation",
        "thread_resume",
        "register_goal_operation",
        "thread_compact",
        "unregister_goal_operation",
    ]
    assert session.session_id not in raw.goal_active_states
    await engine.close()


@pytest.mark.asyncio
async def test_run_goal_strips_endpoint_and_secrets_before_persisting_to_sqlite(
    tmp_path: Path,
) -> None:
    """SEC-P8-01: CodexEngine.run_goal must never persist endpoint or secrets in goals table."""
    import json
    import sqlite3

    sentinel_key = "sk-proj-" + "codexgoal" + "_" + "0123456789" * 3
    sentinel_opaque = "opaque-codex-auth-token-998877"
    sentinel_header_tok = "bearer-codex-hdr-1122334455"

    db_path = tmp_path / "codex_goal_sec.db"
    db = StorageDB(db_path)
    goal_store = GoalStore(db)
    engine, clients = _make_engine(
        CodexEngineConfig(endpoint_api_key=sentinel_key, endpoint_base_url="https://relay.example.invalid/v1"),
        goal_store=goal_store,
    )
    try:
        await engine.start()
        session = await engine.create_session(cwd=_workspace("repo/app"), workspace_key="topic:-1009:7")
        raw = clients[0]._client

        raw.goal_scripts[session.session_id] = [
            _notif(
                "turn/started",
                v2.TurnStartedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(id="phys-sec-1", items=[], status=v2.TurnStatus.in_progress),
                ),
            ),
            _notif(
                "thread/goal/updated",
                v2.ThreadGoalUpdatedNotification(
                    thread_id=session.session_id,
                    turn_id="phys-sec-1",
                    goal=v2.ThreadGoal(
                        created_at=100,
                        objective="Verify secure goal persistence",
                        status=v2.ThreadGoalStatus.complete,
                        thread_id=session.session_id,
                        time_used_seconds=3,
                        token_budget=100_000,
                        tokens_used=1_200,
                        updated_at=103,
                    ),
                ),
            ),
            _notif(
                "turn/completed",
                v2.TurnCompletedNotification(
                    thread_id=session.session_id,
                    turn=v2.Turn(id="phys-sec-1", items=[], status=v2.TurnStatus.completed),
                ),
            ),
        ]

        request_metadata: dict[str, Any] = {
            "chat_id": -1009,
            "topic_id": 7,
            "task_id": 501,
            "cwd": _workspace("repo/app"),
            "model": "gpt-5.4",
            "effort": "high",
            "thread_id": "thr-sec-1",
            "session_id": session.session_id,
            "endpoint": {
                "engine": "codex",
                "base_url": "https://relay.example.invalid/v1",
                "api_key": sentinel_key,
                "auth_token": sentinel_opaque,
                "headers": {"Authorization": f"Bearer {sentinel_header_tok}"},
            },
            "api_key": sentinel_key,
            "auth_token": sentinel_opaque,
            "headers": {"X-API-Key": sentinel_key},
            "secret": "opaque-top-secret-1",
            "password": "opaque-password-1",
            "cookie": "sid=opaque-cookie-1",
        }

        result = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Verify secure goal persistence",
                workspace_key="topic:-1009:7",
                model="gpt-5.4",
                effort="high",
                goal=GoalSpec(
                    objective="Verify secure goal persistence",
                    goal_id="goal-codex-sec-1",
                ),
                metadata=request_metadata,
            )
        )
        assert result.status == TurnStatus.COMPLETED
        assert result.goal_status == GoalStatus.COMPLETED
        # In-memory request metadata must not be mutated (runtime endpoint stays intact).
        assert request_metadata["endpoint"]["api_key"] == sentinel_key

        # Inspect raw SQLite row directly: zero 'endpoint' key and zero sentinel fragments.
        raw_conn = sqlite3.connect(db_path)
        try:
            row = raw_conn.execute(
                "SELECT * FROM goals WHERE goal_id=?",
                ("goal-codex-sec-1",),
            ).fetchone()
            col_names = [desc[0] for desc in raw_conn.execute("SELECT * FROM goals LIMIT 0").description]
        finally:
            raw_conn.close()
        assert row is not None
        row_map = dict(zip(col_names, row, strict=True))
        full_row_text = json.dumps(row_map, ensure_ascii=False)
        for forbidden in (
            '"endpoint"',
            sentinel_key,
            sentinel_opaque,
            sentinel_header_tok,
            "opaque-top-secret-1",
            "opaque-password-1",
            "opaque-cookie-1",
        ):
            assert forbidden not in full_row_text

        persisted_meta = json.loads(str(row_map["metadata_json"]))
        assert "endpoint" not in persisted_meta
        assert persisted_meta == {
            "chat_id": -1009,
            "topic_id": 7,
            "task_id": 501,
            "cwd": _workspace("repo/app"),
            "model": "gpt-5.4",
            "effort": "high",
            "thread_id": "thr-sec-1",
            "session_id": session.session_id,
        }

        # Error detail leaking runtime API key is also scrubbed before persisting to goals.detail.
        raw.start_goal_error = RuntimeError(
            f"Relay rejected {sentinel_key} and Bearer {sentinel_header_tok}"
        )
        failed = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Trigger error scrub",
                workspace_key="topic:-1009:7",
                goal=GoalSpec(
                    objective="Trigger error scrub",
                    goal_id="goal-codex-sec-err",
                ),
                metadata={"chat_id": -1009, "endpoint": request_metadata["endpoint"]},
            )
        )
        assert failed.status == TurnStatus.FAILED
        assert failed.error is not None
        assert sentinel_key not in failed.error
        assert sentinel_header_tok not in failed.error
        err_rec = goal_store.get_goal("goal-codex-sec-err")
        assert err_rec is not None and err_rec.detail is not None
        assert sentinel_key not in err_rec.detail
        assert sentinel_header_tok not in err_rec.detail
        assert err_rec.metadata == {"chat_id": -1009}
    finally:
        await engine.close()
        db.close()


def test_map_codex_reasoning_thread_item_started_and_completed() -> None:
    """ReasoningThreadItem start (empty & non-empty) and completion map to thinking deltas."""
    # 1. ItemStartedNotification with empty summary immediately lights up thinking state.
    started_empty = codex_events_module.map_codex_notification(
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                thread_id="thr-r1",
                turn_id="turn-r1",
                started_at_ms=1000,
                item=v2.ThreadItem(
                    v2.ReasoningThreadItem(id="rs-1", type="reasoning", summary=[])
                ),
            ),
        ),
        default_session_id="thr-r1",
        default_turn_id="turn-r1",
    )
    assert len(started_empty.events) == 1
    ev0 = started_empty.events[0]
    assert isinstance(ev0, TextDeltaEvent)
    assert ev0.is_thinking is True
    assert ev0.delta == ""
    assert ev0.session_id == "thr-r1"
    assert ev0.turn_id == "turn-r1"

    # 2. ItemStartedNotification with summary=None also emits empty thinking start event.
    started_none = codex_events_module.map_codex_notification(
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                thread_id="thr-r1",
                turn_id="turn-r1",
                started_at_ms=1001,
                item=v2.ThreadItem(
                    v2.ReasoningThreadItem(id="rs-2", type="reasoning", summary=None)
                ),
            ),
        ),
        default_session_id="thr-r1",
        default_turn_id="turn-r1",
    )
    assert len(started_none.events) == 1
    assert isinstance(started_none.events[0], TextDeltaEvent)
    assert started_none.events[0].is_thinking is True
    assert started_none.events[0].delta == ""

    # 3. ItemStartedNotification with non-empty summary strips & joins lines.
    started_summary = codex_events_module.map_codex_notification(
        _notif(
            "item/started",
            v2.ItemStartedNotification(
                thread_id="thr-r1",
                turn_id="turn-r1",
                started_at_ms=1002,
                item=v2.ThreadItem(
                    v2.ReasoningThreadItem(
                        id="rs-3",
                        type="reasoning",
                        summary=["  Inspecting progress_board.py  ", "", "Checking 429 gate"],
                    )
                ),
            ),
        ),
        default_session_id="thr-r1",
        default_turn_id="turn-r1",
    )
    assert len(started_summary.events) == 1
    ev_sum = started_summary.events[0]
    assert isinstance(ev_sum, TextDeltaEvent)
    assert ev_sum.is_thinking is True
    assert ev_sum.delta == "Inspecting progress_board.py\nChecking 429 gate"

    # 4. ItemCompletedNotification with summary emits final summary; empty emits nothing.
    completed_summary = codex_events_module.map_codex_notification(
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id="thr-r1",
                turn_id="turn-r1",
                completed_at_ms=2000,
                item=v2.ThreadItem(
                    v2.ReasoningThreadItem(
                        id="rs-3",
                        type="reasoning",
                        summary=["Finalized gate design"],
                    )
                ),
            ),
        ),
        default_session_id="thr-r1",
        default_turn_id="turn-r1",
    )
    assert len(completed_summary.events) == 1
    ev_done = completed_summary.events[0]
    assert isinstance(ev_done, TextDeltaEvent)
    assert ev_done.is_thinking is True
    assert ev_done.delta == "Finalized gate design"

    completed_empty = codex_events_module.map_codex_notification(
        _notif(
            "item/completed",
            v2.ItemCompletedNotification(
                thread_id="thr-r1",
                turn_id="turn-r1",
                completed_at_ms=2001,
                item=v2.ThreadItem(
                    v2.ReasoningThreadItem(id="rs-1", type="reasoning", summary=[])
                ),
            ),
        ),
        default_session_id="thr-r1",
        default_turn_id="turn-r1",
    )
    assert completed_empty.events == []





