"""Codex SDK provider, transport and tool configuration."""
from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

from openai_codex import CodexConfig

from ..config_defaults import (
    DEFAULT_CODEX_PROVIDER_ID,
    codex_catalog_url,
)
from ..credentials import clean_environment
from ._codex_runtime import (
    CodexEngineConfig,
)


def _extract_provider_ws_from_override(override: str, provider_id: str) -> bool | None:
    """Parse one Codex ``-c`` override for ``model_providers.<provider_id>.supports_websockets``."""
    stripped = override.strip()
    if not stripped:
        return None
    try:
        parsed: object = tomllib.loads(stripped)
    except (tomllib.TOMLDecodeError, UnicodeError):
        key_part, sep, val_part = stripped.partition("=")
        if not sep:
            return None
        normalized_key = "".join(key_part.split()).replace('"', "").replace("'", "")
        if normalized_key != f"model_providers.{provider_id}.supports_websockets":
            return None
        lowered_val = val_part.strip().lower()
        if lowered_val == "true":
            return True
        if lowered_val == "false":
            return False
        return None

    if not isinstance(parsed, dict):
        return None
    providers = parsed.get("model_providers")
    if not isinstance(providers, dict):
        return None
    provider_cfg = providers.get(provider_id)
    if not isinstance(provider_cfg, dict):
        return None
    ws_val = provider_cfg.get("supports_websockets")
    return ws_val if isinstance(ws_val, bool) else None


def _provider_tables(config: CodexEngineConfig) -> tuple[dict[str, object], str | None]:
    if config.codex_home is None:
        return {}, None
    try:
        parsed = tomllib.loads((config.codex_home / "config.toml").read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError):
        return {}, None
    providers = parsed.get("model_providers")
    default = parsed.get("model_provider")
    return (providers if isinstance(providers, dict) else {}, default.strip() if isinstance(default, str) else None)


def _resolve_websockets_enabled(config: CodexEngineConfig) -> bool:
    """Resolve effective ``supports_websockets`` for ``config.provider_id`` (True only when explicit)."""
    provider_id = config.runtime_provider_id or config.provider_id.strip() or DEFAULT_CODEX_PROVIDER_ID

    override_setting: bool | None = None
    for extra in config.extra_config_overrides:
        candidate = _extract_provider_ws_from_override(extra, provider_id)
        if candidate is not None:
            override_setting = candidate
    if override_setting is not None:
        return override_setting

    providers, default = _provider_tables(config)
    provider = providers.get(provider_id)
    if provider is None and not config.endpoint_base_url and default:
        provider = providers.get(default)
    return isinstance(provider, dict) and provider.get("supports_websockets") is True


def build_sdk_config(config: CodexEngineConfig) -> CodexConfig:
    """Build a clean :class:`CodexConfig` respecting config.toml transport settings and injecting MCP."""
    env = clean_environment()
    if config.codex_home is not None:
        env["CODEX_HOME"] = str(config.codex_home)
    if config.endpoint_api_key:
        env[config.provider_env_key] = config.endpoint_api_key
    if config.endpoint_base_url:
        env["CODEX_TG_BASE_URL"] = config.endpoint_base_url

    overrides: list[str] = []
    provider_id = config.provider_id.strip() or DEFAULT_CODEX_PROVIDER_ID
    config.runtime_provider_id = None
    if config.endpoint_base_url:
        providers, _ = _provider_tables(config)
        table = providers.get(provider_id)
        saved = table if isinstance(table, dict) else {}
        base = config.endpoint_base_url.rstrip("/")
        same_endpoint = str(saved.get("base_url", "")).strip().rstrip("/") == base
        explicit = saved.get("model_catalog_url")
        catalog = codex_catalog_url(base, explicit if same_endpoint else None)
        # CLI overrides merge keys, so use an unused table when stale keys cannot be removed.
        relay_fields = ("http_headers", "env_http_headers", "experimental_bearer_token", "query_params")
        if (explicit is not None and explicit != catalog) or (not same_endpoint and any(k in saved for k in relay_fields)):
            prefix = provider_id + "_runtime"
            provider_id = prefix
            suffix = 1
            while provider_id in providers:
                provider_id = f"{prefix}_{suffix}"
                suffix += 1
        if provider_id != config.provider_id:
            config.runtime_provider_id = provider_id
        # Startup discovery precedes thread_start and must use the same endpoint as the thread.
        overrides.append(f"model_provider={json.dumps(provider_id)}")
        provider_settings: dict[str, object] = {
            "name": config.provider_name,
            "base_url": config.endpoint_base_url,
            "env_key": config.provider_env_key,
            "wire_api": "responses",
            "requires_openai_auth": False,
        }
        if catalog:
            provider_settings["model_catalog_url"] = catalog
        for key, value in provider_settings.items():
            overrides.append(
                f"model_providers.{provider_id}.{key}={json.dumps(value)}"
            )

    if config.delivery_mcp is not None and config.delivery_mcp.get("command"):
        delivery = config.delivery_mcp
        command = str(delivery["command"])
        raw_args = delivery.get("args", ())
        args_list = (
            [str(arg) for arg in raw_args]
            if isinstance(raw_args, Sequence) and not isinstance(raw_args, str | bytes)
            else []
        )
        required = bool(delivery.get("required", False))
        timeout_sec = int(delivery.get("tool_timeout_sec", 120))
        overrides.extend(
            [
                f"mcp_servers.telegram.command={json.dumps(command)}",
                f"mcp_servers.telegram.args={json.dumps(args_list)}",
                f"mcp_servers.telegram.required={json.dumps(required)}",
                f"mcp_servers.telegram.tool_timeout_sec={timeout_sec}",
            ]
        )
        raw_env = delivery.get("env")
        if isinstance(raw_env, Mapping):
            for env_key, env_value in raw_env.items():
                overrides.append(
                    f"mcp_servers.telegram.env.{env_key}={json.dumps(str(env_value))}"
                )

    if config.auto_compact_token_limit is not None:
        overrides.append(
            f"model_auto_compact_token_limit={int(config.auto_compact_token_limit)}"
        )

    overrides.extend(config.extra_config_overrides)

    return CodexConfig(
        codex_bin=config.codex_bin,
        cwd=config.default_cwd,
        env=env,
        config_overrides=tuple(overrides),
    )
