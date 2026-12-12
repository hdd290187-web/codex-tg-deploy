"""CommandRouter and streamlined v3.0 command registry (<= 15 Telegram menu commands)."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..artifacts import validate_directory
from ..context_history import recent_compactions
from ..engine.protocol import AttachmentRef, CompactOutcome, SteerOutcome
from ..storage import WorkspaceRecord
from ..ui.formatters import (
    format_goal_summary,
    format_short_id,
    format_token_usage,
    humanize_error,
    truncate_line,
)
from ._command_helpers import (
    clear_workspace_goal,
    parse_goal_arguments,
    pause_workspace_goal,
    render_status_text,
)
from .context import (
    SUPPORTED_COMMANDS,
    TELEGRAM_MENU_COMMANDS,
    RouterContext,
    extract_command,
)
from .menus import OpsMenuService, SettingsMenuService

_COMPACT_HEADLINES: dict[CompactOutcome, str] = {
    CompactOutcome.COMPACTED: "🗜️ 上下文压缩完成",
    CompactOutcome.AUTO_MANAGED: "自动压缩由引擎管理",
    CompactOutcome.NOOP: "🗜️ 当前会话无需压缩",
    CompactOutcome.UNSUPPORTED: "🗜️ 当前引擎不支持手动压缩",
    CompactOutcome.FAILED: "🗜️ 上下文压缩失败",
}

_START_GUIDE = (
    "直接发消息开始任务。回复进度卡片可补充指令。\n\n"
    "会话\n/new 新建 · /sessions 切换 · /cd 目录\n"
    "/models 模型与能力 · /context 用量与历史 · /compact 压缩\n\n"
    "任务\n/goal 目标 · /steer 补充指令 · /stop 停止\n"
    "/queue 队列 · /tasks 记录 · /retry 任务编号\n\n"
    "文件\n/batch 收集 · /run 提交 · /cancel 取消\n"
    "/files 成品 · /sendfile 绝对路径\n\n"
    "管理\n/status 状态 · /settings 设置 · /bindgroup 绑定群组\n"
    "/diagnose 诊断 · /backup 备份 · /syncconfig 同步模板 · /update 更新"
)


class CommandRouter:
    """Pure-composition slash-command router for v3.0 (zero legacy aliases)."""

    def __init__(
        self,
        ctx: RouterContext,
        settings_menu: SettingsMenuService,
        ops_menu: OpsMenuService,
    ) -> None:
        self.ctx = ctx
        self.settings_menu = settings_menu
        self.ops_menu = ops_menu

    async def handle(
        self,
        message: Mapping[str, Any],
        workspace: WorkspaceRecord,
        *,
        chat_id: int,
        topic_id: int | None,
        chat_type: str,
        sender_id: int,
    ) -> None:
        raw_text = str(message.get("text") or message.get("caption") or "").strip()
        cmd, arg = extract_command(raw_text)
        if cmd not in SUPPORTED_COMMANDS:
            await self.ctx.send(
                chat_id,
                "不支持的命令。用 /help 或 /start 查看全部命令，/settings 调整设置。",
                topic_id=topic_id,
            )
            return

        if cmd in {"/start", "/help"}:
            await self.ctx.send(chat_id, f"Codex TG v{self.ctx.config.version}\n{_START_GUIDE}", topic_id=topic_id)
        elif cmd == "/models":
            await self.settings_menu.show_model_panel(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/context":
            await self.show_context(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/retry":
            raw_id = arg.removeprefix("#")
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
                await self.ctx.send(chat_id, "用法：/retry 任务编号，例如 /retry 42。用 /tasks 查看编号。", topic_id=topic_id)
                return
            await self.ops_menu.confirm_retry(workspace, chat_id, int(raw_id), topic_id=topic_id)
        elif cmd == "/goal":
            await self._cmd_goal(workspace, chat_id, arg, sender_id, topic_id=topic_id)
        elif cmd == "/steer":
            await self._cmd_steer(workspace, chat_id, arg, sender_id, topic_id=topic_id)
        elif cmd == "/stop":
            await self._cmd_stop(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/compact":
            await self._cmd_compact(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/new":
            await self._cmd_new(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/sessions":
            await self.show_sessions(workspace, chat_id, page=0, topic_id=topic_id)
        elif cmd == "/cd":
            await self._cmd_cd(workspace, chat_id, arg, topic_id=topic_id)
        elif cmd == "/queue":
            await self._cmd_queue(workspace, chat_id, arg, topic_id=topic_id)
        elif cmd == "/status":
            await self.ctx.send(chat_id, await render_status_text(self.ctx, workspace), topic_id=topic_id)
        elif cmd == "/settings":
            await self.settings_menu.show_home(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/syncconfig":
            await self.ops_menu.handle_syncconfig(chat_id, arg, topic_id=topic_id)
        elif cmd == "/update":
            await self.ops_menu.handle_update(chat_id, arg, topic_id=topic_id)
        elif cmd == "/files":
            await self.ops_menu.show_files(chat_id, topic_id=topic_id)
        elif cmd == "/sendfile":
            await self.ops_menu.handle_sendfile(workspace, chat_id, arg, topic_id=topic_id)
        elif cmd == "/tasks":
            await self.ops_menu.show_tasks(chat_id, arg, topic_id=topic_id)
        elif cmd == "/diagnose":
            await self.ops_menu.handle_diagnose(chat_id, topic_id=topic_id)
        elif cmd == "/backup":
            await self.ops_menu.handle_backup(chat_id, arg, topic_id=topic_id)
        elif cmd == "/bindgroup":
            await self._cmd_bindgroup(message, chat_id, chat_type, sender_id, arg, topic_id=topic_id)
        elif cmd == "/cancel":
            cleared = self.ctx.pending_inputs.clear(workspace.workspace_key)
            await self.ctx.send(
                chat_id,
                "✓ 已取消当前配置输入。" if cleared else "当前没有待提交批次或配置输入。",
                topic_id=topic_id,
            )
        elif cmd in {"/batch", "/run"} and self.ctx.batches is not None:
            await self.ctx.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id)

    async def pause_workspace_goal(self, workspace: WorkspaceRecord) -> str:
        return await pause_workspace_goal(self.ctx, workspace)

    async def clear_workspace_goal(self, workspace: WorkspaceRecord) -> str:
        return await clear_workspace_goal(self.ctx, workspace)

    async def _cmd_goal(
        self, workspace: WorkspaceRecord, chat_id: int, arg: str, sender_id: int, *, topic_id: int | None = None
    ) -> None:
        cleaned = arg.strip()
        if not cleaned:
            goal = await self.ctx.storage.goals.aget_active_goal_for_workspace(
                workspace.workspace_key, include_paused=True
            )
            if goal is None:
                await self.ctx.send(
                    chat_id,
                    "当前工作区没有活跃或暂停中的 Goal。\n"
                    "用法：/goal <目标描述> [--max-turns N] [--token-budget N] [--max-budget-usd X]",
                    topic_id=topic_id,
                )
                return
            await self.ctx.send_keyboard(
                chat_id,
                format_goal_summary(goal, sanitizer=self.ctx.sanitizer),
                [[{"text": "暂停 Goal", "callback_data": "goal:pause"}, {"text": "清除 Goal", "callback_data": "goal:clear"}]],
                topic_id=topic_id,
            )
            return
        lowered = cleaned.lower()
        if lowered == "pause":
            await self.ctx.send(chat_id, await self.pause_workspace_goal(workspace), topic_id=topic_id)
            return
        if lowered == "clear":
            await self.ctx.send(chat_id, await self.clear_workspace_goal(workspace), topic_id=topic_id)
            return
        try:
            spec = parse_goal_arguments(cleaned)
        except ValueError as exc:
            await self.ctx.send(chat_id, f"Goal 参数错误：{exc}", topic_id=topic_id)
            return
        try:
            validate_directory(workspace.cwd)
        except (ValueError, OSError):
            await self.ctx.send(chat_id, "当前工作区目录无效，请先使用 /cd 切换到有效目录。", topic_id=topic_id)
            return
        ep = self.ctx.endpoint_for(workspace.engine)
        if not ep.get("base_url") or not ep.get("api_key"):
            await self.ctx.send(chat_id, "当前引擎尚未配置中转站凭据，请先在 /settings 中配置。", topic_id=topic_id)
            return
        submitted = await self.ctx.scheduler.submit_goal(workspace, user_id=sender_id, goal_spec=spec)
        queue_note = f"（排队第 {submitted.queue_position} 位）" if (submitted.queued_behind_active or submitted.queue_position > 1) else ""
        await self.ctx.send(
            chat_id, f"🎯 已启动长任务 Goal #{submitted.task_id}{queue_note}：{truncate_line(spec.objective, 140)}", topic_id=topic_id
        )

    async def _cmd_steer(
        self, workspace: WorkspaceRecord, chat_id: int, arg: str, sender_id: int, *, topic_id: int | None = None
    ) -> None:
        if not arg:
            await self.ctx.send(chat_id, "用法：/steer <纠偏指令>，或直接回复正在运行的任务进度卡片。", topic_id=topic_id)
            return
        await self.dispatch_steer(workspace.workspace_key, chat_id, sender_id, arg, topic_id=topic_id)

    async def dispatch_steer(
        self,
        workspace_key: str,
        chat_id: int,
        sender_id: int,
        instruction: str,
        *,
        attachments: Sequence[AttachmentRef] = (),
        topic_id: int | None = None,
    ) -> None:
        result = await self.ctx.scheduler.steer(
            workspace_key, instruction, attachments=attachments, user_id=sender_id
        )
        if result.outcome == SteerOutcome.INJECTED:
            await self.ctx.send(chat_id, "✓ 已将纠偏指令实时注入运行中任务。", topic_id=topic_id)
            return
        if result.outcome == SteerOutcome.NO_ACTIVE_TURN:
            await self.ctx.send(chat_id, result.detail, topic_id=topic_id)
            return
        reason = (
            humanize_error(result.detail, self.ctx.sanitizer)
            if result.outcome == SteerOutcome.FAILED
            else self.ctx.sanitizer.sanitize(result.detail)
        ) or "当前运行任务暂不支持实时纠偏注入"
        if result.fallback_token:
            await self.ctx.send_keyboard(
                chat_id,
                f"⚠️ 无法实时注入纠偏：{reason}\n请选择后续处理方式：",
                [[
                    {"text": "加入队列", "callback_data": f"steer:queue:{result.fallback_token}"},
                    {"text": "中断并重跑", "callback_data": f"steer:rerun:{result.fallback_token}"},
                ]],
                topic_id=topic_id,
            )
            return
        await self.ctx.send(chat_id, f"⚠️ 无法实时注入纠偏：{reason}", topic_id=topic_id)

    async def _cmd_stop(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        stopped = await self.ctx.scheduler.stop_workspace(workspace.workspace_key)
        await self.ctx.send(
            chat_id,
            "⏹️ 已登记中断请求，正在优雅停止当前工作区任务。" if stopped else "当前工作区没有正在执行的任务。",
            topic_id=topic_id,
        )

    async def show_context(
        self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None, message_id: int | None = None
    ) -> None:
        usage = self.ctx.workspace_usage_for_engine(workspace, workspace.engine)
        records = await recent_compactions(self.ctx.storage, workspace.workspace_key, workspace.engine)
        lines = [
            f"上下文 · {workspace.engine} · {workspace.model or '默认'}",
            format_token_usage(usage),
        ]
        if usage and usage.context_window:
            lines.append(f"剩余约 {max(0, usage.context_window - usage.effective_total_tokens):,} tokens")
        lines.extend(["", "本工作区最近压缩记录", *(records or ["暂无已完成的压缩"])])
        await self.ctx.send_or_edit_keyboard(
            chat_id, "\n".join(lines),
            [[{"text": "刷新用量", "callback_data": "ctx:refresh"}, {"text": "压缩上下文", "callback_data": "ctx:compact"}]],
            topic_id=topic_id, message_id=message_id,
        )

    async def _cmd_compact(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        dispatch = await self.ctx.scheduler.request_compact(workspace.workspace_key)
        if dispatch.deferred or dispatch.result is None:
            await self.ctx.send(chat_id, f"🗜️ {dispatch.detail}", topic_id=topic_id)
            return
        res = dispatch.result
        lines = [_COMPACT_HEADLINES.get(res.outcome, "🗜️ 上下文压缩结果"), self.ctx.sanitizer.sanitize(res.detail)]
        if res.auto_compact_enabled is not None:
            lines.append(f"自动压缩：{'已开启' if res.auto_compact_enabled else '已关闭'}")
        if res.usage is not None:
            lines.append(f"实时上下文占用：{format_token_usage(res.usage)}")
        await self.ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)

    async def _cmd_new(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        if self.ctx.is_workspace_busy(workspace.workspace_key):
            await self.ctx.send(chat_id, "当前工作区有运行中或排队任务，请先完成、/stop 或 /queue clear。", topic_id=topic_id)
            return
        dev_inst, _ = self.ctx.developer_instructions_for(workspace.engine)
        try:
            updated, handle = await self.ctx.workspace_manager.create_fresh_session(
                workspace, self.ctx.registry, developer_instructions=dev_inst
            )
        except Exception as exc:
            await self.ctx.send(chat_id, f"新建会话失败：{humanize_error(exc, self.ctx.sanitizer)}", topic_id=topic_id)
            return
        eng = self.ctx.registry.require(updated.engine)
        await self.ctx.send(
            chat_id, f"✓ 已为当前工作区创建新的 {eng.capabilities.display_name} 会话：{format_short_id(handle.session_id)}。", topic_id=topic_id
        )

    async def show_sessions(
        self, workspace: WorkspaceRecord, chat_id: int, *, page: int = 0, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        if self.ctx.is_workspace_busy(workspace.workspace_key):
            await self.ctx.send(chat_id, "当前工作区有运行中或排队任务，暂时不能切换会话。", topic_id=topic_id)
            return
        engine = self.ctx.registry.require(workspace.engine)
        list_fn = getattr(engine, "list_sessions", None)
        page_data: dict[str, Any] = (
            await list_fn(page=page, limit=8)
            if callable(list_fn)
            else {"items": [], "page": 0, "has_previous": False, "has_next": False}
        )
        items = list(page_data.get("items") or [])
        cur_page = int(page_data.get("page") or 0)
        if not items:
            await self.ctx.send_or_edit_keyboard(
                chat_id, f"没有可恢复的 {engine.capabilities.display_name} 历史会话。", [], message_id=message_id, topic_id=topic_id
            )
            return
        keyboard: list[list[dict[str, str]]] = []
        for item in items:
            sid = str(item.get("id") or "")
            if not sid:
                continue
            marker = "✓ " if sid == workspace.session_id else ""
            title = truncate_line(self.ctx.sanitizer.sanitize(str(item.get("title") or "未命名会话")), 40)
            ts = int(item.get("updated_at") or 0)
            date_str = datetime.fromtimestamp(ts, timezone.utc).strftime("%m-%d") if ts else "--"
            keyboard.append([{"text": f"{marker}{date_str} · {title}"[:64], "callback_data": f"sess:sel:{sid}"[:64]}])
        nav: list[dict[str, str]] = []
        if page_data.get("has_previous"):
            nav.append({"text": "上一页", "callback_data": f"sess:page:{max(0, cur_page - 1)}"})
        if page_data.get("has_next"):
            nav.append({"text": "下一页", "callback_data": f"sess:page:{cur_page + 1}"})
        if nav:
            keyboard.append(nav)
        await self.ctx.send_or_edit_keyboard(
            chat_id, f"🗂️ 选择 {engine.capabilities.display_name} 历史会话（第 {cur_page + 1} 页）", keyboard, message_id=message_id, topic_id=topic_id
        )

    async def _cmd_cd(self, workspace: WorkspaceRecord, chat_id: int, arg: str, *, topic_id: int | None = None) -> None:
        run = self.ctx.scheduler.active_run(workspace.workspace_key)
        if not arg:
            valid = Path(workspace.cwd).is_dir()
            lines = [
                f"📁 当前工作目录：{workspace.cwd}（{'有效' if valid else '不可访问'}）",
                f"隔离模式：{'私聊按目录自动隔离上下文' if workspace.mode == 'dm' else f'群组 Topic #{workspace.topic_id or 0} 独立目录'}",
            ]
            if run is not None:
                lines.append(f"运行中任务 #{run.task_id} 目录：{run.cwd}")
            await self.ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)
            return
        try:
            updated = self.ctx.workspace_manager.change_directory(workspace.workspace_key, arg)
        except (ValueError, OSError) as exc:
            await self.ctx.send(chat_id, f"切换目录失败：{humanize_error(exc, self.ctx.sanitizer)}", topic_id=topic_id)
            return
        session_note = f"已恢复该目录历史会话（{format_short_id(updated.session_id)}）" if updated.session_id else "新目录将在下次任务自动创建独立会话"
        run_note = f"\n运行中任务 #{run.task_id} 不受影响，仍继续在 {run.cwd} 执行。" if run else ""
        await self.ctx.send(chat_id, f"✓ 工作目录已切换至：{updated.cwd}\n{session_note}。{run_note}", topic_id=topic_id)

    async def show_queue(
        self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        queued = await self.ctx.storage.tasks.aqueued_tasks(10, workspace_key=workspace.workspace_key)
        total = await self.ctx.storage.tasks.aqueue_count(workspace_key=workspace.workspace_key)
        if not queued:
            text = "📥 当前工作区等待队列：0 个任务"
        else:
            lines = [
                f"{idx}. #{item.get('thread_task_number') or item['id']} {truncate_line(str(item.get('text') or ''), 90)}"
                for idx, item in enumerate(queued, start=1)
            ]
            extra = f"\n… 另有 {total - len(queued)} 个任务" if total > len(queued) else ""
            text = f"📥 当前工作区等待队列（共 {total} 个）\n" + "\n".join(lines) + extra
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, [[{"text": "清空等待队列", "callback_data": "q:clear"}, {"text": "刷新", "callback_data": "q:refresh"}]],
            message_id=message_id, topic_id=topic_id,
        )

    async def clear_queue(self, workspace: WorkspaceRecord) -> int:
        count = await self.ctx.storage.tasks.aclear_queue(workspace_key=workspace.workspace_key)
        retained = self.ctx.storage.tasks.codex_prompt_references()
        rev = self.ctx.prompt_state().revision
        if rev:
            retained.add(rev)
        self.ctx.prompt_store.prune(retained)
        return count

    async def _cmd_queue(self, workspace: WorkspaceRecord, chat_id: int, arg: str, *, topic_id: int | None = None) -> None:
        if arg.strip().lower() == "clear":
            count = await self.clear_queue(workspace)
            await self.ctx.send(chat_id, f"✓ 已清空当前工作区 {count} 个等待任务；正在运行的任务不受影响。", topic_id=topic_id)
            return
        await self.show_queue(workspace, chat_id, topic_id=topic_id)

    async def handle_bindgroup_bootstrap(
        self,
        message: Mapping[str, Any],
        *,
        chat_id: int,
        chat_type: str,
        sender_id: int,
        topic_id: int | None = None,
    ) -> None:
        """Handle /bindgroup in an unbound group without prematurely creating a workspace row."""
        raw_text = str(message.get("text") or message.get("caption") or "").strip()
        _, arg = extract_command(raw_text)
        await self._cmd_bindgroup(message, chat_id, chat_type, sender_id, arg, topic_id=topic_id)

    async def _cmd_bindgroup(
        self, message: Mapping[str, Any], chat_id: int, chat_type: str, sender_id: int, arg: str, *, topic_id: int | None = None
    ) -> None:
        if chat_type == "private":
            groups = self.ctx.workspace_manager.list_authorized_groups(active_only=True)
            await self.ctx.send(
                chat_id,
                f"当前已授权私密群组：{len(groups)} 个。\n"
                "绑定方法：将 Bot 加入私密超级群并开启 Topics（话题）功能，然后由管理员在该群内发送 /bindgroup 即可绑定。\n"
                "已绑定群组可在 /settings -> 群组 Topics 中查看或解绑。",
                topic_id=topic_id,
            )
            return
        if arg.strip().lower() == "unbind":
            removed = self.ctx.workspace_manager.unbind_group(chat_id)
            await self.ctx.send(
                chat_id, "✓ 已解绑本群授权；后续本群消息将被忽略。" if removed else "本群当前未在授权列表中。", topic_id=topic_id
            )
            return
        chat_obj = message.get("chat")
        title = str(chat_obj.get("title") or "") if isinstance(chat_obj, Mapping) else ""
        try:
            record = self.ctx.workspace_manager.bind_group(chat_id, sender_id, title=title)
        except PermissionError as exc:
            await self.ctx.send(chat_id, str(exc), topic_id=topic_id)
            return
        await self.ctx.send(
            chat_id,
            f"✓ 已授权私密群组「{record.title or record.chat_id}」（`{record.chat_id}`）。\n"
            "每个 Topic 将自动获得独立目录与会话，支持多 Topic 并发执行；可在 /settings 中查看或解绑。",
            topic_id=topic_id,
        )


__all__ = [
    "CommandRouter",
    "SUPPORTED_COMMANDS",
    "TELEGRAM_MENU_COMMANDS",
    "parse_goal_arguments",
]
