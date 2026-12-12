"""CallbackRouter for all <= 2-level inline button interactions."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from ..storage import WorkspaceRecord
from ..ui.formatters import format_short_id, humanize_error
from .commands import CommandRouter
from .context import RouterContext
from .menus import OpsMenuService, SettingsMenuService


class CallbackRouter:
    """Pure-composition Telegram inline callback query router."""

    def __init__(
        self,
        ctx: RouterContext,
        settings_menu: SettingsMenuService,
        ops_menu: OpsMenuService,
        command_router: CommandRouter,
    ) -> None:
        self.ctx = ctx
        self.settings_menu = settings_menu
        self.ops_menu = ops_menu
        self.command_router = command_router

    async def handle(
        self,
        query: Mapping[str, Any],
        workspace: WorkspaceRecord,
        *,
        chat_id: int,
        topic_id: int | None,
        sender_id: int,
    ) -> None:
        callback_id = str(query.get("id") or "")
        data = str(query.get("data") or "").strip()
        msg_obj = query.get("message")
        message_id = (
            int(msg_obj["message_id"])
            if isinstance(msg_obj, Mapping) and msg_obj.get("message_id") is not None
            else 0
        )

        if not data:
            await self.ctx.answer_callback(callback_id, "无效按钮", show_alert=True)
            return

        if await self.settings_menu.handle_callback(
            callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
        ):
            return

        if await self.ops_menu.handle_callback(
            callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
        ):
            return

        if data in {"ctx:refresh", "ctx:compact"}:
            await self.ctx.answer_callback(callback_id)
            if data == "ctx:compact":
                await self.command_router._cmd_compact(workspace, chat_id, topic_id=topic_id)
            else:
                await self.command_router.show_context(workspace, chat_id, topic_id=topic_id, message_id=message_id)
            return

        if data.startswith("task:"):
            await self.ops_menu.handle_task_card_callback(
                callback_id, data, chat_id, topic_id=topic_id
            )
            return

        if data.startswith("steer:"):
            await self._handle_steer_fallback(
                callback_id, data, workspace, chat_id, message_id, sender_id, topic_id=topic_id
            )
            return

        if data.startswith("goal:"):
            await self._handle_goal_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
            return

        if data.startswith("q:"):
            await self._handle_queue_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
            return

        if data.startswith("sess:"):
            await self._handle_session_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
            return

        await self.ctx.answer_callback(
            callback_id, "该按钮已过期或不支持，请重新打开菜单。", show_alert=True
        )

    async def _handle_steer_fallback(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        sender_id: int,
        *,
        topic_id: int | None = None,
    ) -> None:
        parts = data.split(":", 2)
        if len(parts) != 3 or parts[1] not in {"queue", "rerun"}:
            await self.ctx.answer_callback(callback_id, "无效纠偏按钮", show_alert=True)
            return
        action: Literal["queue", "rerun"] = "rerun" if parts[1] == "rerun" else "queue"
        token = parts[2]
        applied = await self.ctx.scheduler.apply_steer_fallback(
            token,
            action,
            user_id=sender_id,
            chat_id=chat_id,
            workspace_key=workspace.workspace_key,
        )
        await self.ctx.answer_callback(
            callback_id,
            "已处理" if applied.applied else applied.detail,
            show_alert=not applied.applied,
        )
        prefix = "✓ " if applied.applied else "⚠️ "
        if message_id:
            await self.ctx.edit_keyboard(chat_id, message_id, prefix + applied.detail, [])
        else:
            await self.ctx.send(chat_id, prefix + applied.detail, topic_id=topic_id)

    async def _handle_goal_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> None:
        action = data.split(":", 1)[1]
        if action == "pause":
            msg = await self.command_router.pause_workspace_goal(workspace)
        elif action == "clear":
            msg = await self.command_router.clear_workspace_goal(workspace)
        else:
            await self.ctx.answer_callback(callback_id, "未知 Goal 操作", show_alert=True)
            return
        await self.ctx.answer_callback(callback_id, msg)
        if message_id:
            await self.ctx.edit_keyboard(chat_id, message_id, msg, [])
        else:
            await self.ctx.send(chat_id, msg, topic_id=topic_id)

    async def _handle_queue_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> None:
        action = data.split(":", 1)[1]
        if action == "clear":
            count = await self.command_router.clear_queue(workspace)
            await self.ctx.answer_callback(callback_id, f"已清空 {count} 个等待任务")
            await self.command_router.show_queue(
                workspace,
                chat_id,
                topic_id=topic_id,
                message_id=message_id or None,
            )
            return
        if action == "refresh":
            await self.ctx.answer_callback(callback_id, "已刷新")
            await self.command_router.show_queue(
                workspace,
                chat_id,
                topic_id=topic_id,
                message_id=message_id or None,
            )
            return
        await self.ctx.answer_callback(callback_id, "未知队列操作", show_alert=True)

    async def _handle_session_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> None:
        parts = data.split(":", 2)
        if len(parts) != 3:
            await self.ctx.answer_callback(callback_id, "无效会话按钮", show_alert=True)
            return
        action, arg = parts[1], parts[2]
        if action == "page" and arg.isdigit():
            await self.ctx.answer_callback(callback_id)
            await self.command_router.show_sessions(
                workspace,
                chat_id,
                page=int(arg),
                topic_id=topic_id,
                message_id=message_id or None,
            )
            return
        if action == "sel" and arg.strip():
            if self.ctx.is_workspace_busy(workspace.workspace_key):
                await self.ctx.answer_callback(
                    callback_id, "当前工作区有运行中或排队任务，暂时不能切换会话。", show_alert=True
                )
                return
            dev_inst, _ = self.ctx.developer_instructions_for(workspace.engine)
            try:
                updated, handle = await self.ctx.workspace_manager.select_session(
                    workspace, arg.strip(), self.ctx.registry, developer_instructions=dev_inst
                )
            except Exception as exc:
                await self.ctx.answer_callback(
                    callback_id, humanize_error(exc, self.ctx.sanitizer)[:160], show_alert=True
                )
                return
            eng = self.ctx.registry.require(updated.engine)
            msg = f"✓ 已切换至 {eng.capabilities.display_name} 历史会话：{format_short_id(handle.session_id)}"
            await self.ctx.answer_callback(callback_id, "已切换历史会话")
            if message_id:
                await self.ctx.edit_keyboard(chat_id, message_id, msg, [])
            else:
                await self.ctx.send(chat_id, msg, topic_id=topic_id)
            return
        await self.ctx.answer_callback(callback_id, "未知会话操作", show_alert=True)


__all__ = ["CallbackRouter"]
