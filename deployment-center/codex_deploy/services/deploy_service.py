"""Deployment request validation and one-time claim lifecycle service."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Final, Literal

from cryptography.exceptions import InvalidTag
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..config import (
    CLAUDE_EFFORTS,
    MODEL_EFFORTS,
    PLAN_EFFORTS,
    Settings,
    import_config_defaults,
    resolve_endpoint,
    validated_base_url,
)
from ..db import Database
from ..i18n import t
from ..security import SecretBox, public_key_pem, random_token, redact, token_hash
from .template_service import TemplateService

_CONFIG_DEFAULTS = import_config_defaults()

LOG = logging.getLogger("codex_deploy.deploy")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_RELEASE_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){2}")
MODEL_RE: Final[re.Pattern[str]] = _CONFIG_DEFAULTS.MODEL_NAME_RE
CODEX_PROMPT_MAX_BYTES: Final[int] = 128 * 1024

STAGES: Final = frozenset({
    "CLAIMED", "SYSTEM", "DEPENDENCIES", "CODEX_BACKUP", "RELEASE", "COMPONENTS", "GATEWAY",
    "CODEX_CLI", "CLAUDE_CLI", "CODEX_PROMPT", "CONFIG", "SYSTEMD", "TELEGRAM", "CODEX", "CLAUDE",
    "SUCCESS", "FAILED",
})


def _stage_label(stage: str) -> str:
    return t(f"stage.{stage}") if stage in STAGES else stage


class DeployServiceError(RuntimeError):
    """Domain error mapped cleanly to HTTP status codes by route handlers."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class DeploymentRequest(BaseModel):
    """Validated deployment configuration payload for one-time VPS bootstrap."""

    model_config = ConfigDict(extra="forbid")
    execution_mode: Literal["workspace"] = "workspace"
    expected_bot_id: int | None = Field(default=None, strict=True, gt=0, lt=2**53)
    expected_user_id: int | None = Field(default=None, strict=True, gt=0, lt=2**53)
    codex_auth_mode: str | None = None
    claude_auth_mode: str | None = None
    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=4096, repr=False)
    model: str | None = Field(default=None, max_length=128)
    reasoning_effort: str | None = None
    plan_reasoning_effort: str | None = None
    codex_pre_instructions_enabled: bool = False
    codex_pre_instructions: str = Field(default="", max_length=CODEX_PROMPT_MAX_BYTES, repr=False)
    claude_base_url: str = Field(default="", max_length=512)
    claude_api_key: str = Field(default="", max_length=4096, repr=False)
    claude_model: str | None = Field(default=None, max_length=128)
    claude_effort: str | None = None

    @field_validator("base_url", "claude_base_url")
    @classmethod
    def valid_base_url(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            return ""
        return validated_base_url(stripped)

    @field_validator("api_key", "claude_api_key")
    @classmethod
    def clean_api_key(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.isascii() or any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("provider.invalid_key")
        return cleaned

    @field_validator("codex_pre_instructions")
    @classmethod
    def valid_codex_pre_instructions(cls, value: str) -> str:
        if any(ord(c) < 32 and c not in "\t\r\n" for c in value) or "\x7f" in value:
            raise ValueError("deploy.invalid_prompt")
        try:
            encoded = value.encode("utf-8")
        except UnicodeError:
            raise ValueError("deploy.invalid_prompt") from None
        if len(encoded) > CODEX_PROMPT_MAX_BYTES:
            raise ValueError("deploy.prompt_too_large")
        return value

    @field_validator("model", "claude_model")
    @classmethod
    def valid_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _CONFIG_DEFAULTS.is_valid_model_name(cleaned):
            raise ValueError("deploy.invalid_model")
        return cleaned

    @field_validator("reasoning_effort")
    @classmethod
    def valid_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned not in MODEL_EFFORTS:
            raise ValueError("deploy.invalid_effort")
        return cleaned

    @field_validator("plan_reasoning_effort")
    @classmethod
    def valid_plan_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned not in PLAN_EFFORTS:
            raise ValueError("deploy.invalid_effort")
        return cleaned

    @field_validator("claude_effort")
    @classmethod
    def valid_claude_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned not in CLAUDE_EFFORTS:
            raise ValueError("deploy.invalid_effort")
        return cleaned

    @model_validator(mode="after")
    def valid_credential_pairs(self) -> DeploymentRequest:
        # No selection in an older API request means leave the host binding alone.
        # Only an explicit "unconfigured" may deactivate a stored credential.
        codex, self.base_url = resolve_endpoint("codex", self.codex_auth_mode, self.base_url, self.api_key)
        claude, self.claude_base_url = resolve_endpoint(
            "claude", self.claude_auth_mode, self.claude_base_url, self.claude_api_key,
        )
        if self.codex_auth_mode is not None or codex != "unconfigured":
            self.codex_auth_mode = codex
        if self.claude_auth_mode is not None or claude != "unconfigured":
            self.claude_auth_mode = claude
        if self.api_key and self.api_key == self.claude_api_key and self.base_url != self.claude_base_url:
            raise ValueError("provider.claude_credentials")
        return self


class ClaimMetadata(BaseModel):
    hostname: str = Field(default="unknown", max_length=255)
    os_id: str = Field(default="unknown", max_length=64)
    os_version: str = Field(default="unknown", max_length=64)
    architecture: str = Field(default="unknown", max_length=64)


class ProgressUpdate(BaseModel):
    stage: str = Field(min_length=1, max_length=48, pattern=r"^[A-Z][A-Z0-9_]*$")
    detail: str = Field(default="", max_length=240)


class FinishUpdate(BaseModel):
    success: bool = Field(strict=True)
    error: str | None = Field(default=None, max_length=1000)


class DeploymentService:
    """Orchestrates one-time encrypted deployment creation, claim, and status tracking."""

    def __init__(
        self,
        db: Database,
        box: SecretBox,
        settings: Settings,
        template_service: TemplateService,
    ) -> None:
        self.db = db
        self.box = box
        self.settings = settings
        self.template_service = template_service

    def latest_gateway_version(self) -> str | None:
        latest_path = self.settings.release_dir / "latest.json"
        if not latest_path.is_file():
            return None
        try:
            data = json.loads(latest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        version = data.get("version") if isinstance(data, dict) else None
        return version if isinstance(version, str) and _RELEASE_VERSION.fullmatch(version) else None

    def display_gateway_version(self) -> str:
        latest_path = self.settings.release_dir / "latest.json"
        if not latest_path.is_file():
            return "未发布"
        version = self.latest_gateway_version()
        return version if version is not None else "清单错误"

    def create_deployment(self, session_id_hash: str, body: DeploymentRequest) -> dict[str, Any]:
        binding = self.db.binding(session_id_hash)
        if (not binding or binding["confirmation_expires_at"] is not None or not binding["user_id"]
                or binding["user_id"] <= 0 or binding["user_id"] != binding["chat_id"]
                or body.expected_bot_id not in (None, binding["bot_id"])
                or body.expected_user_id not in (None, binding["user_id"])):
            raise DeployServiceError(409, "telegram.binding_required")

        binding_secret = self.box.open(
            str(binding["token_encrypted"]),
            purpose=f"telegram:{session_id_hash}",
        )
        manifest_path = self.settings.release_dir / "latest.json"
        if not manifest_path.is_file():
            raise DeployServiceError(503, "deploy.release_missing")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DeployServiceError(503, "deploy.release_invalid") from exc

        gateway_version = manifest.get("version") if isinstance(manifest, dict) else None
        if not isinstance(gateway_version, str) or not _RELEASE_VERSION.fullmatch(gateway_version):
            raise DeployServiceError(503, "deploy.release_invalid")

        pending = self.template_service.review_required
        if (("codex" in pending and body.codex_auth_mode not in (None, "unconfigured"))
                or ("claude" in pending and body.claude_auth_mode not in (None, "unconfigured"))):
            raise DeployServiceError(409, "config.invalidGeneric")
        snapshot = self.template_service.get_cached_snapshot()
        templates = json.loads(snapshot.manifest_bytes.decode("utf-8"))

        deployment_id = uuid.uuid4().hex[:12]
        raw_token = random_token(32)
        now = int(time.time())
        payload: dict[str, Any] = {
            "execution_mode": "workspace",
            "base_url": body.base_url,
            "api_key": body.api_key,
            "model": body.model or "",
            "reasoning_effort": body.reasoning_effort or "",
            "plan_reasoning_effort": body.plan_reasoning_effort or body.reasoning_effort or "",
            "codex_pre_instructions_enabled": bool(
                body.codex_pre_instructions_enabled and body.codex_pre_instructions
            ),
            "codex_pre_instructions": body.codex_pre_instructions,
            "claude_base_url": body.claude_base_url,
            "claude_api_key": body.claude_api_key,
            "claude_model": body.claude_model or "",
            "claude_effort": body.claude_effort or "",
            "telegram_bot_token": str(binding_secret["bot_token"]),
            "allowed_user_id": int(binding["user_id"]),
            "allowed_chat_id": int(binding["chat_id"]),
            "telegram_offset": int(binding["update_offset"]),
            "gateway_version": gateway_version,
            "codex_config_template": str(templates["codex"]["content"]),
            "codex_config_template_version": int(templates["codex"]["version"]),
            "claude_config_template": str(templates["claude"]["content"]),
            "claude_config_template_version": int(templates["claude"]["version"]),
        }

        if body.codex_auth_mode is not None:
            payload["codex_auth_mode"] = body.codex_auth_mode
        if body.claude_auth_mode is not None:
            payload["claude_auth_mode"] = body.claude_auth_mode

        script_hash = hashlib.sha256(self._render_installer_body(raw_token).encode()).hexdigest()
        if not self.db.create_deployment(
            {
                "id": deployment_id,
                "token_hash": token_hash(raw_token, self.settings.token_pepper),
                "secret_encrypted": self.box.seal(payload, purpose=f"deployment:{deployment_id}"),
                "gateway_version": gateway_version,
                "created_at": now,
                "expires_at": now + self.settings.deployment_seconds,
            },
            session_id_hash, str(binding["token_encrypted"]),
        ):
            raise DeployServiceError(409, "telegram.binding_required")
        # URL is a shell-local assignment, not a curl argv value. Pin the inspected script bytes
        # and stop on redirects or incomplete downloads. No remote bytes are piped into a shell.
        command = (
            f"(umask 077; url={self.settings.public_base_url}/i/{raw_token} "
            '&& file=$(mktemp) && trap \'rm -f -- "$file"\' EXIT '
            '&& printf \'url = "%s"\\n\' "$url" | curl -fsSL --max-redirs 0 --config - -o "$file" '
            f'&& printf \'%s  %s\\n\' {script_hash} "$file" | sha256sum -c - && bash "$file")'
        )
        return {
            "id": deployment_id,
            "command": command,
            "installer_sha256": script_hash,
            "expires_at": now + self.settings.deployment_seconds,
            "version": gateway_version,
        }

    def render_installer(self, raw_token: str) -> str:
        if not _TOKEN.fullmatch(raw_token):
            raise DeployServiceError(404, "install.not_found")
        row = self.db.deployment_by_token(token_hash(raw_token, self.settings.token_pepper))
        if not row or row["status"] != "WAITING" or int(row["expires_at"]) <= int(time.time()):
            raise DeployServiceError(410, "install.token_invalid")
        return self._render_installer_body(raw_token)

    def _render_installer_body(self, raw_token: str) -> str:
        try:
            template = self.settings.installer_template.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise DeployServiceError(503, "install.template_missing") from None
        if not all(field in template for field in ("__CLAIM_TOKEN__", "__PUBLIC_BASE_URL__", "__RELEASE_PUBLIC_KEY_B64__")):
            raise DeployServiceError(503, "install.template_invalid")
        try:
            public_key_encoded = base64.b64encode(
                public_key_pem(self.settings.signing_public_key_path).encode("ascii")
            ).decode("ascii")
        except (OSError, ValueError):
            raise DeployServiceError(503, "install.key_invalid") from None
        return (
            template.replace("__PUBLIC_BASE_URL__", self.settings.public_base_url)
            .replace("__CLAIM_TOKEN__", raw_token)
            .replace("__RELEASE_PUBLIC_KEY_B64__", public_key_encoded)
        )

    def render_migrate_script(self) -> str:
        """Render the public v2.x-to-v3.x in-place migration script with public placeholders only."""
        template_path = self.settings.resolved_migrate_template
        if not template_path.is_file():
            raise DeployServiceError(503, "install.template_missing")
        try:
            template = template_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DeployServiceError(503, "install.template_missing") from exc

        try:
            config_pub_pem = public_key_pem(self.settings.config_public_key_path)
        except (OSError, ValueError) as exc:
            raise DeployServiceError(503, "install.key_invalid") from exc

        config_pub_b64 = base64.b64encode(config_pub_pem.encode("ascii")).decode("ascii")
        rendered = template.replace(
            "__PUBLIC_BASE_URL__", self.settings.public_base_url
        ).replace(
            "__CONFIG_PUBLIC_KEY_B64__", config_pub_b64
        )
        if "__PUBLIC_BASE_URL__" in rendered or "__CONFIG_PUBLIC_KEY_B64__" in rendered:
            raise DeployServiceError(503, "install.template_invalid")
        return rendered

    def claim_deployment(self, raw_token: str, claim_meta: ClaimMetadata) -> dict[str, Any]:
        if not _TOKEN.fullmatch(raw_token):
            raise DeployServiceError(410, "install.token_invalid")
        install_token = random_token(32)
        install_hash = token_hash(install_token, self.settings.token_pepper)
        row = self.db.claim(
            token_hash(raw_token, self.settings.token_pepper),
            install_hash,
            int(time.time()) + self.settings.install_session_seconds,
        )
        if not row:
            raise DeployServiceError(410, "install.token_invalid")
        deployment_id = str(row["id"])
        try:
            payload = self.box.open(
                str(row["secret_encrypted"]),
                purpose=f"deployment:{deployment_id}",
            )
        except (ValueError, InvalidTag, UnicodeError):
            self.db.record_install_event(deployment_id, install_hash, "FAILED", "install.payload_invalid", finished=True)
            raise DeployServiceError(410, "install.payload_invalid") from None
        # Machine metadata is supplied by an unauthenticated client and can contain credentials.
        LOG.info("deployment claimed id=%s", deployment_id)
        return {
            "deployment_id": deployment_id,
            "installation_token": install_token,
            "release_base_url": f"{self.settings.public_base_url}/releases",
            "release_manifest_url": (
                f"{self.settings.public_base_url}/releases/codex-tg-{payload['gateway_version']}.json"
            ),
            "components_manifest_url": f"{self.settings.public_base_url}/releases/components.json",
            **payload,
        }

    def record_progress(self, deployment_id: str, install_hash: str, stage: str, detail: str = "") -> None:
        if stage in {"SUCCESS", "FAILED", "CLAIMED"}:
            # Existing installers announce transitions via progress as well as claim/finish.
            # Only the authenticated transition itself is authoritative.
            return
        if not self.db.record_install_event(deployment_id, install_hash, stage, redact(detail)):
            raise DeployServiceError(401, "install.expired")

    def finish_deployment(
        self, deployment_id: str, install_hash: str, success: bool, error: str | None = None,
    ) -> None:
        safe_error = redact(error)[:500] if error and not success else ""
        if not self.db.record_install_event(
            deployment_id, install_hash, "SUCCESS" if success else "FAILED", safe_error, finished=True,
        ):
            raise DeployServiceError(401, "install.expired")
        LOG.info("deployment finished id=%s success=%s", deployment_id, success)

    def get_deployment_status(self, deployment_id: str) -> dict[str, Any]:
        row = self.db.deployment(deployment_id)
        if not row:
            raise DeployServiceError(404, "deploy.not_found")
        raw_progress = row["progress_json"]
        progress_items: list[dict[str, Any]] = []
        if isinstance(raw_progress, str) and raw_progress.strip():
            try:
                decoded = json.loads(raw_progress)
            except ValueError:
                decoded = []
            if isinstance(decoded, list):
                for entry in decoded:
                    if not isinstance(entry, dict):
                        continue
                    stage = redact(str(entry.get("stage", "UNKNOWN")))
                    item: dict[str, Any] = {
                        "stage": stage,
                        "label": _stage_label(stage),
                        "detail": redact(str(entry.get("detail", ""))),
                        "at": int(entry.get("at", 0) or 0),
                    }
                    if stage not in STAGES:
                        item["legacy"] = True
                    progress_items.append(item)
        return {
            "id": str(row["id"]),
            "status": str(row["status"]),
            "version": str(row["gateway_version"]),
            "expires_at": int(row["expires_at"]),
            "progress": progress_items,
            "error": redact(str(row["error_summary"])) if row["error_summary"] else None,
        }

    def list_recent_deployments(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.db.recent(limit=limit)
        for row in rows:
            stage = redact(str(row.get("last_stage") or ""))
            row["last_stage"] = stage
            if row.get("error_summary"):
                row["error_summary"] = redact(str(row["error_summary"]))
            if stage:
                row["last_stage_label"] = _stage_label(stage)
                row["legacy"] = stage not in STAGES
            else:
                row["last_stage_label"] = ""
                row["legacy"] = False
        return rows
