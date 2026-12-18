"""Runtime configuration for Codex TG Deployment Center."""
from __future__ import annotations

import base64
import ipaddress
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit


def import_config_defaults() -> Any:
    """Safely import the single authoritative ``codex_tg.config_defaults`` module."""
    try:
        from codex_tg import config_defaults
    except ModuleNotFoundError:  # pragma: no cover - fallback when PYTHONPATH omits gateway/
        for parent in Path(__file__).resolve().parents:
            candidate = parent / "gateway"
            if (candidate / "codex_tg" / "config_defaults.py").is_file():
                gateway_dir = str(candidate)
                if gateway_dir not in sys.path:
                    sys.path.insert(0, gateway_dir)
                break
        from codex_tg import config_defaults
    return config_defaults


_CONFIG_DEFAULTS = import_config_defaults()

PREFIX: Final[str] = "/codex-deploy"
MODEL_EFFORTS: Final[tuple[str, ...]] = tuple(str(x) for x in _CONFIG_DEFAULTS.CODEX_REASONING_EFFORTS)
PLAN_EFFORTS: Final[tuple[str, ...]] = tuple(str(x) for x in _CONFIG_DEFAULTS.CODEX_REASONING_EFFORTS)
CLAUDE_EFFORTS: Final[tuple[str, ...]] = tuple(str(x) for x in _CONFIG_DEFAULTS.CLAUDE_EFFORT_LEVELS)


_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SAFE_PATH = re.compile(r"/[a-zA-Z0-9._~/-]*")


def validated_base_url(value: str, *, public_center: bool = False) -> str:
    """Canonical URL safe for both HTTP clients and the installer's literal shell substitutions."""
    if not value.isascii() or any(ord(c) < 33 or ord(c) == 127 or c in "\\?#%@" for c in value):
        raise ValueError("provider.invalid_url")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
        if parsed.scheme not in {"https", "http"} or not host or port == 0 or parsed.netloc.endswith(":"):
            raise ValueError
        if parsed.path and (not _SAFE_PATH.fullmatch(parsed.path) or "//" in parsed.path
                            or any(part in {".", ".."} for part in parsed.path.split("/"))):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            if (len(host) > 253 or any(not _HOST_LABEL.fullmatch(part) for part in host.split("."))
                    or re.fullmatch(r"(?:0x[a-f0-9]+|[0-9]+)(?:\.(?:0x[a-f0-9]+|[0-9]+))*", host)):
                raise ValueError from None
        literal_host = f"[{host}]" if isinstance(address, ipaddress.IPv6Address) else host
        expected = f"{literal_host}:{port}" if port is not None else literal_host
        if expected != parsed.netloc.lower():
            raise ValueError
        if parsed.scheme == "http" and host != "localhost" and not (address and address.is_loopback):
            raise ValueError
        if not public_center and (host == "metadata" or host.endswith(".internal") or (
            address and not address.is_loopback and (not address.is_global or address.is_multicast or address.is_reserved)
        )):
            raise ValueError
        if (parsed.scheme, port) in {("https", 443), ("http", 80)}:
            expected = literal_host
        return urlunsplit((parsed.scheme, expected, parsed.path.rstrip("/"), "", ""))
    except ValueError:
        raise ValueError("provider.invalid_url") from None


def official_endpoint(engine: str) -> str:
    from codex_tg.credentials import official_base_url

    return official_base_url(engine)


def resolve_endpoint(engine: str, mode: str | None, base_url: str, api_key: str) -> tuple[str, str]:
    """Resolve only explicit credential pairs. Never pair a key with a template URL."""
    official = official_endpoint(engine)
    if mode is None:  # Existing API callers supply a complete pair, or neither field.
        if not base_url and not api_key:
            mode = "unconfigured"
        elif base_url == official:
            mode = "official"
        else:
            mode = "custom"
    if (mode == "unconfigured" or (mode == "login" and engine == "codex")) and not base_url and not api_key:
        return mode, ""
    if mode == "official" and base_url in {"", official} and api_key:
        return mode, official
    reserved_hosts = {urlsplit(official_endpoint(e)).hostname for e in ("codex", "claude")}
    if mode == "custom" and base_url and api_key and urlsplit(base_url).hostname not in reserved_hosts:
        return mode, base_url
    raise ValueError(f"provider.{engine}_credentials")


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable settings for the web deployment center process.

    Note: By design, the web process NEVER holds ``release-private.pem``.
    Release and component manifest signing is delegated to the isolated
    ``codex-deploy-component-sync.service`` / ``release-tools`` workers.
    """

    password_hash: str = field(repr=False)
    master_key: bytes = field(repr=False)
    token_pepper: bytes = field(repr=False)
    public_base_url: str
    database_path: Path
    release_dir: Path
    installer_template: Path
    signing_public_key_path: Path
    session_seconds: int = 8 * 60 * 60
    deployment_seconds: int = 10 * 60
    install_session_seconds: int = 30 * 60
    secure_cookie: bool = True
    config_signing_private_key_path: Path = Path("/opt/codex-deploy/keys/config-template-private.pem")
    config_public_key_path: Path = Path("/opt/codex-deploy/keys/config-template-public.pem")
    component_trigger_path: Path | None = None
    migrate_template: Path | None = None

    def __post_init__(self) -> None:
        if len(self.master_key) != 32 or len(self.token_pepper) < 32:
            raise ValueError("Invalid signing or encryption key length")
        url = validated_base_url(self.public_base_url, public_center=True)
        object.__setattr__(self, "public_base_url", url)
        if url.startswith("https://") and not self.secure_cookie:
            raise ValueError("Secure cookies are required for HTTPS")
        if min(self.session_seconds, self.deployment_seconds, self.install_session_seconds) <= 0:
            raise ValueError("Session lifetimes must be positive")

    @property
    def resolved_migrate_template(self) -> Path:
        """Path to the public v2.x-to-v3.x migration script template."""
        if self.migrate_template is not None:
            return self.migrate_template
        return self.installer_template.parent / "migrate-v3.sh"

    @property
    def trigger_path(self) -> Path:
        """File touched by the web process to wake the privileged sync unit."""
        if self.component_trigger_path is not None:
            return self.component_trigger_path
        return self.database_path.parent / "component-sync.trigger"

    @property
    def component_history_dir(self) -> Path:
        """Directory holding archived signed ``components-<id>.json(.sig)`` files."""
        return self.release_dir / "history"

    @classmethod
    def from_env(cls) -> Settings:
        required = {
            "CODEX_DEPLOY_PASSWORD_HASH": os.getenv("CODEX_DEPLOY_PASSWORD_HASH", ""),
            "CODEX_DEPLOY_MASTER_KEY": os.getenv("CODEX_DEPLOY_MASTER_KEY", ""),
            "CODEX_DEPLOY_TOKEN_PEPPER": os.getenv("CODEX_DEPLOY_TOKEN_PEPPER", ""),
            "PUBLIC_BASE_URL": os.getenv("PUBLIC_BASE_URL", ""),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise RuntimeError(f"missing required settings: {', '.join(missing)}")
        try:
            master_key = base64.b64decode(required["CODEX_DEPLOY_MASTER_KEY"], altchars=b"-_", validate=True)
            pepper = base64.b64decode(required["CODEX_DEPLOY_TOKEN_PEPPER"], altchars=b"-_", validate=True)
        except Exception as exc:
            raise RuntimeError("invalid base64 key material") from exc
        if len(master_key) != 32 or len(pepper) < 32:
            raise RuntimeError("master key and token pepper must be at least 256 bits")
        try:
            base_url = validated_base_url(required["PUBLIC_BASE_URL"], public_center=True)
        except ValueError:
            raise RuntimeError("PUBLIC_BASE_URL must be an absolute HTTP(S) URL (HTTP only for loopback)") from None

        database_path = Path(os.getenv("CODEX_DEPLOY_DATABASE", "/opt/codex-deploy/data/deploy.db"))
        trigger_raw = os.getenv("CODEX_DEPLOY_TRIGGER_FILE", "").strip()
        trigger_path = Path(trigger_raw) if trigger_raw else (database_path.parent / "component-sync.trigger")
        migrate_raw = os.getenv("CODEX_DEPLOY_MIGRATE_SCRIPT", "").strip()
        migrate_template = Path(migrate_raw) if migrate_raw else None

        return cls(
            password_hash=required["CODEX_DEPLOY_PASSWORD_HASH"],
            master_key=master_key,
            token_pepper=pepper,
            public_base_url=base_url,
            database_path=database_path,
            release_dir=Path(os.getenv("CODEX_DEPLOY_RELEASES", "/opt/codex-deploy/releases")),
            installer_template=Path(
                os.getenv("CODEX_DEPLOY_INSTALLER", "/opt/codex-deploy/installer/install.sh")
            ),
            signing_public_key_path=Path(
                os.getenv("CODEX_DEPLOY_PUBLIC_KEY", "/opt/codex-deploy/keys/release-public.pem")
            ),
            secure_cookie=base_url.startswith("https://"),
            config_signing_private_key_path=Path(
                os.getenv(
                    "CODEX_DEPLOY_CONFIG_PRIVATE_KEY",
                    "/opt/codex-deploy/keys/config-template-private.pem",
                )
            ),
            config_public_key_path=Path(
                os.getenv(
                    "CODEX_DEPLOY_CONFIG_PUBLIC_KEY",
                    "/opt/codex-deploy/keys/config-template-public.pem",
                )
            ),
            component_trigger_path=trigger_path,
            migrate_template=migrate_template,
        )
