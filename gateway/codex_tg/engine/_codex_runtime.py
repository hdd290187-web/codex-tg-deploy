"""Codex sessions, active runs, usage and goal state."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import tomlkit
from openai_codex import Sandbox

from .._config_normalize import codex_read_only
from ..config_defaults import (
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_ENV_KEY,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PROVIDER_ID,
    DEFAULT_CODEX_PROVIDER_NAME,
)
from ..credentials import execution_mode, workspace_root
from ..pre_instructions import PromptStore
from ..storage.goals import GoalStore
from .protocol import (
    CompactOutcome,
    CompactResult,
    GoalStatus,
    SessionHandle,
    TokenUsage,
)


@dataclass(slots=True)
class CodexEngineConfig:
    """Configuration for :class:`CodexEngine`."""

    default_model: str = DEFAULT_CODEX_MODEL
    default_effort: str = DEFAULT_CODEX_EFFORT
    plan_reasoning_effort: str | None = None
    endpoint_base_url: str | None = None
    endpoint_api_key: str | None = None
    provider_id: str = DEFAULT_CODEX_PROVIDER_ID
    provider_name: str = DEFAULT_CODEX_PROVIDER_NAME
    provider_env_key: str = DEFAULT_CODEX_ENV_KEY
    codex_home: Path | None = None
    default_cwd: str = field(default_factory=lambda: str(workspace_root()))
    delivery_mcp: Mapping[str, Any] | None = None
    prompt_store: PromptStore | None = None
    prompt_enabled: bool = False
    auto_compact_token_limit: int | None = None
    compact_timeout_seconds: float = 120.0
    codex_bin: str | None = None
    extra_config_overrides: tuple[str, ...] = ()
    endpoint_auth: str = "api_key"
    runtime_provider_id: str | None = field(default=None, init=False)

    @property
    def active_provider_id(self) -> str | None:
        if self.endpoint_auth == "login":
            return "openai"
        return (self.runtime_provider_id or self.provider_id) if self.endpoint_api_key else None


def execution_sandbox(config: CodexEngineConfig) -> Sandbox:
    if execution_mode() == "full":
        return Sandbox.full_access
    if config.codex_home is not None:
        path = config.codex_home / "config.toml"
        if path.is_file() and codex_read_only(tomlkit.loads(path.read_text(encoding="utf-8-sig"))):
            return Sandbox.read_only
    return Sandbox.workspace_write


def sdk_model(value: str | None) -> str | None:
    return None if value == DEFAULT_CODEX_MODEL else value


@dataclass(slots=True)
class SessionState:
    """Per-session cached thread handle, latest usage, and active goal pointer."""

    handle: SessionHandle
    thread: Any | None = None
    last_usage: TokenUsage | None = None
    cumulative_usage: TokenUsage | None = None
    goal_id: str | None = None


@dataclass(slots=True)
class ActiveRun:
    """In-flight turn or goal execution bound strictly to one workspace and session."""

    workspace_key: str
    session_id: str
    kind: Literal["turn", "goal"]
    turn_id: str
    handle: Any | None = None
    goal_state: Any | None = None
    goal_id: str | None = None
    current_turn_id: str | None = None
    interrupt_requested: bool = False


class CodexRuntimeState:
    """Composed per-engine state shared between CodexEngine and operational helpers."""

    def __init__(
        self,
        config: CodexEngineConfig,
        *,
        goal_store: GoalStore | None = None,
    ) -> None:
        self.config: CodexEngineConfig = config
        self.goal_store: GoalStore | None = goal_store
        self.runs_lock = asyncio.Lock()
        self.sessions: dict[str, SessionState] = {}
        self.active_runs: dict[str, ActiveRun] = {}
        self.active_goals: dict[str, ActiveRun] = {}
        self.active_sessions: dict[str, ActiveRun] = {}
        self.compact_waiters: dict[str, list[asyncio.Future[CompactResult]]] = {}
        self.inflight_compacts: dict[str, asyncio.Future[CompactResult]] = {}

    def get_session_usage(self, session_id: str) -> TokenUsage | None:
        entry = self.sessions.get(session_id)
        return entry.last_usage if entry is not None else None

    def get_cumulative_usage(self, session_id: str) -> TokenUsage | None:
        entry = self.sessions.get(session_id)
        return entry.cumulative_usage if entry is not None else None

    def clear_session_usage(self, session_id: str) -> None:
        """Invalidate only the live context when compaction has no new sample."""
        entry = self.sessions.get(session_id)
        if entry is not None:
            entry.last_usage = None

    def record_session_usage(
        self,
        session_id: str,
        *,
        last_usage: TokenUsage | None,
        cumulative_usage: TokenUsage | None,
    ) -> None:
        entry = self.sessions.get(session_id)
        if entry is None:
            entry = SessionState(
                handle=SessionHandle(
                    engine_id="codex",
                    session_id=session_id,
                    cwd=self.config.default_cwd,
                    workspace_key="",
                    model=self.config.default_model,
                    effort=self.config.default_effort,
                )
            )
            self.sessions[session_id] = entry
        if last_usage is not None:
            entry.last_usage = last_usage
        if cumulative_usage is not None:
            entry.cumulative_usage = cumulative_usage

    def wake_compact_waiters(self, session_id: str, result: CompactResult) -> None:
        waiters = self.compact_waiters.pop(session_id, None)
        if not waiters:
            return
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(result)

    def fail_compact_waiters_for_session(self, session_id: str, reason: str) -> None:
        waiters = self.compact_waiters.pop(session_id, None)
        if not waiters:
            return
        failed = CompactResult(
            outcome=CompactOutcome.FAILED,
            detail=reason,
            session_id=session_id,
            usage=self.get_session_usage(session_id),
            auto_compact_enabled=True,
        )
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(failed)

    def fail_all_compact_waiters(self, reason: str) -> None:
        for session_id in list(self.compact_waiters):
            self.fail_compact_waiters_for_session(session_id, reason)
        for session_id, inflight in list(self.inflight_compacts.items()):
            if not inflight.done():
                inflight.set_result(
                    CompactResult(
                        outcome=CompactOutcome.FAILED,
                        detail=reason,
                        session_id=session_id,
                        usage=self.get_session_usage(session_id),
                        auto_compact_enabled=True,
                    )
                )
        self.inflight_compacts.clear()

    async def resolve_goal_id(
        self, session_id: str, explicit_goal_id: str | None = None
    ) -> str | None:
        if explicit_goal_id:
            return explicit_goal_id
        active_goal = self.active_goals.get(session_id)
        if active_goal is not None and active_goal.goal_id:
            return active_goal.goal_id
        entry = self.sessions.get(session_id)
        if entry is not None and entry.goal_id:
            return entry.goal_id
        if self.goal_store is not None:
            record = await self.goal_store.aget_active_goal_for_session(
                session_id, include_paused=True
            )
            if record is not None:
                return record.goal_id
        return None

    async def sync_goal_update(
        self,
        *,
        session_id: str,
        goal_id: str | None,
        status: GoalStatus,
        tokens_used: int | None = None,
        token_budget: int | None = None,
        time_used_seconds: int | None = None,
        turns_completed: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
    ) -> str | None:
        resolved_goal_id = await self.resolve_goal_id(session_id, goal_id)
        if self.goal_store is not None and resolved_goal_id is not None:
            await self.goal_store.aupdate_progress(
                resolved_goal_id,
                status=status,
                tokens_used=tokens_used,
                token_budget=token_budget,
                turns_completed=turns_completed,
                time_used_seconds=time_used_seconds,
                last_turn_id=last_turn_id,
                detail=detail,
            )
        return resolved_goal_id

    async def sync_goal_clear(
        self,
        *,
        session_id: str,
        goal_id: str | None = None,
        detail: str | None = None,
    ) -> str | None:
        resolved_goal_id = await self.resolve_goal_id(session_id, goal_id)
        if self.goal_store is not None:
            await self.goal_store.aclear_goal(session_id, detail=detail)
        entry = self.sessions.get(session_id)
        if entry is not None:
            entry.goal_id = None
        return resolved_goal_id
