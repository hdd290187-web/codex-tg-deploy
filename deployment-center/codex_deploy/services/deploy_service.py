"""Deployment request validation and one-time claim lifecycle service."""
from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import time
import uuid
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field, field_validator, model_validator

from ..config import (
    CLAUDE_EFFORTS,
    MODEL_EFFORTS,
    PLAN_EFFORTS,
    Settings,
    import_config_defaults,
)
from ..db import Database
from ..security import SecretBox, public_key_pem, random_token, redact, token_hash
from .template_service import TemplateService

_CONFIG_DEFAULTS = import_config_defaults()

LOG = logging.getLogger("codex_deploy.deploy")
BOT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{20,}$")
MODEL_RE: Final[re.Pattern[str]] = _CONFIG_DEFAULTS.MODEL_NAME_RE
CODEX_PROMPT_MAX_BYTES: Final[int] = 128 * 1024

STAGE_LABELS: Final[dict[str, str]] = {
    "CLAIMED": "已领取配置",
    "SYSTEM": "系统检测",
    "DEPENDENCIES": "系统依赖",
    "CODEX_BACKUP": "备份现有配置",
    "RELEASE": "验证 Gateway Release",
    "COMPONENTS": "验证组件清单",
    "GATEWAY": "安装 Gateway",
    "CODEX_CLI": "安装 Codex CLI",
    "CLAUDE_CLI": "安装 Claude Code CLI",
    "CODEX_PROMPT": "Codex 前置指令",
    "CONFIG": "写入配置",
    "SYSTEMD": "启动 systemd",
    "TELEGRAM": "Telegram 检查",
    "CODEX": "Codex 自检",
    "CLAUDE": "Claude 自检",
    "SUCCESS": "部署完成",
    "FAILED": "部署失败",
}


class DeployServiceError(RuntimeError):
    """Domain error mapped cleanly to HTTP status codes by route handlers."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class DeploymentRequest(BaseModel):
    """Validated deployment configuration payload for one-time VPS bootstrap."""

    base_url: str = Field(default="", max_length=512)
    api_key: str = Field(default="", max_length=4096)
    model: str | None = Field(default=None, max_length=128)
    reasoning_effort: str | None = None
    plan_reasoning_effort: str | None = None
    codex_pre_instructions_enabled: bool = False
    codex_pre_instructions: str = Field(default="", max_length=CODEX_PROMPT_MAX_BYTES)
    claude_base_url: str = Field(default="", max_length=512)
    claude_api_key: str = Field(default="", max_length=4096)
    claude_model: str | None = Field(default=None, max_length=128)
    claude_effort: str | None = None

    @field_validator("base_url", "claude_base_url")
    @classmethod
    def valid_base_url(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            return ""
        if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in stripped):
            raise ValueError("Base URL 不能包含空白或控制字符")
        parsed = urlsplit(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Base URL 必须是完整的 HTTP(S) 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Base URL 不能包含凭据、查询参数或片段")
        if parsed.scheme == "http" and parsed.hostname != "localhost":
            hostname = parsed.hostname or ""
            try:
                addr = ipaddress.ip_address(hostname)
            except ValueError:
                raise ValueError("公网 Base URL 必须使用 HTTPS") from None
            if not (addr.is_loopback or addr.is_private):
                raise ValueError("公网 Base URL 必须使用 HTTPS")
        path = parsed.path.rstrip("/")
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    @field_validator("api_key", "claude_api_key")
    @classmethod
    def clean_api_key(cls, value: str) -> str:
        cleaned = value.strip()
        if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in cleaned):
            raise ValueError("API Key 格式无效")
        return cleaned

    @field_validator("codex_pre_instructions")
    @classmethod
    def valid_codex_pre_instructions(cls, value: str) -> str:
        if any(ord(c) < 32 and c not in "\t\r\n" for c in value) or "\x7f" in value:
            raise ValueError("Codex 前置 Instructions 包含非文本控制字符")
        try:
            encoded = value.encode("utf-8")
        except UnicodeError:
            raise ValueError("Codex 前置 Instructions 必须是有效 UTF-8 文本") from None
        if len(encoded) > CODEX_PROMPT_MAX_BYTES:
            raise ValueError("Codex 前置 Instructions 不能超过 128 KiB")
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
            raise ValueError("模型名称格式无效")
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
            raise ValueError("不支持的推理强度")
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
            raise ValueError("不支持的 Plan Mode 推理强度")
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
            raise ValueError(f"Claude effort 可选 {'/'.join(CLAUDE_EFFORTS)}")
        return cleaned

    @model_validator(mode="after")
    def valid_credential_pairs(self) -> DeploymentRequest:
        if self.base_url and not self.api_key:
            raise ValueError("填写 Codex Base URL 时必须同时填写 Codex API Key")
        if self.api_key and not self.base_url:
            raise ValueError("填写 Codex API Key 时必须同时填写 Codex Base URL")
        if self.claude_base_url and not self.claude_api_key:
            raise ValueError("填写 Claude Base URL 时必须同时填写 Claude API Key")
        if self.claude_api_key and not self.claude_base_url:
            raise ValueError("填写 Claude API Key 时必须同时填写 Claude Base URL")
        return self


class ClaimMetadata(BaseModel):
    hostname: str = Field(default="unknown", max_length=255)
    os_id: str = Field(default="unknown", max_length=64)
    os_version: str = Field(default="unknown", max_length=64)
    architecture: str = Field(default="unknown", max_length=64)


class ProgressUpdate(BaseModel):
    stage: str = Field(min_length=1, max_length=48)
    detail: str = Field(default="", max_length=240)


class FinishUpdate(BaseModel):
    success: bool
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
        return str(version) if isinstance(version, str) and version else None

    def display_gateway_version(self) -> str:
        latest_path = self.settings.release_dir / "latest.json"
        if not latest_path.is_file():
            return "未发布"
        version = self.latest_gateway_version()
        return version if version is not None else "清单错误"

    def create_deployment(self, session_id_hash: str, body: DeploymentRequest) -> dict[str, Any]:
        binding = self.db.binding(session_id_hash)
        if not binding or binding["user_id"] is None or binding["chat_id"] is None:
            raise DeployServiceError(409, "请先完成 Telegram Bot 验证和 /start 绑定")

        binding_secret = self.box.open(
            str(binding["token_encrypted"]),
            purpose=f"telegram:{session_id_hash}",
        )
        manifest_path = self.settings.release_dir / "latest.json"
        if not manifest_path.is_file():
            raise DeployServiceError(503, "Gateway Release 尚未发布")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DeployServiceError(503, "Gateway Release 清单损坏") from exc

        gateway_version = str(manifest.get("version", "")).strip()
        if not gateway_version:
            raise DeployServiceError(503, "Gateway Release 清单缺少版本号")

        snapshot = self.template_service.get_cached_snapshot()
        templates = json.loads(snapshot.manifest_bytes.decode("utf-8"))

        deployment_id = uuid.uuid4().hex[:12]
        raw_token = random_token(32)
        now = int(time.time())
        payload: dict[str, Any] = {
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
            "gateway_version": gateway_version,
            "codex_config_template": str(templates["codex"]["content"]),
            "codex_config_template_version": int(templates["codex"]["version"]),
            "claude_config_template": str(templates["claude"]["content"]),
            "claude_config_template_version": int(templates["claude"]["version"]),
        }

        self.db.create_deployment(
            {
                "id": deployment_id,
                "token_hash": token_hash(raw_token, self.settings.token_pepper),
                "secret_encrypted": self.box.seal(payload, purpose=f"deployment:{deployment_id}"),
                "gateway_version": gateway_version,
                "created_at": now,
                "expires_at": now + self.settings.deployment_seconds,
            }
        )
        command = f"curl -fsSL {self.settings.public_base_url}/i/{raw_token} | bash"
        return {
            "id": deployment_id,
            "command": command,
            "expires_at": now + self.settings.deployment_seconds,
            "version": gateway_version,
        }

    def render_installer(self, raw_token: str) -> str:
        if len(raw_token) < 40:
            raise DeployServiceError(404, "not found")
        row = self.db.deployment_by_token(token_hash(raw_token, self.settings.token_pepper))
        if not row or row["status"] != "WAITING" or int(row["expires_at"]) < int(time.time()):
            raise DeployServiceError(410, "deployment token expired or used")
        template = self.settings.installer_template.read_text(encoding="utf-8")
        public_key_encoded = base64.b64encode(
            public_key_pem(self.settings.signing_public_key_path).encode("ascii")
        ).decode("ascii")
        return (
            template.replace("__PUBLIC_BASE_URL__", self.settings.public_base_url)
            .replace("__CLAIM_TOKEN__", raw_token)
            .replace("__RELEASE_PUBLIC_KEY_B64__", public_key_encoded)
        )

    def render_migrate_script(self) -> str:
        """Render the public v2.x-to-v3.x in-place migration script with public placeholders only."""
        template_path = self.settings.resolved_migrate_template
        if not template_path.is_file():
            raise DeployServiceError(503, "迁移脚本模板缺失")
        try:
            template = template_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise DeployServiceError(503, "迁移脚本模板缺失") from exc

        try:
            config_pub_pem = public_key_pem(self.settings.config_public_key_path)
        except (OSError, ValueError) as exc:
            raise DeployServiceError(503, "配置模板公钥缺失或无效") from exc

        config_pub_b64 = base64.b64encode(config_pub_pem.encode("ascii")).decode("ascii")
        rendered = template.replace(
            "__PUBLIC_BASE_URL__", self.settings.public_base_url
        ).replace(
            "__CONFIG_PUBLIC_KEY_B64__", config_pub_b64
        )
        if "__PUBLIC_BASE_URL__" in rendered or "__CONFIG_PUBLIC_KEY_B64__" in rendered:
            raise DeployServiceError(503, "迁移脚本模板占位符渲染失败")
        return rendered

    def claim_deployment(self, raw_token: str, claim_meta: ClaimMetadata) -> dict[str, Any]:
        install_token = random_token(32)
        install_hash = token_hash(install_token, self.settings.token_pepper)
        row = self.db.claim(
            token_hash(raw_token, self.settings.token_pepper),
            install_hash,
            int(time.time()) + self.settings.install_session_seconds,
        )
        if not row:
            raise DeployServiceError(410, "deployment token expired or already used")
        deployment_id = str(row["id"])
        try:
            payload = self.box.open(
                str(row["secret_encrypted"]),
                purpose=f"deployment:{deployment_id}",
            )
        finally:
            self.db.destroy_claimed_secret(deployment_id)
        LOG.info(
            "deployment claimed id=%s host=%s os=%s/%s arch=%s",
            deployment_id,
            claim_meta.hostname,
            claim_meta.os_id,
            claim_meta.os_version,
            claim_meta.architecture,
        )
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

    def record_progress(self, deployment_id: str, stage: str, detail: str = "") -> None:
        self.db.add_progress(deployment_id, stage, redact(detail))

    def finish_deployment(self, deployment_id: str, success: bool, error: str | None = None) -> None:
        safe_error = redact(error)[:500] if error else None
        self.db.add_progress(
            deployment_id,
            "SUCCESS" if success else "FAILED",
            safe_error or "",
        )
        self.db.finish(deployment_id, success, safe_error)
        LOG.info("deployment finished id=%s success=%s", deployment_id, success)

    def get_deployment_status(self, deployment_id: str) -> dict[str, Any]:
        row = self.db.deployment(deployment_id)
        if not row:
            raise DeployServiceError(404, "部署任务不存在")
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
                    stage = str(entry.get("stage", "UNKNOWN"))
                    item: dict[str, Any] = {
                        "stage": stage,
                        "label": STAGE_LABELS.get(stage, stage),
                        "detail": str(entry.get("detail", "")),
                        "at": int(entry.get("at", 0) or 0),
                    }
                    if stage not in STAGE_LABELS:
                        item["legacy"] = True
                    progress_items.append(item)
        return {
            "id": str(row["id"]),
            "status": str(row["status"]),
            "version": str(row["gateway_version"]),
            "expires_at": int(row["expires_at"]),
            "progress": progress_items,
            "error": str(row["error_summary"]) if row["error_summary"] else None,
        }

    def list_recent_deployments(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.db.recent(limit=limit)
        for row in rows:
            stage = str(row.get("last_stage") or "")
            if stage:
                row["last_stage_label"] = STAGE_LABELS.get(stage, stage)
                row["legacy"] = stage not in STAGE_LABELS
            else:
                row["last_stage_label"] = ""
                row["legacy"] = False
        return rows
