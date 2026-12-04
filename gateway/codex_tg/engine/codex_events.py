"""Pure Codex 0.173.0 notification/item/usage mapping helpers for CodexEngine."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openai_codex import (
    InputItem,
    LocalImageInput,
    MethodNotFoundError,
    TextInput,
)
from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    AgentMessageThreadItem,
    CollabAgentStatus,
    CollabAgentToolCallStatus,
    CollabAgentToolCallThreadItem,
    CommandExecutionStatus,
    CommandExecutionThreadItem,
    ContextCompactedNotification,
    ContextCompactionThreadItem,
    DynamicToolCallStatus,
    DynamicToolCallThreadItem,
    ErrorNotification,
    FileChangeThreadItem,
    ItemCompletedNotification,
    ItemStartedNotification,
    McpToolCallStatus,
    McpToolCallThreadItem,
    MessagePhase,
    PatchApplyStatus,
    PlanDeltaNotification,
    ReasoningEffort,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    SubAgentActivityKind,
    SubAgentActivityThreadItem,
    ThreadGoalClearedNotification,
    ThreadGoalStatus,
    ThreadGoalUpdatedNotification,
    ThreadTokenUsageUpdatedNotification,
    TokenUsageBreakdown,
    TurnPlanStepStatus,
    TurnPlanUpdatedNotification,
    WebSearchThreadItem,
)
from openai_codex.generated.v2_all import (
    TurnStatus as SdkTurnStatus,
)
from openai_codex.models import Notification

from .protocol import (
    AgentEvent,
    AttachmentRef,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SteerOutcome,
    SteerResult,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnStatus,
    UsageEvent,
)

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
)

TERMINAL_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {
        GoalStatus.PAUSED,
        GoalStatus.BLOCKED,
        GoalStatus.USAGE_LIMITED,
        GoalStatus.BUDGET_LIMITED,
        GoalStatus.COMPLETED,
        GoalStatus.CLEARED,
        GoalStatus.FAILED,
    }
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


def unwrap_thread_item(item: object) -> object:
    """Unwrap Pydantic RootModel ``ThreadItem`` if ``.root`` is present."""
    root = getattr(item, "root", None)
    return root if root is not None else item


def is_image_attachment(attachment: AttachmentRef) -> bool:
    """Return ``True`` if ``attachment`` should be passed as a ``LocalImageInput``."""
    if attachment.mime_type and attachment.mime_type.lower().startswith("image/"):
        return True
    suffix = Path(attachment.filename or attachment.path).suffix.lower()
    return suffix in IMAGE_EXTENSIONS


def build_turn_inputs(
    prompt: str, attachments: tuple[AttachmentRef, ...] = ()
) -> list[InputItem]:
    """Convert prompt text and attachments into Codex SDK ``InputItem`` objects."""
    items: list[InputItem] = [TextInput(prompt)]
    for attachment in attachments:
        if is_image_attachment(attachment):
            items.append(LocalImageInput(attachment.path))
            if attachment.caption:
                items.append(
                    TextInput(
                        f"[Attachment {attachment.filename} caption]: {attachment.caption}"
                    )
                )
        else:
            description = (
                f"Uploaded file '{attachment.filename}' saved at: {attachment.path}"
            )
            if attachment.mime_type:
                description += f" (mime: {attachment.mime_type})"
            if attachment.caption:
                description += f" — {attachment.caption}"
            items.append(TextInput(description))
    return items


def inputs_to_wire(items: Sequence[InputItem]) -> list[dict[str, Any]]:
    """Serialize Codex SDK ``InputItem`` objects into JSON-RPC wire input dicts."""
    wire: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, TextInput):
            wire.append({"type": "text", "text": item.text})
        elif isinstance(item, LocalImageInput):
            wire.append({"type": "localImage", "path": item.path})
        else:
            raise TypeError(f"Unsupported Codex input item: {type(item)!r}")
    return wire


def parse_reasoning_effort(effort: str | None) -> ReasoningEffort | None:
    """Parse an optional effort string into a Codex ``ReasoningEffort`` enum."""
    if effort is None:
        return None
    normalized = effort.strip().lower()
    if not normalized:
        return None
    return ReasoningEffort(normalized)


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


def breakdown_to_token_usage(
    breakdown: TokenUsageBreakdown,
    *,
    context_window: int | None,
) -> TokenUsage:
    """Convert real Codex ``TokenUsageBreakdown`` fields into unified ``TokenUsage``."""
    return TokenUsage(
        input_tokens=int(breakdown.input_tokens),
        output_tokens=int(breakdown.output_tokens),
        cached_input_tokens=int(breakdown.cached_input_tokens),
        cache_creation_input_tokens=int(breakdown.cache_write_input_tokens or 0),
        reasoning_output_tokens=int(breakdown.reasoning_output_tokens),
        total_tokens=int(breakdown.total_tokens),
        context_window=context_window,
    )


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


def classify_steer_error(
    exc: Exception,
    *,
    session_id: str,
    turn_id: str | None,
) -> SteerResult:
    """Classify a Codex ``turn/steer`` error into a structured ``SteerResult``."""
    detail = str(exc) or type(exc).__name__
    lowered = detail.lower()
    if isinstance(exc, MethodNotFoundError) or any(
        marker in lowered
        for marker in (
            "activeturnnotsteerable",
            "not steerable",
            "not_steerable",
            "steer unsupported",
            "unsupported",
        )
    ):
        outcome = SteerOutcome.UNSUPPORTED
    elif any(
        marker in lowered
        for marker in ("no active turn", "no_active_turn", "already completed")
    ):
        outcome = SteerOutcome.NO_ACTIVE_TURN
    else:
        outcome = SteerOutcome.FAILED
    return SteerResult(
        outcome=outcome,
        detail=detail,
        session_id=session_id,
        turn_id=turn_id,
        can_queue=True,
        can_interrupt_and_rerun=True,
    )


def extract_optional_int(metadata: Mapping[str, Any], key: str) -> int | None:
    value = metadata.get(key)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            try:
                return int(stripped)
            except ValueError:
                return None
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


def _map_thread_item(
    item: object,
    *,
    session_id: str,
    turn_id: str | None,
    is_completed: bool,
    latest_usage: TokenUsage | None,
) -> MappedNotification:
    mapped = MappedNotification()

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


def map_codex_notification(
    notification: Notification,
    *,
    default_session_id: str,
    default_turn_id: str | None,
    latest_usage: TokenUsage | None = None,
    goal_id: str | None = None,
    turns_completed: int | None = None,
    max_turns: int | None = None,
) -> MappedNotification:
    """Purely map a Codex 0.173.0 SDK :class:`Notification` to unified events and state deltas."""
    payload: object = notification.payload
    mapped = MappedNotification()

    if isinstance(payload, AgentMessageDeltaNotification):
        mapped.assistant_delta = payload.delta
        mapped.events.append(
            TextDeltaEvent(
                session_id=payload.thread_id,
                delta=payload.delta,
                turn_id=payload.turn_id,
                is_thinking=False,
            )
        )
        return mapped

    if isinstance(
        payload,
        ReasoningSummaryTextDeltaNotification | ReasoningTextDeltaNotification,
    ):
        mapped.events.append(
            TextDeltaEvent(
                session_id=payload.thread_id,
                delta=payload.delta,
                turn_id=payload.turn_id,
                is_thinking=True,
            )
        )
        return mapped

    if isinstance(payload, TurnPlanUpdatedNotification):
        steps = tuple(
            PlanStep(step=step.step, status=map_plan_step_status(step.status))
            for step in payload.plan
        )
        mapped.events.append(
            PlanStepEvent(
                session_id=payload.thread_id,
                steps=steps,
                turn_id=payload.turn_id,
                explanation=payload.explanation,
            )
        )
        return mapped

    if isinstance(payload, PlanDeltaNotification):
        mapped.events.append(
            PlanStepEvent(
                session_id=payload.thread_id,
                steps=(),
                turn_id=payload.turn_id,
                delta=payload.delta,
            )
        )
        return mapped

    if isinstance(payload, ItemStartedNotification | ItemCompletedNotification):
        return _map_thread_item(
            unwrap_thread_item(payload.item),
            session_id=payload.thread_id,
            turn_id=payload.turn_id,
            is_completed=isinstance(payload, ItemCompletedNotification),
            latest_usage=latest_usage,
        )

    if isinstance(payload, ThreadTokenUsageUpdatedNotification):
        token_usage = payload.token_usage
        window = token_usage.model_context_window
        last_usage = breakdown_to_token_usage(token_usage.last, context_window=window)
        total_usage = breakdown_to_token_usage(token_usage.total, context_window=window)
        mapped.usage = last_usage
        mapped.cumulative_usage = total_usage
        mapped.usage_session_id = payload.thread_id
        mapped.events.append(
            UsageEvent(
                session_id=payload.thread_id,
                usage=last_usage,
                turn_id=payload.turn_id,
                is_cumulative=False,
            )
        )
        return mapped

    if isinstance(payload, ContextCompactedNotification):
        mapped.compacted_session_id = payload.thread_id
        mapped.events.append(
            CompactEvent(
                session_id=payload.thread_id,
                outcome=CompactOutcome.COMPACTED,
                turn_id=payload.turn_id,
                detail="Context compacted",
                usage=latest_usage,
            )
        )
        return mapped

    if isinstance(payload, ThreadGoalUpdatedNotification):
        goal = payload.goal
        mapped_status = map_goal_status(goal.status)
        turn_id = payload.turn_id or default_turn_id
        mapped.goal_update = GoalUpdateInfo(
            session_id=payload.thread_id,
            status=mapped_status,
            objective=goal.objective,
            tokens_used=int(goal.tokens_used),
            token_budget=goal.token_budget,
            time_used_seconds=int(goal.time_used_seconds),
            turn_id=turn_id,
        )
        mapped.events.append(
            GoalStateEvent(
                session_id=payload.thread_id,
                status=mapped_status,
                turn_id=turn_id,
                objective=goal.objective,
                goal_id=goal_id,
                tokens_used=int(goal.tokens_used),
                token_budget=goal.token_budget,
                time_used_seconds=int(goal.time_used_seconds),
                turns_completed=turns_completed,
                max_turns=max_turns,
            )
        )
        return mapped

    if isinstance(payload, ThreadGoalClearedNotification):
        mapped.goal_cleared_session_id = payload.thread_id
        mapped.events.append(
            GoalStateEvent(
                session_id=payload.thread_id,
                status=GoalStatus.CLEARED,
                turn_id=default_turn_id,
                goal_id=goal_id,
                turns_completed=turns_completed,
                max_turns=max_turns,
            )
        )
        return mapped

    if isinstance(payload, ErrorNotification):
        error_info = payload.error.codex_error_info
        mapped.events.append(
            ErrorEvent(
                session_id=payload.thread_id or default_session_id,
                message=payload.error.message,
                turn_id=payload.turn_id or default_turn_id,
                severity=(
                    ErrorSeverity.WARNING
                    if payload.will_retry
                    else ErrorSeverity.ERROR
                ),
                code=str(error_info) if error_info is not None else None,
                recoverable=payload.will_retry,
            )
        )
        return mapped

    return mapped
