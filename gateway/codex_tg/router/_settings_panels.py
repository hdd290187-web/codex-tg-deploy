"""Panel rendering helpers and pending-input dispatcher composed by SettingsMenuService."""
from __future__ import annotations

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config_defaults import is_valid_model_name
from ..credentials import validate_url
from ..models import ProviderModel
from ..pre_instructions import MAX_BYTES, PromptValidationError
from ..storage import WorkspaceRecord
from ..telegram import TelegramError, clean_filename
from ..ui.formatters import format_timestamp_utc, mask_secret, truncate_line
from .context import RouterContext, button_rows, extract_command

MODEL_PAGE_SIZE = 8


def render_home_panel(ctx: RouterContext, ws: WorkspaceRecord) -> tuple[str, list[list[dict[str, str]]]]:
    engine = ctx.registry.require(ws.engine)
    ep_state, ep_url, ep_key = ctx.engine_state(ws.engine)
    prompt = ctx.prompt_state()
    groups = ctx.workspace_manager.list_authorized_groups(active_only=True)
    mode_label = "私聊（按目录隔离）" if ws.mode == "dm" else f"群组 Topic #{ws.topic_id or 0}"
    plan_part = f" · Plan {ws.plan_effort}" if ws.plan_effort else ""

    lines = [
        "⚙️ 工作区设置中心",
        f"模式：{mode_label}",
        f"目录：{truncate_line(ws.cwd, 64)}",
        f"引擎：{engine.capabilities.display_name}",
        f"模型：{ws.model or '默认'} · 思考：{ws.effort or '默认'}{plan_part}",
        f"中转站：{ep_url or '未配置'} · Key：{mask_secret(ep_key)} · 状态：{ep_state}",
        f"前置指令：{'ON' if prompt.enabled else 'OFF'}（{prompt.length} 字符）",
        f"已授权私密群组：{len(groups)} 个",
    ]
    keyboard = [
        [
            {"text": "切换引擎", "callback_data": "cfg:engine"},
            {"text": "模型目录", "callback_data": "cfg:model"},
        ],
        [
            {"text": "Effort / Plan", "callback_data": "cfg:effort"},
            {"text": "中转站凭据", "callback_data": "cfg:endpoint"},
        ],
        [
            {"text": "前置指令", "callback_data": "cfg:instructions"},
            {"text": "群组 Topics", "callback_data": "cfg:groups"},
        ],
    ]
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
    keyboard = [*button_rows(buttons, 2), [{"text": "返回设置", "callback_data": "cfg:home"}]]
    lines = [
        f"🧠 引擎切换（当前：{current.capabilities.display_name}）",
        "各引擎在当前工作区保持独立会话、模型与思考强度设置。",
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

    lines = [f"🤖 {engine.capabilities.display_name} 模型目录（当前：{ws.model or '默认'}）"]
    if entry.get("error"):
        lines.append(f"⚠️ 实时拉取失败：{entry['error']}")
    elif not items:
        lines.append("当前中转站模型列表为空，可点击「自定义模型」手动输入。")
    else:
        lines.append(f"共 {len(items)} 个可用模型 · 第 {safe_page + 1}/{total_pages} 页")
        lines.append("中转站目录声明（未实测）")
        for item in slice_items:
            mark = "✓ " if item.model == ws.model else ""
            lines.append(f"{mark}{item.model}\n{item.capabilities.summary()}")
    if notice:
        lines.append(notice)

    model_buttons = [
        {
            "text": f"{'✓ ' if item.model == ws.model else ''}{item.display_name}"[:32],
            "callback_data": f"mdl:{token}:sel:{start + offset}",
        }
        for offset, item in enumerate(slice_items)
    ]
    keyboard = button_rows(model_buttons, 2)
    nav_row: list[dict[str, str]] = []
    if safe_page > 0:
        nav_row.append({"text": "上一页", "callback_data": f"mdl:{token}:pg:{safe_page - 1}"})
    if safe_page + 1 < total_pages:
        nav_row.append({"text": "下一页", "callback_data": f"mdl:{token}:pg:{safe_page + 1}"})
    nav_row.append({"text": "刷新目录", "callback_data": f"mdl:{token}:ref:0"})
    nav_row.append({"text": "自定义模型", "callback_data": f"mdl:{token}:custom:0"})
    keyboard.extend(button_rows(nav_row, 2))
    keyboard.append([{"text": "返回设置", "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def render_effort_panel(
    ctx: RouterContext, ws: WorkspaceRecord, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    caps = ctx.registry.require(ws.engine).capabilities
    efforts = caps.supported_efforts
    lines = [
        f"🎚️ {caps.display_name} Effort / Plan 思考强度",
        f"当前 Effort：{ws.effort or '默认'} · Plan Effort：{ws.plan_effort or '跟随默认'}",
        f"支持档位：{' / '.join(efforts)}",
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
        [{"text": "返回设置", "callback_data": "cfg:home"}],
    ]
    return "\n".join(lines), keyboard


def render_endpoint_panel(ctx: RouterContext) -> tuple[str, list[list[dict[str, str]]]]:
    lines = ["🌐 中转站凭据设置（所有引擎统一管理，Key 仅脱敏展示）"]
    keyboard: list[list[dict[str, str]]] = []
    for eng in ctx.registry.all():
        eid = eng.engine_id
        name = eng.capabilities.display_name
        state, url, key = ctx.engine_state(eid)
        lines.extend(["", f"• {name}：{url or '未配置'}", f"  Key：{mask_secret(key)} · 状态：{state}"])
        keyboard.append(
            [
                {"text": f"配置 {name}", "callback_data": f"ep:cfg:{eid}"},
                {"text": "改 Key", "callback_data": f"ep:key:{eid}"},
                {"text": "测试", "callback_data": f"ep:test:{eid}"},
            ]
        )
    keyboard.append([{"text": "返回设置", "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def render_instructions_panel(
    ctx: RouterContext, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    state = ctx.prompt_state()
    lines = [
        "📜 前置指令管理（原生 AGENTS.md / developer_instructions）",
        f"开关：{'ON' if state.enabled else 'OFF'} · 状态：{'已配置' if state.configured else '未配置'}",
        f"字符数：{state.length} · 更新时间：{format_timestamp_utc(state.updated_at)}",
    ]
    if notice:
        lines.append(notice)
    keyboard = [
        [
            {"text": "查看原文", "callback_data": "ins:show"},
            {"text": "编辑(发文本或.txt)", "callback_data": "ins:edit"},
        ],
        [
            {"text": "开启", "callback_data": "ins:on"},
            {"text": "关闭", "callback_data": "ins:off"},
        ],
        [
            {"text": "清空", "callback_data": "ins:clear"},
            {"text": "返回设置", "callback_data": "cfg:home"},
        ],
    ]
    return "\n".join(lines), keyboard


def render_groups_panel(
    ctx: RouterContext, *, notice: str = ""
) -> tuple[str, list[list[dict[str, str]]]]:
    groups = ctx.workspace_manager.list_authorized_groups(active_only=True)
    lines = [
        "👥 授权私密群组 Topics 管理",
        "在私密超级群（开启 Topics）中由管理员发送 /bindgroup 即可绑定，发送 /bindgroup unbind 可解绑。",
    ]
    keyboard: list[list[dict[str, str]]] = []
    if not groups:
        lines.append("\n当前尚未绑定任何私密群组。")
    else:
        lines.append("")
        for grp in groups:
            title = grp.title or "未命名私密群"
            lines.append(f"• {truncate_line(title, 36)}（`{grp.chat_id}`）")
            keyboard.append(
                [
                    {
                        "text": f"解绑 {truncate_line(title, 18)} ({grp.chat_id})",
                        "callback_data": f"grp:unbind:{grp.chat_id}",
                    }
                ]
            )
    if notice:
        lines.append("\n" + notice)
    keyboard.append([{"text": "返回设置", "callback_data": "cfg:home"}])
    return "\n".join(lines), keyboard


def _append_sync_warnings(ctx: RouterContext, message: str) -> str:
    if not ctx.last_prompt_sync_warnings:
        return message
    return f"{message}\n⚠️ 同步提醒：{'；'.join(ctx.last_prompt_sync_warnings)}"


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
            await ctx.send(chat_id, "仅支持 UTF-8 `.txt` 文件。", topic_id=topic_id)
            return True
        declared = int(doc.get("file_size") or 0)
        if declared > MAX_BYTES:
            await ctx.send(chat_id, f"TXT 文件不能超过 {MAX_BYTES // 1024} KiB。", topic_id=topic_id)
            return True
        try:
            with tempfile.TemporaryDirectory(
                prefix=".preinst-", dir=ctx.config.database_path.parent
            ) as tmp_dir:
                target = Path(tmp_dir) / "instructions.txt"
                await ctx.telegram.download(str(doc["file_id"]), target, MAX_BYTES)
                raw_bytes = target.read_bytes()
                if len(raw_bytes) > MAX_BYTES:
                    raise PromptValidationError("TXT 文件不能超过 128 KiB")
                decoded = raw_bytes.decode("utf-8")
                if not decoded.strip():
                    raise PromptValidationError("TXT 文件为空；如需清空请在 /settings 前置指令中点击清空")
                ctx.save_pre_instructions(decoded, enabled=True)
        except (OSError, UnicodeError, PromptValidationError, TelegramError) as exc:
            detail = str(exc) if isinstance(exc, PromptValidationError) else "文件下载失败或不是有效 UTF-8 文本"
            await ctx.send(chat_id, f"前置指令保存失败：{detail}", topic_id=topic_id)
            return True
        ctx.pending_inputs.clear(workspace.workspace_key)
        if message_id:
            await ctx.telegram.delete_message(chat_id, message_id)
        await ctx.send(
            chat_id,
            _append_sync_warnings(ctx, "✓ 前置指令已从 .txt 保存、开启并同步至 AGENTS.md。"),
            topic_id=topic_id,
        )
        return True

    if not raw_text.strip():
        await ctx.send(chat_id, "内容为空；如需清空请在 /settings 前置指令中点击清空。", topic_id=topic_id)
        return True
    try:
        ctx.save_pre_instructions(raw_text, enabled=True)
    except PromptValidationError as exc:
        await ctx.send(chat_id, str(exc), topic_id=topic_id)
        return True
    ctx.pending_inputs.clear(workspace.workspace_key)
    if message_id:
        ctx.mark_secret_message(chat_id, message_id)
    await ctx.send(
        chat_id,
        _append_sync_warnings(ctx, "✓ 前置指令已保存、开启并同步至 AGENTS.md。"),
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
        await ctx.send(chat_id, "✓ 已取消当前配置输入。", topic_id=topic_id)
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
        except ValueError as exc:
            await ctx.send(chat_id, f"URL 无效：{exc}；请重新发送或 /cancel 取消。", topic_id=topic_id)
            return True
        ctx.pending_inputs.set(
            workspace.workspace_key, {"kind": "endpoint_key", "engine": eid, "url": validated}
        )
        await ctx.send(
            chat_id, "请发送 API Key（收到后将立即尝试删除原消息），发送 /cancel 取消。", topic_id=topic_id
        )
        return True

    if kind == "endpoint_key":
        eid = str(pending.get("engine") or workspace.engine)
        url = str(pending.get("url") or "")
        if message_id:
            ctx.mark_secret_message(chat_id, message_id)
            await ctx.telegram.delete_message(chat_id, message_id)
        ctx.pending_inputs.clear(workspace.workspace_key)
        try:
            ok, detail = await ctx.save_and_probe_endpoint(
                eid,
                url,
                stripped,
                model=workspace.model if workspace.engine == eid else None,
                effort=workspace.effort if workspace.engine == eid else None,
            )
        except ValueError as exc:
            await ctx.send(chat_id, f"✗ 凭据格式无效：{exc}", topic_id=topic_id)
            return True
        await ctx.send(chat_id, f"{'✓' if ok else '⚠️'} {detail}", topic_id=topic_id)
        return True

    if kind == "custom_model":
        if not is_valid_model_name(stripped):
            await ctx.send(
                chat_id,
                "模型 ID 格式无效，请重新输入（支持字母/数字、. _ : / - 及如 opus[1m] 后缀，长度不超过 128 字符且不允许 ..），或 /cancel 取消。",
                topic_id=topic_id,
            )
            return True
        target_engine = str(pending.get("engine") or workspace.engine)
        ctx.pending_inputs.clear(workspace.workspace_key)
        ctx.workspace_manager.set_model(workspace.workspace_key, stripped, engine=target_engine)
        await ctx.send(chat_id, f"✓ 已将模型设置为 {stripped}。", topic_id=topic_id)
        return True

    return False


async def handle_endpoint_callback(
    ctx: RouterContext,
    callback_id: str,
    data: str,
    workspace: WorkspaceRecord,
    chat_id: int,
    *,
    topic_id: int | None = None,
) -> bool:
    parts = data.split(":", 2)
    if len(parts) != 3 or not ctx.registry.has(parts[2]):
        await ctx.answer_callback(callback_id, "无效中转站按钮", show_alert=True)
        return True
    action, eid = parts[1], parts[2]
    name = ctx.registry.require(eid).capabilities.display_name
    current = ctx.endpoint_for(eid)
    if action == "cfg":
        ctx.pending_inputs.set(workspace.workspace_key, {"kind": "endpoint_url", "engine": eid})
        await ctx.answer_callback(callback_id)
        await ctx.send(
            chat_id,
            f"请发送 {name} 的中转站 Base URL（如 https://relay.example/v1），发送 /cancel 取消。",
            topic_id=topic_id,
        )
        return True
    if action == "key":
        await ctx.answer_callback(callback_id)
        if current.get("base_url"):
            ctx.pending_inputs.set(
                workspace.workspace_key,
                {"kind": "endpoint_key", "engine": eid, "url": str(current["base_url"])},
            )
            await ctx.send(
                chat_id,
                f"请发送 {name} 的新 API Key（收到后立即尝试删除原消息），发送 /cancel 取消。",
                topic_id=topic_id,
            )
        else:
            ctx.pending_inputs.set(workspace.workspace_key, {"kind": "endpoint_url", "engine": eid})
            await ctx.send(chat_id, f"{name} 尚未设置 Base URL，请先发送 Base URL。", topic_id=topic_id)
        return True
    if action == "test":
        await ctx.answer_callback(callback_id, f"正在测试 {name} 连接…")
        ok, detail = await ctx.probe_current_endpoint(eid, workspace)
        await ctx.send(chat_id, f"{'✓' if ok else '✗'} {name} 连接测试：{detail}", topic_id=topic_id)
        return True
    await ctx.answer_callback(callback_id, "未知中转站操作", show_alert=True)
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
            await ctx.send(chat_id, "前置指令尚未配置。", topic_id=topic_id)
        elif state.length > 3200:
            await ctx.send_document(chat_id, ctx.prompt_store.path, "前置指令原文", topic_id=topic_id)
        else:
            await ctx.send(
                chat_id, "前置指令原文：\n" + ctx.prompt_store.read(), topic_id=topic_id, redact_instructions=False
            )
        return True
    if action == "edit":
        ctx.pending_inputs.set(workspace.workspace_key, {"kind": "instructions"})
        await ctx.answer_callback(callback_id)
        await ctx.send(
            chat_id,
            "请直接发送新的前置指令文本，或上传 UTF-8 `.txt` 文件（最大 128 KiB）；发送 /cancel 取消。",
            topic_id=topic_id,
        )
        return True
    if action in {"on", "off"}:
        updated = ctx.set_pre_instructions_enabled(action == "on")
        base_notice = (
            "✓ 前置指令已开启并同步 AGENTS.md。"
            if updated.enabled
            else ("尚未配置内容，请先编辑。" if action == "on" else "前置指令已关闭并同步 AGENTS.md（原文保留）。")
        )
        await ctx.answer_callback(callback_id, base_notice)
        await _refresh(_append_sync_warnings(ctx, base_notice))
        return True
    if action == "clear":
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
            "确定清空前置指令并同步移除 AGENTS.md 受管区块？清空后需重新输入。",
            [[{"text": "确认清空", "callback_data": f"ins:confirm:{tok}"}, {"text": "取消", "callback_data": "ins:cancel"}]],
        )
        return True
    if action == "confirm" and arg:
        entry = ctx.pop_confirm(arg)
        if (
            entry is None
            or entry.kind != "clear_instructions"
            or entry.payload.get("sha256") != ctx.prompt_state().sha256
        ):
            await ctx.answer_callback(callback_id, "清空确认已过期或内容已变化", show_alert=True)
            return True
        ctx.clear_pre_instructions()
        ctx.pending_inputs.clear(workspace.workspace_key)
        await ctx.answer_callback(callback_id, "已清空前置指令")
        await _refresh(_append_sync_warnings(ctx, "✓ 前置指令已清空并关闭。"))
        return True
    if action == "cancel":
        await ctx.answer_callback(callback_id, "已取消")
        await _refresh()
        return True
    await ctx.answer_callback(callback_id, "未知前置指令操作", show_alert=True)
    return True

