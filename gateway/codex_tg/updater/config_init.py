"""Single authoritative configuration initializer and validator CLI for installer/bootstrap.

Delegates all default templates and structural validation directly to
:mod:`codex_tg.config_defaults`, avoiding duplicated templates in shell scripts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import tomlkit

from .._config_merge import _equal, render_toml
from .._config_normalize import claude_restrictions, codex_read_only, template_data
from ..config_defaults import (
    CLAUDE_BOOL_KEYS,
    CLAUDE_EFFORT_LEVELS,
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_ENV_KEY,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PROVIDER_ID,
    DEFAULT_CODEX_PROVIDER_NAME,
    codex_catalog_url,
    extract_claude_template_defaults,
    extract_codex_template_defaults,
    normalize_config_for_sync,
    render_claude_settings,
    render_codex_config,
    validate_claude_settings,
    validate_codex_config,
)
from ..config_files import backup_original, backup_replaced_config, remove_legacy_dotenv_binding
from ..credentials import (
    Credentials,
    normalized_endpoint,
    official_base_url,
    unique_json_object,
    validate_url,
)
from ..pre_instructions import PromptStore
from ..storage import UnifiedStorage
from .host import DEFAULT_PORT
from .io_ops import atomic_write_bytes, sanitize_detail
from .legacy_preferences import portable_claude, portable_codex, validated_host_limits
from .messages import CommandParser, language
from .migrate_helper import (
    parse_env_file,
    parse_legacy_config,
    read_config_text,
    upgrade_claude_settings_text,
    upgrade_codex_config_text,
)
from .models import UpdaterPaths


def validate_bot_identity(claim: Mapping[str, Any], previous: Mapping[str, str], paths: UpdaterPaths) -> None:
    """A different bot needs a separate installation or a controlled offline migration.

    The cursor, inbound update IDs, tasks and replies all belong to the original bot.
    Never reset just the cursor or let another bot deliver retained work.
    """
    old = previous.get("TELEGRAM_BOT_TOKEN")
    new = claim.get("telegram_bot_token")
    if old is None and "ALLOWED_USER_ID" not in previous and not paths.database_path.exists() and not paths.current.exists():
        return
    if old and old == new:
        return

    def bot_id(token: object) -> int | None:
        if isinstance(token, str) and (match := re.fullmatch(r"([0-9]{1,16}):[A-Za-z0-9_-]+", token)):
            return int(match[1]) or None
        return None

    # Token rotation is safe only when both numeric IDs are known and equal.
    if not (installed := bot_id(old)) or installed != bot_id(new):
        raise RuntimeError("BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION")


def _quote_env_value(value: object) -> str:
    text = str(value)
    if any(ch in text for ch in "\r\n\x00"):
        raise ValueError("secret/config value contains invalid control characters")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _resolve_symlink_target(path: Path) -> Path:
    """Resolve existing symlink to its underlying file so atomic writes preserve the link."""
    if path.is_symlink():
        return path.resolve(strict=True)
    return path


def _atomic_write_text_preserving_symlink(path: Path, text: str, mode: int = 0o600) -> Path:
    target = _resolve_symlink_target(path)
    atomic_write_bytes(target, text.encode("utf-8"), mode=mode)
    return target


def _claim_endpoint(claim: Mapping[str, Any], engine: str, *, preview: bool = False) -> dict[str, str] | None:
    prefix = "" if engine == "codex" else "claude_"
    base = str(claim.get(prefix + "base_url") or "").strip()
    key = str(claim.get(prefix + "api_key") or "").strip()
    mode = str(claim.get(engine + "_auth_mode") or "").strip()
    auth = str(claim.get(engine + "_auth") or ("login" if mode == "login" else "api_key")).strip()
    if auth == "api":
        auth = "api_key"
    if mode not in {"", "login", "official", "custom", "unconfigured", "api", "api_key"}:
        raise ValueError("Unsupported endpoint mode")
    if mode and (mode == "login") != (auth == "login"):
        raise ValueError("Conflicting endpoint authentication settings")
    if mode == "unconfigured" and (base or key or auth == "login"):
        raise ValueError("Unconfigured engine cannot have credentials")
    if mode == "official" and (not key or (base and validate_url(base) != official_base_url(engine))):
        raise ValueError("Official credentials require the official endpoint")
    if mode == "custom" and not (base and key):
        raise ValueError("Custom endpoint requires both URL and API key")
    if not (base or key) and auth == "api_key":
        return None
    if preview and base and not key and not mode and auth == "api_key":
        # Template previews may describe an endpoint before a key is entered.
        return {"auth": auth, "base_url": validate_url(base)}
    return normalized_endpoint(engine, base, key, auth)


def _unconfigured(claim: Mapping[str, Any], engine: str) -> bool:
    # An older protocol can omit an endpoint entirely, leaving its binding intact.
    return str(claim.get(engine + "_auth_mode") or "").strip() == "unconfigured"


def _check_pending_tasks(database: Path, engines: set[str]) -> None:
    """Queued work can activate an old revision even after the default has been removed."""
    if not engines or not database.exists():
        return
    # Do not migrate or rewrite a retained database while deciding whether to refuse.
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for engine in engines:
            if conn.execute(
                "SELECT 1 FROM tasks WHERE status IN ('RECEIVING', 'QUEUED', 'RUNNING', 'STOPPING') "
                "AND (engine=? OR engine IS NULL OR engine='') LIMIT 1", (engine,),
            ).fetchone():
                raise RuntimeError("GATEWAY_BUSY")


def render_and_merge_codex_config(claim: Mapping[str, Any]) -> str:
    """Render/merge Codex ``config.toml`` from ``config_defaults`` + claim overrides and validate."""
    raw_template = claim.get("codex_config_template")
    template_text = str(raw_template) if isinstance(raw_template, str) and raw_template.strip() else render_codex_config()
    try:
        document = tomlkit.parse(template_text.lstrip("\ufeff"))
    except Exception as exc:
        raise ValueError(f"Codex 配置模板解析失败：{type(exc).__name__}") from exc

    if codex_read_only(parse_legacy_config("codex", template_text)):
        document["sandbox_mode"] = "read-only"
    raw_unwrapped = document.unwrap()
    normalized_doc = normalize_config_for_sync("codex", raw_unwrapped)
    template_providers = normalized_doc.get("model_providers", {})
    if not isinstance(template_providers, dict):
        raise ValueError("Codex 配置模板无效：model_providers 必须是表对象")
    template_provider = template_providers.get(DEFAULT_CODEX_PROVIDER_ID, {})
    if not isinstance(template_provider, dict):
        raise ValueError("Invalid Codex provider table")
    normalized_doc = template_data("codex", normalized_doc)
    normalized_doc["model_providers"] = {
        DEFAULT_CODEX_PROVIDER_ID: normalized_doc.get("model_providers", {}).get(DEFAULT_CODEX_PROVIDER_ID, {})
    }
    if not _equal(raw_unwrapped, normalized_doc):
        document = tomlkit.parse(render_toml(template_text, normalized_doc))

    document["model_provider"] = DEFAULT_CODEX_PROVIDER_ID

    claim_model = str(claim.get("model") or "").strip()
    if claim_model:
        document["model"] = claim_model
    if str(document.get("model") or "").strip() in {"", DEFAULT_CODEX_MODEL}:
        document.pop("model", None)

    claim_effort = str(claim.get("reasoning_effort") or "").strip()
    if claim_effort:
        document["model_reasoning_effort"] = claim_effort
    elif "model_reasoning_effort" not in document or (
        isinstance(document.get("model_reasoning_effort"), str)
        and not str(document.get("model_reasoning_effort")).strip()
    ):
        document["model_reasoning_effort"] = DEFAULT_CODEX_EFFORT

    effective_effort = (
        str(document.get("model_reasoning_effort") or DEFAULT_CODEX_EFFORT).strip()
        or DEFAULT_CODEX_EFFORT
    )
    claim_plan = str(claim.get("plan_reasoning_effort") or "").strip()
    if claim_plan:
        document["plan_mode_reasoning_effort"] = claim_plan
    elif claim_effort:
        document["plan_mode_reasoning_effort"] = claim_effort
    elif "plan_mode_reasoning_effort" not in document or (
        isinstance(document.get("plan_mode_reasoning_effort"), str)
        and not str(document.get("plan_mode_reasoning_effort")).strip()
    ):
        document["plan_mode_reasoning_effort"] = effective_effort

    providers = document.get("model_providers")
    if providers is None:
        providers = tomlkit.table(is_super_table=True)
        document["model_providers"] = providers
    if not isinstance(providers, dict):
        raise ValueError("Codex 配置模板无效：model_providers 必须是表对象")

    provider = providers.get(DEFAULT_CODEX_PROVIDER_ID)
    if provider is None:
        provider = tomlkit.table()
        providers[DEFAULT_CODEX_PROVIDER_ID] = provider
    if not isinstance(provider, dict):
        raise ValueError(f"Codex 配置模板无效：model_providers.{DEFAULT_CODEX_PROVIDER_ID} 必须是表对象")

    existing_name = provider.get("name")
    provider["name"] = (
        str(existing_name).strip()
        if isinstance(existing_name, str) and existing_name.strip()
        else DEFAULT_CODEX_PROVIDER_NAME
    )
    claim_base_url = str(claim.get("base_url") or "").strip()
    if claim_base_url or str(claim.get("api_key") or "").strip():
        base_url = validate_url(claim_base_url or official_base_url("codex"))
        provider["base_url"] = base_url
        if base_url == str(template_provider.get("base_url") or "").strip().rstrip("/") and (
            catalog := codex_catalog_url(base_url, template_provider.get("model_catalog_url"))
        ):
            provider["model_catalog_url"] = catalog

    provider["env_key"] = DEFAULT_CODEX_ENV_KEY
    provider["wire_api"] = "responses"
    provider["requires_openai_auth"] = False
    if "supports_websockets" in claim and claim["supports_websockets"] is not None:
        provider["supports_websockets"] = claim["supports_websockets"]

    if (_claim_endpoint(claim, "codex", preview=True) or {}).get("auth") == "login":
        document["model_provider"] = "openai"
        document.pop("model_providers", None)
    unwrapped = document.unwrap()
    errors = validate_codex_config(unwrapped)
    if errors:
        raise ValueError("Codex 配置校验失败：" + "；".join(errors))

    rendered = tomlkit.dumps(document)
    return rendered if rendered.endswith("\n") else rendered + "\n"


def render_and_merge_claude_settings(claim: Mapping[str, Any]) -> str:
    """Render/merge Claude ``settings.json`` from ``config_defaults`` + claim overrides and validate."""
    raw_template = claim.get("claude_config_template")
    template_text = (
        str(raw_template)
        if isinstance(raw_template, str) and raw_template.strip()
        else render_claude_settings()
    )
    try:
        parsed: object = json.loads(template_text.lstrip("\ufeff"), object_pairs_hook=unique_json_object)
    except Exception as exc:
        raise ValueError(f"Claude 配置模板解析失败：{type(exc).__name__}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Claude 配置模板无效：根节点必须是对象")

    if "modelSettings" in parsed and not isinstance(parsed["modelSettings"], dict):
        raise ValueError("Claude 配置模板无效：modelSettings 必须是对象")

    document: dict[str, Any] = template_data("claude", normalize_config_for_sync("claude", parsed))
    parse_legacy_config("claude", template_text)
    document["permissions"].update(claude_restrictions(parsed.get("permissions", {})))
    if isinstance(document.get("modelSettings"), dict) and not document["modelSettings"]:
        document.pop("modelSettings", None)

    claim_model = str(claim.get("claude_model") or "").strip()
    if claim_model:
        document["model"] = claim_model
    elif (
        "model" not in document
        or document["model"] is None
        or (isinstance(document["model"], str) and not document["model"].strip())
    ):
        document["model"] = DEFAULT_CLAUDE_MODEL

    claim_effort = str(claim.get("claude_effort") or "").strip()
    if claim_effort:
        if claim_effort not in CLAUDE_EFFORT_LEVELS:
            raise ValueError(
                f"Claude effortLevel={claim_effort!r} 无效，仅接受 {'/'.join(CLAUDE_EFFORT_LEVELS)}"
            )
        document["effortLevel"] = claim_effort
    elif (
        "effortLevel" not in document
        or document["effortLevel"] is None
        or (isinstance(document["effortLevel"], str) and not document["effortLevel"].strip())
    ):
        document["effortLevel"] = DEFAULT_CLAUDE_EFFORT

    errors = validate_claude_settings(document)
    if errors:
        raise ValueError("Claude 配置校验失败：" + "；".join(errors))
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def build_env_file_content(
    claim: Mapping[str, Any],
    *,
    paths: UpdaterPaths,
    env: Mapping[str, str] | None = None,
    upload_retention_days: int = 7,
    previous: Mapping[str, str] | None = None,
) -> str:
    """Build `/etc/codex-tg.env` contents with zero proxy variables."""
    prompt_text = str(claim.get("codex_pre_instructions") or "")
    prompt_enabled = bool(prompt_text and claim.get("codex_pre_instructions_enabled", False))

    raw_codex_tpl = claim.get("codex_config_template")
    codex_defaults = (
        extract_codex_template_defaults(raw_codex_tpl)
        if isinstance(raw_codex_tpl, str) and raw_codex_tpl.strip()
        else extract_codex_template_defaults("")
    )
    raw_claude_tpl = claim.get("claude_config_template")
    claude_defaults = (
        extract_claude_template_defaults(raw_claude_tpl)
        if isinstance(raw_claude_tpl, str) and raw_claude_tpl.strip()
        else extract_claude_template_defaults("")
    )

    claim_model = str(claim.get("model") or "").strip()
    effective_model = claim_model or str(codex_defaults["model"])

    claim_effort = str(claim.get("reasoning_effort") or "").strip()
    reasoning_effort = claim_effort or str(codex_defaults["reasoning_effort"])

    claim_plan = str(claim.get("plan_reasoning_effort") or "").strip()
    if claim_plan:
        plan_effort = claim_plan
    elif claim_effort:
        plan_effort = claim_effort
    else:
        plan_effort = str(codex_defaults["plan_reasoning_effort"])

    claim_claude_model = str(claim.get("claude_model") or "").strip()
    effective_claude_model = claim_claude_model or str(claude_defaults["model"])

    claim_claude_effort = str(claim.get("claude_effort") or "").strip()
    effective_claude_effort = claim_claude_effort or str(claude_defaults["effort"])

    # Startup cleanup runs immediately. Only the host controls upload limits
    # and retention. A claim can explicitly select a different listening port.
    limits = validated_host_limits(previous or {})
    limits.update(validated_host_limits({
        "CODEX_TG_UPLOAD_RETENTION_DAYS": limits.get("CODEX_TG_UPLOAD_RETENTION_DAYS", upload_retention_days),
        "CODEX_TG_HEALTH_PORT": claim.get("health_port", limits.get("CODEX_TG_HEALTH_PORT", DEFAULT_PORT)),
    }))

    codex = _claim_endpoint(claim, "codex", preview=True) or {}
    claude = _claim_endpoint(claim, "claude", preview=True) or {}
    lines = [
        "CODEX_TG_AUTH=" + _quote_env_value(codex.get("auth", "api_key")),
        "TELEGRAM_BOT_TOKEN=" + _quote_env_value(claim["telegram_bot_token"]),
        "ALLOWED_USER_ID=" + _quote_env_value(claim["allowed_user_id"]),
        "ALLOWED_CHAT_ID=" + _quote_env_value(claim["allowed_chat_id"]),
        "CODEX_TG_API_KEY=" + _quote_env_value(codex.get("api_key", "")),
        "CODEX_TG_BASE_URL=" + _quote_env_value(codex.get("base_url", "")),
        "ANTHROPIC_BASE_URL=" + _quote_env_value(claude.get("base_url", "")),
        ("ANTHROPIC_AUTH_TOKEN=" if claude.get("auth") == "bearer" else "ANTHROPIC_API_KEY=") + _quote_env_value(claude.get("api_key", "")),
        "CLAUDE_CODE_MODEL=" + _quote_env_value(effective_claude_model),
        "CLAUDE_CODE_EFFORT=" + _quote_env_value(effective_claude_effort),
        "CODEX_TG_CODEX_PROMPT_ENABLED=" + _quote_env_value("1" if prompt_enabled else "0"),
        "CODEX_TG_MODEL=" + _quote_env_value(effective_model),
        "CODEX_TG_REASONING_EFFORT=" + _quote_env_value(reasoning_effort),
        "CODEX_TG_PLAN_REASONING_EFFORT=" + _quote_env_value(plan_effort),
        "CODEX_TG_RELEASE_BASE_URL=" + _quote_env_value(claim["release_base_url"]),
        f"CODEX_TG_RELEASE_PUBLIC_KEY={paths.release_public_key}",
        f"CODEX_TG_CONFIG_PUBLIC_KEY={paths.config_public_key}",
        "CODEX_TG_DATABASE=" + _quote_env_value(paths.database_path),
        "CODEX_TG_UPLOAD_DIR=" + _quote_env_value(paths.uploads_dir),
        "CODEX_TG_LOG_DIR=" + _quote_env_value(paths.logs_dir),
        *(f"{key}={value}" for key, value in limits.items()),
        "CODEX_TG_VERSION=" + _quote_env_value(claim["gateway_version"]),
    ]
    if _unconfigured(claim, "claude"):
        # Mask both Claude authentication variables, including an inherited bearer token.
        lines.append('ANTHROPIC_AUTH_TOKEN=""')

    # Allow isolated test suites (e.g. Docker matrix) to pass explicit test endpoints cleanly
    # while leaving production /etc/codex-tg.env completely clean.
    source_env = env if env is not None else os.environ
    for test_key in ("CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS"):
        val = source_env.get(test_key, "").strip()
        if val:
            lines.append(f"{test_key}=" + _quote_env_value(val))

    return "\n".join(lines) + "\n"


def _template_updates(claim: Mapping[str, Any], state_root: Path) -> dict[Path, bytes]:
    """Plan both bases before replacing local files. Omitted templates keep their history."""
    updates: dict[Path, bytes] = {}
    state_file = state_root / "state.json"
    state: dict[str, Any] = {}
    for engine, suffix in (("codex", "toml"), ("claude", "json")):
        text = claim.get(f"{engine}_config_template")
        if not isinstance(text, str) or not text.strip():
            continue
        if not updates and state_file.is_file():
            state = json.loads(state_file.read_bytes(), object_pairs_hook=unique_json_object)
            if not isinstance(state, dict):
                raise ValueError("Invalid configuration template state")
        previous = state.get(engine, {})
        if not isinstance(previous, dict):
            raise ValueError("Invalid configuration template state")
        current = int(previous.get("version") or 0)
        version = str(claim.get(f"{engine}_config_template_version", current))
        if not re.fullmatch(r"[0-9]+", version) or int(version) < current:
            raise ValueError("Invalid or older configuration template version")
        # Keep the original template as the base. Local model overrides and
        # stricter permissions are not changes published by the center.
        raw = text.encode("utf-8")
        updates[state_root / f"{engine}.{suffix}"] = raw
        state[engine] = {
            "version": version, "conflicts": [], "base_hash": hashlib.sha256(raw).hexdigest(),
            "requires_full_access_confirmation": previous.get("requires_full_access_confirmation", False),
        }
    if updates:
        updates[state_file] = json.dumps(state, ensure_ascii=False).encode("utf-8")
    return updates


def _retain_codex_limits(rendered: str, previous: Mapping[str, Any], *, legacy: bool) -> str:
    """Apply local restrictions after rendering, without changing the new template base."""
    if not legacy and not codex_read_only(previous):
        return rendered
    doc = tomlkit.loads(rendered).unwrap()
    if codex_read_only(previous):
        doc["sandbox_mode"] = "read-only"
    if legacy:
        portable = portable_codex(previous)
        for name, value in portable.get("agents", {}).items():
            agents = doc.setdefault("agents", {})
            agents[name] = False if name == "enabled" else min(value, agents.get(name, value))
        if "features" in portable:
            doc.setdefault("features", {}).update(portable["features"])
        for name in ("model_reasoning_summary", "model_verbosity"):
            if name in portable:
                doc[name] = portable[name]
    if validate_codex_config(doc):
        raise ValueError("Invalid retained Codex configuration")
    return render_toml(rendered, doc)


def _render_configurations(
    claim: Mapping[str, Any], paths: UpdaterPaths, endpoints: Mapping[str, dict[str, str] | None], *, legacy: bool,
) -> tuple[str, str]:
    """Validate both previous policies, including when a claim does not configure an engine."""
    codex_text = read_config_text(paths.codex_home / "config.toml")
    claude_text = read_config_text(paths.claude_settings_path)
    if (codex_text is None or endpoints["codex"] or _unconfigured(claim, "codex")
            or str(claim.get("codex_config_template") or "").strip()):
        codex = _retain_codex_limits(
            render_and_merge_codex_config(claim), parse_legacy_config("codex", codex_text), legacy=legacy,
        )
    else:
        codex, _ = upgrade_codex_config_text(codex_text, credentials_path=paths.credentials_path, old_env={}, legacy=legacy)

    if claude_text is None or endpoints["claude"] or str(claim.get("claude_config_template") or "").strip():
        previous = parse_legacy_config("claude", claude_text)
        settings = json.loads(render_and_merge_claude_settings(claim))
        if legacy:
            portable = portable_claude(previous)
            for name in ("language", *CLAUDE_BOOL_KEYS):
                if name in portable:
                    settings[name] = portable[name]
        rules = settings["permissions"]
        for name, items in claude_restrictions(previous.get("permissions", {})).items():
            rules[name] = list(dict.fromkeys([*items, *rules.get(name, [])]))
        claude = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
    else:
        claude, _ = upgrade_claude_settings_text(claude_text, old_env={}, legacy=legacy)
    return codex, claude


def initialize_configurations(
    claim: Mapping[str, Any],
    *,
    paths: UpdaterPaths,
    target_env: Path | None = None,
    write_state: bool = True,
    env: Mapping[str, str] | None = None,
    legacy: bool | None = None,
) -> dict[str, Any]:
    """Validate and atomically write all Gateway/Codex/Claude configs and initial DB state."""
    previous = parse_env_file(paths.env_file) if paths.env_file.is_file() else {}
    validate_bot_identity(claim, previous, paths)
    if legacy is None:
        # Standalone callers may have only the retained env, not a deployment receipt.
        legacy = re.fullmatch(r"[23]\.[0-9]+\.[0-9]+", previous.get("CODEX_TG_VERSION", "")) is not None
    paths.codex_home.mkdir(parents=True, exist_ok=True)
    paths.data_dir.mkdir(parents=True, exist_ok=True)

    # The owner challenge is a consumption boundary for Telegram long polling.
    # Old releases can omit it. An invalid new cursor must never reset to zero.
    offset = claim.get("telegram_offset", 0)
    if type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("INVALID_TELEGRAM_OFFSET")

    # 1. Validate both templates BEFORE touching any target file on disk.
    endpoints = {engine: _claim_endpoint(claim, engine) for engine in ("codex", "claude")}
    unconfigure = {engine for engine in endpoints if _unconfigured(claim, engine)}
    # Even --skip-state must check what the Gateway would load after the env is replaced.
    vault = Credentials(paths.credentials_path)
    old_seeds = {
        "codex": previous.get("CODEX_TG_AUTH") == "login" or bool(previous.get("CODEX_TG_API_KEY")),
        "claude": bool(previous.get("ANTHROPIC_API_KEY") or previous.get("ANTHROPIC_AUTH_TOKEN")),
    }
    deactivate = {engine for engine in unconfigure if old_seeds[engine] or vault.has_history(engine)}
    if deactivate and not write_state:
        raise RuntimeError("UNCONFIGURE_REQUIRES_STATE")
    _check_pending_tasks(paths.database_path, deactivate)
    for engine, endpoint in endpoints.items():
        if endpoint is not None:
            vault.check_binding(endpoint)
        elif engine not in unconfigure:
            # Preserve the vault decision, never copy a secret from the old env.
            if old_seeds[engine] and not vault.current_ref(engine):
                raise RuntimeError("CREDENTIAL_CHOICE_REQUIRED")
            if engine == "codex" and vault.get(engine).get("auth") == "login":
                claim = {**claim, "codex_auth": "login"}
    codex, claude = endpoints["codex"], endpoints["claude"]
    if (codex and claude and codex["api_key"] == claude["api_key"]
            and codex["base_url"] != claude["base_url"]):
        raise ValueError("Use a different key for each endpoint")
    codex_rendered, claude_rendered = _render_configurations(claim, paths, endpoints, legacy=legacy)
    env_content = build_env_file_content(claim, paths=paths, env=env, previous=previous)
    template_updates = _template_updates(claim, paths.config_state_dir) if write_state else {}

    # 2. Atomically write validated configuration files.
    backups = {}
    for engine, path, rendered in (
        ("codex", paths.codex_home / "config.toml", codex_rendered),
        ("claude", paths.claude_settings_path, claude_rendered),
    ):
        if backup := backup_replaced_config(engine, path, rendered, paths.root / "backups"):
            backups[engine] = str(backup)
    env_dest = target_env if target_env is not None else paths.env_file
    # Staged installs have a sealed snapshot. Keep env-only legacy secrets recoverable
    # for the standalone in-place initializer too, without importing them into the vault.
    if env_dest == paths.env_file and any(old_seeds[engine] for engine in unconfigure):
        backup_original(paths.root / "backups", env_dest.name, env_dest.read_bytes())
    atomic_write_bytes(env_dest, env_content.encode("utf-8"), mode=0o600)

    written: dict[str, Any] = {
        "env_file": str(env_dest),
        "permission_backups": backups,
        "requires_full_access_confirmation": bool(backups),
        "codex_config_written": True,
        "claude_settings_written": True,
        "dotenv_written": False,
        "prompt_updated": False,
    }

    _atomic_write_text_preserving_symlink(paths.codex_home / "config.toml", codex_rendered, mode=0o600)
    _atomic_write_text_preserving_symlink(paths.claude_settings_path, claude_rendered, mode=0o600)
    written["dotenv_written"] = remove_legacy_dotenv_binding(paths.codex_home, paths.root / "backups")

    # 3. Synchronize template state, versioned 0600 credentials file, and pre-instructions DB state.
    if write_state:
        if template_updates:
            paths.config_state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            for target, raw in template_updates.items():
                atomic_write_bytes(target, raw, mode=0o600)
        # A retained installation must also be resumable before any key is bound.
        if not any(endpoints.values()):
            vault.ensure_exists()
        states = {}
        for engine, endpoint in endpoints.items():
            if engine in unconfigure:
                if engine in deactivate:
                    vault.deactivate(engine)
                states[f"endpoint_state:{engine}"] = "UNCONFIGURED"
            elif endpoint is not None and endpoint != vault.get(engine):
                vault.save(engine, endpoint["base_url"], endpoint["api_key"], endpoint["auth"])
                states[f"endpoint_state:{engine}"] = "UNTESTED"

        prompt_store = PromptStore(paths.pre_instructions_path)
        prompt = str(claim.get("codex_pre_instructions") or "")
        if prompt or not prompt_store.path.exists():
            revision = prompt_store.save(prompt)
            with UnifiedStorage(paths.database_path) as storage:
                storage.sessions.set_codex_prompt_state(
                    enabled=bool(prompt and claim.get("codex_pre_instructions_enabled", False)),
                    updated_at=prompt_store.now(),
                    length=len(prompt),
                    sha256=revision,
                )
            written["prompt_updated"] = True
        if states or offset:
            with UnifiedStorage(paths.database_path) as storage:
                storage.db.set_meta_batch(states)
                if offset:
                    # Existing installs may have advanced since a claim was issued.
                    # The shared inbox transaction never moves a cursor backwards.
                    storage.inbox.enqueue_batch([], offset)

    return written


# Keep the small initializer catalog with its standalone CLI in the release archive.
_CONFIG_INIT_HELP = {
    "en": {
        "description": "Validate and write the Gateway, Codex and Claude configuration from claim.json.",
        "claim": "Path to the deployment claim JSON file.",
        "skip_state": "Write only configuration and environment files. Leave the database and credential store unchanged.",
    },
    "zh-CN": {
        "description": "根据 claim.json 验证并写入网关、Codex 和 Claude 配置。",
        "claim": "部署领取信息 JSON 文件的路径。",
        "skip_state": "仅写入配置和环境文件，保留数据库和凭据存储原状。",
    },
}


def _build_parser() -> argparse.ArgumentParser:
    labels = _CONFIG_INIT_HELP[language()]
    parser = CommandParser(
        prog="python -m codex_tg.updater.config_init",
        description=labels["description"], allow_abbrev=False,
    )
    parser.add_argument("--claim", type=Path, required=True, help=labels["claim"])
    parser.add_argument("--root", type=Path, default=Path("/opt/codex-tg"))
    parser.add_argument("--codex-home", type=Path, default=Path("/var/lib/codex-tg/.codex"))
    parser.add_argument("--env-file", type=Path, default=Path("/etc/codex-tg.env"))
    parser.add_argument("--release-public-key", type=Path, default=Path("/etc/codex-tg-release.pub"))
    parser.add_argument("--config-public-key", type=Path, default=Path("/etc/codex-tg-config.pub"))
    parser.add_argument("--skip-state", action="store_true", help=labels["skip_state"])
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    claim_secrets: list[str] = []
    try:
        claim_raw = json.loads(args.claim.read_text(encoding="utf-8"), object_pairs_hook=unique_json_object)
        if not isinstance(claim_raw, dict):
            raise ValueError("claim JSON root must be an object")
        for key in ("api_key", "claude_api_key", "telegram_bot_token", "installation_token"):
            secret = str(claim_raw.get(key) or "")
            if len(secret) >= 6:
                claim_secrets.append(secret)
        paths = UpdaterPaths(
            root=args.root,
            codex_home=args.codex_home,
            env_file=args.env_file,
            release_public_key=args.release_public_key,
            config_public_key=args.config_public_key,
        )
        summary = initialize_configurations(
            claim_raw,
            paths=paths,
            target_env=args.env_file,
            write_state=not args.skip_state,
        )
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except Exception as exc:
        safe_msg = sanitize_detail(str(exc), extra_secrets=claim_secrets)
        print(f"CONFIG_INIT_FAILED: {safe_msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
