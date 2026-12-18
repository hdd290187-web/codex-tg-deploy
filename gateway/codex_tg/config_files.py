"""Atomic local config files and conservative, credential-free exports."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ._config_normalize import claude_restrictions, legacy_full_access
from .credentials import execution_mode

_MAX_CONFIG_BYTES = 8 * 1024 * 1024

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "key",
    "token",
    "password",
    "passwd",
    "secret",
    "credential",
    "authorization",
    "cookie",
    "auth",
    "passphrase",
    "bearer",
)
_SENSITIVE_CONTAINER_KEYS: frozenset[str] = frozenset(
    {
        "env",
        "environment",
        "headers",
        "httpheaders",
        "envhttpheaders",
        "queryparams",
        "args",
        "command",
        "apikeyhelper",
    }
)
_SECRET_VALUE_RE = re.compile(
    r"(?i)"
    r"(?:bearer\s|basic\s|"
    r"\bsk-|tvly-|gh[pousr]_|github_pat_|"
    r"\bAKIA[A-Z0-9]{16}\b|"
    r"-----BEGIN|"
    r"\d{6,15}:[\w-]{20,})"
)
_URL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")

def config_target(path: Path) -> Path:
    """Resolve and validate a local configuration file target safely across platforms."""
    target = path.resolve(strict=path.is_symlink())
    is_posix = os.name == "posix"
    if target.exists():
        info = target.stat()
        hardlinked = info.st_nlink != 1 if is_posix else info.st_nlink > 1
        if not stat.S_ISREG(info.st_mode) or hardlinked or info.st_size > _MAX_CONFIG_BYTES:
            raise ValueError("配置必须是小于 8 MiB 的独立普通文件")
        if is_posix and getattr(os, "geteuid", lambda: -1)() == 0 and (
            info.st_uid != 0 or info.st_mode & 0o022
        ):
            raise ValueError("配置目标必须由 root 拥有且其他用户不可写")
    if is_posix:
        for parent in target.parents:
            if parent.exists():
                mode = parent.stat().st_mode
                if mode & 0o002 and not (mode & stat.S_ISVTX):
                    raise ValueError("配置目录可被其他用户写入")
    return target


def atomic_write(path: Path, raw: bytes) -> None:
    """Atomically write bytes to ``path`` with 0600 permissions and directory fsync."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        try:
            out = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
        if hasattr(os, "O_DIRECTORY"):
            dir_fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        Path(name).unlink(missing_ok=True)


def backup_legacy_permissions(engine: str, path: Path, *, backup_dir: Path | None = None) -> Path | None:
    """Save the exact original before a high-permission file is replaced, once per digest."""
    if not path.is_file():
        return None
    path = path.resolve(strict=True)
    raw = path.read_bytes()
    try:
        if engine == "codex":
            import tomlkit

            doc = tomlkit.loads(raw.decode("utf-8-sig")).unwrap()
        else:
            doc = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        # An unreadable legacy file cannot be safely classified. Preserve it too.
        doc = None
    if isinstance(doc, dict) and not legacy_full_access(engine, doc):
        return None
    return backup_original(backup_dir or path.parent, path.name, raw)


def backup_replaced_config(engine: str, path: Path, rendered: str, directory: Path) -> Path | None:
    """Keep a private copy of discarded settings. Only high permissions require confirmation."""
    if not path.is_file():
        return None
    if legacy := backup_legacy_permissions(engine, path, backup_dir=directory):
        return legacy
    raw = path.resolve(strict=True).read_bytes()
    if raw != rendered.encode("utf-8"):
        backup_original(directory, path.name, raw)
    return None


def backup_original(directory: Path, filename: str, raw: bytes) -> Path:
    """Keep the exact pre-migration bytes once per digest in the caller's private directory."""
    if Path(filename).name != filename or directory.is_symlink():
        raise ValueError("Unsafe permissions backup directory")
    backup = directory / f"{filename}.before-workspace-{hashlib.sha256(raw).hexdigest()[:16]}"
    if backup.is_symlink() or (backup.exists() and (
        not backup.is_file() or backup.stat().st_nlink > 1 or backup.read_bytes() != raw
    )):
        raise ValueError("Unsafe permissions backup target")
    if not backup.exists():
        atomic_write(backup, raw)
    return backup


def remove_legacy_dotenv_binding(codex_home: Path, backup_dir: Path) -> bool:
    """Preserve the old file privately before removing an unversioned duplicate key."""
    path = codex_home / ".env"
    if not path.exists():
        return False
    target = config_target(path)
    raw = target.read_bytes()
    lines = raw.decode("utf-8-sig").splitlines(keepends=True)
    kept = [line for line in lines if not re.match(r"^\s*(?:export\s+)?CODEX_TG_API_KEY\s*=", line)]
    if kept == lines:
        return False
    backup_original(backup_dir, path.name, raw)
    atomic_write(target, "".join(kept).encode("utf-8"))
    return True


def _sanitize_url(raw_url: str) -> str:
    try:
        url = urlsplit(raw_url)
        host = url.hostname or ""
        port = url.port
    except ValueError:
        return "[REDACTED]"
    host_part = f"[{host}]" if ":" in host else host
    netloc = f"{host_part}:{port}" if (host_part and port is not None) else host_part
    return urlunsplit((url.scheme, netloc, url.path, "", ""))


def redact_config(value: Any) -> Any:
    """Conservatively redact credentials, headers, env, args, and URL secrets.

    Unknown env/header/argument names can hold opaque credentials, so those
    containers are redacted as a whole. ``env_key`` *names* (and boolean
    ``requires_openai_auth`` flags) are preserved while still scanning their
    string values for embedded secret patterns.
    """
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, child in value.items():
            lower = re.sub(r"[^a-z]", "", str(key).lower())
            if (
                lower == "envkey"
                or (key in {"requires_openai_auth", "api_key_model_discovery"} and isinstance(child, bool))
                or (key == "model_auto_compact_token_limit" and type(child) is int)
            ):
                result[key] = redact_config(child)
                continue
            sensitive = (
                any(token in lower for token in _SENSITIVE_KEY_SUBSTRINGS)
                or lower in _SENSITIVE_CONTAINER_KEYS
            )
            result[key] = "[REDACTED]" if sensitive else redact_config(child)
        return result
    if isinstance(value, list):
        return [redact_config(item) for item in value]
    if isinstance(value, str):
        if _SECRET_VALUE_RE.search(value):
            return "[REDACTED]"
        if "://" in value:
            stripped = value.strip()
            if _URL_TOKEN_RE.fullmatch(stripped):
                return _sanitize_url(stripped)
            return _URL_TOKEN_RE.sub(lambda match: _sanitize_url(match.group(0)), value)
    return value


def claude_snapshot(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select data-only settings for one turn. Never pass endpoint helpers or hooks."""
    value: object = json.loads(config_target(path).read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("Claude settings 根必须是对象")
    backup_legacy_permissions("claude", path)
    settings: dict[str, Any] = {
        k: copy.deepcopy(v) for k, v in value.items() if k in {
            "model", "language", "effortLevel", "showThinkingSummaries", "fileCheckpointingEnabled",
            "autoCompactEnabled", "autoMemoryEnabled",
        }
    }
    settings["disableAllHooks"] = True
    permissions = value.get("permissions", {})
    settings["permissions"] = {
        **claude_restrictions(permissions),
        "defaultMode": "bypassPermissions" if execution_mode() == "full" else "dontAsk",
    }
    models = value.get("modelSettings")
    if isinstance(models, dict):
        settings["modelSettings"] = {
            k: {"effortLevel": config["effortLevel"]} for k, config in models.items()
            if isinstance(config, dict) and isinstance(config.get("effortLevel"), str)
        }
    if not isinstance(value.get("mcpServers", {}), dict):
        raise ValueError("mcpServers 必须是对象")
    # Local integrations remain on disk. A template must never launch processes.
    return settings, {}
