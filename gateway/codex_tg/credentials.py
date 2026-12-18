"""Versioned credential storage, URL/key validation, and clean subprocess env."""
from __future__ import annotations

import ipaddress
import json
import os
import stat
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

_OFFICIAL_ENDPOINTS = {"codex": "https://api.openai.com/v1", "claude": "https://api.anthropic.com"}
# Explicit allowlist. Unknown credentials and routing variables must not reach tools.
_RUNTIME_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
    "TMPDIR", "TMP", "TEMP", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE",
})


def execution_mode() -> Literal["workspace", "full"]:
    """Only the service owner can opt in via the process environment at startup."""
    return "full" if os.environ.get("CODEX_TG_EXECUTION_MODE") == "full" else "workspace"


def workspace_root() -> Path:
    raw = os.environ.get("CODEX_TG_WORKSPACE_ROOT", "").strip() or "/var/lib/codex-tg/workspaces"
    root = Path(raw)
    if not root.is_absolute() and not (os.name == "nt" and raw.startswith("/")):
        raise ValueError("CODEX_TG_WORKSPACE_ROOT must be an absolute path")
    if root.is_symlink():
        raise ValueError("CODEX_TG_WORKSPACE_ROOT cannot be a symbolic link")
    resolved = root.resolve()
    if resolved == resolved.parent:
        raise ValueError("CODEX_TG_WORKSPACE_ROOT cannot be the filesystem root")
    return resolved


def checked_workspace(cwd: str) -> str:
    """Recheck on dispatch, including resumed and queued tasks after a symlink change."""
    path = Path(cwd).resolve(strict=True)
    if not path.is_dir() or (execution_mode() != "full" and not path.is_relative_to(workspace_root())):
        raise ValueError("Working directory outside CODEX_TG_WORKSPACE_ROOT")
    return str(path)


def official_base_url(engine: str) -> str:
    if engine not in _OFFICIAL_ENDPOINTS:
        raise ValueError("Unsupported engine")
    return _OFFICIAL_ENDPOINTS[engine]


def endpoint_ready(ep: Mapping[str, Any]) -> bool:
    """Validate an existing binding without inferring the destination of a stored key."""
    if ep.get("auth") == "login":
        return ep.get("engine", "codex") == "codex" and not ep.get("base_url") and not ep.get("api_key")
    if ep.get("auth", "api_key") not in ("api_key", "bearer"):
        return False
    if ep.get("engine") == "codex" and ep.get("auth") == "bearer":
        return False
    base, key = ep.get("base_url"), ep.get("api_key")
    if not isinstance(base, str) or not base.strip() or not isinstance(key, str):
        return False
    try:
        if "engine" in ep:
            if not isinstance(ep["engine"], str):
                return False
            normalized_endpoint(ep["engine"], base, key, ep.get("auth", "api_key"))
        else:
            validate_url(base)
            validate_key(key)
    except ValueError:
        return False
    return True


def normalized_endpoint(engine: str, base_url: str, api_key: str, auth: str = "api_key") -> dict[str, str]:
    """Build a new binding. Only an intentional new API configuration may omit its URL."""
    official = official_base_url(engine)
    if auth == "login":
        if engine != "codex" or base_url or api_key:
            raise ValueError("Codex CLI login cannot be combined with an API key or endpoint")
    else:
        if auth != "api_key" and not (auth == "bearer" and engine == "claude"):
            raise ValueError("Unsupported endpoint authentication mode")
        base_url = validate_url(base_url or official)
        hostname = urlsplit(base_url).hostname
        for other_engine, url in _OFFICIAL_ENDPOINTS.items():
            if other_engine != engine and hostname and hostname.rstrip(".") == urlsplit(url).hostname:
                raise ValueError("Endpoint belongs to a different engine")
        api_key = validate_key(api_key)
    return {"engine": engine, "base_url": base_url, "api_key": api_key, "auth": auth}


def atomic_json(path: Path, data: Mapping[str, Any], *, create_only: bool = False) -> None:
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
        if create_only:
            # Publish the complete file without replacing a concurrently created vault.
            os.link(name, path)
            Path(name).unlink()
        else:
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
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Base URL 含无效字符")
    value = value.strip()
    if any(c.isspace() or c in "\\?#" for c in value):
        raise ValueError("Base URL 含无效字符")
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("Base URL 无效") from None
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "%" in parsed.netloc
        or parsed.netloc.endswith(":")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Base URL 必须是 HTTP(S) 地址，不能含凭据、查询或片段")
    if parsed.scheme == "http" and parsed.hostname != "localhost":
        try:
            addr = ipaddress.ip_address(parsed.hostname)
            if not addr.is_loopback:
                raise ValueError()
        except ValueError:
            raise ValueError("公网 Base URL 必须使用 HTTPS；本地开发可使用 HTTP") from None
    try:
        if parsed.port == 0:
            raise ValueError("port zero")
    except ValueError:
        raise ValueError("Base URL 端口无效") from None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def validate_key(value: str) -> str:
    if not value.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("API Key 格式无效")
    value = value.strip()
    if not value or len(value) > 4096 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("API Key 格式无效")
    return value


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Do not let a duplicate JSON key shadow a credential or a denial rule."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return obj


class Credentials:
    """Versioned 0600 secret file, separate from the ordinary SQLite state.

    Immutable revisions let queued tasks retain credentials across rotations and
    restarts. Only opaque revision ids are stored in the tasks table.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            info = path.lstat()
        except FileNotFoundError:
            self.data: dict[str, Any] = {"active": {}, "versions": {}}
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError("Credentials must be a private regular file")
        self.data = self._decode(path.read_bytes())

    @staticmethod
    def _decode(raw: bytes) -> dict[str, Any]:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
        if (not isinstance(data, dict) or not isinstance(data.get("active"), dict)
                or not isinstance(data.get("versions"), dict)
                or any(not isinstance(ref, str) for ref in data["active"].values())
                or any(not isinstance(entry, dict) for entry in data["versions"].values())):
            raise ValueError("Invalid credentials file structure")
        return data

    @classmethod
    def managed_restore_bytes(cls, raw: bytes | None) -> bytes:
        """Restore a complete binding snapshot independently of the newer host environment."""
        data = cls._decode(raw) if raw is not None else {"active": {}, "versions": {}}
        # An empty slot here is a saved decision, not a first boot. Pin it before
        # publishing the file so a restart cannot seed it from the live env.
        # Keep every existing reference, including unusable legacy revisions.
        missing = [engine for engine in ("codex", "claude") if not data["active"].get(engine)]
        if not missing and raw is not None:
            return raw
        for engine in missing:
            data = cls._with_revision(data, engine, {"engine": engine, "auth": "unconfigured"})
        return json.dumps(data, ensure_ascii=False).encode("utf-8")

    def ensure_exists(self) -> None:
        """Publish an empty vault only on a fresh install, without replacing existing evidence."""
        if not self.path.exists():
            atomic_json(self.path, self.data, create_only=True)

    def check_binding(self, entry: Mapping[str, str]) -> None:
        """An unknown historical destination cannot authorize a new binding for the same key."""
        key = entry["api_key"]
        if not key:
            return
        for previous in self.data["versions"].values():
            if str(previous.get("api_key", "")).strip() != key:
                continue
            if not endpoint_ready(previous) or validate_url(previous["base_url"]) != entry["base_url"]:
                raise ValueError("The key has a different or unknown destination. Use a fresh key.")

    def current_ref(self, engine: str) -> str:
        return str(self.data["active"].get(engine, ""))

    def has_history(self, engine: str) -> bool:
        return any(entry.get("engine") == engine for entry in self.data["versions"].values())

    def get(self, engine: str, ref: str | None = None) -> dict[str, Any]:
        revision = ref if ref is not None else self.current_ref(engine)
        if not revision:
            return {}
        entry = self.data["versions"].get(revision, {})
        if not isinstance(entry, dict) or entry.get("engine") != engine:
            return {}
        # Never attach a legacy unbound key to an inferred or template URL.
        if not endpoint_ready(entry):
            return {}
        try:
            return normalized_endpoint(engine, str(entry.get("base_url") or ""), str(entry.get("api_key") or ""),
                                       str(entry.get("auth") or "api_key"))
        except ValueError:
            return {}

    def save(self, engine: str, base_url: str, api_key: str, auth: str = "api_key") -> str:
        entry = normalized_endpoint(engine, base_url, api_key, auth)
        self.check_binding(entry)
        return self._publish_revision(engine, entry)

    def deactivate(self, engine: str) -> None:
        """Pin a non-credential revision so stale environment seeds cannot undo a disconnect.

        A missing ref means never initialized to bootstrap and means use the current
        binding to the scheduler. Keep a distinct ref that resolves to no endpoint,
        including after a later rebind. Existing unusable legacy refs already do this.
        """
        official_base_url(engine)
        if self.current_ref(engine) and not self.get(engine):
            return
        self._publish_revision(engine, {"engine": engine, "auth": "unconfigured"})

    @staticmethod
    def _with_revision(data: dict[str, Any], engine: str, entry: dict[str, str]) -> dict[str, Any]:
        revision = uuid.uuid4().hex
        return {
            **data,
            "versions": {**data["versions"], revision: entry},
            "active": {**data["active"], engine: revision},
        }

    def _publish_revision(self, engine: str, entry: dict[str, str]) -> str:
        data = self._with_revision(self.data, engine, entry)
        atomic_json(self.path, data)
        self.data = data
        return self.current_ref(engine)

    def secrets(self) -> list[str]:
        return [
            str(entry["api_key"])
            for entry in self.data["versions"].values()
            if entry.get("api_key")
        ]


def clean_environment() -> dict[str, str]:
    """Return a copy of ``os.environ`` stripped of gateway secrets and proxy vars."""
    return {key: value for key, value in os.environ.items() if key.upper() in _RUNTIME_ENV}
