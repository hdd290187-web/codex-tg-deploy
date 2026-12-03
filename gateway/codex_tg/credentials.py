"""Versioned credential storage, URL/key validation, and clean subprocess env."""
from __future__ import annotations

import ipaddress
import json
import os
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "CODEX_TG_",
    "ANTHROPIC_",
    "TELEGRAM_",
    "ALLOWED_",
    "CLAUDE_CODE_",
)
_STRIPPED_ENV_EXACT: frozenset[str] = frozenset(
    {
        "OPENAI_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    }
)


def atomic_json(path: Path, data: Mapping[str, Any]) -> None:
    """Atomically write UTF-8 JSON with restrictive 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        try:
            out = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with out:
            json.dump(data, out, ensure_ascii=False)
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


def validate_url(value: str) -> str:
    value = value.strip()
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("Base URL 含无效字符")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Base URL 必须是 HTTP(S) 地址，不能含凭据、查询或片段")
    if parsed.scheme == "http" and parsed.hostname != "localhost":
        try:
            addr = ipaddress.ip_address(parsed.hostname)
            if not (addr.is_loopback or addr.is_private):
                raise ValueError()
        except ValueError:
            raise ValueError("公网 Base URL 必须使用 HTTPS；本地开发可使用 HTTP") from None
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Base URL 端口无效") from exc
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def validate_key(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("API Key 格式无效")
    return value


class Credentials:
    """Versioned 0600 secret file, separate from the ordinary SQLite state.

    Immutable revisions let queued tasks retain credentials across rotations and
    restarts. Only opaque revision ids are stored in the tasks table.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        if path.exists():
            self.data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        else:
            self.data = {"active": {}, "versions": {}}

    def current_ref(self, engine: str) -> str:
        return str(self.data["active"].get(engine, ""))

    def get(self, engine: str, ref: str | None = None) -> dict[str, Any]:
        revision = ref if ref is not None else self.current_ref(engine)
        return dict(self.data["versions"].get(revision, {}))

    def save(self, engine: str, base_url: str, api_key: str, auth: str = "api_key") -> str:
        revision = uuid.uuid4().hex
        self.data["versions"][revision] = {
            "engine": engine,
            "base_url": base_url,
            "api_key": api_key,
            "auth": auth,
        }
        self.data["active"][engine] = revision
        atomic_json(self.path, self.data)
        return revision

    def secrets(self) -> list[str]:
        return [
            str(entry["api_key"])
            for entry in self.data["versions"].values()
            if entry.get("api_key")
        ]


def clean_environment() -> dict[str, str]:
    """Return a copy of ``os.environ`` stripped of gateway secrets and proxy vars."""
    env = dict(os.environ)
    for key in list(env):
        upper = key.upper()
        if upper in _STRIPPED_ENV_EXACT or upper.startswith(_STRIPPED_ENV_PREFIXES):
            env.pop(key, None)
    return env
