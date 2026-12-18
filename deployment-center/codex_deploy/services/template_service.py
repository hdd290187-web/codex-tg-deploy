"""Authoritative configuration template validation and atomic Ed25519 snapshot cache."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import tomlkit
from pydantic import BaseModel, Field, field_validator

from ..config import Settings, official_endpoint, validated_base_url
from ..db import Database
from ..i18n import t
from ..security import load_ed25519_private_key, redact, verify_ed25519_signature

CONFIG_TEMPLATE_MAX_BYTES: Final[int] = 1024 * 1024
VALID_ENGINES: Final[tuple[str, str]] = ("codex", "claude")
_SENSITIVE_KEYS = re.compile(
    r"(?:apikey|accesskey|privatekey|password|passwd|credentials?|secret|token$|cookie|authorization$)",
    re.IGNORECASE,
)
_SENSITIVE_TEXT = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]+|-----BEGIN [^-]*PRIVATE KEY|\bBearer\s+\S+|(?<![0-9])[0-9]{6,15}:[A-Za-z0-9_-]{20,}"
    r"|https?://[^/\s]+@|(?:password|api[-_]?key|token|secret)\s*[:=]\s*\S+)", re.IGNORECASE,
)
# Public signed templates must stay declarative. New CLI options require an explicit safety review.
_CODEX_KEYS = frozenset({
    "model_provider", "model", "review_model", "model_reasoning_effort", "plan_mode_reasoning_effort",
    "model_reasoning_summary", "model_verbosity", "model_context_window", "model_auto_compact_token_limit",
    "approval_policy", "sandbox_mode", "web_search", "features", "agents", "model_providers",
    "hide_agent_reasoning", "show_raw_agent_reasoning", "personality", "mcp_servers",
})
_PROVIDER_KEYS = frozenset({
    "name", "base_url", "env_key", "wire_api", "requires_openai_auth", "supports_websockets",
    "websocket_connect_timeout_ms", "request_max_retries", "stream_max_retries", "stream_idle_timeout_ms",
    "http_headers", "model_catalog_url",
})
_CLAUDE_KEYS = frozenset({
    "model", "language", "effortLevel", "autoCompactEnabled", "autoMemoryEnabled", "fileCheckpointingEnabled",
    "showThinkingSummaries", "permissions", "modelSettings", "mcpServers",
})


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


def _contains_secret(node: object, path: tuple[str, ...] = ()) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if path == ("features",) and key == "api_key_model_discovery" and isinstance(value, bool):
                continue
            if path[-1:] == ("http_headers",) and key == "x-openai-actor-authorization" and value == "true":
                continue
            name = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if _SENSITIVE_KEYS.search(name) or _contains_secret(value, (*path, str(key))):
                return True
    if isinstance(node, list):
        return any(_contains_secret(value, (*path, "[]")) for value in node)
    return isinstance(node, str) and bool(_SENSITIVE_TEXT.search(node))


def _history_for_web(row: dict[str, Any]) -> dict[str, Any]:
    """Do not export credentials from old revisions written before the public-template policy."""
    item = dict(row)
    content = str(item.get("content") or "")
    if "note" in item:
        item["note"] = redact(str(item["note"]))
    if content:
        issues = template_issues(str(item["engine"]), content)
        if any(issue["code"] in {"config.invalidSecret", "config.invalidSyntax", "config.invalidSize"} for issue in issues):
            item["content"] = ""
            item["redacted"] = True
    return item


def _unique_mapping(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys")
    return result


def _unsafe_field(engine: str, doc: dict[str, Any]) -> str | None:
    if engine == "claude":
        if doc.keys() - _CLAUDE_KEYS or doc.get("mcpServers"):
            return "settings.json"
        permissions = doc.get("permissions", {})
        if (not isinstance(permissions, dict) or permissions.keys() - {"defaultMode", "deny"}
                or permissions.get("defaultMode", "dontAsk") != "dontAsk"):
            return "permissions"
        settings = doc.get("modelSettings", {})
        if not isinstance(settings, dict) or any(
            not isinstance(values, dict) or values.keys() - {"effortLevel"} for values in settings.values()
        ):
            return "modelSettings"
        return None
    if doc.keys() - _CODEX_KEYS or doc.get("mcp_servers"):
        return "config.toml"
    if doc.get("sandbox_mode", "workspace-write") not in ("workspace-write", "read-only"):
        return "sandbox_mode"
    if doc.get("approval_policy", "never") != "never":
        return "approval_policy"
    defaults = _import_config_defaults()
    features = doc.get("features", {})
    if not isinstance(features, dict) or any(
        name not in defaults.CODEX_STABLE_FEATURES and value is not False for name, value in features.items()
    ):
        return "features"
    agents = doc.get("agents", {})
    if not isinstance(agents, dict) or agents.keys() - defaults.CODEX_AGENTS_SCALAR_KEYS:
        return "agents"
    providers = doc.get("model_providers")
    if not isinstance(providers, dict) or len(providers) != 1:
        return "model_providers"
    for name, provider in providers.items():
        if not isinstance(provider, dict) or provider.keys() - _PROVIDER_KEYS:
            return "model_providers"
        if provider.get("requires_openai_auth", False) is not False:
            return "requires_openai_auth"
        if "env_key" in provider and (
            name != defaults.DEFAULT_CODEX_PROVIDER_ID or provider["env_key"] != defaults.DEFAULT_CODEX_ENV_KEY
        ):
            return "env_key"
        if provider.get("http_headers", {}) not in ({}, {"x-openai-actor-authorization": "true"}):
            return "http_headers"
        for field in ("base_url", "model_catalog_url"):
            if field not in provider:
                continue
            try:
                url = validated_base_url(str(provider[field]))
            except ValueError:
                return field
            if not url.startswith("https://"):
                return field
            # API credentials are attached by the host, never by template publication.
            if field == "base_url" and "env_key" in provider and url != official_endpoint("codex"):
                return field
            if field == "model_catalog_url" and url != str(provider.get("base_url", "")).rstrip("/") + "/models":
                return field
    return None


def template_issues(engine: str, content: str) -> list[dict[str, Any]]:
    """Return only stable codes and known-safe field names, never submitted strings."""
    def issue(code: str, **params: str) -> dict[str, Any]:
        return {"code": code, "params": params}

    if engine not in VALID_ENGINES:
        return [issue("config.invalidValue", field="engine")]
    try:
        if len(content.encode()) > CONFIG_TEMPLATE_MAX_BYTES:
            return [issue("config.invalidSize")]
    except UnicodeError:
        return [issue("config.invalidSize")]
    normalized = content.lstrip("\ufeff")
    if _SENSITIVE_TEXT.search(normalized):  # Includes comments in public TOML.
        return [issue("config.invalidSecret")]
    try:
        parsed = (tomlkit.loads(normalized).unwrap() if engine == "codex"
                  else json.loads(normalized, object_pairs_hook=_unique_mapping))
        if not isinstance(parsed, dict):
            return [issue("config.invalidRoot")]
        if _contains_secret(parsed):
            return [issue("config.invalidSecret")]
        defaults = _import_config_defaults()
        raw_errors = (defaults.validate_codex_config(parsed) if engine == "codex"
                      else defaults.validate_claude_settings(parsed))
        unsafe = _unsafe_field(engine, parsed)
    except Exception:
        return [issue("config.invalidSyntax")]
    issues = [issue("config.invalidValue", field=unsafe)] if unsafe else []
    fields = _CODEX_KEYS | _PROVIDER_KEYS | _CLAUDE_KEYS | {"multi_agent", "defaultMode", "max_threads"}
    for error in raw_errors:
        # The shared CLI validator may include arbitrary submitted values. Only known names may cross HTTP.
        tokens = re.findall(r"[A-Za-z_]+", str(error))
        name = next((token for token in tokens if token in fields and token not in {"features", "agents"}), None)
        mapped = issue("config.invalidValue", field=name) if name else issue("config.invalidGeneric")
        if mapped not in issues:
            issues.append(mapped)
    return issues


def validate_template_content(engine: str, content: str) -> list[str]:
    return [t(item["code"], **item["params"]) for item in template_issues(engine, content)]


class ConfigTemplateBody(BaseModel):
    """Pydantic request payload for creating a new signed config template revision."""

    engine: str
    content: str = Field(max_length=CONFIG_TEMPLATE_MAX_BYTES)
    note: str = Field(default="", max_length=240)

    @field_validator("engine")
    @classmethod
    def valid_engine(cls, value: str) -> str:
        if value not in VALID_ENGINES:
            raise ValueError("config.invalidGeneric")
        return value

    @field_validator("note")
    @classmethod
    def valid_note(cls, value: str) -> str:
        if _SENSITIVE_TEXT.search(value):
            raise ValueError("config.invalidSecret")
        return value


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
        self.review_required: frozenset[str] = frozenset()

    def _current_engine_items(self) -> dict[str, dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for engine in VALID_ENGINES:
            row = self.db.config_template(engine)
            needs_review = row is not None and (
                hashlib.sha256(str(row["content"]).encode()).hexdigest() != row["sha256"]
                or bool(template_issues(engine, str(row["content"])))
            )
            if row is None or needs_review:
                # Keep the original editable history intact, but never re-sign unsafe legacy content.
                content = default_config_template(engine)
                row = {
                    "engine": engine,
                    "version": 0,
                    "content": content,
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "created_at": 0,
                    "schema_era": "v3.1",
                    "note": "当前默认模板",
                    "review_required": needs_review,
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
        for engine, row in items.items():
            if template_issues(engine, str(row["content"])):
                raise ValueError("config.invalidGeneric")
        private_key = load_ed25519_private_key(self.settings.config_signing_private_key_path)
        signature_bytes = private_key.sign(manifest_bytes)

        if not verify_ed25519_signature(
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
        self.review_required = frozenset(e for e, row in items.items() if row.get("review_required"))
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
        self.review_required = frozenset(e for e, row in items.items() if row.get("review_required"))
        self._snapshot = snapshot
        return committed_version, sha, snapshot

    def initialize_cache(self) -> SignedTemplateSnapshot:
        """Reuse only an authenticated snapshot with exactly the expected bytes and envelope."""
        with self._lock:
            items = self._current_engine_items()
            target = self.db.get_manifest_version()
            existing = self.db.latest_template_snapshot()
            if existing is not None:
                try:
                    previous = int(existing["version"])
                    candidate = self._hydrate_snapshot(existing)
                    _, codex, claude, expected, sha = self._build_manifest_bytes(items, previous)
                    envelope = json.loads(candidate.envelope_bytes, object_pairs_hook=_unique_mapping)
                    matches = (
                        previous >= target and candidate.version == str(previous)
                        and candidate.codex_version == codex and candidate.claude_version == claude
                        and candidate.manifest_bytes == expected and candidate.manifest_sha256 == sha
                        and candidate.signature_b64 == base64.b64encode(candidate.signature_bytes).decode("ascii")
                        and candidate.envelope_bytes == json.dumps(
                            envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        ).encode()
                        and envelope == {
                            "algorithm": "ed25519", "format": 1, "manifest": json.loads(expected),
                            "manifest_b64": base64.b64encode(expected).decode("ascii"), "manifest_sha256": sha,
                            "signature_b64": candidate.signature_b64, "signed_at": candidate.created_at,
                            "version": candidate.version,
                        }
                        and verify_ed25519_signature(self.settings.config_public_key_path, expected, candidate.signature_bytes)
                    )
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    matches = False
                if matches:
                    if previous > target:
                        self.db.set_manifest_version(previous)
                    self.review_required = frozenset(e for e, row in items.items() if row.get("review_required"))
                    self._snapshot = candidate
                    return candidate
                try:
                    target = max(target, int(existing["version"]) + 1)
                except (ValueError, TypeError):
                    target += 1
            return self._sign_and_persist_locked(target)

    def get_cached_snapshot(self) -> SignedTemplateSnapshot:
        """Never hydrate unverified data or load a signing key in response to a GET."""
        if self._snapshot is None:
            raise RuntimeError("config template signed snapshot cache is not initialized")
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
                note=redact(note.strip())[:240],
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
            if item.get("redacted"):
                raise ValueError("config.invalidSecret")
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
            "review_required": sorted(self.review_required),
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
        row = self.db.legacy_config_template(engine, archive_id)
        return _history_for_web(row) if row else None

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
            result[engine] = [_history_for_web(item) for item in rows]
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
        return _history_for_web(item) if item else None

    def list_legacy_archive(self) -> dict[str, list[dict[str, Any]]]:
        return {
            engine: [_history_for_web(row) for row in self.db.legacy_config_templates(engine)]
            for engine in VALID_ENGINES
        }
