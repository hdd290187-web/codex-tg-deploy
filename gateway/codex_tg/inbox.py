"""Durable encrypted Telegram inbox backed by unified ``InboxStore``.

Ordinary message admission is replayable across restarts (idempotent by Telegram
message ID), while side-effect commands (``/`` commands, ``callback_query``, and
``pending_input`` prompts) are marked ``replayable=False`` and quarantined as
``UNCERTAIN`` on failure or unclean restart so they are never silently replayed.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config_files import atomic_write
from .i18n import t
from .storage import InboxBatchItem, InboxStore, StorageDB, UnifiedStorage

LOG = logging.getLogger("codex_tg.inbox")

KEY_SIZE = 32
NONCE_SIZE = 12
TAG_SIZE = 16
MIN_PAYLOAD_SIZE = NONCE_SIZE + TAG_SIZE


def _resolve_inbox_store(gateway: Any, explicit: InboxStore | None) -> InboxStore:
    if explicit is not None:
        return explicit
    raw_store = getattr(gateway, "store", None)
    if isinstance(raw_store, InboxStore):
        return raw_store
    if isinstance(raw_store, UnifiedStorage):
        return raw_store.inbox
    storage = getattr(raw_store, "storage", None)
    if isinstance(storage, UnifiedStorage):
        return storage.inbox
    inbox_attr = getattr(raw_store, "inbox", None)
    if isinstance(inbox_attr, InboxStore):
        return inbox_attr
    db = getattr(raw_store, "db", None)
    if isinstance(db, StorageDB):
        return InboxStore(db)
    raise TypeError("gateway.store must expose an InboxStore, UnifiedStorage, or StorageDB")


def _load_or_create_key(path: Path) -> bytes:
    if path.is_symlink():
        raise ValueError(t("inbox.symlink"))
    if not path.exists():
        atomic_write(path, os.urandom(KEY_SIZE))
    if path.is_symlink():
        raise ValueError(t("inbox.symlink"))
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(t("inbox.file"))
    os.chmod(path, 0o600)
    key = path.read_bytes()
    if len(key) != KEY_SIZE:
        raise ValueError(t("inbox.key_size", size=KEY_SIZE))
    return key


class Inbox:
    """AES-256-GCM durable inbound update queue integrated with ``InboxStore``."""

    def __init__(
        self,
        gateway: Any,
        *,
        store: InboxStore | None = None,
        key_path: Path | None = None,
    ) -> None:
        self.g = gateway
        self.store: InboxStore = _resolve_inbox_store(gateway, store)
        self.key_path: Path = (
            Path(key_path)
            if key_path is not None
            else Path(gateway.config.database_path).parent / "inbox.key"
        )
        self.cipher = AESGCM(_load_or_create_key(self.key_path))
        self.store.recover_processing()
        self._ready = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def _notify(self, count: int) -> int:
        if count and self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._ready.set)
        return count

    def _is_allowed(self, update: Mapping[str, Any]) -> bool:
        query = update.get("callback_query")
        if query:
            return bool(self.g.authorized_callback(query))
        msg = update.get("message") or {}
        return bool(self.g.authorized(msg))

    def _is_replayable(self, update: Mapping[str, Any]) -> bool:
        if update.get("callback_query"):
            return False
        msg = update.get("message")
        if not isinstance(msg, Mapping) or not msg:
            return False
        text = str(msg.get("text") or msg.get("caption") or "")
        # A reply can steer a live turn. Replaying it when the card no longer
        # exists would turn it into a new task. File admission can also have
        # batch side effects that cannot be inferred from the current state.
        if text.lstrip().startswith("/") or any(
            msg.get(field) for field in ("reply_to_message", "document", "photo", "video", "audio", "media_group_id")
        ):
            return False
        return not bool(getattr(self.g, "pending_input", None))

    def encrypt_update(self, update_id: int, update: Mapping[str, Any]) -> bytes:
        """Encrypt a Telegram update payload with AES-256-GCM bound to ``update_id``."""
        raw = json.dumps(update, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(NONCE_SIZE)
        aad = str(int(update_id)).encode("ascii")
        return nonce + self.cipher.encrypt(nonce, raw, aad)

    def decrypt_update(self, update_id: int, payload: bytes | None) -> dict[str, Any]:
        """Decrypt and authenticate an encrypted update bound to ``update_id``."""
        if not payload or len(payload) < MIN_PAYLOAD_SIZE:
            raise ValueError(t("inbox.payload"))
        nonce = payload[:NONCE_SIZE]
        ciphertext = payload[NONCE_SIZE:]
        aad = str(int(update_id)).encode("ascii")
        plaintext = self.cipher.decrypt(nonce, ciphertext, aad)
        parsed = json.loads(plaintext.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(t("inbox.object"))
        return parsed

    def _prepare_batch(
        self,
        updates: Sequence[Mapping[str, Any]],
    ) -> tuple[list[InboxBatchItem], int | None]:
        items: list[InboxBatchItem] = []
        max_uid: int | None = None
        for update in updates:
            uid = int(update["update_id"])
            if max_uid is None or uid > max_uid:
                max_uid = uid
            allowed = self._is_allowed(update)
            payload = self.encrypt_update(uid, update) if allowed else None
            items.append((uid, payload, allowed))
        next_offset = (max_uid + 1) if max_uid is not None else None
        return items, next_offset

    def receive(self, updates: Sequence[Mapping[str, Any]]) -> int:
        """Persist a batch of Telegram updates and advance ``telegram_offset`` atomically."""
        if not updates:
            return 0
        items, next_offset = self._prepare_batch(updates)
        return self._notify(self.store.enqueue_batch(items, next_offset))

    async def areceive(self, updates: Sequence[Mapping[str, Any]]) -> int:
        """Asynchronously persist a batch of Telegram updates without blocking the loop."""
        if not updates:
            return 0
        items, next_offset = self._prepare_batch(updates)
        return self._notify(await self.store.aenqueue_batch(items, next_offset))

    async def adispatch_one(self) -> bool:
        """Claim and dispatch the oldest ``RECEIVED`` update once.

        Returns ``True`` if an update was dequeued and processed (whether it
        succeeded or transitioned to ``UNCERTAIN``), or ``False`` when empty.
        """
        record = await self.store.anext_received()
        if record is None:
            return False
        uid = record.update_id
        try:
            update = self.decrypt_update(uid, record.payload)
            replayable = self._is_replayable(update)
            if not await self.store.amark_processing(uid, replayable=replayable):
                return True  # A concurrent reader already claimed the row.
            query = update.get("callback_query")
            msg = update.get("message")
            if isinstance(query, dict) and query:
                await self.g.handle_callback(query)
            elif isinstance(msg, dict) and msg:
                msg["_inbox_update_id"] = uid
                await self.g.handle_message(msg)
            await self.store.amark_done(uid)
        except Exception as exc:
            # Never auto-repeat commands or corrupted payloads with uncertain effects.
            await self.store.amark_uncertain(uid, type(exc).__name__)
            LOG.error("inbox update %s retained for recovery: %s", uid, type(exc).__name__)
        return True

    async def dispatch(self) -> None:
        """Continuously dispatch durable inbox updates until ``stop_event`` is set."""
        self._loop = asyncio.get_running_loop()
        try:
            while not self.g.stop_event.is_set():
                # Clear first. A commit between this read and wait() sets the event,
                # so no wake-up is lost. Also sweep on a timer after external repairs.
                self._ready.clear()
                try:
                    if await self.adispatch_one():
                        continue
                except sqlite3.OperationalError as exc:
                    LOG.warning("Unable to read the inbox: %s", type(exc).__name__)
                    await asyncio.sleep(1)
                    continue
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(self._ready.wait(), 15)
        finally:
            self._loop = None

    def summary(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.store.summary(limit=limit)

    async def asummary(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self.store.asummary(limit=limit)

    def retry(self, uid: int) -> int:
        """Re-queue an ``UNCERTAIN`` update only when marked ``replayable=1``."""
        return self._notify(self.store.retry_replayable(int(uid)))

    async def aretry(self, uid: int) -> int:
        """Asynchronously re-queue a replayable ``UNCERTAIN`` update."""
        return self._notify(await self.store.aretry_replayable(int(uid)))

    def recover_processing(self) -> int:
        """Recover updates left in ``PROCESSING`` after an unclean restart."""
        return self.store.recover_processing()

    async def arecover_processing(self) -> int:
        return await self.store.arecover_processing()

    async def poll(self) -> None:
        """Poll Telegram updates and persist them atomically via ``InboxStore``."""
        while not self.g.stop_event.is_set():
            try:
                offset = await self.store.aget_offset()
                updates = await self.g.telegram.get_updates(offset)
                await self.areceive(updates)
            except Exception as exc:
                LOG.error("Telegram receive failed: %s", self.g.sanitize(str(exc)))
                await asyncio.sleep(3)
