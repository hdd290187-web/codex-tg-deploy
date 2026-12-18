"""Claude Code 2.1.332 AgentEngine facade over bidirectional stream-json.

Composes :mod:`codex_tg.engine.claude_parser` (event normalization) and
:mod:`codex_tg.engine.claude_ops` (command/env construction, subprocess turn
lifecycle, live steer, ``/goal`` advancement, and honest ``/compact``) without
mixins while preserving the frozen :class:`AgentEngine` contract.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ..config_defaults import CLAUDE_BASELINE_VERSION, CLAUDE_EFFORT_LEVELS
from ..config_files import claude_snapshot
from ..credentials import normalized_endpoint
from ..storage.goals import GoalStore
from ._claude_command import (
    build_claude_command,
    build_claude_environment,
    find_session_path,
    validate_effort,
    validate_model,
)
from ._claude_goal import (
    run_claude_goal,
)
from ._claude_inspect import (
    build_honest_compact_result,
    check_claude_health,
    list_claude_sessions,
    probe_claude_endpoint,
)
from ._claude_runtime import (
    GOAL_BLOCKED_MARKER,
    GOAL_COMPLETE_MARKER,
    UNSET,
    ClaudeEngineConfig,
    ClaudeRuntimeState,
    ProcessFactory,
    StdinStreamProtocol,
    StdoutStreamProtocol,
    SubprocessProtocol,
    UnsetType,
)
from ._claude_turn import (
    execute_claude_turn,
)
from .claude_ops import (
    clear_claude_goal,
    close_turn_stdin,
    default_process_factory,
    interrupt_active_work,
    pause_claude_goal,
    steer_active_turn,
    terminate_process,
)
from .claude_parser import ClaudeStreamParser
from .protocol import (
    CompactResult,
    EngineCapabilities,
    EngineHealth,
    EngineId,
    EventCallback,
    GoalStateEvent,
    SessionHandle,
    SteerRequest,
    SteerResult,
    TokenUsage,
    TurnRequest,
    TurnResult,
)

__all__ = [
    "GOAL_BLOCKED_MARKER",
    "GOAL_COMPLETE_MARKER",
    "ClaudeEngine",
    "ClaudeEngineConfig",
    "ClaudeStreamParser",
    "ProcessFactory",
    "StdinStreamProtocol",
    "StdoutStreamProtocol",
    "SubprocessProtocol",
]

# Keep stdlib ``time`` module reference exposed for callers/tests patching
# ``codex_tg.engine.claude.time.monotonic``.
_TIME_MODULE = time


class ClaudeEngine:
    """Unified :class:`AgentEngine` implementation for Claude Code 2.1.332+."""

    _CAPABILITIES: Final[EngineCapabilities] = EngineCapabilities(
        engine_id="claude",
        display_name="Claude Code",
        baseline_version=CLAUDE_BASELINE_VERSION,
        supports_native_goal=False,
        supports_live_steer=True,
        supports_native_compact=False,
        supports_auto_compact=True,
        supports_subagent_tracking=True,
        supports_plan_steps=True,
        supports_websockets=False,
        supports_mcp=True,
        supported_efforts=CLAUDE_EFFORT_LEVELS,
    )

    def __init__(
        self,
        config: ClaudeEngineConfig | None = None,
        *,
        goal_store: GoalStore | None = None,
        process_factory: ProcessFactory | None = None,
    ) -> None:
        resolved_config = config or ClaudeEngineConfig()
        self.config: ClaudeEngineConfig = resolved_config
        self._state: ClaudeRuntimeState = ClaudeRuntimeState(
            config=resolved_config,
            goal_store=goal_store,
            process_factory=process_factory or default_process_factory,
            custom_process_factory=process_factory is not None,
        )

    @property
    def engine_id(self) -> EngineId:
        return "claude"

    @property
    def capabilities(self) -> EngineCapabilities:
        return self._CAPABILITIES

    def latest_usage(self, session_id: str) -> TokenUsage | None:
        """Return the latest observed :class:`TokenUsage` for ``session_id``."""
        return self._state.session_usage.get(session_id)

    def has_active_runs(self) -> bool:
        """Return ``True`` while any Claude Code turn or goal is in flight."""
        return bool(self._state.active_turns or self._state.active_goals)

    def configure_endpoint(
        self,
        base_url: str | None,
        api_key: str | None,
        auth: str = "api_key",
    ) -> None:
        """Update Claude endpoint and auth settings for subsequent turns."""
        if base_url or api_key:
            ep = normalized_endpoint("claude", base_url or "", api_key or "", auth)
            base_url, api_key = ep["base_url"], ep["api_key"]
        self.config.endpoint_base_url = base_url
        self.config.endpoint_api_key = api_key
        self.config.endpoint_auth = (auth or "api_key").strip().lower() or "api_key"

    async def apply_endpoint(
        self,
        base_url: str | None,
        api_key: str | None,
        auth: str = "api_key",
    ) -> None:
        """Apply updated endpoint settings immediately (takes effect on next turn)."""
        self.configure_endpoint(base_url, api_key, auth)

    def set_delivery_mcp(self, delivery_mcp: Mapping[str, Any] | None) -> None:
        """Update Telegram delivery MCP configuration for future Claude turns."""
        self.config.delivery_mcp = dict(delivery_mcp) if delivery_mcp is not None else None

    async def reload_config(self) -> None:
        """Validate ``settings.json`` snapshot so subsequent turns load cleanly."""
        await asyncio.to_thread(claude_snapshot, self.config.data_dir / "settings.json")

    async def list_sessions(self, page: int = 0, limit: int = 8) -> dict[str, Any]:
        """List persisted top-level Claude sessions with unified pagination shape."""
        return await list_claude_sessions(self._state, page=page, limit=limit)

    async def probe_endpoint(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[bool, str, str]:
        """Probe endpoint reachability and detect working auth mode."""
        return await probe_claude_endpoint(
            self._state,
            base_url,
            api_key,
            model=model,
            effort=effort,
        )

    def session_path(self, session_id: str) -> Path | None:
        """Locate an existing Claude top-level session JSONL file safely."""
        return find_session_path(self.config.data_dir, session_id)

    def build_command(
        self,
        *,
        session_id: str,
        model: str | None = None,
        effort: str | None = None,
        resume: bool = False,
        resume_target: str | None = None,
        settings_path: Path | None = None,
        mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
        developer_instructions: str | None = None,
        auto_compact: bool | None = None,
        auto_compact_threshold: str | int | None | UnsetType = UNSET,
        forward_subagent_text: bool | None = None,
        delivery_task_id: int | str | None = None,
        extra_args: Sequence[str] = (),
    ) -> list[str]:
        """Construct the Claude Code 2.1.332 CLI argv list."""
        return build_claude_command(
            self.config,
            session_id=session_id,
            model=model,
            effort=effort,
            resume=resume,
            resume_target=resume_target,
            settings_path=settings_path,
            mcp_servers=mcp_servers,
            developer_instructions=developer_instructions,
            auto_compact=auto_compact,
            auto_compact_threshold=auto_compact_threshold,
            forward_subagent_text=forward_subagent_text,
            delivery_task_id=delivery_task_id,
            extra_args=extra_args,
        )

    def build_environment(
        self,
        *,
        endpoint_base_url: str | None = None,
        endpoint_api_key: str | None = None,
        endpoint_auth: str | None = None,
        settings: Mapping[str, Any] | None = None,
        auto_compact: bool | None = None,
        auto_compact_threshold: str | int | None | UnsetType = UNSET,
    ) -> dict[str, str]:
        """Build a clean subprocess environment for Claude Code 2.1.332."""
        return build_claude_environment(
            self.config,
            endpoint_base_url=endpoint_base_url,
            endpoint_api_key=endpoint_api_key,
            endpoint_auth=endpoint_auth,
            settings=settings,
            auto_compact=auto_compact,
            auto_compact_threshold=auto_compact_threshold,
        )

    async def start(self) -> None:
        health = await self.health_check()
        self._state.ready = health.healthy

    async def close(self) -> None:
        for goal_ctx in list(self._state.active_goals.values()):
            goal_ctx.request_pause()
        for active in list(self._state.active_turns.values()):
            active.request_interrupt()
            await close_turn_stdin(active)
            await terminate_process(active.process)
        self._state.active_turns.clear()
        self._state.ready = False

    async def health_check(self) -> EngineHealth:
        return await check_claude_health(self._state)

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle:
        resolved_model = validate_model(model if model is not None else self.config.default_model)
        resolved_effort = validate_effort(
            effort if effort is not None else self.config.default_effort
        )
        session_id = str(uuid.uuid4())
        metadata: dict[str, Any] = {"resumed": False}
        if developer_instructions and developer_instructions.strip():
            metadata["developer_instructions"] = developer_instructions.strip()
        return SessionHandle(
            engine_id="claude",
            session_id=session_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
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
        cleaned_id = session_id.strip()
        if not cleaned_id:
            raise ValueError("session_id must be non-empty")
        resolved_model = validate_model(model if model is not None else self.config.default_model)
        resolved_effort = validate_effort(
            effort if effort is not None else self.config.default_effort
        )
        self._state.known_sessions.add(cleaned_id)
        metadata: dict[str, Any] = {"resumed": True}
        existing_path = self.session_path(cleaned_id)
        if existing_path is not None:
            metadata["session_path"] = str(existing_path)
        if developer_instructions and developer_instructions.strip():
            metadata["developer_instructions"] = developer_instructions.strip()
        return SessionHandle(
            engine_id="claude",
            session_id=cleaned_id,
            cwd=cwd,
            workspace_key=workspace_key,
            model=resolved_model,
            effort=resolved_effort,
            metadata=metadata,
        )

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        return await execute_claude_turn(
            self._state,
            request,
            on_event=on_event,
            emit_turn_completed=True,
            force_auto_compact=None,
        )

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult:
        return await run_claude_goal(self._state, request, on_event=on_event)

    async def steer(self, request: SteerRequest) -> SteerResult:
        return await steer_active_turn(self._state, request)

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool:
        return await interrupt_active_work(
            self._state,
            workspace_key,
            session_id=session_id,
            turn_id=turn_id,
        )

    async def pause_goal(self, session_id: str) -> GoalStateEvent:
        return await pause_claude_goal(self._state, session_id)

    async def clear_goal(self, session_id: str) -> GoalStateEvent:
        return await clear_claude_goal(self._state, session_id)

    async def compact(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
    ) -> CompactResult:
        """Honest ``/compact`` implementation: never spawns a subprocess or fakes a prompt."""
        _ = cwd
        return build_honest_compact_result(self._state, session_id)
