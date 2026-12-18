"""Operations, artifacts, tasks, config-sync, backup, diagnose, and update menu service."""
from __future__ import annotations

import asyncio
from pathlib import Path

from ..artifacts import ArtifactError
from ..backups import BACKUP_NAME_RE
from ..diagnostics import diagnose, has_template_source
from ..i18n import t
from ..scheduler._recovery import goal_from_task
from ..storage import WorkspaceRecord, make_dm_workspace_key, make_topic_workspace_key
from ..ui.formatters import humanize_error
from ._ops_actions import (
    RETRYABLE_TASK_STATES,
    VALID_UPDATE_MODES,
    UpdateLauncher,
    artifact_in_workspace,
    backup_identity,
    config_sync_target,
    default_update_launcher,
    execute_ops_confirm,
    render_files_list,
    render_task_detail,
    render_tasks_list,
    retry_context,
    retry_target,
    run_config_export,
    run_config_status,
    run_config_sync,
    run_start_update,
    task_in_workspace,
    update_target,
)
from .context import RouterContext
from .update_panel import manual_update_text, update_preview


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
        rendered = await render_files_list(self.ctx, chat_id, self._task_workspace(chat_id, topic_id))
        if rendered is None:
            await self.ctx.send(chat_id, t("files.empty"), topic_id=topic_id)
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
            await self.ctx.send(chat_id, t("files.usage"), topic_id=topic_id)
            return
        try:
            record_id = await self.ctx.delivery.register_manual_file(
                Path(raw_path), chat_id, workspace_key=workspace.workspace_key, topic_id=workspace.topic_id
            )
        except (ArtifactError, OSError, ValueError) as exc:
            await self.ctx.send(
                chat_id,
                t("files.registration_failed", error=humanize_error(exc, self.ctx.sanitizer)),
                topic_id=topic_id,
            )
            return
        await self.ctx.send(chat_id, t("files.queued", number=record_id), topic_id=topic_id)

    async def _handle_file_resend(
        self, workspace: WorkspaceRecord, chat_id: int, artifact_id: int, *, topic_id: int | None = None
    ) -> None:
        item = await self.ctx.storage.artifacts.aget_artifact(artifact_id, chat_id)
        if item is None or not artifact_in_workspace(item, workspace.workspace_key):
            await self.ctx.send(chat_id, t("files.missing", number=artifact_id), topic_id=topic_id)
            return
        status = str(item.get("status") or "")
        if status in {"READY", "SENDING"}:
            await self.ctx.send(chat_id, t("files.pending", number=artifact_id), topic_id=topic_id)
            return
        if status == "UNKNOWN":
            token = self.ctx.register_confirm(
                kind="resend_file", chat_id=chat_id, workspace_key=workspace.workspace_key,
                topic_id=topic_id, payload={"artifact_id": artifact_id},
            )
            await self.ctx.send_keyboard(
                chat_id,
                t("files.uncertain", number=artifact_id, name=item["name"]),
                [
                    [
                        {"text": t("button.resend"), "callback_data": f"ops:confirm:{token}"},
                        {"text": t("button.cancel"), "callback_data": f"ops:cancel:{token}"},
                    ]
                ],
                topic_id=topic_id,
            )
            return
        ok = await self.ctx.storage.artifacts.aresend_artifact(artifact_id, chat_id)
        if ok:
            self.ctx.delivery.notify_delivery_available()
            await self.ctx.send(chat_id, t("files.requeued", number=artifact_id), topic_id=topic_id)
        else:
            await self.ctx.send(chat_id, t("files.cannot_resend", number=artifact_id), topic_id=topic_id)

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
                await self.ctx.send(chat_id, t("tasks.usage"), topic_id=topic_id)
                return
            await self.show_task_detail(chat_id, int(cleaned), topic_id=topic_id)
            return
        rendered = await render_tasks_list(self.ctx, chat_id, self._task_workspace(chat_id, topic_id))
        if rendered is None:
            await self.ctx.send(chat_id, t("tasks.empty"), topic_id=topic_id)
            return
        text, keyboard = rendered
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def confirm_retry(
        self, workspace: WorkspaceRecord, chat_id: int, tid: int, *, topic_id: int | None
    ) -> None:
        row = await self.ctx.storage.tasks.atask(tid, chat_id)
        if (
            not row
            or not task_in_workspace(self.ctx, row, workspace.workspace_key)
            or row.get("status") not in RETRYABLE_TASK_STATES
        ):
            await self.ctx.send(chat_id, t("tasks.cannot_retry"), topic_id=topic_id)
            return
        if row["cwd"] != workspace.cwd or row["engine"] != workspace.engine:
            await self.ctx.send(chat_id, t("runtime.retry_context"), topic_id=topic_id)
            return
        # Retry restores the original options without going through /goal argument parsing.
        if row.get("kind") == "goal" and workspace.engine != "claude":
            try:
                spec = goal_from_task(row)
            except (TypeError, ValueError):
                await self.ctx.send(chat_id, t("runtime.goal_limits"), topic_id=topic_id)
                return
            if spec is not None and spec.max_budget_usd is not None:
                await self.ctx.send(chat_id, t("goal.codex_usd"), topic_id=topic_id)
                return
        self.ctx.cancel_confirmations("retry_task", workspace.workspace_key)
        token = self.ctx.register_confirm(
            kind="retry_task",
            chat_id=chat_id,
            workspace_key=workspace.workspace_key,
            topic_id=topic_id,
            ttl_seconds=120,
            payload={"task_id": tid, "target": retry_target(row), "context": retry_context(self.ctx, workspace)},
        )
        await self.ctx.send_keyboard(
            chat_id,
            t(
                "tasks.confirm_retry",
                number=tid,
                engine=workspace.engine,
                model=workspace.model or t("common.default"),
                cwd=workspace.cwd,
            ),
            [
                [
                    {"text": t("button.retry"), "callback_data": f"ops:confirm:{token}"},
                    {"text": t("button.cancel"), "callback_data": f"ops:cancel:{token}"},
                ]
            ],
            topic_id=topic_id,
        )

    async def show_task_detail(
        self, chat_id: int, task_id: int, *, topic_id: int | None = None
    ) -> None:
        rendered = await render_task_detail(self.ctx, chat_id, task_id, self._task_workspace(chat_id, topic_id))
        if rendered is None:
            await self.ctx.send(chat_id, t("tasks.missing", number=task_id), topic_id=topic_id)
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
            await self.ctx.answer_callback(callback_id, t("tasks.invalid"), show_alert=True)
            return
        action, task_id = parts[1], int(parts[2])
        task = await self.ctx.storage.tasks.atask(task_id, chat_id)
        if not task or not task_in_workspace(self.ctx, task, self._task_workspace(chat_id, topic_id)):
            await self.ctx.answer_callback(callback_id, t("tasks.not_here"), show_alert=True)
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
                callback_id, t("tasks.stopping") if stopped else t("tasks.stopped"), show_alert=not stopped
            )
            if stopped:
                await self.ctx.send(chat_id, t("tasks.stop_requested", number=task_id), topic_id=topic_id)
            return
        await self.ctx.answer_callback(callback_id, t("tasks.unknown"), show_alert=True)

    async def handle_syncconfig(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        action = argument.strip().lower()
        if not action:
            panel = t("sync.title")
            actions = [{"text": t("button.sync_status"), "callback_data": "sync:status"}]
            if has_template_source(self.ctx.config):
                actions.insert(0, {"text": t("button.sync"), "callback_data": "sync:run"})
            else:
                panel = t("sync.manual")
            if not self.ctx.config.release_base_url.strip().rstrip("/"):
                panel += "\n\n" + manual_update_text(self.ctx.config)
            await self.ctx.send_or_edit_keyboard(
                chat_id,
                panel,
                [actions, [{"text": t("button.export"), "callback_data": "sync:export"}]],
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
            await self.ctx.send(chat_id, t("sync.usage"), topic_id=topic_id)

    async def handle_backup(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        action = argument.strip().lower()
        if action == "create":
            await self._create_backup(chat_id, topic_id=topic_id)
            return
        backups = [p for p in self.ctx.backups.list() if BACKUP_NAME_RE.fullmatch(p.name) and not p.is_symlink()]
        if action == "list":
            msg = t("backup.empty") if not backups else t("backup.list") + "\n".join(f"• {p.name}" for p in backups)
            await self.ctx.send(chat_id, msg, topic_id=topic_id)
            return
        lines = [t("backup.title")]
        keyboard: list[list[dict[str, str]]] = [[{"text": t("backup.create"), "callback_data": "bkp:create"}]]
        if backups:
            lines.append(t("backup.recent"))
            for backup_path in backups[:5]:
                lines.append(f"• {backup_path.name}")
                keyboard.append(
                    [
                        {
                            "text": t("backup.restore", name=backup_path.name[:28]),
                            "callback_data": f"bkp:restore:{backup_path.name}",
                        }
                    ]
                )
        else:
            lines.append(t("backup.no_history"))
        await self.ctx.send_or_edit_keyboard(
            chat_id, "\n".join(lines), keyboard, message_id=message_id, topic_id=topic_id
        )

    async def _create_backup(self, chat_id: int, *, topic_id: int | None = None) -> None:
        try:
            created = await asyncio.to_thread(self.ctx.backups.create, "manual")
        except Exception as exc:
            await self.ctx.send(
                chat_id, t("backup.create_failed", error=humanize_error(exc, self.ctx.sanitizer)), topic_id=topic_id
            )
            return
        await self.ctx.storage.tasks.aadd_event("BACKUP", f"Created {created.name}")
        await self.ctx.send(chat_id, t("backup.created", name=created.name), topic_id=topic_id)

    async def handle_update(
        self, chat_id: int, argument: str = "", *, topic_id: int | None = None, message_id: int | None = None
    ) -> None:
        mode = argument.strip().lower()
        if not self.ctx.config.release_base_url.strip().rstrip("/"):
            self.ctx.cancel_confirmations("update", self._task_workspace(chat_id, topic_id))
            text = manual_update_text(self.ctx.config)
            if message_id:
                await self.ctx.edit_keyboard(chat_id, message_id, text, [])
            else:
                await self.ctx.send(chat_id, text, topic_id=topic_id)
            return
        if mode in {"", "check"}:
            await self.ctx.send_or_edit_keyboard(
                chat_id,
                await update_preview(self.ctx),
                [
                    [
                        {"text": t("button.update_all"), "callback_data": "upd:all"},
                        {"text": t("button.refresh_versions"), "callback_data": "upd:check"},
                    ],
                    [
                        {"text": t("button.update_gateway"), "callback_data": "upd:normal"},
                        {"text": t("button.force_update"), "callback_data": "upd:force"},
                    ],
                    [
                        {"text": t("button.update_codex"), "callback_data": "upd:codex"},
                        {"text": t("button.update_claude"), "callback_data": "upd:claude"},
                    ],
                ],
                message_id=message_id,
                topic_id=topic_id,
            )
            return
        if mode not in VALID_UPDATE_MODES or self.ctx.is_any_busy():
            await self.ctx.send(
                chat_id,
                t("update.invalid_mode" if mode not in VALID_UPDATE_MODES else "update.busy"),
                topic_id=topic_id,
            )
            return
        key = self._task_workspace(chat_id, topic_id)
        self.ctx.cancel_confirmations("update", key)
        token = self.ctx.register_confirm(
            kind="update",
            chat_id=chat_id,
            workspace_key=key,
            topic_id=topic_id,
            payload={"mode": mode, "target": update_target(self.ctx)},
            ttl_seconds=120,
        )
        await self.ctx.send_keyboard(
            chat_id,
            t("update.confirm", mode=mode),
            [
                [
                    {"text": t("update.accept"), "callback_data": f"upd:confirm:{token}"},
                    {"text": t("button.cancel"), "callback_data": f"ops:cancel:{token}"},
                ]
            ],
            topic_id=topic_id,
        )

    async def handle_diagnose(self, chat_id: int, *, topic_id: int | None = None) -> None:
        await self.ctx.send(chat_id, t("diagnose.started"), topic_id=topic_id)

        async def _run() -> None:
            try:
                report, repairable = await diagnose(self.ctx)
                if repairable:
                    await self.ctx.send_keyboard(
                        chat_id,
                        report,
                        [[{"text": t("diagnose.repair"), "callback_data": "ops:repair"}]],
                        topic_id=topic_id,
                    )
                else:
                    await self.ctx.send(chat_id, report, topic_id=topic_id)
            except Exception as exc:
                await self.ctx.send(
                    chat_id, t("diagnose.failed", error=humanize_error(exc, self.ctx.sanitizer)), topic_id=topic_id
                )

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
            action = data.partition(":")[2]
            if action in {"local", "template"} and has_template_source(self.ctx.config):
                entry = self.ctx.pop_message_confirm(
                    "sync_conflict",
                    message_id,
                    workspace_key=workspace.workspace_key,
                    chat_id=chat_id,
                    topic_id=topic_id,
                )
                if entry is None or entry.payload["target"] != config_sync_target(self.ctx):
                    await self.ctx.answer_callback(callback_id, t("sync.expired"), show_alert=True)
                    return True
                await self.ctx.answer_callback(callback_id)
                if not self.ctx.confirmation_is_current(entry) or entry.payload["target"] != config_sync_target(
                    self.ctx
                ):
                    await self.ctx.send(chat_id, t("sync.expired"), topic_id=topic_id)
                    return True
                await run_config_sync(
                    self.ctx,
                    chat_id,
                    None,
                    topic_id=topic_id,
                    resolutions={path: action for path in entry.payload["paths"]},
                )
                return True
            await self.ctx.answer_callback(callback_id)
            await self.handle_syncconfig(chat_id, action, topic_id=topic_id)
            return True
        if data.startswith("bkp:"):
            parts = data.split(":", 2)
            await self.ctx.answer_callback(callback_id)
            if len(parts) > 1 and parts[1] == "create":
                await self._create_backup(chat_id, topic_id=topic_id)
            elif len(parts) == 3 and parts[1] == "restore":
                identity = backup_identity(self.ctx, parts[2])
                if identity is None:
                    await self.ctx.send(chat_id, t("backup.missing"), topic_id=topic_id)
                    return True
                self.ctx.cancel_confirmations("restore_backup", workspace.workspace_key)
                tok = self.ctx.register_confirm(
                    kind="restore_backup",
                    chat_id=chat_id,
                    workspace_key=workspace.workspace_key,
                    topic_id=topic_id,
                    payload={"name": parts[2], "identity": identity},
                    ttl_seconds=120,
                )
                await self.ctx.send_keyboard(
                    chat_id,
                    t("backup.confirm", name=parts[2]),
                    [
                        [
                            {"text": t("button.restore"), "callback_data": f"ops:confirm:{tok}"},
                            {"text": t("button.cancel"), "callback_data": f"ops:cancel:{tok}"},
                        ]
                    ],
                    topic_id=topic_id,
                )
            return True
        if data.startswith("upd:"):
            if not self.ctx.config.release_base_url.strip().rstrip("/"):
                await self.ctx.answer_callback(callback_id)
                await self.handle_update(chat_id, topic_id=topic_id, message_id=message_id)
                return True
            if data == "upd:check":
                await self.ctx.answer_callback(callback_id, t("update.checking"))
                await self.handle_update(chat_id, "check", topic_id=topic_id, message_id=message_id)
                return True
            if data.startswith("upd:confirm:"):
                entry = self.ctx.pop_confirm(
                    data.split(":", 2)[2],
                    workspace_key=workspace.workspace_key,
                    chat_id=chat_id,
                    topic_id=topic_id,
                    kinds=("update",),
                )
                if entry is None or entry.payload["target"] != update_target(self.ctx):
                    await self.ctx.answer_callback(callback_id, t("confirm.expired"), show_alert=True)
                    return True
                await self.ctx.answer_callback(callback_id, t("update.starting"))
                if not self.ctx.confirmation_is_current(entry) or entry.payload["target"] != update_target(self.ctx):
                    await self.ctx.edit_keyboard(chat_id, message_id, t("confirm.expired"), [])
                    return True
                await run_start_update(
                    self.ctx,
                    self._update_launcher,
                    chat_id,
                    entry.payload["mode"],
                    confirmation=entry,
                    topic_id=topic_id,
                )
                return True
            await self.ctx.answer_callback(callback_id)
            await self.handle_update(chat_id, data.partition(":")[2], topic_id=topic_id)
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
            if arg and not self.ctx.pop_confirm(
                arg, workspace_key=workspace.workspace_key, chat_id=chat_id, topic_id=topic_id
            ):
                await self.ctx.answer_callback(callback_id, t("confirm.expired"), show_alert=True)
                return True
            await self.ctx.answer_callback(callback_id, t("common.cancelled"))
            await self.ctx.edit_keyboard(chat_id, message_id, t("confirm.cancelled"), [])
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
                t("diagnose.confirm"),
                [
                    [
                        {"text": t("button.repair"), "callback_data": f"ops:confirm:{tok}"},
                        {"text": t("button.cancel"), "callback_data": f"ops:cancel:{tok}"},
                    ]
                ],
                topic_id=topic_id,
            )
            return True
        if action == "confirm" and arg:
            await execute_ops_confirm(self.ctx, callback_id, arg, workspace, chat_id, message_id, topic_id=topic_id)
            return True
        await self.ctx.answer_callback(callback_id, t("ops.unknown"), show_alert=True)
        return True


__all__ = ["OpsMenuService", "UpdateLauncher"]
