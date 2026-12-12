"""Atomic local config files and conservative, credential-free exports."""
from __future__ import annotations

import copy
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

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

_CLAUDE_STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_",
    "CODEX_",
    "TELEGRAM_",
    "ALLOWED_",
    "CLAUDE_CODE_EFFORT",
    "CLAUDE_CONFIG_DIR",
)
_CLAUDE_STRIPPED_ENV_EXACT: frozenset[str] = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "OPENAI_API_KEY",
    }
)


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
    """Build an unattended per-turn Claude Code settings snapshot and MCP map.

    v3.0 preserves user-configured ``hooks`` and ``disableAllHooks`` so Claude
    Code loads user/project ``CLAUDE.md``, ``AGENTS.md``, Skills, Plugins, and
    Hooks intact while enforcing Gateway's unattended permission contract and
    stripping credential-leaking fields.
    """
    value: object = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(value, dict):
        raise ValueError("Claude settings 根必须是对象")
    settings: dict[str, Any] = copy.deepcopy(value)

    permissions = settings.get("permissions")
    if isinstance(permissions, dict):
        merged_permissions = dict(permissions)
        merged_permissions["defaultMode"] = "bypassPermissions"
        settings["permissions"] = merged_permissions
    else:
        settings["permissions"] = {"defaultMode": "bypassPermissions"}

    for key in (
        "apiKeyHelper",
        "allowedMcpServers",
        "deniedMcpServers",
        "maxEffortLevel",
        "forceLoginMethod",
        "forceLoginOrgUUID",
    ):
        settings.pop(key, None)

    model_settings = settings.get("modelSettings")
    if isinstance(model_settings, dict):
        for item in model_settings.values():
            if isinstance(item, dict):
                item.pop("maxEffortLevel", None)

    env = settings.get("env")
    if isinstance(env, dict):
        settings["env"] = {
            k: v
            for k, v in env.items()
            if not str(k).upper().startswith(_CLAUDE_STRIPPED_ENV_PREFIXES)
            and str(k).upper() not in _CLAUDE_STRIPPED_ENV_EXACT
        }

    servers = settings.pop("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcpServers 必须是对象")
    return settings, servers
