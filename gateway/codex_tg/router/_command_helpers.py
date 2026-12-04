"""Goal argument parsing, goal control, and /status rendering helpers for CommandRouter."""
from __future__ import annotations

import contextlib

from ..engine.protocol import GoalSpec, GoalStatus
from ..storage import WorkspaceRecord
from ..ui.formatters import (
    format_goal_summary,
    format_short_id,
    format_token_usage,
    truncate_line,
)
from .context import RouterContext


def parse_goal_arguments(argument: str) -> GoalSpec:
    """Parse ``/goal`` objective and optional guardrail flags cleanly."""
    tokens = argument.strip().split()
    max_turns: int | None = None
    token_budget: int | None = None
    max_budget_usd: float | None = None
    max_runtime_seconds: int | None = None
    objective_parts: list[str] = []

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        flag: str | None = None
        val: str | None = None
        if tok in {"--max-turns", "--token-budget", "--max-budget-usd", "--max-runtime-seconds"}:
            if idx + 1 >= len(tokens):
                raise ValueError(f"参数 {tok} 缺少数值")
            flag, val = tok, tokens[idx + 1]
            idx += 2
        elif "=" in tok and tok.startswith("--"):
            left, right = tok.split("=", 1)
            if left in {"--max-turns", "--token-budget", "--max-budget-usd", "--max-runtime-seconds"}:
                flag, val = left, right
                idx += 1
            else:
                objective_parts.append(tok)
                idx += 1
                continue
        else:
            objective_parts.append(tok)
            idx += 1
            continue

        assert flag is not None and val is not None
        if flag == "--max-turns":
            try:
                parsed_int = int(val)
            except ValueError as exc:
                raise ValueError("--max-turns 必须是正整数") from exc
            if parsed_int <= 0:
                raise ValueError("--max-turns 必须是正整数")
            max_turns = parsed_int
        elif flag == "--token-budget":
            try:
                parsed_budget = int(val)
            except ValueError as exc:
                raise ValueError("--token-budget 必须是正整数") from exc
            if parsed_budget <= 0:
                raise ValueError("--token-budget 必须是正整数")
            token_budget = parsed_budget
        elif flag == "--max-budget-usd":
            try:
                parsed_usd = float(val)
            except ValueError as exc:
                raise ValueError("--max-budget-usd 必须是正数") from exc
            if parsed_usd <= 0:
                raise ValueError("--max-budget-usd 必须是正数")
            max_budget_usd = parsed_usd
        elif flag == "--max-runtime-seconds":
            try:
                parsed_sec = int(val)
            except ValueError as exc:
                raise ValueError("--max-runtime-seconds 必须是正整数") from exc
            if parsed_sec <= 0:
                raise ValueError("--max-runtime-seconds 必须是正整数")
            max_runtime_seconds = parsed_sec

    objective = " ".join(objective_parts).strip()
    if not objective:
        raise ValueError(
            "请提供目标描述，例如：/goal 重构路由并补全测试 --max-turns 10 --token-budget 200000"
        )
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
    if goal is None and (run is None or run.kind != "goal"):
        return "当前工作区没有正在进行的 Goal。"
    session_id = (run.session_id if run else None) or (goal.session_id if goal else None) or workspace.session_id
    engine_id = run.engine_id if run else (goal.engine if goal else workspace.engine)
    if session_id:
        engine = ctx.registry.get(engine_id)
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.pause_goal(session_id)
    if run is not None and run.kind == "goal":
        await ctx.scheduler.stop_workspace(workspace.workspace_key)
    if goal is not None:
        await ctx.storage.goals.aset_status(goal.goal_id, GoalStatus.PAUSED, detail="用户手动暂停")
    return "⏸️ 已暂停当前工作区的 Goal。"


async def clear_workspace_goal(ctx: RouterContext, workspace: WorkspaceRecord) -> str:
    goal = await ctx.storage.goals.aget_active_goal_for_workspace(
        workspace.workspace_key, include_paused=True
    )
    run = ctx.scheduler.active_run(workspace.workspace_key)
    if goal is None and (run is None or run.kind != "goal"):
        return "当前工作区没有活跃或已暂停的 Goal。"
    session_id = (run.session_id if run else None) or (goal.session_id if goal else None) or workspace.session_id
    engine_id = run.engine_id if run else (goal.engine if goal else workspace.engine)
    if session_id:
        engine = ctx.registry.get(engine_id)
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.clear_goal(session_id)
        await ctx.storage.goals.aclear_goal(session_id, detail="用户手动清除")
    if run is not None and run.kind == "goal":
        await ctx.scheduler.stop_workspace(workspace.workspace_key)
    if goal is not None:
        await ctx.storage.goals.aset_status(goal.goal_id, GoalStatus.CLEARED, detail="用户手动清除")
    return "🧹 已清除当前工作区的 Goal。"


async def render_status_text(ctx: RouterContext, workspace: WorkspaceRecord) -> str:
    ws = ctx.workspace_manager.get_workspace(workspace.workspace_key) or workspace
    active_eng = ctx.registry.require(ws.engine)
    run = ctx.scheduler.active_run(ws.workspace_key)
    ws_queue = await ctx.storage.tasks.aqueue_count(workspace_key=ws.workspace_key)
    active_total = ctx.scheduler.active_count()
    goal = await ctx.storage.goals.aget_active_goal_for_workspace(ws.workspace_key, include_paused=True)
    prompt_state = ctx.prompt_state()
    update = ctx.update_status()
    try:
        tg_net = await ctx.telegram.network_status()
        net_label = str(tg_net.get("network") or "DIRECT")
    except Exception:
        net_label = "UNKNOWN"

    mode_label = "私聊（按目录隔离）" if ws.mode == "dm" else f"群组 Topic #{ws.topic_id or 0}"
    plan_note = f" · Plan {ws.plan_effort}" if ws.plan_effort else ""
    lines = [
        f"📡 Gateway v{ctx.config.version} · 状态总览",
        f"工作区：{mode_label}",
        f"工作目录：{ws.cwd}",
        f"当前引擎：{active_eng.capabilities.display_name} · 模型 {ws.model or '默认'} · 思考 {ws.effort or '默认'}{plan_note}",
        f"当前会话：{format_short_id(ws.session_id)}",
        f"运行中任务：#{run.task_id}（{truncate_line(run.prompt, 80)}）" if run is not None else "运行中任务：无（空闲）",
        f"当前工作区排队：{ws_queue} · 全局活跃并发工作区：{active_total}",
    ]
    if goal is not None:
        lines.extend(["", format_goal_summary(goal, sanitizer=ctx.sanitizer)])
    else:
        lines.append("当前 Goal：无")

    lines.extend(["", "📊 实时上下文 Token 占用（全引擎）"])
    for eng in ctx.registry.all():
        usage = ctx.workspace_usage_for_engine(ws, eng.engine_id)
        lines.append(f"• {eng.capabilities.display_name}：{format_token_usage(usage)}")

    lines.extend(["", "🔌 引擎凭据状态"])
    for eng in ctx.registry.all():
        st, url, _ = ctx.engine_state(eng.engine_id)
        lines.append(f"• {eng.capabilities.display_name}：{st} · {url or '未配置'}")

    upd_text = (
        f"{update.get('state', '无')} · {truncate_line(str(update.get('detail') or ''), 120)}"
        if update
        else "无"
    )
    lines.extend(
        [
            "",
            f"前置指令：{'ON' if prompt_state.enabled else 'OFF'}（{prompt_state.length} 字符）",
            f"Telegram 网络：{net_label} · 最近更新：{upd_text}",
        ]
    )
    return "\n".join(lines)
