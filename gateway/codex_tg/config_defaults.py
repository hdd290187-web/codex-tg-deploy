"""Single authoritative default configuration templates and validators.

This module is the sole source of truth for Codex (0.173.0+) ``config.toml``
and Claude Code (2.1.332+) ``settings.json`` default templates, structural
validators, and CLI export/validation helpers shared by the Gateway,
Deployment Center, and installer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, TypeGuard
from urllib.parse import urlsplit

import tomlkit

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

EngineName = Literal["codex", "claude"]

CODEX_BASELINE_VERSION: Final[str] = "0.173.0"
CLAUDE_BASELINE_VERSION: Final[str] = "2.1.332"

DEFAULT_CODEX_PROVIDER_ID: Final[str] = "codex_tg"
DEFAULT_CODEX_PROVIDER_NAME: Final[str] = "Codex TG Relay"
DEFAULT_CODEX_BASE_URL: Final[str] = "https://api.openai.com/v1"
DEFAULT_CODEX_ENV_KEY: Final[str] = "CODEX_TG_API_KEY"
DEFAULT_CODEX_MODEL: Final[str] = "gpt-5.6-sol"
DEFAULT_CODEX_EFFORT: Final[str] = "xhigh"
DEFAULT_CODEX_CONTEXT_WINDOW: Final[int] = 1_050_000
DEFAULT_CODEX_AUTO_COMPACT_TOKEN_LIMIT: Final[int] = 850_000

DEFAULT_CLAUDE_MODEL: Final[str] = "sonnet"
DEFAULT_CLAUDE_EFFORT: Final[str] = "high"
DEFAULT_CLAUDE_LANGUAGE: Final[str] = "chinese"

CODEX_REASONING_EFFORTS: Final[tuple[str, ...]] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)
CODEX_REASONING_SUMMARIES: Final[tuple[str, ...]] = (
    "auto",
    "concise",
    "detailed",
    "none",
)
CODEX_VERBOSITY_LEVELS: Final[tuple[str, ...]] = ("low", "medium", "high")
CODEX_APPROVAL_POLICIES: Final[tuple[str, ...]] = ("on-failure", "on-request", "never")
CODEX_SANDBOX_MODES: Final[tuple[str, ...]] = (
    "read-only",
    "workspace-write",
    "danger-full-access",
)
CODEX_WEB_SEARCH_MODES: Final[tuple[str, ...]] = (
    "disabled",
    "cached",
    "indexed",
    "live",
)
CODEX_STABLE_FEATURES: Final[tuple[str, ...]] = (
    "goals",
    "memories",
    "multi_agent_v2",
    "plugins",
    "skill_search",
    "hooks",
)
CODEX_DEPRECATED_FEATURES: Final[frozenset[str]] = frozenset({"multi_agent"})
CODEX_AGENTS_SCALAR_KEYS: Final[frozenset[str]] = frozenset(
    {
        "enabled",
        "max_threads",
        "max_concurrent_threads_per_session",
        "max_depth",
        "job_max_runtime_seconds",
    }
)
CODEX_PROVIDER_NON_NEGATIVE_INT_KEYS: Final[tuple[str, ...]] = (
    "websocket_connect_timeout_ms",
    "request_max_retries",
    "stream_max_retries",
    "stream_idle_timeout_ms",
)

CLAUDE_EFFORT_LEVELS: Final[tuple[str, ...]] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
CLAUDE_PERMISSION_MODES: Final[tuple[str, ...]] = (
    "default",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
    "delegate",
    "manual",
)
CLAUDE_BOOL_KEYS: Final[tuple[str, ...]] = (
    "autoCompactEnabled",
    "autoMemoryEnabled",
    "fileCheckpointingEnabled",
    "showThinkingSummaries",
)


def _is_strict_int(value: object) -> TypeGuard[int]:
    """Return True only for genuine ints, excluding bools (which subclass int)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_http_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    parsed = urlsplit(stripped)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


@dataclass(frozen=True, slots=True)
class CodexTemplateOptions:
    """Parameterizable options for building a Codex ``config.toml``."""

    provider_id: str = DEFAULT_CODEX_PROVIDER_ID
    provider_name: str = DEFAULT_CODEX_PROVIDER_NAME
    base_url: str = DEFAULT_CODEX_BASE_URL
    env_key: str = DEFAULT_CODEX_ENV_KEY
    model: str = DEFAULT_CODEX_MODEL
    effort: str = DEFAULT_CODEX_EFFORT
    plan_effort: str | None = None
    reasoning_summary: str = "detailed"
    verbosity: str = "high"
    context_window: int = DEFAULT_CODEX_CONTEXT_WINDOW
    auto_compact_token_limit: int = DEFAULT_CODEX_AUTO_COMPACT_TOKEN_LIMIT
    approval_policy: str = "never"
    sandbox_mode: str = "danger-full-access"
    web_search: str = "live"
    websocket_connect_timeout_ms: int = 15_000
    request_max_retries: int = 4
    stream_max_retries: int = 5
    stream_idle_timeout_ms: int = 300_000
    agents_enabled: bool = True
    agents_max_threads: int = 6
    agents_max_depth: int | None = None
    agents_job_max_runtime_seconds: int = 1_800


@dataclass(frozen=True, slots=True)
class ClaudeTemplateOptions:
    """Parameterizable options for building a Claude Code ``settings.json``."""

    model: str = DEFAULT_CLAUDE_MODEL
    effort: str = DEFAULT_CLAUDE_EFFORT
    language: str = DEFAULT_CLAUDE_LANGUAGE
    default_permission_mode: str = "bypassPermissions"
    auto_compact_enabled: bool = True
    auto_memory_enabled: bool = True
    file_checkpointing_enabled: bool = True
    show_thinking_summaries: bool = True
    model_settings: Mapping[str, Mapping[str, Any]] | None = None
    mcp_servers: Mapping[str, Mapping[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """Structured result for validating a configuration text document."""

    engine: EngineName
    valid: bool
    errors: tuple[str, ...]
    baseline_version: str


def build_codex_config(options: CodexTemplateOptions | None = None) -> dict[str, Any]:
    """Build and validate a Codex 0.173.0 configuration dictionary."""
    opts = options or CodexTemplateOptions()
    plan_effort = opts.plan_effort if opts.plan_effort is not None else opts.effort

    agents_table: dict[str, Any] = {
        "enabled": opts.agents_enabled,
        "max_threads": opts.agents_max_threads,
        "job_max_runtime_seconds": opts.agents_job_max_runtime_seconds,
    }
    if opts.agents_max_depth is not None:
        agents_table["max_depth"] = opts.agents_max_depth

    document: dict[str, Any] = {
        "model_provider": opts.provider_id,
        "model": opts.model,
        "model_reasoning_effort": opts.effort,
        "plan_mode_reasoning_effort": plan_effort,
        "model_reasoning_summary": opts.reasoning_summary,
        "model_verbosity": opts.verbosity,
        "model_context_window": opts.context_window,
        "model_auto_compact_token_limit": opts.auto_compact_token_limit,
        "approval_policy": opts.approval_policy,
        "sandbox_mode": opts.sandbox_mode,
        "web_search": opts.web_search,
        "features": {feature: True for feature in CODEX_STABLE_FEATURES},
        "agents": agents_table,
        "model_providers": {
            opts.provider_id: {
                "name": opts.provider_name,
                "base_url": opts.base_url,
                "env_key": opts.env_key,
                "wire_api": "responses",
                "requires_openai_auth": False,
                "supports_websockets": True,
                "websocket_connect_timeout_ms": opts.websocket_connect_timeout_ms,
                "request_max_retries": opts.request_max_retries,
                "stream_max_retries": opts.stream_max_retries,
                "stream_idle_timeout_ms": opts.stream_idle_timeout_ms,
            }
        },
    }
    errors = validate_codex_config(document)
    if errors:
        raise ValueError("Invalid CodexTemplateOptions: " + "; ".join(errors))
    return document


def render_codex_config(options: CodexTemplateOptions | None = None) -> str:
    """Render a canonical Codex ``config.toml`` string using tomlkit."""
    data = build_codex_config(options)
    doc = tomlkit.document()

    top_level_keys = (
        "model_provider",
        "model",
        "model_reasoning_effort",
        "plan_mode_reasoning_effort",
        "model_reasoning_summary",
        "model_verbosity",
        "model_context_window",
        "model_auto_compact_token_limit",
        "approval_policy",
        "sandbox_mode",
        "web_search",
    )
    for key in top_level_keys:
        doc.add(key, data[key])

    doc.add(tomlkit.nl())
    features_tbl = tomlkit.table()
    for feature, enabled in data["features"].items():
        features_tbl.add(feature, enabled)
    doc.add("features", features_tbl)

    doc.add(tomlkit.nl())
    agents_tbl = tomlkit.table()
    for key, value in data["agents"].items():
        agents_tbl.add(key, value)
    doc.add("agents", agents_tbl)

    doc.add(tomlkit.nl())
    providers_super = tomlkit.table(is_super_table=True)
    for provider_id, provider_cfg in data["model_providers"].items():
        provider_tbl = tomlkit.table()
        for key, value in provider_cfg.items():
            provider_tbl.add(key, value)
        providers_super.add(provider_id, provider_tbl)
    doc.add("model_providers", providers_super)

    rendered = tomlkit.dumps(doc)
    return rendered if rendered.endswith("\n") else rendered + "\n"


def build_claude_settings(options: ClaudeTemplateOptions | None = None) -> dict[str, Any]:
    """Build and validate a Claude Code 2.1.332 settings dictionary."""
    opts = options or ClaudeTemplateOptions()
    model_settings: dict[str, dict[str, Any]] = {}
    if opts.model_settings is not None:
        for model_name, cfg in opts.model_settings.items():
            model_settings[str(model_name)] = dict(cfg)

    mcp_servers: dict[str, dict[str, Any]] = {}
    if opts.mcp_servers is not None:
        for server_name, cfg in opts.mcp_servers.items():
            mcp_servers[str(server_name)] = dict(cfg)

    document: dict[str, Any] = {
        "model": opts.model,
        "effortLevel": opts.effort,
        "language": opts.language,
        "autoCompactEnabled": opts.auto_compact_enabled,
        "autoMemoryEnabled": opts.auto_memory_enabled,
        "fileCheckpointingEnabled": opts.file_checkpointing_enabled,
        "showThinkingSummaries": opts.show_thinking_summaries,
        "permissions": {
            "defaultMode": opts.default_permission_mode,
        },
        "modelSettings": model_settings,
        "mcpServers": mcp_servers,
    }
    errors = validate_claude_settings(document)
    if errors:
        raise ValueError("Invalid ClaudeTemplateOptions: " + "; ".join(errors))
    return document


def render_claude_settings(options: ClaudeTemplateOptions | None = None) -> str:
    """Render a canonical Claude Code ``settings.json`` string."""
    data = build_claude_settings(options)
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def render_default_template(engine: str) -> str:
    """Render the default template for ``codex`` or ``claude``."""
    if engine == "codex":
        return render_codex_config()
    if engine == "claude":
        return render_claude_settings()
    raise ValueError(f"Unsupported engine: {engine!r} (expected 'codex' or 'claude')")


def _validate_codex_provider(provider_id: str, provider: object, errors: list[str]) -> None:
    if not isinstance(provider, dict):
        errors.append(f"model_providers.{provider_id} 必须是对象")
        return

    name = provider.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append(f"provider {provider_id} 缺少非空 name")

    wire_api = provider.get("wire_api", "responses")
    if wire_api != "responses":
        errors.append(f"provider {provider_id} 的 wire_api 必须为 'responses'")

    base_url = provider.get("base_url")
    if not _is_valid_http_url(base_url):
        errors.append(f"provider {provider_id} 的 base_url 无效")

    env_key = provider.get("env_key")
    if env_key is not None and (not isinstance(env_key, str) or not env_key.strip()):
        errors.append(f"provider {provider_id} 的 env_key 必须是非空字符串")

    requires_auth = provider.get("requires_openai_auth")
    if requires_auth is not None and not isinstance(requires_auth, bool):
        errors.append(f"provider {provider_id} 的 requires_openai_auth 必须是布尔值")

    if "supports_websockets" not in provider:
        errors.append(
            f"provider {provider_id} 必须显式设置 supports_websockets = true"
            f"（Codex {CODEX_BASELINE_VERSION} 对自定义 provider 默认关闭 WebSocket）"
        )
    else:
        supports_ws = provider["supports_websockets"]
        if not isinstance(supports_ws, bool):
            errors.append(f"provider {provider_id} 的 supports_websockets 必须是布尔值")
        elif supports_ws is False:
            errors.append(
                f"provider {provider_id} 禁止禁用 WebSocket（supports_websockets 不能为 false）"
            )

    for int_key in CODEX_PROVIDER_NON_NEGATIVE_INT_KEYS:
        if int_key in provider:
            val = provider[int_key]
            if not _is_strict_int(val) or val < 0:
                errors.append(f"provider {provider_id} 的 {int_key} 必须是非负整数")


def _validate_codex_agents(agents: object, errors: list[str]) -> None:
    if not isinstance(agents, dict):
        errors.append("[agents] 必须是表对象")
        return

    if "max_threads" in agents and "max_concurrent_threads_per_session" in agents:
        errors.append(
            "[agents] 不能同时设置 max_threads 与 max_concurrent_threads_per_session"
            "（二者在 Codex 0.173.0 中为同一字段别名）"
        )

    for key, value in agents.items():
        if key == "enabled":
            if not isinstance(value, bool):
                errors.append("[agents].enabled 必须是布尔值")
        elif key in {
            "max_threads",
            "max_concurrent_threads_per_session",
            "max_depth",
            "job_max_runtime_seconds",
        }:
            if not _is_strict_int(value) or value <= 0:
                errors.append(f"[agents].{key} 必须是正整数")
        elif isinstance(value, dict):
            _validate_codex_agent_role(str(key), value, errors)
        else:
            errors.append(
                f"[agents].{key} 不是受支持的标量配置项，子代理角色定义必须是 AgentRoleToml 表结构"
            )


def _validate_codex_agent_role(role_name: str, role: dict[object, object], errors: list[str]) -> None:
    description = role.get("description")
    config_file = role.get("config_file")

    if description is not None and (not isinstance(description, str) or not description.strip()):
        errors.append(f"[agents.{role_name}].description 必须是非空字符串")
    if config_file is not None and (not isinstance(config_file, str) or not config_file.strip()):
        errors.append(f"[agents.{role_name}].config_file 必须是非空字符串")
    if description is None and config_file is None:
        errors.append(f"[agents.{role_name}] 必须定义非空 description 或 config_file")

    if "nickname_candidates" in role:
        nicknames = role["nickname_candidates"]
        if not isinstance(nicknames, list) or not all(
            isinstance(item, str) and bool(item.strip()) for item in nicknames
        ):
            errors.append(f"[agents.{role_name}].nickname_candidates 必须是非空字符串数组")


def validate_codex_config(document: object) -> list[str]:
    """Validate a parsed Codex 0.173.0 configuration dictionary.

    Returns a list of human-readable validation error strings (empty if valid).
    """
    if not isinstance(document, dict):
        return ["TOML 根节点必须是对象"]

    errors: list[str] = []

    provider_id = document.get("model_provider")
    providers = document.get("model_providers")
    if not isinstance(provider_id, str) or not provider_id.strip():
        errors.append("缺少有效的 model_provider")
    elif not isinstance(providers, dict) or provider_id not in providers:
        errors.append(f"model_provider={provider_id} 没有对应的 [model_providers.{provider_id}] 表")
    else:
        _validate_codex_provider(provider_id, providers[provider_id], errors)

    if providers is not None and isinstance(providers, dict):
        for other_id, other_cfg in providers.items():
            if other_id == provider_id:
                continue
            if not isinstance(other_cfg, dict):
                errors.append(f"model_providers.{other_id} 必须是对象")
            elif "supports_websockets" in other_cfg:
                other_ws = other_cfg["supports_websockets"]
                if not isinstance(other_ws, bool):
                    errors.append(f"provider {other_id} 的 supports_websockets 必须是布尔值")
                elif other_ws is False:
                    errors.append(
                        f"provider {other_id} 禁止禁用 WebSocket（supports_websockets 不能为 false）"
                    )
    elif providers is not None:
        errors.append("model_providers 必须是对象")

    if "model" in document:
        model = document["model"]
        if not isinstance(model, str) or not model.strip():
            errors.append("model 必须是非空字符串")

    enum_checks: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("approval_policy", CODEX_APPROVAL_POLICIES),
        ("sandbox_mode", CODEX_SANDBOX_MODES),
        ("web_search", CODEX_WEB_SEARCH_MODES),
        ("model_reasoning_effort", CODEX_REASONING_EFFORTS),
        ("plan_mode_reasoning_effort", CODEX_REASONING_EFFORTS),
        ("model_reasoning_summary", CODEX_REASONING_SUMMARIES),
        ("model_verbosity", CODEX_VERBOSITY_LEVELS),
    )
    for field_name, allowed in enum_checks:
        if field_name in document:
            val = document[field_name]
            if not isinstance(val, str) or val not in allowed:
                errors.append(
                    f"{field_name}={val!r} 无效，仅接受 {'/'.join(allowed)}"
                )

    context_window = document.get("model_context_window")
    compact_limit = document.get("model_auto_compact_token_limit")
    valid_context = False
    valid_compact = False
    if context_window is not None:
        if not _is_strict_int(context_window) or context_window <= 0:
            errors.append("model_context_window 必须是正整数")
        else:
            valid_context = True
    if compact_limit is not None:
        if not _is_strict_int(compact_limit) or compact_limit <= 0:
            errors.append("model_auto_compact_token_limit 必须是正整数")
        else:
            valid_compact = True
    if (
        valid_context
        and valid_compact
        and isinstance(context_window, int)
        and isinstance(compact_limit, int)
        and compact_limit >= context_window
    ):
        errors.append("自动压缩阈值必须小于上下文窗口")

    if "features" in document:
        features = document["features"]
        if not isinstance(features, dict):
            errors.append("[features] 必须是表对象")
        else:
            for flag, enabled in features.items():
                if flag in CODEX_DEPRECATED_FEATURES:
                    errors.append(
                        f"[features].{flag} 在 Codex {CODEX_BASELINE_VERSION} 中已废弃，请改用 multi_agent_v2"
                    )
                elif not isinstance(enabled, bool):
                    errors.append(f"[features].{flag} 必须是布尔值")

    if "agents" in document:
        _validate_codex_agents(document["agents"], errors)

    return errors


def validate_claude_settings(document: object) -> list[str]:
    """Validate a parsed Claude Code 2.1.332 ``settings.json`` dictionary.

    Supports all 5 effort levels (``low``, ``medium``, ``high``, ``xhigh``,
    ``max``) at both top-level ``effortLevel`` and ``modelSettings.<model>.effortLevel``.
    """
    if not isinstance(document, dict):
        return ["JSON 根节点必须是对象"]

    errors: list[str] = []

    for str_key in ("model", "language"):
        if str_key in document and document[str_key] is not None:
            val = document[str_key]
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{str_key} 必须是非空字符串")

    effort = document.get("effortLevel")
    if effort is not None and (not isinstance(effort, str) or effort not in CLAUDE_EFFORT_LEVELS):
        errors.append(
            f"settings.json 顶层 effortLevel 只接受 {'/'.join(CLAUDE_EFFORT_LEVELS)}"
        )

    for bool_key in CLAUDE_BOOL_KEYS:
        if bool_key in document and not isinstance(document[bool_key], bool):
            errors.append(f"{bool_key} 必须是布尔值")

    if "permissions" in document:
        permissions = document["permissions"]
        if not isinstance(permissions, dict):
            errors.append("permissions 必须是对象")
        else:
            mode = permissions.get("defaultMode")
            if mode is not None and (not isinstance(mode, str) or mode not in CLAUDE_PERMISSION_MODES):
                errors.append(f"permissions.defaultMode={mode!r} 无效")
            for list_key in ("allow", "deny", "ask"):
                if list_key in permissions:
                    items = permissions[list_key]
                    if not isinstance(items, list) or not all(isinstance(entry, str) for entry in items):
                        errors.append(f"permissions.{list_key} 必须是字符串数组")

    if "modelSettings" in document:
        model_settings = document["modelSettings"]
        if not isinstance(model_settings, dict):
            errors.append("modelSettings 必须是按模型名映射的对象")
        else:
            if "effortLevel" in model_settings:
                errors.append(
                    "modelSettings.effortLevel 无效；应使用顶层 effortLevel 或 modelSettings.<model>.effortLevel"
                )
            for model_name, model_cfg in model_settings.items():
                if model_name == "effortLevel":
                    continue
                if not isinstance(model_cfg, dict):
                    errors.append(f"modelSettings.{model_name} 必须是对象")
                    continue
                if "effortLevel" in model_cfg and model_cfg["effortLevel"] is not None:
                    nested_effort = model_cfg["effortLevel"]
                    if not isinstance(nested_effort, str) or nested_effort not in CLAUDE_EFFORT_LEVELS:
                        errors.append(
                            f"modelSettings.{model_name}.effortLevel 无效，仅接受 {'/'.join(CLAUDE_EFFORT_LEVELS)}"
                        )

    if "mcpServers" in document:
        mcp_servers = document["mcpServers"]
        if not isinstance(mcp_servers, dict):
            errors.append("mcpServers 必须是对象")
        else:
            for server_name, server_cfg in mcp_servers.items():
                if not isinstance(server_cfg, dict):
                    errors.append(f"mcpServers.{server_name} 必须是对象")

    return errors


def validate_template_text(engine: str, content: str) -> ValidationReport:
    """Parse and validate a raw Codex TOML or Claude JSON template string."""
    normalized = content.lstrip("\ufeff")
    if engine == "codex":
        try:
            parsed: object = tomllib.loads(normalized)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            return ValidationReport(
                engine="codex",
                valid=False,
                errors=(f"TOML 无效：{type(exc).__name__}: {exc}",),
                baseline_version=CODEX_BASELINE_VERSION,
            )
        errors = tuple(validate_codex_config(parsed))
        return ValidationReport(
            engine="codex",
            valid=not errors,
            errors=errors,
            baseline_version=CODEX_BASELINE_VERSION,
        )

    if engine == "claude":
        try:
            parsed = json.loads(normalized)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return ValidationReport(
                engine="claude",
                valid=False,
                errors=(f"JSON 无效：{type(exc).__name__}: {exc}",),
                baseline_version=CLAUDE_BASELINE_VERSION,
            )
        errors = tuple(validate_claude_settings(parsed))
        return ValidationReport(
            engine="claude",
            valid=not errors,
            errors=errors,
            baseline_version=CLAUDE_BASELINE_VERSION,
        )

    raise ValueError(f"Unsupported engine: {engine!r} (expected 'codex' or 'claude')")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m codex_tg.config_defaults",
        description="Render or validate authoritative Codex/Claude default configuration templates.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    render_parser = subparsers.add_parser("render", help="Render the default template for an engine.")
    render_parser.add_argument("--engine", choices=("codex", "claude"), required=True)
    render_parser.add_argument("--output", type=Path, default=None, help="Write rendered template to file.")
    render_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON metadata envelope.")

    validate_parser = subparsers.add_parser("validate", help="Validate a configuration file or stdin.")
    validate_parser.add_argument("--engine", choices=("codex", "claude"), required=True)
    validate_parser.add_argument("path", nargs="?", default="-", help="Config file path, or '-' / omitted for stdin.")
    validate_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON validation report.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for rendering and validating authoritative config templates."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "render":
        engine: str = args.engine
        content = render_default_template(engine)
        baseline = CODEX_BASELINE_VERSION if engine == "codex" else CLAUDE_BASELINE_VERSION
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(content, encoding="utf-8")
        if args.as_json:
            payload = {
                "engine": engine,
                "baseline_version": baseline,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "content": content,
                "output": str(args.output) if args.output is not None else None,
            }
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        elif args.output is None:
            sys.stdout.write(content)
        return 0

    if args.command == "validate":
        source_path: str = args.path
        if source_path == "-":
            raw = sys.stdin.read()
        else:
            file_path = Path(source_path)
            if not file_path.is_file():
                msg = f"配置文件不存在或不是普通文件：{file_path}"
                if args.as_json:
                    sys.stdout.write(
                        json.dumps(
                            {
                                "engine": args.engine,
                                "valid": False,
                                "errors": [msg],
                                "baseline_version": (
                                    CODEX_BASELINE_VERSION if args.engine == "codex" else CLAUDE_BASELINE_VERSION
                                ),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                        + "\n"
                    )
                else:
                    sys.stderr.write(msg + "\n")
                return 1
            raw = file_path.read_text(encoding="utf-8-sig")

        report = validate_template_text(args.engine, raw)
        if args.as_json:
            sys.stdout.write(
                json.dumps(
                    {
                        "engine": report.engine,
                        "baseline_version": report.baseline_version,
                        "valid": report.valid,
                        "errors": list(report.errors),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
        elif report.valid:
            sys.stdout.write(f"OK ({report.engine} baseline {report.baseline_version})\n")
        else:
            for err in report.errors:
                sys.stderr.write(f"ERROR: {err}\n")
        return 0 if report.valid else 1

    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
