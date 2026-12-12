"""Claude session state, goal controls and subprocess protocols."""
from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from ..config_defaults import (
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
)
from ..storage.goals import GoalStore
from .protocol import (
    GoalStateEvent,
    GoalStatus,
    TokenUsage,
)

GOAL_COMPLETE_MARKER: Final[str] = "[GOAL_COMPLETE]"
GOAL_BLOCKED_MARKER: Final[str] = "[GOAL_BLOCKED]"


_STREAM_BUFFER_LIMIT: Final[int] = 16 * 1024 * 1024
_DEFAULT_CLAUDE_BIN: Final[str] = "/opt/codex-tg/claude/current"


class UnsetType:
    """Sentinel type distinguishing omitted arguments from explicit ``None``."""


UNSET: Final[UnsetType] = UnsetType()


class StdinStreamProtocol(Protocol):
    """Minimal async writable stdin stream interface (matches asyncio.StreamWriter)."""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...

    def close(self) -> None: ...

    def is_closing(self) -> bool: ...


class StdoutStreamProtocol(Protocol):
    """Minimal async readable stream interface (matches asyncio.StreamReader)."""

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    async def read(self, n: int = -1) -> bytes: ...


class SubprocessProtocol(Protocol):
    """Minimal subprocess protocol matching :class:`asyncio.subprocess.Process`."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> StdinStreamProtocol | None: ...

    @property
    def stdout(self) -> StdoutStreamProtocol | None: ...

    @property
    def stderr(self) -> StdoutStreamProtocol | None: ...

    async def wait(self) -> int: ...

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


ProcessFactory = Callable[..., Awaitable[SubprocessProtocol]]


@dataclass(slots=True)
class ClaudeEngineConfig:
    """Runtime configuration for :class:`ClaudeEngine` (Claude Code 2.1.332+)."""

    command: str | None = None
    data_dir: Path = Path("/opt/codex-tg/data/claude")
    default_model: str = DEFAULT_CLAUDE_MODEL
    default_effort: str = DEFAULT_CLAUDE_EFFORT
    endpoint_base_url: str | None = None
    endpoint_api_key: str | None = None
    endpoint_auth: str = "api_key"
    auto_compact: bool = True
    auto_compact_threshold: str | int | None = "auto"
    forward_subagent_text: bool = True
    delivery_mcp: Mapping[str, Any] | None = None
    default_goal_max_turns: int = 20
    allow_live_steer: bool = True
    stream_buffer_limit: int = _STREAM_BUFFER_LIMIT
    version_timeout_seconds: float = 10.0

    def resolve_command(self) -> str:
        """Resolve the Claude Code CLI executable path."""
        if self.command:
            return self.command
        env_bin = os.getenv("CODEX_TG_CLAUDE_BIN")
        if env_bin:
            return env_bin
        default_path = Path(_DEFAULT_CLAUDE_BIN)
        if default_path.exists():
            return str(default_path)
        return shutil.which("claude") or str(default_path)


@dataclass(slots=True)
class ActiveTurn:
    """Live per-session subprocess and stdin coordination handle."""

    workspace_key: str
    session_id: str
    turn_id: str
    process: SubprocessProtocol | None = None
    allow_live_steer: bool = True
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stdin_closed: bool = False
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    completed: bool = False

    def is_interrupted(self) -> bool:
        return self.interrupt_event.is_set()

    def request_interrupt(self) -> None:
        self.interrupt_event.set()


@dataclass(slots=True)
class GoalContext:
    """Mutable runtime state for an in-flight or recently paused ``/goal``."""

    goal_id: str
    workspace_key: str
    session_id: str
    objective: str
    max_turns: int
    token_budget: int | None
    max_budget_usd: float | None
    max_runtime_seconds: int | None
    status: GoalStatus = GoalStatus.ACTIVE
    turns_completed: int = 0
    tokens_used: int = 0
    cost_usd: float = 0.0
    time_used_seconds: int = 0
    last_turn_id: str | None = None
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)
    clear_event: asyncio.Event = field(default_factory=asyncio.Event)

    def is_pause_requested(self) -> bool:
        return self.pause_event.is_set()

    def is_clear_requested(self) -> bool:
        return self.clear_event.is_set()

    def request_pause(self) -> None:
        self.pause_event.set()

    def request_clear(self) -> None:
        self.clear_event.set()


@dataclass(slots=True)
class ClaudeRuntimeState:
    """Composed runtime state owned by :class:`ClaudeEngine`."""

    config: ClaudeEngineConfig
    goal_store: GoalStore | None
    process_factory: ProcessFactory
    custom_process_factory: bool
    ready: bool = False
    version: str | None = None
    active_turns: dict[str, ActiveTurn] = field(default_factory=dict)
    active_goals: dict[str, GoalContext] = field(default_factory=dict)
    session_goals: dict[str, GoalContext] = field(default_factory=dict)
    known_sessions: set[str] = field(default_factory=set)
    session_usage: dict[str, TokenUsage] = field(default_factory=dict)
    session_context_windows: dict[str, int] = field(default_factory=dict)
    session_history_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = field(
        default_factory=dict
    )


def build_goal_event(
    goal_ctx: GoalContext,
    *,
    status: GoalStatus,
    detail: str | None,
) -> GoalStateEvent:
    return GoalStateEvent(
        session_id=goal_ctx.session_id,
        status=status,
        turn_id=goal_ctx.last_turn_id,
        objective=goal_ctx.objective,
        goal_id=goal_ctx.goal_id,
        tokens_used=goal_ctx.tokens_used,
        token_budget=goal_ctx.token_budget,
        time_used_seconds=goal_ctx.time_used_seconds,
        turns_completed=goal_ctx.turns_completed,
        max_turns=goal_ctx.max_turns,
        detail=detail,
    )
