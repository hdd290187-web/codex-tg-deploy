"""Operational action helpers composed by OpsMenuService."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ..activity import acquire_activity
from ..backups import BACKUP_NAME_RE
from ..config_sync import ConfigSyncError
from ..credentials import Credentials, endpoint_ready
from ..diagnostics import has_template_source, repair_directories
from ..i18n import localize_config_report, localize_internal, t
from ..storage import WorkspaceRecord, make_dm_workspace_key, make_topic_workspace_key
from ..ui.formatters import format_timestamp_utc, humanize_error
from .context import ConfirmEntry, RouterContext
from .update_panel import manual_update_text

VALID_UPDATE_MODES: frozenset[str] = frozenset({"normal", "force", "gateway", "codex", "claude", "all"})
RETRYABLE_TASK_STATES: frozenset[str] = frozenset({"ERROR", "INTERRUPTED"})

UpdateLauncher = Callable[[str], Awaitable[int]]


async def default_update_launcher(mode: str) -> int:
    """Only a local, authenticated systemd socket may enqueue a signed update."""
    from ..updater.update_request import request_update

    if mode not in VALID_UPDATE_MODES:
        return 1
    return await asyncio.to_thread(request_update, mode)


def artifact_in_workspace(item: Mapping[str, Any], workspace_key: str) -> bool:
    """Legacy unscoped artifacts belong only to the owner's DM, never to a group."""
    chat_id = int(item["chat_id"])
    if workspace_key == make_dm_workspace_key(chat_id):
        return item.get("topic_id") is None and item.get("workspace_key") in (None, "", workspace_key)
    return (
        item.get("workspace_key") == workspace_key
        and make_topic_workspace_key(chat_id, int(item.get("topic_id") or 0)) == workspace_key
    )


def task_in_workspace(ctx: RouterContext, row: Mapping[str, Any], workspace_key: str) -> bool:
    return (
        row.get("user_id") == ctx.config.allowed_user_id
        and row.get("workspace_key") == workspace_key
        and artifact_in_workspace(row, workspace_key)
    )


def retry_context(ctx: RouterContext, ws: WorkspaceRecord) -> tuple[str | None, ...]:
    return (
        ws.engine,
        ws.cwd,
        ws.session_id,
        ws.model,
        ws.effort,
        ws.plan_effort,
        ctx.credentials.current_ref(ws.engine),
    )


def retry_target(row: Mapping[str, Any]) -> str:
    # Keep only a digest of the immutable source, not a second copy of user content.
    fields = (
        "id",
        "created_at",
        "user_id",
        "chat_id",
        "workspace_key",
        "topic_id",
        "status",
        "cwd",
        "engine",
        "kind",
        "text",
        "attachments_json",
        "goal_spec_json",
        "session_id",
    )
    return hashlib.sha256(repr(tuple(row.get(k) for k in fields)).encode()).hexdigest()


def file_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except OSError:
        return None


def backup_identity(ctx: RouterContext, name: str) -> tuple[int, int, int, int] | None:
    # Resolve only paths returned by Backups. The restore service independently checks
    # authenticated content, the encrypted backup's owner and the destination chat.
    if not BACKUP_NAME_RE.fullmatch(name):
        return None
    return next((file_identity(path) for path in ctx.backups.list() if path.name == name), None)


def update_target(ctx: RouterContext) -> tuple[str, str, str, tuple[int, int, int, int] | None]:
    cfg = ctx.config
    return (
        cfg.release_base_url,
        cfg.version,
        str(cfg.release_public_key_path),
        file_identity(cfg.release_public_key_path),
    )


def _state_label(domain: str, state: str) -> str:
    key = f"{domain}.state.{state}"
    label = t(key)
    return state if label == key else label


async def render_files_list(
    ctx: RouterContext,
    chat_id: int,
    workspace_key: str,
) -> tuple[str, list[list[dict[str, str]]]] | None:
    def recent_files() -> list[dict[str, Any]]:
        # Apply the workspace filter before LIMIT so busy sibling topics cannot hide files.
        with ctx.storage.db.connect() as conn:
            rows = conn.execute(
                """SELECT id, name, task_id, status FROM artifacts
                   WHERE chat_id=? AND (
                     (? AND topic_id IS NULL AND COALESCE(NULLIF(workspace_key, ''), ?) = ?)
                     OR (workspace_key=? AND 'topic:' || chat_id || ':' || COALESCE(topic_id, 0) = ?))
                   ORDER BY id DESC LIMIT 8""",
                (
                    chat_id,
                    workspace_key == make_dm_workspace_key(chat_id),
                    workspace_key,
                    workspace_key,
                    workspace_key,
                    workspace_key,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    items = await ctx.storage.db.run(recent_files)
    if not items:
        return None
    lines: list[str] = [t("files.title")]
    keyboard: list[list[dict[str, str]]] = []
    for item in items:
        aid = int(item["id"])
        status = str(item.get("status") or "READY")
        label = _state_label("files", status)
        owner = t("files.owner", number=item["task_id"]) if item.get("task_id") else t("files.manual")
        name = ctx.sanitizer.preview(str(item["name"]), 48)
        lines.append(t("files.item", number=aid, name=name, owner=owner, state=label))
        keyboard.append(
            [{"text": t("files.resend", number=aid, name=name[:24]), "callback_data": f"ops:file:{aid}"}]
        )
    return "\n".join(lines), keyboard


async def render_tasks_list(
    ctx: RouterContext, chat_id: int, workspace_key: str
) -> tuple[str, list[list[dict[str, str]]]] | None:
    rows = await ctx.storage.tasks.atask_history(chat_id, 8, workspace_key)
    rows = [row for row in rows if task_in_workspace(ctx, row, workspace_key)]
    if not rows:
        return None
    lines: list[str] = [t("tasks.title")]
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        tid = int(row["id"])
        status = str(row.get("status") or "")
        label = _state_label("tasks", status)
        eng = str(row.get("engine") or "")
        snippet = ctx.sanitizer.preview(str(row.get("text") or ""), 44)
        file_note = (
            t("tasks.files", sent=row.get("delivered", 0), total=row.get("files", 0)) if row.get("files") else ""
        )
        lines.append(f"• #{tid} [{eng}] {label}{file_note} · {snippet}")
        keyboard.append([{"text": t("tasks.details", number=tid, state=label), "callback_data": f"ops:task:{tid}"}])
    return "\n".join(lines), keyboard


async def render_task_detail(
    ctx: RouterContext, chat_id: int, task_id: int, workspace_key: str
) -> tuple[str, list[list[dict[str, str]]]] | None:
    row = await ctx.storage.tasks.atask(task_id, chat_id)
    if row is None or not task_in_workspace(ctx, row, workspace_key):
        return None
    status = str(row.get("status") or "")
    label = _state_label("tasks", status)
    lines: list[str] = [
        t("tasks.title_detail", number=task_id, state=label),
        t(
            "tasks.engine",
            engine=row.get("engine") or t("common.unknown"),
            model=row.get("model") or t("common.default"),
            effort=row.get("effort") or t("common.default"),
        ),
        t("common.cwd", cwd=row.get("cwd") or "/"),
        t("tasks.created", timestamp=format_timestamp_utc(row.get("created_at"))),
        t("tasks.prompt", prompt=ctx.sanitizer.preview(str(row.get("text") or ""), 240)),
    ]
    if row.get("error"):
        lines.append(t("common.error", detail=ctx.sanitizer.preview(localize_internal(str(row["error"])), 300)))
    elif row.get("final_response"):
        lines.append(t("tasks.summary", summary=ctx.sanitizer.preview(str(row["final_response"]), 300)))
    live_detail = ctx.scheduler.detail_for_task(task_id)
    if live_detail:
        lines.extend(["", live_detail])
    task_files = await ctx.storage.artifacts.alist_task_artifacts(task_id, chat_id)
    task_files = [f for f in task_files if artifact_in_workspace(f, workspace_key)]
    if task_files:
        lines.append(t("tasks.artifacts") + ", ".join(f"F{f['id']} {f['name']}({f['status']})" for f in task_files[:5]))
    keyboard: list[list[dict[str, str]]] = (
        [[{"text": t("tasks.retry", number=task_id), "callback_data": f"ops:retry:{task_id}"}]]
        if status in RETRYABLE_TASK_STATES
        else []
    )
    return "\n".join(lines), keyboard


async def run_config_status(ctx: RouterContext, chat_id: int, *, topic_id: int | None = None) -> None:
    lines: list[str] = [t("sync.status")]
    for engine in ctx.registry.all():
        status = ctx.config_sync.status(engine.engine_id)
        conflicts = status.get("conflicts") or []
        version = status.get("template_version")
        lines.append(
            t(
                "sync.summary",
                engine=engine.capabilities.display_name,
                version=f"v{version}" if version else t("sync.never"),
                modified=t("common.yes") if status.get("local_modified") else t("common.no"),
                count=len(conflicts),
            )
        )
        if conflicts:
            lines.append(t("sync.conflicts") + ", ".join(str(c) for c in conflicts[:6]))
        if status.get("requires_full_access_confirmation"):
            lines.append(t("sync.restricted"))
    await ctx.send(chat_id, "\n".join(lines), topic_id=topic_id)


async def run_config_export(ctx: RouterContext, chat_id: int, *, topic_id: int | None = None) -> None:
    exported = 0
    for engine in ctx.registry.all():
        path: Path | None = None
        try:
            path = await asyncio.to_thread(ctx.config_sync.export, engine.engine_id)
            await ctx.send_document(
                chat_id, path, t("sync.export_caption", engine=engine.capabilities.display_name), topic_id=topic_id
            )
            exported += 1
        except Exception as exc:
            await ctx.send(
                chat_id,
                t(
                    "sync.export_failed",
                    engine=engine.capabilities.display_name,
                    error=humanize_error(exc, ctx.sanitizer),
                ),
                topic_id=topic_id,
            )
        finally:
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
    if exported:
        await ctx.send(chat_id, t("sync.exported", count=exported), topic_id=topic_id)


def config_sync_target(ctx: RouterContext) -> tuple[Any, ...]:
    """Tie a resolution to the local files and conflict state reviewed in this message."""
    status = [ctx.config_sync.status(engine) for engine in ("codex", "claude")]
    return (
        ctx.config_sync.endpoint(),
        file_identity(ctx.config.config_public_key_path),
        *((s["local_hash"], s["base_hash"], s["pending_version"], tuple(s["conflicts"])) for s in status),
    )


async def run_config_sync(
    ctx: RouterContext,
    chat_id: int,
    strategy: str | None,
    *,
    topic_id: int | None = None,
    resolutions: Mapping[str, str] | None = None,
) -> None:
    if not has_template_source(ctx.config):
        await ctx.send(chat_id, t("sync.manual") + "\n\n" + manual_update_text(ctx.config), topic_id=topic_id)
        return
    if ctx.is_any_busy():
        await ctx.send(chat_id, t("sync.busy"), topic_id=topic_id)
        return

    async def _activate() -> None:
        for engine in ctx.registry.all():
            reload_fn = getattr(engine, "reload_config", None)
            if callable(reload_fn):
                await reload_fn()

    workspace_key = make_dm_workspace_key(chat_id)
    ctx.cancel_confirmations("sync_conflict", workspace_key)
    try:
        result = await ctx.config_sync.sync(strategy, activate=_activate, resolutions=resolutions)
    except Exception as exc:
        error = localize_config_report(str(exc)) if isinstance(exc, ConfigSyncError) else exc
        await ctx.send(chat_id, t("sync.failed", error=humanize_error(error, ctx.sanitizer)), topic_id=topic_id)
        return

    conflicts = result.get("conflicts") or []
    if conflicts:
        lines = [t("sync.not_written")]
        for conflict in conflicts[:10]:
            lines.append(f"• [{conflict['engine']}] {conflict['path']}")
        if len(conflicts) > 10:
            lines.append(t("sync.more", count=len(conflicts) - 10))
        lines.append(t("sync.choose"))
        target = config_sync_target(ctx)
        message_id = await ctx.send_keyboard(
            chat_id,
            "\n".join(lines),
            [
                [
                    {"text": t("sync.local"), "callback_data": "sync:local"},
                    {"text": t("sync.template"), "callback_data": "sync:template"},
                ]
            ],
            topic_id=topic_id,
        )
        ctx.register_confirm(
            kind="sync_conflict",
            chat_id=chat_id,
            workspace_key=workspace_key,
            topic_id=topic_id,
            ttl_seconds=120,
            payload={
                "message_id": message_id,
                "target": target,
                "paths": [f"{c['engine']}:{c['path']}" for c in conflicts],
            },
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
        t("sync.done", version=result.get("version"), count=changed_total)
        + ("\n" + t("sync.restricted") if result.get("requires_full_access_confirmation") else ""),
        topic_id=topic_id,
    )


async def run_start_update(
    ctx: RouterContext,
    launcher: UpdateLauncher,
    chat_id: int,
    mode: str,
    *,
    confirmation: ConfirmEntry,
    topic_id: int | None = None,
) -> None:
    if not ctx.config.release_base_url.strip().rstrip("/"):
        await ctx.send(chat_id, manual_update_text(ctx.config), topic_id=topic_id)
        return
    if mode not in VALID_UPDATE_MODES:
        await ctx.send(chat_id, t("update.invalid_mode"), topic_id=topic_id)
        return
    if ctx.is_any_busy():
        await ctx.send(chat_id, t("update.busy"), topic_id=topic_id)
        return
    activity = acquire_activity(ctx.config.database_path.parent, exclusive=True)
    if activity is None:
        await ctx.send(chat_id, t("update.maintenance"), topic_id=topic_id)
        return
    with activity:
        ctx.storage.db.set_meta("update_requested_at", str(time.time()))
    try:
        await asyncio.to_thread(ctx.backups.create, f"before-{mode}")
        if not ctx.confirmation_is_current(confirmation) or update_target(ctx) != confirmation.payload["target"]:
            ctx.storage.db.set_meta("update_requested_at", "0")
            await ctx.send(chat_id, t("confirm.expired"), topic_id=topic_id)
            return
        code = await launcher(mode)
    except Exception as exc:
        ctx.storage.db.set_meta("update_requested_at", "0")
        await ctx.send(chat_id, t("update.failed", error=humanize_error(exc, ctx.sanitizer)), topic_id=topic_id)
        return
    if code != 0:
        ctx.storage.db.set_meta("update_requested_at", "0")
        await ctx.send(chat_id, t("update.service_failed", mode=mode), topic_id=topic_id)
        return
    await ctx.send(chat_id, t("update.started", mode=mode), topic_id=topic_id)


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
    entry = ctx.pop_confirm(
        token,
        workspace_key=workspace.workspace_key,
        chat_id=chat_id,
        topic_id=topic_id,
        kinds=("resend_file", "retry_task", "restore_backup", "repair_dirs"),
    )
    if entry is None:
        await ctx.answer_callback(callback_id, t("confirm.expired"), show_alert=True)
        return
    await ctx.answer_callback(callback_id, t("confirm.running"))
    if not ctx.confirmation_is_current(entry):
        await ctx.edit_keyboard(chat_id, message_id, t("confirm.expired"), [])
        return

    if entry.kind == "resend_file":
        aid = int(entry.payload["artifact_id"])
        artifact = await ctx.storage.artifacts.aget_artifact(aid, chat_id)
        if (
            not artifact
            or not ctx.confirmation_is_current(entry)
            or not artifact_in_workspace(artifact, workspace.workspace_key)
            or artifact["status"] != "UNKNOWN"
        ):
            await ctx.edit_keyboard(chat_id, message_id, t("files.changed", number=aid), [])
            return
        ok = await ctx.storage.artifacts.aresend_artifact(aid, chat_id)
        if ok:
            ctx.delivery.notify_delivery_available()
            await ctx.edit_keyboard(chat_id, message_id, t("files.confirmed", number=aid), [])
        else:
            await ctx.edit_keyboard(chat_id, message_id, t("files.changed", number=aid), [])
        return

    if entry.kind == "retry_task":
        tid = int(entry.payload["task_id"])
        row = await ctx.storage.tasks.atask(tid, chat_id)
        fresh = ctx.workspace_manager.get_workspace(workspace.workspace_key)
        if (
            not row
            or not fresh
            or not ctx.confirmation_is_current(entry)
            or not task_in_workspace(ctx, row, fresh.workspace_key)
            or retry_target(row) != entry.payload["target"]
            or retry_context(ctx, fresh) != entry.payload["context"]
        ):
            await ctx.edit_keyboard(chat_id, message_id, t("confirm.expired"), [])
            return
        try:
            ctx.workspace_manager.checked_directory(fresh.cwd, workspace=fresh)
            submitted = await ctx.scheduler.retry_task(fresh, tid, user_id=entry.owner_id)
        except ValueError as exc:
            await ctx.edit_keyboard(chat_id, message_id, ctx.sanitizer.sanitize(str(exc)), [])
            return
        if submitted.queue_position == 0:
            text = t("tasks.already_retried", number=tid, retry=submitted.task_id)
        else:
            text = t("tasks.retried", number=tid, retry=submitted.task_id, engine=workspace.engine)
        await ctx.edit_keyboard(chat_id, message_id, text, [])
        return

    if entry.kind == "restore_backup":
        if ctx.is_any_busy():
            await ctx.edit_keyboard(chat_id, message_id, t("backup.busy"), [])
            return
        name = str(entry.payload["name"])
        if backup_identity(ctx, name) != entry.payload["identity"]:
            await ctx.edit_keyboard(chat_id, message_id, t("backup.missing"), [])
            return
        activity = acquire_activity(ctx.config.database_path.parent, exclusive=True)
        if activity is None:
            await ctx.edit_keyboard(chat_id, message_id, t("backup.busy"), [])
            return
        with activity:
            try:
                before = await asyncio.to_thread(ctx.backups.restore, name, entry.chat_id, entry.owner_id)
            except Exception as exc:
                await ctx.edit_keyboard(
                    chat_id, message_id, t("backup.restore_failed", error=humanize_error(exc, ctx.sanitizer)), []
                )
                return

            ctx.invalidate_interactions()
            reload_warnings = await _reload_after_backup_restore(ctx)
        if ctx.backups.preserved_locations:
            reload_warnings.append(t("runtime.backup_preserved", count=ctx.backups.preserved_locations))
        warn_suffix = (t("backup.warnings") + t("common.separator").join(reload_warnings)) if reload_warnings else ""
        await ctx.edit_keyboard(
            chat_id,
            message_id,
            t("backup.restored", name=name, snapshot=before.name, warnings=warn_suffix),
            [],
        )
        return

    if entry.kind == "repair_dirs":
        try:
            msg = await asyncio.to_thread(repair_directories, ctx.config, ctx.delivery)
        except Exception as exc:
            msg = t("diagnose.repair_failed", error=humanize_error(exc, ctx.sanitizer))
        await ctx.edit_keyboard(chat_id, message_id, msg, [])
        return

    await ctx.send(chat_id, t("confirm.unknown"), topic_id=topic_id)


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
            elif endpoint_ready(ep) and callable(apply_fn):
                await apply_fn(ep.get("base_url") or None, ep.get("api_key") or None, str(ep.get("auth") or "api_key"))
            if callable(reload_fn):
                await reload_fn()
        except Exception as exc:
            warnings.append(
                t("backup.reload_failed", engine=engine.capabilities.display_name, error=type(exc).__name__)
            )
    return warnings

