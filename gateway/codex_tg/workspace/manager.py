"""Authorization and workspace isolation for DMs, groups and optional topics."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..artifacts import validate_directory
from ..boundaries import scoped_directory, topic_root
from ..config import Config
from ..engine.protocol import SessionHandle
from ..engine.registry import EngineRegistry
from ..i18n import t
from ..storage import (
    AuthorizedGroupRecord,
    UnifiedStorage,
    WorkspaceRecord,
    make_dm_workspace_key,
    make_topic_workspace_key,
)

_GROUP_CHAT_TYPES: frozenset[str] = frozenset({"group", "supergroup"})


@dataclass(frozen=True, slots=True)
class EngineDefaults:
    """Default model and effort configuration for a single registered engine."""

    model: str | None
    effort: str | None
    plan_effort: str | None = None


@dataclass(frozen=True, slots=True)
class AuthDecision:
    """Structured authorization verdict for an inbound Telegram message or callback."""

    allowed: bool
    reason: str = ""
    is_bindgroup_bootstrap: bool = False
    chat_id: int = 0
    user_id: int = 0
    chat_type: str = ""

    def __bool__(self) -> bool:
        return self.allowed


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _copy_meta_dict(metadata: Mapping[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = dict(metadata)
    sessions = copied.get("sessions")
    copied["sessions"] = dict(sessions) if isinstance(sessions, Mapping) else {}
    raw_settings = copied.get("engine_settings")
    engine_settings: dict[str, dict[str, str | None]] = {}
    if isinstance(raw_settings, Mapping):
        for eng, cfg in raw_settings.items():
            if isinstance(cfg, Mapping):
                engine_settings[str(eng)] = {
                    "model": str(cfg["model"]) if cfg.get("model") is not None else None,
                    "effort": str(cfg["effort"]) if cfg.get("effort") is not None else None,
                    "plan_effort": (
                        str(cfg["plan_effort"]) if cfg.get("plan_effort") is not None else None
                    ),
                }
    copied["engine_settings"] = engine_settings
    raw_cwd_sessions = copied.get("cwd_sessions")
    cwd_sessions: dict[str, dict[str, str]] = {}
    if isinstance(raw_cwd_sessions, Mapping):
        for eng, mapping in raw_cwd_sessions.items():
            if isinstance(mapping, Mapping):
                cwd_sessions[str(eng)] = {
                    str(k): str(v) for k, v in mapping.items() if v is not None
                }
    copied["cwd_sessions"] = cwd_sessions
    return copied


def _evaluate_auth(
    *,
    config: Config,
    storage: UnifiedStorage,
    user_id: int,
    chat_id: int,
    chat_type: str,
    allow_bindgroup: bool,
    leading_command: str = "",
) -> AuthDecision:
    if user_id != config.allowed_user_id:
        return AuthDecision(
            allowed=False, reason=t("runtime.unauthorized_sender"), chat_id=chat_id, user_id=user_id, chat_type=chat_type
        )
    if chat_type == "private":
        if chat_id == config.allowed_chat_id:
            return AuthDecision(
                allowed=True, reason="authorized_dm", chat_id=chat_id, user_id=user_id, chat_type=chat_type
            )
        return AuthDecision(
            allowed=False, reason=t("runtime.unauthorized_dm"), chat_id=chat_id, user_id=user_id, chat_type=chat_type
        )
    if chat_type in _GROUP_CHAT_TYPES:
        if storage.sessions.is_group_authorized(chat_id, config.allowed_user_id):
            return AuthDecision(
                allowed=True, reason="authorized_group", chat_id=chat_id, user_id=user_id, chat_type=chat_type
            )
        if allow_bindgroup and leading_command == "/bindgroup":
            return AuthDecision(
                allowed=True,
                reason="bindgroup_bootstrap",
                is_bindgroup_bootstrap=True,
                chat_id=chat_id,
                user_id=user_id,
                chat_type=chat_type,
            )
        return AuthDecision(
            allowed=False, reason=t("runtime.unauthorized_group"), chat_id=chat_id, user_id=user_id, chat_type=chat_type
        )
    return AuthDecision(
        allowed=False,
        reason=t("runtime.chat_type", kind=chat_type or "unknown"),
        chat_id=chat_id,
        user_id=user_id,
        chat_type=chat_type,
    )


def _ensure_engine_settings_slot(
    meta: dict[str, Any],
    ws: WorkspaceRecord,
    target_engine: str,
    defaults: EngineDefaults,
) -> dict[str, str | None]:
    existing = meta["engine_settings"].get(target_engine)
    if isinstance(existing, dict):
        return existing
    slot: dict[str, str | None] = {
        "model": ws.model if target_engine == ws.engine else defaults.model,
        "effort": ws.effort if target_engine == ws.engine else defaults.effort,
        "plan_effort": ws.plan_effort if target_engine == ws.engine else defaults.plan_effort,
    }
    meta["engine_settings"][target_engine] = slot
    return slot


class WorkspaceManager:
    """Authorizes DM and group requests and isolates workspaces, directories, and sessions."""

    def __init__(
        self,
        *,
        config: Config,
        storage: UnifiedStorage,
        default_engine: str = "codex",
        default_cwd: str = "/",
        engine_defaults: Mapping[str, EngineDefaults] | None = None,
        bot_username: Callable[[], str | None] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self._bot_username = bot_username
        self.default_engine = default_engine
        self.default_cwd = default_cwd or "/"
        self._engine_defaults: dict[str, EngineDefaults] = (
            dict(engine_defaults)
            if engine_defaults is not None
            else {
                "codex": EngineDefaults(
                    model=config.model,
                    effort=config.reasoning_effort,
                    plan_effort=config.plan_reasoning_effort,
                ),
                "claude": EngineDefaults(
                    model=config.claude_model,
                    effort=config.claude_effort,
                    plan_effort=None,
                ),
            }
        )

    def _defaults_for(self, engine_id: str) -> EngineDefaults:
        return self._engine_defaults.get(engine_id, EngineDefaults(None, None, None))

    def _require_workspace(self, workspace_key: str) -> WorkspaceRecord:
        ws = self.storage.sessions.get_workspace(workspace_key)
        if ws is None:
            raise KeyError(f"Workspace not found: {workspace_key}")
        return ws

    def command_for_bot(self, message: Mapping[str, Any]) -> tuple[str, str] | None:
        """Return (command, argument), ('', '') for plain input, or None to ignore the update."""
        raw = str(message.get("text") or message.get("caption") or "").strip()
        if not raw.startswith("/"):
            return "", ""
        parts = raw.split(maxsplit=1)
        command, addressed, recipient = parts[0].partition("@")
        if addressed:
            # Only getMe identifies this bot. The sender and chat can have unrelated usernames.
            username = self._bot_username() if self._bot_username else None
            if (
                not isinstance(username, str)
                or not re.fullmatch(r"[A-Za-z0-9_]+", recipient)
                or recipient.lower() != username.lower()
            ):
                return None
        return command.lower(), parts[1].strip() if len(parts) > 1 else ""

    def check_message_auth(self, message: Mapping[str, Any]) -> AuthDecision:
        """Check the recipient before inbox admission, pending input, batches or group binding."""
        parsed = self.command_for_bot(message)
        if parsed is None:
            return AuthDecision(allowed=False, reason="command_recipient_mismatch")
        sender = message.get("from")
        chat = message.get("chat")
        return _evaluate_auth(
            config=self.config,
            storage=self.storage,
            user_id=_safe_int(sender.get("id") if isinstance(sender, Mapping) else 0),
            chat_id=_safe_int(chat.get("id") if isinstance(chat, Mapping) else 0),
            chat_type=str(chat.get("type") or "") if isinstance(chat, Mapping) else "",
            allow_bindgroup=True,
            leading_command=parsed[0],
        )

    def check_callback_auth(self, query: Mapping[str, Any]) -> AuthDecision:
        """Strictly authorize an inbound Telegram callback query (no bootstrap exception)."""
        sender = query.get("from")
        message = query.get("message")
        chat = message.get("chat") if isinstance(message, Mapping) else None
        return _evaluate_auth(
            config=self.config,
            storage=self.storage,
            user_id=_safe_int(sender.get("id") if isinstance(sender, Mapping) else 0),
            chat_id=_safe_int(chat.get("id") if isinstance(chat, Mapping) else 0),
            chat_type=str(chat.get("type") or "") if isinstance(chat, Mapping) else "",
            allow_bindgroup=False,
        )

    def bind_group(
        self, chat_id: int, bound_by_user_id: int, title: str = ""
    ) -> AuthorizedGroupRecord:
        """Authorize the entire group for the configured owner."""
        if int(bound_by_user_id) != self.config.allowed_user_id:
            raise PermissionError(t("groups.owner"))
        cid = int(chat_id)
        self.storage.sessions.ensure_chat(int(bound_by_user_id), cid)
        return self.storage.sessions.bind_group(
            cid, int(bound_by_user_id), title=title.strip()[:200]
        )

    def unbind_group(self, chat_id: int) -> bool:
        """Revoke group authorization; takes effect immediately."""
        return self.storage.sessions.unbind_group(int(chat_id))

    def list_authorized_groups(self, active_only: bool = True) -> list[AuthorizedGroupRecord]:
        return self.storage.sessions.list_authorized_groups(active_only=active_only)

    def is_group_authorized(self, chat_id: int) -> bool:
        return self.storage.sessions.is_group_authorized(int(chat_id), self.config.allowed_user_id)

    def get_workspace(self, workspace_key: str) -> WorkspaceRecord | None:
        return self.storage.sessions.get_workspace(workspace_key)

    def resolve_workspace(
        self,
        chat_id: int,
        topic_id: int | None = None,
        chat_type: str = "private",
    ) -> WorkspaceRecord:
        """Resolve or create an isolated DM or group-Topic workspace."""
        cid = int(chat_id)
        if chat_type in _GROUP_CHAT_TYPES or topic_id is not None:
            topic_num = int(topic_id) if topic_id is not None else 0
            resolved_topic: int | None = topic_num
            ws_key = make_topic_workspace_key(cid, topic_num)
            mode = "topic"
        else:
            resolved_topic = None
            ws_key = make_dm_workspace_key(cid)
            mode = "dm"

        existing = self.storage.sessions.get_workspace(ws_key)
        if existing is not None:
            if mode == "topic" and self.config.workspace_root is not None:
                # A migrated Topic can still point at an inaccessible legacy directory.
                topic_root(self.config.workspace_root, cid, resolved_topic or 0, create=True)
            return existing

        self.storage.sessions.ensure_chat(self.config.allowed_user_id, cid)

        engine = self.default_engine
        defaults = self._defaults_for(engine)
        cwd = self.default_cwd
        if mode == "topic" and self.config.workspace_root is not None:
            cwd = str(topic_root(self.config.workspace_root, cid, resolved_topic or 0, create=True))
        session_id: str | None = None
        if mode == "dm":
            saved = self.storage.sessions.get_dm_cwd_session(cid, engine, cwd)
            if saved is not None:
                session_id = saved.session_id

        initial_meta: dict[str, Any] = {
            "sessions": {engine: session_id} if session_id else {},
            "engine_settings": {
                engine: {
                    "model": defaults.model,
                    "effort": defaults.effort,
                    "plan_effort": defaults.plan_effort,
                }
            },
            "cwd_sessions": {},
        }
        return self.storage.sessions.upsert_workspace(
            ws_key,
            chat_id=cid,
            topic_id=resolved_topic,
            mode=mode,
            cwd=cwd,
            engine=engine,
            model=defaults.model,
            effort=defaults.effort,
            plan_effort=defaults.plan_effort,
            session_id=session_id,
            metadata=initial_meta,
        )

    def get_workspace_config(self, workspace_key: str) -> dict[str, Any]:
        ws = self._require_workspace(workspace_key)
        return {
            "workspace_key": ws.workspace_key,
            "chat_id": ws.chat_id,
            "topic_id": ws.topic_id,
            "mode": ws.mode,
            "cwd": ws.cwd,
            "engine": ws.engine,
            "model": ws.model,
            "effort": ws.effort,
            "plan_effort": ws.plan_effort,
            "session_id": ws.session_id,
            "metadata": dict(ws.metadata),
        }

    def checked_directory(self, value: str, current: str = "/", *, workspace: WorkspaceRecord | None = None) -> str:
        directory = validate_directory(value, current)
        root = self.config.workspace_root
        if root is not None and (root.is_symlink() or not Path(directory).is_relative_to(root)):
            raise ValueError(t("runtime.outside_workspace"))
        if workspace is not None and root is not None:
            return str(scoped_directory(root, Path(directory), workspace.chat_id, workspace.topic_id, workspace.workspace_key))
        return directory

    def change_directory(self, workspace_key: str, target_dir: str) -> WorkspaceRecord:
        """Switch workspace cwd with strict session isolation in DM and Topics modes."""
        ws = self._require_workspace(workspace_key)
        new_cwd = self.checked_directory(target_dir, ws.cwd, workspace=ws)
        if new_cwd == ws.cwd:
            return ws

        meta = _copy_meta_dict(ws.metadata)
        if ws.mode == "dm":
            if ws.session_id:
                self.storage.sessions.set_dm_cwd_session(
                    ws.chat_id, ws.engine, ws.cwd, ws.session_id, model=ws.model, effort=ws.effort
                )
            restored = self.storage.sessions.get_dm_cwd_session(ws.chat_id, ws.engine, new_cwd)
            next_session_id = restored.session_id if restored is not None else None
        else:
            eng_cwds = meta["cwd_sessions"].setdefault(ws.engine, {})
            if ws.session_id:
                eng_cwds[ws.cwd] = ws.session_id
            next_session_id = eng_cwds.get(new_cwd)

        if next_session_id:
            meta["sessions"][ws.engine] = next_session_id
        else:
            meta["sessions"].pop(ws.engine, None)

        return self.storage.sessions.upsert_workspace(
            ws.workspace_key,
            chat_id=ws.chat_id,
            topic_id=ws.topic_id,
            mode=ws.mode,
            cwd=new_cwd,
            engine=ws.engine,
            model=ws.model,
            effort=ws.effort,
            plan_effort=ws.plan_effort,
            session_id=next_session_id,
            metadata=meta,
        )

    def switch_engine(
        self,
        workspace_key: str,
        engine_id: str,
        registry: EngineRegistry | None = None,
    ) -> WorkspaceRecord:
        """Switch workspace engine while isolating per-engine sessions, models, and efforts."""
        ws = self._require_workspace(workspace_key)
        normalized = engine_id.strip().lower()
        if registry is not None:
            target_engine = str(registry.require(normalized).engine_id)
        else:
            if normalized not in self._engine_defaults:
                raise ValueError(t("runtime.engine", name=repr(engine_id)))
            target_engine = normalized

        if target_engine == ws.engine:
            return ws

        meta = _copy_meta_dict(ws.metadata)
        meta["engine_settings"][ws.engine] = {
            "model": ws.model,
            "effort": ws.effort,
            "plan_effort": ws.plan_effort,
        }
        if ws.mode == "dm":
            if ws.session_id:
                self.storage.sessions.set_dm_cwd_session(
                    ws.chat_id, ws.engine, ws.cwd, ws.session_id, model=ws.model, effort=ws.effort
                )
            restored = self.storage.sessions.get_dm_cwd_session(ws.chat_id, target_engine, ws.cwd)
            next_session_id = restored.session_id if restored is not None else None
        else:
            if ws.session_id:
                meta["sessions"][ws.engine] = ws.session_id
                meta["cwd_sessions"].setdefault(ws.engine, {})[ws.cwd] = ws.session_id
            next_session_id = meta["cwd_sessions"].get(target_engine, {}).get(ws.cwd)
            if next_session_id:
                meta["sessions"][target_engine] = next_session_id
            else:
                meta["sessions"].pop(target_engine, None)

        saved_cfg = meta["engine_settings"].get(target_engine)
        defaults = self._defaults_for(target_engine)
        next_model = saved_cfg["model"] if saved_cfg and saved_cfg.get("model") else defaults.model
        next_effort = saved_cfg["effort"] if saved_cfg and saved_cfg.get("effort") else defaults.effort
        next_plan = (
            saved_cfg["plan_effort"]
            if saved_cfg and saved_cfg.get("plan_effort") is not None
            else defaults.plan_effort
        )
        return self.storage.sessions.upsert_workspace(
            ws.workspace_key,
            chat_id=ws.chat_id,
            topic_id=ws.topic_id,
            mode=ws.mode,
            cwd=ws.cwd,
            engine=target_engine,
            model=next_model,
            effort=next_effort,
            plan_effort=next_plan,
            session_id=next_session_id,
            metadata=meta,
        )

    def set_model(
        self, workspace_key: str, model: str, *, engine: str | None = None
    ) -> WorkspaceRecord:
        """Update model for the workspace's active or specified engine."""
        cleaned = model.strip()
        if not cleaned:
            raise ValueError(t("runtime.model_empty"))
        ws = self._require_workspace(workspace_key)
        target_engine = (engine or ws.engine).strip().lower()
        meta = _copy_meta_dict(ws.metadata)
        slot = _ensure_engine_settings_slot(meta, ws, target_engine, self._defaults_for(target_engine))
        slot["model"] = cleaned
        return self.storage.sessions.upsert_workspace(
            ws.workspace_key,
            chat_id=ws.chat_id,
            topic_id=ws.topic_id,
            mode=ws.mode,
            cwd=ws.cwd,
            engine=ws.engine,
            model=cleaned if target_engine == ws.engine else ws.model,
            effort=ws.effort,
            plan_effort=ws.plan_effort,
            session_id=ws.session_id,
            metadata=meta,
        )

    def set_effort(
        self,
        workspace_key: str,
        effort: str,
        *,
        plan_effort: str | None = None,
        engine: str | None = None,
        registry: EngineRegistry | None = None,
    ) -> WorkspaceRecord:
        """Update reasoning effort (and optional plan effort) for a workspace."""
        cleaned = effort.strip().lower()
        if not cleaned:
            raise ValueError(t("runtime.effort_empty"))
        ws = self._require_workspace(workspace_key)
        target_engine = (engine or ws.engine).strip().lower()
        cleaned_plan = plan_effort.strip().lower() if plan_effort is not None else None
        if registry is not None:
            caps = registry.require(target_engine).capabilities
            if caps.supported_efforts and cleaned not in caps.supported_efforts:
                raise ValueError(
                    t("runtime.effort", display=caps.display_name, value=repr(cleaned), options="/".join(caps.supported_efforts))
                )
            if cleaned_plan is not None and caps.supported_efforts and cleaned_plan not in caps.supported_efforts:
                raise ValueError(
                    t("runtime.plan_effort", display=caps.display_name, value=repr(cleaned_plan), options="/".join(caps.supported_efforts))
                )

        meta = _copy_meta_dict(ws.metadata)
        slot = _ensure_engine_settings_slot(meta, ws, target_engine, self._defaults_for(target_engine))
        slot["effort"] = cleaned
        if cleaned_plan is not None:
            slot["plan_effort"] = cleaned_plan
        return self.storage.sessions.upsert_workspace(
            ws.workspace_key,
            chat_id=ws.chat_id,
            topic_id=ws.topic_id,
            mode=ws.mode,
            cwd=ws.cwd,
            engine=ws.engine,
            model=ws.model,
            effort=cleaned if target_engine == ws.engine else ws.effort,
            plan_effort=(
                cleaned_plan
                if (cleaned_plan is not None and target_engine == ws.engine)
                else ws.plan_effort
            ),
            session_id=ws.session_id,
            metadata=meta,
        )

    def resolve_session_for_context(
        self, workspace: WorkspaceRecord, engine_id: str, cwd: str
    ) -> str | None:
        """Resolve the isolated session id strictly bound to ``(engine_id, cwd)``."""
        if workspace.engine == engine_id and workspace.cwd == cwd:
            return workspace.session_id
        if workspace.mode == "dm":
            saved = self.storage.sessions.get_dm_cwd_session(workspace.chat_id, engine_id, cwd)
            return saved.session_id if saved is not None else None
        raw_cwd_sessions = workspace.metadata.get("cwd_sessions")
        if isinstance(raw_cwd_sessions, Mapping):
            eng_map = raw_cwd_sessions.get(engine_id)
            if isinstance(eng_map, Mapping) and eng_map.get(cwd):
                return str(eng_map[cwd])
        return None

    def persist_session_id(
        self, workspace: WorkspaceRecord, session_id: str | None
    ) -> WorkspaceRecord:
        """Persist a task's session id without clobbering concurrent cwd/engine/setting changes."""
        latest = self.storage.sessions.get_workspace(workspace.workspace_key) or workspace
        meta = _copy_meta_dict(latest.metadata)
        same_context = latest.engine == workspace.engine and latest.cwd == workspace.cwd

        if latest.mode == "dm":
            if session_id:
                self.storage.sessions.set_dm_cwd_session(
                    latest.chat_id,
                    workspace.engine,
                    workspace.cwd,
                    session_id,
                    model=workspace.model,
                    effort=workspace.effort,
                )
        else:
            eng_cwds = meta["cwd_sessions"].setdefault(workspace.engine, {})
            if session_id:
                eng_cwds[workspace.cwd] = session_id
            else:
                eng_cwds.pop(workspace.cwd, None)

        if same_context:
            if session_id:
                meta["sessions"][workspace.engine] = session_id
            else:
                meta["sessions"].pop(workspace.engine, None)
            return self.storage.sessions.upsert_workspace(
                latest.workspace_key,
                chat_id=latest.chat_id,
                topic_id=latest.topic_id,
                mode=latest.mode,
                cwd=latest.cwd,
                engine=latest.engine,
                model=latest.model,
                effort=latest.effort,
                plan_effort=latest.plan_effort,
                session_id=session_id,
                metadata=meta,
            )

        if latest.mode == "dm":
            return latest

        return self.storage.sessions.upsert_workspace(
            latest.workspace_key,
            chat_id=latest.chat_id,
            topic_id=latest.topic_id,
            mode=latest.mode,
            cwd=latest.cwd,
            engine=latest.engine,
            model=latest.model,
            effort=latest.effort,
            plan_effort=latest.plan_effort,
            session_id=latest.session_id,
            metadata=meta,
        )

    async def ensure_session(
        self,
        workspace: WorkspaceRecord,
        registry: EngineRegistry,
        *,
        developer_instructions: str | None = None,
    ) -> tuple[WorkspaceRecord, SessionHandle]:
        """Resume the workspace's active session or create a fresh one via ``EngineRegistry``."""
        if self.config.workspace_root is not None:
            self.checked_directory(workspace.cwd, workspace=workspace)
        engine = registry.require(workspace.engine)
        if workspace.session_id:
            handle = await engine.resume_session(
                workspace.session_id,
                cwd=workspace.cwd,
                workspace_key=workspace.workspace_key,
                model=workspace.model,
                effort=workspace.effort,
                developer_instructions=developer_instructions,
            )
        else:
            handle = await engine.create_session(
                cwd=workspace.cwd,
                workspace_key=workspace.workspace_key,
                model=workspace.model,
                effort=workspace.effort,
                developer_instructions=developer_instructions,
            )
        return self.persist_session_id(workspace, handle.session_id), handle

    async def create_fresh_session(
        self,
        workspace: WorkspaceRecord,
        registry: EngineRegistry,
        *,
        developer_instructions: str | None = None,
    ) -> tuple[WorkspaceRecord, SessionHandle]:
        """Create and bind a brand-new session for ``workspace``."""
        if self.config.workspace_root is not None:
            self.checked_directory(workspace.cwd, workspace=workspace)
        engine = registry.require(workspace.engine)
        handle = await engine.create_session(
            cwd=workspace.cwd,
            workspace_key=workspace.workspace_key,
            model=workspace.model,
            effort=workspace.effort,
            developer_instructions=developer_instructions,
        )
        return self.persist_session_id(workspace, handle.session_id), handle

    async def select_session(
        self,
        workspace: WorkspaceRecord,
        session_id: str,
        registry: EngineRegistry,
        *,
        developer_instructions: str | None = None,
    ) -> tuple[WorkspaceRecord, SessionHandle]:
        """Attach an existing engine session id to ``workspace``."""
        cleaned_id = session_id.strip()
        if not cleaned_id:
            raise ValueError(t("runtime.session_empty"))
        if self.config.workspace_root is not None and workspace.mode == "topic" and cleaned_id != workspace.session_id:
            with self.storage.db.connect() as conn:
                owned = conn.execute(
                    "SELECT 1 FROM tasks WHERE workspace_key=? AND engine=? AND cwd=? AND session_id=? LIMIT 1",
                    (workspace.workspace_key, workspace.engine, workspace.cwd, cleaned_id),
                ).fetchone()
            if not owned:
                raise ValueError(t("runtime.wrong_topic"))
        if self.config.workspace_root is not None:
            self.checked_directory(workspace.cwd, workspace=workspace)
        engine = registry.require(workspace.engine)
        handle = await engine.resume_session(
            cleaned_id,
            cwd=workspace.cwd,
            workspace_key=workspace.workspace_key,
            model=workspace.model,
            effort=workspace.effort,
            developer_instructions=developer_instructions,
        )
        return self.persist_session_id(workspace, handle.session_id), handle


__all__ = [
    "AuthDecision",
    "EngineDefaults",
    "WorkspaceManager",
]
