"""Cross-process update locking and compositional receipt-verified file delivery service."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .activity import acquire_activity
from .artifacts import ArtifactError, Artifacts
from .credentials import atomic_json
from .storage import UnifiedStorage
from .telegram import TelegramDeliveryUncertain
from .ui.formatters import Sanitizer

_fcntl: Any
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _WIN32_CONTENTION_ERRORS = frozenset({32, 33})

    class _WinOverlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _win_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _win_kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WinOverlapped),
    ]
    _win_kernel32.LockFileEx.restype = wintypes.BOOL
    _win_kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_WinOverlapped),
    ]
    _win_kernel32.UnlockFileEx.restype = wintypes.BOOL

FILE_STATES: dict[str, str] = {
    "READY": "已生成，等待发送",
    "SENDING": "文件发送中",
    "DELIVERED": "文件交付成功",
    "FAILED": "文件交付失败",
    "UNKNOWN": "发送结果待确认",
}
TASK_STATES: dict[str, str] = {
    "QUEUED": "排队中",
    "RUNNING": "执行中",
    "STOPPING": "正在中断",
    "DONE": "执行完成",
    "ERROR": "执行失败",
    "INTERRUPTED": "已中断",
    "CANCELLED": "已取消",
}


def is_updater_locked(path: Path) -> bool:
    """Return ``True`` if another process currently holds an exclusive lock on ``path``."""
    if not path.exists():
        return False
    if _fcntl is not None:
        with path.open("a", encoding="utf-8") as handle:
            try:
                _fcntl.flock(handle, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    return True
                raise
            with contextlib.suppress(OSError):
                _fcntl.flock(handle, _fcntl.LOCK_UN)
        return False
    if sys.platform == "win32":
        with path.open("a+b") as handle:
            osfhandle = msvcrt.get_osfhandle(handle.fileno())
            overlapped = _WinOverlapped()
            flags = _LOCKFILE_FAIL_IMMEDIATELY | _LOCKFILE_EXCLUSIVE_LOCK
            acquired = _win_kernel32.LockFileEx(osfhandle, flags, 0, 1, 0, ctypes.byref(overlapped))
            if not acquired:
                err = ctypes.get_last_error()
                if err in _WIN32_CONTENTION_ERRORS:
                    return True
                raise OSError(err, f"LockFileEx failed with Win32 error {err}")
            unlock_ov = _WinOverlapped()
            with contextlib.suppress(OSError):
                _win_kernel32.UnlockFileEx(osfhandle, 0, 1, 0, ctypes.byref(unlock_ov))
        return False
    return False


_is_updater_locked = is_updater_locked


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction()) if callable(is_junction) else False


def _thread_kwargs(fn: Any, topic_id: int | None) -> dict[str, Any]:
    """Return ``message_thread_id`` kwarg when ``topic_id`` is a non-zero forum topic."""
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


class DeliveryService:
    """Compositional, multi-topic-safe artifact delivery and MCP context coordinator."""

    def __init__(
        self,
        *,
        data_dir: Path,
        database_path: Path,
        storage: UnifiedStorage,
        telegram: Any,
        allowed_chat_id: int,
        allowed_user_id: int,
        secrets_provider: Callable[[], Iterable[str]],
        sanitizer: Sanitizer | None = None,
        stop_event: asyncio.Event | None = None,
        chunk_size: int | None = None,
        delivery_token: str | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.database_path = Path(database_path)
        self.storage = storage
        self.telegram = telegram
        self.allowed_chat_id = int(allowed_chat_id)
        self.allowed_user_id = int(allowed_user_id)
        self._secrets_provider = secrets_provider
        self.sanitizer = sanitizer or Sanitizer(secrets_provider=secrets_provider)
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self.delivery_event = asyncio.Event()
        self.delivery_token = delivery_token or secrets.token_urlsafe(32)
        self.delivery_context = self.data_dir / "delivery-context.json"
        self.artifacts = Artifacts(
            self.data_dir,
            self.storage,
            secrets_provider,
            chunk_size=chunk_size,
        )
        self._active_tasks: dict[int, dict[str, Any]] = {}
        self._context_lock = threading.Lock()

    def delivery_config(self, engine: str) -> dict[str, Any]:
        """Build the stdio MCP server launch descriptor for ``codex_tg.delivery``."""
        return {
            "command": sys.executable,
            "args": [
                "-m",
                "codex_tg.delivery",
                str(self.data_dir),
                str(self.database_path),
                engine,
                str(self.allowed_chat_id),
                str(self.allowed_user_id),
            ],
            "env": {
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                "CODEX_TG_DELIVERY_TOKEN": self.delivery_token,
            },
        }

    def notify_delivery_available(self) -> None:
        """Wake the background delivery worker immediately."""
        self.delivery_event.set()

    def updating(self) -> bool:
        """Return ``True`` if an updater lock is held or an update was just requested."""
        lock_path = self.data_dir / "updater.lock"
        if is_updater_locked(lock_path):
            return True
        pending = float(self.storage.db.get_meta("update_requested_at", "0") or 0)
        return bool(pending and time.time() - pending < 15)

    def is_authorized_delivery_chat(self, chat_id: int) -> bool:
        """Return ``True`` only for the allowed DM chat or an active bound private group."""
        cid = int(chat_id)
        if cid == self.allowed_chat_id:
            return True
        return self.storage.sessions.is_group_authorized(cid)

    # ------------------------------------------------------------------
    # Multi-topic concurrent delivery-context.json registry
    # ------------------------------------------------------------------

    def _write_context_locked(self) -> None:
        if not self._active_tasks:
            self.delivery_context.unlink(missing_ok=True)
            return
        # Write both the concurrent "tasks" map and backward-compatible top-level fields.
        latest_entry = list(self._active_tasks.values())[-1]
        payload: dict[str, Any] = {
            "token": self.delivery_token,
            "task_id": latest_entry["task_id"],
            "engine": latest_entry["engine"],
            "chat_id": latest_entry["chat_id"],
            "workspace_key": latest_entry.get("workspace_key"),
            "topic_id": latest_entry.get("topic_id"),
            "expires_at": latest_entry["expires_at"],
            "tasks": {str(tid): dict(entry) for tid, entry in self._active_tasks.items()},
        }
        atomic_json(self.delivery_context, payload)

    def register_active_task(
        self,
        task_id: int,
        *,
        engine: str,
        chat_id: int,
        workspace_key: str | None = None,
        topic_id: int | None = None,
        cwd: str | None = None,
        ttl_seconds: int = 86400,
    ) -> None:
        """Register a running task so MCP file delivery authenticates concurrent topics safely."""
        tid = int(task_id)
        normalized_cwd: str | None = None
        if cwd is not None and str(cwd).strip():
            try:
                normalized_cwd = str(Path(cwd).resolve(strict=False))
            except OSError:
                normalized_cwd = str(cwd)
        entry: dict[str, Any] = {
            "task_id": tid,
            "engine": str(engine),
            "chat_id": int(chat_id),
            "workspace_key": workspace_key,
            "topic_id": int(topic_id) if topic_id is not None else None,
            "cwd": normalized_cwd,
            "token": self.delivery_token,
            "expires_at": int(time.time()) + max(60, int(ttl_seconds)),
        }
        with self._context_lock:
            self._active_tasks[tid] = entry
            self._write_context_locked()

    def unregister_active_task(self, task_id: int) -> None:
        """Remove a finished task from delivery context; unlink file only when none remain."""
        with self._context_lock:
            self._active_tasks.pop(int(task_id), None)
            self._write_context_locked()

    def clear_delivery_context(self) -> None:
        """Clear all registered active tasks and remove ``delivery-context.json``."""
        with self._context_lock:
            self._active_tasks.clear()
            self.delivery_context.unlink(missing_ok=True)

    def active_task_ids(self) -> tuple[int, ...]:
        with self._context_lock:
            return tuple(self._active_tasks.keys())

    # ------------------------------------------------------------------
    # Manual registration & receipt-verified delivery
    # ------------------------------------------------------------------

    async def register_manual_file(
        self,
        path: Path,
        chat_id: int,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int:
        """Validate, vault, and queue a user-specified file for background delivery."""
        if not self.is_authorized_delivery_chat(chat_id):
            raise ArtifactError("交付目标与授权 Chat 不一致")
        record = await asyncio.to_thread(
            self.artifacts.register,
            Path(path),
            int(chat_id),
            None,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )
        self.delivery_event.set()
        return record

    async def deliver_artifact(self, item: Mapping[str, Any]) -> None:
        """Deliver an immutable vaulted artifact with SHA-256 and receipt verification."""
        chat_id = int(item["chat_id"])
        if not self.is_authorized_delivery_chat(chat_id):
            raise ArtifactError("交付目标与授权 Chat 不一致")

        raw_topic = item.get("topic_id")
        topic_id = int(raw_topic) if raw_topic is not None else None
        parts = await asyncio.to_thread(self.artifacts.parts, item)
        if len(parts) > 1 and any(not p.get("message_id") for p in parts):
            send_kwargs = _thread_kwargs(self.telegram.send, topic_id)
            await self.telegram.send(
                chat_id,
                f"{item['name']} 超过 Telegram 单文件限制，正在分片交付。"
                "\n将所有 .part、.merge.json 和 .merge.py 放在同一目录，运行 merge.py 合并并校验 SHA-256。",
                **send_kwargs,
            )

        vault_root = self.artifacts.vault.resolve()
        doc_kwargs = _thread_kwargs(self.telegram.send_document, topic_id)
        for part in parts:
            if part.get("message_id"):
                continue
            path = Path(part["path"])
            if (
                _is_link(path)
                or not path.exists()
                or not path.is_file()
                or not path.resolve().is_relative_to(vault_root)
            ):
                raise ArtifactError("文件副本路径异常")

            def _compute_digest(target: Path = path) -> str:
                with target.open("rb") as source:
                    return Artifacts._digest(source)

            if await asyncio.to_thread(_compute_digest) != part["sha256"]:
                raise ArtifactError("文件分片校验失败")

            self.storage.artifacts.begin_part_attempt(int(item["id"]), int(part["number"]))
            owner = f"任务 {item['task_id']}" if item.get("task_id") else "手动发送"
            caption = f"F{item['id']} · {owner} · {path.name}"
            result = await self.telegram.send_document(chat_id, path, caption, **doc_kwargs)
            doc = result.get("document") if isinstance(result, dict) else None
            msg_id = result.get("message_id") if isinstance(result, dict) else None
            file_id = doc.get("file_id") if isinstance(doc, dict) else None
            if not msg_id or not file_id:
                raise TelegramDeliveryUncertain("Telegram 未确认文件消息，不能标记为已交付")
            self.storage.artifacts.acknowledge_part(
                int(item["id"]), int(part["number"]), int(msg_id), str(file_id)
            )
        self.storage.artifacts.set_state(int(item["id"]), "DELIVERED")

    async def delivery_worker(self) -> None:
        """Continuously claim and deliver queued artifacts across all authorized chats/topics."""
        while not self.stop_event.is_set():
            lock = None if self.updating() else acquire_activity(self.data_dir)
            item = await self.storage.artifacts.aclaim_artifact(None) if lock is not None else None
            if not item or lock is None:
                if lock is not None:
                    lock.close()
                self.delivery_event.clear()
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                    await asyncio.wait_for(self.delivery_event.wait(), 2.0)
                continue
            try:
                with lock:
                    await self.deliver_artifact(item)
            except asyncio.CancelledError:
                self.storage.artifacts.set_state(
                    int(item["id"]), "UNKNOWN", "发送期间停止；请核对 Telegram 后重发"
                )
                raise
            except Exception as exc:
                state = "UNKNOWN" if isinstance(exc, TelegramDeliveryUncertain) else "FAILED"
                detail = self.sanitizer.sanitize(str(exc))[:400]
                self.storage.artifacts.set_state(int(item["id"]), state, detail)
                target_chat = int(item["chat_id"])
                if self.is_authorized_delivery_chat(target_chat):
                    raw_topic = item.get("topic_id")
                    topic_id = int(raw_topic) if raw_topic is not None else None
                    send_kwargs = _thread_kwargs(self.telegram.send, topic_id)
                    with contextlib.suppress(Exception):
                        await self.telegram.send(
                            target_chat,
                            f"文件 F{item['id']} {FILE_STATES[state]}：{detail}\n"
                            "/files 可手动重发；Agent 任务不会重新执行。",
                            **send_kwargs,
                        )


__all__ = [
    "FILE_STATES",
    "TASK_STATES",
    "DeliveryService",
    "is_updater_locked",
]
