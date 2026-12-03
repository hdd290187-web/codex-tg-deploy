"""Unified AgentEngine package public contract and engine implementation exports."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .protocol import (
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
from .registry import EngineRegistry

if TYPE_CHECKING:
    from .claude import ClaudeEngine, ClaudeEngineConfig
    from .codex import CodexEngine, CodexEngineConfig

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ClaudeEngine": (".claude", "ClaudeEngine"),
    "ClaudeEngineConfig": (".claude", "ClaudeEngineConfig"),
    "CodexEngine": (".codex", "CodexEngine"),
    "CodexEngineConfig": (".codex", "CodexEngineConfig"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    from importlib import import_module

    module = import_module(module_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


__all__ = [
    "AgentEngine",
    "AgentEvent",
    "AttachmentRef",
    "ClaudeEngine",
    "ClaudeEngineConfig",
    "CodexEngine",
    "CodexEngineConfig",
    "CompactEvent",
    "CompactOutcome",
    "CompactResult",
    "EngineCapabilities",
    "EngineHealth",
    "EngineId",
    "EngineRegistry",
    "ErrorEvent",
    "ErrorSeverity",
    "EventCallback",
    "GoalSpec",
    "GoalStateEvent",
    "GoalStatus",
    "PlanStep",
    "PlanStepEvent",
    "PlanStepStatus",
    "SessionHandle",
    "SteerOutcome",
    "SteerRequest",
    "SteerResult",
    "SubAgentEvent",
    "SubAgentStatus",
    "TextDeltaEvent",
    "TokenUsage",
    "ToolActivityEvent",
    "ToolActivityKind",
    "ToolActivityStatus",
    "TurnCompletedEvent",
    "TurnRequest",
    "TurnResult",
    "TurnStatus",
    "UsageEvent",
    "dispatch_event",
]
