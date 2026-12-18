"""Validated, data-only migration of legacy gateway settings."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, TypeGuard
from urllib.parse import urlsplit

import tomlkit

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

from .. import config_defaults as cd
from .._config_normalize import claude_restrictions, codex_read_only, legacy_full_access
from ..config_files import backup_original, backup_replaced_config
from ..credentials import Credentials, atomic_json, unique_json_object, validate_url
from .host import DEFAULT_PORT
from .io_ops import atomic_write_bytes, sanitize_detail
from .legacy_preferences import codex_sources, portable_claude, portable_codex, validated_host_limits
from .models import UpdaterPaths, parse_semver

_ENV_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_ENV_VAL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_./:-]+$")
_BARE_ENV_KEYS: Final[frozenset[str]] = frozenset({
    "CODEX_TG_RELEASE_PUBLIC_KEY", "CODEX_TG_CONFIG_PUBLIC_KEY", "CODEX_TG_DATABASE", "CODEX_TG_UPLOAD_DIR",
    "CODEX_TG_LOG_DIR", "CODEX_TG_UPLOAD_RETENTION_DAYS", "CODEX_TG_HEALTH_PORT", "CODEX_TG_MAX_UPLOAD_BYTES",
})
_SENSITIVE_MARKERS: Final[tuple[str, ...]] = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "SUBSCRIPTION", "MIHOMO", "PROXY")
_TEST_ENV_KEYS: Final[tuple[str, ...]] = ("CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS")
_LEGACY_CTX_WINDOW: Final[int] = 1_050_000
_LEGACY_AUTO_COMPACT: Final[int] = 850_000
_PREFERRED_ENV_ORDER: Final[tuple[str, ...]] = (
    "TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "ALLOWED_CHAT_ID", "CODEX_TG_API_KEY", "CODEX_TG_BASE_URL",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_MODEL", "CLAUDE_CODE_EFFORT",
    "CODEX_TG_CODEX_PROMPT_ENABLED", "CODEX_TG_MODEL", "CODEX_TG_REASONING_EFFORT", "CODEX_TG_PLAN_REASONING_EFFORT",
    "CODEX_TG_RELEASE_BASE_URL", "CODEX_TG_RELEASE_PUBLIC_KEY", "CODEX_TG_CONFIG_PUBLIC_KEY", "CODEX_TG_DATABASE",
    "CODEX_TG_UPLOAD_DIR", "CODEX_TG_LOG_DIR", "CODEX_TG_UPLOAD_RETENTION_DAYS", "CODEX_TG_HEALTH_PORT",
    "CODEX_TG_MAX_UPLOAD_BYTES", "CODEX_TG_VERSION", "CODEX_TG_AUTH", "CODEX_TG_BOT_LANGUAGE", "CODEX_TG_LANGUAGE",
    "CODEX_TG_ENABLE_CLAUDE", "CODEX_TG_TIMEZONE",
)
_BINDINGS: Final = {
    "codex": ("CODEX_TG_UNBOUND_API_KEY", "CODEX_TG_BASE_URL", ("CODEX_TG_API_KEY",)),
    "claude": ("CODEX_TG_UNBOUND_CLAUDE_KEY", "ANTHROPIC_BASE_URL", ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")),
}


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _format_env_line(key: str, value: str) -> str:
    if any(ch in value for ch in "\r\n\x00"):
        raise ValueError(f"environment variable {key} contains invalid control characters")
    if key in _BARE_ENV_KEYS and value and _BARE_ENV_VAL_RE.fullmatch(value):
        return f"{key}={value}"
    return f'{key}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'


def _clean_model(raw: object, default: str) -> str:
    return t if isinstance(raw, str) and (t := raw.strip()) and t.lower() != "default" and cd.is_valid_model_name(t) else default


def _clean_enum(raw: object, allowed: tuple[str, ...], default: str) -> str:
    return norm if isinstance(raw, str) and (norm := raw.strip().lower()) in allowed else default


def read_config_text(path: Path, *, staged: bool = False) -> str | None:
    """Only a missing file is optional. Refuse ambiguous inputs before writing any state."""
    if path.is_symlink():
        if staged:
            raise ValueError("Linked configuration in migration staging area")
        path = path.resolve(strict=True)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not path.is_file() or info.st_nlink > 1 or info.st_size > 8 * 1024 * 1024:
        raise ValueError("Invalid legacy configuration file")
    return path.read_text(encoding="utf-8-sig")


def _legacy_read_only(doc: Mapping[str, Any]) -> bool:
    """Honor explicit restrictions at both the top level and in a selected CLI profile."""
    sources = codex_sources(doc)
    for source in sources:
        if "sandbox_mode" in source and source["sandbox_mode"] not in cd.CODEX_SANDBOX_MODES:
            raise ValueError("Unsupported legacy Codex sandbox mode")
        # A custom filesystem policy cannot safely be reduced to the classic sandbox.
        if source.get("default_permissions") not in (None, ":read-only", ":workspace", ":danger-full-access"):
            raise ValueError("Review the custom Codex permissions before migration")
    return any(codex_read_only(source) for source in sources)


def parse_legacy_config(engine: str, raw: str | None) -> dict[str, Any]:
    """Fail closed when existing access restrictions cannot be determined."""
    if raw is None:
        return {}
    try:
        text = raw.lstrip("\ufeff")
        if not text.strip():
            raise ValueError("Empty configuration")
        if engine == "codex":
            doc = tomllib.loads(text)
            if _legacy_read_only(doc):
                doc["sandbox_mode"] = "read-only"
            return doc
        settings = json.loads(text, object_pairs_hook=unique_json_object)
        if not isinstance(settings, dict):
            raise ValueError("Expected an object")
        permissions = settings.get("permissions", {})
        rules = claude_restrictions(permissions)
        if ("defaultMode" in permissions and permissions["defaultMode"] not in cd.CLAUDE_PERMISSION_MODES
                or any(not item.strip() for items in rules.values() for item in items)):
            raise ValueError("Invalid permission rules")
        return settings
    except (ValueError, RecursionError):
        # Parser diagnostics may include personal configuration fragments.
        raise ValueError(f"Cannot verify existing {engine} permissions. Review the original configuration.") from None


def stage_legacy_restrictions(*, paths: UpdaterPaths, root_codex: Path) -> None:
    """Prepare private staging files for every legacy deploy, upgrade or migration.

    The caller owns an offline snapshot. Never copy a root document, credentials,
    comments, personal provider, agent or command into the service account.
    """
    codex = paths.codex_home / "config.toml"
    claude = paths.claude_settings_path
    root_doc = parse_legacy_config("codex", read_config_text(root_codex, staged=True))
    local = parse_legacy_config("codex", read_config_text(codex, staged=True))
    settings = parse_legacy_config("claude", read_config_text(claude, staged=True))
    staged_codex = portable_codex(local, root_doc)
    staged_claude = portable_claude(settings)
    atomic_write_bytes(codex, tomlkit.dumps(staged_codex).encode(), mode=0o600)
    atomic_json(claude, staged_claude)


def parse_env_file(path: Path) -> dict[str, str]:
    """Safely parse a shell-style ``KEY=VALUE`` env file without executing it."""
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export ") and "=" in line[7:]:
            line = line[7:].strip()
        key, raw_value = (part.strip() for part in line.split("=", 1))
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        try:
            parts = shlex.split(raw_value, posix=True) if raw_value else []
            parsed[key] = " ".join(parts)
        except ValueError:
            quoted = len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in {'"', "'"}
            parsed[key] = raw_value[1:-1] if quoted else raw_value
    return parsed


def _unbound_flags(env: Mapping[str, str]) -> set[str]:
    return {
        flag for flag, url, keys in _BINDINGS.values()
        if env.get(flag) or (not env.get(url, "").strip() and any(env.get(k) for k in keys))
    }


def _service_account_migration(old_env: Mapping[str, str], target_version: str) -> bool:
    # The standalone helper also supports same-account upgrades. Older installs
    # can lack a version, so require evidence before treating them as modern.
    source = parse_semver(old_env.get("CODEX_TG_VERSION", ""))
    target = parse_semver(target_version)
    return target is not None and target[0] >= 4 and (source is None or source[0] < 4)


def _nonportable_env_keys(old_env: Mapping[str, str]) -> set[str]:
    # A model is scoped to its old endpoint. A URL alone is not a binding.
    omitted = {"CODEX_TG_MODEL", "CLAUDE_CODE_MODEL"}
    for flag, url, keys in _BINDINGS.values():
        if old_env.get(flag) or not any(old_env.get(key, "").strip() for key in keys):
            omitted.add(url)
    return omitted


def upgrade_env_content(
    old_env: Mapping[str, str],
    *,
    target_version: str,
    config_public_key: Path,
    release_base_url: str | None = None,
    release_public_key: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Transfer only gateway fields. Do not copy private proxy, shell or loader settings."""
    if not (cleaned_version := target_version.strip()):
        raise ValueError("target_version must be non-empty")

    omitted = _nonportable_env_keys(old_env) if _service_account_migration(old_env, cleaned_version) else set()
    stripped_keys: list[str] = []
    values: dict[str, str] = {}
    for key, val in old_env.items():
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        if key not in _PREFERRED_ENV_ORDER or key in omitted:
            if key not in stripped_keys:
                stripped_keys.append(key)
        else:
            values[key] = str(val)

    values.update(validated_host_limits(old_env))

    # Old credentials need an explicit binding even if an old environment selected
    # API-key auth. Only a nonsecret reconfiguration flag may enter the staging env.
    unbound = _unbound_flags(old_env)
    for flag, url, keys in _BINDINGS.values():
        if flag in unbound:
            for name in (*keys, url):
                if name in values:
                    del values[name]
                    stripped_keys.append(name)
            values[flag] = "1"

    values["CODEX_TG_MODEL"] = _clean_model(values.get("CODEX_TG_MODEL"), cd.DEFAULT_CODEX_MODEL)
    values["CODEX_TG_REASONING_EFFORT"] = _clean_enum(values.get("CODEX_TG_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, cd.DEFAULT_CODEX_EFFORT)
    values["CODEX_TG_PLAN_REASONING_EFFORT"] = _clean_enum(values.get("CODEX_TG_PLAN_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, cd.DEFAULT_CODEX_PLAN_EFFORT)
    values["CLAUDE_CODE_MODEL"] = _clean_model(values.get("CLAUDE_CODE_MODEL"), cd.DEFAULT_CLAUDE_MODEL)
    values["CLAUDE_CODE_EFFORT"] = _clean_enum(values.get("CLAUDE_CODE_EFFORT"), cd.CLAUDE_EFFORT_LEVELS, cd.DEFAULT_CLAUDE_EFFORT)

    if rel_base := (values.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/") or (release_base_url or "").strip().rstrip("/")):
        values["CODEX_TG_RELEASE_BASE_URL"] = rel_base
    values["CODEX_TG_RELEASE_PUBLIC_KEY"] = values.get("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip() or (
        str(release_public_key) if release_public_key is not None else "/etc/codex-tg-release.pub"
    )
    values["CODEX_TG_CONFIG_PUBLIC_KEY"] = str(config_public_key)
    values["CODEX_TG_VERSION"] = cleaned_version
    if extra_env:
        for key, val in extra_env.items():
            if key in _TEST_ENV_KEYS and str(val).strip():
                values[key] = str(val).strip()

    ordered_keys = [k for k in _PREFERRED_ENV_ORDER if k in values]
    seen = set(ordered_keys)
    ordered_keys.extend(k for k in values if k not in seen)
    return "\n".join(_format_env_line(k, values[k]) for k in ordered_keys) + "\n", stripped_keys


def is_loopback_url(url: str) -> bool:
    """Return True if ``url`` targets a loopback or unspecified local bind address."""
    try:
        host = (urlsplit(url.strip()).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in {"localhost", "localhost.", "0.0.0.0", "::", "::1"} or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_unspecified


def _valid_remote_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not (stripped := raw.strip()) or any(c in stripped for c in "\r\n\x00"):
        return None
    try:
        return validate_url(stripped) if not is_loopback_url(stripped) else None
    except ValueError:
        return None


def _resolve_codex_base_url_with_source(
    old_doc: Mapping[str, Any] | None, credentials_path: Path, old_env: Mapping[str, str]
) -> tuple[str | None, str]:
    # Only an active, engine-matched revision can authorize a credential route.
    # A historical revision or a config template is never paired with a key.
    if credentials_path.is_file() or credentials_path.is_symlink():
        vault = Credentials(credentials_path)
        entry = vault.get("codex")
        if vault.current_ref("codex") and not entry:
            return None, "unbound"
        if entry.get("auth") == "login":
            return None, "login"
        if (url := _valid_remote_url(entry.get("base_url"))) is not None:
            return url, "credentials"
    if old_env.get("CODEX_TG_AUTH") == "login":
        return None, "login"
    env_url = _valid_remote_url(old_env.get("CODEX_TG_BASE_URL"))
    if env_url:
        return env_url, "env"
    if not old_env.get("CODEX_TG_API_KEY") and isinstance(old_doc, Mapping) and (
        url := _valid_remote_url(_extract_old_provider(old_doc).get("base_url"))
    ):
        return url, "config"
    return None, "none"


def resolve_upstream_codex_base_url(
    old_doc: Mapping[str, Any] | None, credentials_path: Path, old_env: Mapping[str, str]
) -> str | None:
    """Resolve real non-loopback upstream Codex ``base_url`` from config, credentials, or env."""
    return _resolve_codex_base_url_with_source(old_doc, credentials_path, old_env)[0]


def _extract_old_provider(old_doc: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(providers := old_doc.get("model_providers"), Mapping):
        for pid in (old_doc.get("model_provider"), cd.DEFAULT_CODEX_PROVIDER_ID):
            if isinstance(pid, str) and isinstance(chosen := providers.get(pid), Mapping):
                return chosen
    return {}


def _extract_context_limits(old_doc: Mapping[str, Any], stripped: list[str]) -> tuple[int | None, int | None]:
    limits: list[int | None] = []
    for key, legacy_val in (("model_context_window", _LEGACY_CTX_WINDOW), ("model_auto_compact_token_limit", _LEGACY_AUTO_COMPACT)):
        raw = old_doc.get(key)
        if raw == legacy_val:
            stripped.append(f"{key}={legacy_val}")
            limits.append(None)
        elif _is_strict_int(raw) and raw > 0:
            limits.append(raw)
        else:
            if raw is not None:
                stripped.append(key)
            limits.append(None)
    ctx, compact = limits
    if ctx is not None and compact is not None and compact >= ctx:
        stripped.append("model_auto_compact_token_limit>=model_context_window")
        return None, None
    return ctx, compact


def _extract_codex_agents_opts(old_doc: Mapping[str, Any], stripped: list[str]) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if not isinstance(old_agents := old_doc.get("agents"), Mapping):
        return opts
    for key, opt_name in (("enabled", "agents_enabled"), ("interrupt_message", "agents_interrupt_message")):
        if isinstance(old_agents.get(key), bool):
            opts[opt_name] = old_agents[key]
    if isinstance(sub_m := old_agents.get("default_subagent_model"), str) and cd.is_valid_model_name(sub_m.strip()):
        opts["agents_default_subagent_model"] = sub_m.strip()
    if isinstance(sub_e := old_agents.get("default_subagent_reasoning_effort"), str) and (norm_e := sub_e.strip().lower()) in cd.CODEX_REASONING_EFFORTS:
        opts["agents_default_subagent_reasoning_effort"] = norm_e
    if _is_strict_int(raw_mt := old_agents.get("max_threads")) and raw_mt > 0:
        opts["agents_max_threads"] = raw_mt
    for key, opt_name in (("max_depth", "agents_max_depth"), ("job_max_runtime_seconds", "agents_job_max_runtime_seconds")):
        if _is_strict_int(val := old_agents.get(key)) and val > 0:
            opts[opt_name] = val
    if any(key not in cd.CODEX_AGENTS_SCALAR_KEYS for key in old_agents):
        stripped.append("agents.roles")
    return opts


def upgrade_codex_config_text(
    old_text: str | None, *, credentials_path: Path, old_env: Mapping[str, str], legacy: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Upgrade legacy Codex ``config.toml`` using the current gateway defaults."""
    raw_old_doc = parse_legacy_config("codex", old_text)
    old_doc, stripped = cd.normalize_config_with_report("codex", portable_codex(raw_old_doc) if legacy else raw_old_doc)
    old_provider = _extract_old_provider(old_doc)
    if isinstance(old_provider.get("base_url"), str) and is_loopback_url(old_provider["base_url"]):
        stripped.append("model_providers.base_url(loopback)")
    if old_provider.get("supports_websockets") is False:
        stripped.append("supports_websockets=false")

    if legacy:
        omitted = _nonportable_env_keys(old_env)
        old_env = {key: value for key, value in old_env.items() if key not in omitted}
    base_url, base_url_source = _resolve_codex_base_url_with_source(old_doc or None, credentials_path, old_env)
    model = cd.DEFAULT_CODEX_MODEL if legacy else _clean_model(
        old_doc.get("model"), _clean_model(old_env.get("CODEX_TG_MODEL"), cd.DEFAULT_CODEX_MODEL),
    )
    effort = _clean_enum(old_doc.get("model_reasoning_effort"), cd.CODEX_REASONING_EFFORTS, _clean_enum(old_env.get("CODEX_TG_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, cd.DEFAULT_CODEX_EFFORT))
    plan_effort = _clean_enum(old_doc.get("plan_mode_reasoning_effort"), cd.CODEX_REASONING_EFFORTS, _clean_enum(old_env.get("CODEX_TG_PLAN_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, effort))
    ctx_window, auto_compact = _extract_context_limits(old_doc, stripped)
    ws_raw, raw_name = old_provider.get("websocket_connect_timeout_ms"), old_provider.get("name")
    agent_opts = _extract_codex_agents_opts(old_doc, stripped)
    def _p_int(key: str, default: int) -> int:
        return val if _is_strict_int(val := old_provider.get(key)) and val >= 0 else default

    doc = tomlkit.parse(cd.render_codex_config(cd.CodexTemplateOptions(
        provider_id=cd.DEFAULT_CODEX_PROVIDER_ID,
        provider_name=raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else cd.DEFAULT_CODEX_PROVIDER_NAME,
        base_url=base_url, env_key=cd.DEFAULT_CODEX_ENV_KEY, model=model, effort=effort, plan_effort=plan_effort,
        reasoning_summary=_clean_enum(old_doc.get("model_reasoning_summary"), cd.CODEX_REASONING_SUMMARIES, cd.DEFAULT_CODEX_REASONING_SUMMARY),
        verbosity=_clean_enum(old_doc.get("model_verbosity"), cd.CODEX_VERBOSITY_LEVELS, cd.DEFAULT_CODEX_VERBOSITY),
        context_window=ctx_window, auto_compact_token_limit=auto_compact, approval_policy="never",
        sandbox_mode="read-only" if codex_read_only(old_doc) else "workspace-write",
        web_search=_clean_enum(old_doc.get("web_search"), cd.CODEX_WEB_SEARCH_MODES, "disabled"),
        supports_websockets=True if old_provider.get("supports_websockets") is True else None,
        websocket_connect_timeout_ms=ws_raw if _is_strict_int(ws_raw) and ws_raw >= 0 else None,
        request_max_retries=_p_int("request_max_retries", 4), stream_max_retries=_p_int("stream_max_retries", 5),
        stream_idle_timeout_ms=_p_int("stream_idle_timeout_ms", 300_000), **agent_opts,
    )))

    if isinstance(features := old_doc.get("features"), Mapping):
        for flag, enabled in features.items():
            if flag in cd.CODEX_STABLE_FEATURES and isinstance(enabled, bool):
                doc["features"][flag] = enabled
    stripped.extend(name for name in ("mcp_servers", "hooks", "notify", "shell_environment_policy", "plugins") if name in old_doc)

    if base_url_source == "login":
        doc["model_provider"] = "openai"
        doc.pop("model_providers", None)
    if errors := cd.validate_codex_config(doc.unwrap()):
        raise ValueError("Codex 配置升级校验失败：" + "；".join(errors))
    rendered = tomlkit.dumps(doc)
    return (rendered if rendered.endswith("\n") else rendered + "\n"), {
        "model": model, "effort": effort, "plan_effort": plan_effort, "has_base_url": base_url is not None,
        "requires_full_access_confirmation": legacy_full_access("codex", raw_old_doc),
        "base_url_source": base_url_source, "stripped": stripped, "preserved_agent_roles": [],
        "preserved_mcp_servers": [], "legacy_parse_error": False,
    }


def upgrade_claude_settings_text(
    old_text: str | None, *, old_env: Mapping[str, str], legacy: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Upgrade legacy Claude Code ``settings.json`` using the current gateway defaults."""
    raw_old_doc = parse_legacy_config("claude", old_text)
    old_doc, stripped = cd.normalize_config_with_report("claude", portable_claude(raw_old_doc) if legacy else raw_old_doc)
    model = cd.DEFAULT_CLAUDE_MODEL if legacy else _clean_model(
        old_doc.get("model"), _clean_model(old_env.get("CLAUDE_CODE_MODEL"), cd.DEFAULT_CLAUDE_MODEL),
    )
    effort = _clean_enum(
        old_doc.get("effortLevel"),
        cd.CLAUDE_EFFORT_LEVELS,
        _clean_enum(old_env.get("CLAUDE_CODE_EFFORT"), cd.CLAUDE_EFFORT_LEVELS, cd.DEFAULT_CLAUDE_EFFORT),
    )
    raw_lang = old_doc.get("language")
    language = raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else cd.DEFAULT_CLAUDE_LANGUAGE

    cleaned_ms: dict[str, dict[str, Any]] = {}
    if isinstance(raw_ms := old_doc.get("modelSettings"), Mapping):
        for model_name, cfg in raw_ms.items():
            if not isinstance(cfg, Mapping):
                continue
            if not cd.is_valid_model_name(model_name):
                continue
            nested = cfg.get("effortLevel")
            if isinstance(nested, str) and (norm := nested.strip().lower()) in cd.CLAUDE_EFFORT_LEVELS:
                cleaned_ms[model_name] = {"effortLevel": norm}
            elif "effortLevel" in cfg:
                stripped.append("modelSettings.*.effortLevel")

    stripped.extend(name for name in ("mcpServers", "hooks", "env", "apiKeyHelper") if name in old_doc)
    document = cd.build_claude_settings(cd.ClaudeTemplateOptions(
        model=model, effort=effort, language=language, default_permission_mode="dontAsk",
        model_settings=cleaned_ms or None,
    ))
    if legacy:
        document.update({key: False for key in cd.CLAUDE_BOOL_KEYS if old_doc.get(key) is False})
    document["permissions"].update(claude_restrictions(old_doc.get("permissions", {})))

    if errors := cd.validate_claude_settings(document):
        raise ValueError("Claude 配置升级校验失败：" + "；".join(errors))
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n", {
        "requires_full_access_confirmation": legacy_full_access("claude", raw_old_doc),
        "model": model, "effort": effort, "language": language, "stripped": stripped,
        "preserved_mcp_servers": [], "legacy_parse_error": False,
    }


def _atomic_write_preserving_symlink(path: Path, text: str, mode: int = 0o600) -> Path:
    target = path.resolve(strict=True) if path.is_symlink() else path
    atomic_write_bytes(target, text.encode("utf-8"), mode=mode)
    return target


def migrate_configurations(
    *, root: Path, codex_home: Path, env_file: Path, target_version: str, config_public_key: Path,
    env_output: Path | None = None, release_base_url: str | None = None,
    release_public_key: Path | None = None, extra_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate and atomically upgrade env, Codex ``config.toml``, and Claude ``settings.json``."""
    old_env = parse_env_file(env_file)
    credentials_path = root / "data" / "credentials.json"
    vault = Credentials(credentials_path)
    for engine, (flag, _, _) in _BINDINGS.items():
        if vault.current_ref(engine) and not vault.get(engine):
            old_env[flag] = "1"
    codex_cfg_path, claude_cfg_path = codex_home / "config.toml", root / "data" / "claude" / "settings.json"
    old_codex = read_config_text(codex_cfg_path)
    old_claude = read_config_text(claude_cfg_path)

    legacy = _service_account_migration(old_env, target_version)
    codex_text, codex_summary = upgrade_codex_config_text(
        old_codex, credentials_path=credentials_path, old_env=old_env, legacy=legacy,
    )
    claude_text, claude_summary = upgrade_claude_settings_text(old_claude, old_env=old_env, legacy=legacy)

    # Only repair an obsolete adapter URL when both sources identify the same
    # credential. A different revision's key remains bound to its own URL.
    if is_loopback_url(old_env.get("CODEX_TG_BASE_URL", "")) and credentials_path.is_file():
        active = vault.get("codex")
        if active.get("api_key") and active["api_key"] == old_env.get("CODEX_TG_API_KEY") and (
            upstream := _valid_remote_url(active.get("base_url"))
        ):
            old_env["CODEX_TG_BASE_URL"] = upstream
    env_text, stripped_env_keys = upgrade_env_content(
        old_env, target_version=target_version, config_public_key=config_public_key,
        release_base_url=release_base_url, release_public_key=release_public_key, extra_env=extra_env,
    )
    unbound = bool(_unbound_flags(old_env))
    # Production has a separate root-only snapshot. For the standalone, in-place
    # helper also preserve discarded inputs outside service-owned data and HOME.
    backup_dir = root / "backups"
    backups = {}
    for engine, path, rendered in (("codex", codex_cfg_path, codex_text), ("claude", claude_cfg_path, claude_text)):
        if backup := backup_replaced_config(engine, path, rendered, backup_dir):
            backups[engine] = str(backup)
    if stripped_env_keys and (env_output is None or env_output.resolve() == env_file.resolve()):
        backup_original(backup_dir, env_file.name, env_file.read_bytes())
    # A legacy CLI dotenv can also carry private routing, auth helpers or proxy keys.
    # Retire it as a whole. Never copy it from a personal HOME to a new account.
    dotenv = codex_home / ".env"
    dotenv_updated = bool(read_config_text(dotenv, staged=True))
    if dotenv_updated:
        backup_original(backup_dir, dotenv.name, dotenv.read_bytes())
    vault.ensure_exists()
    if env_output is not None:
        atomic_write_bytes(env_output, env_text.encode("utf-8"), mode=0o600)
        env_dest = env_output
    else:
        env_dest = _atomic_write_preserving_symlink(env_file, env_text, mode=0o600)
    _atomic_write_preserving_symlink(codex_cfg_path, codex_text, mode=0o600)
    _atomic_write_preserving_symlink(claude_cfg_path, claude_text, mode=0o600)
    if dotenv_updated:
        atomic_write_bytes(dotenv, b"", mode=0o600)
    return {
        "dotenv_written": dotenv_updated,
        "permission_backups": backups, "requires_full_access_confirmation": bool(backups),
        "requires_endpoint_confirmation": unbound,
        "target_version": target_version.strip(), "env_output": str(env_dest), "stripped_env_keys": stripped_env_keys,
        "codex_config_written": True, "claude_settings_written": True, "codex": codex_summary, "claude": claude_summary,
    }


def _read_non_sensitive_meta(env_file: Path) -> dict[str, str]:
    env = parse_env_file(env_file) if env_file.is_file() else {}
    return {
        "release_base_url": env.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/"),
        "release_public_key": env.get("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip() or "/etc/codex-tg-release.pub",
        "config_public_key": env.get("CODEX_TG_CONFIG_PUBLIC_KEY", "").strip() or "/etc/codex-tg-config.pub",
        "health_port": validated_host_limits(env).get("CODEX_TG_HEALTH_PORT", str(DEFAULT_PORT)),
        "database": env.get("CODEX_TG_DATABASE", "").strip() or "/opt/codex-tg/data/gateway.db",
        "version": env.get("CODEX_TG_VERSION", "").strip(),
        "telegram_api_base": env.get("CODEX_TG_TELEGRAM_API_BASE", "").strip().rstrip("/"),
        "allow_insecure_test_urls": env.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "").strip(),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m codex_tg.updater.migrate_helper")
    sub = parser.add_subparsers(dest="command", required=True)
    p_up = sub.add_parser("upgrade-configs")
    p_up.add_argument("--root", type=Path, default=Path("/opt/codex-tg"))
    p_up.add_argument("--codex-home", type=Path, default=Path("/var/lib/codex-tg/.codex"))
    p_up.add_argument("--env-file", type=Path, default=Path("/etc/codex-tg.env"))
    p_up.add_argument("--env-output", type=Path, default=None)
    p_up.add_argument("--target-version", required=True)
    p_up.add_argument("--config-public-key", type=Path, default=Path("/etc/codex-tg-config.pub"))
    p_up.add_argument("--release-base-url", default=None)
    p_up.add_argument("--release-public-key", type=Path, default=None)
    sub.add_parser("read-meta").add_argument("--env-file", type=Path, default=Path("/etc/codex-tg.env"))
    args = parser.parse_args(list(argv) if argv is not None else None)

    extra_secrets: list[str] = []
    creds_path: Path | None = None
    try:
        if args.command == "read-meta":
            print(json.dumps(_read_non_sensitive_meta(args.env_file), ensure_ascii=False))
            return 0
        creds_path = args.root / "data" / "credentials.json"
        if args.env_file.is_file():
            raw_env = parse_env_file(args.env_file)
            extra_secrets = [v for k, v in raw_env.items() if len(v) >= 6 and any(m in k.upper() for m in _SENSITIVE_MARKERS)]
        process_extra = {k: os.environ[k] for k in _TEST_ENV_KEYS if os.environ.get(k, "").strip()}
        summary = migrate_configurations(
            root=args.root, codex_home=args.codex_home, env_file=args.env_file, env_output=args.env_output,
            target_version=args.target_version, config_public_key=args.config_public_key,
            release_base_url=args.release_base_url, release_public_key=args.release_public_key,
            extra_env=process_extra or None,
        )
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(f"MIGRATE_HELPER_FAILED: {sanitize_detail(str(exc), credentials_path=creds_path, extra_secrets=extra_secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
