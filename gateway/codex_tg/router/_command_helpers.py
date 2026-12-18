"""Goal argument parsing, goal control, and /status rendering helpers for CommandRouter."""
from __future__ import annotations

import contextlib
import math
import re

from ..credentials import execution_mode
from ..engine.protocol import GoalSpec, GoalStatus
from ..i18n import t
from ..storage import WorkspaceRecord
from ..ui.formatters import (
    format_goal_summary,
    format_short_id,
    format_token_usage,
)
from .context import RouterContext


def parse_goal_arguments(argument: str) -> GoalSpec:
    """Parse ``/goal`` objective and optional guardrail flags cleanly."""
    raw_tokens = list(re.finditer(r"\S+", argument))
    tokens = [match.group() for match in raw_tokens]
    max_turns: int | None = None
    token_budget: int | None = None
    max_budget_usd: float | None = None
    max_runtime_seconds: int | None = None
    objective_tokens: list[int] = []

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        flag: str | None = None
        val: str | None = None
        if tok in {"--max-turns", "--token-budget", "--max-budget-usd", "--max-runtime-seconds"}:
            if idx + 1 >= len(tokens):
                raise ValueError(t("goal.missing_value", flag=tok))
            flag, val = tok, tokens[idx + 1]
            idx += 2
        elif "=" in tok and tok.startswith("--"):
            left, right = tok.split("=", 1)
            if left in {"--max-turns", "--token-budget", "--max-budget-usd", "--max-runtime-seconds"}:
                flag, val = left, right
                idx += 1
            else:
                objective_tokens.append(idx)
                idx += 1
                continue
        else:
            objective_tokens.append(idx)
            idx += 1
            continue

        assert flag is not None and val is not None
        if flag == "--max-turns":
            try:
                parsed_int = int(val)
            except ValueError as exc:
                raise ValueError(t("goal.invalid_turns")) from exc
            if parsed_int <= 0:
                raise ValueError(t("goal.invalid_turns"))
            max_turns = parsed_int
        elif flag == "--token-budget":
            try:
                parsed_budget = int(val)
            except ValueError as exc:
                raise ValueError(t("goal.invalid_tokens")) from exc
            if parsed_budget <= 0:
                raise ValueError(t("goal.invalid_tokens"))
            token_budget = parsed_budget
        elif flag == "--max-budget-usd":
            try:
                parsed_usd = float(val)
            except ValueError as exc:
                raise ValueError(t("goal.invalid_cost")) from exc
            if not math.isfinite(parsed_usd) or parsed_usd <= 0:
                raise ValueError(t("goal.invalid_cost"))
            max_budget_usd = parsed_usd
        elif flag == "--max-runtime-seconds":
            try:
                parsed_sec = int(val)
            except ValueError as exc:
                raise ValueError(t("goal.invalid_duration")) from exc
            if parsed_sec <= 0:
                raise ValueError(t("goal.invalid_duration"))
            max_runtime_seconds = parsed_sec

    # Preserve newlines, code indentation and repeated spaces in the user's objective.
    # Only recognized guardrail flags and their values are removed.
    objective = "".join(
        argument[raw_tokens[i - 1].end() if position else raw_tokens[i].start() : raw_tokens[i].end()]
        for position, i in enumerate(objective_tokens)
    )
    if not objective:
        raise ValueError(t("goal.example"))
    return GoalSpec(
        objective=objective,
        max_turns=max_turns,
        token_budget=token_budget,
        max_budget_usd=max_budget_usd,
        max_runtime_seconds=max_runtime_seconds,
    )


async def pause_workspace_goal(ctx: RouterContext, workspace: WorkspaceRecord) -> str:
    goal = await ctx.storage.goals.aget_active_goal_for_workspace(
        workspace.workspace_key, include_paused=False
    )
    run = ctx.scheduler.active_run(workspace.workspace_key)
    if run is not None and run.kind != "goal":
        run = None
    if goal is None and run is None:
        return t("goal.inactive")
    session_id = (run.session_id if run else None) or (goal.session_id if goal else None) or workspace.session_id
    engine_id = run.engine_id if run else (goal.engine if goal else workspace.engine)
    if session_id:
        engine = ctx.registry.get(engine_id)
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.pause_goal(session_id)
    if run is not None:
        await ctx.scheduler.stop_task(run.task_id)
    if goal is not None:
        await ctx.storage.goals.aset_status(goal.goal_id, GoalStatus.PAUSED, detail=t("goal.user_pause"))
    return t("goal.paused")


async def clear_workspace_goal(
    ctx: RouterContext,
    workspace: WorkspaceRecord,
    *,
    expected_goal: tuple[str, str, int | None] | None = None,
) -> str:
    goal = await ctx.storage.goals.aget_active_goal_for_workspace(workspace.workspace_key, include_paused=True)
    run = ctx.scheduler.active_run(workspace.workspace_key)
    if run is not None and run.kind != "goal":
        run = None
    if (
        expected_goal is not None
        and (goal.goal_id if goal else "", goal.session_id if goal else "", run.task_id if run else None)
        != expected_goal
    ):
        return t("confirm.expired")
    if goal is None and run is None:
        return t("goal.none_to_clear")
    session_id = (run.session_id if run else None) or (goal.session_id if goal else None) or workspace.session_id
    engine_id = run.engine_id if run else (goal.engine if goal else workspace.engine)
    if session_id:
        engine = ctx.registry.get(engine_id)
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.clear_goal(session_id)
        await ctx.storage.goals.aclear_goal(session_id, detail=t("goal.user_clear"))
    if run is not None:
        await ctx.scheduler.stop_task(run.task_id)
    if goal is not None:
        await ctx.storage.goals.aset_status(goal.goal_id, GoalStatus.CLEARED, detail=t("goal.user_clear"))
    return t("goal.cleared")


async def render_status_text(ctx: RouterContext, workspace: WorkspaceRecord) -> str:
    ws = ctx.workspace_manager.get_workspace(workspace.workspace_key) or workspace
    active_eng = ctx.registry.require(ws.engine)
    run = ctx.scheduler.active_run(ws.workspace_key)
    ws_queue = await ctx.storage.tasks.aqueue_count(workspace_key=ws.workspace_key)
    goal = await ctx.storage.goals.aget_active_goal_for_workspace(ws.workspace_key, include_paused=True)
    try:
        tg_net = await ctx.telegram.network_status()
        net_label = str(tg_net.get("network") or "DIRECT")
    except Exception:
        net_label = "UNKNOWN"

    mode_label = t("workspace.dm") if ws.mode == "dm" else t("workspace.topic", topic=ws.topic_id or 0)
    plan_note = f" · Plan {ws.plan_effort}" if ws.plan_effort else ""
    lines = [
        t("status.title", version=ctx.config.version),
        t("status.workspace", workspace=mode_label),
        t("status.cwd", cwd=ws.cwd),
        t("permissions.mode", mode=execution_mode()),
        t(
            "status.engine",
            engine=active_eng.capabilities.display_name,
            model=ws.model or t("common.default"),
            effort=ws.effort or t("common.default"),
            plan=plan_note,
        ),
        t("status.session", session=format_short_id(ws.session_id)),
        t("status.running", number=run.task_id, prompt=ctx.sanitizer.preview(run.prompt, 80))
        if run is not None
        else t("status.idle"),
        t("status.queue", queued=ws_queue, active=ctx.scheduler.active_count())
        if ws.mode == "dm"
        else t("status.topic_queue", queued=ws_queue),
    ]
    if goal is not None:
        lines.extend(["", format_goal_summary(goal, sanitizer=ctx.sanitizer)])
    else:
        lines.append(t("status.no_goal"))

    lines.extend(["", t("status.usage")])
    for eng in ctx.registry.all():
        usage = ctx.workspace_usage_for_engine(ws, eng.engine_id)
        lines.append(t("common.item", name=eng.capabilities.display_name, value=format_token_usage(usage)))

    if ws.mode != "dm":
        lines.extend(["", t("settings.private_hint")])
        return "\n".join(lines)

    prompt_state = ctx.prompt_state()
    update = ctx.update_status()
    lines.extend(["", t("status.credentials")])
    for eng in ctx.registry.all():
        st, _, _ = ctx.engine_state(eng.engine_id)
        lines.append(
            t("status.endpoint", engine=eng.capabilities.display_name, state=st, url=ctx.endpoint_label(eng.engine_id))
        )

    upd_text = (
        f"{update.get('state', t('common.none'))} · {ctx.sanitizer.preview(str(update.get('detail') or ''), 120)}"
        if update
        else t("common.none")
    )
    lines.extend(
        [
            "",
            t("status.instructions", enabled="ON" if prompt_state.enabled else "OFF", length=prompt_state.length),
            t("status.network", network=net_label, update=upd_text),
        ]
    )
    return "\n".join(lines)
