"""Cross-platform locking, network isolation, atomic file IO, status, and notifications."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..activity import ActivityLock, acquire_activity
from ..telegram import resolve_telegram_api_base
from . import host
from .crypto import allow_insecure_test_urls, validate_download_url
from .messages import text as tr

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

_SENSITIVE_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_BOT_TOKEN_RE = re.compile(r"(?<![0-9])[0-9]{6,15}:[A-Za-z0-9_-]{20,}")
_API_KEY_RE = re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9._-]{12,}\b")
_URL_CREDS_RE = re.compile(r"(https?://)[^\s/@]+:[^\s/@]+@")


def _chmod_if_posix(path: Path, mode: int) -> None:
    if os.name != "nt":
        path.chmod(mode)


def _fsync_dir(directory: Path) -> None:
    if hasattr(os, "O_DIRECTORY"):
        dir_fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


@contextlib.contextmanager
def shared_state_lock(path: Path) -> Iterator[None]:
    """Take the existing service lock without creating an inaccessible root-owned inode."""
    if _fcntl is None:
        yield
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        yield
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError("UNSAFE_STATE_LOCK")
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("GATEWAY_BUSY") from None
        yield
    finally:
        os.close(fd)


def acquire_updater_lock(lock_path: Path) -> ActivityLock | None:
    """Acquire a non-blocking cross-process exclusive lock compatible with ``is_updater_locked``."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _fcntl is not None:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(lock_path, flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise RuntimeError("UNSAFE_STATE_LOCK")
        if sys.platform == "linux" and lock_path.parent == host.ROOT / "data" and info.st_uid == 0:
            identity = host.service_identity()
            os.fchown(fd, identity["user"], identity["group"])
        handle = os.fdopen(fd, "a", encoding="utf-8")
        try:
            _fcntl.flock(handle, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return None
            raise
        return ActivityLock(handle, lambda: _fcntl.flock(handle, _fcntl.LOCK_UN))

    if sys.platform == "win32":
        handle_bin = lock_path.open("a+b")
        try:
            osfhandle = msvcrt.get_osfhandle(handle_bin.fileno())
            overlapped = _Overlapped()
            flags = _LOCKFILE_FAIL_IMMEDIATELY | _LOCKFILE_EXCLUSIVE_LOCK
            acquired = _kernel32.LockFileEx(osfhandle, flags, 0, 1, 0, ctypes.byref(overlapped))
            if not acquired:
                err = ctypes.get_last_error()
                handle_bin.close()
                if err in _WIN32_CONTENTION_ERRORS:
                    return None
                raise OSError(err, f"LockFileEx failed with Win32 error {err}")
        except BaseException:
            if not handle_bin.closed:
                handle_bin.close()
            raise

        def _unlock() -> None:
            if not handle_bin.closed:
                unlock_ov = _Overlapped()
                _kernel32.UnlockFileEx(
                    msvcrt.get_osfhandle(handle_bin.fileno()), 0, 1, 0, ctypes.byref(unlock_ov)
                )

        return ActivityLock(handle_bin, _unlock)

    handle_fallback = lock_path.open("a+b")  # pragma: no cover
    return ActivityLock(handle_fallback)


@contextlib.contextmanager
def scoped_install_network(
    data_dir: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> Iterator[tuple[dict[str, str], Path]]:
    """Provide a proxy-free install environment with an owner-only temporary ``pip.conf``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="codex-tg-update-net-", dir=data_dir) as name:
        root = Path(name)
        pip_config = root / "pip.conf"
        pip_config.write_text("[global]\ndisable-pip-version-check = true\n", encoding="utf-8")
        pip_config.chmod(0o600)

        source = base_env if base_env is not None else os.environ
        environment = host.clean_build_env(source)
        environment["HOME"] = str(root)
        environment["PIP_CONFIG_FILE"] = str(pip_config)
        environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        for key in ("PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_FIND_LINKS", "PIP_NO_INDEX"):
            environment.pop(key, None)

        test_index = environment.get("CODEX_TG_TEST_PIP_INDEX_URL", "").strip()
        if test_index:
            allow_insecure = allow_insecure_test_urls(environment)
            validated_index = validate_download_url(test_index, allow_insecure=allow_insecure)
            environment["PIP_INDEX_URL"] = validated_index
            parsed = urlsplit(validated_index)
            if (
                allow_insecure
                and parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            ):
                environment["PIP_TRUSTED_HOST"] = parsed.hostname
        else:
            environment["PIP_INDEX_URL"] = "https://pypi.org/simple"

        test_find_links = environment.get("CODEX_TG_TEST_PIP_FIND_LINKS", "").strip()
        if test_find_links:
            environment["PIP_FIND_LINKS"] = test_find_links

        if environment.get("CODEX_TG_TEST_NO_INDEX", "").strip() == "1":
            environment["PIP_NO_INDEX"] = "1"

        yield environment, root


@contextlib.contextmanager
def _validated_stream(client: httpx.Client, url: str, allow_insecure: bool | None) -> Iterator[httpx.Response]:
    for _hop in range(6):
        with client.stream("GET", url, follow_redirects=False) as response:
            if not response.is_redirect:
                yield response
                return
            location = response.headers.get("location")
            if not location:
                raise RuntimeError("redirect missing location")
            next_url = str(response.url.join(location))
            url = validate_download_url(next_url, allow_insecure=allow_insecure)
    raise RuntimeError("too many redirects")


def download_file(
    url: str,
    target: Path,
    *,
    max_bytes: int = 128 * 1024 * 1024,
    timeout: float = 180.0,
    allow_insecure: bool | None = None,
    client: httpx.Client | None = None,
) -> int:
    """Stream-download ``url`` directly (no proxy env) into ``target`` with strict size cap."""
    validated_url = validate_download_url(url, allow_insecure=allow_insecure)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    owns_client = client is None
    active_client = client or httpx.Client(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout, connect=15.0),
        headers={"User-Agent": "codex-tg-updater"},
    )
    total = 0
    try:
        with _validated_stream(active_client, validated_url, allow_insecure) as response:
            response.raise_for_status()
            # Ensure redirect targets also satisfy HTTPS policy.
            validate_download_url(str(response.url), allow_insecure=allow_insecure)
            raw_len = response.headers.get("content-length")
            if raw_len is not None:
                try:
                    declared = int(raw_len)
                except ValueError:
                    declared = 0
                if declared > max_bytes:
                    raise RuntimeError(f"download exceeds size limit ({declared} > {max_bytes})")
            with tmp_path.open("xb") as output:
                for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("download exceeds size limit")
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
        os.replace(tmp_path, target)
        return total
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(f"download failed ({type(exc).__name__}): {sanitize_detail(str(exc))}") from exc
    finally:
        tmp_path.unlink(missing_ok=True)
        if owns_client:
            active_client.close()


def atomic_write_bytes(target: Path, data: bytes, mode: int = 0o600, *, service_owned: bool = False) -> None:
    """Atomically write ``data`` to ``target`` with ``fsync`` and explicit permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(data)
            handle.flush()
            if sys.platform == "linux":
                os.fchmod(handle.fileno(), mode)
                if service_owned:
                    identity = host.service_identity()
                    os.fchown(handle.fileno(), identity["user"], identity["group"])
            os.fsync(handle.fileno())
        if sys.platform != "linux":
            tmp_path.chmod(mode)
        os.replace(tmp_path, target)
        _fsync_dir(target.parent)
    finally:
        tmp_path.unlink(missing_ok=True)


def atomic_copy(source: Path, target: Path, mode: int) -> None:
    """Atomically copy ``source`` to ``target`` applying POSIX ``mode``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.new")
    try:
        shutil.copy2(source, temporary)
        temporary.chmod(mode)
        temporary.replace(target)
        _fsync_dir(target.parent)
    finally:
        temporary.unlink(missing_ok=True)


def backup_file(source: Path, directory: Path) -> Path | None:
    """Copy an existing file into ``directory`` for rollback restoration."""
    if not source.exists() and not source.is_symlink():
        return None
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / source.name
    shutil.copy2(source, target, follow_symlinks=False)
    return target


def restore_file(backup: Path | None, target: Path) -> None:
    """Restore ``target`` from ``backup``, or remove ``target`` if ``backup`` is None."""
    if backup is None:
        target.unlink(missing_ok=True)
        return
    if backup.is_symlink():
        switch_symlink(target, Path(os.readlink(backup)))
        return
    mode = backup.stat().st_mode & 0o777
    atomic_copy(backup, target, mode or 0o644)


def _remove_existing_link(link_path: Path) -> None:
    is_junction = getattr(link_path, "is_junction", None)
    if callable(is_junction) and is_junction():
        os.rmdir(link_path)
    elif link_path.is_symlink() or link_path.exists():
        link_path.unlink()


def switch_symlink(link_path: Path, target: Path) -> None:
    """Atomically point ``link_path`` at ``target`` (POSIX atomic symlink; Win32 fallback)."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        temporary = link_path.with_name(f".{link_path.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        temporary.unlink(missing_ok=True)
        try:
            temporary.symlink_to(target)
            temporary.replace(link_path)
            _fsync_dir(link_path.parent)
        finally:
            if temporary.is_symlink():
                temporary.unlink(missing_ok=True)
        return

    # Windows: attempt real symlink first; fall back to NTFS junction (dirs) or hardlink (files)
    # when running unprivileged without Developer Mode (WinError 1314).
    resolved_target = target.resolve() if target.exists() else target
    is_dir = resolved_target.is_dir()
    temporary = link_path.with_name(f".{link_path.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        temporary.symlink_to(target, target_is_directory=is_dir)
        _remove_existing_link(link_path)
        temporary.replace(link_path)
        return
    except OSError as exc:
        if temporary.is_symlink():
            temporary.unlink(missing_ok=True)
        if getattr(exc, "winerror", None) != 1314:
            raise

    _remove_existing_link(link_path)
    if is_dir:
        import _winapi

        _winapi.CreateJunction(str(resolved_target), str(link_path))
    else:
        os.link(resolved_target, link_path)


def resolve_link_target(link_path: Path, *, versions_dir: Path | None = None) -> Path | None:
    """Resolve current target of a managed symlink / Windows junction / Windows hardlink."""
    if not link_path.exists() and not link_path.is_symlink():
        return None
    is_junction = getattr(link_path, "is_junction", None)
    if link_path.is_symlink() or (callable(is_junction) and is_junction()):
        return link_path.resolve()
    if os.name == "nt" and link_path.is_file() and versions_dir is not None and versions_dir.is_dir():
        for candidate in versions_dir.iterdir():
            if candidate.is_file():
                with contextlib.suppress(OSError):
                    if os.path.samefile(link_path, candidate):
                        return candidate.resolve()
    return link_path.resolve()


def write_update_status(
    status_path: Path,
    update_id: str,
    mode: str,
    state: str,
    detail: str,
    *,
    notified: bool = False,
) -> None:
    """Atomically write ``0600`` ``update-status.json`` matching Gateway's status schema."""
    payload = json.dumps(
        {
            "id": update_id,
            "mode": mode,
            "state": state,
            "detail": detail[:1200],
            "notified": bool(notified),
            "updated_at": int(time.time()),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    atomic_write_bytes(status_path, payload, mode=0o600, service_owned=status_path.parent == host.ROOT / "data")


def sanitize_detail(
    text: str,
    *,
    credentials_path: Path | None = None,
    extra_secrets: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    """Redact environment secrets, credentials.json keys, Bearer/Bot tokens, and URL creds."""
    result = str(text)
    source_env = env if env is not None else os.environ
    for name, value in source_env.items():
        if value and len(value) >= 6 and any(marker in name.upper() for marker in _SENSITIVE_ENV_MARKERS):
            result = result.replace(value, "[REDACTED]")
    if credentials_path is not None:
        # Read the same non-link inode we checked. Never block on a FIFO in the writable data directory.
        with contextlib.suppress(OSError, ValueError):
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(credentials_path, flags), "rb") as handle:
                info = os.fstat(handle.fileno())
                limit = 8 * 1024 * 1024
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit:
                    vault = json.loads(handle.read(limit + 1))
                    versions = vault.get("versions") if isinstance(vault, dict) else None
                    if isinstance(versions, dict):
                        for entry in versions.values():
                            key = entry.get("api_key") if isinstance(entry, dict) else None
                            if isinstance(key, str) and len(key) >= 6:
                                result = result.replace(key, "[REDACTED]")
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            result = result.replace(secret, "[REDACTED]")
    result = _BEARER_RE.sub("Bearer [REDACTED]", result)
    result = _BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", result)
    result = _API_KEY_RE.sub("[REDACTED_API_KEY]", result)
    result = _URL_CREDS_RE.sub(r"\1[REDACTED]@", result)
    return result


def notify_telegram(
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """Send a best-effort Telegram update notification respecting ``CODEX_TG_TELEGRAM_API_BASE``."""
    source_env = env if env is not None else os.environ
    token = source_env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = source_env.get("ALLOWED_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    api_base = resolve_telegram_api_base(source_env)
    url = f"{api_base}/bot{token}/sendMessage"
    owns_client = client is None
    active_client = client or httpx.Client(
        trust_env=False,
        timeout=httpx.Timeout(20.0, connect=10.0),
    )
    try:
        for attempt in range(3):
            try:
                response = active_client.post(
                    url,
                    json={"chat_id": chat_id, "text": text[:3900], "disable_web_page_preview": True},
                )
                if response.is_success:
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        return True
            except Exception:
                pass
            if attempt < 2:
                time.sleep(float(attempt + 1))
        return False
    finally:
        if owns_client:
            active_client.close()


def run_checked(
    command: Sequence[str | Path],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout: float = 300.0,
    credentials_path: Path | None = None,
) -> str:
    """Execute a subprocess, raising a strictly sanitized RuntimeError on failure or timeout."""
    argv = [str(item) for item in command]
    label = Path(argv[0]).name if argv else "command"
    try:
        result = subprocess.run(
            argv,
            env=dict(env) if env is not None else None,
            cwd=str(cwd) if cwd is not None else None,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(tr("update.timeout", (env or {}).get("CODEX_TG_LANGUAGE", "zh-CN"), command=label, seconds=f"{timeout:g}")) from None
    combined = "\n".join(part for part in (result.stdout, result.stderr) if part)
    safe_output = sanitize_detail(combined, credentials_path=credentials_path, env=env)
    if result.returncode != 0:
        raise RuntimeError(tr("update.exit", (env or {}).get("CODEX_TG_LANGUAGE", "zh-CN"), command=label, code=result.returncode, reason=safe_output[-1600:]))
    return (result.stdout or "").strip()


__all__ = [
    "ActivityLock",
    "acquire_activity",
    "acquire_updater_lock",
    "atomic_copy",
    "atomic_write_bytes",
    "backup_file",
    "download_file",
    "notify_telegram",
    "resolve_link_target",
    "restore_file",
    "run_checked",
    "sanitize_detail",
    "scoped_install_network",
    "switch_symlink",
    "write_update_status",
]
