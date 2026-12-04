"""Lossless configuration upgrade helpers and CLI for in-place v2.4.x -> v3.x migration."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final, TypeGuard
from urllib.parse import urlsplit

import tomlkit

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

from .. import config_defaults as cd
from .io_ops import atomic_write_bytes, sanitize_detail

_ENV_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BARE_ENV_VAL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_./:-]+$")
_BARE_ENV_KEYS: Final[frozenset[str]] = frozenset({
    "CODEX_TG_RELEASE_PUBLIC_KEY", "CODEX_TG_CONFIG_PUBLIC_KEY", "CODEX_TG_DATABASE", "CODEX_TG_UPLOAD_DIR",
    "CODEX_TG_LOG_DIR", "CODEX_TG_UPLOAD_RETENTION_DAYS", "CODEX_TG_HEALTH_PORT", "CODEX_TG_MAX_UPLOAD_BYTES",
})
_DEPRECATED_ENV_EXACT: Final[frozenset[str]] = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "CODEX_TG_NETWORK_MODE", "CODEX_TG_TELEGRAM_NETWORK",
    "CODEX_TG_TELEGRAM_PROXY_KIND", "CODEX_TG_TELEGRAM_PROXY_URL", "CODEX_TG_ADAPTER_PORT", "TAVILY_API_KEY", "TAVILY_ENABLED",
})
_DEPRECATED_ENV_PREFIXES: Final[tuple[str, ...]] = ("MIHOMO_", "TAVILY_", "CODEX_TG_PROXY_", "CODEX_TG_TAVILY_")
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
    "CODEX_TG_MAX_UPLOAD_BYTES", "CODEX_TG_VERSION", "CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS",
)
_KNOWN_AGENT_SCALARS: Final[frozenset[str]] = frozenset({
    "enabled", "interrupt_message", "default_subagent_model", "default_subagent_reasoning_effort",
    "max_threads", "max_concurrent_threads_per_session", "max_depth", "job_max_runtime_seconds",
})


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_deprecated_env_key(key: str) -> bool:
    upper = key.strip().upper()
    return upper in _DEPRECATED_ENV_EXACT or upper.startswith(_DEPRECATED_ENV_PREFIXES)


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


def _parse_doc(raw_text: str | None, loader: Callable[[str], object]) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return {}, False
    try:
        loaded = loader(raw_text.lstrip("\ufeff"))
    except Exception:
        return {}, True
    return (loaded, False) if isinstance(loaded, dict) else ({}, True)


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


def upgrade_env_content(
    old_env: Mapping[str, str],
    *,
    target_version: str,
    config_public_key: Path,
    release_base_url: str | None = None,
    release_public_key: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[str, list[str]]:
    """Upgrade ``/etc/codex-tg.env`` preserving credentials and stripping deprecated keys."""
    if not (cleaned_version := target_version.strip()):
        raise ValueError("target_version must be non-empty")

    stripped_keys: list[str] = []
    values: dict[str, str] = {}
    for key, val in old_env.items():
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        if _is_deprecated_env_key(key):
            if key not in stripped_keys:
                stripped_keys.append(key)
        else:
            values[key] = str(val)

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
            if _ENV_KEY_RE.fullmatch(key) and not _is_deprecated_env_key(key) and str(val).strip():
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
        parsed = urlsplit(stripped)
        _ = parsed.port
    except ValueError:
        return None
    return stripped if parsed.scheme in {"http", "https"} and parsed.netloc and parsed.hostname and not is_loopback_url(stripped) else None


def _resolve_codex_base_url_with_source(
    old_doc: Mapping[str, Any] | None, credentials_path: Path, old_env: Mapping[str, str]
) -> tuple[str | None, str]:
    if isinstance(old_doc, Mapping) and isinstance(providers := old_doc.get("model_providers"), Mapping):
        for pid in (old_doc.get("model_provider"), cd.DEFAULT_CODEX_PROVIDER_ID):
            if isinstance(pid, str) and isinstance(providers.get(pid), Mapping) and (url := _valid_remote_url(providers[pid].get("base_url"))) is not None:
                return url, "config"

    if credentials_path.is_file():
        creds, _ = _parse_doc(credentials_path.read_text(encoding="utf-8-sig"), json.loads)
        if isinstance(versions := creds.get("versions"), dict):
            active = creds.get("active")
            if isinstance(active, dict) and isinstance(active.get("codex"), str):
                entry = versions.get(active["codex"])
                if isinstance(entry, dict) and (url := _valid_remote_url(entry.get("base_url"))) is not None:
                    return url, "credentials"
            for entry in reversed(list(versions.values())):
                if isinstance(entry, dict) and str(entry.get("engine") or "").strip().lower() == "codex" and (url := _valid_remote_url(entry.get("base_url"))) is not None:
                    return url, "credentials"

    env_url = _valid_remote_url(old_env.get("CODEX_TG_BASE_URL"))
    return (env_url, "env") if env_url is not None else (None, "none")


def resolve_upstream_codex_base_url(
    old_doc: Mapping[str, Any] | None, credentials_path: Path, old_env: Mapping[str, str]
) -> str | None:
    """Resolve real non-loopback upstream Codex ``base_url`` from config, credentials, or env."""
    return _resolve_codex_base_url_with_source(old_doc, credentials_path, old_env)[0]


def _sanitize_toml_value(value: object) -> Any:
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [item for item in (_sanitize_toml_value(x) for x in value) if item is not None]
    if isinstance(value, dict):
        return {str(k): s for k, v in value.items() if (s := _sanitize_toml_value(v)) is not None}
    return None


def _make_toml_table(mapping: Mapping[str, Any]) -> Any:
    tbl = tomlkit.table()
    for k, v in mapping.items():
        tbl.add(str(k), tomlkit.item(v))
    return tbl


def _is_valid_agent_role(role: Mapping[str, Any]) -> bool:
    desc, cfg_file = role.get("description"), role.get("config_file")
    if (desc is not None and (not isinstance(desc, str) or not desc.strip())) or (
        cfg_file is not None and (not isinstance(cfg_file, str) or not cfg_file.strip())
    ) or (desc is None and cfg_file is None):
        return False
    nicks = role.get("nickname_candidates")
    return nicks is None or (isinstance(nicks, list) and all(isinstance(x, str) and bool(x.strip()) for x in nicks))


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


def _extract_codex_agents_opts(old_doc: Mapping[str, Any], stripped: list[str]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    opts: dict[str, Any] = {}
    roles: dict[str, dict[str, Any]] = {}
    if not isinstance(old_agents := old_doc.get("agents"), Mapping):
        return opts, roles
    for key, opt_name in (("enabled", "agents_enabled"), ("interrupt_message", "agents_interrupt_message")):
        if isinstance(old_agents.get(key), bool):
            opts[opt_name] = old_agents[key]
    if isinstance(sub_m := old_agents.get("default_subagent_model"), str) and cd.is_valid_model_name(sub_m.strip()):
        opts["agents_default_subagent_model"] = sub_m.strip()
    if isinstance(sub_e := old_agents.get("default_subagent_reasoning_effort"), str) and (norm_e := sub_e.strip().lower()) in cd.CODEX_REASONING_EFFORTS:
        opts["agents_default_subagent_reasoning_effort"] = norm_e
    raw_mt, raw_mct = old_agents.get("max_threads"), old_agents.get("max_concurrent_threads_per_session")
    if (raw_mt is not None and raw_mct is not None) or (_is_strict_int(raw_mct) and raw_mct > 0 and not (_is_strict_int(raw_mt) and raw_mt > 0)):
        stripped.append("agents.max_concurrent_threads_per_session")
    if _is_strict_int(raw_mt) and raw_mt > 0:
        opts["agents_max_threads"] = raw_mt
    elif _is_strict_int(raw_mct) and raw_mct > 0:
        opts["agents_max_threads"] = raw_mct
    for key, opt_name in (("max_depth", "agents_max_depth"), ("job_max_runtime_seconds", "agents_job_max_runtime_seconds")):
        if _is_strict_int(val := old_agents.get(key)) and val > 0:
            opts[opt_name] = val
    for key, val in old_agents.items():
        if key not in _KNOWN_AGENT_SCALARS:
            if isinstance(val, Mapping) and _is_valid_agent_role(val) and isinstance(clean := _sanitize_toml_value(dict(val)), dict):
                roles[str(key)] = clean
            else:
                stripped.append(f"agents.{key}")
    return opts, roles


def upgrade_codex_config_text(old_text: str | None, *, credentials_path: Path, old_env: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    """Upgrade legacy Codex ``config.toml`` onto the authoritative v3.1.1 baseline."""
    old_doc, parse_error = _parse_doc(old_text, tomllib.loads)
    stripped: list[str] = []
    old_provider = _extract_old_provider(old_doc)
    if isinstance(old_provider.get("base_url"), str) and is_loopback_url(old_provider["base_url"]):
        stripped.append("model_providers.base_url(loopback)")
    if old_provider.get("supports_websockets") is False:
        stripped.append("supports_websockets=false")

    base_url, base_url_source = _resolve_codex_base_url_with_source(old_doc or None, credentials_path, old_env)
    model = _clean_model(old_doc.get("model"), _clean_model(old_env.get("CODEX_TG_MODEL"), cd.DEFAULT_CODEX_MODEL))
    effort = _clean_enum(old_doc.get("model_reasoning_effort"), cd.CODEX_REASONING_EFFORTS, _clean_enum(old_env.get("CODEX_TG_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, cd.DEFAULT_CODEX_EFFORT))
    plan_effort = _clean_enum(old_doc.get("plan_mode_reasoning_effort"), cd.CODEX_REASONING_EFFORTS, _clean_enum(old_env.get("CODEX_TG_PLAN_REASONING_EFFORT"), cd.CODEX_REASONING_EFFORTS, effort))
    ctx_window, auto_compact = _extract_context_limits(old_doc, stripped)
    ws_raw, raw_name = old_provider.get("websocket_connect_timeout_ms"), old_provider.get("name")
    agent_opts, agent_roles = _extract_codex_agents_opts(old_doc, stripped)
    def _p_int(key: str, default: int) -> int:
        return val if _is_strict_int(val := old_provider.get(key)) and val >= 0 else default

    doc = tomlkit.parse(cd.render_codex_config(cd.CodexTemplateOptions(
        provider_id=cd.DEFAULT_CODEX_PROVIDER_ID,
        provider_name=raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else cd.DEFAULT_CODEX_PROVIDER_NAME,
        base_url=base_url, env_key=cd.DEFAULT_CODEX_ENV_KEY, model=model, effort=effort, plan_effort=plan_effort,
        reasoning_summary=_clean_enum(old_doc.get("model_reasoning_summary"), cd.CODEX_REASONING_SUMMARIES, cd.DEFAULT_CODEX_REASONING_SUMMARY),
        verbosity=_clean_enum(old_doc.get("model_verbosity"), cd.CODEX_VERBOSITY_LEVELS, cd.DEFAULT_CODEX_VERBOSITY),
        context_window=ctx_window, auto_compact_token_limit=auto_compact, approval_policy="never",
        sandbox_mode="danger-full-access", web_search="live",
        supports_websockets=True if old_provider.get("supports_websockets") is True else None,
        websocket_connect_timeout_ms=ws_raw if _is_strict_int(ws_raw) and ws_raw >= 0 else None,
        request_max_retries=_p_int("request_max_retries", 4), stream_max_retries=_p_int("stream_max_retries", 5),
        stream_idle_timeout_ms=_p_int("stream_idle_timeout_ms", 300_000), **agent_opts,
    )))

    if isinstance(features_tbl := doc["features"], dict):
        for flag, enabled in (old_doc["features"].items() if isinstance(old_doc.get("features"), Mapping) else ()):
            if (name := str(flag)) in cd.CODEX_DEPRECATED_FEATURES:
                stripped.append(f"features.{name}")
            elif name in cd.CODEX_STABLE_FEATURES:
                features_tbl[name] = True
            elif isinstance(enabled, bool):
                features_tbl[name] = enabled
        for stable in cd.CODEX_STABLE_FEATURES:
            features_tbl[stable] = True

    if isinstance(agents_tbl := doc["agents"], dict):
        for role_name, role_cfg in agent_roles.items():
            agents_tbl[role_name] = _make_toml_table(role_cfg)

    preserved_mcp: list[str] = []
    if isinstance(old_doc.get("mcp_servers"), Mapping):
        mcp_super = tomlkit.table(is_super_table=True)
        for srv_name, srv_cfg in old_doc["mcp_servers"].items():
            if not (name := str(srv_name).strip()):
                continue
            if name.lower() == "tavily":
                stripped.append("mcp_servers.tavily")
            elif isinstance(srv_cfg, Mapping) and isinstance(clean := _sanitize_toml_value(dict(srv_cfg)), dict):
                mcp_super.add(name, _make_toml_table(clean))
                preserved_mcp.append(name)
        if preserved_mcp:
            doc.add(tomlkit.nl())
            doc.add("mcp_servers", mcp_super)

    if errors := cd.validate_codex_config(doc.unwrap()):
        raise ValueError("Codex 配置升级校验失败：" + "；".join(errors))
    rendered = tomlkit.dumps(doc)
    return (rendered if rendered.endswith("\n") else rendered + "\n"), {
        "model": model, "effort": effort, "plan_effort": plan_effort, "has_base_url": base_url is not None,
        "base_url_source": base_url_source, "stripped": stripped, "preserved_agent_roles": sorted(agent_roles),
        "preserved_mcp_servers": preserved_mcp, "legacy_parse_error": parse_error,
    }


def upgrade_claude_settings_text(
    old_text: str | None, *, old_env: Mapping[str, str]
) -> tuple[str, dict[str, Any]]:
    """Upgrade legacy Claude Code ``settings.json`` onto the authoritative v3.1.1 baseline."""
    old_doc, parse_error = _parse_doc(old_text, json.loads)
    stripped: list[str] = []
    model = _clean_model(old_doc.get("model"), _clean_model(old_env.get("CLAUDE_CODE_MODEL"), cd.DEFAULT_CLAUDE_MODEL))
    raw_ms = old_doc.get("modelSettings")
    legacy_ms_effort = raw_ms.get("effortLevel") if isinstance(raw_ms, Mapping) else None
    effort = _clean_enum(
        old_doc.get("effortLevel"), cd.CLAUDE_EFFORT_LEVELS,
        _clean_enum(legacy_ms_effort, cd.CLAUDE_EFFORT_LEVELS, _clean_enum(old_env.get("CLAUDE_CODE_EFFORT"), cd.CLAUDE_EFFORT_LEVELS, cd.DEFAULT_CLAUDE_EFFORT)),
    )
    if legacy_ms_effort is not None:
        stripped.append("modelSettings.effortLevel")
    raw_lang = old_doc.get("language")
    language = raw_lang.strip() if isinstance(raw_lang, str) and raw_lang.strip() else cd.DEFAULT_CLAUDE_LANGUAGE

    cleaned_ms: dict[str, dict[str, Any]] = {}
    if isinstance(raw_ms, Mapping):
        for model_name, cfg in raw_ms.items():
            if model_name == "effortLevel" or not isinstance(cfg, Mapping):
                continue
            entry = {k: v for k, v in cfg.items() if k != "maxEffortLevel"}
            if "effortLevel" in entry:
                nested = entry["effortLevel"]
                if isinstance(nested, str) and (norm := nested.strip().lower()) in cd.CLAUDE_EFFORT_LEVELS:
                    entry["effortLevel"] = norm
                else:
                    entry.pop("effortLevel", None)
                    stripped.append(f"modelSettings.{model_name}.effortLevel")
            if entry:
                cleaned_ms[str(model_name)] = entry

    cleaned_mcp: dict[str, dict[str, Any]] = {}
    if isinstance(old_doc.get("mcpServers"), Mapping):
        for srv_name, srv_cfg in old_doc["mcpServers"].items():
            if not (name := str(srv_name).strip()):
                continue
            if name.lower() == "tavily":
                stripped.append("mcpServers.tavily")
            elif isinstance(srv_cfg, Mapping):
                cleaned_mcp[name] = dict(srv_cfg)

    document = cd.build_claude_settings(cd.ClaudeTemplateOptions(
        model=model, effort=effort, language=language, default_permission_mode="bypassPermissions",
        auto_compact_enabled=True, auto_memory_enabled=True, file_checkpointing_enabled=True,
        show_thinking_summaries=True, model_settings=cleaned_ms or None, mcp_servers=cleaned_mcp or None,
    ))
    if isinstance(old_doc.get("permissions"), Mapping):
        for list_key in ("allow", "deny", "ask"):
            if isinstance(items := old_doc["permissions"].get(list_key), list) and all(isinstance(x, str) for x in items):
                document["permissions"][list_key] = list(items)
    if isinstance(old_doc.get("hooks"), Mapping):
        document["hooks"] = dict(old_doc["hooks"])
    if isinstance(old_doc.get("disableAllHooks"), bool):
        document["disableAllHooks"] = old_doc["disableAllHooks"]

    if errors := cd.validate_claude_settings(document):
        raise ValueError("Claude 配置升级校验失败：" + "；".join(errors))
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n", {
        "model": model, "effort": effort, "language": language, "stripped": stripped,
        "preserved_mcp_servers": sorted(cleaned_mcp), "legacy_parse_error": parse_error,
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
    codex_cfg_path, claude_cfg_path = codex_home / "config.toml", root / "data" / "claude" / "settings.json"
    old_codex = codex_cfg_path.read_text(encoding="utf-8-sig") if codex_cfg_path.is_file() else None
    old_claude = claude_cfg_path.read_text(encoding="utf-8-sig") if claude_cfg_path.is_file() else None

    codex_text, codex_summary = upgrade_codex_config_text(old_codex, credentials_path=credentials_path, old_env=old_env)
    claude_text, claude_summary = upgrade_claude_settings_text(old_claude, old_env=old_env)

    merged_extra: dict[str, str] = dict(extra_env) if extra_env else {}
    if (old_env_base := old_env.get("CODEX_TG_BASE_URL", "").strip()) and is_loopback_url(old_env_base):
        resolved_doc, _ = _parse_doc(codex_text, tomllib.loads)
        if (resolved_url := resolve_upstream_codex_base_url(resolved_doc, credentials_path, old_env)) is not None:
            merged_extra.setdefault("CODEX_TG_BASE_URL", resolved_url)

    env_text, stripped_env_keys = upgrade_env_content(
        old_env, target_version=target_version, config_public_key=config_public_key,
        release_base_url=release_base_url, release_public_key=release_public_key, extra_env=merged_extra or None,
    )
    if env_output is not None:
        atomic_write_bytes(env_output, env_text.encode("utf-8"), mode=0o600)
        env_dest = env_output
    else:
        env_dest = _atomic_write_preserving_symlink(env_file, env_text, mode=0o600)
    _atomic_write_preserving_symlink(codex_cfg_path, codex_text, mode=0o600)
    _atomic_write_preserving_symlink(claude_cfg_path, claude_text, mode=0o600)
    return {
        "target_version": target_version.strip(), "env_output": str(env_dest), "stripped_env_keys": stripped_env_keys,
        "codex_config_written": True, "claude_settings_written": True, "codex": codex_summary, "claude": claude_summary,
    }


def _read_non_sensitive_meta(env_file: Path) -> dict[str, str]:
    env = parse_env_file(env_file) if env_file.is_file() else {}
    return {
        "release_base_url": env.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/"),
        "release_public_key": env.get("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip() or "/etc/codex-tg-release.pub",
        "config_public_key": env.get("CODEX_TG_CONFIG_PUBLIC_KEY", "").strip() or "/etc/codex-tg-config.pub",
        "health_port": env.get("CODEX_TG_HEALTH_PORT", "").strip() or "17654",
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
    p_up.add_argument("--codex-home", type=Path, default=Path("/root/.codex"))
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
