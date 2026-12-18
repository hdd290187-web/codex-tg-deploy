"""Multi-file Telegram upload batching backed by unified ``BatchStore`` and ``TaskStore``."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .i18n import localize_internal, t, workspace_scope
from .storage import (
    BatchStore,
    SessionStore,
    StorageDB,
    TaskStore,
    UnifiedStorage,
    make_dm_workspace_key,
    make_topic_workspace_key,
)
from .storage.tasks import decode_task_attachments

QUIET_SECONDS = 3.0
MAX_MEMBERS = 40


def _has_file(message: Mapping[str, Any]) -> bool:
    return any(message.get(key) for key in ("document", "photo", "video", "audio"))


def _resolve_stores(
    gateway: Any,
    batch_store: BatchStore | None,
    task_store: TaskStore | None,
    session_store: SessionStore | None,
) -> tuple[BatchStore, TaskStore | None, SessionStore | None]:
    raw_store = getattr(gateway, "store", None)
    storage: UnifiedStorage | None = None
    if isinstance(raw_store, UnifiedStorage):
        storage = raw_store
    else:
        nested_storage = getattr(raw_store, "storage", None)
        if isinstance(nested_storage, UnifiedStorage):
            storage = nested_storage

    raw_db = getattr(raw_store, "db", None)
    db: StorageDB | None = raw_db if isinstance(raw_db, StorageDB) else None

    resolved_batches = batch_store
    if resolved_batches is None:
        raw_batches = getattr(raw_store, "batches", None)
        if isinstance(raw_store, BatchStore):
            resolved_batches = raw_store
        elif storage is not None:
            resolved_batches = storage.batches
        elif isinstance(raw_batches, BatchStore):
            resolved_batches = raw_batches
        elif db is not None:
            resolved_batches = BatchStore(db)
        else:
            raise TypeError("gateway.store must expose a BatchStore, UnifiedStorage, or StorageDB")

    resolved_tasks = task_store
    if resolved_tasks is None:
        raw_tasks = getattr(raw_store, "tasks", None)
        if storage is not None:
            resolved_tasks = storage.tasks
        elif isinstance(raw_tasks, TaskStore):
            resolved_tasks = raw_tasks
        elif db is not None:
            resolved_tasks = TaskStore(db)

    resolved_sessions = session_store
    if resolved_sessions is None:
        raw_sessions = getattr(raw_store, "sessions", None)
        if storage is not None:
            resolved_sessions = storage.sessions
        elif isinstance(raw_sessions, SessionStore):
            resolved_sessions = raw_sessions

    return resolved_batches, resolved_tasks, resolved_sessions


def _optional_kwargs(fn: Any, candidates: Mapping[str, Any]) -> dict[str, Any]:
    """Return subset of ``candidates`` accepted as keyword args by ``fn``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    params = sig.parameters
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    return {
        key: value
        for key, value in candidates.items()
        if accepts_varkw or key in params
    }


class Batches:
    """Coordinate manual, album, and burst upload batches per chat/workspace."""

    def __init__(
        self,
        gateway: Any,
        *,
        batch_store: BatchStore | None = None,
        task_store: TaskStore | None = None,
        session_store: SessionStore | None = None,
    ) -> None:
        self.g = gateway
        self.batch_store, self.task_store, self.session_store = _resolve_stores(
            gateway,
            batch_store,
            task_store,
            session_store,
        )
        self.lock = asyncio.Lock()
        self.event = asyncio.Event()
        self.batch_store.recover_submitting()

    def _default_chat_id(self) -> int:
        return int(self.g.config.allowed_chat_id)

    def _resolve_context(
        self,
        message: Mapping[str, Any],
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> tuple[int, str, int | None]:
        chat_obj = message.get("chat")
        if isinstance(chat_obj, Mapping) and chat_obj.get("id") is not None:
            chat_id = int(chat_obj["id"])
        else:
            chat_id = self._default_chat_id()
        raw_topic = topic_id if topic_id is not None else message.get("message_thread_id")
        resolved_topic = int(raw_topic) if raw_topic is not None else None
        if resolved_topic is None and chat_id != self._default_chat_id():
            resolved_topic = 0
        if workspace_key is not None:
            resolved_ws = workspace_key
        elif resolved_topic is not None:
            resolved_ws = make_topic_workspace_key(chat_id, resolved_topic)
        else:
            resolved_ws = make_dm_workspace_key(chat_id)
        return chat_id, resolved_ws, resolved_topic

    def _filter_workspace_batches(
        self,
        batches: list[dict[str, Any]],
        workspace_key: str,
        topic_id: int | None,
    ) -> list[dict[str, Any]]:
        if topic_id is not None:
            return [
                b for b in batches if b.get("workspace_key") == workspace_key and (b.get("topic_id") or 0) == topic_id
            ]
        # DM matches both canonical dm:<chat_id> and legacy NULL workspace_key rows.
        return [b for b in batches if b.get("workspace_key") in (workspace_key, None) and b.get("topic_id") is None]

    def _batch_authorized(self, batch: Mapping[str, Any]) -> bool:
        chat_id = int(batch["chat_id"])
        topic_id = batch.get("topic_id")
        key = batch.get("workspace_key")
        if chat_id == self._default_chat_id():
            return topic_id is None and key in (None, make_dm_workspace_key(chat_id))
        return (
            key == make_topic_workspace_key(chat_id, int(topic_id or 0))
            and self.session_store is not None
            and self.session_store.is_group_authorized(chat_id, self.g.config.allowed_user_id)
        )

    def recover_submitting(self) -> int:
        return self.batch_store.recover_submitting()

    async def arecover_submitting(self) -> int:
        return await self.batch_store.arecover_submitting()

    def open_batches(
        self,
        chat_id: int | None = None,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        target_chat = self._default_chat_id() if chat_id is None else int(chat_id)
        return self.batch_store.open_batches(target_chat, workspace_key=workspace_key)

    async def aopen_batches(
        self,
        chat_id: int | None = None,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        target_chat = self._default_chat_id() if chat_id is None else int(chat_id)
        return await self.batch_store.aopen_batches(target_chat, workspace_key=workspace_key)

    async def create(
        self,
        mode: str,
        group: str | None = None,
        *,
        chat_id: int | None = None,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> dict[str, Any]:
        target_chat = self._default_chat_id() if chat_id is None else int(chat_id)
        resolved_ws = workspace_key
        if resolved_ws is None:
            resolved_ws = (
                make_topic_workspace_key(target_chat, int(topic_id))
                if topic_id is not None
                else make_dm_workspace_key(target_chat)
            )
        return await self.batch_store.acreate_batch(
            target_chat,
            mode,
            group,
            workspace_key=resolved_ws,
            topic_id=topic_id,
        )

    async def _send_text(
        self,
        chat_id: int,
        text: str,
        *,
        topic_id: int | None = None,
    ) -> list[int]:
        send_fn = self.g.telegram.send
        extra: dict[str, Any] = {}
        if topic_id is not None and int(topic_id) != 0:
            extra = _optional_kwargs(
                send_fn,
                {"message_thread_id": int(topic_id), "topic_id": int(topic_id)},
            )
        result = await send_fn(chat_id, text, **extra)
        if isinstance(result, list):
            return [int(mid) for mid in result]
        if isinstance(result, int):
            return [result]
        return []

    async def _edit_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
    ) -> None:
        await self.g.telegram.edit(chat_id, message_id, text)

    async def _submit_batch_task(
        self,
        prompt_text: str,
        attachments: list[dict[str, Any]],
        batch: Mapping[str, Any],
    ) -> int | None:
        submit_fn = self.g.submit_batch_task
        kwargs: dict[str, Any] = {"batch_id": batch["id"]}
        kwargs.update(
            _optional_kwargs(
                submit_fn,
                {
                    "chat_id": batch["chat_id"],
                    "workspace_key": batch.get("workspace_key"),
                    "topic_id": batch.get("topic_id"),
                },
            )
        )
        result = await submit_fn(prompt_text, attachments, **kwargs)
        return int(result) if result is not None else None

    async def handle(
        self,
        message: Mapping[str, Any],
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> bool:
        text = str(message.get("text") or message.get("caption") or "")
        stripped = text.strip()
        command = stripped.split(maxsplit=1)[0].split("@", 1)[0].lower() if stripped.startswith("/") else ""
        chat_id, resolved_ws, resolved_topic = self._resolve_context(
            message,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )

        async with self.lock:
            all_open = await self.batch_store.aopen_batches(chat_id)
            opened = self._filter_workspace_batches(all_open, resolved_ws, resolved_topic)
            # Commands can see a sealed batch, but its membership is immutable.
            accepting = [b for b in opened if b["state"] in {"OPEN", "ERROR"}]

            if command == "/batch":
                if accepting:
                    await self._send_text(
                        chat_id,
                        t("batch.exists"),
                        topic_id=resolved_topic,
                    )
                else:
                    created = await self.create(
                        "manual",
                        chat_id=chat_id,
                        workspace_key=resolved_ws,
                        topic_id=resolved_topic,
                    )
                    if created:
                        await self._send_text(
                            chat_id,
                            t("batch.started"),
                            topic_id=resolved_topic,
                        )
                return True

            if command in {"/run", "/cancel"} and (opened or command == "/run"):
                if not opened:
                    await self._send_text(
                        chat_id,
                        t("batch.empty"),
                        topic_id=resolved_topic,
                    )
                    return True
                active_batch = opened[-1]
                batch_id = int(active_batch["id"])
                if command == "/cancel":
                    cancelled = await self.batch_store.acancel_batch(batch_id)
                    reply = t("batch.cancelled") if cancelled else t("batch.in_flight")
                elif await self.batch_store.amark_submit_and_retry_failed(batch_id):
                    reply = t("batch.submitting")
                elif not await self.batch_store.amember_count(batch_id):
                    reply = t("batch.no_members")
                else:
                    reply = t("batch.in_flight")
                self.event.set()
                self.g.worker_event.set()
                await self._send_text(chat_id, reply, topic_id=resolved_topic)
                return True

            if command:
                return False

            mid = int(message.get("message_id") or 0)
            group = str(message.get("media_group_id") or "") or None
            batch = next((b for b in reversed(accepting) if b["mode"] == "manual"), None)
            if batch is None and group:
                batch = next((b for b in accepting if b["group_id"] == group), None)

            if batch is None and not group:
                now = time.time()
                batch = next(
                    (
                        b
                        for b in reversed(accepting)
                        if b["state"] == "OPEN" and now - float(b["updated_at"]) < QUIET_SECONDS
                    ),
                    None,
                )

            notice = None
            if batch is None:
                if any(
                    b["state"] in {"SUBMIT", "SUBMITTING"}
                    and (b["mode"] == "manual" or not group or b["group_id"] == group)
                    for b in opened
                ):
                    notice = t("batch.deferred")
                elif group and await self.batch_store.ahas_closed_group(chat_id, group):
                    notice = t("batch.late")
                elif not _has_file(message):
                    # A replay of a submitted note must not become a regular task.
                    return await self.batch_store.ahas_member(chat_id, mid)

            result = await self.batch_store.db.run(
                self.batch_store.stage_member, chat_id, mid, json.dumps(dict(message), ensure_ascii=False),
                batch_id=int(batch["id"]) if batch else None, manual=notice is not None, group_id=group,
                workspace_key=resolved_ws, topic_id=resolved_topic, limit=MAX_MEMBERS,
            )
            if result == "duplicate":
                return True
            if result == "full":
                notice = t("batch.full", limit=MAX_MEMBERS)
            elif result == "deferred":
                notice = t("batch.deferred")
            self.event.set()
            if notice:
                await self._send_text(chat_id, notice, topic_id=resolved_topic)
            return True

    async def process(self) -> bool:
        """Return whether an automatic batch may need another quiet-period check."""
        batches = await self.batch_store.db.run(self.batch_store.pending_batches)
        for batch in batches:
            with self.batch_store.processing(int(batch["id"])) as acquired:
                if not acquired:
                    continue
                key = str(batch.get("workspace_key") or make_dm_workspace_key(int(batch["chat_id"])))
                with workspace_scope(self.batch_store, key):
                    await self._process_batch(batch)
        return any(b["mode"] == "auto" and b["state"] == "OPEN" for b in batches)

    async def _process_batch(self, batch: Mapping[str, Any]) -> None:
        batch_id = int(batch["id"])
        if batch["state"] == "SUBMITTING":
            return
        if not self._batch_authorized(batch):
            await self.batch_store.acancel_batch(batch_id)
            return

        members = await self.batch_store.alist_members(batch_id)
        for member in members:
            if member["state"] != "PENDING":
                continue
            member_msg = json.loads(member["message_json"])
            if not self._batch_authorized(batch):
                await self.batch_store.acancel_batch(batch_id)
                return
            try:
                attachments = await self.g.save_attachment(member_msg)
                state, error = "READY", None
            except Exception as exc:
                attachments, state, error = [], "FAILED", self.g.sanitize(str(exc))[:250]
            await self.batch_store.aupdate_member(
                int(member["chat_id"]),
                int(member["message_id"]),
                state,
                error,
                json.dumps(attachments, ensure_ascii=False),
            )
            await self.progress(batch)

        claim = await self.batch_store.db.run(self.batch_store.claim_submission, batch_id, QUIET_SECONDS)
        if claim is None:
            return
        current, members = claim
        batch_chat_id = int(current["chat_id"])
        batch_topic_id = int(current["topic_id"]) if current.get("topic_id") is not None else None
        if not self._batch_authorized(current):
            await self.batch_store.aset_batch_state(batch_id, "CANCELLED")
            return

        texts: list[str] = []
        combined_attachments: list[dict[str, Any]] = []
        invalid: dict[int, str] = {}
        for member in members:
            msg = json.loads(member["message_json"])
            note = msg.get("text") or msg.get("caption") or ""
            if note and note not in texts:
                texts.append(note)
            try:
                saved = decode_task_attachments(member["attachments_json"] or "[]")
                if not saved and _has_file(msg):
                    raise ValueError("Missing attachment metadata")
                if getattr(self.g.config, "upload_dir", None) is not None and any(
                    not Path(item["path"]).is_file() for item in saved
                ):
                    raise ValueError("Missing upload")
            except (OSError, ValueError):
                mid = int(member["message_id"])
                invalid[mid] = t("batch.missing", number=mid)
            else:
                combined_attachments.extend(saved)

        task_id = None
        failure = None
        if not invalid:
            prompt = "\n\n".join(texts) or t("batch.default_prompt")
            try:
                task_id = await self._submit_batch_task(prompt, combined_attachments, current)
            except Exception as exc:
                failure = self.g.sanitize(str(exc))[:250]
        task_id = await self.batch_store.db.run(self.batch_store.finish_submission, batch_id, task_id, invalid)
        if failure is not None and self.task_store is not None:
            await self.task_store.aadd_event("BATCH_ERROR", failure)
        if task_id is None:
            if invalid:
                await self.progress(current)
            elif self._batch_authorized(current):
                reply = (
                    t("batch.enqueue_failed", batch=batch_id)
                    if failure is not None else t("batch.not_submitted", batch=batch_id)
                )
                await self._send_text(batch_chat_id, reply, topic_id=batch_topic_id)
            return

        self.g.worker_event.set()
        if not self._batch_authorized(current):
            return
        await self._send_text(
            batch_chat_id,
            t("batch.submitted", batch=batch_id, number=task_id, files=len(combined_attachments), notes=len(texts)),
            topic_id=batch_topic_id,
        )

    async def progress(self, batch: Mapping[str, Any]) -> None:
        batch_id = int(batch["id"])
        current = await self.batch_store.aget_batch(batch_id)
        if current is None or current["state"] == "CANCELLED" or not self._batch_authorized(current):
            return
        rows = await self.batch_store.alist_members(batch_id)
        errors = [localize_internal(str(r["error"])) for r in rows if r["state"] == "FAILED" and r.get("error")]
        failed_count = sum(1 for r in rows if r["state"] == "FAILED")
        ready_count = sum(1 for r in rows if r["state"] == "READY")
        mode_label = t("batch.manual") if current["mode"] == "manual" else t("batch.auto")
        text = t(
            "batch.progress",
            batch=batch_id,
            mode=mode_label,
            received=len(rows),
            ready=ready_count,
            failed=failed_count,
        )
        if failed_count:
            detail = "\n".join(errors[:4])
            if detail:
                text += "\n" + detail
            text += t("batch.failed")
        chat_id = int(current["chat_id"])
        topic_id = int(current["topic_id"]) if current.get("topic_id") is not None else None
        if current.get("progress_id"):
            await self._edit_text(chat_id, int(current["progress_id"]), text)
        else:
            ids = await self._send_text(chat_id, text, topic_id=topic_id)
            if ids:
                await self.batch_store.aset_progress_id(batch_id, ids[-1])

    async def run(self) -> None:
        while not self.g.stop_event.is_set():
            self.event.clear()
            timeout = 0.5
            try:
                if not await self.process():
                    timeout = 15.0
            except Exception as exc:
                detail = self.g.sanitize(str(exc))[:250]
                if self.task_store is not None:
                    await self.task_store.aadd_event("BATCH_ERROR", detail)
                else:
                    self.g.store.add_event("BATCH_ERROR", detail)
                await self.batch_store.arecover_submitting()
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(self.event.wait(), timeout)
