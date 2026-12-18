"""Session, workspace, authorized-group, and chat settings persistence."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from . import _session_ops as _ops
from .db import StorageDB


def make_dm_workspace_key(chat_id: int) -> str:
    """Return canonical workspace key for a direct-message chat."""
    return f"dm:{chat_id}"


def make_topic_workspace_key(chat_id: int, topic_id: int) -> str:
    """Return canonical workspace key for a forum topic in an authorized group."""
    return f"topic:{chat_id}:{topic_id}"


def _decode_metadata(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _opt_int(value: Any) -> int | None:
    return int(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class ChatSettingsRecord:
    """Per-chat engine, model, and reasoning effort settings."""

    model: str
    reasoning_effort: str
    plan_reasoning_effort: str
    model_verified: bool = False
    active_engine: str = "codex"
    claude_model: str = "sonnet"
    claude_effort: str = "high"
    claude_verified: bool = False

    def for_engine(self, engine: str) -> tuple[str, str, bool]:
        if engine == "claude":
            return self.claude_model, self.claude_effort, self.claude_verified
        return self.model, self.reasoning_effort, self.model_verified


@dataclass(frozen=True, slots=True)
class AuthorizedGroupRecord:
    """Private Telegram group explicitly authorized for forum-topic workspaces."""

    chat_id: int
    title: str
    bound_by_user_id: int
    bound_at: int
    active: bool


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    """Isolated DM or Telegram Topic workspace configuration and active session."""

    workspace_key: str
    chat_id: int
    topic_id: int | None
    mode: str
    cwd: str
    engine: str
    model: str | None = None
    effort: str | None = None
    plan_effort: str | None = None
    session_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: int = 0
    updated_at: int = 0


@dataclass(frozen=True, slots=True)
class DmCwdSessionRecord:
    """Per-directory session mapping for DM ``/cd`` isolation."""

    chat_id: int
    engine: str
    cwd: str
    session_id: str
    model: str | None = None
    effort: str | None = None
    updated_at: int = 0


def _row_to_group(row: Mapping[str, Any]) -> AuthorizedGroupRecord:
    return AuthorizedGroupRecord(
        chat_id=int(row["chat_id"]),
        title=str(row["title"] or ""),
        bound_by_user_id=int(row["bound_by_user_id"]),
        bound_at=int(row["bound_at"]),
        active=bool(row["active"]),
    )


def _row_to_workspace(row: Mapping[str, Any]) -> WorkspaceRecord:
    return WorkspaceRecord(
        workspace_key=str(row["workspace_key"]),
        chat_id=int(row["chat_id"]),
        topic_id=_opt_int(row["topic_id"]),
        mode=str(row["mode"]),
        cwd=str(row["cwd"]),
        engine=str(row["engine"]),
        model=_opt_str(row["model"]),
        effort=_opt_str(row["effort"]),
        plan_effort=_opt_str(row["plan_effort"]),
        session_id=_opt_str(row["session_id"]),
        metadata=_decode_metadata(row["metadata_json"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _row_to_dm_cwd_session(row: Mapping[str, Any]) -> DmCwdSessionRecord:
    return DmCwdSessionRecord(
        chat_id=int(row["chat_id"]),
        engine=str(row["engine"]),
        cwd=str(row["cwd"]),
        session_id=str(row["session_id"]),
        model=_opt_str(row["model"]),
        effort=_opt_str(row["effort"]),
        updated_at=int(row["updated_at"]),
    )


def _row_to_chat_settings(row: Mapping[str, Any]) -> ChatSettingsRecord:
    reasoning = str(row["reasoning_effort"] or "medium")
    return ChatSettingsRecord(
        model=str(row["model"] or "default"),
        reasoning_effort=reasoning,
        plan_reasoning_effort=str(row["plan_reasoning_effort"] or reasoning),
        model_verified=bool(row["model_verified"]),
        active_engine=str(row["active_engine"] or "codex"),
        claude_model=str(row["claude_model"] or "sonnet"),
        claude_effort=str(row["claude_effort"] or "high"),
        claude_verified=bool(row["claude_verified"]),
    )


class SessionStore:
    """Repository for groups, workspaces, DM per-cwd sessions, and legacy chat state."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    # Authorized private groups
    def bind_group(
        self, chat_id: int, bound_by_user_id: int, title: str = ""
    ) -> AuthorizedGroupRecord:
        return _row_to_group(_ops.bind_group_row(self.db, chat_id, bound_by_user_id, title))

    async def abind_group(
        self, chat_id: int, bound_by_user_id: int, title: str = ""
    ) -> AuthorizedGroupRecord:
        return await self.db.run(self.bind_group, chat_id, bound_by_user_id, title)

    def unbind_group(self, chat_id: int) -> bool:
        return _ops.unbind_group_row(self.db, chat_id)

    async def aunbind_group(self, chat_id: int) -> bool:
        return await self.db.run(self.unbind_group, chat_id)

    def is_group_authorized(self, chat_id: int, owner: int | None = None) -> bool:
        return _ops.is_group_authorized_row(self.db, chat_id, owner)

    async def ais_group_authorized(self, chat_id: int) -> bool:
        return await self.db.run(self.is_group_authorized, chat_id)

    def list_authorized_groups(self, active_only: bool = True) -> list[AuthorizedGroupRecord]:
        return [_row_to_group(r) for r in _ops.list_authorized_group_rows(self.db, active_only)]

    async def alist_authorized_groups(
        self, active_only: bool = True
    ) -> list[AuthorizedGroupRecord]:
        return await self.db.run(self.list_authorized_groups, active_only)

    # Workspaces (DM & private group Topics)
    def get_workspace(self, workspace_key: str) -> WorkspaceRecord | None:
        row = _ops.get_workspace_row(self.db, workspace_key)
        return _row_to_workspace(row) if row is not None else None

    async def aget_workspace(self, workspace_key: str) -> WorkspaceRecord | None:
        return await self.db.run(self.get_workspace, workspace_key)

    def get_topic_workspace(self, chat_id: int, topic_id: int) -> WorkspaceRecord | None:
        row = _ops.get_topic_workspace_row(self.db, chat_id, topic_id)
        return _row_to_workspace(row) if row is not None else None

    async def aget_topic_workspace(self, chat_id: int, topic_id: int) -> WorkspaceRecord | None:
        return await self.db.run(self.get_topic_workspace, chat_id, topic_id)

    def upsert_workspace(
        self,
        workspace_key: str,
        *,
        chat_id: int,
        topic_id: int | None = None,
        mode: str | None = None,
        cwd: str = "/",
        engine: str = "codex",
        model: str | None = None,
        effort: str | None = None,
        plan_effort: str | None = None,
        session_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceRecord:
        row = _ops.upsert_workspace_row(
            self.db,
            workspace_key,
            chat_id=chat_id,
            topic_id=topic_id,
            mode=mode,
            cwd=cwd,
            engine=engine,
            model=model,
            effort=effort,
            plan_effort=plan_effort,
            session_id=session_id,
            metadata=metadata,
        )
        return _row_to_workspace(row)

    async def aupsert_workspace(
        self,
        workspace_key: str,
        *,
        chat_id: int,
        topic_id: int | None = None,
        mode: str | None = None,
        cwd: str = "/",
        engine: str = "codex",
        model: str | None = None,
        effort: str | None = None,
        plan_effort: str | None = None,
        session_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> WorkspaceRecord:
        return await self.db.run(
            self.upsert_workspace,
            workspace_key,
            chat_id=chat_id,
            topic_id=topic_id,
            mode=mode,
            cwd=cwd,
            engine=engine,
            model=model,
            effort=effort,
            plan_effort=plan_effort,
            session_id=session_id,
            metadata=metadata,
        )

    def list_workspaces(
        self, chat_id: int | None = None, mode: str | None = None
    ) -> list[WorkspaceRecord]:
        return [_row_to_workspace(r) for r in _ops.list_workspace_rows(self.db, chat_id, mode)]

    async def alist_workspaces(
        self, chat_id: int | None = None, mode: str | None = None
    ) -> list[WorkspaceRecord]:
        return await self.db.run(self.list_workspaces, chat_id, mode)

    def delete_workspace(self, workspace_key: str) -> bool:
        return _ops.delete_workspace_row(self.db, workspace_key)

    async def adelete_workspace(self, workspace_key: str) -> bool:
        return await self.db.run(self.delete_workspace, workspace_key)

    def update_workspace_session(self, workspace_key: str, session_id: str | None) -> bool:
        return _ops.update_workspace_session_row(self.db, workspace_key, session_id)

    async def aupdate_workspace_session(self, workspace_key: str, session_id: str | None) -> bool:
        return await self.db.run(self.update_workspace_session, workspace_key, session_id)

    # DM per-cwd isolated session mappings
    def get_dm_cwd_session(
        self, chat_id: int, engine: str, cwd: str
    ) -> DmCwdSessionRecord | None:
        row = _ops.get_dm_cwd_session_row(self.db, chat_id, engine, cwd)
        return _row_to_dm_cwd_session(row) if row is not None else None

    async def aget_dm_cwd_session(
        self, chat_id: int, engine: str, cwd: str
    ) -> DmCwdSessionRecord | None:
        return await self.db.run(self.get_dm_cwd_session, chat_id, engine, cwd)

    def set_dm_cwd_session(
        self,
        chat_id: int,
        engine: str,
        cwd: str,
        session_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> DmCwdSessionRecord:
        row = _ops.set_dm_cwd_session_row(
            self.db, chat_id, engine, cwd, session_id, model=model, effort=effort
        )
        return _row_to_dm_cwd_session(row)

    async def aset_dm_cwd_session(
        self,
        chat_id: int,
        engine: str,
        cwd: str,
        session_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> DmCwdSessionRecord:
        return await self.db.run(
            self.set_dm_cwd_session, chat_id, engine, cwd, session_id, model=model, effort=effort
        )

    def list_dm_cwd_sessions(
        self, chat_id: int, engine: str | None = None
    ) -> list[DmCwdSessionRecord]:
        return [
            _row_to_dm_cwd_session(r)
            for r in _ops.list_dm_cwd_session_rows(self.db, chat_id, engine)
        ]

    async def alist_dm_cwd_sessions(
        self, chat_id: int, engine: str | None = None
    ) -> list[DmCwdSessionRecord]:
        return await self.db.run(self.list_dm_cwd_sessions, chat_id, engine)

    def clear_dm_cwd_session(self, chat_id: int, engine: str, cwd: str) -> bool:
        return _ops.clear_dm_cwd_session_row(self.db, chat_id, engine, cwd)

    async def aclear_dm_cwd_session(self, chat_id: int, engine: str, cwd: str) -> bool:
        return await self.db.run(self.clear_dm_cwd_session, chat_id, engine, cwd)

    # Legacy chats / thread_counters / codex_prompt_state compatibility
    def ensure_chat(
        self, user_id: int, chat_id: int, defaults: ChatSettingsRecord | None = None
    ) -> None:
        cfg = defaults or ChatSettingsRecord("default", "medium", "medium", False)
        _ops.ensure_chat_row(
            self.db,
            user_id,
            chat_id,
            model=cfg.model,
            reasoning_effort=cfg.reasoning_effort,
            plan_reasoning_effort=cfg.plan_reasoning_effort,
            model_verified=cfg.model_verified,
            active_engine=cfg.active_engine,
            claude_model=cfg.claude_model,
            claude_effort=cfg.claude_effort,
            claude_verified=cfg.claude_verified,
        )

    async def aensure_chat(
        self, user_id: int, chat_id: int, defaults: ChatSettingsRecord | None = None
    ) -> None:
        await self.db.run(self.ensure_chat, user_id, chat_id, defaults)

    def chat_settings(self, chat_id: int) -> ChatSettingsRecord:
        return _row_to_chat_settings(_ops.fetch_chat_settings_row(self.db, chat_id))

    async def achat_settings(self, chat_id: int) -> ChatSettingsRecord:
        return await self.db.run(self.chat_settings, chat_id)

    def update_chat_settings(
        self,
        chat_id: int,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        plan_reasoning_effort: str | None = None,
        model_verified: bool | None = None,
        active_engine: str | None = None,
        claude_model: str | None = None,
        claude_effort: str | None = None,
        claude_verified: bool | None = None,
    ) -> ChatSettingsRecord:
        row = _ops.update_chat_settings_row(
            self.db,
            chat_id,
            model=model,
            reasoning_effort=reasoning_effort,
            plan_reasoning_effort=plan_reasoning_effort,
            model_verified=model_verified,
            active_engine=active_engine,
            claude_model=claude_model,
            claude_effort=claude_effort,
            claude_verified=claude_verified,
        )
        return _row_to_chat_settings(row)

    async def aupdate_chat_settings(
        self,
        chat_id: int,
        *,
        model: str | None = None,
        reasoning_effort: str | None = None,
        plan_reasoning_effort: str | None = None,
        model_verified: bool | None = None,
        active_engine: str | None = None,
        claude_model: str | None = None,
        claude_effort: str | None = None,
        claude_verified: bool | None = None,
    ) -> ChatSettingsRecord:
        return await self.db.run(
            self.update_chat_settings,
            chat_id,
            model=model,
            reasoning_effort=reasoning_effort,
            plan_reasoning_effort=plan_reasoning_effort,
            model_verified=model_verified,
            active_engine=active_engine,
            claude_model=claude_model,
            claude_effort=claude_effort,
            claude_verified=claude_verified,
        )

    def active_engine(self, chat_id: int) -> str:
        return self.chat_settings(chat_id).active_engine

    async def aactive_engine(self, chat_id: int) -> str:
        return await self.db.run(self.active_engine, chat_id)

    def set_active_engine(self, chat_id: int, engine: str) -> None:
        _ops.validate_engine(engine)
        self.update_chat_settings(chat_id, active_engine=engine)

    async def aset_active_engine(self, chat_id: int, engine: str) -> None:
        await self.db.run(self.set_active_engine, chat_id, engine)

    def engine_session(self, chat_id: int, engine: str) -> str | None:
        return _ops.get_engine_session_val(self.db, chat_id, engine)

    async def aengine_session(self, chat_id: int, engine: str) -> str | None:
        return await self.db.run(self.engine_session, chat_id, engine)

    def set_engine_session(self, chat_id: int, engine: str, session_id: str | None) -> None:
        _ops.set_engine_session_val(self.db, chat_id, engine, session_id)

    async def aset_engine_session(self, chat_id: int, engine: str, session_id: str | None) -> None:
        await self.db.run(self.set_engine_session, chat_id, engine, session_id)

    def claude_conversation_key(self, chat_id: int) -> str | None:
        return _ops.get_claude_conversation_key_val(self.db, chat_id)

    async def aclaude_conversation_key(self, chat_id: int) -> str | None:
        return await self.db.run(self.claude_conversation_key, chat_id)

    def set_claude_conversation_key(self, chat_id: int, key: str) -> None:
        _ops.set_claude_conversation_key_val(self.db, chat_id, key)

    async def aset_claude_conversation_key(self, chat_id: int, key: str) -> None:
        await self.db.run(self.set_claude_conversation_key, chat_id, key)

    def select_claude_session(self, chat_id: int, session_id: str, baseline: int) -> None:
        _ops.select_claude_session_rows(self.db, chat_id, session_id, baseline)

    async def aselect_claude_session(self, chat_id: int, session_id: str, baseline: int) -> None:
        await self.db.run(self.select_claude_session, chat_id, session_id, baseline)

    def thread_id(self, chat_id: int) -> str | None:
        return _ops.get_thread_id_val(self.db, chat_id)

    async def athread_id(self, chat_id: int) -> str | None:
        return await self.db.run(self.thread_id, chat_id)

    def set_thread(self, chat_id: int, thread_id: str) -> None:
        _ops.set_thread_id_val(self.db, chat_id, thread_id)

    async def aset_thread(self, chat_id: int, thread_id: str) -> None:
        await self.db.run(self.set_thread, chat_id, thread_id)

    def workdir(self, chat_id: int, engine: str) -> str:
        return _ops.get_workdir_val(self.db, chat_id, engine)

    async def aworkdir(self, chat_id: int, engine: str) -> str:
        return await self.db.run(self.workdir, chat_id, engine)

    def set_workdir(self, chat_id: int, engine: str, path: str) -> None:
        _ops.set_workdir_val(self.db, chat_id, engine, path)

    async def aset_workdir(self, chat_id: int, engine: str, path: str) -> None:
        await self.db.run(self.set_workdir, chat_id, engine, path)

    def has_thread_counter(self, thread_id: str) -> bool:
        return _ops.has_thread_counter_val(self.db, thread_id)

    async def ahas_thread_counter(self, thread_id: str) -> bool:
        return await self.db.run(self.has_thread_counter, thread_id)

    def register_thread(self, chat_id: int, thread_id: str, baseline: int = 0) -> None:
        _ops.register_thread_row(self.db, chat_id, thread_id, baseline)

    async def aregister_thread(self, chat_id: int, thread_id: str, baseline: int = 0) -> None:
        await self.db.run(self.register_thread, chat_id, thread_id, baseline)

    def thread_task_number(self, thread_id: str) -> int:
        return _ops.get_thread_task_number_val(self.db, thread_id)

    async def athread_task_number(self, thread_id: str) -> int:
        return await self.db.run(self.thread_task_number, thread_id)

    def codex_prompt_state(self) -> dict[str, Any]:
        return _ops.get_codex_prompt_state_dict(self.db)

    async def acodex_prompt_state(self) -> dict[str, Any]:
        return await self.db.run(self.codex_prompt_state)

    def set_codex_prompt_state(
        self, *, enabled: bool, updated_at: int, length: int, sha256: str
    ) -> None:
        _ops.set_codex_prompt_state_row(
            self.db, enabled=enabled, updated_at=updated_at, length=length, sha256=sha256
        )

    async def aset_codex_prompt_state(
        self, *, enabled: bool, updated_at: int, length: int, sha256: str
    ) -> None:
        await self.db.run(
            self.set_codex_prompt_state,
            enabled=enabled,
            updated_at=updated_at,
            length=length,
            sha256=sha256,
        )
