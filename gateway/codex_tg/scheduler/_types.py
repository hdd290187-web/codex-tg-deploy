"""Structured scheduling dataclasses shared by :class:`TaskScheduler` and its runner."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Literal

from ..engine.protocol import (
    AttachmentRef,
    CompactResult,
    EngineId,
    GoalSpec,
    SteerOutcome,
)
from ..ui.progress_board import ProgressBoard


@dataclass(slots=True)
class RunningTask:
    """In-flight task execution state tracked per workspace."""

    task_id: int
    workspace_key: str
    chat_id: int
    topic_id: int | None
    engine_id: EngineId
    session_id: str
    cwd: str
    kind: str
    prompt: str
    model: str | None
    effort: str | None
    attachments: tuple[AttachmentRef, ...]
    board: ProgressBoard
    started_at: float
    goal_spec: GoalSpec | None = None
    turn_id: str | None = None
    stop_requested: bool = False
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class SteerFallbackEntry:
    """Short-lived pending steer instruction offered for queue or interrupt-and-rerun."""

    token: str
    workspace_key: str
    chat_id: int
    topic_id: int | None
    user_id: int
    instruction: str
    attachments: tuple[AttachmentRef, ...]
    created_at: float
    expires_at: float
    task_id: int
    cwd: str
    engine_id: str


@dataclass(frozen=True, slots=True)
class SteerDispatchResult:
    """Result returned by :meth:`TaskScheduler.steer`."""

    outcome: SteerOutcome
    detail: str
    workspace_key: str
    session_id: str | None = None
    turn_id: str | None = None
    fallback_token: str | None = None
    can_queue: bool = False
    can_interrupt_and_rerun: bool = False


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """Structured enqueue confirmation for tasks and goals."""

    task_id: int
    queue_position: int
    thread_task_number: int
    workspace_key: str
    queued_behind_active: bool


@dataclass(frozen=True, slots=True)
class CompactDispatchResult:
    """Result returned by :meth:`TaskScheduler.request_compact`."""

    deferred: bool
    result: CompactResult | None
    detail: str


@dataclass(frozen=True, slots=True)
class FallbackApplyResult:
    """Result returned by :meth:`TaskScheduler.apply_steer_fallback`."""

    applied: bool
    action: Literal["queue", "rerun"]
    detail: str
    task_id: int | None = None
    queue_position: int | None = None


__all__ = [
    "CompactDispatchResult",
    "FallbackApplyResult",
    "RunningTask",
    "SteerDispatchResult",
    "SteerFallbackEntry",
    "SubmitResult",
]
