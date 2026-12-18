"""Cross-process coordination: updates exclude Agent turns and deliveries."""
from __future__ import annotations

import contextlib
import errno
import os
import stat
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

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
    _WIN32_CONTENTION_ERRORS = frozenset({32, 33})  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL


# Fallback process-local reader/writer lock table for exotic platforms lacking
# both fcntl and Win32 LockFileEx.
_FALLBACK_GUARD = threading.Lock()
_FALLBACK_STATES: dict[Path, list[int]] = {}  # path -> [shared_count, exclusive_flag]


class ActivityLock:
    """Context-managed cross-process activity lock handle."""

    def __init__(self, handle: IO[Any], release: Callable[[], None] | None = None) -> None:
        self._handle = handle
        self._release = release
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def fileno(self) -> int:
        return self._handle.fileno()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._release is not None:
                with contextlib.suppress(OSError):
                    self._release()
        finally:
            self._handle.close()

    def __enter__(self) -> ActivityLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _open_activity_file(path: Path) -> IO[bytes]:
    # Lock one regular inode. A pipe must never block a worker or its updater.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink():
        raise RuntimeError("UNSAFE_STATE_LOCK")
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
            raise RuntimeError("UNSAFE_STATE_LOCK")
        return os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise


def _acquire_posix(lock_path: Path, *, exclusive: bool) -> ActivityLock | None:
    assert _fcntl is not None
    handle = _open_activity_file(lock_path)
    flags = (_fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH) | _fcntl.LOCK_NB
    try:
        _fcntl.flock(handle, flags)
    except BlockingIOError:
        handle.close()
        return None
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
    return ActivityLock(handle, lambda: _fcntl.flock(handle, _fcntl.LOCK_UN))


def _acquire_windows(lock_path: Path, *, exclusive: bool) -> ActivityLock | None:
    if sys.platform == "win32":
        handle = _open_activity_file(lock_path)
        try:
            osfhandle = msvcrt.get_osfhandle(handle.fileno())
            overlapped = _Overlapped()
            flags = _LOCKFILE_FAIL_IMMEDIATELY | (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
            acquired = _kernel32.LockFileEx(osfhandle, flags, 0, 1, 0, ctypes.byref(overlapped))
            if not acquired:
                err = ctypes.get_last_error()
                handle.close()
                if err in _WIN32_CONTENTION_ERRORS:
                    return None
                raise OSError(err, f"LockFileEx failed with Win32 error {err}")
        except BaseException:
            if not handle.closed:
                handle.close()
            raise

        def _unlock() -> None:
            if not handle.closed:
                unlock_ov = _Overlapped()
                _kernel32.UnlockFileEx(msvcrt.get_osfhandle(handle.fileno()), 0, 1, 0, ctypes.byref(unlock_ov))

        return ActivityLock(handle, _unlock)
    raise RuntimeError("Win32 lock is only supported on Windows")  # pragma: no cover


def _acquire_fallback(lock_path: Path, *, exclusive: bool) -> ActivityLock | None:  # pragma: no cover
    key = lock_path.resolve()
    with _FALLBACK_GUARD:
        state = _FALLBACK_STATES.setdefault(key, [0, 0])
        if exclusive:
            if state[0] > 0 or state[1] > 0:
                return None
            state[1] = 1
        else:
            if state[1] > 0:
                return None
            state[0] += 1

    handle = _open_activity_file(lock_path)

    def _release() -> None:
        with _FALLBACK_GUARD:
            state = _FALLBACK_STATES.get(key)
            if state is None:
                return
            if exclusive:
                state[1] = 0
            else:
                state[0] = max(0, state[0] - 1)
            if state[0] == 0 and state[1] == 0:
                _FALLBACK_STATES.pop(key, None)

    return ActivityLock(handle, _release)


def acquire_activity(data: Path, *, exclusive: bool = False) -> ActivityLock | None:
    """Acquire a non-blocking shared or exclusive activity lock in ``data``."""
    data.mkdir(parents=True, exist_ok=True)
    lock_path = data / "activity.lock"
    if _fcntl is not None:
        return _acquire_posix(lock_path, exclusive=exclusive)
    if sys.platform == "win32":
        return _acquire_windows(lock_path, exclusive=exclusive)
    return _acquire_fallback(lock_path, exclusive=exclusive)
