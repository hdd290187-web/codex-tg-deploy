"""CommandRouter and streamlined v3.0 command registry (<= 15 Telegram menu commands)."""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..context_history import recent_compactions
from ..credentials import endpoint_ready
from ..engine.protocol import AttachmentRef, CompactOutcome, SteerOutcome
from ..i18n import local_datetime, localize_internal, t
from ..storage import WorkspaceRecord
from ..ui.formatters import (
    format_goal_summary,
    format_short_id,
    format_token_usage,
    humanize_error,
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
)
from .menus import OpsMenuService, SettingsMenuService

_COMPACT_HEADLINES: dict[CompactOutcome, str] = {
    CompactOutcome.COMPACTED: "compact.done",
    CompactOutcome.AUTO_MANAGED: "compact.auto",
    CompactOutcome.NOOP: "compact.noop",
    CompactOutcome.UNSUPPORTED: "compact.unsupported",
    CompactOutcome.FAILED: "compact.failed",
}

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
        parsed = self.ctx.workspace_manager.command_for_bot(message)
        if parsed is None:
            return
        cmd, arg = parsed
        if cmd not in SUPPORTED_COMMANDS:
            await self.ctx.send(
                chat_id,
                t("help.unknown"),
                topic_id=topic_id,
            )
            return

        if workspace.mode != "dm" and cmd in {"/diagnose", "/backup", "/syncconfig", "/update"}:
            await self.ctx.send(chat_id, t("endpoint.private"), topic_id=topic_id)
            return
        if cmd in {"/start", "/help"}:
            await self.ctx.send(chat_id, f"Codex TG v{self.ctx.config.version}\n{t('help.guide')}", topic_id=topic_id)
        elif cmd in {"/language", "/timezone"}:
            await self.settings_menu.show_preferences(workspace, chat_id, topic_id=topic_id, option=cmd[1:], value=arg)
        elif cmd == "/models":
            await self.settings_menu.show_model_panel(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/context":
            await self.show_context(workspace, chat_id, topic_id=topic_id)
        elif cmd == "/retry":
            raw_id = arg.removeprefix("#")
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
                await self.ctx.send(chat_id, t("tasks.retry_usage"), topic_id=topic_id)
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
                t("settings.cancelled") if cleared else t("settings.nothing_pending"),
                topic_id=topic_id,
            )
        elif cmd in {"/batch", "/run"} and self.ctx.batches is not None:
            await self.ctx.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id)

    async def pause_workspace_goal(self, workspace: WorkspaceRecord) -> str:
        return await pause_workspace_goal(self.ctx, workspace)

    async def clear_workspace_goal(
        self,
        workspace: WorkspaceRecord,
        *,
        expected_goal: tuple[str, str, int | None] | None = None,
    ) -> str:
        return await clear_workspace_goal(self.ctx, workspace, expected_goal=expected_goal)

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
                    t("goal.usage"),
                    topic_id=topic_id,
                )
                return
            summary = format_goal_summary(goal, sanitizer=self.ctx.sanitizer)
            if goal.max_budget_usd is not None:
                summary += "\n" + (
                    t("goal.claude_usd", amount=goal.max_budget_usd)
                    if goal.engine == "claude" else t("goal.legacy_usd")
                )
            await self.ctx.send_keyboard(
                chat_id,
                summary,
                [
                    [
                        {"text": t("button.pause_goal"), "callback_data": "goal:pause"},
                        {"text": t("button.clear_goal"), "callback_data": "goal:clear"},
                    ]
                ],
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
            await self.ctx.send(chat_id, t("goal.invalid", error=exc), topic_id=topic_id)
            return
        if spec.max_budget_usd is not None and workspace.engine != "claude":
            await self.ctx.send(chat_id, t("goal.codex_usd"), topic_id=topic_id)
            return
        try:
            self.ctx.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
        except (ValueError, OSError):
            await self.ctx.send(chat_id, t("workspace.invalid"), topic_id=topic_id)
            return
        ep = self.ctx.endpoint_for(workspace.engine)
        if not endpoint_ready(ep):
            await self.ctx.send(chat_id, t("workspace.no_credentials"), topic_id=topic_id)
            return
        submitted = await self.ctx.scheduler.submit_goal(workspace, user_id=sender_id, goal_spec=spec)
        queue_note = (
            t("goal.position", position=submitted.queue_position)
            if (submitted.queued_behind_active or submitted.queue_position > 1)
            else ""
        )
        receipt = t(
            "goal.started",
            number=submitted.task_id,
            queue_note=queue_note,
            objective=self.ctx.sanitizer.preview(spec.objective, 140),
        )
        if spec.max_budget_usd is not None:
            receipt += "\n" + t("goal.claude_usd", amount=spec.max_budget_usd)
        await self.ctx.send(chat_id, receipt, topic_id=topic_id)

    async def _cmd_steer(
        self, workspace: WorkspaceRecord, chat_id: int, arg: str, sender_id: int, *, topic_id: int | None = None
    ) -> None:
        if not arg:
            await self.ctx.send(chat_id, t("steer.usage"), topic_id=topic_id)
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
            await self.ctx.send(chat_id, t("steer.injected"), topic_id=topic_id)
            return
        if result.outcome == SteerOutcome.NO_ACTIVE_TURN:
            await self.ctx.send(chat_id, localize_internal(result.detail), topic_id=topic_id)
            return
        reason = (
            humanize_error(result.detail, self.ctx.sanitizer)
            if result.outcome == SteerOutcome.FAILED
            else self.ctx.sanitizer.sanitize(localize_internal(result.detail))
        ) or t("steer.unavailable")
        if result.fallback_token:
            await self.ctx.send_keyboard(
                chat_id,
                t("steer.fallback", reason=reason),
                [
                    [
                        {"text": t("button.enqueue"), "callback_data": f"steer:queue:{result.fallback_token}"},
                        {"text": t("button.rerun"), "callback_data": f"steer:rerun:{result.fallback_token}"},
                    ]
                ],
                topic_id=topic_id,
            )
            return
        await self.ctx.send(chat_id, t("steer.failed", reason=reason), topic_id=topic_id)

    async def _cmd_stop(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        stopped = await self.ctx.scheduler.stop_workspace(workspace.workspace_key)
        await self.ctx.send(
            chat_id,
            t("stop.requested") if stopped else t("stop.idle"),
            topic_id=topic_id,
        )

    async def show_context(
        self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None, message_id: int | None = None
    ) -> None:
        usage = self.ctx.workspace_usage_for_engine(workspace, workspace.engine)
        records = await recent_compactions(self.ctx.storage, workspace.workspace_key, workspace.engine)
        lines = [
            t("context.title", engine=workspace.engine, model=workspace.model or t("common.default")),
            format_token_usage(usage),
        ]
        if usage and usage.context_window:
            lines.append(t("context.remaining", tokens=max(0, usage.context_window - usage.effective_total_tokens)))
        lines.extend(["", t("context.history"), *(records or [t("context.empty")])])
        await self.ctx.send_or_edit_keyboard(
            chat_id,
            "\n".join(lines),
            [
                [
                    {"text": t("button.refresh_usage"), "callback_data": "ctx:refresh"},
                    {"text": t("button.compact"), "callback_data": "ctx:compact"},
                ]
            ],
            topic_id=topic_id,
            message_id=message_id,
        )

    async def _cmd_compact(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        dispatch = await self.ctx.scheduler.request_compact(workspace.workspace_key)
        if dispatch.deferred or dispatch.result is None:
            await self.ctx.send(chat_id, f"🗜️ {localize_internal(dispatch.detail)}", topic_id=topic_id)
            return
        res = dispatch.result
        lines = [t(_COMPACT_HEADLINES.get(res.outcome, "compact.result"))]
        if res.outcome == CompactOutcome.FAILED:
            lines.append(humanize_error(res.detail, self.ctx.sanitizer))
        elif res.outcome == CompactOutcome.AUTO_MANAGED:
            lines.append(t("compact.managed_detail"))
        elif res.outcome == CompactOutcome.UNSUPPORTED and workspace.engine == "claude":
            lines.append(t("compact.claude_unsupported"))
        if res.auto_compact_enabled is not None:
            lines.append(
                t("compact.automatic", state=t("common.enabled") if res.auto_compact_enabled else t("common.disabled"))
            )
        if res.usage is not None:
            lines.append(t("compact.usage", usage=format_token_usage(res.usage)))
        await self.ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)

    async def _cmd_new(self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None) -> None:
        if self.ctx.is_workspace_busy(workspace.workspace_key):
            await self.ctx.send(chat_id, t("sessions.new_busy"), topic_id=topic_id)
            return
        dev_inst, _ = self.ctx.developer_instructions_for(workspace.engine)
        try:
            self.ctx.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
            updated, handle = await self.ctx.workspace_manager.create_fresh_session(
                workspace, self.ctx.registry, developer_instructions=dev_inst
            )
        except Exception as exc:
            await self.ctx.send(
                chat_id, t("sessions.create_failed", error=humanize_error(exc, self.ctx.sanitizer)), topic_id=topic_id
            )
            return
        eng = self.ctx.registry.require(updated.engine)
        await self.ctx.send(
            chat_id,
            t("sessions.created", engine=eng.capabilities.display_name, session=format_short_id(handle.session_id)),
            topic_id=topic_id,
        )

    async def show_sessions(
        self, workspace: WorkspaceRecord, chat_id: int, *, page: int = 0, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        if self.ctx.is_workspace_busy(workspace.workspace_key):
            await self.ctx.send(chat_id, t("sessions.busy"), topic_id=topic_id)
            return
        try:
            self.ctx.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
        except (ValueError, OSError):
            await self.ctx.send(chat_id, t("runtime.bad_cwd"), topic_id=topic_id)
            return
        engine = self.ctx.registry.require(workspace.engine)
        list_fn = getattr(engine, "list_sessions", None)
        page_data: dict[str, Any] = (
            await list_fn(page=page, limit=8)
            if callable(list_fn)
            else {"items": [], "page": 0, "has_previous": False, "has_next": False}
        )
        items = [
            item
            for item in page_data.get("items") or []
            if item.get("id") and (not item.get("cwd") or item["cwd"] == workspace.cwd)
        ]
        allowed = await self.ctx.visible_session_ids(workspace, {str(item["id"]) for item in items})
        items = [item for item in items if item["id"] in allowed]
        cur_page = int(page_data.get("page") or 0)
        if not items and not page_data.get("has_next") and not page_data.get("has_previous"):
            await self.ctx.send_or_edit_keyboard(
                chat_id,
                t("sessions.empty", engine=engine.capabilities.display_name),
                [],
                message_id=message_id,
                topic_id=topic_id,
            )
            return
        keyboard: list[list[dict[str, str]]] = []
        for item in items:
            sid = str(item["id"])
            marker = "✓ " if sid == workspace.session_id else ""
            title = self.ctx.sanitizer.preview(str(item.get("title") or t("sessions.untitled")), 40)
            try:
                ts = int(item.get("updated_at") or 0)
                date_str = local_datetime(ts).strftime("%m-%d") if ts else "--"
            except (OSError, ValueError, TypeError, OverflowError):
                date_str = "--"
            callback_data = f"sess:sel:{sid}"
            if len(callback_data.encode("utf-8")) > 64:
                token = self.ctx.register_confirm(
                    kind="session",
                    chat_id=chat_id,
                    workspace_key=workspace.workspace_key,
                    topic_id=topic_id,
                    payload={"session_id": sid, "engine": workspace.engine, "cwd": workspace.cwd},
                )
                callback_data = f"sess:ref:{token}"
            keyboard.append([{"text": f"{marker}{date_str} · {title}"[:64], "callback_data": callback_data}])
        nav: list[dict[str, str]] = []
        if page_data.get("has_previous"):
            nav.append({"text": t("button.previous"), "callback_data": f"sess:page:{max(0, cur_page - 1)}"})
        if page_data.get("has_next"):
            nav.append({"text": t("button.next"), "callback_data": f"sess:page:{cur_page + 1}"})
        if nav:
            keyboard.append(nav)
        title = t("sessions.title", engine=engine.capabilities.display_name, page=cur_page + 1)
        if not items:
            title += "\n" + t("sessions.empty_page")
        await self.ctx.send_or_edit_keyboard(chat_id, title, keyboard, message_id=message_id, topic_id=topic_id)

    async def _cmd_cd(self, workspace: WorkspaceRecord, chat_id: int, arg: str, *, topic_id: int | None = None) -> None:
        run = self.ctx.scheduler.active_run(workspace.workspace_key)
        if not arg:
            try:
                self.ctx.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
                valid = True
            except (ValueError, OSError):
                valid = False
            lines = [
                t("cd.current", cwd=workspace.cwd, state=t("common.accessible") if valid else t("common.inaccessible")),
                t(
                    "cd.isolation",
                    scope=t("cd.dm") if workspace.mode == "dm" else t("cd.topic", topic=workspace.topic_id or 0),
                ),
            ]
            if run is not None:
                lines.append(t("cd.active", number=run.task_id, cwd=run.cwd))
            await self.ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)
            return
        try:
            updated = self.ctx.workspace_manager.change_directory(workspace.workspace_key, arg)
        except (ValueError, OSError) as exc:
            await self.ctx.send(
                chat_id, t("cd.failed", error=humanize_error(exc, self.ctx.sanitizer)), topic_id=topic_id
            )
            return
        session_note = (
            t("cd.resumed", session=format_short_id(updated.session_id)) if updated.session_id else t("cd.fresh")
        )
        run_note = t("cd.unchanged", number=run.task_id, cwd=run.cwd) if run else ""
        await self.ctx.send(
            chat_id, t("cd.switched", cwd=updated.cwd, session_note=session_note, run_note=run_note), topic_id=topic_id
        )

    async def show_queue(
        self, workspace: WorkspaceRecord, chat_id: int, *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        queued = await self.ctx.storage.tasks.aqueued_tasks(10, workspace_key=workspace.workspace_key)
        total = await self.ctx.storage.tasks.aqueue_count(workspace_key=workspace.workspace_key)
        if not queued:
            text = t("queue.empty")
        else:
            lines = [
                f"{idx}. #{item.get('thread_task_number') or item['id']} {self.ctx.sanitizer.preview(str(item.get('text') or ''), 90)}"
                for idx, item in enumerate(queued, start=1)
            ]
            extra = t("queue.more", count=total - len(queued)) if total > len(queued) else ""
            text = t("queue.title", count=total) + "\n".join(lines) + extra
        await self.ctx.send_or_edit_keyboard(
            chat_id,
            text,
            [
                [
                    {"text": t("button.clear_queue"), "callback_data": "q:clear"},
                    {"text": t("button.refresh"), "callback_data": "q:refresh"},
                ]
            ],
            message_id=message_id,
            topic_id=topic_id,
        )

    async def queue_snapshot(self, workspace: WorkspaceRecord) -> tuple[int, int]:
        def snapshot() -> tuple[int, int]:
            with self.ctx.storage.db.connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM tasks WHERE workspace_key=? AND status='QUEUED'",
                    (workspace.workspace_key,),
                ).fetchone()
            return int(row[0]), int(row[1])

        return await self.ctx.storage.db.run(snapshot)

    async def clear_queue(self, workspace: WorkspaceRecord, *, confirmed_through: int | None = None) -> int:
        if confirmed_through is None:
            count = await self.ctx.storage.tasks.aclear_queue(workspace_key=workspace.workspace_key)
        else:
            # A task arriving while a confirmation is on screen must not be cancelled.
            def clear_confirmed() -> int:
                with self.ctx.storage.db.transaction() as conn:
                    cursor = conn.execute(
                        """UPDATE tasks SET status='CANCELLED', completed_at=?
                           WHERE workspace_key=? AND status='QUEUED' AND id<=? AND user_id=? AND chat_id=? AND topic_id IS ?""",
                        (
                            int(time.time()),
                            workspace.workspace_key,
                            confirmed_through,
                            self.ctx.config.allowed_user_id,
                            workspace.chat_id,
                            workspace.topic_id,
                        ),
                    )
                    return int(cursor.rowcount)

            count = await self.ctx.storage.db.run(clear_confirmed)
        retained = self.ctx.storage.tasks.codex_prompt_references()
        rev = self.ctx.prompt_state().revision
        if rev:
            retained.add(rev)
        self.ctx.prompt_store.prune(retained)
        return count

    async def _cmd_queue(self, workspace: WorkspaceRecord, chat_id: int, arg: str, *, topic_id: int | None = None) -> None:
        if arg.strip().lower() == "clear":
            count = await self.clear_queue(workspace)
            await self.ctx.send(chat_id, t("queue.cleared", count=count), topic_id=topic_id)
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
        parsed = self.ctx.workspace_manager.command_for_bot(message)
        if parsed is None or parsed[0] != "/bindgroup":
            return
        _, arg = parsed
        await self._cmd_bindgroup(message, chat_id, chat_type, sender_id, arg, topic_id=topic_id)

    async def _cmd_bindgroup(
        self, message: Mapping[str, Any], chat_id: int, chat_type: str, sender_id: int, arg: str, *, topic_id: int | None = None
    ) -> None:
        if chat_type == "private":
            groups = self.ctx.workspace_manager.list_authorized_groups(active_only=True)
            await self.ctx.send(
                chat_id,
                t("groups.guide", count=len(groups)),
                topic_id=topic_id,
            )
            return
        if arg.strip().lower() == "unbind":
            removed = self.ctx.workspace_manager.unbind_group(chat_id)
            await self.ctx.send(chat_id, t("groups.revoked") if removed else t("groups.unbound"), topic_id=topic_id)
            return
        chat_obj = message.get("chat")
        title = str(chat_obj.get("title") or "") if isinstance(chat_obj, Mapping) else ""
        try:
            record = self.ctx.workspace_manager.bind_group(chat_id, sender_id, title=title)
        except PermissionError:
            await self.ctx.send(chat_id, t("groups.owner"), topic_id=topic_id)
            return
        await self.ctx.send(
            chat_id,
            t("groups.bound", title=record.title or record.chat_id, chat_id=record.chat_id),
            topic_id=topic_id,
        )


__all__ = [
    "CommandRouter",
    "SUPPORTED_COMMANDS",
    "TELEGRAM_MENU_COMMANDS",
    "parse_goal_arguments",
]
