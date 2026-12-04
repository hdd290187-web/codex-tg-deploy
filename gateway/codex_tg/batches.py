"""Multi-file Telegram upload batching backed by unified ``BatchStore`` and ``TaskStore``."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from collections.abc import Mapping
from typing import Any

from .storage import (
    BatchStore,
    SessionStore,
    StorageDB,
    TaskStore,
    UnifiedStorage,
    make_dm_workspace_key,
    make_topic_workspace_key,
)

QUIET_SECONDS = 3.0
MAX_MEMBERS = 40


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
        self._known_chats: set[int] = set()
        default_chat = getattr(getattr(gateway, "config", None), "allowed_chat_id", None)
        if default_chat is not None:
            self._known_chats.add(int(default_chat))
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
        if workspace_key is not None:
            resolved_ws = workspace_key
        elif resolved_topic is not None:
            resolved_ws = make_topic_workspace_key(chat_id, resolved_topic)
        else:
            resolved_ws = make_dm_workspace_key(chat_id)
        self._known_chats.add(chat_id)
        return chat_id, resolved_ws, resolved_topic

    def _filter_workspace_batches(
        self,
        batches: list[dict[str, Any]],
        workspace_key: str,
        topic_id: int | None,
    ) -> list[dict[str, Any]]:
        if topic_id is not None:
            return [b for b in batches if b.get("workspace_key") == workspace_key]
        # DM matches both canonical dm:<chat_id> and legacy NULL workspace_key rows.
        return [b for b in batches if b.get("workspace_key") in (workspace_key, None)]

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
        self._known_chats.add(target_chat)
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
        has_file = bool(
            message.get("document")
            or message.get("photo")
            or message.get("video")
            or message.get("audio")
        )
        chat_id, resolved_ws, resolved_topic = self._resolve_context(
            message,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )

        async with self.lock:
            all_open = await self.batch_store.aopen_batches(chat_id)
            opened = self._filter_workspace_batches(all_open, resolved_ws, resolved_topic)

            if command == "/batch":
                if opened:
                    await self._send_text(
                        chat_id,
                        "已有待提交批次；/run 提交或 /cancel 取消。",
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
                            "手动批量模式已开启：后续文件和普通文字都进入本批次，尚不执行。/run 提交；/cancel 取消。",
                            topic_id=resolved_topic,
                        )
                return True

            if command in {"/run", "/cancel"} and (opened or command == "/run"):
                if not opened:
                    await self._send_text(
                        chat_id,
                        "没有待提交批次；/batch 开启。",
                        topic_id=resolved_topic,
                    )
                    return True
                active_batch = opened[-1]
                if command == "/cancel":
                    await self.batch_store.acancel_batch(int(active_batch["id"]))
                    reply = "批次已取消，未执行。"
                else:
                    await self.batch_store.amark_submit_and_retry_failed(int(active_batch["id"]))
                    reply = "正在完成所有附件下载并提交；失败附件会明确报告，不会静默遗漏。"
                self.event.set()
                self.g.worker_event.set()
                await self._send_text(chat_id, reply, topic_id=resolved_topic)
                return True

            if command:
                return False

            mid = int(message.get("message_id") or 0)
            if await self.batch_store.ahas_member(chat_id, mid):
                return True

            group = str(message.get("media_group_id") or "") or None
            batch: dict[str, Any] | None = next((b for b in opened if b["mode"] == "manual"), None)
            if batch is None and group:
                batch = next((b for b in opened if b["group_id"] == group), None)
                if batch is None and await self.batch_store.ahas_closed_group(chat_id, group):
                    # Telegram has no end-of-album marker. Never silently split
                    # a late member into another Agent task.
                    batch = await self.create(
                        "manual",
                        group,
                        chat_id=chat_id,
                        workspace_key=resolved_ws,
                        topic_id=resolved_topic,
                    )
                    await self._send_text(
                        chat_id,
                        "收到已提交相册的迟到附件，暂存为手动批次。请 /run 单独提交或 /cancel；未自动重复执行。",
                        topic_id=resolved_topic,
                    )

            if batch is None and not group:
                now = time.time()
                batch = next(
                    (
                        b
                        for b in reversed(opened)
                        if b["state"] == "OPEN" and now - float(b["updated_at"]) < QUIET_SECONDS
                    ),
                    None,
                )

            if not batch and not has_file:
                return False
            if not batch:
                batch = await self.create(
                    "auto",
                    group,
                    chat_id=chat_id,
                    workspace_key=resolved_ws,
                    topic_id=resolved_topic,
                )
            if not batch:
                return True

            batch_id = int(batch["id"])
            count = await self.batch_store.amember_count(batch_id)
            if count >= MAX_MEMBERS:
                await self.batch_store.aset_batch_state(batch_id, "ERROR")
                await self._send_text(
                    chat_id,
                    f"批次超过 {MAX_MEMBERS} 条，未接收本条；请拆分批次，当前批次需 /run 确认提交。",
                    topic_id=resolved_topic,
                )
                return True

            await self.batch_store.aadd_member(
                chat_id,
                mid,
                batch_id,
                json.dumps(dict(message), ensure_ascii=False),
            )
            self.event.set()
            return True

    async def _all_open_batches(self) -> list[dict[str, Any]]:
        chat_ids: set[int] = set(self._known_chats)
        default_chat = getattr(getattr(self.g, "config", None), "allowed_chat_id", None)
        if default_chat is not None:
            chat_ids.add(int(default_chat))
        if self.session_store is not None:
            for group in await self.session_store.alist_authorized_groups(active_only=True):
                chat_ids.add(group.chat_id)
        batches: list[dict[str, Any]] = []
        seen: set[int] = set()
        for chat_id in sorted(chat_ids):
            for batch in await self.batch_store.aopen_batches(chat_id):
                bid = int(batch["id"])
                if bid not in seen:
                    seen.add(bid)
                    batches.append(batch)
        return batches

    async def process(self) -> None:
        for batch in await self._all_open_batches():
            batch_id = int(batch["id"])
            if batch["state"] == "SUBMITTING":
                continue

            members = await self.batch_store.alist_members(batch_id)
            for member in members:
                if member["state"] != "PENDING":
                    continue
                member_msg = json.loads(member["message_json"])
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

            texts: list[str] = []
            combined_attachments: list[dict[str, Any]] = []
            current: dict[str, Any] | None = None
            async with self.lock:
                current = await self.batch_store.aget_batch(batch_id)
                if current is None or current["state"] in {"CANCELLED", "SUBMITTED", "SUBMITTING"}:
                    continue
                members = await self.batch_store.alist_members(batch_id)
                if not members or any(m["state"] == "PENDING" for m in members):
                    continue
                if any(m["state"] == "FAILED" for m in members):
                    if current["state"] != "ERROR":
                        await self.batch_store.aset_batch_state(batch_id, "ERROR")
                    continue
                due = current["state"] == "SUBMIT" or (
                    current["mode"] == "auto"
                    and current["state"] == "OPEN"
                    and time.time() - float(current["updated_at"]) >= QUIET_SECONDS
                )
                if not due:
                    continue
                for member in members:
                    msg = json.loads(member["message_json"])
                    note = msg.get("text") or msg.get("caption") or ""
                    if note and note not in texts:
                        texts.append(note)
                    combined_attachments.extend(json.loads(member["attachments_json"] or "[]"))
                await self.batch_store.aset_batch_state(batch_id, "SUBMITTING")

            assert current is not None
            batch_chat_id = int(current["chat_id"])
            batch_topic_id = int(current["topic_id"]) if current.get("topic_id") is not None else None
            prompt = "\n\n".join(texts) or "请检查我上传的文件，并按内容完成需要的操作。"
            task_id = await self._submit_batch_task(prompt, combined_attachments, current)
            if task_id is None:
                await self.batch_store.aset_batch_state(batch_id, "ERROR")
                await self._send_text(
                    batch_chat_id,
                    f"批次 {batch_id} 暂未提交：当前引擎未配置或工作目录无效。附件已保留，请修复配置后 /run 重试。",
                    topic_id=batch_topic_id,
                )
                continue

            # Ensure batch transitions out of SUBMITTING even if a test double did not call TaskStore.enqueue.
            post = await self.batch_store.aget_batch(batch_id)
            if post is not None and post["state"] == "SUBMITTING":
                if self.task_store is not None and await self.task_store.atask(task_id, batch_chat_id):
                    await self.batch_store.aset_batch_task(batch_id, task_id)
                await self.batch_store.aset_batch_state(batch_id, "SUBMITTED")

            self.g.worker_event.set()
            await self._send_text(
                batch_chat_id,
                f"批次 {batch_id} 已提交为一个任务（ID {task_id}），共 {len(combined_attachments)} 个附件、{len(texts)} 段说明。",
                topic_id=batch_topic_id,
            )

    async def progress(self, batch: Mapping[str, Any]) -> None:
        batch_id = int(batch["id"])
        current = await self.batch_store.aget_batch(batch_id)
        if current is None or current["state"] == "CANCELLED":
            return
        rows = await self.batch_store.alist_members(batch_id)
        errors = [str(r["error"]) for r in rows if r["state"] == "FAILED" and r.get("error")]
        failed_count = sum(1 for r in rows if r["state"] == "FAILED")
        ready_count = sum(1 for r in rows if r["state"] == "READY")
        mode_label = "手动 /run 提交" if current["mode"] == "manual" else "自动合并（静默 3 秒后提交）"
        text = (
            f"批次 {batch_id} · {mode_label}\n"
            f"已接收 {len(rows)} 条；下载完成 {ready_count}；失败 {failed_count}。"
        )
        if failed_count:
            detail = "\n".join(errors[:4])
            if detail:
                text += "\n" + detail
            text += "\n尚未提交任何任务。/run 重试失败下载，/cancel 取消。"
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
            try:
                await self.process()
            except Exception as exc:
                detail = self.g.sanitize(str(exc))[:250]
                if self.task_store is not None:
                    await self.task_store.aadd_event("BATCH_ERROR", detail)
                else:
                    self.g.store.add_event("BATCH_ERROR", detail)
                await self.batch_store.arecover_submitting()
            self.event.clear()
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(self.event.wait(), 0.5)
