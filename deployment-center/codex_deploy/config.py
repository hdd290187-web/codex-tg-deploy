"""Runtime configuration for Codex TG Deployment Center."""
from __future__ import annotations

import base64
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final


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


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable settings for the web deployment center process.

    Note: By design, the web process NEVER holds ``release-private.pem``.
    Release and component manifest signing is delegated to the isolated
    ``codex-deploy-component-sync.service`` / ``release-tools`` workers.
    """

    password_hash: str
    master_key: bytes
    token_pepper: bytes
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
            master_key = base64.urlsafe_b64decode(required["CODEX_DEPLOY_MASTER_KEY"])
            pepper = base64.urlsafe_b64decode(required["CODEX_DEPLOY_TOKEN_PEPPER"])
        except Exception as exc:
            raise RuntimeError("invalid base64 key material") from exc
        if len(master_key) != 32 or len(pepper) < 32:
            raise RuntimeError("master key and token pepper must be at least 256 bits")
        base_url = required["PUBLIC_BASE_URL"].rstrip("/")
        if not base_url.startswith(("https://", "http://")):
            raise RuntimeError("PUBLIC_BASE_URL must be an absolute HTTP(S) URL")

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
