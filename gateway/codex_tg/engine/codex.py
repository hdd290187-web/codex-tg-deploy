"""Codex 0.173.0 AgentEngine implementation over native openai_codex SDK.

Composed from:
- :mod:`codex_tg.engine.codex_events`: pure Notification -> AgentEvent mapping,
  usage parsing, and status/error conversions;
- :mod:`codex_tg.engine.codex_ops`: SDK config construction, turn/goal loops,
  steer/interrupt routing, and event-driven compaction.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox

from ..config_defaults import CODEX_BASELINE_VERSION, CODEX_REASONING_EFFORTS
from ..pre_instructions import compose_developer_instructions, sync_agents_md
from ..storage.goals import GoalRecord, GoalStore
from .codex_ops import (
    CodexEngineConfig,
    CodexRuntimeState,
    SessionState,
    build_sdk_config,
    execute_clear_goal,
    execute_compact,
    execute_goal,
    execute_interrupt,
    execute_pause_goal,
    execute_steer,
    execute_turn,
)
from .protocol import (
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EventCallback,
    GoalStateEvent,
    GoalStatus,
    SessionHandle,
    SteerRequest,
    SteerResult,
    TokenUsage,
    TurnRequest,
    TurnResult,
)

logger = logging.getLogger(__name__)


class CodexEngine:
    """Unified :class:`AgentEngine` implementation backed by ``openai_codex`` 0.173.0."""

    def __init__(
        self,
        config: CodexEngineConfig | None = None,
        *,
        goal_store: GoalStore | None = None,
        client_factory: Callable[[CodexConfig], Any] | None = None,
    ) -> None:
        self.config: CodexEngineConfig = config or CodexEngineConfig()
        self._state = CodexRuntimeState(self.config, goal_store=goal_store)
        self._client_factory: Callable[[CodexConfig], Any] = (
            client_factory if client_factory is not None else AsyncCodex
        )
        self._client: Any | None = None
        self._sdk_config: CodexConfig | None = None
        self._started: bool = False
        self._lifecycle_lock = asyncio.Lock()

    @property
    def engine_id(self) -> EngineId:
        return "codex"

    @property
    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(
            engine_id="codex",
            display_name="Codex",
            baseline_version=CODEX_BASELINE_VERSION,
            supports_native_goal=True,
            supports_live_steer=True,
            supports_native_compact=True,
            supports_auto_compact=True,
            supports_subagent_tracking=True,
            supports_plan_steps=True,
            supports_websockets=True,
            supports_mcp=True,
            supported_efforts=CODEX_REASONING_EFFORTS,
        )

    @property
    def sdk_config(self) -> CodexConfig | None:
        """Last :class:`CodexConfig` built for starting the SDK client."""
        return self._sdk_config

    def build_sdk_config(self) -> CodexConfig:
        """Build a clean :class:`CodexConfig` with WebSocket forced on and MCP injected."""
        return build_sdk_config(self.config)

    def sync_pre_instructions(
        self,
        *,
        enabled: bool | None = None,
        instructions: str | None = None,
    ) -> Path | None:
        """Synchronize the managed pre-instructions block in ``$CODEX_HOME/AGENTS.md``."""
        if self.config.codex_home is None:
            return None
        effective_enabled = (
            self.config.prompt_enabled if enabled is None else enabled
        )
        if instructions is not None:
            text = instructions
        elif self.config.prompt_store is not None:
            text = self.config.prompt_store.read()
        else:
            text = ""
        return sync_agents_md(
            self.config.codex_home,
            text,
            enabled=effective_enabled,
        )

    def _resolve_developer_instructions(
        self,
        extra_instructions: str | None = None,
        *,
        revision: str | None = None,
    ) -> str | None:
        return compose_developer_instructions(
            self.config.prompt_store,
            enabled=self.config.prompt_enabled,
            revision=revision,
            extra_instructions=extra_instructions,
        )

    def _require_client(self) -> Any:
        if not self._started or self._client is None:
            raise RuntimeError(
                "CodexEngine is not started; call await engine.start() first"
            )
        return self._client

    def _raw_client(self) -> Any:
        client = self._require_client()
        raw = getattr(client, "_client", None)
        return raw if raw is not None else client

    def get_session_usage(self, session_id: str) -> TokenUsage | None:
        """Return the latest per-turn context window :class:`TokenUsage` for a session."""
        return self._state.get_session_usage(session_id)

    def get_cumulative_usage(self, session_id: str) -> TokenUsage | None:
        """Return the latest cumulative :class:`TokenUsage` for a session."""
        return self._state.get_cumulative_usage(session_id)

    async def start(self) -> None:
        """Start the Codex app-server client and sync managed ``AGENTS.md``."""
        async with self._lifecycle_lock:
            if self._started and self._client is not None:
                return
            if (
                self.config.codex_home is not None
                and self.config.prompt_store is not None
            ):
                self.sync_pre_instructions()
            sdk_config = self.build_sdk_config()
            client = self._client_factory(sdk_config)
            enter = getattr(client, "__aenter__", None)
            if callable(enter):
                await enter()
            else:
                start_fn = getattr(client, "start", None)
                if callable(start_fn):
                    await start_fn()
            self._sdk_config = sdk_config
            self._client = client
            self._started = True

    async def close(self) -> None:
        """Close the Codex app-server client and clear in-memory session caches."""
        async with self._lifecycle_lock:
            self._started = False
            self._state.fail_all_compact_waiters(
                "CodexEngine closed while waiting for compaction"
            )
            self._state.sessions.clear()
            client = self._client
            self._client = None
            if client is not None:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    await close_fn()

    async def health_check(self) -> EngineHealth:
        """Verify Codex app-server initialization state and version metadata."""
        if not self._started or self._client is None:
            return EngineHealth(
                healthy=False,
                detail="Codex engine is not started",
                version=None,
                metadata={
                    "started": False,
                    "baseline_version": CODEX_BASELINE_VERSION,
                },
            )
        try:
            metadata = self._client.metadata
            server_info = getattr(metadata, "serverInfo", None)
            server_version = getattr(server_info, "version", None)
            server_name = getattr(server_info, "name", None)
            user_agent = getattr(metadata, "userAgent", None)
            resolved_version = (
                str(server_version) if server_version else CODEX_BASELINE_VERSION
            )
            return EngineHealth(
                healthy=True,
                detail="Codex app-server ready",
                version=resolved_version,
                metadata={
                    "started": True,
                    "baseline_version": CODEX_BASELINE_VERSION,
                    "server_name": server_name,
                    "user_agent": user_agent,
                    "websockets_enabled": True,
                    "active_runs": len(self._state.active_runs),
                    "cached_sessions": len(self._state.sessions),
                },
            )
        except Exception as exc:
            return EngineHealth(
                healthy=False,
                detail=f"Codex app-server unhealthy: {exc}",
                version=None,
                metadata={
                    "started": self._started,
                    "baseline_version": CODEX_BASELINE_VERSION,
                    "error_type": type(exc).__name__,
                },
            )

    def _thread_config_payload(self) -> dict[str, Any] | None:
        if self.config.plan_reasoning_effort:
            return {"plan_mode_reasoning_effort": self.config.plan_reasoning_effort}
        return None

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        """Create a new workspace-isolated Codex thread."""
        client = self._require_client()
        resolved_model = model or self.config.default_model
        resolved_effort = effort or self.config.default_effort
        resolved_instructions = self._resolve_developer_instructions(
            developer_instructions
        )
        model_provider = (
            self.config.provider_id if self.config.endpoint_base_url else None
        )
        thread = await client.thread_start(
            approval_mode=ApprovalMode.deny_all,
            cwd=cwd,
            model=resolved_model,
            model_provider=model_provider,
            sandbox=Sandbox.full_access,
            developer_instructions=resolved_instructions,
            config=self._thread_config_payload(),
        )
        session_id = str(thread.id)
        metadata: dict[str, Any] = {}
        if model_provider:
            metadata["model_provider"] = model_provider
        handle = SessionHandle(
            engine_id="codex",
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )
        self._state.sessions[session_id] = SessionState(handle=handle, thread=thread)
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
        """Resume an existing Codex thread, falling back cleanly if rollout is missing."""
        client = self._require_client()
        resolved_model = model or self.config.default_model
        resolved_effort = effort or self.config.default_effort
        resolved_instructions = self._resolve_developer_instructions(
            developer_instructions
        )
        model_provider = (
            self.config.provider_id if self.config.endpoint_base_url else None
        )
        try:
            thread = await client.thread_resume(
                session_id,
                approval_mode=ApprovalMode.deny_all,
                cwd=cwd,
                model=resolved_model,
                model_provider=model_provider,
                sandbox=Sandbox.full_access,
                developer_instructions=resolved_instructions,
                config=self._thread_config_payload(),
            )
        except Exception as exc:
            if "no rollout found for thread id" not in str(exc).lower():
                raise
            logger.warning(
                "Codex rollout missing for session %s in workspace %s; creating fresh session",
                session_id,
                workspace_key,
            )
            self._state.sessions.pop(session_id, None)
            fresh = await self.create_session(
                cwd=cwd,
                workspace_key=workspace_key,
                model=resolved_model,
                effort=resolved_effort,
                developer_instructions=developer_instructions,
            )
            fallback_meta = dict(fresh.metadata)
            fallback_meta["resumed_fallback_from"] = session_id
            updated = SessionHandle(
                engine_id=fresh.engine_id,
                session_id=fresh.session_id,
                cwd=fresh.cwd,
                workspace_key=fresh.workspace_key,
                model=fresh.model,
                effort=fresh.effort,
                created_at=fresh.created_at,
                metadata=fallback_meta,
            )
            cached = self._state.sessions.get(updated.session_id)
            if cached is not None:
                cached.handle = updated
            return updated

        resumed_id = str(thread.id)
        previous = self._state.sessions.get(resumed_id)
        metadata: dict[str, Any] = {}
        if model_provider:
            metadata["model_provider"] = model_provider
        handle = SessionHandle(
            engine_id="codex",
            session_id=resumed_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )
        self._state.sessions[resumed_id] = SessionState(
            handle=handle,
            thread=thread,
            last_usage=previous.last_usage if previous is not None else None,
            cumulative_usage=previous.cumulative_usage if previous is not None else None,
            goal_id=previous.goal_id if previous is not None else None,
        )
        return handle

    async def _ensure_thread(
        self,
        session: SessionHandle,
        *,
        model: str | None = None,
        developer_instructions: str | None = None,
    ) -> tuple[SessionHandle, Any]:
        cached = self._state.sessions.get(session.session_id)
        if cached is not None and cached.thread is not None:
            return session, cached.thread
        resumed = await self.resume_session(
            session.session_id,
            cwd=session.cwd,
            workspace_key=session.workspace_key,
            model=model or session.model,
            effort=session.effort,
            developer_instructions=developer_instructions,
        )
        entry = self._state.sessions[resumed.session_id]
        assert entry.thread is not None
        return resumed, entry.thread

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Execute a single Codex turn bound to ``request.workspace_key`` and ``request.session.cwd``."""
        session, thread = await self._ensure_thread(
            request.session,
            model=request.model,
            developer_instructions=request.developer_instructions,
        )
        return await execute_turn(
            self._state,
            session=session,
            thread=thread,
            request=request,
            on_event=on_event,
        )

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        """Execute a native Codex ``ThreadGoal`` with full goal streaming and SQLite persistence."""
        session, _thread = await self._ensure_thread(
            request.session,
            model=request.model,
            developer_instructions=request.developer_instructions,
        )
        effective_request = (
            request
            if session is request.session
            and session.session_id == request.session.session_id
            else TurnRequest(
                session=session,
                prompt=request.prompt,
                workspace_key=request.workspace_key,
                model=request.model,
                effort=request.effort,
                attachments=request.attachments,
                goal=request.goal,
                developer_instructions=request.developer_instructions,
                metadata=request.metadata,
            )
        )
        return await execute_goal(
            self._state,
            raw_client=self._raw_client(),
            request=effective_request,
            on_event=on_event,
        )

    async def steer(self, request: SteerRequest) -> SteerResult:
        """Inject a mid-turn steering instruction into an active Codex turn or goal."""
        return await execute_steer(
            self._state,
            raw_client_getter=self._raw_client,
            request=request,
        )

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        """Interrupt the active turn or goal running in ``workspace_key``."""
        return await execute_interrupt(
            self._state,
            raw_client_getter=self._raw_client,
            workspace_key=workspace_key,
            session_id=session_id,
            turn_id=turn_id,
        )

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        """Pause a persisted Codex ``ThreadGoal`` via ``thread/goal/set`` and sync ``GoalStore``."""
        return await execute_pause_goal(
            self._state,
            raw_client=self._raw_client(),
            session_id=session_id,
        )

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        """Clear a persisted Codex ``ThreadGoal`` via ``thread/goal/clear`` and sync ``GoalStore``."""
        return await execute_clear_goal(
            self._state,
            raw_client=self._raw_client(),
            session_id=session_id,
        )

    async def recover_goals(
        self,
        reason: str = "Gateway restarted while goal was active; paused for recovery.",
    ) -> list[GoalRecord]:
        """Transition interrupted active goals to paused and return recoverable Codex goals."""
        if self._state.goal_store is None:
            return []
        await self._state.goal_store.arecover_interrupted_goals(reason=reason)
        paused = await self._state.goal_store.alist_goals(
            status=GoalStatus.PAUSED, limit=100
        )
        return [record for record in paused if record.engine == "codex"]

    async def compact(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
    ) -> CompactResult:
        """Trigger native ``thread/compact/start`` and wait via event routing for confirmation."""
        _ = cwd
        return await execute_compact(
            self._state,
            raw_client=self._raw_client(),
            session_id=session_id,
        )


__all__ = [
    "CodexEngine",
    "CodexEngineConfig",
]
