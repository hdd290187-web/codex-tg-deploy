"""Panel rendering helpers and pending-input dispatcher composed by SettingsMenuService."""
from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config_defaults import is_valid_model_name
from ..credentials import endpoint_ready, execution_mode, official_base_url, validate_url
from ..i18n import t
from ..models import ProviderModel
from ..pre_instructions import MAX_BYTES, PromptValidationError
from ..storage import WorkspaceRecord
from ..telegram import TelegramError, clean_filename
from ..ui.formatters import format_timestamp_utc, humanize_error, mask_secret, truncate_line
from .context import RouterContext, button_rows, extract_command

MODEL_PAGE_SIZE = 8


def render_home_panel(ctx: RouterContext, ws: WorkspaceRecord) -> tuple[str, list[list[dict[str, str]]]]:
    engine = ctx.registry.require(ws.engine)
    mode_label = t("workspace.dm") if ws.mode == "dm" else t("workspace.topic", topic=ws.topic_id or 0)
    plan_part = f" · Plan {ws.plan_effort}" if ws.plan_effort else ""

    lines = [
        t("settings.title"),
        t("settings.mode", mode=mode_label),
        t("common.cwd", cwd=ctx.sanitizer.preview(ws.cwd, 64)),
        t("settings.engine", engine=engine.capabilities.display_name),
        t(
            "settings.model",
            model=ws.model or t("common.default"),
            effort=ws.effort or t("common.default"),
            plan=plan_part,
        ),
        t("permissions.mode", mode=execution_mode()),
    ]
    keyboard = [
        [
            {"text": t("button.engine"), "callback_data": "cfg:engine"},
            {"text": t("button.models"), "callback_data": "cfg:model"},
        ],
        [{"text": t("button.effort"), "callback_data": "cfg:effort"}],
    ]
    if ws.mode == "dm":
        ep_state, _, ep_key = ctx.engine_state(ws.engine)
        prompt = ctx.prompt_state()
        groups = ctx.workspace_manager.list_authorized_groups(active_only=True)
        lines.extend(
            [
                t(
                    "settings.endpoint",
                    url=ctx.endpoint_label(ws.engine),
                    key_hint=t("endpoint.no_key") if ep_state == "LOGIN" else mask_secret(ep_key),
                    state=ep_state,
                ),
                t("status.instructions", enabled="ON" if prompt.enabled else "OFF", length=prompt.length),
                t("settings.groups", count=len(groups)),
            ]
        )
        keyboard[1].append({"text": t("button.endpoint"), "callback_data": "cfg:endpoint"})
        keyboard.append(
            [
                {"text": t("button.instructions"), "callback_data": "cfg:instructions"},
                {"text": t("button.groups"), "callback_data": "cfg:groups"},
            ]
        )
    else:
        lines.append(t("settings.private_hint"))
    keyboard.append([{"text": t("preferences.button"), "callback_data": "cfg:language"}])
    return "\n".join(lines), keyboard


def render_engine_panel(
    ctx: RouterContext, ws: WorkspaceRecord, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    current = ctx.registry.require(ws.engine)
    buttons = [
        {
            "text": f"{'✓ ' if eng.engine_id == ws.engine else ''}{eng.capabilities.display_name}",
            "callback_data": f"eng:set:{eng.engine_id}",
        }
        for eng in ctx.registry.all()
    ]
    keyboard = [*button_rows(buttons, 2), [{"text": t("button.settings"), "callback_data": "cfg:home"}]]
    lines = [
        t("engines.title", name=current.capabilities.display_name),
        t("engines.help"),
    ]
    if notice:
        lines.append(notice)
    return "\n".join(lines), keyboard


def render_model_panel(
    ctx: RouterContext,
    ws: WorkspaceRecord,
    *,
    token: str,
    entry: Mapping[str, Any],
    page: int = 0,
    notice: str = "",
) -> tuple[str, list[list[dict[str, str]]]]:
    engine = ctx.registry.require(ws.engine)
    items: list[ProviderModel] = entry["models"]
    total_pages = max(1, (len(items) + MODEL_PAGE_SIZE - 1) // MODEL_PAGE_SIZE)
    safe_page = max(0, min(int(page), total_pages - 1))
    start = safe_page * MODEL_PAGE_SIZE
    slice_items = items[start : start + MODEL_PAGE_SIZE]

    lines = [t("models.title", engine=engine.capabilities.display_name, model=ws.model or t("common.default"))]
    if entry.get("error"):
        lines.append(
            str(entry["error"]) if entry.get("manual_only") else t("models.refresh_failed", error=entry["error"])
        )
    elif not items:
        lines.append(t("models.empty"))
    else:
        lines.append(t("models.page", count=len(items), page=safe_page + 1, pages=total_pages))
        lines.append(t("models.unverified"))
        for item in slice_items:
            mark = "✓ " if item.model == ws.model else ""
            lines.append(f"{mark}{item.model}\n{item.capabilities.summary()}")
    if notice:
        lines.append(notice)

    model_buttons = [
        {
            "text": f"{'✓ ' if item.model == ws.model else ''}{ctx.sanitizer.sanitize(item.display_name)}"[:32],
            "callback_data": f"mdl:{token}:sel:{start + offset}",
        }
        for offset, item in enumerate(slice_items)
    ]
    keyboard = button_rows(model_buttons, 2)
    nav_row: list[dict[str, str]] = []
    if safe_page > 0:
        nav_row.append({"text": t("button.previous"), "callback_data": f"mdl:{token}:pg:{safe_page - 1}"})
    if safe_page + 1 < total_pages:
        nav_row.append({"text": t("button.next"), "callback_data": f"mdl:{token}:pg:{safe_page + 1}"})
    nav_row.append({"text": t("button.refresh_models"), "callback_data": f"mdl:{token}:ref:0"})
    nav_row.append({"text": t("button.custom_model"), "callback_data": f"mdl:{token}:custom:0"})
    keyboard.extend(button_rows(nav_row, 2))
    keyboard.append([{"text": t("button.settings"), "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def render_effort_panel(
    ctx: RouterContext, ws: WorkspaceRecord, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    caps = ctx.registry.require(ws.engine).capabilities
    efforts = caps.supported_efforts
    lines = [
        t("effort.title", engine=caps.display_name),
        t("effort.current", effort=ws.effort or t("common.default"), plan=ws.plan_effort or t("effort.inherit")),
        t("effort.supported", levels=" / ".join(efforts)),
    ]
    if notice:
        lines.append(notice)
    effort_btns = [
        {"text": f"{'✓ ' if ws.effort == lvl else ''}{lvl}", "callback_data": f"eff:set:{lvl}"}
        for lvl in efforts
    ]
    plan_btns = [
        {
            "text": f"{'✓ ' if ws.plan_effort == lvl else ''}Plan:{lvl}",
            "callback_data": f"eff:plan:{lvl}",
        }
        for lvl in efforts
    ]
    keyboard = [
        *button_rows(effort_btns, 3),
        *button_rows(plan_btns, 3),
        [{"text": t("button.settings"), "callback_data": "cfg:home"}],
    ]
    return "\n".join(lines), keyboard


def render_endpoint_panel(ctx: RouterContext) -> tuple[str, list[list[dict[str, str]]]]:
    lines = [t("endpoint.header"), t("endpoint.risk"), t("endpoint.billing")]
    keyboard: list[list[dict[str, str]]] = []
    for eng in ctx.registry.all():
        eid = eng.engine_id
        name = eng.capabilities.display_name
        state, _, key = ctx.engine_state(eid)
        lines.extend(
            [
                "",
                t("common.item", name=name, value=ctx.endpoint_label(eid)),
                t(
                    "endpoint.status",
                    key_hint=t("endpoint.no_key") if state == "LOGIN" else mask_secret(key),
                    state=state,
                ),
            ]
        )
        keyboard.append(
            [
                {"text": t("endpoint.configure", name=name), "callback_data": f"ep:cfg:{eid}"},
                {"text": t("endpoint.change_key"), "callback_data": f"ep:key:{eid}"},
            ]
        )
        keyboard.append([{"text": t("endpoint.use_official", name=name), "callback_data": f"ep:official:{eid}"}])
        if state != "LOGIN":
            keyboard.append([{"text": t("endpoint.test_button", name=name), "callback_data": f"ep:test:{eid}"}])
    keyboard.append([{"text": t("button.settings"), "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def render_instructions_panel(
    ctx: RouterContext, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    state = ctx.prompt_state()
    lines = [
        t("instructions.title"),
        t(
            "instructions.state",
            enabled="ON" if state.enabled else "OFF",
            state=t("common.configured") if state.configured else t("common.unconfigured"),
        ),
        t("instructions.updated", length=state.length, timestamp=format_timestamp_utc(state.updated_at)),
    ]
    if notice:
        lines.append(notice)
    keyboard = [
        [
            {"text": t("instructions.view"), "callback_data": "ins:show"},
            {"text": t("instructions.edit"), "callback_data": "ins:edit"},
        ],
        [
            {"text": t("button.enable"), "callback_data": "ins:on"},
            {"text": t("button.disable"), "callback_data": "ins:off"},
        ],
        [
            {"text": t("button.clear"), "callback_data": "ins:clear"},
            {"text": t("button.settings"), "callback_data": "cfg:home"},
        ],
    ]
    return "\n".join(lines), keyboard


def render_groups_panel(
    ctx: RouterContext, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    groups = ctx.workspace_manager.list_authorized_groups(active_only=True)
    lines = [
        t("groups.title"),
        t("groups.help"),
    ]
    keyboard: list[list[dict[str, str]]] = []
    if not groups:
        lines.append(t("groups.empty"))
    else:
        lines.append("")
        for grp in groups:
            title = ctx.sanitizer.sanitize(grp.title or t("groups.untitled"))
            lines.append(t("groups.item", title=truncate_line(title, 36), chat_id=grp.chat_id))
            keyboard.append(
                [
                    {
                        "text": t("groups.remove", title=truncate_line(title, 18), chat_id=grp.chat_id),
                        "callback_data": f"grp:unbind:{grp.chat_id}",
                    }
                ]
            )
    if notice:
        lines.append("\n" + notice)
    keyboard.append([{"text": t("button.settings"), "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def _append_sync_warnings(ctx: RouterContext, message: str) -> str:
    if not ctx.last_prompt_sync_warnings:
        return message
    return t(
        "instructions.sync_warning", message=message, warnings=t("common.separator").join(ctx.last_prompt_sync_warnings)
    )


async def _consume_instructions_input(
    ctx: RouterContext,
    workspace: WorkspaceRecord,
    message: Mapping[str, Any],
    raw_text: str,
    chat_id: int,
    message_id: int,
    *,
    topic_id: int | None = None,
) -> bool:
    doc = message.get("document")
    if isinstance(doc, Mapping) and doc.get("file_id"):
        if message_id:
            ctx.mark_secret_message(chat_id, message_id)
        filename = clean_filename(str(doc.get("file_name") or ""))
        if not filename.lower().endswith(".txt"):
            await ctx.send(chat_id, t("instructions.utf8"), topic_id=topic_id)
            return True
        declared = int(doc.get("file_size") or 0)
        if declared > MAX_BYTES:
            await ctx.send(chat_id, t("instructions.max_size", limit=MAX_BYTES // 1024), topic_id=topic_id)
            return True
        try:
            with tempfile.TemporaryDirectory(
                prefix=".preinst-", dir=ctx.config.database_path.parent
            ) as tmp_dir:
                target = Path(tmp_dir) / "instructions.txt"
                await ctx.telegram.download(str(doc["file_id"]), target, MAX_BYTES)
                raw_bytes = target.read_bytes()
                if len(raw_bytes) > MAX_BYTES:
                    raise PromptValidationError(t("instructions.too_large"))
                decoded = raw_bytes.decode("utf-8")
                if not decoded.strip():
                    raise PromptValidationError(t("instructions.empty_file"))
                ctx.save_pre_instructions(decoded, enabled=True)
        except (OSError, UnicodeError, PromptValidationError, TelegramError) as exc:
            detail = (
                humanize_error(exc, ctx.sanitizer)
                if isinstance(exc, PromptValidationError)
                else t("instructions.invalid_file")
            )
            await ctx.send(chat_id, t("instructions.save_failed", detail=detail), topic_id=topic_id)
            return True
        ctx.pending_inputs.clear(workspace.workspace_key)
        if message_id:
            await ctx.telegram.delete_message(chat_id, message_id)
        await ctx.send(
            chat_id,
            _append_sync_warnings(ctx, t("instructions.file_saved")),
            topic_id=topic_id,
        )
        return True

    if not raw_text.strip():
        await ctx.send(chat_id, t("instructions.empty_text"), topic_id=topic_id)
        return True
    try:
        ctx.save_pre_instructions(raw_text, enabled=True)
    except PromptValidationError as exc:
        await ctx.send(chat_id, humanize_error(exc, ctx.sanitizer), topic_id=topic_id)
        return True
    ctx.pending_inputs.clear(workspace.workspace_key)
    if message_id:
        ctx.mark_secret_message(chat_id, message_id)
    await ctx.send(
        chat_id,
        _append_sync_warnings(ctx, t("instructions.saved")),
        topic_id=topic_id,
    )
    return True


async def dispatch_pending_input(
    ctx: RouterContext,
    workspace: WorkspaceRecord,
    message: Mapping[str, Any],
    raw_text: str,
    chat_id: int,
    *,
    topic_id: int | None = None,
) -> bool:
    """Process an active workspace-scoped interactive input step."""
    pending = ctx.pending_inputs.get(workspace.workspace_key)
    if pending is None:
        return False
    kind = str(pending.get("kind") or "")
    message_id = int(message.get("message_id") or 0)
    stripped = raw_text.strip()
    cmd, _ = extract_command(stripped)

    if cmd == "/cancel":
        ctx.pending_inputs.clear(workspace.workspace_key)
        await ctx.send(chat_id, t("settings.cancelled"), topic_id=topic_id)
        return True

    if cmd in {"/language", "/timezone"}:
        return False
    if kind in {"endpoint_url", "endpoint_key", "instructions"} and (
        workspace.mode != "dm" or chat_id != ctx.config.allowed_chat_id
    ):
        ctx.pending_inputs.clear(workspace.workspace_key)
        await ctx.send(chat_id, t("endpoint.private"), topic_id=topic_id)
        return True
    if kind == "instructions":
        return await _consume_instructions_input(
            ctx, workspace, message, raw_text, chat_id, message_id, topic_id=topic_id
        )

    if not stripped or stripped.startswith("/"):
        return False

    if kind == "endpoint_url":
        eid = str(pending.get("engine") or workspace.engine)
        try:
            validated = validate_url(stripped)
        except ValueError:
            await ctx.send(chat_id, t("endpoint.invalid_url"), topic_id=topic_id)
            return True
        ctx.pending_inputs.set(
            workspace.workspace_key,
            {"kind": "endpoint_key", "engine": eid, "url": validated, "revision": ctx.credentials.current_ref(eid)},
        )
        await ctx.send(chat_id, t("endpoint.enter_key", url=validated), topic_id=topic_id)
        return True

    if kind == "endpoint_key":
        eid = str(pending.get("engine") or workspace.engine)
        url = str(pending.get("url") or "")
        if message_id:
            ctx.mark_secret_message(chat_id, message_id)
            await ctx.telegram.delete_message(chat_id, message_id)
        ctx.pending_inputs.clear(workspace.workspace_key)
        if pending.get("revision") != ctx.credentials.current_ref(eid):
            await ctx.send(chat_id, t("endpoint.changed"), topic_id=topic_id)
            return True
        try:
            detail = await ctx.save_endpoint(eid, url, stripped)
        except ValueError:
            await ctx.send(chat_id, t("endpoint.invalid_key"), topic_id=topic_id)
            return True
        except OSError:
            await ctx.send(chat_id, t("endpoint.save_failed"), topic_id=topic_id)
            return True
        await ctx.send(chat_id, detail, topic_id=topic_id)
        return True

    if kind == "custom_model":
        if not is_valid_model_name(stripped):
            await ctx.send(
                chat_id,
                t("models.invalid_id"),
                topic_id=topic_id,
            )
            return True
        target_engine = str(pending.get("engine") or workspace.engine)
        ctx.pending_inputs.clear(workspace.workspace_key)
        ctx.workspace_manager.set_model(workspace.workspace_key, stripped, engine=target_engine)
        await ctx.send(chat_id, t("models.saved", model=stripped), topic_id=topic_id)
        return True

    return False


def _test_target(ctx: RouterContext, eid: str, workspace: WorkspaceRecord) -> dict[str, Any]:
    return {
        "engine": eid,
        "revision": ctx.credentials.current_ref(eid),
        "model": workspace.model if workspace.engine == eid else None,
        "effort": workspace.effort if workspace.engine == eid else None,
    }


async def handle_endpoint_callback(
    ctx: RouterContext,
    callback_id: str,
    data: str,
    workspace: WorkspaceRecord,
    chat_id: int,
    *,
    topic_id: int | None = None,
) -> bool:
    if workspace.mode != "dm" or chat_id != ctx.config.allowed_chat_id:
        await ctx.answer_callback(callback_id, t("endpoint.private"), show_alert=True)
        return True
    parts = data.split(":", 2)
    if len(parts) != 3:
        await ctx.answer_callback(callback_id, t("callback.invalid"), show_alert=True)
        return True
    action, arg = parts[1:]
    if action == "confirm":
        entry = ctx.pop_confirm(
            arg, workspace_key=workspace.workspace_key, chat_id=chat_id, topic_id=topic_id, kinds=("endpoint_test",)
        )
        if entry is None:
            await ctx.answer_callback(callback_id, t("endpoint.expired"), show_alert=True)
            return True
        eid = str(entry.payload["engine"])
        if entry.payload != _test_target(
            ctx, eid, ctx.workspace_manager.get_workspace(workspace.workspace_key) or workspace
        ):
            await ctx.answer_callback(callback_id, t("endpoint.changed"), show_alert=True)
            return True
        name = ctx.registry.require(eid).capabilities.display_name
        await ctx.answer_callback(callback_id, t("endpoint.testing", name=name))
        fresh = ctx.workspace_manager.get_workspace(workspace.workspace_key) or workspace
        if not ctx.confirmation_is_current(entry) or entry.payload != _test_target(ctx, eid, fresh):
            await ctx.send(chat_id, t("endpoint.changed"), topic_id=topic_id)
            return True
        ok, detail = await ctx.probe_current_endpoint(eid, fresh)
        await ctx.send(
            chat_id, t("endpoint.result", mark="✓" if ok else "✗", name=name, detail=detail), topic_id=topic_id
        )
        return True
    if not ctx.registry.has(arg):
        await ctx.answer_callback(callback_id, t("callback.invalid"), show_alert=True)
        return True
    eid = arg
    name = ctx.registry.require(eid).capabilities.display_name
    current = ctx.endpoint_for(eid)
    if action in {"cfg", "key", "official"}:
        await ctx.answer_callback(callback_id)
        if action == "official" or (action == "key" and current.get("base_url")):
            url = official_base_url(eid) if action == "official" else str(current["base_url"])
            ctx.pending_inputs.set(
                workspace.workspace_key,
                {
                    "kind": "endpoint_key",
                    "engine": eid,
                    "url": url,
                    "revision": ctx.credentials.current_ref(eid),
                },
            )
            await ctx.send(chat_id, t("endpoint.enter_key", url=url), topic_id=topic_id)
        else:
            ctx.pending_inputs.set(workspace.workspace_key, {"kind": "endpoint_url", "engine": eid})
            await ctx.send(chat_id, t("endpoint.enter_url", name=name), topic_id=topic_id)
        return True
    if action == "test":
        if current.get("auth") == "login":
            await ctx.answer_callback(callback_id, t("endpoint.login_probe"), show_alert=True)
            return True
        if not endpoint_ready(current):
            await ctx.answer_callback(callback_id, t("endpoint.missing", name=name), show_alert=True)
            return True
        target = _test_target(ctx, eid, workspace)
        ctx.cancel_confirmations("endpoint_test", workspace.workspace_key)
        token = ctx.register_confirm(
            kind="endpoint_test",
            chat_id=chat_id,
            workspace_key=workspace.workspace_key,
            topic_id=topic_id,
            payload=target,
            ttl_seconds=120,
        )
        await ctx.answer_callback(callback_id)
        await ctx.send_keyboard(
            chat_id,
            t("endpoint.confirm", name=name, url=current["base_url"], model=target["model"] or t("common.default")),
            [
                [
                    {"text": t("endpoint.accept"), "callback_data": f"ep:confirm:{token}"},
                    {"text": t("button.cancel"), "callback_data": f"ops:cancel:{token}"},
                ]
            ],
            topic_id=topic_id,
        )
        return True
    await ctx.answer_callback(callback_id, t("endpoint.unknown"), show_alert=True)
    return True


async def handle_instructions_callback(
    ctx: RouterContext,
    callback_id: str,
    data: str,
    workspace: WorkspaceRecord,
    chat_id: int,
    message_id: int,
    *,
    topic_id: int | None = None,
) -> bool:
    if workspace.mode != "dm" or chat_id != ctx.config.allowed_chat_id:
        await ctx.answer_callback(callback_id, t("endpoint.private"), show_alert=True)
        return True
    parts = data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    async def _refresh(notice: str = "") -> None:
        text, keyboard = render_instructions_panel(ctx, notice=notice)
        await ctx.send_or_edit_keyboard(chat_id, text, keyboard, message_id=message_id, topic_id=topic_id)

    if action == "show":
        await ctx.answer_callback(callback_id)
        state = ctx.prompt_state()
        if not state.configured:
            await ctx.send(chat_id, t("instructions.empty"), topic_id=topic_id)
        elif state.length > 3200:
            await ctx.send_document(chat_id, ctx.prompt_store.path, t("instructions.original"), topic_id=topic_id)
        else:
            await ctx.send(
                chat_id,
                t("instructions.original_text") + ctx.prompt_store.read(),
                topic_id=topic_id,
                redact_instructions=False,
            )
        return True
    if action == "edit":
        ctx.pending_inputs.set(workspace.workspace_key, {"kind": "instructions"})
        await ctx.answer_callback(callback_id)
        await ctx.send(
            chat_id,
            t("instructions.prompt"),
            topic_id=topic_id,
        )
        return True
    if action in {"on", "off"}:
        updated = ctx.set_pre_instructions_enabled(action == "on")
        base_notice = (
            t("instructions.enabled")
            if updated.enabled
            else (t("instructions.required") if action == "on" else t("instructions.disabled"))
        )
        await ctx.answer_callback(callback_id, base_notice)
        await _refresh(_append_sync_warnings(ctx, base_notice))
        return True
    if action == "clear":
        ctx.cancel_confirmations("clear_instructions", workspace.workspace_key)
        tok = ctx.register_confirm(
            kind="clear_instructions",
            chat_id=chat_id,
            workspace_key=workspace.workspace_key,
            topic_id=topic_id,
            payload={"sha256": ctx.prompt_state().sha256},
        )
        await ctx.answer_callback(callback_id)
        await ctx.edit_keyboard(
            chat_id,
            message_id,
            t("instructions.confirm"),
            [
                [
                    {"text": t("button.confirm_clear"), "callback_data": f"ins:confirm:{tok}"},
                    {"text": t("button.cancel"), "callback_data": "ins:cancel"},
                ]
            ],
        )
        return True
    if action == "confirm" and arg:
        entry = ctx.pop_confirm(
            arg,
            workspace_key=workspace.workspace_key,
            chat_id=chat_id,
            topic_id=topic_id,
            kinds=("clear_instructions",),
        )
        if entry is None or entry.payload.get("sha256") != ctx.prompt_state().sha256:
            await ctx.answer_callback(callback_id, t("instructions.expired"), show_alert=True)
            return True
        ctx.clear_pre_instructions()
        ctx.pending_inputs.clear(workspace.workspace_key)
        await ctx.answer_callback(callback_id, t("instructions.cleared"))
        await _refresh(_append_sync_warnings(ctx, t("instructions.removed")))
        return True
    if action == "cancel":
        ctx.cancel_confirmations("clear_instructions", workspace.workspace_key)
        await ctx.answer_callback(callback_id, t("common.cancelled"))
        await _refresh()
        return True
    await ctx.answer_callback(callback_id, t("instructions.unknown"), show_alert=True)
    return True

