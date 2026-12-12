"""Unified AgentEngine protocol contract and streaming event types.

This module freezes the engine-agnostic contract shared by:
- Phase 2 engine implementations (Codex 0.174.0 and Claude Code 2.1.332) and
  the EngineRegistry;
- Phase 3 commander orchestration (WorkspaceManager, TaskScheduler,
  ProgressBoard, Steer routing, Topics concurrency, /goal, /compact, /stop).

Zero runtime or I/O dependencies are imported here to prevent circular imports.
"""
from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Protocol, runtime_checkable

EngineId = Literal["codex", "claude"]


def _utc_now() -> float:
    return time.time()


class _StrEnum(str, Enum):
    """Python 3.10+ compatible string enum matching stdlib StrEnum formatting."""

    def __str__(self) -> str:
        return str(self.value)


class PlanStepStatus(_StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class SubAgentStatus(_StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    SHUTDOWN = "shutdown"


class ToolActivityKind(_StrEnum):
    COMMAND = "command"
    FILE_EDIT = "file_edit"
    FILE_READ = "file_read"
    MCP = "mcp"
    WEB_SEARCH = "web_search"
    SUBAGENT = "subagent"
    OTHER = "other"


class ToolActivityStatus(_StrEnum):
    STARTED = "started"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class GoalStatus(_StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    USAGE_LIMITED = "usage_limited"
    BUDGET_LIMITED = "budget_limited"
    COMPLETED = "completed"
    CLEARED = "cleared"
    FAILED = "failed"


class SteerOutcome(_StrEnum):
    INJECTED = "injected"
    QUEUED = "queued"
    UNSUPPORTED = "unsupported"
    NO_ACTIVE_TURN = "no_active_turn"
    FAILED = "failed"


class CompactOutcome(_StrEnum):
    COMPACTED = "compacted"
    AUTO_MANAGED = "auto_managed"
    NOOP = "noop"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


class TurnStatus(_StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class ErrorSeverity(_StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class EngineCapabilities:
    """Static capability descriptor advertised by an AgentEngine implementation."""

    engine_id: EngineId
    display_name: str
    baseline_version: str
    supports_native_goal: bool
    supports_live_steer: bool
    supports_native_compact: bool
    supports_auto_compact: bool
    supports_subagent_tracking: bool
    supports_plan_steps: bool
    supports_websockets: bool
    supports_mcp: bool
    supported_efforts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EngineHealth:
    """Health-check report returned by :meth:`AgentEngine.health_check`."""

    healthy: bool
    detail: str
    version: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionHandle:
    """Immutable reference to an engine session bound to a workspace and cwd."""

    engine_id: EngineId
    session_id: str
    cwd: str
    workspace_key: str
    model: str | None = None
    effort: str | None = None
    created_at: float = field(default_factory=_utc_now)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    """File attachment reference delivered from Inbox / Batch into a turn."""

    path: str
    filename: str
    mime_type: str | None = None
    size_bytes: int | None = None
    caption: str | None = None


@dataclass(frozen=True, slots=True)
class GoalSpec:
    """Configuration for a long-running ``/goal`` execution."""

    objective: str
    max_turns: int | None = None
    token_budget: int | None = None
    max_budget_usd: float | None = None
    max_runtime_seconds: int | None = None
    auto_compact: bool = True
    goal_id: str | None = None


@dataclass(frozen=True, slots=True)
class PlanStep:
    """Single item in a structured execution plan or checklist."""

    step: str
    status: PlanStepStatus
    step_id: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Normalized token and cost accounting across Codex and Claude engines.

    Codex provides an authoritative ``total_tokens`` where ``input_tokens``
    already includes ``cached_input_tokens`` and ``output_tokens`` includes
    ``reasoning_output_tokens``.  Claude ``stream-json`` omits ``total_tokens``
    and reports ``input_tokens``, ``cache_read_input_tokens`` (mapped to
    ``cached_input_tokens``), ``cache_creation_input_tokens``, and
    ``output_tokens`` separately.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int | None = None
    context_window: int | None = None
    total_cost_usd: float | None = None

    @property
    def effective_total_tokens(self) -> int:
        if self.total_tokens is not None:
            return max(0, self.total_tokens)
        return max(
            0,
            self.input_tokens
            + self.cached_input_tokens
            + self.cache_creation_input_tokens
            + self.output_tokens,
        )

    @property
    def context_utilization_ratio(self) -> float | None:
        if self.context_window is None or self.context_window <= 0:
            return None
        return self.effective_total_tokens / self.context_window


@dataclass(frozen=True, slots=True)
class TurnRequest:
    """Input payload for :meth:`AgentEngine.run_turn` and :meth:`AgentEngine.run_goal`."""

    session: SessionHandle
    prompt: str
    workspace_key: str
    model: str | None = None
    effort: str | None = None
    attachments: tuple[AttachmentRef, ...] = ()
    goal: GoalSpec | None = None
    developer_instructions: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TurnResult:
    """Final outcome, with live context separate from cumulative billing usage."""

    engine_id: EngineId
    session_id: str
    turn_id: str
    status: TurnStatus
    final_text: str
    usage: TokenUsage | None = None
    goal_status: GoalStatus | None = None
    error: str | None = None
    started_at: float | None = None
    completed_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    context_usage: TokenUsage | None = None


@dataclass(frozen=True, slots=True)
class SteerRequest:
    """Mid-turn steering payload issued via ``/steer`` or replying to a progress card."""

    workspace_key: str
    session_id: str
    instruction: str
    turn_id: str | None = None
    attachments: tuple[AttachmentRef, ...] = ()


@dataclass(frozen=True, slots=True)
class SteerResult:
    """Structured result of a steering attempt."""

    outcome: SteerOutcome
    detail: str
    session_id: str | None = None
    turn_id: str | None = None
    can_queue: bool = True
    can_interrupt_and_rerun: bool = True


@dataclass(frozen=True, slots=True)
class CompactResult:
    """Structured result of a ``/compact`` request."""

    outcome: CompactOutcome
    detail: str
    session_id: str
    usage: TokenUsage | None = None
    auto_compact_enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class TextDeltaEvent:
    """Incremental assistant text, reasoning summary, or forwarded subagent text."""

    session_id: str
    delta: str
    turn_id: str | None = None
    is_thinking: bool = False
    parent_tool_use_id: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["text_delta"] = "text_delta"


@dataclass(frozen=True, slots=True)
class PlanStepEvent:
    """Structured plan / checklist update (Codex TurnPlanUpdated or Claude TodoWrite)."""

    session_id: str
    steps: tuple[PlanStep, ...] = ()
    turn_id: str | None = None
    explanation: str | None = None
    delta: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["plan_step"] = "plan_step"


@dataclass(frozen=True, slots=True)
class SubAgentEvent:
    """Sub-agent lifecycle and activity event (Codex Collab/SubAgent or Claude Agent)."""

    session_id: str
    agent_id: str
    status: SubAgentStatus
    turn_id: str | None = None
    label: str | None = None
    action: str | None = None
    model: str | None = None
    effort: str | None = None
    prompt_summary: str | None = None
    text_delta: str | None = None
    parent_tool_use_id: str | None = None
    error: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["sub_agent"] = "sub_agent"


@dataclass(frozen=True, slots=True)
class ToolActivityEvent:
    """Concrete tool, shell command, file edit, web search, or MCP call update."""

    session_id: str
    activity_id: str
    kind: ToolActivityKind
    name: str
    status: ToolActivityStatus
    turn_id: str | None = None
    summary: str | None = None
    command: str | None = None
    file_paths: tuple[str, ...] = ()
    exit_code: int | None = None
    parent_tool_use_id: str | None = None
    detail: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["tool_activity"] = "tool_activity"


@dataclass(frozen=True, slots=True)
class UsageEvent:
    """Token usage update emitted during or at the end of a turn."""

    session_id: str
    usage: TokenUsage
    turn_id: str | None = None
    is_cumulative: bool = False
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["usage"] = "usage"


@dataclass(frozen=True, slots=True)
class GoalStateEvent:
    """State transition for a ``/goal`` execution."""

    session_id: str
    status: GoalStatus
    turn_id: str | None = None
    objective: str | None = None
    goal_id: str | None = None
    tokens_used: int | None = None
    token_budget: int | None = None
    time_used_seconds: int | None = None
    turns_completed: int | None = None
    max_turns: int | None = None
    detail: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["goal_state"] = "goal_state"


@dataclass(frozen=True, slots=True)
class CompactEvent:
    """Notification emitted when context compaction occurs or reports status."""

    session_id: str
    outcome: CompactOutcome
    turn_id: str | None = None
    detail: str | None = None
    usage: TokenUsage | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["compact"] = "compact"


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    """Recoverable or fatal engine error notification."""

    session_id: str
    message: str
    turn_id: str | None = None
    severity: ErrorSeverity = ErrorSeverity.ERROR
    code: str | None = None
    recoverable: bool = True
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["error"] = "error"


@dataclass(frozen=True, slots=True)
class TurnCompletedEvent:
    """Terminal event emitted when a turn completes, fails, or is interrupted."""

    session_id: str
    result: TurnResult
    turn_id: str | None = None
    timestamp: float = field(default_factory=_utc_now)
    event_type: Literal["turn_completed"] = "turn_completed"


AgentEvent = (
    TextDeltaEvent
    | PlanStepEvent
    | SubAgentEvent
    | ToolActivityEvent
    | UsageEvent
    | GoalStateEvent
    | CompactEvent
    | ErrorEvent
    | TurnCompletedEvent
)

EventCallback = Callable[[AgentEvent], Awaitable[None] | None]


async def dispatch_event(callback: EventCallback | None, event: AgentEvent) -> None:
    """Invoke a synchronous or asynchronous event callback safely."""
    if callback is None:
        return
    maybe_awaitable = callback(event)
    if inspect.isawaitable(maybe_awaitable):
        await maybe_awaitable


@runtime_checkable
class AgentEngine(Protocol):
    """Unified asynchronous protocol implemented by Codex and Claude engines."""

    @property
    def engine_id(self) -> EngineId: ...

    @property
    def capabilities(self) -> EngineCapabilities: ...

    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def health_check(self) -> EngineHealth: ...

    async def create_session(
        self,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle: ...

    async def resume_session(
        self,
        session_id: str,
        *,
        cwd: str,
        workspace_key: str,
        model: str | None = None,
        effort: str | None = None,
        developer_instructions: str | None = None,
    ) -> SessionHandle: ...

    async def run_turn(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult: ...

    async def run_goal(
        self,
        request: TurnRequest,
        *,
        on_event: EventCallback | None = None,
    ) -> TurnResult: ...

    async def steer(self, request: SteerRequest) -> SteerResult: ...

    async def interrupt(
        self,
        workspace_key: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> bool: ...

    async def pause_goal(self, session_id: str) -> GoalStateEvent: ...

    async def clear_goal(self, session_id: str) -> GoalStateEvent: ...

    async def compact(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
    ) -> CompactResult: ...
