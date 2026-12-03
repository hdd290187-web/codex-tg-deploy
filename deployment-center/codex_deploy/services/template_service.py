"""Authoritative configuration template validation and atomic Ed25519 snapshot cache."""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import tomlkit
from pydantic import BaseModel, Field, field_validator, model_validator

from ..config import Settings
from ..db import Database
from ..security import load_ed25519_private_key, verify_ed25519_signature

CONFIG_TEMPLATE_MAX_BYTES: Final[int] = 1024 * 1024
VALID_ENGINES: Final[tuple[str, str]] = ("codex", "claude")
SECRET_KEY_MARKERS: Final[tuple[str, ...]] = (
    "api_key",
    "bot_token",
    "password",
    "secret",
    "private_key",
    "auth_token",
    "access_token",
)
SECRET_VALUE_MARKERS: Final[tuple[str, ...]] = ("sk-", "-----begin ")


def _import_config_defaults() -> Any:
    try:
        from codex_tg import config_defaults
    except ModuleNotFoundError:
        for parent in Path(__file__).resolve().parents:
            candidate = parent / "gateway"
            if (candidate / "codex_tg" / "config_defaults.py").is_file():
                gateway_dir = str(candidate)
                if gateway_dir not in sys.path:
                    sys.path.insert(0, gateway_dir)
                break
        from codex_tg import config_defaults
    return config_defaults


def default_config_template(engine: str) -> str:
    """Render the single authoritative v3.0 default template for ``codex`` or ``claude``."""
    return str(_import_config_defaults().render_default_template(engine))


def _scan_for_secrets(node: object, errors: list[str]) -> None:
    if isinstance(node, dict):
        for key, child in node.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in SECRET_KEY_MARKERS):
                errors.append("模板不能包含 API Key、Token、密码或私钥字段")
            _scan_for_secrets(child, errors)
    elif isinstance(node, list):
        for child in node:
            _scan_for_secrets(child, errors)
    elif isinstance(node, str):
        lowered_value = node.lower()
        if any(marker in lowered_value for marker in SECRET_VALUE_MARKERS):
            errors.append("模板疑似包含凭据")


def validate_template_content(engine: str, content: str) -> list[str]:
    """Validate a raw Codex TOML or Claude JSON template against v3.0 rules."""
    if engine not in VALID_ENGINES:
        return ["engine must be codex or claude"]

    try:
        encoded = content.encode("utf-8")
    except UnicodeError:
        return ["配置必须是有效 UTF-8 文本"]
    if len(encoded) > CONFIG_TEMPLATE_MAX_BYTES:
        return ["配置模板不能超过 1 MiB"]

    normalized = content.lstrip("\ufeff")
    try:
        parsed_raw: Any = tomlkit.loads(normalized) if engine == "codex" else json.loads(normalized)
        parsed: object = parsed_raw.unwrap() if hasattr(parsed_raw, "unwrap") else parsed_raw
    except Exception as exc:
        return [f"配置格式无效：{type(exc).__name__}"]

    if not isinstance(parsed, dict):
        return ["配置根必须是对象"]

    defaults = _import_config_defaults()
    errors: list[str] = []
    if engine == "codex":
        raw_errors = defaults.validate_codex_config(parsed)
    else:
        raw_errors = defaults.validate_claude_settings(parsed)
    for err in raw_errors:
        errors.append(str(err))

    _scan_for_secrets(parsed, errors)
    return list(dict.fromkeys(errors))


class ConfigTemplateBody(BaseModel):
    """Pydantic request payload for creating a new signed config template revision."""

    engine: str
    content: str = Field(max_length=CONFIG_TEMPLATE_MAX_BYTES)
    note: str = Field(default="", max_length=240)

    @field_validator("engine")
    @classmethod
    def valid_engine(cls, value: str) -> str:
        if value not in VALID_ENGINES:
            raise ValueError("engine must be codex or claude")
        return value

    @model_validator(mode="after")
    def valid_content(self) -> ConfigTemplateBody:
        errors = validate_template_content(self.engine, self.content)
        if errors:
            raise ValueError("；".join(errors))
        return self


@dataclass(frozen=True, slots=True)
class SignedTemplateSnapshot:
    """Immutable, pre-signed snapshot of both engine templates served on GET."""

    version: str
    codex_version: int
    claude_version: int
    manifest_bytes: bytes
    manifest_sha256: str
    signature_bytes: bytes
    signature_b64: str
    envelope_bytes: bytes
    created_at: int


class TemplateService:
    """Manages versioned configuration templates and an atomic Ed25519 signature cache.

    Private key access occurs ONLY during startup initialization (when no matching
    snapshot exists in SQLite) and on explicit administrator write operations
    (``save_template`` / ``rollback_template``). Read endpoints call
    ``get_cached_snapshot()`` and NEVER touch ``config_signing_private_key_path``.
    """

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._lock = threading.RLock()
        self._snapshot: SignedTemplateSnapshot | None = None

    def _current_engine_items(self) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for engine in VALID_ENGINES:
            row = self.db.config_template(engine)
            if row is None:
                content = default_config_template(engine)
                row = {
                    "engine": engine,
                    "version": 0,
                    "content": content,
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "created_at": 0,
                    "schema_era": "v3.0",
                    "note": "v3.0 权威默认模板",
                }
            items[engine] = row
        return items

    @staticmethod
    def _build_manifest_bytes(items: dict[str, dict[str, Any]]) -> tuple[str, int, int, bytes, str]:
        codex_version = int(items["codex"]["version"])
        claude_version = int(items["claude"]["version"])
        combined_version = str(codex_version + claude_version)
        manifest_obj: dict[str, Any] = {
            "format": 1,
            "version": combined_version,
            "codex": {
                "version": codex_version,
                "content": str(items["codex"]["content"]),
                "sha256": str(items["codex"]["sha256"]),
            },
            "claude": {
                "version": claude_version,
                "content": str(items["claude"]["content"]),
                "sha256": str(items["claude"]["sha256"]),
            },
        }
        manifest_bytes = json.dumps(
            manifest_obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        return combined_version, codex_version, claude_version, manifest_bytes, manifest_sha256

    @staticmethod
    def _hydrate_snapshot(row: dict[str, Any]) -> SignedTemplateSnapshot:
        manifest_bytes = str(row["manifest_json"]).encode("utf-8")
        signature_b64 = str(row["signature_b64"])
        signature_bytes = base64.b64decode(signature_b64.encode("ascii"))
        envelope_bytes = str(row["envelope_json"]).encode("utf-8")
        return SignedTemplateSnapshot(
            version=str(row["version"]),
            codex_version=int(row["codex_version"]),
            claude_version=int(row["claude_version"]),
            manifest_bytes=manifest_bytes,
            manifest_sha256=str(row["manifest_sha256"]),
            signature_bytes=signature_bytes,
            signature_b64=signature_b64,
            envelope_bytes=envelope_bytes,
            created_at=int(row["created_at"]),
        )

    def _build_signed_snapshot_locked(self, items: dict[str, dict[str, Any]]) -> SignedTemplateSnapshot:
        version, codex_ver, claude_ver, manifest_bytes, manifest_sha256 = self._build_manifest_bytes(items)
        private_key = load_ed25519_private_key(self.settings.config_signing_private_key_path)
        signature_bytes = private_key.sign(manifest_bytes)

        if self.settings.config_public_key_path.exists() and not verify_ed25519_signature(
            self.settings.config_public_key_path, manifest_bytes, signature_bytes
        ):
            raise RuntimeError("config template signing key mismatch with configured public key")

        signature_b64 = base64.b64encode(signature_bytes).decode("ascii")
        manifest_b64 = base64.b64encode(manifest_bytes).decode("ascii")
        created_at = int(time.time())
        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
        envelope_obj: dict[str, Any] = {
            "algorithm": "ed25519",
            "format": 1,
            "manifest": manifest_obj,
            "manifest_b64": manifest_b64,
            "manifest_sha256": manifest_sha256,
            "signature_b64": signature_b64,
            "signed_at": created_at,
            "version": version,
        }
        envelope_bytes = json.dumps(
            envelope_obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return SignedTemplateSnapshot(
            version=version,
            codex_version=codex_ver,
            claude_version=claude_ver,
            manifest_bytes=manifest_bytes,
            manifest_sha256=manifest_sha256,
            signature_bytes=signature_bytes,
            signature_b64=signature_b64,
            envelope_bytes=envelope_bytes,
            created_at=created_at,
        )

    def _sign_and_persist_locked(self) -> SignedTemplateSnapshot:
        items = self._current_engine_items()
        snapshot = self._build_signed_snapshot_locked(items)
        self.db.save_template_snapshot(
            version=snapshot.version,
            codex_version=snapshot.codex_version,
            claude_version=snapshot.claude_version,
            manifest_json=snapshot.manifest_bytes.decode("utf-8"),
            manifest_sha256=snapshot.manifest_sha256,
            signature_b64=snapshot.signature_b64,
            envelope_json=snapshot.envelope_bytes.decode("utf-8"),
            created_at=snapshot.created_at,
        )
        self._snapshot = snapshot
        return snapshot

    def _commit_template_revision_locked(
        self,
        engine: str,
        content: str,
        *,
        note: str,
    ) -> tuple[int, str, SignedTemplateSnapshot]:
        """Sign first, then persist template + snapshot in a single SQLite transaction."""
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        items = self._current_engine_items()
        next_version = self.db.next_config_template_version(engine)
        items[engine] = {
            "engine": engine,
            "version": next_version,
            "content": content,
            "sha256": sha,
            "schema_era": "v3.0",
            "note": note,
        }
        # Sign and self-verify BEFORE touching SQLite so key failures leave DB untouched.
        snapshot = self._build_signed_snapshot_locked(items)
        committed_version = self.db.put_config_template_with_snapshot(
            engine=engine,
            expected_version=next_version,
            content=content,
            sha256=sha,
            schema_era="v3.0",
            note=note,
            snapshot_version=snapshot.version,
            codex_version=snapshot.codex_version,
            claude_version=snapshot.claude_version,
            manifest_json=snapshot.manifest_bytes.decode("utf-8"),
            manifest_sha256=snapshot.manifest_sha256,
            signature_b64=snapshot.signature_b64,
            envelope_json=snapshot.envelope_bytes.decode("utf-8"),
            created_at=snapshot.created_at,
        )
        self._snapshot = snapshot
        return committed_version, sha, snapshot

    def initialize_cache(self) -> SignedTemplateSnapshot:
        """Warm the in-memory signed snapshot cache during application startup."""
        with self._lock:
            items = self._current_engine_items()
            _, codex_ver, claude_ver, _, expected_sha = self._build_manifest_bytes(items)
            existing = self.db.latest_template_snapshot()
            if existing is not None:
                candidate = self._hydrate_snapshot(existing)
                matches = (
                    candidate.codex_version == codex_ver
                    and candidate.claude_version == claude_ver
                    and candidate.manifest_sha256 == expected_sha
                )
                sig_ok = (
                    verify_ed25519_signature(
                        self.settings.config_public_key_path,
                        candidate.manifest_bytes,
                        candidate.signature_bytes,
                    )
                    if self.settings.config_public_key_path.exists()
                    else True
                )
                if matches and sig_ok:
                    self._snapshot = candidate
                    return candidate
            return self._sign_and_persist_locked()

    def get_cached_snapshot(self) -> SignedTemplateSnapshot:
        """Return the cached signed snapshot without ever accessing the private key."""
        snap = self._snapshot
        if snap is not None:
            return snap
        with self._lock:
            if self._snapshot is not None:
                return self._snapshot
            existing = self.db.latest_template_snapshot()
            if existing is None:
                raise RuntimeError("config template signed snapshot cache is not initialized")
            self._snapshot = self._hydrate_snapshot(existing)
            return self._snapshot

    def save_template(self, engine: str, content: str, *, note: str = "") -> dict[str, Any]:
        """Validate, sign, and atomically persist a new template revision and snapshot."""
        with self._lock:
            errors = validate_template_content(engine, content)
            if errors:
                raise ValueError("；".join(errors))
            version, sha, snapshot = self._commit_template_revision_locked(
                engine,
                content,
                note=note.strip()[:240],
            )
            return {
                "engine": engine,
                "version": version,
                "sha256": sha,
                "manifest_version": snapshot.version,
            }

    def rollback_template(self, engine: str, version: int) -> dict[str, Any]:
        """Clone an existing compliant historical revision as a new version and re-sign."""
        with self._lock:
            if engine not in VALID_ENGINES:
                raise KeyError("引擎不存在")
            item = self.get_template(engine, version)
            if item is None:
                raise KeyError("模板版本不存在")
            content = str(item["content"])
            errors = validate_template_content(engine, content)
            if errors:
                raise ValueError(
                    f"v{version} 为旧版或不合规模板，仅支持对比查看，请按 v3.0 规则调整后保存：{'；'.join(errors)}"
                )
            new_version, sha, snapshot = self._commit_template_revision_locked(
                engine,
                content,
                note=f"回滚自 v{version}",
            )
            return {
                "engine": engine,
                "version": new_version,
                "rolled_back_from": version,
                "sha256": sha,
                "manifest_version": snapshot.version,
            }

    def list_templates(self) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {}
        for engine in VALID_ENGINES:
            rows = self.db.config_templates(engine)
            if not rows:
                content = default_config_template(engine)
                rows = [
                    {
                        "engine": engine,
                        "version": 0,
                        "content": content,
                        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                        "created_at": 0,
                        "schema_era": "v3.0",
                        "note": "v3.0 权威默认模板",
                    }
                ]
            result[engine] = rows
        return result

    def get_template(self, engine: str, version: int) -> dict[str, Any] | None:
        if engine not in VALID_ENGINES:
            return None
        item = self.db.config_template(engine, version)
        if item is None and version == 0:
            content = default_config_template(engine)
            return {
                "engine": engine,
                "version": 0,
                "content": content,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "created_at": 0,
                "schema_era": "v3.0",
                "note": "v3.0 权威默认模板",
            }
        return item

    def list_legacy_archive(self) -> dict[str, list[dict[str, Any]]]:
        return {engine: self.db.legacy_config_templates(engine) for engine in VALID_ENGINES}
