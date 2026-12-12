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
    "bearer_token",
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
    """Render the current default template for ``codex`` or ``claude``."""
    return str(_import_config_defaults().render_default_template(engine))


def _scan_for_secrets(node: object, errors: list[str], *, path: tuple[str, ...] = ()) -> None:
    if isinstance(node, dict):
        for key, child in node.items():
            lowered = str(key).strip().lower()
            if path == ("features",) and key == "api_key_model_discovery" and isinstance(child, bool):
                continue
            if (
                lowered in {"authorization", "proxy-authorization", "x-api-key"}
                or any(marker in lowered for marker in SECRET_KEY_MARKERS)
            ):
                errors.append("模板不能包含 API Key、Token、密码或私钥字段")
            _scan_for_secrets(child, errors, path=(*path, str(key)))
    elif isinstance(node, list):
        for child in node:
            _scan_for_secrets(child, errors, path=(*path, "[]"))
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
                    "schema_era": "v3.1",
                    "note": "当前默认模板",
                }
            items[engine] = row
        return items

    @staticmethod
    def _build_manifest_bytes(
        items: dict[str, dict[str, Any]],
        manifest_version: int,
    ) -> tuple[str, int, int, bytes, str]:
        codex_version = int(items["codex"]["version"])
        claude_version = int(items["claude"]["version"])
        version_str = str(manifest_version)
        manifest_obj: dict[str, Any] = {
            "format": 1,
            "version": version_str,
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
        return version_str, codex_version, claude_version, manifest_bytes, manifest_sha256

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

    def _build_signed_snapshot_locked(
        self,
        items: dict[str, dict[str, Any]],
        manifest_version: int,
    ) -> SignedTemplateSnapshot:
        version, codex_ver, claude_ver, manifest_bytes, manifest_sha256 = self._build_manifest_bytes(
            items, manifest_version
        )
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

    def _sign_and_persist_locked(self, manifest_version: int) -> SignedTemplateSnapshot:
        items = self._current_engine_items()
        snapshot = self._build_signed_snapshot_locked(items, manifest_version)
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
        """Sign first, then persist template + snapshot + manifest counter in one SQLite transaction."""
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        items = self._current_engine_items()
        next_version = self.db.next_config_template_version(engine)
        next_manifest_version = self.db.get_manifest_version() + 1
        items[engine] = {
            "engine": engine,
            "version": next_version,
            "content": content,
            "sha256": sha,
            "schema_era": "v3.1",
            "note": note,
        }
        # Sign and self-verify BEFORE touching SQLite so key failures leave DB untouched.
        snapshot = self._build_signed_snapshot_locked(items, next_manifest_version)
        committed_version = self.db.put_config_template_with_snapshot(
            engine=engine,
            expected_version=next_version,
            expected_manifest_version=next_manifest_version,
            content=content,
            sha256=sha,
            schema_era="v3.1",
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
            codex_ver = int(items["codex"]["version"])
            claude_ver = int(items["claude"]["version"])
            codex_sha = str(items["codex"]["sha256"])
            claude_sha = str(items["claude"]["sha256"])
            meta_ver = self.db.get_manifest_version()

            existing = self.db.latest_template_snapshot()
            existing_ver_int: int | None = None
            if existing is not None:
                candidate = self._hydrate_snapshot(existing)
                try:
                    existing_ver_int = int(candidate.version)
                except ValueError:
                    existing_ver_int = None

                manifest_shas_match = False
                try:
                    parsed_manifest = json.loads(candidate.manifest_bytes.decode("utf-8"))
                    if isinstance(parsed_manifest, dict):
                        c_codex = parsed_manifest.get("codex")
                        c_claude = parsed_manifest.get("claude")
                        manifest_shas_match = (
                            isinstance(c_codex, dict)
                            and isinstance(c_claude, dict)
                            and str(c_codex.get("sha256") or "") == codex_sha
                            and str(c_claude.get("sha256") or "") == claude_sha
                        )
                except (UnicodeDecodeError, ValueError):
                    manifest_shas_match = False

                matches = (
                    candidate.codex_version == codex_ver
                    and candidate.claude_version == claude_ver
                    and manifest_shas_match
                    and existing_ver_int is not None
                    and existing_ver_int >= meta_ver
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
                    if existing_ver_int is not None and existing_ver_int > meta_ver:
                        self.db.set_manifest_version(existing_ver_int)
                    self._snapshot = candidate
                    return candidate

            target_ver = meta_ver
            if existing_ver_int is not None and target_ver <= existing_ver_int:
                target_ver = existing_ver_int + 1
            return self._sign_and_persist_locked(target_ver)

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
                    f"v{version} 为旧版或不合规模板，仅支持对比查看，请按当前规则调整后保存：{'；'.join(errors)}"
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

    def get_effective_defaults(self) -> dict[str, Any]:
        """Extract effective model/effort defaults from the cached signed snapshot (no private key)."""
        snapshot = self.get_cached_snapshot()
        defaults = _import_config_defaults()
        codex_content = ""
        claude_content = ""
        try:
            manifest = json.loads(snapshot.manifest_bytes.decode("utf-8"))
            if isinstance(manifest, dict):
                codex_entry = manifest.get("codex")
                claude_entry = manifest.get("claude")
                if isinstance(codex_entry, dict):
                    codex_content = str(codex_entry.get("content") or "")
                if isinstance(claude_entry, dict):
                    claude_content = str(claude_entry.get("content") or "")
        except (UnicodeDecodeError, ValueError):
            pass

        codex_extracted = defaults.extract_codex_template_defaults(codex_content)
        claude_extracted = defaults.extract_claude_template_defaults(claude_content)
        return {
            "manifest_version": snapshot.version,
            "codex": {
                "model": str(codex_extracted["model"]),
                "reasoning_effort": str(codex_extracted["reasoning_effort"]),
                "plan_reasoning_effort": str(codex_extracted["plan_reasoning_effort"]),
                "verbosity": str(codex_extracted["verbosity"]),
                "template_version": snapshot.codex_version,
                "presets": [str(x) for x in defaults.CODEX_MODEL_PRESETS],
                "efforts": [str(x) for x in defaults.CODEX_REASONING_EFFORTS],
                "baseline_version": str(defaults.CODEX_BASELINE_VERSION),
            },
            "claude": {
                "model": str(claude_extracted["model"]),
                "effort": str(claude_extracted["effort"]),
                "template_version": snapshot.claude_version,
                "presets": [str(x) for x in defaults.CLAUDE_MODEL_PRESETS],
                "efforts": [str(x) for x in defaults.CLAUDE_EFFORT_LEVELS],
                "baseline_version": str(defaults.CLAUDE_BASELINE_VERSION),
            },
            "managed_fields": {
                "codex": [dict(item) for item in defaults.MANAGED_TEMPLATE_FIELDS["codex"]],
                "claude": [dict(item) for item in defaults.MANAGED_TEMPLATE_FIELDS["claude"]],
            },
        }

    def get_official_default(self, engine: str) -> dict[str, Any]:
        """Return the current default template metadata for ``engine``."""
        if engine not in VALID_ENGINES:
            raise KeyError("引擎不存在")
        defaults = _import_config_defaults()
        content = str(defaults.render_default_template(engine))
        baseline = (
            str(defaults.CODEX_BASELINE_VERSION)
            if engine == "codex"
            else str(defaults.CLAUDE_BASELINE_VERSION)
        )
        return {
            "engine": engine,
            "content": content,
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "baseline_version": baseline,
            "schema_era": "v3.1",
            "note": "当前默认模板",
        }

    def get_legacy_template(self, engine: str, archive_id: int) -> dict[str, Any] | None:
        if engine not in VALID_ENGINES:
            return None
        return self.db.legacy_config_template(engine, archive_id)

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
                        "schema_era": "v3.1",
                        "note": "当前默认模板",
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
                "schema_era": "v3.1",
                "note": "当前默认模板",
            }
        return item

    def list_legacy_archive(self) -> dict[str, list[dict[str, Any]]]:
        return {engine: self.db.legacy_config_templates(engine) for engine in VALID_ENGINES}
