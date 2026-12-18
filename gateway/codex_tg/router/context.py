"""Shared router context, command registry, per-workspace pending inputs, and helpers."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..backups import Backups
from ..config import Config
from ..config_sync import ConfigSync
from ..credentials import Credentials, endpoint_ready, official_base_url, validate_key, validate_url
from ..engine.protocol import TokenUsage
from ..engine.registry import EngineRegistry
from ..i18n import locale_scope, t
from ..models import ModelCatalog
from ..operations import DeliveryService
from ..pre_instructions import PromptState, PromptStore, PromptValidationError, validate_prompt
from ..scheduler.task_scheduler import TaskScheduler
from ..storage import UnifiedStorage, WorkspaceRecord
from ..ui.formatters import Sanitizer, humanize_error
from ..workspace.manager import WorkspaceManager

LOG = logging.getLogger("codex_tg.router")

_MENU_NAMES = (
    "help",
    "status",
    "new",
    "sessions",
    "cd",
    "models",
    "context",
    "goal",
    "stop",
    "queue",
    "tasks",
    "files",
    "settings",
    "diagnose",
    "update",
)


def telegram_menu_commands(locale: str) -> tuple[tuple[str, str], ...]:
    with locale_scope(locale):
        return tuple((name, t(f"menu.{name}")) for name in _MENU_NAMES)


TELEGRAM_MENU_COMMANDS = telegram_menu_commands("en")


async def register_bot_commands(telegram: Any) -> None:
    """Default to English and register Chinese for Telegram's two-letter language scope."""
    await telegram.set_my_commands(TELEGRAM_MENU_COMMANDS)
    # Older Telegram adapters only accepted the positional default menu.
    params = inspect.signature(telegram.set_my_commands).parameters.values()
    if any(p.name == "language_code" or p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        await telegram.set_my_commands(telegram_menu_commands("zh-CN"), language_code="zh")


AUXILIARY_COMMANDS: tuple[str, ...] = (
    "language",
    "timezone",
    "retry",
    "steer",
    "compact",
    "batch",
    "syncconfig",
    "run",
    "cancel",
    "sendfile",
    "backup",
    "start",
    "bindgroup",
)

SUPPORTED_COMMANDS: frozenset[str] = frozenset(
    {
        *(f"/{name}" for name, _ in TELEGRAM_MENU_COMMANDS),
        *(f"/{name}" for name in AUXILIARY_COMMANDS),
    }
)


def thread_kwargs(fn: Any, topic_id: int | None) -> dict[str, Any]:
    """Return ``message_thread_id`` kwarg only for non-zero forum topics when supported."""
    if topic_id is None or int(topic_id) == 0:
        return {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "message_thread_id":
            return {"message_thread_id": int(topic_id)}
    return {}


def reply_kwargs(fn: Any, reply_to_message_id: int | None) -> dict[str, Any]:
    """Return ``reply_to_message_id`` kwarg when supported by ``fn``."""
    if reply_to_message_id is None:
        return {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "reply_to_message_id":
            return {"reply_to_message_id": int(reply_to_message_id)}
    return {}


def extract_command(text: str) -> tuple[str, str]:
    """Split ``/cmd@bot arg`` into normalized ``('/cmd', 'arg')``."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", ""
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def extract_topic_id(message: Mapping[str, Any]) -> int | None:
    raw = message.get("message_thread_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def button_rows(
    buttons: list[dict[str, str]], columns: int = 2
) -> list[list[dict[str, str]]]:
    step = max(1, int(columns))
    return [buttons[idx : idx + step] for idx in range(0, len(buttons), step)]


@dataclass(frozen=True, slots=True)
class ConfirmEntry:
    """Short-lived confirmation payload for destructive/side-effecting actions."""

    token: str
    kind: str
    owner_id: int
    chat_id: int
    workspace_key: str
    topic_id: int | None
    payload: dict[str, Any]
    expires_at: float


class PendingInputStore:
    """Workspace-scoped pending interactive input persisted in SQLite meta."""

    _META_KEY = "pending_inputs_v3"

    def __init__(self, storage: UnifiedStorage, *, ttl_seconds: float = 900.0) -> None:
        self._storage = storage
        self._ttl_seconds = max(60.0, float(ttl_seconds))
        self._entries: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        raw = self._storage.db.get_meta(self._META_KEY, "{}")
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for key, value in parsed.items():
            if isinstance(value, dict) and value.get("kind"):
                result[str(key)] = dict(value)
        return result

    def _persist(self) -> None:
        self._storage.db.set_meta(
            self._META_KEY,
            json.dumps(self._entries, ensure_ascii=False, separators=(",", ":")),
        )

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [
            key
            for key, entry in self._entries.items()
            if entry.get("expires_at") and float(entry["expires_at"]) <= now
        ]
        if expired:
            for key in expired:
                self._entries.pop(key, None)
            self._persist()

    def get(self, workspace_key: str) -> dict[str, Any] | None:
        self._prune_expired()
        entry = self._entries.get(workspace_key)
        return dict(entry) if entry is not None else None

    def set(self, workspace_key: str, entry: Mapping[str, Any]) -> None:
        self._prune_expired()
        stored = dict(entry)
        stored.setdefault("expires_at", time.time() + self._ttl_seconds)
        self._entries[workspace_key] = stored
        self._persist()

    def clear(self, workspace_key: str) -> bool:
        existed = workspace_key in self._entries
        self._entries.pop(workspace_key, None)
        if existed:
            self._persist()
        return existed

    def any_pending(self) -> dict[str, dict[str, Any]] | None:
        self._prune_expired()
        return dict(self._entries) if self._entries else None


@dataclass
class RouterContext:
    """Explicit dependency container shared across router commands, callbacks, and menus."""

    config: Config
    storage: UnifiedStorage
    registry: EngineRegistry
    workspace_manager: WorkspaceManager
    scheduler: TaskScheduler
    delivery: DeliveryService
    credentials: Credentials
    model_catalog: ModelCatalog
    prompt_store: PromptStore
    config_sync: ConfigSync
    backups: Backups
    telegram: Any
    sanitizer: Sanitizer
    pending_inputs: PendingInputStore
    spawn_background: Callable[[Coroutine[Any, Any, Any], str], asyncio.Task[Any]]
    batches: Any = None
    _confirm_tokens: dict[str, ConfirmEntry] = field(default_factory=dict)
    last_prompt_sync_warnings: list[str] = field(default_factory=list)

    def resolve_message_workspace(
        self, message: Mapping[str, Any]
    ) -> tuple[WorkspaceRecord, int, int | None, str]:
        chat_obj = message.get("chat")
        chat_id = (
            int(chat_obj["id"])
            if isinstance(chat_obj, Mapping) and chat_obj.get("id") is not None
            else self.config.allowed_chat_id
        )
        chat_type = (
            str(chat_obj.get("type") or "private")
            if isinstance(chat_obj, Mapping)
            else "private"
        )
        topic_id = extract_topic_id(message)
        workspace = self.workspace_manager.resolve_workspace(
            chat_id, topic_id, chat_type=chat_type
        )
        return workspace, chat_id, topic_id, chat_type

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        redact_instructions: bool = True,
    ) -> list[int]:
        if redact_instructions:
            safe_text = self.sanitizer.sanitize(text)
        else:
            secret_only = Sanitizer(
                secrets_provider=self.secret_values,
                include_env_secrets=True,
            )
            safe_text = secret_only.sanitize(text)
        kwargs: dict[str, Any] = {}
        kwargs.update(thread_kwargs(self.telegram.send, topic_id))
        kwargs.update(reply_kwargs(self.telegram.send, reply_to_message_id))
        result = await self.telegram.send(chat_id, safe_text, **kwargs)
        if isinstance(result, list):
            return [int(mid) for mid in result]
        if isinstance(result, int):
            return [result]
        return []

    def _safe_keyboard(self, keyboard: list[list[dict[str, str]]]) -> list[list[dict[str, str]]]:
        # Sanitize captions before delivery. callback_data is an opaque protocol field.
        return [[{**button, "text": self.sanitizer.sanitize(button["text"])} for button in row] for row in keyboard]

    async def send_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        topic_id: int | None = None,
    ) -> int:
        safe_text = self.sanitizer.sanitize(text)
        kwargs = thread_kwargs(self.telegram.send_keyboard, topic_id)
        return int(await self.telegram.send_keyboard(chat_id, safe_text, self._safe_keyboard(keyboard), **kwargs))

    async def edit_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
    ) -> None:
        safe_text = self.sanitizer.sanitize(text)
        await self.telegram.edit_keyboard(chat_id, message_id, safe_text, self._safe_keyboard(keyboard))

    async def send_or_edit_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        message_id: int | None = None,
        topic_id: int | None = None,
    ) -> None:
        if message_id is None:
            await self.send_keyboard(chat_id, text, keyboard, topic_id=topic_id)
        else:
            await self.edit_keyboard(chat_id, message_id, text, keyboard)

    async def send_document(
        self,
        chat_id: int,
        path: Path,
        caption: str = "",
        *,
        topic_id: int | None = None,
    ) -> dict[str, Any]:
        safe_caption = self.sanitizer.sanitize(caption)
        kwargs = thread_kwargs(self.telegram.send_document, topic_id)
        result = await self.telegram.send_document(chat_id, path, safe_caption, **kwargs)
        return dict(result) if isinstance(result, Mapping) else {}

    async def answer_callback(
        self, callback_id: str, text: str = "", *, show_alert: bool = False
    ) -> None:
        safe = self.sanitizer.sanitize(text)[:180] if text else ""
        await self.telegram.answer_callback(callback_id, safe, show_alert)

    def secret_values(self) -> list[str]:
        secrets_list: list[str] = [self.config.telegram_token, self.delivery.delivery_token]
        secrets_list.extend(self.credentials.secrets())
        return [s for s in secrets_list if s]

    def mark_secret_message(self, chat_id: int, message_id: int) -> None:
        if message_id:
            cid = int(chat_id)
            self.storage.db.set_meta(f"last_secret_message_id:{cid}", str(int(message_id)))
            if cid == self.config.allowed_chat_id:
                self.storage.db.set_meta("last_secret_message_id", str(int(message_id)))

    def is_secret_message(self, chat_id: int, message_id: int) -> bool:
        if not message_id:
            return False
        cid = int(chat_id)
        scoped = self.storage.db.get_meta(f"last_secret_message_id:{cid}", "")
        if scoped and int(scoped) == int(message_id):
            return True
        if cid == self.config.allowed_chat_id:
            legacy = self.storage.db.get_meta("last_secret_message_id", "")
            return bool(legacy and int(legacy) == int(message_id))
        return False

    def endpoint_for(self, engine_id: str) -> dict[str, Any]:
        return self.credentials.get(engine_id)

    def engine_state(self, engine_id: str) -> tuple[str, str | None, str | None]:
        endpoint = self.credentials.get(engine_id)
        base_url = str(endpoint["base_url"]) if endpoint.get("base_url") else None
        api_key = str(endpoint["api_key"]) if endpoint.get("api_key") else None
        if endpoint.get("auth") == "login" and endpoint_ready(endpoint):
            return "LOGIN", t("endpoint.login"), None
        configured = endpoint_ready(endpoint)
        state = (
            self.storage.db.get_meta(f"endpoint_state:{engine_id}", "UNTESTED")
            if configured
            else "UNCONFIGURED"
        )
        return state, base_url, api_key

    def endpoint_label(self, engine_id: str) -> str:
        ep = self.endpoint_for(engine_id)
        if not endpoint_ready(ep):
            return t("common.unconfigured")
        if ep.get("auth") == "login":
            return t("endpoint.login")
        url = str(ep["base_url"])
        kind = "endpoint.official" if url == official_base_url(engine_id) else "endpoint.custom"
        return t(kind, url=url)

    async def visible_session_ids(self, workspace: WorkspaceRecord, candidates: set[str]) -> set[str]:
        """Check page IDs and old selection buttons against the same engine and cwd bindings."""
        if not candidates:
            return set()

        def visible() -> set[str]:
            # The engine catalog is global. Limit the query to this page, including old
            # cwd bindings that may no longer be the workspace's active session.
            slots = ",".join("?" for _ in candidates)
            params = (workspace.engine, *candidates)
            owned: set[str] = set()
            foreign: set[str] = set()
            with self.storage.db.connect() as conn:
                rows = conn.execute(
                    f"""SELECT workspace_key, cwd, session_id, chat_id, topic_id, user_id FROM tasks
                        WHERE engine=? AND session_id IN ({slots})
                        UNION SELECT 'dm:' || chat_id, cwd, session_id, chat_id, NULL, ? FROM dm_cwd_sessions
                        WHERE engine=? AND session_id IN ({slots})""",
                    (*params, self.config.allowed_user_id, *params),
                )
                for key, cwd, sid, chat, topic, owner in rows:
                    if (key, cwd, chat, topic, owner) == (
                        workspace.workspace_key,
                        workspace.cwd,
                        workspace.chat_id,
                        workspace.topic_id,
                        self.config.allowed_user_id,
                    ):
                        owned.add(sid)
                    else:
                        foreign.add(sid)

            # A freshly created session need not have a task yet. Topics also keep
            # previous directory bindings in workspace metadata when /cd is used.
            for record in self.storage.sessions.list_workspaces():
                if record.engine == workspace.engine and record.session_id and record.session_id in candidates:
                    if record.workspace_key == workspace.workspace_key and record.cwd == workspace.cwd:
                        owned.add(record.session_id)
                    else:
                        foreign.add(record.session_id)
                if record.mode == "topic":
                    by_engine = record.metadata.get("cwd_sessions") or {}
                    by_cwd = by_engine.get(workspace.engine, {}) if isinstance(by_engine, Mapping) else {}
                    if isinstance(by_cwd, Mapping):
                        for cwd, sid in by_cwd.items():
                            if (
                                isinstance(sid, str)
                                and sid in candidates
                                and (record.workspace_key, cwd) != (workspace.workspace_key, workspace.cwd)
                            ):
                                foreign.add(sid)
            # Legacy single-owner installations also expose CLI history not yet bound
            # to a Gateway task. Never expose these unknown IDs in a Topic.
            if workspace.mode == "dm" and self.config.workspace_root is None:
                owned.update(candidates)
            return owned - foreign

        return await self.storage.db.run(visible)

    def is_workspace_busy(self, workspace_key: str) -> bool:
        return (
            self.scheduler.is_workspace_inflight(workspace_key)
            or self.storage.tasks.active(workspace_key) is not None
            or self.storage.tasks.queue_count(workspace_key=workspace_key) > 0
        )

    def is_any_busy(self) -> bool:
        return (
            self.scheduler.active_count() > 0
            or self.storage.tasks.active() is not None
            or self.storage.tasks.queue_count() > 0
            or self.storage.artifacts.delivery_busy()
            or self.delivery.updating()
        )

    def workspace_usage_for_engine(
        self, workspace: WorkspaceRecord, engine_id: str
    ) -> TokenUsage | None:
        if workspace.engine == engine_id:
            # The scheduler also invalidates pre-compaction samples before a fresh measurement.
            return self.scheduler.latest_usage(workspace.workspace_key, engine_id)
        sessions_map = workspace.metadata.get("sessions")
        session_id = (
            str(sessions_map[engine_id])
            if isinstance(sessions_map, Mapping) and sessions_map.get(engine_id)
            else None
        )
        if session_id is None and workspace.mode == "dm":
            dm_rec = self.storage.sessions.get_dm_cwd_session(
                workspace.chat_id, engine_id, workspace.cwd
            )
            session_id = dm_rec.session_id if dm_rec is not None else None
        if not session_id:
            return None
        engine = self.registry.get(engine_id)
        usage_fn = getattr(engine, "latest_usage", None) if engine is not None else None
        if callable(usage_fn):
            fetched = usage_fn(session_id)
            if isinstance(fetched, TokenUsage):
                return fetched
        return None

    def prompt_state(self) -> PromptState:
        stored = self.storage.sessions.codex_prompt_state()
        try:
            value = self.prompt_store.read()
        except PromptValidationError:
            value = ""
        digest = self.prompt_store.digest(value) if value else ""
        if (
            stored["updated_at"] is None
            or stored["sha256"] != digest
            or stored["length"] != len(value)
        ):
            if value:
                self.prompt_store.save(value)
            enabled = bool(
                (
                    self.config.codex_prompt_enabled
                    if stored["updated_at"] is None
                    else stored["enabled"]
                )
                and value
            )
            self.storage.sessions.set_codex_prompt_state(
                enabled=enabled,
                updated_at=int(self.prompt_store.now()) if value else int(stored["updated_at"] or 0),
                length=len(value),
                sha256=digest,
            )
            stored = self.storage.sessions.codex_prompt_state()
        return PromptState(
            enabled=bool(stored["enabled"] and value),
            configured=bool(value),
            length=len(value),
            sha256=digest,
            updated_at=int(stored["updated_at"]) if stored["updated_at"] else None,
            revision=digest,
        )

    def sync_engines_pre_instructions(self, *, enabled: bool, instructions: str) -> list[str]:
        warnings: list[str] = []
        for engine in self.registry.all():
            cfg = getattr(engine, "config", None)
            if cfg is not None and hasattr(cfg, "prompt_enabled"):
                with contextlib.suppress(Exception):
                    cfg.prompt_enabled = enabled
            sync_fn = getattr(engine, "sync_pre_instructions", None)
            if callable(sync_fn):
                try:
                    sync_fn(enabled=enabled, instructions=instructions)
                except PromptValidationError as exc:
                    msg = t(
                        "instructions.sync_failed",
                        engine=engine.capabilities.display_name,
                        error=humanize_error(exc, self.sanitizer),
                    )
                    LOG.warning("Pre-instructions sync validation error for %s: %s", engine.engine_id, exc)
                    with contextlib.suppress(Exception):
                        self.storage.tasks.add_event("PROMPT_SYNC_ERROR", self.sanitizer.sanitize(msg)[:300])
                    warnings.append(msg)
                except Exception as exc:
                    LOG.warning("Pre-instructions sync failed for %s: %s", engine.engine_id, type(exc).__name__)
        return warnings

    def save_pre_instructions(self, value: str, *, enabled: bool | None = None) -> PromptState:
        validated = validate_prompt(value)
        revision = self.prompt_store.save(validated)
        next_enabled = bool(validated) if enabled is None else bool(enabled and validated)
        self.storage.sessions.set_codex_prompt_state(
            enabled=next_enabled,
            updated_at=self.prompt_store.now(),
            length=len(validated),
            sha256=revision,
        )
        retained = self.storage.tasks.codex_prompt_references()
        if revision:
            retained.add(revision)
        self.prompt_store.prune(retained)
        state = self.prompt_state()
        self.last_prompt_sync_warnings = self.sync_engines_pre_instructions(
            enabled=state.enabled, instructions=validated
        )
        return state

    def set_pre_instructions_enabled(self, enabled: bool) -> PromptState:
        state = self.prompt_state()
        effective = bool(enabled and state.configured)
        self.storage.sessions.set_codex_prompt_state(
            enabled=effective,
            updated_at=self.prompt_store.now(),
            length=state.length,
            sha256=state.sha256,
        )
        updated = self.prompt_state()
        text = self.prompt_store.read() if updated.configured else ""
        self.last_prompt_sync_warnings = self.sync_engines_pre_instructions(
            enabled=updated.enabled, instructions=text
        )
        return updated

    def clear_pre_instructions(self) -> PromptState:
        return self.save_pre_instructions("", enabled=False)

    def developer_instructions_for(
        self, engine_id: str, *, revision: str | None = None
    ) -> tuple[str | None, str]:
        engine = self.registry.get(engine_id)
        cfg = getattr(engine, "config", None) if engine is not None else None
        if revision:
            try:
                loaded = self.prompt_store.load_revision(revision)
            except PromptValidationError:
                loaded = ""
            if getattr(cfg, "prompt_store", None) is not None and getattr(cfg, "prompt_enabled", False):
                return None, revision
            return (loaded or None), revision
        state = self.prompt_state()
        if not state.enabled:
            return None, ""
        if getattr(cfg, "prompt_store", None) is not None and getattr(cfg, "prompt_enabled", False):
            return None, state.revision
        return self.prompt_store.read(), state.revision

    def engine_has_active_runs(self, engine_id: str) -> bool:
        if self.scheduler.has_active_engine_run(engine_id):
            return True
        engine = self.registry.get(engine_id)
        has_active_fn = getattr(engine, "has_active_runs", None) if engine is not None else None
        return bool(callable(has_active_fn) and has_active_fn())

    async def save_endpoint(self, engine_id: str, base_url: str, api_key: str) -> str:
        """Store a fresh credential revision without sending an inference request."""
        validated_url = validate_url(base_url)
        validated_key = validate_key(api_key)
        engine = self.registry.require(engine_id)
        current = self.credentials.get(engine_id)
        same_url = current.get("base_url") == validated_url
        if not same_url and validated_key in self.credentials.secrets():
            return t("endpoint.reuse")
        auth = str(current.get("auth") or "api_key") if same_url else "api_key"
        revision = self.credentials.save(engine_id, validated_url, validated_key, auth)
        self.sanitizer.add_secret(validated_key)
        self.model_catalog.invalidate()
        self.storage.db.set_meta(f"endpoint_state:{engine_id}", "UNTESTED")
        try:
            deferred = await self._apply_endpoint(engine_id, validated_url, validated_key, auth)
        except Exception:
            if self.credentials.current_ref(engine_id) != revision:
                return t("endpoint.changed")
            self.storage.db.set_meta(f"endpoint_state:{engine_id}", "ERROR")
            return t("endpoint.reload_failed", name=engine.capabilities.display_name)
        if self.credentials.current_ref(engine_id) != revision:
            return t("endpoint.changed")
        return t("endpoint.deferred" if deferred else "endpoint.saved", name=engine.capabilities.display_name)

    async def _apply_endpoint(self, engine_id: str, url: str, key: str, auth: str) -> bool:
        async with self.scheduler.endpoint_lock(engine_id):
            current = self.credentials.get(engine_id)
            if (current.get("base_url"), current.get("api_key"), current.get("auth")) != (url, key, auth):
                return True
            engine = self.registry.require(engine_id)
            if self.engine_has_active_runs(engine_id):
                configure = getattr(engine, "configure_endpoint", None)
                if callable(configure):
                    configure(url, key, auth)
                return True
            apply = getattr(engine, "apply_endpoint", None)
            if callable(apply):
                await apply(url, key, auth)
            return False

    async def probe_current_endpoint(self, engine_id: str, workspace: WorkspaceRecord) -> tuple[bool, str]:
        engine = self.registry.require(engine_id)
        revision = self.credentials.current_ref(engine_id)
        endpoint = self.credentials.get(engine_id)
        base_url = str(endpoint.get("base_url") or "")
        api_key = str(endpoint.get("api_key") or "")
        if not endpoint_ready(endpoint) or endpoint.get("auth") == "login":
            return False, t("endpoint.missing", name=engine.capabilities.display_name)
        probe_fn = getattr(engine, "probe_endpoint", None)
        if not callable(probe_fn):
            return False, t("endpoint.unsupported", name=engine.capabilities.display_name)
        model = workspace.model if workspace.engine == engine_id else None
        effort = workspace.effort if workspace.engine == engine_id else None
        try:
            ok, raw_detail, auth = await probe_fn(base_url, api_key, model=model, effort=effort)
        except Exception as exc:
            # A provider exception can contain the original request, including credentials.
            ok, raw_detail, auth = False, t("endpoint.probe_failed", error=type(exc).__name__), None
        if self.credentials.current_ref(engine_id) != revision:
            return False, t("endpoint.changed")
        if ok and auth and auth != endpoint.get("auth"):
            try:
                revision = self.credentials.save(engine_id, base_url, api_key, str(auth))
                await self._apply_endpoint(engine_id, base_url, api_key, str(auth))
            except Exception:
                if self.credentials.current_ref(engine_id) == revision:
                    self.storage.db.set_meta(f"endpoint_state:{engine_id}", "ERROR")
                return False, t("endpoint.auth_failed")
            if self.credentials.current_ref(engine_id) != revision:
                return False, t("endpoint.changed")
        self.storage.db.set_meta(f"endpoint_state:{engine_id}", "READY" if ok else "ERROR")
        if ok:
            return True, t("endpoint.success")
        return False, humanize_error(str(raw_detail).replace(api_key, "[REDACTED]"), self.sanitizer)

    def update_status(self) -> dict[str, Any] | None:
        path = self.config.database_path.parent / "update-status.json"
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None

    def register_confirm(
        self,
        *,
        kind: str,
        chat_id: int,
        workspace_key: str,
        topic_id: int | None,
        payload: Mapping[str, Any],
        ttl_seconds: float = 300.0,
    ) -> str:
        self._prune_confirms()
        while len(self._confirm_tokens) >= 256:
            self._confirm_tokens.pop(next(iter(self._confirm_tokens)))
        token = uuid.uuid4().hex[:24]
        self._confirm_tokens[token] = ConfirmEntry(
            token=token,
            kind=kind,
            owner_id=self.config.allowed_user_id,
            chat_id=int(chat_id),
            workspace_key=workspace_key,
            topic_id=topic_id,
            payload=dict(payload),
            expires_at=time.monotonic() + max(30.0, float(ttl_seconds)),
        )
        return token

    def pop_confirm(
        self,
        token: str,
        *,
        workspace_key: str,
        chat_id: int,
        topic_id: int | None,
        kinds: tuple[str, ...] = (),
    ) -> ConfirmEntry | None:
        """A foreign callback must neither execute nor invalidate the original button."""
        self._prune_confirms()
        entry = self._confirm_tokens.get(token)
        if (
            entry is None
            or entry.owner_id != self.config.allowed_user_id
            or (kinds and entry.kind not in kinds)
            or (entry.workspace_key, entry.chat_id, entry.topic_id) != (workspace_key, chat_id, topic_id)
        ):
            return None
        return self._confirm_tokens.pop(token)

    def pop_message_confirm(
        self,
        kind: str,
        message_id: int,
        *,
        workspace_key: str,
        chat_id: int,
        topic_id: int | None,
    ) -> ConfirmEntry | None:
        """Bind legacy callback data without a token to the exact issued Telegram message."""
        token = next(
            (
                tok
                for tok, item in self._confirm_tokens.items()
                if item.kind == kind and item.chat_id == chat_id and item.payload.get("message_id") == message_id
            ),
            "",
        )
        return self.pop_confirm(token, workspace_key=workspace_key, chat_id=chat_id, topic_id=topic_id, kinds=(kind,))

    def confirmation_is_current(self, entry: ConfirmEntry) -> bool:
        """Recheck authorization after callback acknowledgement or another await."""
        if entry.owner_id != self.config.allowed_user_id or entry.expires_at <= time.monotonic():
            return False
        if entry.chat_id == self.config.allowed_chat_id:
            return entry.topic_id is None
        return self.workspace_manager.is_group_authorized(entry.chat_id)

    def cancel_confirmations(self, kind: str, workspace_key: str) -> None:
        for token, entry in list(self._confirm_tokens.items()):
            if entry.kind == kind and entry.workspace_key == workspace_key:
                del self._confirm_tokens[token]

    def invalidate_interactions(self) -> None:
        """A restored configuration invalidates prompts and approvals from the previous one."""
        self._confirm_tokens.clear()
        for key in self.pending_inputs.any_pending() or {}:
            self.pending_inputs.clear(key)

    def _prune_confirms(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, entry in self._confirm_tokens.items() if entry.expires_at <= now]
        for tok in expired:
            self._confirm_tokens.pop(tok, None)


__all__ = [
    "AUXILIARY_COMMANDS",
    "ConfirmEntry",
    "PendingInputStore",
    "RouterContext",
    "SUPPORTED_COMMANDS",
    "TELEGRAM_MENU_COMMANDS",
    "button_rows",
    "extract_command",
    "extract_topic_id",
    "reply_kwargs",
    "thread_kwargs",
]
