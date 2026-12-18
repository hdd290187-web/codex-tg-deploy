from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .config_defaults import (
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PLAN_EFFORT,
)
from .credentials import execution_mode, workspace_root


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def version_from_release_file(fallback: str) -> str:
    path = Path(os.getenv("CODEX_TG_VERSION_FILE", "/opt/codex-tg/current/VERSION"))
    try:
        value = path.read_text("utf-8").strip()
    except OSError:
        value = ""
    return value or fallback


@dataclass(frozen=True, slots=True)
class Config:
    telegram_token: str
    allowed_user_id: int
    allowed_chat_id: int
    model: str
    reasoning_effort: str
    plan_reasoning_effort: str
    release_base_url: str
    release_public_key_path: Path
    database_path: Path
    upload_dir: Path
    log_dir: Path
    health_port: int
    version: str
    max_upload_bytes: int
    upload_retention_days: int
    # Optional second-engine settings.
    claude_model: str = DEFAULT_CLAUDE_MODEL
    claude_effort: str = DEFAULT_CLAUDE_EFFORT
    claude_base_url: str | None = None
    claude_api_key: str | None = None
    environment_file: Path | None = None
    codex_prompt_enabled: bool = False
    config_public_key_path: Path = Path("/etc/codex-tg-config.pub")

    # Embedded adapters can supply an explicit workspace. Production always derives
    # its boundary from the administrator's process environment.
    workspace_root: Path | None = None
    codex_auth: str = "api_key"
    enable_claude: bool = True
    initial_locale: str = ""
    initial_timezone: str = ""

    @classmethod
    def from_env(cls) -> Config:
        raw_effort = os.getenv("CODEX_TG_REASONING_EFFORT", "").strip()
        reasoning_effort = raw_effort or DEFAULT_CODEX_EFFORT
        raw_plan_effort = os.getenv("CODEX_TG_PLAN_REASONING_EFFORT", "").strip()
        plan_reasoning_effort = (
            raw_plan_effort or (raw_effort if raw_effort else DEFAULT_CODEX_PLAN_EFFORT)
        )
        auth = os.getenv("CODEX_TG_AUTH", "api_key").strip() or "api_key"
        if auth not in {"login", "api_key"}:
            raise RuntimeError("Invalid CODEX_TG_AUTH. Choose login or api_key.")
        if auth == "login" and any(os.getenv(k, "").strip() for k in ("CODEX_TG_BASE_URL", "CODEX_TG_API_KEY")):
            raise RuntimeError("CLI login and API credentials cannot be combined")
        if os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip() and os.getenv("ANTHROPIC_API_KEY", "").strip():
            raise RuntimeError("Select one Claude credential type")
        user_id, chat_id = int(required("ALLOWED_USER_ID")), int(required("ALLOWED_CHAT_ID"))
        if user_id <= 0 or chat_id <= 0:
            raise RuntimeError("Owner and private chat IDs must be positive")
        return cls(
            workspace_root=None if execution_mode() == "full" else workspace_root(),
            codex_auth=auth,
            enable_claude=os.getenv("CODEX_TG_ENABLE_CLAUDE", "1").lower() not in {"0", "false", "off", "no"},
            initial_locale=os.getenv("CODEX_TG_BOT_LANGUAGE", "").strip(),
            initial_timezone=os.getenv("CODEX_TG_TIMEZONE", "").strip(),
            telegram_token=required("TELEGRAM_BOT_TOKEN"),
            allowed_user_id=user_id,
            allowed_chat_id=chat_id,
            model=os.getenv("CODEX_TG_MODEL", "").strip() or DEFAULT_CODEX_MODEL,
            reasoning_effort=reasoning_effort,
            plan_reasoning_effort=plan_reasoning_effort,
            release_base_url=os.getenv("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/"),
            release_public_key_path=Path(
                os.getenv("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip()
                or "/etc/codex-tg-release.pub"
            ),
            database_path=Path(os.getenv("CODEX_TG_DATABASE", "/opt/codex-tg/data/gateway.db")),
            upload_dir=Path(os.getenv("CODEX_TG_UPLOAD_DIR", "/opt/codex-tg/data/uploads")),
            log_dir=Path(os.getenv("CODEX_TG_LOG_DIR", "/opt/codex-tg/logs")),
            health_port=int(os.getenv("CODEX_TG_HEALTH_PORT", "17654")),
            version=version_from_release_file(os.getenv("CODEX_TG_VERSION", __version__)),
            max_upload_bytes=int(os.getenv("CODEX_TG_MAX_UPLOAD_BYTES", str(20 * 1024 * 1024))),
            upload_retention_days=max(1, int(os.getenv("CODEX_TG_UPLOAD_RETENTION_DAYS", "7"))),
            claude_model=os.getenv("CLAUDE_CODE_MODEL", "").strip() or DEFAULT_CLAUDE_MODEL,
            claude_effort=os.getenv("CLAUDE_CODE_EFFORT", "").strip() or DEFAULT_CLAUDE_EFFORT,
            claude_base_url=os.getenv("ANTHROPIC_BASE_URL", "").strip() or None,
            claude_api_key=(
                os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip()
                or os.getenv("ANTHROPIC_API_KEY", "").strip()
                or None
            ),
            environment_file=Path(os.getenv("CODEX_TG_ENV_FILE", "/etc/codex-tg.env")),
            codex_prompt_enabled=os.getenv("CODEX_TG_CODEX_PROMPT_ENABLED", "0").strip().lower() not in {"0", "false", "off", "no"},
            config_public_key_path=Path(
                os.getenv("CODEX_TG_CONFIG_PUBLIC_KEY", "").strip()
                or "/etc/codex-tg-config.pub"
            ),
        )
