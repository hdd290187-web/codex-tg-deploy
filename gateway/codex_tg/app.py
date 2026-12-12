"""Lightweight compositional Gateway v3.0 assembly and runtime entrypoint."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import signal
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

from ._bootstrap import (
    build_default_engines,
    cleanup_expired_uploads,
    default_codex_home,
    download_message_attachment,
    run_maintenance_loop,
    run_update_status_monitor,
    seed_initial_credentials,
    start_engines_resilient,
    sync_initial_config_templates,
)
from .artifacts import validate_directory
from .backups import Backups
from .batches import Batches
from .config import Config
from .config_sync import ConfigSync
from .credentials import Credentials
from .engine.protocol import AgentEngine
from .engine.registry import EngineRegistry
from .health import HealthServer
from .inbox import Inbox
from .models import ModelCatalog
from .operations import DeliveryService
from .pre_instructions import PromptStore, PromptValidationError
from .router import (
    TELEGRAM_MENU_COMMANDS,
    CallbackRouter,
    CommandRouter,
    OpsMenuService,
    PendingInputStore,
    RouterContext,
    SettingsMenuService,
    UpdateLauncher,
    extract_topic_id,
)
from .scheduler import TaskScheduler
from .scheduler._recovery import monitor_recovery
from .scheduler._runner import attachments_from_raw
from .storage import ChatSettingsRecord, UnifiedStorage
from .telegram import Telegram
from .ui.edit_gate import ChatEditGateRegistry
from .ui.formatters import Sanitizer, humanize_error, is_probable_secret
from .workspace import WorkspaceManager

LOG = logging.getLogger("codex_tg")


class Gateway:
    """Pure-composition Telegram Commander Gateway assembling all v3.0 subsystems."""

    def __init__(
        self,
        config: Config,
        *,
        engines: Sequence[AgentEngine] | None = None,
        telegram: Any | None = None,
        model_catalog: ModelCatalog | None = None,
        storage: UnifiedStorage | None = None,
        default_cwd: str = "/",
        update_launcher: UpdateLauncher | None = None,
        board_min_edit_interval: float = 2.0,
        board_heartbeat_interval: float = 5.0,
        board_clock: Callable[[], float] | None = None,
        board_sleeper: Callable[[float], Awaitable[None]] | None = None,
        board_heartbeat_sleeper: Callable[[float], Awaitable[None]] | None = None,
        edit_gate_registry: ChatEditGateRegistry | None = None,
    ) -> None:
        self.config = config
        self.data_dir = config.database_path.parent
        self.storage = storage if storage is not None else UnifiedStorage(config.database_path)
        self.store = self.storage  # Contract alias for Inbox and Batches.
        self.credentials = Credentials(self.data_dir / "credentials.json")
        seed_initial_credentials(config, self.credentials)
        self.prompt_store = PromptStore(self.data_dir / "codex-pre-instructions.txt")
        self.telegram: Any = telegram if telegram is not None else Telegram(config.telegram_token)
        self.model_catalog = model_catalog if model_catalog is not None else ModelCatalog()
        self.config_sync = ConfigSync(self.data_dir, config.release_base_url, config.config_public_key_path)
        self.backups = Backups(
            self.data_dir, config.environment_file or Path("/etc/codex-tg.env"), codex_home=default_codex_home()
        )
        self.stop_event = asyncio.Event()
        self.worker_event = asyncio.Event()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self.bot: dict[str, Any] = {}
        self.started_at = int(time.time())
        self.sanitizer = Sanitizer(secrets_provider=self._secret_values, instructions_provider=self._instruction_values)

        resolved_engines = (
            tuple(engines)
            if engines is not None
            else build_default_engines(config, self.credentials, self.storage.goals, default_cwd=default_cwd)
        )
        self.registry = EngineRegistry(resolved_engines)
        default_engine = self.registry.engine_ids()[0] if len(self.registry) else "codex"
        self.workspace_manager = WorkspaceManager(
            config=config, storage=self.storage, default_engine=default_engine, default_cwd=default_cwd
        )
        self.delivery = DeliveryService(
            data_dir=self.data_dir,
            database_path=config.database_path,
            storage=self.storage,
            telegram=self.telegram,
            allowed_chat_id=config.allowed_chat_id,
            allowed_user_id=config.allowed_user_id,
            secrets_provider=self._secret_values,
            sanitizer=self.sanitizer,
            stop_event=self.stop_event,
        )
        self.pending_inputs = PendingInputStore(self.storage)
        self.scheduler = TaskScheduler(
            storage=self.storage,
            registry=self.registry,
            workspace_manager=self.workspace_manager,
            telegram=self.telegram,
            sanitizer=self.sanitizer,
            delivery_service=self.delivery,
            credentials=self.credentials,
            prompt_provider=self._prompt_provider,
            stop_event=self.stop_event,
            board_min_edit_interval=board_min_edit_interval,
            board_heartbeat_interval=board_heartbeat_interval,
            board_clock=board_clock,
            board_sleeper=board_sleeper,
            board_heartbeat_sleeper=board_heartbeat_sleeper,
            edit_gate_registry=edit_gate_registry,
        )
        self.router_ctx = RouterContext(
            config=config,
            storage=self.storage,
            registry=self.registry,
            workspace_manager=self.workspace_manager,
            scheduler=self.scheduler,
            delivery=self.delivery,
            credentials=self.credentials,
            model_catalog=self.model_catalog,
            prompt_store=self.prompt_store,
            config_sync=self.config_sync,
            backups=self.backups,
            telegram=self.telegram,
            sanitizer=self.sanitizer,
            pending_inputs=self.pending_inputs,
            spawn_background=self.spawn_background,
        )
        self.settings_menu = SettingsMenuService(self.router_ctx)
        self.ops_menu = OpsMenuService(self.router_ctx, update_launcher=update_launcher)
        self.command_router = CommandRouter(self.router_ctx, self.settings_menu, self.ops_menu)
        self.callback_router = CallbackRouter(self.router_ctx, self.settings_menu, self.ops_menu, self.command_router)
        self.batches = Batches(self)
        self.router_ctx.batches = self.batches
        self.inbox = Inbox(self)
        self.health = HealthServer(
            port=config.health_port,
            version=config.version,
            storage=self.storage,
            registry=self.registry,
            telegram=self.telegram,
            active_tasks_provider=self.scheduler.active_count,
            sanitizer=self.sanitizer,
        )

    def _secret_values(self) -> list[str]:
        values: list[str] = [self.config.telegram_token]
        if hasattr(self, "delivery"):
            values.append(self.delivery.delivery_token)
        values.extend(self.credentials.secrets())
        return [s for s in values if s]

    def _instruction_values(self) -> list[str]:
        try:
            text = self.prompt_store.read()
        except PromptValidationError:
            return []
        return [text] if text else []

    def _prompt_provider(self, engine_id: str, *, revision: str | None = None) -> tuple[str | None, str]:
        return self.router_ctx.developer_instructions_for(engine_id, revision=revision)

    def sanitize(self, text: str) -> str:
        return self.sanitizer.sanitize(text)

    @property
    def pending_input(self) -> dict[str, dict[str, Any]] | None:
        return self.pending_inputs.any_pending()

    def authorized(self, message: Mapping[str, Any]) -> bool:
        return bool(self.workspace_manager.check_message_auth(message))

    def authorized_callback(self, query: Mapping[str, Any]) -> bool:
        return bool(self.workspace_manager.check_callback_auth(query))

    def spawn_background(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def wait_background(self) -> None:
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)

    async def save_attachment(self, message: Mapping[str, Any]) -> list[dict[str, str]]:
        return await download_message_attachment(self.config, self.storage, self.telegram, message)

    async def submit_batch_task(
        self, text: str, attachments: list[dict[str, Any]], *, batch_id: int | None = None,
        chat_id: int | None = None, workspace_key: str | None = None, topic_id: int | None = None,
    ) -> int | None:
        resolved_chat = int(chat_id) if chat_id is not None else self.config.allowed_chat_id
        ws = self.workspace_manager.get_workspace(workspace_key) if workspace_key else None
        if ws is None:
            ws = self.workspace_manager.resolve_workspace(
                resolved_chat, topic_id, chat_type="supergroup" if topic_id is not None else "private"
            )
        ep = self.router_ctx.endpoint_for(ws.engine)
        if not ep.get("base_url") or not ep.get("api_key"):
            return None
        try:
            validate_directory(ws.cwd)
        except (ValueError, OSError):
            return None
        submitted = await self.scheduler.submit_task(
            ws,
            user_id=self.config.allowed_user_id,
            text=text,
            attachments=attachments,
            source_ref=f"batch:{batch_id}" if batch_id else None,
            batch_id=batch_id,
        )
        return submitted.task_id

    async def handle_message(self, message: Mapping[str, Any]) -> None:
        auth = self.workspace_manager.check_message_auth(message)
        if not auth:
            LOG.warning("unauthorized message user=%s chat=%s reason=%s", auth.user_id, auth.chat_id, auth.reason)
            return
        if auth.is_bindgroup_bootstrap:
            await self.command_router.handle_bindgroup_bootstrap(
                message, chat_id=auth.chat_id, chat_type=auth.chat_type, sender_id=auth.user_id, topic_id=extract_topic_id(message)
            )
            return
        workspace, chat_id, topic_id, chat_type = self.router_ctx.resolve_message_workspace(message)
        raw_text = str(message.get("text") or message.get("caption") or "")
        stripped = raw_text.strip()
        message_id = int(message.get("message_id") or 0)
        if self.router_ctx.is_secret_message(chat_id, message_id):
            return
        if await self.settings_menu.handle_pending_input(workspace, message, raw_text, chat_id, topic_id=topic_id):
            return
        if is_probable_secret(stripped):
            self.router_ctx.mark_secret_message(chat_id, message_id)
            await self.telegram.delete_message(chat_id, message_id)
            await self.router_ctx.send(
                chat_id, "检测到疑似 API Key 或凭据，已阻止发送给 Agent 并尝试删除原消息；请在 /settings 中配置中转站凭据。", topic_id=topic_id
            )
            return
        if stripped.startswith("/"):
            if await self.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id):
                return
            try:
                await self.command_router.handle(
                    message, workspace, chat_id=chat_id, topic_id=topic_id, chat_type=chat_type, sender_id=auth.user_id
                )
            except Exception as exc:
                await self.router_ctx.send(chat_id, f"命令执行失败：{humanize_error(exc, self.sanitizer)}", topic_id=topic_id)
            return
        reply_obj = message.get("reply_to_message")
        reply_id = int(reply_obj["message_id"]) if isinstance(reply_obj, Mapping) and reply_obj.get("message_id") is not None else None
        steer_ws_key = self.scheduler.resolve_reply_workspace(chat_id, reply_id)
        if steer_ws_key is not None:
            try:
                raw_atts = await self.save_attachment(message)
            except Exception as exc:
                await self.router_ctx.send(chat_id, f"纠偏附件接收失败：{humanize_error(exc, self.sanitizer)}", topic_id=topic_id)
                return
            await self.command_router.dispatch_steer(
                steer_ws_key, chat_id, auth.user_id, stripped or "请结合补充附件调整当前任务。",
                attachments=attachments_from_raw(raw_atts), topic_id=topic_id,
            )
            return
        if await self.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id):
            return
        await self._submit_regular_message(workspace, message, raw_text, stripped, chat_id, topic_id, auth.user_id)

    async def _submit_regular_message(
        self, workspace: Any, message: Mapping[str, Any], raw_text: str, stripped: str, chat_id: int, topic_id: int | None, user_id: int
    ) -> None:
        try:
            attachments = await self.save_attachment(message)
        except Exception as exc:
            await self.router_ctx.send(chat_id, f"文件接收失败：{humanize_error(exc, self.sanitizer)}", topic_id=topic_id)
            return
        task_text = raw_text if stripped else ("请检查我上传的文件，并按内容完成需要的操作。" if attachments else "")
        if not task_text:
            await self.router_ctx.send(chat_id, "请发送任务文字、图片或文件。", topic_id=topic_id)
            return
        try:
            validate_directory(workspace.cwd)
        except (ValueError, OSError):
            await self.router_ctx.send(chat_id, "当前工作目录无效或不可访问，请先使用 /cd 切换。", topic_id=topic_id)
            return
        ep = self.router_ctx.endpoint_for(workspace.engine)
        if not ep.get("base_url") or not ep.get("api_key"):
            await self.router_ctx.send(
                chat_id, "当前引擎尚未配置中转站凭据，请先在 /settings -> 中转站凭据完成配置后再发送任务。", topic_id=topic_id
            )
            return
        uid = message.get("_inbox_update_id")
        submitted = await self.scheduler.submit_task(
            workspace, user_id=user_id, text=task_text, attachments=attachments,
            source_ref=f"telegram:{chat_id}:{uid}" if uid is not None else None,
        )
        msg = (
            f"当前工作区正在执行任务；新任务 #{submitted.thread_task_number} 已加入队列（第 {submitted.queue_position} 位），不会打断当前执行。"
            if submitted.queued_behind_active or submitted.queue_position > 1
            else f"任务 #{submitted.thread_task_number} 已接收。"
        )
        await self.router_ctx.send(chat_id, msg, topic_id=topic_id)

    async def handle_callback(self, query: Mapping[str, Any]) -> None:
        auth = self.workspace_manager.check_callback_auth(query)
        if not auth:
            LOG.warning("unauthorized callback user=%s chat=%s reason=%s", auth.user_id, auth.chat_id, auth.reason)
            return
        msg_obj = query.get("message")
        workspace, chat_id, topic_id, _ = self.router_ctx.resolve_message_workspace(
            msg_obj if isinstance(msg_obj, Mapping) else {}
        )
        try:
            await self.callback_router.handle(query, workspace, chat_id=chat_id, topic_id=topic_id, sender_id=auth.user_id)
        except Exception as exc:
            cb_id = str(query.get("id") or "")
            if cb_id:
                with contextlib.suppress(Exception):
                    await self.router_ctx.answer_callback(cb_id, humanize_error(exc, self.sanitizer)[:160], show_alert=True)

    async def start(self) -> None:
        self.config.upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cleanup_expired_uploads(self.config, self.storage)
        self.delivery.clear_delivery_context()
        await self.storage.artifacts.arecover_deliveries()
        interrupted_tasks = await self.storage.tasks.arecover_interrupted()
        interrupted_goals = await self.storage.goals.arecover_interrupted_goals()
        await self.storage.sessions.aensure_chat(
            self.config.allowed_user_id,
            self.config.allowed_chat_id,
            ChatSettingsRecord(
                model=self.config.model, reasoning_effort=self.config.reasoning_effort,
                plan_reasoning_effort=self.config.plan_reasoning_effort, active_engine=self.workspace_manager.default_engine,
                claude_model=self.config.claude_model, claude_effort=self.config.claude_effort,
            ),
        )
        self.workspace_manager.resolve_workspace(self.config.allowed_chat_id)
        self.bot = await self.telegram.get_me()
        await self.telegram.delete_webhook()
        await self.telegram.set_my_commands(TELEGRAM_MENU_COMMANDS)
        await start_engines_resilient(self)
        await sync_initial_config_templates(self)
        if not self.backups.list():
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.backups.create, "initial-configuration")
        await self.health.start()
        if interrupted_tasks or interrupted_goals:
            with contextlib.suppress(Exception):
                await self.router_ctx.send(
                    self.config.allowed_chat_id,
                    f"重启恢复：{interrupted_tasks} 个任务中断，{interrupted_goals} 个 Goal 已暂停。"
                    "未自动重试，请用 /tasks 或 /goal 查看。",
                )
        await self.storage.tasks.aadd_event("START", f"Gateway v{self.config.version} started")

    async def maintenance(self) -> None:
        await run_maintenance_loop(self)

    async def update_status_monitor(self) -> None:
        await run_update_status_monitor(self)

    async def run(self) -> None:
        await self.start()
        await self.scheduler.start_pending_workers()
        workers = [
            asyncio.create_task(self.inbox.poll(), name="telegram-poll"),
            asyncio.create_task(self.inbox.dispatch(), name="inbox-dispatch"),
            asyncio.create_task(monitor_recovery(self.scheduler), name="task-recovery"),
            asyncio.create_task(self.batches.run(), name="upload-batches"),
            asyncio.create_task(self.delivery.delivery_worker(), name="file-delivery"),
            asyncio.create_task(self.maintenance(), name="maintenance"),
            asyncio.create_task(self.update_status_monitor(), name="update-status-monitor"),
        ]
        ws = self.workspace_manager.resolve_workspace(self.config.allowed_chat_id)
        engine_lines = "\n".join(
            f"{eng.capabilities.display_name}：{self.router_ctx.engine_state(eng.engine_id)[0]}" for eng in self.registry.all()
        )
        try:
            with contextlib.suppress(Exception):
                await self.router_ctx.send(
                    self.config.allowed_chat_id,
                    f"Codex TG Gateway v{self.config.version} 已上线\n主机：{platform.node()} · {platform.system()} {platform.release()}\n默认工作区引擎：{ws.engine} · 目录：{ws.cwd}\n{engine_lines}",
                )
            await self.stop_event.wait()
        finally:
            for task in (*workers, *list(self._background_tasks)):
                task.cancel()
            await asyncio.gather(*workers, *list(self._background_tasks), return_exceptions=True)
            await self.close()

    async def close(self) -> None:
        self.stop_event.set()
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)
        await self.scheduler.shutdown()
        with contextlib.suppress(Exception):
            await self.registry.close_all()
        await self.health.close()
        with contextlib.suppress(Exception):
            await self.telegram.close()
        await self.storage.aclose()


async def async_main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Suppress httpx/httpcore INFO request logs so Telegram Bot API URLs (containing the bot token) never leak.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    gateway = Gateway(Config.from_env())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, gateway.stop_event.set)
    await gateway.run()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(async_main())


if __name__ == "__main__":
    main()
