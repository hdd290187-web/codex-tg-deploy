"""CallbackRouter for all <= 2-level inline button interactions."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from ..i18n import t
from ..storage import WorkspaceRecord
from ..ui.formatters import format_short_id, humanize_error
from .commands import CommandRouter
from .context import RouterContext, extract_topic_id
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

        sender = query.get("from")
        chat = msg_obj.get("chat") if isinstance(msg_obj, Mapping) else None
        if (
            not data
            or len(data.encode("utf-8")) > 64
            or sender_id != self.ctx.config.allowed_user_id
            or (isinstance(sender, Mapping) and sender.get("id") != sender_id)
            or (isinstance(chat, Mapping) and chat.get("id") != chat_id)
            or (isinstance(msg_obj, Mapping) and (extract_topic_id(msg_obj) or 0) != (topic_id or 0))
            or (workspace.mode == "dm" and chat_id != self.ctx.config.allowed_chat_id)
            or (workspace.mode == "topic" and not self.ctx.workspace_manager.is_group_authorized(chat_id))
        ):
            await self.ctx.answer_callback(callback_id, t("callback.invalid"), show_alert=True)
            return
        if workspace.mode != "dm" and data.startswith(("sync:", "bkp:", "upd:", "ops:repair")):
            await self.ctx.answer_callback(callback_id, t("endpoint.private"), show_alert=True)
            return
        if chat_id != workspace.chat_id or (topic_id or 0) != (workspace.topic_id or 0):
            await self.ctx.answer_callback(callback_id, t("callback.invalid"), show_alert=True)
            return

        current = self.ctx.workspace_manager.get_workspace(workspace.workspace_key)
        if current is None or (current.chat_id, current.topic_id, current.mode) != (
            workspace.chat_id,
            workspace.topic_id,
            workspace.mode,
        ):
            await self.ctx.answer_callback(callback_id, t("callback.expired"), show_alert=True)
            return
        workspace = current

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

        await self.ctx.answer_callback(callback_id, t("callback.expired"), show_alert=True)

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
            await self.ctx.answer_callback(callback_id, t("steer.invalid"), show_alert=True)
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
            t("common.applied") if applied.applied else applied.detail,
            show_alert=not applied.applied,
        )
        prefix = "✓ " if applied.applied else "⚠️ "
        if message_id:
            await self.ctx.edit_keyboard(chat_id, message_id, prefix + applied.detail, [])
        else:
            await self.ctx.send(chat_id, prefix + applied.detail, topic_id=topic_id)

    async def _request_clear(
        self,
        callback_id: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        topic_id: int | None,
        message_id: int,
        prefix: str,
        target: object,
        text: str,
    ) -> None:
        kind = f"clear_{prefix}"
        self.ctx.cancel_confirmations(kind, workspace.workspace_key)
        token = self.ctx.register_confirm(
            kind=kind,
            chat_id=chat_id,
            workspace_key=workspace.workspace_key,
            topic_id=topic_id,
            payload={"target": target},
            ttl_seconds=120,
        )
        await self.ctx.answer_callback(callback_id)
        await self.ctx.send_or_edit_keyboard(
            chat_id,
            text,
            [
                [
                    {"text": t("button.confirm_clear"), "callback_data": f"{prefix}:confirm:{token}"},
                    {"text": t("button.cancel"), "callback_data": f"ops:cancel:{token}"},
                ]
            ],
            topic_id=topic_id,
            message_id=message_id or None,
        )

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
            goal = await self.ctx.storage.goals.aget_active_goal_for_workspace(
                workspace.workspace_key, include_paused=True
            )
            run = self.ctx.scheduler.active_run(workspace.workspace_key)
            if run is not None and run.kind != "goal":
                run = None
            if goal is not None or run is not None:
                target = (goal.goal_id if goal else "", goal.session_id if goal else "", run.task_id if run else None)
                objective = goal.objective if goal else (run.prompt if run else "")
                await self._request_clear(
                    callback_id,
                    workspace,
                    chat_id,
                    topic_id,
                    message_id,
                    "goal",
                    target,
                    t("goal.confirm_clear", objective=self.ctx.sanitizer.preview(objective, 140)),
                )
                return
            msg = t("goal.none_to_clear")
        elif action.startswith("confirm:"):
            entry = self.ctx.pop_confirm(
                action.partition(":")[2],
                workspace_key=workspace.workspace_key,
                chat_id=chat_id,
                topic_id=topic_id,
                kinds=("clear_goal",),
            )
            if entry is None:
                await self.ctx.answer_callback(callback_id, t("confirm.expired"), show_alert=True)
                return
            msg = await self.command_router.clear_workspace_goal(workspace, expected_goal=entry.payload["target"])
        else:
            await self.ctx.answer_callback(callback_id, t("goal.unknown"), show_alert=True)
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
        if action == "clear" or action.startswith("confirm:"):
            if action == "clear":
                count, latest = await self.command_router.queue_snapshot(workspace)
                if count:
                    await self._request_clear(
                        callback_id,
                        workspace,
                        chat_id,
                        topic_id,
                        message_id,
                        "q",
                        latest,
                        t("queue.confirm_clear", count=count),
                    )
                    return
            else:
                entry = self.ctx.pop_confirm(
                    action.partition(":")[2],
                    workspace_key=workspace.workspace_key,
                    chat_id=chat_id,
                    topic_id=topic_id,
                    kinds=("clear_q",),
                )
                if entry is None:
                    await self.ctx.answer_callback(callback_id, t("confirm.expired"), show_alert=True)
                    return
                count = await self.command_router.clear_queue(workspace, confirmed_through=entry.payload["target"])
            await self.ctx.answer_callback(callback_id, t("queue.cleared_count", count=count))
            await self.command_router.show_queue(
                workspace,
                chat_id,
                topic_id=topic_id,
                message_id=message_id or None,
            )
            return
        if action == "refresh":
            await self.ctx.answer_callback(callback_id, t("common.refreshed"))
            await self.command_router.show_queue(
                workspace,
                chat_id,
                topic_id=topic_id,
                message_id=message_id or None,
            )
            return
        await self.ctx.answer_callback(callback_id, t("queue.unknown"), show_alert=True)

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
            await self.ctx.answer_callback(callback_id, t("sessions.invalid"), show_alert=True)
            return
        action, arg = parts[1], parts[2]
        if action == "ref":
            entry = self.ctx.pop_confirm(
                arg, workspace_key=workspace.workspace_key, chat_id=chat_id, topic_id=topic_id, kinds=("session",)
            )
            if (
                entry is None
                or entry.kind != "session"
                or entry.payload["engine"] != workspace.engine
                or entry.payload["cwd"] != workspace.cwd
            ):
                await self.ctx.answer_callback(callback_id, t("callback.expired"), show_alert=True)
                return
            action, arg = "sel", str(entry.payload["session_id"])
        if action == "page" and arg.isascii() and arg.isdecimal() and len(arg) <= 8:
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
                await self.ctx.answer_callback(callback_id, t("sessions.busy"), show_alert=True)
                return
            if arg.strip() not in await self.ctx.visible_session_ids(workspace, {arg.strip()}):
                await self.ctx.answer_callback(callback_id, t("sessions.not_here"), show_alert=True)
                return
            dev_inst, _ = self.ctx.developer_instructions_for(workspace.engine)
            try:
                self.ctx.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
                updated, handle = await self.ctx.workspace_manager.select_session(
                    workspace, arg.strip(), self.ctx.registry, developer_instructions=dev_inst
                )
            except Exception as exc:
                await self.ctx.answer_callback(
                    callback_id, humanize_error(exc, self.ctx.sanitizer)[:160], show_alert=True
                )
                return
            eng = self.ctx.registry.require(updated.engine)
            msg = t(
                "sessions.switched", engine=eng.capabilities.display_name, session=format_short_id(handle.session_id)
            )
            await self.ctx.answer_callback(callback_id, t("sessions.resumed"))
            if message_id:
                await self.ctx.edit_keyboard(chat_id, message_id, msg, [])
            else:
                await self.ctx.send(chat_id, msg, topic_id=topic_id)
            return
        await self.ctx.answer_callback(callback_id, t("sessions.unknown"), show_alert=True)


__all__ = ["CallbackRouter"]
