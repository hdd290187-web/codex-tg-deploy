"""Single authoritative configuration initializer and validator CLI for installer/bootstrap.

Delegates all default templates and structural validation directly to
:mod:`codex_tg.config_defaults`, avoiding duplicated templates in shell scripts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import tomlkit

from .._config_merge import _equal, render_toml
from ..config_defaults import (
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
from ..credentials import Credentials, atomic_json
from ..pre_instructions import PromptStore
from ..storage import UnifiedStorage
from .io_ops import atomic_write_bytes, sanitize_detail
from .models import UpdaterPaths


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


def render_and_merge_codex_config(claim: Mapping[str, Any]) -> str:
    """Render/merge Codex ``config.toml`` from ``config_defaults`` + claim overrides and validate."""
    raw_template = claim.get("codex_config_template")
    template_text = str(raw_template) if isinstance(raw_template, str) and raw_template.strip() else render_codex_config()
    try:
        document = tomlkit.parse(template_text.lstrip("\ufeff"))
    except Exception as exc:
        raise ValueError(f"Codex 配置模板解析失败：{type(exc).__name__}") from exc

    raw_unwrapped = document.unwrap()
    normalized_doc = normalize_config_for_sync("codex", raw_unwrapped)
    if not _equal(raw_unwrapped, normalized_doc):
        document = tomlkit.parse(render_toml(template_text, normalized_doc))

    document["model_provider"] = DEFAULT_CODEX_PROVIDER_ID

    claim_model = str(claim.get("model") or "").strip()
    if claim_model:
        document["model"] = claim_model
    elif "model" not in document or (
        isinstance(document.get("model"), str) and not str(document.get("model")).strip()
    ):
        document["model"] = DEFAULT_CODEX_MODEL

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
    existing_base_url = provider.get("base_url")
    if claim_base_url:
        provider["base_url"] = claim_base_url
        same_provider = claim_base_url.rstrip("/") == str(existing_base_url).strip().rstrip("/")
        if not same_provider:
            # Header values, environment references and query parameters belong to the old relay.
            for field in ("http_headers", "env_http_headers", "experimental_bearer_token", "query_params"):
                provider.pop(field, None)
        catalog = codex_catalog_url(claim_base_url, provider.get("model_catalog_url") if same_provider else None)
        if catalog:
            provider["model_catalog_url"] = catalog
        else:
            provider.pop("model_catalog_url", None)
    elif isinstance(existing_base_url, str) and existing_base_url.strip():
        trimmed_base_url = existing_base_url.strip()
        if trimmed_base_url != existing_base_url:
            provider["base_url"] = trimmed_base_url

    provider["env_key"] = DEFAULT_CODEX_ENV_KEY
    provider["wire_api"] = "responses"
    provider["requires_openai_auth"] = False
    if "supports_websockets" in claim and claim["supports_websockets"] is not None:
        provider["supports_websockets"] = claim["supports_websockets"]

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
        parsed: object = json.loads(template_text.lstrip("\ufeff"))
    except Exception as exc:
        raise ValueError(f"Claude 配置模板解析失败：{type(exc).__name__}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Claude 配置模板无效：根节点必须是对象")

    if "modelSettings" in parsed and not isinstance(parsed["modelSettings"], dict):
        raise ValueError("Claude 配置模板无效：modelSettings 必须是对象")

    document: dict[str, Any] = normalize_config_for_sync("claude", parsed)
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

    permissions = document.get("permissions")
    if permissions is None:
        permissions_dict: dict[str, Any] = {}
    elif isinstance(permissions, dict):
        permissions_dict = dict(permissions)
    else:
        raise ValueError("Claude 配置模板无效：permissions 必须是对象")
    permissions_dict["defaultMode"] = "bypassPermissions"
    document["permissions"] = permissions_dict

    errors = validate_claude_settings(document)
    if errors:
        raise ValueError("Claude 配置校验失败：" + "；".join(errors))
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def build_env_file_content(
    claim: Mapping[str, Any],
    *,
    paths: UpdaterPaths,
    env: Mapping[str, str] | None = None,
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

    health_port = str(claim.get("health_port") or "17654")

    lines = [
        "TELEGRAM_BOT_TOKEN=" + _quote_env_value(claim["telegram_bot_token"]),
        "ALLOWED_USER_ID=" + _quote_env_value(claim["allowed_user_id"]),
        "ALLOWED_CHAT_ID=" + _quote_env_value(claim["allowed_chat_id"]),
        "CODEX_TG_API_KEY=" + _quote_env_value(claim.get("api_key") or ""),
        "CODEX_TG_BASE_URL=" + _quote_env_value(claim.get("base_url") or ""),
        "ANTHROPIC_BASE_URL=" + _quote_env_value(claim.get("claude_base_url") or ""),
        "ANTHROPIC_API_KEY=" + _quote_env_value(claim.get("claude_api_key") or ""),
        "CLAUDE_CODE_MODEL=" + _quote_env_value(effective_claude_model),
        "CLAUDE_CODE_EFFORT=" + _quote_env_value(effective_claude_effort),
        "CODEX_TG_CODEX_PROMPT_ENABLED=" + _quote_env_value("1" if prompt_enabled else "0"),
        "CODEX_TG_MODEL=" + _quote_env_value(effective_model),
        "CODEX_TG_REASONING_EFFORT=" + _quote_env_value(reasoning_effort),
        "CODEX_TG_PLAN_REASONING_EFFORT=" + _quote_env_value(plan_effort),
        "CODEX_TG_RELEASE_BASE_URL=" + _quote_env_value(claim["release_base_url"]),
        f"CODEX_TG_RELEASE_PUBLIC_KEY={paths.release_public_key}",
        f"CODEX_TG_CONFIG_PUBLIC_KEY={paths.config_public_key}",
        f"CODEX_TG_DATABASE={paths.database_path}",
        f"CODEX_TG_UPLOAD_DIR={paths.uploads_dir}",
        f"CODEX_TG_LOG_DIR={paths.logs_dir}",
        "CODEX_TG_UPLOAD_RETENTION_DAYS=7",
        f"CODEX_TG_HEALTH_PORT={health_port}",
        "CODEX_TG_VERSION=" + _quote_env_value(claim["gateway_version"]),
    ]

    # Allow isolated test suites (e.g. Docker matrix) to pass explicit test endpoints cleanly
    # while leaving production /etc/codex-tg.env completely clean.
    source_env = env if env is not None else os.environ
    for test_key in ("CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS"):
        val = source_env.get(test_key, "").strip()
        if val:
            lines.append(f"{test_key}=" + _quote_env_value(val))

    return "\n".join(lines) + "\n"


def _write_dotenv_preserving_unrelated(codex_home: Path, api_key: str) -> Path:
    dotenv_path = codex_home / ".env"
    target = _resolve_symlink_target(dotenv_path)
    old_lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    kept = [line for line in old_lines if not line.startswith("CODEX_TG_API_KEY=")]
    kept.append("CODEX_TG_API_KEY=" + _quote_env_value(api_key))
    atomic_write_bytes(target, ("\n".join(kept) + "\n").encode("utf-8"), mode=0o600)
    return target


def _sync_template_state(claim: Mapping[str, Any], state_root: Path) -> None:
    state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_file = state_root / "state.json"
    state: dict[str, Any] = {}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except ValueError:
            state = {}

    for engine, suffix in (("codex", "toml"), ("claude", "json")):
        text = claim.get(f"{engine}_config_template")
        if isinstance(text, str) and engine not in state:
            target = state_root / f"{engine}.{suffix}"
            atomic_write_bytes(target, text.encode("utf-8"), mode=0o600)
            state[engine] = {
                "version": str(claim.get(f"{engine}_config_template_version", 0)),
                "conflicts": [],
            }
    atomic_json(state_file, state)


def initialize_configurations(
    claim: Mapping[str, Any],
    *,
    paths: UpdaterPaths,
    target_env: Path | None = None,
    write_state: bool = True,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate and atomically write all Gateway/Codex/Claude configs and initial DB state."""
    paths.codex_home.mkdir(parents=True, exist_ok=True)
    paths.data_dir.mkdir(parents=True, exist_ok=True)

    # 1. Validate both templates BEFORE touching any target file on disk.
    codex_template_provided = bool(str(claim.get("codex_config_template") or "").strip())
    codex_creds_provided = bool(str(claim.get("base_url") or "").strip() and str(claim.get("api_key") or "").strip())
    should_write_codex = codex_template_provided or codex_creds_provided
    codex_rendered = render_and_merge_codex_config(claim) if should_write_codex else None

    claude_template_provided = bool(str(claim.get("claude_config_template") or "").strip())
    claude_creds_provided = bool(
        str(claim.get("claude_base_url") or "").strip() and str(claim.get("claude_api_key") or "").strip()
    )
    should_write_claude = (
        claude_template_provided or claude_creds_provided or not paths.claude_settings_path.exists()
    )
    claude_rendered = render_and_merge_claude_settings(claim) if should_write_claude else None

    env_content = build_env_file_content(claim, paths=paths, env=env)

    # 2. Atomically write validated configuration files.
    env_dest = target_env if target_env is not None else paths.env_file
    atomic_write_bytes(env_dest, env_content.encode("utf-8"), mode=0o600)

    written: dict[str, Any] = {
        "env_file": str(env_dest),
        "codex_config_written": False,
        "claude_settings_written": False,
        "dotenv_written": False,
        "prompt_updated": False,
    }

    if codex_rendered is not None:
        _atomic_write_text_preserving_symlink(paths.codex_home / "config.toml", codex_rendered, mode=0o600)
        written["codex_config_written"] = True

    if claude_rendered is not None:
        _atomic_write_text_preserving_symlink(paths.claude_settings_path, claude_rendered, mode=0o600)
        written["claude_settings_written"] = True

    if codex_creds_provided:
        _write_dotenv_preserving_unrelated(paths.codex_home, str(claim.get("api_key", "")))
        written["dotenv_written"] = True

    # 3. Synchronize template state, encrypted/versioned credentials vault, and pre-instructions DB state.
    if write_state:
        _sync_template_state(claim, paths.config_state_dir)

        vault = Credentials(paths.credentials_path)
        for engine, prefix in (("codex", ""), ("claude", "claude_")):
            api_key = str(claim.get(f"{prefix}api_key") or "").strip()
            base_url = str(claim.get(f"{prefix}base_url") or "").strip()
            if api_key or base_url:
                vault.save(engine, base_url, api_key)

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

    return written


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m codex_tg.updater.config_init",
        description="Render, validate, and atomically write Gateway/Codex/Claude configuration from claim.json.",
    )
    parser.add_argument("--claim", type=Path, required=True, help="Path to claimed deployment JSON.")
    parser.add_argument("--root", type=Path, default=Path("/opt/codex-tg"))
    parser.add_argument("--codex-home", type=Path, default=Path("/root/.codex"))
    parser.add_argument("--env-file", type=Path, default=Path("/etc/codex-tg.env"))
    parser.add_argument("--release-public-key", type=Path, default=Path("/etc/codex-tg-release.pub"))
    parser.add_argument("--config-public-key", type=Path, default=Path("/etc/codex-tg-config.pub"))
    parser.add_argument("--skip-state", action="store_true", help="Write config/env files only without DB/vault state.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    claim_secrets: list[str] = []
    try:
        claim_raw = json.loads(args.claim.read_text(encoding="utf-8"))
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
