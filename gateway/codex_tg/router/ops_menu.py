"""Operations, artifacts, tasks, config-sync, backup, diagnose, and update menu service."""
from __future__ import annotations

import asyncio
from pathlib import Path

from ..artifacts import ArtifactError
from ..diagnostics import diagnose
from ..storage import WorkspaceRecord, make_dm_workspace_key, make_topic_workspace_key
from ..ui.formatters import humanize_error
from ._ops_actions import (
    RETRYABLE_TASK_STATES,
    UpdateLauncher,
    default_update_launcher,
    execute_ops_confirm,
    render_files_list,
    render_task_detail,
    render_tasks_list,
    run_config_export,
    run_config_status,
    run_config_sync,
    run_start_update,
)
from .context import RouterContext
from .update_panel import update_preview


class OpsMenuService:
    """Pure-composition operational menus and callback handlers (<= 2 button layers)."""

    def __init__(
        self,
        ctx: RouterContext,
        *,
        update_launcher: UpdateLauncher | None = None,
    ) -> None:
        self.ctx = ctx
        self._update_launcher: UpdateLauncher = update_launcher or default_update_launcher

    async def show_files(
        self, chat_id: int, *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        rendered = await render_files_list(self.ctx, chat_id)
        if rendered is None:
            await self.ctx.send(chat_id, "暂无成品文件记录；可用 /sendfile <绝对路径> 手动发送。", topic_id=topic_id)
            return
        text, keyboard = rendered
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def handle_sendfile(
        self, workspace: WorkspaceRecord, chat_id: int, argument: str, *, topic_id: int | None = None
    ) -> None:
        raw_path = argument.strip().strip('"').strip("'")
        if not raw_path:
            await self.ctx.send(chat_id, "用法：/sendfile <VPS 绝对文件路径>", topic_id=topic_id)
            return
        try:
            record_id = await self.ctx.delivery.register_manual_file(
                Path(raw_path), chat_id, workspace_key=workspace.workspace_key, topic_id=topic_id
            )
        except (ArtifactError, OSError, ValueError) as exc:
            await self.ctx.send(
                chat_id, f"文件发送登记失败：{humanize_error(exc, self.ctx.sanitizer)}", topic_id=topic_id
            )
            return
        await self.ctx.send(
            chat_id, f"✓ 已加入后台发送队列（F{record_id}），不阻塞当前工作区任务。", topic_id=topic_id
        )

    async def _handle_file_resend(
        self, workspace: WorkspaceRecord, chat_id: int, artifact_id: int, *, topic_id: int | None = None
    ) -> None:
        item = await self.ctx.storage.artifacts.aget_artifact(artifact_id, chat_id)
        if item is None:
            await self.ctx.send(chat_id, f"未找到成品 F{artifact_id}。", topic_id=topic_id)
            return
        status = str(item.get("status") or "")
        if status in {"READY", "SENDING"}:
            await self.ctx.send(chat_id, f"文件 F{artifact_id} 已在发送队列中。", topic_id=topic_id)
            return
        if status == "UNKNOWN":
            token = self.ctx.register_confirm(
                kind="resend_file", chat_id=chat_id, workspace_key=workspace.workspace_key,
                topic_id=topic_id, payload={"artifact_id": artifact_id},
            )
            await self.ctx.send_keyboard(
                chat_id,
                f"文件 F{artifact_id}（{item['name']}）上次发送结果待确认，重发可能造成重复文件。\n确认重新发送？",
                [[{"text": "确认重发", "callback_data": f"ops:confirm:{token}"}, {"text": "取消", "callback_data": f"ops:cancel:{token}"}]],
                topic_id=topic_id,
            )
            return
        ok = await self.ctx.storage.artifacts.aresend_artifact(artifact_id, chat_id)
        if ok:
            self.ctx.delivery.notify_delivery_available()
            await self.ctx.send(chat_id, f"✓ 文件 F{artifact_id} 已加入重发队列。", topic_id=topic_id)
        else:
            await self.ctx.send(chat_id, f"文件 F{artifact_id} 当前状态不可重发。", topic_id=topic_id)

    def _task_workspace(self, chat_id: int, topic_id: int | None) -> str:
        if chat_id == self.ctx.config.allowed_chat_id and topic_id is None:
            return make_dm_workspace_key(chat_id)
        return make_topic_workspace_key(chat_id, topic_id or 0)

    async def show_tasks(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        if argument.strip():
            cleaned = argument.strip().lstrip("#")
            if not cleaned.isascii() or not cleaned.isdecimal() or len(cleaned) > 18:
                await self.ctx.send(chat_id, "用法：/tasks [任务ID]", topic_id=topic_id)
                return
            await self.show_task_detail(chat_id, int(cleaned), topic_id=topic_id)
            return
        rendered = await render_tasks_list(self.ctx, chat_id, self._task_workspace(chat_id, topic_id))
        if rendered is None:
            await self.ctx.send(chat_id, "暂无任务历史记录。", topic_id=topic_id)
            return
        text, keyboard = rendered
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def confirm_retry(
        self, workspace: WorkspaceRecord, chat_id: int, tid: int, *, topic_id: int | None
    ) -> None:
        row = await self.ctx.storage.tasks.atask(tid, chat_id)
        if not row or row.get("workspace_key") != workspace.workspace_key or row.get("status") not in RETRYABLE_TASK_STATES:
            await self.ctx.send(chat_id, "仅可重试当前工作区内失败或中断的任务。", topic_id=topic_id)
            return
        token = self.ctx.register_confirm(
            kind="retry_task", chat_id=chat_id, workspace_key=workspace.workspace_key,
            topic_id=topic_id, payload={"task_id": tid},
        )
        await self.ctx.send_keyboard(
            chat_id,
            f"重试任务 #{tid}？此前的操作可能已经部分完成，请先检查结果，避免重复执行。",
            [[{"text": "确认重试", "callback_data": f"ops:confirm:{token}"}, {"text": "取消", "callback_data": f"ops:cancel:{token}"}]],
            topic_id=topic_id,
        )

    async def show_task_detail(
        self, chat_id: int, task_id: int, *, topic_id: int | None = None
    ) -> None:
        rendered = await render_task_detail(self.ctx, chat_id, task_id, self._task_workspace(chat_id, topic_id))
        if rendered is None:
            await self.ctx.send(chat_id, f"未找到任务 #{task_id}。", topic_id=topic_id)
            return
        text, keyboard = rendered
        if keyboard:
            await self.ctx.send_keyboard(chat_id, text, keyboard, topic_id=topic_id)
        else:
            await self.ctx.send(chat_id, text, topic_id=topic_id)

    async def handle_task_card_callback(
        self, callback_id: str, data: str, chat_id: int, *, topic_id: int | None = None
    ) -> None:
        parts = data.split(":")
        if len(parts) != 3 or not parts[2].isascii() or not parts[2].isdecimal() or len(parts[2]) > 18:
            await self.ctx.answer_callback(callback_id, "无效的任务按钮", show_alert=True)
            return
        action, task_id = parts[1], int(parts[2])
        task = await self.ctx.storage.tasks.atask(task_id, chat_id)
        if not task or task["workspace_key"] != self._task_workspace(chat_id, topic_id):
            await self.ctx.answer_callback(callback_id, "当前工作区没有该任务。", show_alert=True)
            return
        if action == "detail":
            await self.ctx.answer_callback(callback_id)
            detail = self.ctx.scheduler.detail_for_task(task_id)
            if detail:
                await self.ctx.send(chat_id, detail, topic_id=topic_id)
            else:
                await self.show_task_detail(chat_id, task_id, topic_id=topic_id)
            return
        if action == "stop":
            stopped = await self.ctx.scheduler.stop_task(task_id)
            await self.ctx.answer_callback(
                callback_id, "已登记中断请求" if stopped else "该任务已不在运行", show_alert=not stopped
            )
            if stopped:
                await self.ctx.send(chat_id, f"已向任务 #{task_id} 发送优雅中断信号。", topic_id=topic_id)
            return
        await self.ctx.answer_callback(callback_id, "未知任务操作", show_alert=True)

    async def handle_syncconfig(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        action = argument.strip().lower()
        if not action:
            await self.ctx.send_or_edit_keyboard(
                chat_id,
                "🔄 Agent 配置模板同步\n支持三方合并保留本地定制、冲突交互裁决与脱敏导出。",
                [
                    [{"text": "立即同步合并", "callback_data": "sync:run"}, {"text": "配置状态", "callback_data": "sync:status"}],
                    [{"text": "脱敏导出", "callback_data": "sync:export"}],
                ],
                message_id=message_id,
                topic_id=topic_id,
            )
            return
        if action == "status":
            await run_config_status(self.ctx, chat_id, topic_id=topic_id)
        elif action == "export":
            await run_config_export(self.ctx, chat_id, topic_id=topic_id)
        elif action in {"run", "local", "template"}:
            await run_config_sync(self.ctx, chat_id, None if action == "run" else action, topic_id=topic_id)
        else:
            await self.ctx.send(chat_id, "用法：/syncconfig [status|export|local|template]", topic_id=topic_id)

    async def handle_backup(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        action = argument.strip().lower()
        if action == "create":
            await self._create_backup(chat_id, topic_id=topic_id)
            return
        backups = self.ctx.backups.list()
        if action == "list":
            msg = "暂无加密配置备份；可用 /backup create 创建。" if not backups else "🔐 加密配置备份列表：\n" + "\n".join(f"• {p.name}" for p in backups)
            await self.ctx.send(chat_id, msg, topic_id=topic_id)
            return
        lines = ["🔐 加密配置备份中心（AES-256-GCM）"]
        keyboard: list[list[dict[str, str]]] = [[{"text": "立即创建加密备份", "callback_data": "bkp:create"}]]
        if backups:
            lines.append("最近备份（点击进入二次确认恢复）：")
            for backup_path in backups[:5]:
                lines.append(f"• {backup_path.name}")
                keyboard.append([{"text": f"恢复 {backup_path.name[:28]}", "callback_data": f"bkp:restore:{backup_path.name}"}])
        else:
            lines.append("暂无历史备份。")
        await self.ctx.send_or_edit_keyboard(
            chat_id, "\n".join(lines), keyboard, message_id=message_id, topic_id=topic_id
        )

    async def _create_backup(self, chat_id: int, *, topic_id: int | None = None) -> None:
        try:
            created = await asyncio.to_thread(self.ctx.backups.create, "manual")
        except Exception as exc:
            await self.ctx.send(chat_id, f"创建备份失败：{humanize_error(exc, self.ctx.sanitizer)}", topic_id=topic_id)
            return
        await self.ctx.storage.tasks.aadd_event("BACKUP", f"Created {created.name}")
        await self.ctx.send(chat_id, f"✓ 加密配置备份已创建：{created.name}", topic_id=topic_id)

    async def handle_update(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        mode = argument.strip().lower()
        if mode in {"", "check"}:
            await self.ctx.send_or_edit_keyboard(
                chat_id,
                await update_preview(self.ctx),
                [
                    [{"text": "一键升级全部", "callback_data": "upd:all"}, {"text": "刷新版本", "callback_data": "upd:check"}],
                    [{"text": "更新 Gateway", "callback_data": "upd:normal"}, {"text": "强制重装 Gateway", "callback_data": "upd:force"}],
                    [{"text": "升级 Codex", "callback_data": "upd:codex"}, {"text": "升级 Claude", "callback_data": "upd:claude"}],
                ],
                message_id=message_id,
                topic_id=topic_id,
            )
            return
        await run_start_update(self.ctx, self._update_launcher, chat_id, mode, topic_id=topic_id)

    async def handle_diagnose(self, chat_id: int, *, topic_id: int | None = None) -> None:
        await self.ctx.send(chat_id, "🩺 正在后台运行一键诊断（不调用模型），完成后自动汇报…", topic_id=topic_id)

        async def _run() -> None:
            try:
                report, repairable = await diagnose(self.ctx)
                if repairable:
                    await self.ctx.send_keyboard(
                        chat_id, report, [[{"text": "修复目录权限", "callback_data": "ops:repair"}]], topic_id=topic_id
                    )
                else:
                    await self.ctx.send(chat_id, report, topic_id=topic_id)
            except Exception as exc:
                await self.ctx.send(chat_id, f"一键诊断失败：{humanize_error(exc, self.ctx.sanitizer)}", topic_id=topic_id)

        self.ctx.spawn_background(_run(), "diagnose")

    async def handle_callback(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        if data.startswith("sync:"):
            await self.ctx.answer_callback(callback_id)
            await self.handle_syncconfig(chat_id, data.split(":", 1)[1], topic_id=topic_id)
            return True
        if data.startswith("bkp:"):
            parts = data.split(":", 2)
            await self.ctx.answer_callback(callback_id)
            if len(parts) > 1 and parts[1] == "create":
                await self._create_backup(chat_id, topic_id=topic_id)
            elif len(parts) == 3 and parts[1] == "restore":
                tok = self.ctx.register_confirm(
                    kind="restore_backup", chat_id=chat_id, workspace_key=workspace.workspace_key,
                    topic_id=topic_id, payload={"name": parts[2]},
                )
                await self.ctx.send_keyboard(
                    chat_id,
                    f"确定恢复加密备份 `{parts[2]}`？恢复前会自动创建当前状态快照。",
                    [[{"text": "确认恢复", "callback_data": f"ops:confirm:{tok}"}, {"text": "取消", "callback_data": f"ops:cancel:{tok}"}]],
                    topic_id=topic_id,
                )
            return True
        if data.startswith("upd:"):
            if data == "upd:check":
                await self.ctx.answer_callback(callback_id, "正在检查版本")
                await self.handle_update(chat_id, "check", topic_id=topic_id, message_id=message_id)
                return True
            await self.ctx.answer_callback(callback_id, "正在校验并启动 updater…")
            await run_start_update(self.ctx, self._update_launcher, chat_id, data.split(":", 1)[1], topic_id=topic_id)
            return True
        if data.startswith("ops:"):
            return await self._handle_ops_cb(callback_id, data, workspace, chat_id, message_id, topic_id=topic_id)
        return False

    async def _handle_ops_cb(
        self, callback_id: str, data: str, workspace: WorkspaceRecord, chat_id: int, message_id: int, *, topic_id: int | None = None
    ) -> bool:
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        if action == "cancel":
            if arg:
                self.ctx.pop_confirm(arg)
            await self.ctx.answer_callback(callback_id, "已取消")
            await self.ctx.edit_keyboard(chat_id, message_id, "操作已取消。", [])
            return True
        if action == "file" and arg.isascii() and arg.isdecimal() and len(arg) <= 18:
            await self.ctx.answer_callback(callback_id)
            await self._handle_file_resend(workspace, chat_id, int(arg), topic_id=topic_id)
            return True
        if action == "task" and arg.isascii() and arg.isdecimal() and len(arg) <= 18:
            await self.ctx.answer_callback(callback_id)
            await self.show_task_detail(chat_id, int(arg), topic_id=topic_id)
            return True
        if action == "retry" and arg.isascii() and arg.isdecimal() and len(arg) <= 18:
            await self.ctx.answer_callback(callback_id)
            await self.confirm_retry(workspace, chat_id, int(arg), topic_id=topic_id)
            return True
        if action == "repair":
            tok = self.ctx.register_confirm(
                kind="repair_dirs", chat_id=chat_id, workspace_key=workspace.workspace_key, topic_id=topic_id, payload={}
            )
            await self.ctx.answer_callback(callback_id)
            await self.ctx.send_keyboard(
                chat_id,
                "确定修复 Gateway 运行目录（上传/日志/交付仓库）权限为 0700？",
                [[{"text": "确认修复", "callback_data": f"ops:confirm:{tok}"}, {"text": "取消", "callback_data": f"ops:cancel:{tok}"}]],
                topic_id=topic_id,
            )
            return True
        if action == "confirm" and arg:
            await execute_ops_confirm(self.ctx, callback_id, arg, workspace, chat_id, message_id, topic_id=topic_id)
            return True
        await self.ctx.answer_callback(callback_id, "未知运维操作", show_alert=True)
        return True


__all__ = ["OpsMenuService", "UpdateLauncher"]
