"""Pure Codex 0.174.0 notification/item/usage mapping helpers for CodexEngine."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    ContextCompactedNotification,
    ErrorNotification,
    ItemCompletedNotification,
    ItemStartedNotification,
    PlanDeltaNotification,
    ReasoningEffort,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    ThreadGoalClearedNotification,
    ThreadGoalUpdatedNotification,
    ThreadTokenUsageUpdatedNotification,
    TokenUsageBreakdown,
    TurnPlanUpdatedNotification,
)
from openai_codex.models import Notification

from ._codex_items import (
    GoalUpdateInfo,
    MappedNotification,
    _map_collab_item,
    _map_reasoning_item,
    _map_thread_item,
    format_mcp_detail,
    map_collab_agent_status,
    map_collab_tool_status,
    map_command_status,
    map_dynamic_tool_status,
    map_goal_status,
    map_mcp_status,
    map_patch_status,
    map_plan_step_status,
    map_subagent_activity_kind,
    map_turn_status,
)
from .protocol import (
    AttachmentRef,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepEvent,
    SteerOutcome,
    SteerResult,
    TextDeltaEvent,
    TokenUsage,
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
    """Purely map a Codex 0.174.0 SDK :class:`Notification` to unified events and state deltas."""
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


__all__ = [
    "IMAGE_EXTENSIONS",
    "TERMINAL_GOAL_STATUSES",
    "GoalUpdateInfo",
    "MappedNotification",
    "_map_collab_item",
    "_map_reasoning_item",
    "_map_thread_item",
    "breakdown_to_token_usage",
    "build_turn_inputs",
    "classify_steer_error",
    "extract_optional_int",
    "format_mcp_detail",
    "inputs_to_wire",
    "is_image_attachment",
    "map_codex_notification",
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
    "parse_reasoning_effort",
    "unwrap_thread_item",
]
