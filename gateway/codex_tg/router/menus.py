"""Unified <= 2-level /settings menu controller and OpsMenuService re-export."""
from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from typing import Any

from ..config_defaults import DEFAULT_CODEX_MODEL
from ..models import ModelCatalog, ModelDiscoveryError, ProviderModel
from ..storage import WorkspaceRecord
from ..ui.formatters import humanize_error
from ._settings_panels import (
    MODEL_PAGE_SIZE,
    dispatch_pending_input,
    handle_endpoint_callback,
    handle_instructions_callback,
    render_effort_panel,
    render_endpoint_panel,
    render_engine_panel,
    render_groups_panel,
    render_home_panel,
    render_instructions_panel,
    render_model_panel,
)
from .context import RouterContext
from .ops_menu import OpsMenuService

_MODEL_MENU_TTL = 900.0


class SettingsMenuService:
    """Pure-composition 2-level settings menu (Depth 1 home -> Depth 2 leaf panels)."""

    def __init__(self, ctx: RouterContext) -> None:
        self.ctx = ctx
        self._model_menus: dict[str, dict[str, Any]] = {}

    def _prune_model_menus(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, item in self._model_menus.items() if float(item["expires_at"]) <= now]
        for tok in expired:
            self._model_menus.pop(tok, None)
        while len(self._model_menus) > 16:
            self._model_menus.pop(next(iter(self._model_menus)), None)

    def _fresh_ws(self, workspace: WorkspaceRecord) -> WorkspaceRecord:
        return self.ctx.workspace_manager.get_workspace(workspace.workspace_key) or workspace

    async def show_home(
        self,
        workspace: WorkspaceRecord,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        text, keyboard = render_home_panel(self.ctx, self._fresh_ws(workspace))
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_engine_panel(
        self,
        workspace: WorkspaceRecord,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
        notice: str = "",
    ) -> None:
        text, keyboard = render_engine_panel(self.ctx, self._fresh_ws(workspace), notice=notice)
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_model_panel(
        self,
        workspace: WorkspaceRecord,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
        refresh: bool = True,
        token: str | None = None,
        page: int = 0,
        notice: str = "",
    ) -> None:
        self._prune_model_menus()
        ws = self._fresh_ws(workspace)
        entry = self._model_menus.get(token) if token else None
        if entry is None or refresh or entry.get("engine") != ws.engine:
            endpoint = self.ctx.endpoint_for(ws.engine)
            models_list: list[ProviderModel] = []
            error_note = ""
            try:
                models_list = await self.ctx.model_catalog.options(ws.engine, endpoint, refresh=refresh)
            except ModelDiscoveryError as exc:
                error_note = str(exc)
            except Exception as exc:
                error_note = humanize_error(exc, self.ctx.sanitizer)
            if token:
                self._model_menus.pop(token, None)
            token = uuid.uuid4().hex[:10]
            entry = {
                "workspace_key": ws.workspace_key,
                "engine": ws.engine,
                "endpoint": ModelCatalog.identity(ws.engine, endpoint),
                "models": models_list,
                "error": error_note,
                "expires_at": time.monotonic() + _MODEL_MENU_TTL,
            }
            self._model_menus[token] = entry
            page = 0
        assert token is not None
        text, keyboard = render_model_panel(
            self.ctx, ws, token=token, entry=entry, page=page, notice=notice
        )
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_effort_panel(
        self,
        workspace: WorkspaceRecord,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
        notice: str = "",
    ) -> None:
        text, keyboard = render_effort_panel(self.ctx, self._fresh_ws(workspace), notice=notice)
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_endpoint_panel(
        self,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        text, keyboard = render_endpoint_panel(self.ctx)
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_instructions_panel(
        self,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
        notice: str = "",
    ) -> None:
        text, keyboard = render_instructions_panel(self.ctx, notice=notice)
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def show_groups_panel(
        self,
        chat_id: int,
        *,
        topic_id: int | None = None,
        message_id: int | None = None,
        notice: str = "",
    ) -> None:
        text, keyboard = render_groups_panel(self.ctx, notice=notice)
        await self.ctx.send_or_edit_keyboard(
            chat_id, text, keyboard, message_id=message_id, topic_id=topic_id
        )

    async def handle_pending_input(
        self,
        workspace: WorkspaceRecord,
        message: Mapping[str, Any],
        raw_text: str,
        chat_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        return await dispatch_pending_input(
            self.ctx, workspace, message, raw_text, chat_id, topic_id=topic_id
        )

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
        prefix = data.split(":", 1)[0]
        if prefix == "cfg":
            return await self._handle_cfg_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
        if prefix == "eng":
            return await self._handle_eng_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
        if prefix == "mdl":
            return await self._handle_mdl_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
        if prefix == "eff":
            return await self._handle_eff_cb(
                callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
        if prefix == "ep":
            return await handle_endpoint_callback(
                self.ctx, callback_id, data, workspace, chat_id, topic_id=topic_id
            )
        if prefix == "ins":
            return await handle_instructions_callback(
                self.ctx, callback_id, data, workspace, chat_id, message_id, topic_id=topic_id
            )
        if prefix == "grp":
            return await self._handle_grp_cb(callback_id, data, chat_id, message_id, topic_id=topic_id)
        return False

    async def _handle_cfg_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        panel = data.split(":", 1)[1]
        await self.ctx.answer_callback(callback_id)
        if panel == "home":
            await self.show_home(workspace, chat_id, topic_id=topic_id, message_id=message_id)
        elif panel == "engine":
            await self.show_engine_panel(workspace, chat_id, topic_id=topic_id, message_id=message_id)
        elif panel == "model":
            await self.show_model_panel(
                workspace, chat_id, topic_id=topic_id, message_id=message_id, refresh=True
            )
        elif panel == "effort":
            await self.show_effort_panel(workspace, chat_id, topic_id=topic_id, message_id=message_id)
        elif panel == "endpoint":
            await self.show_endpoint_panel(chat_id, topic_id=topic_id, message_id=message_id)
        elif panel == "instructions":
            await self.show_instructions_panel(chat_id, topic_id=topic_id, message_id=message_id)
        elif panel == "groups":
            await self.show_groups_panel(chat_id, topic_id=topic_id, message_id=message_id)
        return True

    async def _handle_eng_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        parts = data.split(":", 2)
        if len(parts) != 3 or parts[1] != "set":
            await self.ctx.answer_callback(callback_id, "无效引擎按钮", show_alert=True)
            return True
        try:
            updated = self.ctx.workspace_manager.switch_engine(
                workspace.workspace_key, parts[2], registry=self.ctx.registry
            )
        except (KeyError, ValueError) as exc:
            await self.ctx.answer_callback(callback_id, str(exc), show_alert=True)
            return True
        eng = self.ctx.registry.require(updated.engine)
        ep = self.ctx.endpoint_for(updated.engine)
        notice = (
            f"✓ 已切换至 {eng.capabilities.display_name}。"
            if (ep.get("base_url") and ep.get("api_key"))
            else f"✓ 已切换至 {eng.capabilities.display_name}；请先在「中转站凭据」配置 URL 与 Key。"
        )
        await self.ctx.answer_callback(callback_id, f"已切换至 {eng.capabilities.display_name}")
        await self.show_engine_panel(
            updated, chat_id, topic_id=topic_id, message_id=message_id, notice=notice
        )
        return True

    async def _handle_mdl_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        parts = data.split(":")
        if len(parts) != 4:
            await self.ctx.answer_callback(callback_id, "模型按钮已失效", show_alert=True)
            return True
        _, token, action, arg = parts
        self._prune_model_menus()
        entry = self._model_menus.get(token)
        if entry is None or entry.get("workspace_key") != workspace.workspace_key:
            await self.ctx.answer_callback(callback_id, "模型目录已过期，请重新打开", show_alert=True)
            return True
        if entry.get("engine") != workspace.engine:
            await self.ctx.answer_callback(callback_id, "引擎已切换，请刷新模型目录", show_alert=True)
            return True
        if action != "ref" and entry["endpoint"] != ModelCatalog.identity(
            workspace.engine, self.ctx.endpoint_for(workspace.engine)
        ):
            await self.ctx.answer_callback(callback_id, "中转站已变更，请刷新模型目录", show_alert=True)
            return True
        if action == "pg" and arg.lstrip("-").isdigit():
            await self.ctx.answer_callback(callback_id)
            await self.show_model_panel(
                workspace, chat_id, topic_id=topic_id, message_id=message_id,
                refresh=False, token=token, page=int(arg),
            )
            return True
        if action == "ref":
            await self.ctx.answer_callback(callback_id, "正在刷新目录…")
            await self.show_model_panel(
                workspace, chat_id, topic_id=topic_id, message_id=message_id, refresh=True, token=token
            )
            return True
        if action == "custom":
            self.ctx.pending_inputs.set(
                workspace.workspace_key, {"kind": "custom_model", "engine": workspace.engine}
            )
            await self.ctx.answer_callback(callback_id)
            await self.ctx.send(
                chat_id,
                f"请直接发送自定义模型 ID（例如 {DEFAULT_CODEX_MODEL} 或 claude-sonnet-4-6），发送 /cancel 取消。",
                topic_id=topic_id,
            )
            return True
        if action == "sel" and arg.isdigit():
            models_list: list[ProviderModel] = entry["models"]
            idx = int(arg)
            if idx < 0 or idx >= len(models_list):
                await self.ctx.answer_callback(callback_id, "模型索引无效", show_alert=True)
                return True
            selected = models_list[idx].model
            updated = self.ctx.workspace_manager.set_model(workspace.workspace_key, selected)
            await self.ctx.answer_callback(callback_id, f"已选择模型 {selected}")
            await self.show_model_panel(
                updated, chat_id, topic_id=topic_id, message_id=message_id,
                refresh=False, token=token, page=idx // MODEL_PAGE_SIZE,
                notice=f"✓ 已切换模型为 {selected}",
            )
            return True
        await self.ctx.answer_callback(callback_id, "未知模型操作", show_alert=True)
        return True

    async def _handle_eff_cb(
        self,
        callback_id: str,
        data: str,
        workspace: WorkspaceRecord,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        parts = data.split(":", 2)
        if len(parts) != 3:
            await self.ctx.answer_callback(callback_id, "无效思考强度按钮", show_alert=True)
            return True
        mode, level = parts[1], parts[2]
        engine = self.ctx.registry.require(workspace.engine)
        try:
            if mode == "set":
                updated = self.ctx.workspace_manager.set_effort(
                    workspace.workspace_key, level, registry=self.ctx.registry
                )
                notice = f"✓ 已将思考强度设为 {level}"
            elif mode == "plan":
                base = workspace.effort or engine.capabilities.supported_efforts[0]
                updated = self.ctx.workspace_manager.set_effort(
                    workspace.workspace_key, base, plan_effort=level, registry=self.ctx.registry
                )
                eng_cfg = getattr(engine, "config", None)
                if eng_cfg is not None and hasattr(eng_cfg, "plan_reasoning_effort"):
                    eng_cfg.plan_reasoning_effort = level
                notice = f"✓ 已将 Plan 思考强度设为 {level}"
            else:
                await self.ctx.answer_callback(callback_id, "未知思考强度操作", show_alert=True)
                return True
        except (KeyError, ValueError) as exc:
            await self.ctx.answer_callback(callback_id, str(exc), show_alert=True)
            return True
        await self.ctx.answer_callback(callback_id, notice)
        await self.show_effort_panel(
            updated, chat_id, topic_id=topic_id, message_id=message_id, notice=notice
        )
        return True

    async def _handle_grp_cb(
        self,
        callback_id: str,
        data: str,
        chat_id: int,
        message_id: int,
        *,
        topic_id: int | None = None,
    ) -> bool:
        parts = data.split(":", 2)
        if len(parts) != 3 or parts[1] != "unbind":
            await self.ctx.answer_callback(callback_id, "无效群组按钮", show_alert=True)
            return True
        try:
            target_chat_id = int(parts[2])
        except ValueError:
            await self.ctx.answer_callback(callback_id, "无效群组 ID", show_alert=True)
            return True
        removed = self.ctx.workspace_manager.unbind_group(target_chat_id)
        notice = f"✓ 已解绑群组 `{target_chat_id}`。" if removed else f"群组 `{target_chat_id}` 已不在授权列表。"
        await self.ctx.answer_callback(callback_id, "已解绑" if removed else "无需重复解绑")
        await self.show_groups_panel(
            chat_id, topic_id=topic_id, message_id=message_id, notice=notice
        )
        return True


__all__ = ["OpsMenuService", "SettingsMenuService", "dispatch_pending_input"]
