"""Block-level tool, checklist, sub-agent, and content_block_start handlers for Claude parser."""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ._claude_helpers import (
    _CHECKLIST_TOOLS,
    ToolTracker,
    classify_claude_tool_kind,
    extract_file_paths,
    extract_tool_result_text,
    opt_int,
    opt_str,
    parse_plan_step_status,
    truncate_summary,
)
from .protocol import (
    AgentEvent,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
)

if TYPE_CHECKING:
    from .claude_parser import ClaudeStreamParser


def handle_content_block_start(
    parser: ClaudeStreamParser,
    inner: Mapping[str, Any],
    *,
    parent_tool_use_id: str | None,
) -> list[AgentEvent]:
    """Handle Claude ``stream_event`` ``content_block_start`` for early UI feedback."""
    block = inner.get("content_block")
    if not isinstance(block, Mapping):
        return []
    block_type = str(block.get("type") or "").strip().lower()

    if block_type == "thinking":
        initial = str(block.get("thinking") or block.get("text") or "")
        if initial:
            parser.streamed_thinking_scopes.add(parent_tool_use_id)
        return [
            TextDeltaEvent(
                session_id=parser.session_id,
                delta=initial,
                turn_id=parser.turn_id,
                is_thinking=True,
                parent_tool_use_id=parent_tool_use_id,
            )
        ]

    if block_type == "tool_use":
        tool_name = opt_str(block.get("name"))
        tool_id = opt_str(block.get("id"))
        if not tool_name or not tool_id:
            return []
        if tool_name in _CHECKLIST_TOOLS or tool_name == "Task":
            return []
        if tool_name == "Agent":
            tracker = parser.get_or_create_subagent(
                tool_id, parent_tool_use_id=parent_tool_use_id
            )
            if tracker.action is None:
                tracker.action = tool_name
            if tracker.parent_tool_use_id is None and parent_tool_use_id is not None:
                tracker.parent_tool_use_id = parent_tool_use_id
            return [
                SubAgentEvent(
                    session_id=parser.session_id,
                    agent_id=tool_id,
                    status=SubAgentStatus.RUNNING,
                    turn_id=parser.turn_id,
                    label=tracker.label,
                    action=tracker.action,
                    model=tracker.model,
                    prompt_summary=tracker.prompt_summary,
                    parent_tool_use_id=parent_tool_use_id,
                )
            ]

        kind = classify_claude_tool_kind(tool_name)
        parser.active_tools[tool_id] = ToolTracker(
            activity_id=tool_id,
            kind=kind,
            name=tool_name,
            summary=tool_name,
            parent_tool_use_id=parent_tool_use_id,
        )
        return [
            ToolActivityEvent(
                session_id=parser.session_id,
                activity_id=tool_id,
                kind=kind,
                name=tool_name,
                status=ToolActivityStatus.IN_PROGRESS,
                turn_id=parser.turn_id,
                summary=tool_name,
                parent_tool_use_id=parent_tool_use_id,
            )
        ]

    return []


def handle_tool_use_block(
    parser: ClaudeStreamParser,
    block: Mapping[str, Any],
    *,
    parent_tool_use_id: str | None,
) -> list[AgentEvent]:
    """Classify and record a Claude ``tool_use`` block."""
    tool_id = opt_str(block.get("id")) or f"tool-{uuid.uuid4().hex[:8]}"
    name = opt_str(block.get("name")) or "unknown"
    raw_input = block.get("input")
    tool_input: Mapping[str, Any] = raw_input if isinstance(raw_input, Mapping) else {}

    if name == "TodoWrite":
        return handle_todo_write(parser, tool_input)
    if name == "TaskCreate":
        return handle_task_create(parser, tool_input)
    if name == "TaskUpdate":
        return handle_task_update(parser, tool_input)

    is_subagent = name == "Agent" or (
        name == "Task"
        and any(k in tool_input for k in ("subagent_type", "prompt", "description"))
    )
    if is_subagent:
        parser.active_tools.pop(tool_id, None)
        label = opt_str(
            tool_input.get("description")
            or tool_input.get("subagent_type")
            or tool_input.get("name")
        )
        model = opt_str(tool_input.get("model"))
        prompt_summary = truncate_summary(opt_str(tool_input.get("prompt")), 300)
        tracker = parser.get_or_create_subagent(
            tool_id, parent_tool_use_id=parent_tool_use_id
        )
        if label is not None:
            tracker.label = label
        tracker.action = name
        if model is not None:
            tracker.model = model
        if prompt_summary is not None:
            tracker.prompt_summary = prompt_summary
        if parent_tool_use_id is not None:
            tracker.parent_tool_use_id = parent_tool_use_id
        return [
            SubAgentEvent(
                session_id=parser.session_id,
                agent_id=tool_id,
                status=SubAgentStatus.RUNNING,
                turn_id=parser.turn_id,
                label=tracker.label,
                action=tracker.action,
                model=tracker.model,
                prompt_summary=tracker.prompt_summary,
                parent_tool_use_id=parent_tool_use_id,
            )
        ]

    kind = classify_claude_tool_kind(name)
    summary: str | None = None
    command: str | None = None
    file_paths: tuple[str, ...] = ()

    if kind == ToolActivityKind.COMMAND:
        command = opt_str(tool_input.get("command"))
        summary = opt_str(tool_input.get("description")) or truncate_summary(command, 200)
    elif kind == ToolActivityKind.FILE_EDIT:
        file_paths = extract_file_paths(tool_input)
        summary = opt_str(tool_input.get("description")) or (
            ", ".join(file_paths) if file_paths else name
        )
    elif kind == ToolActivityKind.FILE_READ:
        file_paths = extract_file_paths(tool_input)
        pattern = opt_str(tool_input.get("pattern"))
        if pattern and file_paths:
            summary = f"{pattern} ({file_paths[0]})"
        elif pattern:
            summary = pattern
        elif file_paths:
            summary = ", ".join(file_paths)
        else:
            summary = name
    elif kind == ToolActivityKind.WEB_SEARCH:
        summary = opt_str(tool_input.get("query") or tool_input.get("url")) or name
    elif kind == ToolActivityKind.MCP:
        file_paths = extract_file_paths(tool_input)
        summary = (
            opt_str(
                tool_input.get("description")
                or tool_input.get("caption")
                or tool_input.get("path")
                or tool_input.get("file_path")
                or tool_input.get("query")
            )
            or name
        )
    else:
        file_paths = extract_file_paths(tool_input)
        summary = (
            opt_str(
                tool_input.get("description")
                or tool_input.get("query")
                or tool_input.get("path")
            )
            or name
        )

    parser.active_tools[tool_id] = ToolTracker(
        activity_id=tool_id,
        kind=kind,
        name=name,
        summary=summary,
        command=command,
        file_paths=file_paths,
        parent_tool_use_id=parent_tool_use_id,
    )
    return [
        ToolActivityEvent(
            session_id=parser.session_id,
            activity_id=tool_id,
            kind=kind,
            name=name,
            status=ToolActivityStatus.STARTED,
            turn_id=parser.turn_id,
            summary=summary,
            command=command,
            file_paths=file_paths,
            parent_tool_use_id=parent_tool_use_id,
        )
    ]


def handle_todo_write(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Normalize a ``TodoWrite`` checklist payload into :class:`PlanStepEvent`."""
    raw_todos = tool_input.get("todos")
    if not isinstance(raw_todos, list):
        return []
    steps: list[PlanStep] = []
    new_map: dict[str, PlanStep] = {}
    new_order: list[str] = []
    for idx, item in enumerate(raw_todos, start=1):
        if not isinstance(item, Mapping):
            continue
        step_text = str(
            item.get("content") or item.get("subject") or item.get("activeForm") or ""
        ).strip()
        if not step_text:
            continue
        step_id = opt_str(item.get("id")) or str(idx)
        status = parse_plan_step_status(item.get("status"))
        active_form = opt_str(item.get("activeForm"))
        detail = active_form if active_form and active_form != step_text else None
        plan_step = PlanStep(
            step=step_text,
            status=status,
            step_id=step_id,
            detail=detail,
        )
        steps.append(plan_step)
        new_map[step_id] = plan_step
        new_order.append(step_id)
    parser.task_steps = new_map
    parser.task_step_order = new_order
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=tuple(steps),
            turn_id=parser.turn_id,
        )
    ]


def handle_task_create(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Incrementally append a ``TaskCreate`` entry to the parser's checklist."""
    task_id = opt_str(tool_input.get("taskId") or tool_input.get("id"))
    if task_id is None:
        parser.next_synthetic_task_id += 1
        task_id = str(parser.next_synthetic_task_id)
    subject = str(
        tool_input.get("subject")
        or tool_input.get("content")
        or tool_input.get("description")
        or ""
    ).strip()
    step_text = subject or f"Task {task_id}"
    detail = opt_str(tool_input.get("activeForm") or tool_input.get("description"))
    if detail == step_text:
        detail = None
    status = parse_plan_step_status(tool_input.get("status"))
    parser.task_steps[task_id] = PlanStep(
        step=step_text,
        status=status,
        step_id=task_id,
        detail=detail,
    )
    if task_id not in parser.task_step_order:
        parser.task_step_order.append(task_id)
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=parser.current_plan_steps(),
            turn_id=parser.turn_id,
        )
    ]


def handle_task_update(
    parser: ClaudeStreamParser,
    tool_input: Mapping[str, Any],
) -> list[AgentEvent]:
    """Incrementally update or delete a ``TaskUpdate`` checklist entry."""
    task_id = opt_str(tool_input.get("taskId") or tool_input.get("id"))
    if task_id is None:
        return []
    raw_status = opt_str(tool_input.get("status"))
    if raw_status and raw_status.lower() == "deleted":
        parser.task_steps.pop(task_id, None)
        if task_id in parser.task_step_order:
            parser.task_step_order.remove(task_id)
        return [
            PlanStepEvent(
                session_id=parser.session_id,
                steps=parser.current_plan_steps(),
                turn_id=parser.turn_id,
            )
        ]

    existing = parser.task_steps.get(task_id)
    step_text = opt_str(tool_input.get("subject") or tool_input.get("content")) or (
        existing.step if existing is not None else f"Task {task_id}"
    )
    status = (
        parse_plan_step_status(raw_status)
        if raw_status is not None
        else (existing.status if existing is not None else PlanStepStatus.PENDING)
    )
    detail = opt_str(tool_input.get("activeForm") or tool_input.get("description"))
    if detail is None and existing is not None:
        detail = existing.detail
    if detail == step_text:
        detail = None

    parser.task_steps[task_id] = PlanStep(
        step=step_text,
        status=status,
        step_id=task_id,
        detail=detail,
    )
    if task_id not in parser.task_step_order:
        parser.task_step_order.append(task_id)
    return [
        PlanStepEvent(
            session_id=parser.session_id,
            steps=parser.current_plan_steps(),
            turn_id=parser.turn_id,
        )
    ]


def handle_user_event(
    parser: ClaudeStreamParser,
    event: Mapping[str, Any],
) -> list[AgentEvent]:
    """Handle ``user`` ``tool_result`` blocks completing tools and sub-agents."""
    message = event.get("message")
    if not isinstance(message, Mapping):
        return []
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return []
    parent_tool_use_id = opt_str(event.get("parent_tool_use_id"))
    emitted: list[AgentEvent] = []

    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if str(block.get("type") or "").strip().lower() != "tool_result":
            continue
        tool_use_id = opt_str(block.get("tool_use_id"))
        if tool_use_id is None:
            continue
        is_error = bool(block.get("is_error", False))
        summary = truncate_summary(extract_tool_result_text(block.get("content")), 400)

        subagent = parser.active_subagents.get(tool_use_id)
        if subagent is not None:
            emitted.append(
                SubAgentEvent(
                    session_id=parser.session_id,
                    agent_id=tool_use_id,
                    status=SubAgentStatus.FAILED if is_error else SubAgentStatus.COMPLETED,
                    turn_id=parser.turn_id,
                    label=subagent.label,
                    action=subagent.action,
                    model=subagent.model,
                    prompt_summary=subagent.prompt_summary,
                    text_delta=summary,
                    parent_tool_use_id=subagent.parent_tool_use_id or parent_tool_use_id,
                    error=(summary or "Sub-agent failed") if is_error else None,
                )
            )
            continue

        tool = parser.active_tools.get(tool_use_id)
        if tool is not None:
            exit_code = opt_int(block.get("exit_code"))
            if exit_code is None:
                exit_code = opt_int(block.get("exitCode"))
            emitted.append(
                ToolActivityEvent(
                    session_id=parser.session_id,
                    activity_id=tool_use_id,
                    kind=tool.kind,
                    name=tool.name,
                    status=(
                        ToolActivityStatus.FAILED
                        if is_error
                        else ToolActivityStatus.COMPLETED
                    ),
                    turn_id=parser.turn_id,
                    summary=tool.summary,
                    command=tool.command,
                    file_paths=tool.file_paths,
                    exit_code=exit_code,
                    parent_tool_use_id=tool.parent_tool_use_id or parent_tool_use_id,
                    detail=summary,
                )
            )

    return emitted


__all__ = [
    "handle_content_block_start",
    "handle_task_create",
    "handle_task_update",
    "handle_todo_write",
    "handle_tool_use_block",
    "handle_user_event",
]
