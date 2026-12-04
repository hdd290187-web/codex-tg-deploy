"""Operational action helpers composed by OpsMenuService."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..activity import acquire_activity
from ..config_sync import ConfigSyncError
from ..credentials import Credentials
from ..diagnostics import repair_directories
from ..operations import FILE_STATES, TASK_STATES
from ..storage import WorkspaceRecord
from ..ui.formatters import format_timestamp_utc, humanize_error, truncate_line
from .context import RouterContext

VALID_UPDATE_MODES: frozenset[str] = frozenset({"normal", "force", "gateway", "codex", "claude", "all"})
RETRYABLE_TASK_STATES: frozenset[str] = frozenset({"ERROR", "INTERRUPTED"})

UpdateLauncher = Callable[[str], Awaitable[int]]


async def default_update_launcher(mode: str) -> int:
    process = await asyncio.create_subprocess_exec(
        "systemctl",
        "start",
        "--no-block",
        f"codex-tg-update@{mode}.service",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return int(await process.wait())


async def render_files_list(
    ctx: RouterContext, chat_id: int
) -> tuple[str, list[list[dict[str, str]]]] | None:
    items = await ctx.storage.artifacts.alist_artifacts(chat_id, 8)
    if not items:
        return None
    lines: list[str] = ["📦 最近成品文件"]
    keyboard: list[list[dict[str, str]]] = []
    for item in items:
        aid = int(item["id"])
        status = str(item.get("status") or "READY")
        label = FILE_STATES.get(status, status)
        owner = f"任务 #{item['task_id']}" if item.get("task_id") else "手动"
        lines.append(f"• F{aid} {truncate_line(str(item['name']), 48)}（{owner} · {label}）")
        keyboard.append(
            [{"text": f"重发 F{aid} · {str(item['name'])[:24]}", "callback_data": f"ops:file:{aid}"}]
        )
    return "\n".join(lines), keyboard


async def render_tasks_list(
    ctx: RouterContext, chat_id: int
) -> tuple[str, list[list[dict[str, str]]]] | None:
    rows = await ctx.storage.tasks.atask_history(chat_id, 8)
    if not rows:
        return None
    lines: list[str] = ["🗂️ 最近任务记录"]
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        tid = int(row["id"])
        status = str(row.get("status") or "")
        label = TASK_STATES.get(status, status)
        eng = str(row.get("engine") or "")
        snippet = truncate_line(str(row.get("text") or ""), 44)
        file_note = f" · 文件 {row.get('delivered', 0)}/{row.get('files', 0)}" if row.get("files") else ""
        lines.append(f"• #{tid} [{eng}] {label}{file_note} · {snippet}")
        keyboard.append(
            [{"text": f"详情 #{tid}（{label}）", "callback_data": f"ops:task:{tid}"}]
        )
    return "\n".join(lines), keyboard


async def render_task_detail(
    ctx: RouterContext, chat_id: int, task_id: int
) -> tuple[str, list[list[dict[str, str]]]] | None:
    row = await ctx.storage.tasks.atask(task_id, chat_id)
    if row is None:
        return None
    status = str(row.get("status") or "")
    label = TASK_STATES.get(status, status)
    lines: list[str] = [
        f"📌 任务 #{task_id} · {label}",
        f"引擎：{row.get('engine') or '未知'} · 模型：{row.get('model') or '默认'} · 思考：{row.get('effort') or '默认'}",
        f"目录：{row.get('cwd') or '/'}",
        f"创建：{format_timestamp_utc(row.get('created_at'))}",
        f"指令：{truncate_line(str(row.get('text') or ''), 240)}",
    ]
    if row.get("error"):
        lines.append(f"异常：{truncate_line(str(row['error']), 300)}")
    elif row.get("final_response"):
        lines.append(f"摘要：{truncate_line(str(row['final_response']), 300)}")
    live_detail = ctx.scheduler.detail_for_task(task_id)
    if live_detail:
        lines.extend(["", live_detail])
    task_files = await ctx.storage.artifacts.alist_task_artifacts(task_id, chat_id)
    if task_files:
        lines.append("成品：" + ", ".join(f"F{f['id']} {f['name']}({f['status']})" for f in task_files[:5]))
    keyboard: list[list[dict[str, str]]] = (
        [[{"text": f"手动重试 #{task_id}", "callback_data": f"ops:retry:{task_id}"}]]
        if status in RETRYABLE_TASK_STATES
        else []
    )
    return "\n".join(lines), keyboard


async def run_config_status(ctx: RouterContext, chat_id: int, *, topic_id: int | None = None) -> None:
    lines: list[str] = ["📋 配置模板同步状态"]
    for engine in ctx.registry.all():
        status = ctx.config_sync.status(engine.engine_id)
        conflicts = status.get("conflicts") or []
        lines.append(
            f"• {engine.capabilities.display_name}：模板 v{status.get('template_version') or '未同步'} · "
            f"本地改动 {'是' if status.get('local_modified') else '否'} · 冲突 {len(conflicts)}"
        )
        if conflicts:
            lines.append("  冲突项：" + ", ".join(str(c) for c in conflicts[:6]))
    await ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)


async def run_config_export(ctx: RouterContext, chat_id: int, *, topic_id: int | None = None) -> None:
    exported = 0
    for engine in ctx.registry.all():
        path: Path | None = None
        try:
            path = await asyncio.to_thread(ctx.config_sync.export, engine.engine_id)
            await ctx.send_document(
                chat_id, path, f"{engine.capabilities.display_name} 脱敏配置导出", topic_id=topic_id
            )
            exported += 1
        except Exception as exc:
            await ctx.send(
                chat_id,
                f"{engine.capabilities.display_name} 配置导出失败：{humanize_error(exc, ctx.sanitizer)}",
                topic_id=topic_id,
            )
        finally:
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
    if exported:
        await ctx.send(chat_id, f"✓ 已导出 {exported} 份脱敏配置文件。", topic_id=topic_id)


async def run_config_sync(
    ctx: RouterContext, chat_id: int, strategy: str | None, *, topic_id: int | None = None
) -> None:
    if ctx.is_any_busy():
        await ctx.send(
            chat_id, "当前有运行中/排队任务、文件交付或更新正在进行，请空闲后再执行 /syncconfig。", topic_id=topic_id
        )
        return

    async def _activate() -> None:
        for engine in ctx.registry.all():
            reload_fn = getattr(engine, "reload_config", None)
            if callable(reload_fn):
                await reload_fn()

    try:
        result = await ctx.config_sync.sync(strategy, activate=_activate)
    except (ConfigSyncError, Exception) as exc:
        await ctx.send(chat_id, f"配置同步失败：{humanize_error(exc, ctx.sanitizer)}", topic_id=topic_id)
        return

    conflicts = result.get("conflicts") or []
    if conflicts:
        lines = ["⚠️ 配置模板合并检测到冲突，尚未写入："]
        for conflict in conflicts[:10]:
            lines.append(f"• [{conflict['engine']}] {conflict['path']}")
        lines.append("请选择冲突解决策略：")
        await ctx.send_keyboard(
            chat_id,
            "\n".join(lines),
            [[{"text": "保留本地值", "callback_data": "sync:local"}, {"text": "采用模板值", "callback_data": "sync:template"}]],
            topic_id=topic_id,
        )
        return

    changed_total = sum(
        len(info.get("changes") or [])
        for info in (result.get("engines") or {}).values()
        if isinstance(info, dict)
    )
    await ctx.storage.tasks.aadd_event(
        "CONFIG_SYNC", f"Config synced to v{result.get('version')} ({changed_total} changes)"
    )
    await ctx.send(
        chat_id,
        f"✓ 配置模板同步完成（v{result.get('version')}，合并变更 {changed_total} 项），已热重载引擎配置。",
        topic_id=topic_id,
    )


async def run_start_update(
    ctx: RouterContext,
    launcher: UpdateLauncher,
    chat_id: int,
    mode: str,
    *,
    topic_id: int | None = None,
) -> None:
    if mode not in VALID_UPDATE_MODES:
        await ctx.send(
            chat_id, "更新模式无效，可选：normal / gateway / force / codex / claude / all。", topic_id=topic_id
        )
        return
    if ctx.is_any_busy():
        await ctx.send(
            chat_id, "当前有运行中/排队任务、文件交付或已有更新正在进行，请空闲后再升级。", topic_id=topic_id
        )
        return
    activity = acquire_activity(ctx.config.database_path.parent, exclusive=True)
    if activity is None:
        await ctx.send(chat_id, "后台维护或文件交付尚未结束，请稍后重试。", topic_id=topic_id)
        return
    ctx.storage.db.set_meta("update_requested_at", str(time.time()))
    activity.close()
    try:
        await asyncio.to_thread(ctx.backups.create, f"before-{mode}")
        code = await launcher(mode)
    except Exception as exc:
        ctx.storage.db.set_meta("update_requested_at", "0")
        await ctx.send(chat_id, f"启动更新失败：{humanize_error(exc, ctx.sanitizer)}", topic_id=topic_id)
        return
    if code != 0:
        ctx.storage.db.set_meta("update_requested_at", "0")
        await ctx.send(chat_id, "无法启动独立 updater 服务，请运行 /diagnose 检查。", topic_id=topic_id)
        return
    await ctx.send(
        chat_id, f"✓ 已启动独立更新任务（模式：{mode}），完成后会推送结果，也可用 /status 查看。", topic_id=topic_id
    )


async def execute_ops_confirm(
    ctx: RouterContext,
    callback_id: str,
    token: str,
    workspace: WorkspaceRecord,
    chat_id: int,
    message_id: int,
    *,
    topic_id: int | None = None,
) -> None:
    entry = ctx.pop_confirm(token)
    if entry is None or entry.chat_id != chat_id:
        await ctx.answer_callback(callback_id, "确认操作已过期，请重新发起。", show_alert=True)
        return
    await ctx.answer_callback(callback_id, "正在执行…")

    if entry.kind == "resend_file":
        aid = int(entry.payload["artifact_id"])
        ok = await ctx.storage.artifacts.aresend_artifact(aid, chat_id)
        if ok:
            ctx.delivery.notify_delivery_available()
            await ctx.edit_keyboard(chat_id, message_id, f"✓ 文件 F{aid} 已确认加入重发队列。", [])
        else:
            await ctx.edit_keyboard(chat_id, message_id, f"文件 F{aid} 状态已变化，未重发。", [])
        return

    if entry.kind == "retry_task":
        tid = int(entry.payload["task_id"])
        row = await ctx.storage.tasks.atask(tid, chat_id)
        if row is None:
            await ctx.edit_keyboard(chat_id, message_id, f"原任务 #{tid} 不存在。", [])
            return
        try:
            raw_atts = json.loads(str(row.get("attachments_json") or "[]"))
            attachments = raw_atts if isinstance(raw_atts, list) else []
        except ValueError:
            attachments = []
        submitted = await ctx.scheduler.submit_task(
            workspace, user_id=ctx.config.allowed_user_id, text=str(row.get("text") or ""), attachments=attachments
        )
        await ctx.edit_keyboard(
            chat_id,
            message_id,
            f"✓ 已在当前工作区重试任务 #{tid} -> 新任务 #{submitted.task_id}（引擎 {workspace.engine}）。",
            [],
        )
        return

    if entry.kind == "restore_backup":
        if ctx.is_any_busy():
            await ctx.edit_keyboard(
                chat_id, message_id, "当前有运行中/排队任务、文件交付或更新，已拒绝恢复备份。", []
            )
            return
        name = str(entry.payload["name"])
        try:
            before = await asyncio.to_thread(
                ctx.backups.restore, name, ctx.config.allowed_chat_id, ctx.config.allowed_user_id
            )
        except Exception as exc:
            await ctx.edit_keyboard(chat_id, message_id, f"恢复备份失败：{humanize_error(exc, ctx.sanitizer)}", [])
            return

        reload_warnings = await _reload_after_backup_restore(ctx)
        warn_suffix = ("\n⚠️ 重载提示：" + "；".join(reload_warnings)) if reload_warnings else ""
        await ctx.edit_keyboard(
            chat_id,
            message_id,
            f"✓ 已恢复备份 `{name}` 并热重载运行状态（已保留恢复前快照 `{before.name}`）。{warn_suffix}",
            [],
        )
        return

    if entry.kind == "repair_dirs":
        try:
            msg = await asyncio.to_thread(repair_directories, ctx.config, ctx.delivery)
        except Exception as exc:
            msg = f"目录修复失败：{humanize_error(exc, ctx.sanitizer)}"
        await ctx.edit_keyboard(chat_id, message_id, msg, [])
        return

    await ctx.send(chat_id, "未知确认类型。", topic_id=topic_id)


async def _reload_after_backup_restore(ctx: RouterContext) -> list[str]:
    warnings: list[str] = []
    reloaded_creds = Credentials(ctx.credentials.path)
    ctx.credentials.data = reloaded_creds.data
    ctx.sanitizer.add_secrets(ctx.credentials.secrets())
    ctx.model_catalog.invalidate()

    pstate = ctx.prompt_state()
    ptext = ctx.prompt_store.read() if pstate.configured else ""
    warnings.extend(ctx.sync_engines_pre_instructions(enabled=pstate.enabled, instructions=ptext))

    for engine in ctx.registry.all():
        ep = ctx.credentials.get(engine.engine_id)
        cfg_fn = getattr(engine, "configure_endpoint", None)
        apply_fn = getattr(engine, "apply_endpoint", None)
        reload_fn = getattr(engine, "reload_config", None)
        try:
            if callable(cfg_fn):
                cfg_fn(
                    str(ep["base_url"]) if ep.get("base_url") else None,
                    str(ep["api_key"]) if ep.get("api_key") else None,
                    str(ep.get("auth") or "api_key"),
                )
            elif ep.get("base_url") and ep.get("api_key") and callable(apply_fn):
                await apply_fn(str(ep["base_url"]), str(ep["api_key"]), str(ep.get("auth") or "api_key"))
            if callable(reload_fn):
                await reload_fn()
        except Exception as exc:
            warnings.append(f"{engine.capabilities.display_name} 热重载失败：{type(exc).__name__}")
    return warnings

