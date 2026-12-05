"""Codex 0.174.0 thread item & status mapping helpers composed by :mod:`codex_events`."""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field

from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    CollabAgentStatus,
    CollabAgentToolCallStatus,
    CollabAgentToolCallThreadItem,
    CommandExecutionStatus,
    CommandExecutionThreadItem,
    ContextCompactionThreadItem,
    DynamicToolCallStatus,
    DynamicToolCallThreadItem,
    FileChangeThreadItem,
    McpToolCallStatus,
    McpToolCallThreadItem,
    MessagePhase,
    PatchApplyStatus,
    ReasoningThreadItem,
    SubAgentActivityKind,
    SubAgentActivityThreadItem,
    ThreadGoalStatus,
    TurnPlanStepStatus,
    WebSearchThreadItem,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)

from .protocol import (
    AgentEvent,
    CompactEvent,
    CompactOutcome,
    GoalStatus,
    PlanStepStatus,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnStatus,
)


@dataclass(frozen=True, slots=True)
class GoalUpdateInfo:
    """Normalized ``ThreadGoalUpdatedNotification`` payload for store sync."""

    session_id: str
    status: GoalStatus
    objective: str
    tokens_used: int
    token_budget: int | None
    time_used_seconds: int
    turn_id: str | None


@dataclass(slots=True)
class MappedNotification:
    """Pure result produced by mapping one Codex SDK :class:`Notification`."""

    events: list[AgentEvent] = field(default_factory=list)
    final_text: str | None = None
    assistant_delta: str | None = None
    usage: TokenUsage | None = None
    cumulative_usage: TokenUsage | None = None
    usage_session_id: str | None = None
    compacted_session_id: str | None = None
    goal_update: GoalUpdateInfo | None = None
    goal_cleared_session_id: str | None = None


def map_plan_step_status(status: TurnPlanStepStatus) -> PlanStepStatus:
    if status == TurnPlanStepStatus.pending:
        return PlanStepStatus.PENDING
    if status == TurnPlanStepStatus.in_progress:
        return PlanStepStatus.IN_PROGRESS
    return PlanStepStatus.COMPLETED


def map_command_status(
    status: CommandExecutionStatus, *, is_completed: bool
) -> ToolActivityStatus:
    if status == CommandExecutionStatus.completed:
        return ToolActivityStatus.COMPLETED
    if status == CommandExecutionStatus.failed:
        return ToolActivityStatus.FAILED
    if status == CommandExecutionStatus.declined:
        return ToolActivityStatus.INTERRUPTED
    return ToolActivityStatus.IN_PROGRESS if is_completed else ToolActivityStatus.STARTED


def map_patch_status(
    status: PatchApplyStatus, *, is_completed: bool
) -> ToolActivityStatus:
    if status == PatchApplyStatus.completed:
        return ToolActivityStatus.COMPLETED
    if status == PatchApplyStatus.failed:
        return ToolActivityStatus.FAILED
    if status == PatchApplyStatus.declined:
        return ToolActivityStatus.INTERRUPTED
    return ToolActivityStatus.IN_PROGRESS if is_completed else ToolActivityStatus.STARTED


def map_mcp_status(
    status: McpToolCallStatus, *, is_completed: bool
) -> ToolActivityStatus:
    if status == McpToolCallStatus.completed:
        return ToolActivityStatus.COMPLETED
    if status == McpToolCallStatus.failed:
        return ToolActivityStatus.FAILED
    return ToolActivityStatus.IN_PROGRESS if is_completed else ToolActivityStatus.STARTED


def map_dynamic_tool_status(
    status: DynamicToolCallStatus,
    *,
    success: bool | None,
    is_completed: bool,
) -> ToolActivityStatus:
    if status == DynamicToolCallStatus.failed:
        return ToolActivityStatus.FAILED
    if status == DynamicToolCallStatus.completed:
        return (
            ToolActivityStatus.FAILED
            if success is False
            else ToolActivityStatus.COMPLETED
        )
    return ToolActivityStatus.IN_PROGRESS if is_completed else ToolActivityStatus.STARTED


def map_collab_agent_status(status: CollabAgentStatus) -> SubAgentStatus:
    if status == CollabAgentStatus.pending_init:
        return SubAgentStatus.PENDING
    if status == CollabAgentStatus.running:
        return SubAgentStatus.RUNNING
    if status == CollabAgentStatus.completed:
        return SubAgentStatus.COMPLETED
    if status in (CollabAgentStatus.errored, CollabAgentStatus.not_found):
        return SubAgentStatus.FAILED
    if status == CollabAgentStatus.interrupted:
        return SubAgentStatus.INTERRUPTED
    return SubAgentStatus.SHUTDOWN


def map_collab_tool_status(status: CollabAgentToolCallStatus) -> SubAgentStatus:
    if status == CollabAgentToolCallStatus.in_progress:
        return SubAgentStatus.RUNNING
    if status == CollabAgentToolCallStatus.completed:
        return SubAgentStatus.COMPLETED
    if status == CollabAgentToolCallStatus.failed:
        return SubAgentStatus.FAILED
    return SubAgentStatus.INTERRUPTED


def map_subagent_activity_kind(kind: SubAgentActivityKind) -> SubAgentStatus:
    if kind in (SubAgentActivityKind.started, SubAgentActivityKind.interacted):
        return SubAgentStatus.RUNNING
    if kind == SubAgentActivityKind.interrupted:
        return SubAgentStatus.INTERRUPTED
    return SubAgentStatus.COMPLETED


def map_goal_status(status: ThreadGoalStatus) -> GoalStatus:
    if status == ThreadGoalStatus.active:
        return GoalStatus.ACTIVE
    if status == ThreadGoalStatus.paused:
        return GoalStatus.PAUSED
    if status == ThreadGoalStatus.blocked:
        return GoalStatus.BLOCKED
    if status == ThreadGoalStatus.usage_limited:
        return GoalStatus.USAGE_LIMITED
    if status == ThreadGoalStatus.budget_limited:
        return GoalStatus.BUDGET_LIMITED
    return GoalStatus.COMPLETED


def map_turn_status(status: SdkTurnStatus) -> TurnStatus:
    if status == SdkTurnStatus.completed:
        return TurnStatus.COMPLETED
    if status == SdkTurnStatus.interrupted:
        return TurnStatus.INTERRUPTED
    if status == SdkTurnStatus.failed:
        return TurnStatus.FAILED
    return TurnStatus.IN_PROGRESS


def format_mcp_detail(item: McpToolCallThreadItem) -> str | None:
    if item.error is not None:
        return item.error.message
    if item.result is None:
        return None
    if item.result.structured_content is not None:
        try:
            rendered = json.dumps(item.result.structured_content, ensure_ascii=False)
        except TypeError:
            rendered = str(item.result.structured_content)
        return rendered[:500]
    if item.result.content:
        return str(item.result.content[0])[:500]
    return None


def _map_collab_item(
    item: CollabAgentToolCallThreadItem,
    *,
    session_id: str,
    turn_id: str | None,
) -> list[AgentEvent]:
    effort_str = (
        item.reasoning_effort.value if item.reasoning_effort is not None else None
    )
    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    for agent_id in item.receiver_thread_ids:
        if agent_id not in seen_ids:
            seen_ids.add(agent_id)
            ordered_ids.append(agent_id)
    for agent_id in item.agents_states:
        if agent_id not in seen_ids:
            seen_ids.add(agent_id)
            ordered_ids.append(agent_id)

    if not ordered_ids:
        return [
            SubAgentEvent(
                session_id=session_id,
                agent_id=item.id,
                status=map_collab_tool_status(item.status),
                turn_id=turn_id,
                action=item.tool.value,
                model=item.model,
                effort=effort_str,
                prompt_summary=item.prompt,
                parent_tool_use_id=item.id,
            )
        ]

    events: list[AgentEvent] = []
    for agent_id in ordered_ids:
        agent_state = item.agents_states.get(agent_id)
        if agent_state is not None:
            sub_status = map_collab_agent_status(agent_state.status)
            message = agent_state.message
        else:
            sub_status = map_collab_tool_status(item.status)
            message = None
        events.append(
            SubAgentEvent(
                session_id=session_id,
                agent_id=agent_id,
                status=sub_status,
                turn_id=turn_id,
                action=item.tool.value,
                model=item.model,
                effort=effort_str,
                prompt_summary=item.prompt,
                text_delta=message,
                parent_tool_use_id=item.id,
                error=message if sub_status == SubAgentStatus.FAILED else None,
            )
        )
    return events


def _map_reasoning_item(
    item: ReasoningThreadItem,
    *,
    session_id: str,
    turn_id: str | None,
    is_completed: bool,
) -> list[AgentEvent]:
    raw_summary: Sequence[object] = item.summary or ()
    parts = [s.strip() for s in raw_summary if isinstance(s, str) and s.strip()]
    summary_text = "\n".join(parts)
    if not is_completed or summary_text:
        return [
            TextDeltaEvent(
                session_id=session_id,
                delta=summary_text,
                turn_id=turn_id,
                is_thinking=True,
            )
        ]
    return []


def _map_thread_item(
    item: object,
    *,
    session_id: str,
    turn_id: str | None,
    is_completed: bool,
    latest_usage: TokenUsage | None,
) -> MappedNotification:
    mapped = MappedNotification()

    if isinstance(item, ReasoningThreadItem):
        mapped.events.extend(
            _map_reasoning_item(
                item,
                session_id=session_id,
                turn_id=turn_id,
                is_completed=is_completed,
            )
        )
        return mapped

    if isinstance(item, CommandExecutionThreadItem):
        status = map_command_status(item.status, is_completed=is_completed)
        summary = (
            f"{item.command} (exit={item.exit_code})"
            if is_completed and item.exit_code is not None
            else item.command
        )
        mapped.events.append(
            ToolActivityEvent(
                session_id=session_id,
                activity_id=item.id,
                kind=ToolActivityKind.COMMAND,
                name="command_execution",
                status=status,
                turn_id=turn_id,
                summary=summary,
                command=item.command,
                exit_code=item.exit_code,
                detail=item.aggregated_output,
            )
        )
        return mapped

    if isinstance(item, FileChangeThreadItem):
        status = map_patch_status(item.status, is_completed=is_completed)
        paths = tuple(change.path for change in item.changes)
        mapped.events.append(
            ToolActivityEvent(
                session_id=session_id,
                activity_id=item.id,
                kind=ToolActivityKind.FILE_EDIT,
                name="file_change",
                status=status,
                turn_id=turn_id,
                summary=f"{len(paths)} file(s)" if paths else "file_change",
                file_paths=paths,
            )
        )
        return mapped

    if isinstance(item, McpToolCallThreadItem):
        status = map_mcp_status(item.status, is_completed=is_completed)
        name = f"{item.server}/{item.tool}"
        detail = format_mcp_detail(item)
        mapped.events.append(
            ToolActivityEvent(
                session_id=session_id,
                activity_id=item.id,
                kind=ToolActivityKind.MCP,
                name=name,
                status=status,
                turn_id=turn_id,
                summary=detail if item.error is not None else name,
                detail=detail,
            )
        )
        return mapped

    if isinstance(item, WebSearchThreadItem):
        status = (
            ToolActivityStatus.COMPLETED if is_completed else ToolActivityStatus.STARTED
        )
        mapped.events.append(
            ToolActivityEvent(
                session_id=session_id,
                activity_id=item.id,
                kind=ToolActivityKind.WEB_SEARCH,
                name="web_search",
                status=status,
                turn_id=turn_id,
                summary=item.query,
            )
        )
        return mapped

    if isinstance(item, DynamicToolCallThreadItem):
        status = map_dynamic_tool_status(
            item.status, success=item.success, is_completed=is_completed
        )
        mapped.events.append(
            ToolActivityEvent(
                session_id=session_id,
                activity_id=item.id,
                kind=ToolActivityKind.OTHER,
                name=item.tool,
                status=status,
                turn_id=turn_id,
            )
        )
        return mapped

    if isinstance(item, CollabAgentToolCallThreadItem):
        mapped.events.extend(
            _map_collab_item(item, session_id=session_id, turn_id=turn_id)
        )
        return mapped

    if isinstance(item, SubAgentActivityThreadItem):
        effort_str = (
            item.reasoning_effort.value if item.reasoning_effort is not None else None
        )
        mapped.events.append(
            SubAgentEvent(
                session_id=session_id,
                agent_id=item.agent_thread_id,
                status=map_subagent_activity_kind(item.kind),
                turn_id=turn_id,
                label=item.agent_path,
                action=item.kind.value,
                model=item.model,
                effort=effort_str,
                parent_tool_use_id=item.id,
            )
        )
        return mapped

    if isinstance(item, AgentMessageThreadItem):
        if is_completed and item.phase in (MessagePhase.final_answer, None):
            mapped.final_text = item.text
        return mapped

    if isinstance(item, ContextCompactionThreadItem) and is_completed:
        mapped.compacted_session_id = session_id
        mapped.events.append(
            CompactEvent(
                session_id=session_id,
                outcome=CompactOutcome.COMPACTED,
                turn_id=turn_id,
                detail="Context compacted",
                usage=latest_usage,
            )
        )
        return mapped

    return mapped


__all__ = [
    "GoalUpdateInfo",
    "MappedNotification",
    "_map_collab_item",
    "_map_reasoning_item",
    "_map_thread_item",
    "format_mcp_detail",
    "map_collab_agent_status",
    "map_collab_tool_status",
    "map_command_status",
    "map_dynamic_tool_status",
    "map_goal_status",
    "map_mcp_status",
    "map_patch_status",
    "map_plan_step_status",
    "map_subagent_activity_kind",
    "map_turn_status",
]
