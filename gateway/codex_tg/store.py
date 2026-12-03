"""Backwards-compatible Store facade delegating to :mod:`codex_tg.storage`.

All table schemas and explicit versioned migrations now live in
:mod:`codex_tg.storage.migrations`.  This module preserves the full legacy
:class:`Store` and :class:`ChatSettings` API for ``app.py``, ``delivery.py``,
``backups.py``, ``inbox.py``, ``batches.py``, and existing callers.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from .storage import ChatSettingsRecord as ChatSettings
from .storage import UnifiedStorage


class Store:
    """Thin compatibility facade over :class:`UnifiedStorage`."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.storage = UnifiedStorage(self.path)
        self.db = self.storage.db
        self._lock = self.db.lock

    def close(self) -> None:
        self.storage.close()

    async def aclose(self) -> None:
        await self.storage.aclose()

    def connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return self.db.connect()

    # ------------------------------------------------------------------
    # Working directory & chat settings / sessions
    # ------------------------------------------------------------------

    def workdir(self, chat_id: int, engine: str) -> str:
        return self.storage.sessions.workdir(chat_id, engine)

    def set_workdir(self, chat_id: int, engine: str, path: str) -> None:
        self.storage.sessions.set_workdir(chat_id, engine, path)

    def ensure_chat(
        self,
        user_id: int,
        chat_id: int,
        defaults: ChatSettings | None = None,
    ) -> None:
        self.storage.sessions.ensure_chat(user_id, chat_id, defaults)

    def chat_settings(self, chat_id: int) -> ChatSettings:
        return self.storage.sessions.chat_settings(chat_id)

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
    ) -> ChatSettings:
        return self.storage.sessions.update_chat_settings(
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
        return self.storage.sessions.active_engine(chat_id)

    def set_active_engine(self, chat_id: int, engine: str) -> None:
        self.storage.sessions.set_active_engine(chat_id, engine)

    def engine_session(self, chat_id: int, engine: str) -> str | None:
        return self.storage.sessions.engine_session(chat_id, engine)

    def set_engine_session(self, chat_id: int, engine: str, session_id: str | None) -> None:
        self.storage.sessions.set_engine_session(chat_id, engine, session_id)

    def claude_conversation_key(self, chat_id: int) -> str | None:
        return self.storage.sessions.claude_conversation_key(chat_id)

    def set_claude_conversation_key(self, chat_id: int, key: str) -> None:
        self.storage.sessions.set_claude_conversation_key(chat_id, key)

    def select_claude_session(self, chat_id: int, session_id: str, baseline: int) -> None:
        self.storage.sessions.select_claude_session(chat_id, session_id, baseline)

    def thread_id(self, chat_id: int) -> str | None:
        return self.storage.sessions.thread_id(chat_id)

    def set_thread(self, chat_id: int, thread_id: str) -> None:
        self.storage.sessions.set_thread(chat_id, thread_id)

    def has_thread_counter(self, thread_id: str) -> bool:
        return self.storage.sessions.has_thread_counter(thread_id)

    def register_thread(self, chat_id: int, thread_id: str, baseline: int = 0) -> None:
        self.storage.sessions.register_thread(chat_id, thread_id, baseline)

    def thread_task_number(self, thread_id: str) -> int:
        return self.storage.sessions.thread_task_number(thread_id)

    def codex_prompt_state(self) -> dict[str, Any]:
        return self.storage.sessions.codex_prompt_state()

    def set_codex_prompt_state(
        self,
        *,
        enabled: bool,
        updated_at: int,
        length: int,
        sha256: str,
    ) -> None:
        self.storage.sessions.set_codex_prompt_state(
            enabled=enabled,
            updated_at=updated_at,
            length=length,
            sha256=sha256,
        )

    # ------------------------------------------------------------------
    # Tasks, queue & events
    # ------------------------------------------------------------------

    def set_task_directory(self, task_id: int, path: str) -> None:
        self.storage.tasks.set_task_directory(task_id, path)

    def uncollected_outputs(self) -> list[dict[str, Any]]:
        return self.storage.tasks.uncollected_outputs()

    def mark_files_collected(self, task_id: int) -> None:
        self.storage.tasks.mark_files_collected(task_id)

    def task(self, task_id: int, chat_id: int) -> dict[str, Any] | None:
        return self.storage.tasks.task(task_id, chat_id)

    def task_history(self, chat_id: int, limit: int = 8) -> list[dict[str, Any]]:
        return self.storage.tasks.task_history(chat_id, limit)

    def codex_prompt_references(self) -> set[str]:
        return self.storage.tasks.codex_prompt_references()

    def enqueue(
        self,
        user_id: int,
        chat_id: int,
        thread_id: str,
        text: str,
        attachments: list[dict[str, str]],
        settings: ChatSettings | None = None,
        engine: str | None = None,
        session_id: str | None = None,
        endpoint_ref: str | None = None,
        codex_prompt_ref: str | None = None,
        cwd: str | None = None,
        kind: str = "task",
        status: str = "QUEUED",
        source_ref: str | None = None,
        batch_id: int | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> tuple[int, int, int]:
        return self.storage.tasks.enqueue(
            user_id,
            chat_id,
            thread_id,
            text,
            attachments,
            settings=settings,
            engine=engine,
            session_id=session_id,
            endpoint_ref=endpoint_ref,
            codex_prompt_ref=codex_prompt_ref,
            cwd=cwd,
            kind=kind,
            status=status,
            source_ref=source_ref,
            batch_id=batch_id,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )

    def claim_next(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        return self.storage.tasks.claim_next(workspace_key=workspace_key)

    def active(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        return self.storage.tasks.active(workspace_key=workspace_key)

    def set_stopping(self, task_id: int) -> None:
        self.storage.tasks.set_stopping(task_id)

    def complete(self, task_id: int, response: str) -> None:
        self.storage.tasks.complete(task_id, response)

    def fail(self, task_id: int, error: str, *, interrupted: bool = False) -> None:
        self.storage.tasks.fail(task_id, error, interrupted=interrupted)

    def recover_interrupted(self) -> int:
        return self.storage.tasks.recover_interrupted()

    def queue_count(self, workspace_key: str | None = None) -> int:
        return self.storage.tasks.queue_count(workspace_key=workspace_key)

    def queued_tasks(
        self,
        limit: int = 10,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.storage.tasks.queued_tasks(limit=limit, workspace_key=workspace_key)

    def clear_queue(self, workspace_key: str | None = None) -> int:
        return self.storage.tasks.clear_queue(workspace_key=workspace_key)

    def add_event(self, kind: str, summary: str, task_id: int | None = None) -> None:
        self.storage.tasks.add_event(kind, summary, task_id)

    def recent_events(self, limit: int = 12) -> list[dict[str, Any]]:
        return self.storage.tasks.recent_events(limit)

    def recent_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        return self.storage.tasks.recent_tasks(limit)

    def last_task(self) -> dict[str, Any] | None:
        return self.storage.tasks.last_task()

    # ------------------------------------------------------------------
    # Upload batches
    # ------------------------------------------------------------------

    def set_batch_task(self, batch_id: int, task_id: int) -> None:
        self.storage.batches.set_batch_task(batch_id, task_id)

    # ------------------------------------------------------------------
    # Artifacts & delivery parts
    # ------------------------------------------------------------------

    def add_artifact(
        self,
        task_id: int | None,
        chat_id: int,
        name: str,
        source: str,
        stored: str,
        size: int,
        digest: str,
    ) -> int:
        return self.storage.artifacts.add_artifact(
            task_id, chat_id, name, source, stored, size, digest
        )

    def artifacts(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return self.storage.artifacts.list_artifacts(chat_id, limit)

    def artifact(self, artifact_id: int, chat_id: int) -> dict[str, Any] | None:
        return self.storage.artifacts.get_artifact(artifact_id, chat_id)

    def claim_artifact(self, chat_id: int | None = None) -> dict[str, Any] | None:
        return self.storage.artifacts.claim_artifact(chat_id)

    def artifact_state(
        self,
        artifact_id: int,
        status: str,
        error: str | None = None,
    ) -> None:
        self.storage.artifacts.set_state(artifact_id, status, error)

    def resend_artifact(self, artifact_id: int, chat_id: int) -> bool:
        return self.storage.artifacts.resend_artifact(artifact_id, chat_id)

    def recover_deliveries(self) -> None:
        self.storage.artifacts.recover_deliveries()

    def delivery_busy(self) -> bool:
        return self.storage.artifacts.delivery_busy()

    def artifact_parts(self, artifact_id: int) -> list[dict[str, Any]]:
        return self.storage.artifacts.list_parts(artifact_id)

    def save_artifact_part(
        self,
        artifact_id: int,
        number: int,
        path: str,
        digest: str,
        size: int,
    ) -> None:
        self.storage.artifacts.save_part(artifact_id, number, path, digest, size)

    def save_artifact_parts(
        self,
        artifact_id: int,
        parts: Sequence[tuple[int, str, str, int]],
    ) -> None:
        self.storage.artifacts.save_parts(artifact_id, parts)

    def acknowledge_part(
        self,
        artifact_id: int,
        number: int,
        message_id: int,
        file_id: str,
    ) -> None:
        self.storage.artifacts.acknowledge_part(artifact_id, number, message_id, file_id)

    def begin_part_attempt(self, artifact_id: int, number: int) -> None:
        self.storage.artifacts.begin_part_attempt(artifact_id, number)

    # ------------------------------------------------------------------
    # Metadata, health & pruning
    # ------------------------------------------------------------------

    def prune_history(
        self,
        *,
        event_days: int = 90,
        task_days: int = 180,
        keep_tasks: int = 2000,
    ) -> dict[str, int]:
        return self.db.prune_old_records(
            event_days=event_days,
            task_days=task_days,
            keep_tasks=keep_tasks,
            inbound_days=event_days,
        )

    def healthy(self) -> bool:
        return self.db.healthy()

    def get_meta(self, key: str, default: str = "") -> str:
        return self.db.get_meta(key, default)

    def set_meta(self, key: str, value: str) -> None:
        self.db.set_meta(key, value)

    def set_meta_batch(self, values: dict[str, str]) -> None:
        self.db.set_meta_batch(values)


__all__ = ["ChatSettings", "Store"]
