"""Codex SDK provider, transport and tool configuration."""
from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

from codex_cli_bin import bundled_codex_path, bundled_path_dir
from openai_codex import CodexConfig, Sandbox

from ..config_defaults import (
    DEFAULT_CODEX_ENV_KEY,
    DEFAULT_CODEX_PROVIDER_ID,
    codex_catalog_url,
)
from ..config_files import backup_legacy_permissions, config_target
from ..credentials import clean_environment, execution_mode, normalized_endpoint
from ._codex_runtime import (
    CodexEngineConfig,
    execution_sandbox,
)

# Keep the app-server provider key and MCP token out of shell tools. Codex
# 0.173.0 applies local `set` entries after excludes, then applies includes.
# Pin include_only as an array even in full mode. The alternative filters
# table merges with lower-layer wildcard includes on this pinned runtime.
# Avoid login profiles and snapshots restoring the original environment.
_SHELL_VARIABLES = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "SHELL",
    "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
)
_SHELL_EXCLUSIONS = ("*TOKEN*", "*KEY*", "*SECRET*", "CODEX_TG_*", "OPENAI_*", "ANTHROPIC_*")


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


def _check_local_routing(config: CodexEngineConfig, overrides: list[str]) -> None:
    """Deny ambiguous login routing and disable inherited tools before app-server startup."""
    if config.codex_home is None:
        return
    dotenv = config.codex_home / ".env"
    if dotenv.exists():
        for line in config_target(dotenv).read_text(encoding="utf-8-sig").splitlines():
            name = re.sub(r"^export\s+", "", line.strip()).partition("=")[0].strip().upper()
            if name in {
                "OPENAI_BASE_URL", "OPENAI_API_BASE", "CHATGPT_BASE_URL", "OPENAI_API_KEY",
                "CODEX_API_KEY", "CODEX_TG_API_KEY", "CODEX_HOME", "CODEX_AUTH_TOKEN",
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
            }:
                raise ValueError("Remove legacy credentials and routing from the service CODEX_HOME/.env")
    path = config.codex_home / "config.toml"
    if not path.is_file():
        return
    path = config_target(path)
    doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    backup_legacy_permissions("codex", path)
    providers = doc.get("model_providers", {})
    if config.endpoint_auth == "login" and (
        any(name in doc for name in ("openai_base_url", "chatgpt_base_url", "profile", "profiles"))
        or isinstance(providers, dict) and "openai" in providers
    ):
        raise ValueError("Remove custom URL and profile overrides from the service CODEX_HOME before CLI login")
    if execution_mode() == "full":
        return
    if (
        any(doc.get(key) for key in ("hooks", "notify", "plugins", "profile"))
        or doc.get("default_permissions") not in (None, ":read-only", ":workspace")
    ):
        raise ValueError("Review local Codex hooks, plugins and permission profiles before unattended execution")
    if isinstance(servers := doc.get("mcp_servers"), dict):
        for name in servers:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name == "telegram":
                raise ValueError("Remove conflicting local MCP settings from the service CODEX_HOME")
            overrides.append(f"mcp_servers.{name}.enabled=false")


def build_sdk_config(config: CodexEngineConfig, *, read_only: bool = False) -> CodexConfig:
    """Build a clean :class:`CodexConfig` respecting config.toml transport settings and injecting MCP."""
    env = clean_environment()
    if config.codex_home is not None:
        env["CODEX_HOME"] = str(config.codex_home)
    overrides: list[str] = []
    _check_local_routing(config, overrides)
    provider_id = config.provider_id.strip() or DEFAULT_CODEX_PROVIDER_ID
    if not re.fullmatch(r"[A-Za-z0-9_-]+", provider_id) or config.provider_env_key != DEFAULT_CODEX_ENV_KEY:
        raise ValueError("Invalid Gateway provider or credential binding")
    config.runtime_provider_id = None
    if config.endpoint_auth == "login":
        normalized_endpoint("codex", config.endpoint_base_url or "", config.endpoint_api_key or "", "login")
        overrides.extend(['model_provider="openai"', 'forced_login_method="chatgpt"'])
    elif config.endpoint_base_url or config.endpoint_api_key:
        endpoint = normalized_endpoint("codex", config.endpoint_base_url or "", config.endpoint_api_key or "", config.endpoint_auth)
        env[DEFAULT_CODEX_ENV_KEY] = endpoint["api_key"]
        providers, _ = _provider_tables(config)
        table = providers.get(provider_id)
        saved = table if isinstance(table, dict) else {}
        base = endpoint["base_url"]
        same_endpoint = str(saved.get("base_url", "")).strip().rstrip("/") == base
        explicit = saved.get("model_catalog_url")
        catalog = codex_catalog_url(base, explicit if same_endpoint else None)
        # CLI overrides merge keys, so use an unused table when stale keys cannot be removed.
        relay_fields = ("http_headers", "env_http_headers", "experimental_bearer_token", "query_params", "auth", "gateway_oauth")
        if (explicit is not None and explicit != catalog) or any(k in saved for k in relay_fields):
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
            "base_url": base,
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
                if env_key == "CODEX_TG_DELIVERY_TOKEN":
                    env[env_key] = str(env_value)
                    overrides.append('mcp_servers.telegram.env_vars=["CODEX_TG_DELIVERY_TOKEN"]')
                elif re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", str(env_key)):
                    overrides.append(f"mcp_servers.telegram.env.{env_key}={json.dumps(str(env_value))}")

    if config.auto_compact_token_limit is not None:
        overrides.append(
            f"model_auto_compact_token_limit={int(config.auto_compact_token_limit)}"
        )

    for extra in config.extra_config_overrides:
        if not extra.strip():
            continue
        if not re.fullmatch(r"model_providers\.[A-Za-z0-9_-]+\.supports_websockets=(true|false)", extra):
            raise ValueError("Unsupported Codex runtime override")
        overrides.append(extra)

    sandbox = Sandbox.read_only if read_only else execution_sandbox(config)
    mode = "danger-full-access" if sandbox is Sandbox.full_access else sandbox.value
    overrides.extend([
        'approval_policy="never"', f'sandbox_mode="{mode}"',
        'shell_environment_policy.inherit="core"',
        'shell_environment_policy.ignore_default_excludes=false',
        'shell_environment_policy.experimental_use_profile=false',
        f"shell_environment_policy.include_only={json.dumps(_SHELL_VARIABLES)}",
        f"shell_environment_policy.exclude={json.dumps(_SHELL_EXCLUSIONS)}",
        'allow_login_shell=false', 'features.shell_snapshot=false',
        'analytics.enabled=false', 'web_search="disabled"',
    ])
    if sandbox is Sandbox.workspace_write:
        overrides.extend([
            'sandbox_workspace_write.writable_roots=[]', 'sandbox_workspace_write.network_access=false',
            'sandbox_workspace_write.exclude_slash_tmp=true', 'sandbox_workspace_write.exclude_tmpdir_env_var=true',
        ])
    executable = config.codex_bin or str(bundled_codex_path())
    if not config.codex_bin and (path_dir := bundled_path_dir()) is not None:
        env["PATH"] = os.pathsep.join(filter(None, (str(path_dir), env.get("PATH"))))
    launch_args = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_codex_launch.py").resolve()),
                   json.dumps(sorted(env)), executable]
    for override in overrides:
        launch_args.extend(("--config", override))
    launch_args.extend(("app-server", "--listen", "stdio://"))
    return CodexConfig(
        launch_args_override=tuple(launch_args),
        codex_bin=config.codex_bin,
        cwd=config.default_cwd,
        env=env,
        config_overrides=tuple(overrides),
    )
