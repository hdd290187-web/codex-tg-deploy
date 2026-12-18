"""Lightweight Gateway assembly and runtime entrypoint."""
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
from .activity import acquire_activity
from .backups import Backups
from .batches import Batches
from .boundaries import topic_root
from .config import Config
from .config_sync import ConfigSync
from .credentials import Credentials, endpoint_ready, workspace_root
from .engine.protocol import AgentEngine
from .engine.registry import EngineRegistry
from .health import HealthServer
from .i18n import locale_scope, normalize_locale, t, timezone_info, workspace_scope
from .inbox import Inbox
from .models import ModelCatalog
from .operations import DeliveryService
from .pre_instructions import PromptStore, PromptValidationError
from .router import (
    CallbackRouter,
    CommandRouter,
    OpsMenuService,
    PendingInputStore,
    RouterContext,
    SettingsMenuService,
    UpdateLauncher,
    extract_topic_id,
    register_bot_commands,
)
from .scheduler import TaskScheduler
from .scheduler._recovery import monitor_recovery
from .scheduler._runner import attachments_from_raw
from .storage import ChatSettingsRecord, UnifiedStorage, make_dm_workspace_key, make_topic_workspace_key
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
        default_cwd: str | None = None,
        seed_from_environment: bool = True,
        update_launcher: UpdateLauncher | None = None,
        board_min_edit_interval: float = 2.0,
        board_heartbeat_interval: float = 5.0,
        board_clock: Callable[[], float] | None = None,
        board_sleeper: Callable[[float], Awaitable[None]] | None = None,
        board_heartbeat_sleeper: Callable[[float], Awaitable[None]] | None = None,
        edit_gate_registry: ChatEditGateRegistry | None = None,
    ) -> None:
        self.config = config
        if default_cwd is None:
            default_cwd = str(config.workspace_root or (workspace_root() if engines is None else config.database_path.parent))
        self.data_dir = config.database_path.parent
        self.storage = storage if storage is not None else UnifiedStorage(config.database_path)
        self._initialize_preferences()
        self.store = self.storage  # Contract alias for Inbox and Batches.
        self.credentials = Credentials(self.data_dir / "credentials.json")
        if seed_from_environment:
            seed_initial_credentials(config, self.credentials)
        self.prompt_store = PromptStore(self.data_dir / "codex-pre-instructions.txt")
        self.telegram: Any = telegram if telegram is not None else Telegram(config.telegram_token)
        self.model_catalog = model_catalog if model_catalog is not None else ModelCatalog()
        self.config_sync = ConfigSync(self.data_dir, config.release_base_url, config.config_public_key_path)
        self.backups = Backups(
            self.data_dir, config.environment_file or Path("/etc/codex-tg.env"),
            codex_home=default_codex_home() if seed_from_environment else self.data_dir / "codex-home",
            workspace_root=config.workspace_root, managed_environment=True, database_path=config.database_path,
        )
        self.stop_event = asyncio.Event()
        self.worker_event = asyncio.Event()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self.bot: dict[str, Any] = {}
        self.started_at = int(time.time())
        self.sanitizer = Sanitizer(secrets_provider=self._secret_values, instructions_provider=self._instruction_values,
                                   include_env_secrets=seed_from_environment)

        resolved_engines = (
            tuple(engines)
            if engines is not None
            else build_default_engines(config, self.credentials, self.storage.goals, default_cwd=default_cwd)
        )
        self.registry = EngineRegistry(resolved_engines)
        default_engine = self.registry.engine_ids()[0] if len(self.registry) else "codex"
        self.workspace_manager = WorkspaceManager(
            config=config, storage=self.storage, default_engine=default_engine, default_cwd=default_cwd,
            bot_username=lambda: self.bot.get("username"),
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
            workspace_root=config.workspace_root,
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

    def _initialize_preferences(self) -> None:
        # Store only metadata, retaining schema 6 so a data backup remains readable by v3.2.
        # Mark the first launch even on an empty database: a reboot must not classify a
        # new, still unused workspace as an upgraded Chinese installation.
        db = self.storage.db
        with db.transaction() as conn:
            if not conn.execute("SELECT 1 FROM meta WHERE key='workspace_locales_v1'").fetchone():
                for prefix, value in (("locale:", "zh-CN"), ("timezone:", "Asia/Shanghai")):
                    conn.execute("INSERT OR IGNORE INTO meta(key,value) SELECT ? || workspace_key, ? FROM workspaces",
                                 (prefix, value))
                conn.execute("INSERT INTO meta(key,value) VALUES('workspace_locales_v1','1')")
            dm = make_dm_workspace_key(self.config.allowed_chat_id)
            if self.config.initial_locale:
                conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
                             ("locale:" + dm, normalize_locale(self.config.initial_locale)))
            if self.config.initial_timezone:
                timezone_info(self.config.initial_timezone)
                conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
                             ("timezone:" + dm, self.config.initial_timezone))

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
        if resolved_chat == self.config.allowed_chat_id:
            if topic_id is not None or workspace_key not in (None, make_dm_workspace_key(resolved_chat)):
                return None
        elif (topic_id is None or workspace_key != make_topic_workspace_key(resolved_chat, topic_id)
              or not self.workspace_manager.is_group_authorized(resolved_chat)):
            return None
        ws = self.workspace_manager.get_workspace(workspace_key) if workspace_key else None
        if ws is None:
            ws = self.workspace_manager.resolve_workspace(
                resolved_chat, topic_id, chat_type="supergroup" if topic_id is not None else "private"
            )
        if ws.chat_id != resolved_chat or ws.topic_id != topic_id:
            return None
        ep = self.router_ctx.endpoint_for(ws.engine)
        if not endpoint_ready(ep):
            return None
        try:
            self.workspace_manager.checked_directory(ws.cwd, workspace=ws)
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
        sender = message.get("from")
        language = str(sender.get("language_code") or "") if isinstance(sender, Mapping) else ""
        if auth.is_bindgroup_bootstrap:
            with locale_scope(language):
                await self.command_router.handle_bindgroup_bootstrap(
                    message, chat_id=auth.chat_id, chat_type=auth.chat_type, sender_id=auth.user_id,
                    topic_id=extract_topic_id(message),
                )
            return
        key = (make_dm_workspace_key(auth.chat_id) if auth.chat_type == "private" else
               make_topic_workspace_key(auth.chat_id, extract_topic_id(message) or 0))
        with workspace_scope(self.storage, key, language):
            await self._handle_authorized_message(message, auth.user_id)

    async def _handle_authorized_message(self, message: Mapping[str, Any], user_id: int) -> None:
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
                chat_id, t("runtime.secret"), topic_id=topic_id
            )
            return
        if stripped.startswith("/"):
            if await self.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id):
                return
            try:
                await self.command_router.handle(
                    message, workspace, chat_id=chat_id, topic_id=topic_id, chat_type=chat_type, sender_id=user_id
                )
            except Exception as exc:
                await self.router_ctx.send(chat_id, t("runtime.command_error", error=humanize_error(exc, self.sanitizer)), topic_id=topic_id)
            return
        reply_obj = message.get("reply_to_message")
        reply_id = int(reply_obj["message_id"]) if isinstance(reply_obj, Mapping) and reply_obj.get("message_id") is not None else None
        steer_ws_key = self.scheduler.resolve_reply_workspace(chat_id, reply_id)
        if steer_ws_key is not None and steer_ws_key != workspace.workspace_key:
            await self.router_ctx.send(chat_id, t("runtime.wrong_topic"), topic_id=topic_id)
            return
        if steer_ws_key is not None:
            try:
                raw_atts = await self.save_attachment(message)
            except Exception as exc:
                await self.router_ctx.send(chat_id, t("runtime.steer_error", error=humanize_error(exc, self.sanitizer)), topic_id=topic_id)
                return
            await self.command_router.dispatch_steer(
                steer_ws_key, chat_id, user_id, stripped or t("runtime.steer_files"),
                attachments=attachments_from_raw(raw_atts), topic_id=topic_id,
            )
            return
        if await self.batches.handle(message, workspace_key=workspace.workspace_key, topic_id=topic_id):
            return
        await self._submit_regular_message(workspace, message, raw_text, stripped, chat_id, topic_id, user_id)

    async def _submit_regular_message(
        self, workspace: Any, message: Mapping[str, Any], raw_text: str, stripped: str, chat_id: int, topic_id: int | None, user_id: int
    ) -> None:
        try:
            attachments = await self.save_attachment(message)
        except Exception as exc:
            await self.router_ctx.send(chat_id, t("runtime.file_error", error=humanize_error(exc, self.sanitizer)), topic_id=topic_id)
            return
        task_text = raw_text if stripped else (t("runtime.read_files") if attachments else "")
        if not task_text:
            await self.router_ctx.send(chat_id, t("runtime.empty"), topic_id=topic_id)
            return
        try:
            self.workspace_manager.checked_directory(workspace.cwd, workspace=workspace)
        except (ValueError, OSError):
            root = self.config.workspace_root
            if root is not None and chat_id != self.config.allowed_chat_id:
                root = topic_root(root, chat_id, topic_id or 0)
            detail = t("runtime.legacy_dir", root=root) if root is not None else t("runtime.bad_cwd")
            await self.router_ctx.send(chat_id, detail, topic_id=topic_id)
            return
        ep = self.router_ctx.endpoint_for(workspace.engine)
        if not endpoint_ready(ep):
            await self.router_ctx.send(
                chat_id, t("runtime.not_configured"), topic_id=topic_id
            )
            return
        uid = message.get("_inbox_update_id")
        submitted = await self.scheduler.submit_task(
            workspace, user_id=user_id, text=task_text, attachments=attachments,
            source_ref=f"telegram:{chat_id}:{uid}" if uid is not None else None,
        )
        msg = (
            t("runtime.queued", number=submitted.thread_task_number, position=submitted.queue_position)
            if submitted.queued_behind_active or submitted.queue_position > 1
            else t("runtime.accepted", number=submitted.thread_task_number)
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
        sender = query.get("from")
        language = str(sender.get("language_code") or "") if isinstance(sender, Mapping) else ""
        with workspace_scope(self.storage, workspace.workspace_key, language):
            try:
                await self.callback_router.handle(query, workspace, chat_id=chat_id, topic_id=topic_id, sender_id=auth.user_id)
            except Exception as exc:
                cb_id = str(query.get("id") or "")
                if cb_id:
                    with contextlib.suppress(Exception):
                        await self.router_ctx.answer_callback(cb_id, humanize_error(exc, self.sanitizer)[:160], show_alert=True)

    async def start(self) -> None:
        with workspace_scope(self.storage, make_dm_workspace_key(self.config.allowed_chat_id)):
            await self._start()

    def _activation_pending(self) -> bool:
        # The manager owns this marker outside the mutable data directory. It
        # contains private recovery details, so the service only checks its name.
        try:
            (self.data_dir.parent / "pending.json").lstat()
        except FileNotFoundError:
            return False
        return True

    async def _wait_for_activation(self) -> None:
        # The manager probes the new process before committing the switch. Until
        # then a rollback would replace this inbox and any new uploads. In
        # particular, do not acknowledge an update by sending the next offset.
        self.health.activation_pending = self._activation_pending()
        await self.health.start()
        if self.health.activation_pending:
            LOG.info("ACTIVATION_PENDING: deferring gateway workers until the host commits the switch")
        while self.health.activation_pending and not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                self.health.activation_pending = self._activation_pending()

    async def _start(self) -> None:
        # Give the host manager an existing service-owned lock inode before
        # readiness, even on a brand-new installation with no active workspace.
        startup_lock = acquire_activity(self.data_dir)
        if startup_lock is not None:
            startup_lock.close()
        self.bot = await self.telegram.get_me()
        hook = await self.telegram.get_webhook_info()
        if hook.get("url") != "":
            raise RuntimeError(t("runtime.webhook_active"))
        self.config.upload_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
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
        await register_bot_commands(self.telegram)
        await start_engines_resilient(self)
        await sync_initial_config_templates(self)
        if not self.backups.list():
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.backups.create, "initial-configuration")
        await self._wait_for_activation()
        if self.stop_event.is_set():
            return
        cleanup_expired_uploads(self.config, self.storage)
        if interrupted_tasks or interrupted_goals:
            with contextlib.suppress(Exception):
                await self.router_ctx.send(
                    self.config.allowed_chat_id,
                    t("runtime.restart", tasks=interrupted_tasks, goals=interrupted_goals),
                )
        await self.storage.tasks.aadd_event("START", f"Gateway v{self.config.version} started")

    async def maintenance(self) -> None:
        await run_maintenance_loop(self)

    async def update_status_monitor(self) -> None:
        await run_update_status_monitor(self)

    async def run(self) -> None:
        try:
            await self.start()
        except BaseException:
            await self.close()
            raise
        if self.stop_event.is_set():
            await self.close()
            return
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
        # A dead dispatcher must not leave a healthy-looking process behind.
        # Fail the service so systemd can recover durable claims on restart.
        stopping = asyncio.create_task(self.stop_event.wait(), name="gateway-stop")
        try:
            ws = self.workspace_manager.resolve_workspace(self.config.allowed_chat_id)
            with workspace_scope(self.storage, ws.workspace_key), contextlib.suppress(Exception):
                engine_lines = "\n".join(
                    t("runtime.engine_state", engine=eng.capabilities.display_name,
                      state=self.router_ctx.engine_state(eng.engine_id)[0]) for eng in self.registry.all()
                )
                await self.router_ctx.send(
                    self.config.allowed_chat_id,
                    t("runtime.online", version=self.config.version, host=f"{platform.node()} · {platform.system()} {platform.release()}", engine=ws.engine, cwd=ws.cwd, states=engine_lines),
                )
            done, _ = await asyncio.wait([stopping, *workers], return_when=asyncio.FIRST_COMPLETED)
            if not self.stop_event.is_set():
                failed = next(iter(done))
                reason = type(failed.exception()).__name__ if not failed.cancelled() else "cancelled"
                raise RuntimeError(f"Gateway worker {failed.get_name()} exited early ({reason})")
        finally:
            for task in (stopping, *workers, *list(self._background_tasks)):
                task.cancel()
            await asyncio.gather(stopping, *workers, *list(self._background_tasks), return_exceptions=True)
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
