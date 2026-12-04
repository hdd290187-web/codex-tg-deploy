"""Comprehensive unit and CLI tests for ``codex_tg.updater.migrate_helper``."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from codex_tg.config_audit import audit_claude, audit_codex
from codex_tg.config_defaults import (
    CLAUDE_BOOL_KEYS,
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PLAN_EFFORT,
    validate_claude_settings,
    validate_codex_config,
)
from codex_tg.updater.migrate_helper import (
    is_loopback_url,
    main,
    migrate_configurations,
    parse_env_file,
    resolve_upstream_codex_base_url,
    upgrade_claude_settings_text,
    upgrade_codex_config_text,
    upgrade_env_content,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_parse_and_upgrade_env_preserves_secrets_strips_deprecated_and_normalizes_defaults(
    tmp_path: Path,
) -> None:
    bot_token = "123456789:AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    codex_key = "sk-codex-super-secret-value-001"
    claude_key = "sk-ant-super-secret-value-002"
    tavily_key = "tvly-secret-key-should-be-stripped"
    mihomo_sub = "https://sub.example.invalid/token=mihomoSecret999"

    env_path = tmp_path / "codex-tg.env"
    env_path.write_text(
        "\n".join(
            [
                "# Legacy v2.4.1 environment",
                f'TELEGRAM_BOT_TOKEN="{bot_token}"',
                'ALLOWED_USER_ID="777"',
                'ALLOWED_CHAT_ID="888"',
                f'CODEX_TG_API_KEY="{codex_key}"',
                'CODEX_TG_BASE_URL="https://relay.example.invalid/v1"',
                'ANTHROPIC_BASE_URL="https://claude-relay.example.invalid"',
                f'ANTHROPIC_API_KEY="{claude_key}"',
                'ANTHROPIC_AUTH_TOKEN="ant-auth-token-preserved"',
                'CODEX_TG_MODEL="default"',
                'CODEX_TG_REASONING_EFFORT="turbo"',
                'CODEX_TG_PLAN_REASONING_EFFORT=""',
                'CLAUDE_CODE_MODEL="bad model!!"',
                'CLAUDE_CODE_EFFORT="invalid"',
                'CODEX_TG_CODEX_PROMPT_ENABLED="1"',
                "CODEX_TG_DATABASE=/opt/codex-tg/data/gateway.db",
                "CODEX_TG_UPLOAD_DIR=/opt/codex-tg/data/uploads",
                "CODEX_TG_LOG_DIR=/opt/codex-tg/logs",
                "CODEX_TG_UPLOAD_RETENTION_DAYS=14",
                "CODEX_TG_HEALTH_PORT=17654",
                "CODEX_TG_MAX_UPLOAD_BYTES=52428800",
                'CODEX_TG_VERSION="2.4.1"',
                'CUSTOM_USER_VAR="keep me intact"',
                # Deprecated proxy / Mihomo / Tavily / Adapter vars
                'HTTP_PROXY="http://127.0.0.1:7890"',
                'https_proxy="http://127.0.0.1:7890"',
                'ALL_PROXY="socks5://127.0.0.1:7890"',
                'no_proxy="localhost,127.0.0.1"',
                'CODEX_TG_NETWORK_MODE="PROXY"',
                'CODEX_TG_TELEGRAM_NETWORK="PROXY"',
                'CODEX_TG_TELEGRAM_PROXY_KIND="subscription"',
                'CODEX_TG_TELEGRAM_PROXY_URL="http://127.0.0.1:7890"',
                'CODEX_TG_ADAPTER_PORT="41234"',
                f'TAVILY_API_KEY="{tavily_key}"',
                'TAVILY_ENABLED="1"',
                'TAVILY_EXTRA="drop"',
                f'MIHOMO_SUBSCRIPTION_URL="{mihomo_sub}"',
                'CODEX_TG_PROXY_PORT="7890"',
                'CODEX_TG_TAVILY_MODE="on"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    old_env = parse_env_file(env_path)
    assert old_env["TELEGRAM_BOT_TOKEN"] == bot_token
    assert old_env["CUSTOM_USER_VAR"] == "keep me intact"

    upgraded_text, stripped_keys = upgrade_env_content(
        old_env,
        target_version="3.1.1",
        config_public_key=Path("/etc/codex-tg-config.pub"),
        release_base_url="https://center.example.invalid/releases/",
        extra_env={"CODEX_TG_TELEGRAM_API_BASE": "http://127.0.0.1:18080"},
    )

    # Stripped key list must contain all deprecated keys and zero secret values.
    expected_stripped = {
        "HTTP_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "no_proxy",
        "CODEX_TG_NETWORK_MODE",
        "CODEX_TG_TELEGRAM_NETWORK",
        "CODEX_TG_TELEGRAM_PROXY_KIND",
        "CODEX_TG_TELEGRAM_PROXY_URL",
        "CODEX_TG_ADAPTER_PORT",
        "TAVILY_API_KEY",
        "TAVILY_ENABLED",
        "TAVILY_EXTRA",
        "MIHOMO_SUBSCRIPTION_URL",
        "CODEX_TG_PROXY_PORT",
        "CODEX_TG_TAVILY_MODE",
    }
    assert set(stripped_keys) == expected_stripped
    stripped_blob = "\n".join(stripped_keys)
    for secret in (bot_token, codex_key, claude_key, tavily_key, mihomo_sub):
        assert secret not in stripped_blob

    # Re-parse upgraded env to verify every preserved, updated, and stripped key.
    out_path = tmp_path / "upgraded.env"
    out_path.write_text(upgraded_text, encoding="utf-8")
    new_env = parse_env_file(out_path)

    assert new_env["TELEGRAM_BOT_TOKEN"] == bot_token
    assert new_env["ALLOWED_USER_ID"] == "777"
    assert new_env["ALLOWED_CHAT_ID"] == "888"
    assert new_env["CODEX_TG_API_KEY"] == codex_key
    assert new_env["CODEX_TG_BASE_URL"] == "https://relay.example.invalid/v1"
    assert new_env["ANTHROPIC_BASE_URL"] == "https://claude-relay.example.invalid"
    assert new_env["ANTHROPIC_API_KEY"] == claude_key
    assert new_env["ANTHROPIC_AUTH_TOKEN"] == "ant-auth-token-preserved"
    assert new_env["CODEX_TG_CODEX_PROMPT_ENABLED"] == "1"
    assert new_env["CODEX_TG_UPLOAD_RETENTION_DAYS"] == "14"
    assert new_env["CODEX_TG_MAX_UPLOAD_BYTES"] == "52428800"
    assert new_env["CUSTOM_USER_VAR"] == "keep me intact"

    assert new_env["CODEX_TG_MODEL"] == DEFAULT_CODEX_MODEL
    assert new_env["CODEX_TG_REASONING_EFFORT"] == DEFAULT_CODEX_EFFORT
    assert new_env["CODEX_TG_PLAN_REASONING_EFFORT"] == DEFAULT_CODEX_PLAN_EFFORT
    assert new_env["CLAUDE_CODE_MODEL"] == DEFAULT_CLAUDE_MODEL
    assert new_env["CLAUDE_CODE_EFFORT"] == DEFAULT_CLAUDE_EFFORT

    assert new_env["CODEX_TG_VERSION"] == "3.1.1"
    assert new_env["CODEX_TG_CONFIG_PUBLIC_KEY"] == str(Path("/etc/codex-tg-config.pub"))
    assert new_env["CODEX_TG_RELEASE_BASE_URL"] == "https://center.example.invalid/releases"
    assert new_env["CODEX_TG_RELEASE_PUBLIC_KEY"] == "/etc/codex-tg-release.pub"
    assert new_env["CODEX_TG_TELEGRAM_API_BASE"] == "http://127.0.0.1:18080"

    for removed_key in expected_stripped:
        assert removed_key not in new_env
    assert tavily_key not in upgraded_text
    assert mihomo_sub not in upgraded_text


def test_loopback_detection_and_upstream_codex_base_url_resolution(tmp_path: Path) -> None:
    for local_url in (
        "http://127.0.0.1:41234/v1",
        "http://127.0.0.2/v1",
        "http://localhost:8080/v1",
        "http://[::1]:9000/v1",
        "http://0.0.0.0:1234/v1",
    ):
        assert is_loopback_url(local_url) is True, local_url

    for remote_url in (
        "https://relay.example.invalid/v1",
        "http://10.0.0.10:8080/v1",
        "",
    ):
        assert is_loopback_url(remote_url) is False, remote_url

    creds_path = tmp_path / "credentials.json"
    creds_payload = {
        "active": {"codex": "rev-active"},
        "versions": {
            "rev-older": {
                "engine": "codex",
                "base_url": "https://older-relay.example.invalid/v1",
                "api_key": "sk-older-secret-key",
            },
            "rev-active": {
                "engine": "codex",
                "base_url": "https://active-relay.example.invalid/v1",
                "api_key": "sk-active-secret-key",
            },
        },
    }
    creds_path.write_text(json.dumps(creds_payload), encoding="utf-8")

    # 1. Valid non-loopback URL in config.toml wins over credentials and env.
    doc_remote = {
        "model_provider": "codex_tg",
        "model_providers": {"codex_tg": {"base_url": "https://config-relay.example.invalid/v1"}},
    }
    assert (
        resolve_upstream_codex_base_url(
            doc_remote, creds_path, {"CODEX_TG_BASE_URL": "https://env-relay.example.invalid/v1"}
        )
        == "https://config-relay.example.invalid/v1"
    )

    # 2. Loopback ResponsesAdapter URL in config.toml falls back to active credentials.json.
    doc_adapter = {
        "model_provider": "codex_tg",
        "model_providers": {"codex_tg": {"base_url": "http://127.0.0.1:41234/v1"}},
    }
    assert (
        resolve_upstream_codex_base_url(
            doc_adapter, creds_path, {"CODEX_TG_BASE_URL": "https://env-relay.example.invalid/v1"}
        )
        == "https://active-relay.example.invalid/v1"
    )

    # 3. Missing active revision falls back to latest non-loopback codex entry in versions.
    creds_payload["active"] = {}
    creds_path.write_text(json.dumps(creds_payload), encoding="utf-8")
    assert resolve_upstream_codex_base_url(doc_adapter, creds_path, {}) == "https://active-relay.example.invalid/v1"

    # 4. When credentials.json absent, falls back to non-loopback env CODEX_TG_BASE_URL.
    assert (
        resolve_upstream_codex_base_url(
            doc_adapter,
            tmp_path / "missing-creds.json",
            {"CODEX_TG_BASE_URL": "https://env-relay.example.invalid/v1"},
        )
        == "https://env-relay.example.invalid/v1"
    )


def test_upgrade_codex_config_recovers_base_url_strips_legacy_and_passes_audit(
    tmp_path: Path,
) -> None:
    creds_path = tmp_path / "credentials.json"
    creds_path.write_text(
        json.dumps(
            {
                "active": {"codex": "rev1"},
                "versions": {
                    "rev1": {
                        "engine": "codex",
                        "base_url": "https://real-upstream.example.invalid/v1",
                        "api_key": "sk-codex-never-echo-this",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    before_creds_hash = _sha256(creds_path)

    legacy_toml = """
model_provider = "legacy_provider"
model = "gpt-5.4"
model_reasoning_effort = "xhigh"
plan_mode_reasoning_effort = "ultra"
model_reasoning_summary = "concise"
model_verbosity = "high"
model_context_window = 1050000
model_auto_compact_token_limit = 850000
approval_policy = "on-request"
sandbox_mode = "read-only"
web_search = "disabled"

[features]
multi_agent = true
memories = false
custom_beta_flag = true

[agents]
enabled = true
max_threads = 8
max_concurrent_threads_per_session = 4
bogus_scalar = "should-drop"

[agents.reviewer]
description = "Independent code reviewer"
nickname_candidates = ["Ada", "Grace"]

[agents.broken_role]
nickname_candidates = ["NoDescriptionOrConfigFile"]

[model_providers.legacy_provider]
name = "My Custom Relay"
base_url = "http://127.0.0.1:41234/v1"
env_key = "OPENAI_API_KEY"
wire_api = "chat"
requires_openai_auth = true
supports_websockets = false
request_max_retries = 6

[mcp_servers.tavily]
command = "npx"
args = ["-y", "tavily-mcp"]

[mcp_servers.docs]
command = "uvx"
args = ["docs-mcp-server"]
"""

    rendered, summary = upgrade_codex_config_text(
        legacy_toml, credentials_path=creds_path, old_env={}
    )
    assert _sha256(creds_path) == before_creds_hash
    assert "sk-codex-never-echo-this" not in rendered
    assert "sk-codex-never-echo-this" not in json.dumps(summary)

    parsed = tomllib.loads(rendered)
    assert validate_codex_config(parsed) == []
    assert parsed["model_provider"] == "codex_tg"
    assert parsed["model"] == "gpt-5.4"
    assert parsed["model_reasoning_effort"] == "xhigh"
    assert parsed["plan_mode_reasoning_effort"] == "ultra"
    assert parsed["model_reasoning_summary"] == "concise"
    assert parsed["model_verbosity"] == "high"
    assert "model_context_window" not in parsed
    assert "model_auto_compact_token_limit" not in parsed
    assert parsed["approval_policy"] == "never"
    assert parsed["sandbox_mode"] == "danger-full-access"
    assert parsed["web_search"] == "live"

    assert "multi_agent" not in parsed["features"]
    assert parsed["features"]["multi_agent_v2"] is True
    assert parsed["features"]["memories"] is True
    assert parsed["features"]["custom_beta_flag"] is True

    assert parsed["agents"]["max_threads"] == 8
    assert "max_concurrent_threads_per_session" not in parsed["agents"]
    assert "bogus_scalar" not in parsed["agents"]
    assert "broken_role" not in parsed["agents"]
    assert parsed["agents"]["reviewer"]["description"] == "Independent code reviewer"

    provider = parsed["model_providers"]["codex_tg"]
    assert provider["name"] == "My Custom Relay"
    assert provider["base_url"] == "https://real-upstream.example.invalid/v1"
    assert provider["env_key"] == "CODEX_TG_API_KEY"
    assert provider["wire_api"] == "responses"
    assert provider["requires_openai_auth"] is False
    assert "supports_websockets" not in provider
    assert provider["request_max_retries"] == 6

    assert "tavily" not in parsed["mcp_servers"]
    assert parsed["mcp_servers"]["docs"]["command"] == "uvx"

    # Must pass config_audit cleanly.
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(rendered, encoding="utf-8")
    audit_res = audit_codex(cfg_path)
    assert audit_res.state == "正常", audit_res
    assert summary["base_url_source"] == "credentials"
    assert summary["preserved_agent_roles"] == ["reviewer"]
    assert summary["preserved_mcp_servers"] == ["docs"]


def test_upgrade_codex_config_preserves_custom_valid_window_and_explicit_ws_true(
    tmp_path: Path,
) -> None:
    custom_toml = """
model_provider = "codex_tg"
model = "gpt-6.2-astra"
model_context_window = 272000
model_auto_compact_token_limit = 220000

[model_providers.codex_tg]
name = "Relay"
base_url = "https://ws-relay.example.invalid/v1"
supports_websockets = true
"""
    rendered, _ = upgrade_codex_config_text(
        custom_toml, credentials_path=tmp_path / "missing.json", old_env={}
    )
    parsed = tomllib.loads(rendered)
    assert validate_codex_config(parsed) == []
    assert parsed["model_context_window"] == 272000
    assert parsed["model_auto_compact_token_limit"] == 220000
    assert parsed["model_providers"]["codex_tg"]["supports_websockets"] is True


def test_upgrade_claude_settings_migrates_effort_strips_tavily_and_passes_audit(
    tmp_path: Path,
) -> None:
    legacy_settings = {
        "model": "opus[1m]",
        "language": "english",
        "autoCompactEnabled": False,
        "permissions": {
            "defaultMode": "default",
            "allow": ["Read", "Bash(git status)"],
            "deny": ["Bash(rm -rf /)"],
        },
        "modelSettings": {
            "effortLevel": "xhigh",
            "sonnet": {"effortLevel": "max", "maxEffortLevel": "high"},
            "haiku": {"effortLevel": "bogus"},
        },
        "mcpServers": {
            "tavily": {"command": "npx", "args": ["-y", "tavily-mcp"]},
            "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]},
        },
        "hooks": {"PreToolUse": [{"matcher": "Bash"}]},
    }

    rendered, summary = upgrade_claude_settings_text(
        json.dumps(legacy_settings), old_env={"CLAUDE_CODE_EFFORT": "low"}
    )
    parsed = json.loads(rendered)
    assert validate_claude_settings(parsed) == []
    assert parsed["model"] == "opus[1m]"
    assert parsed["effortLevel"] == "xhigh"
    assert parsed["language"] == "english"
    for bool_key in CLAUDE_BOOL_KEYS:
        assert parsed[bool_key] is True
    assert parsed["permissions"] == {
        "defaultMode": "bypassPermissions",
        "allow": ["Read", "Bash(git status)"],
        "deny": ["Bash(rm -rf /)"],
    }
    assert "effortLevel" not in parsed["modelSettings"]
    assert parsed["modelSettings"]["sonnet"] == {"effortLevel": "max"}
    assert "haiku" not in parsed["modelSettings"]
    assert "tavily" not in parsed["mcpServers"]
    assert "github" in parsed["mcpServers"]
    assert parsed["hooks"] == {"PreToolUse": [{"matcher": "Bash"}]}

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(rendered, encoding="utf-8")
    audit_res = audit_claude(settings_path)
    assert audit_res.state == "正常", audit_res
    assert summary["preserved_mcp_servers"] == ["github"]
    assert "modelSettings.effortLevel" in summary["stripped"]
    assert "mcpServers.tavily" in summary["stripped"]


def test_cli_upgrade_configs_end_to_end_preserves_unmanaged_files_and_sanitizes_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "opt-codex-tg"
    codex_home = tmp_path / "codex-home"
    (root / "data" / "claude").mkdir(parents=True)
    (codex_home / "sessions").mkdir(parents=True)

    bot_token = "987654321:ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210"
    api_key = "sk-cli-secret-do-not-leak-999"
    creds_path = root / "data" / "credentials.json"
    creds_path.write_text(
        json.dumps(
            {
                "active": {"codex": "c1"},
                "versions": {
                    "c1": {
                        "engine": "codex",
                        "base_url": "https://relay-cli.example.invalid/v1",
                        "api_key": api_key,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    auth_file = codex_home / "auth.json"
    auth_file.write_text('{"oauth":"keep"}', encoding="utf-8")
    session_file = codex_home / "sessions" / "history.jsonl"
    session_file.write_text('{"turn":1}\n', encoding="utf-8")

    (codex_home / "config.toml").write_text(
        'model_provider = "codex_tg"\n[model_providers.codex_tg]\nname = "Local"\nbase_url = "http://127.0.0.1:41234/v1"\n',
        encoding="utf-8",
    )
    (root / "data" / "claude" / "settings.json").write_text(
        json.dumps({"model": "sonnet", "modelSettings": {"effortLevel": "high"}}),
        encoding="utf-8",
    )

    env_file = tmp_path / "codex-tg.env"
    env_file.write_text(
        f'TELEGRAM_BOT_TOKEN="{bot_token}"\n'
        f'CODEX_TG_API_KEY="{api_key}"\n'
        'CODEX_TG_BASE_URL="http://127.0.0.1:41234/v1"\n'
        'ALLOWED_USER_ID="1"\n'
        'ALLOWED_CHAT_ID="2"\n'
        'HTTP_PROXY="http://127.0.0.1:7890"\n'
        'TAVILY_API_KEY="tvly-drop-me-123456"\n',
        encoding="utf-8",
    )
    env_out = tmp_path / "staged.env"

    creds_hash = _sha256(creds_path)
    auth_hash = _sha256(auth_file)
    session_hash = _sha256(session_file)

    rc = main(
        [
            "upgrade-configs",
            "--root",
            str(root),
            "--codex-home",
            str(codex_home),
            "--env-file",
            str(env_file),
            "--env-output",
            str(env_out),
            "--target-version",
            "3.1.1",
            "--config-public-key",
            "/etc/codex-tg-config.pub",
            "--release-base-url",
            "https://center.example.invalid/releases",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert bot_token not in captured.out
    assert api_key not in captured.out
    assert "tvly-drop-me-123456" not in captured.out

    summary = json.loads(captured.out)
    assert summary["target_version"] == "3.1.1"
    assert summary["codex"]["has_base_url"] is True
    assert summary["codex"]["base_url_source"] == "credentials"

    # Loopback CODEX_TG_BASE_URL in env was healed to the resolved remote base_url.
    upgraded_env = parse_env_file(env_out)
    assert upgraded_env["CODEX_TG_BASE_URL"] == "https://relay-cli.example.invalid/v1"
    assert "HTTP_PROXY" not in upgraded_env
    assert "TAVILY_API_KEY" not in upgraded_env

    # Read-only / unmanaged user files are byte-identical.
    assert _sha256(creds_path) == creds_hash
    assert _sha256(auth_file) == auth_hash
    assert _sha256(session_file) == session_hash

    # read-meta returns only non-sensitive metadata.
    rc_meta = main(["read-meta", "--env-file", str(env_out)])
    assert rc_meta == 0
    meta_out = capsys.readouterr().out
    assert bot_token not in meta_out
    assert api_key not in meta_out
    meta = json.loads(meta_out)
    assert meta["version"] == "3.1.1"
    assert meta["release_base_url"] == "https://center.example.invalid/releases"

    # Error path must redact secrets from env and credentials.json before writing stderr.
    bad_env = tmp_path / "bad.env"
    bad_env.write_text(f'TELEGRAM_BOT_TOKEN="{bot_token}"\nCODEX_TG_API_KEY="{api_key}"\n', encoding="utf-8")
    rc_err = main(
        [
            "upgrade-configs",
            "--root",
            str(root),
            "--codex-home",
            str(codex_home),
            "--env-file",
            str(bad_env),
            "--target-version",
            f"bad\n{api_key}\n{bot_token}",
        ]
    )
    assert rc_err == 1
    err_text = capsys.readouterr().err
    assert "MIGRATE_HELPER_FAILED:" in err_text
    assert api_key not in err_text
    assert bot_token not in err_text


def test_migrate_configurations_preserves_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    codex_home = tmp_path / "codex-home"
    real_dir = tmp_path / "managed-real"
    (root / "data" / "claude").mkdir(parents=True)
    codex_home.mkdir(parents=True)
    real_dir.mkdir(parents=True)

    real_toml = real_dir / "real-config.toml"
    real_toml.write_text('model = "gpt-5.4"\n', encoding="utf-8")
    link_toml = codex_home / "config.toml"
    real_symlink = True
    try:
        os.symlink(real_toml, link_toml)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        real_symlink = False
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve
        orig_is_file = Path.is_file
        orig_read_text = Path.read_text

        monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == link_toml else orig_is_symlink(self))
        monkeypatch.setattr(
            Path,
            "resolve",
            lambda self, strict=False: real_toml.resolve() if self == link_toml else orig_resolve(self, strict=strict),
        )
        monkeypatch.setattr(Path, "is_file", lambda self: True if self == link_toml else orig_is_file(self))
        monkeypatch.setattr(
            Path,
            "read_text",
            lambda self, encoding="utf-8", errors=None: (
                orig_read_text(real_toml, encoding=encoding, errors=errors)
                if self == link_toml
                else orig_read_text(self, encoding=encoding, errors=errors)
            ),
        )

    env_file = tmp_path / "codex-tg.env"
    env_file.write_text(
        'TELEGRAM_BOT_TOKEN="123456:abcdefghijklmnopqrstuv"\nALLOWED_USER_ID="1"\nALLOWED_CHAT_ID="2"\n',
        encoding="utf-8",
    )

    migrate_configurations(
        root=root,
        codex_home=codex_home,
        env_file=env_file,
        target_version="3.1.1",
        config_public_key=Path("/etc/codex-tg-config.pub"),
    )
    if real_symlink:
        assert link_toml.is_symlink()
        assert link_toml.resolve() == real_toml.resolve()
    else:
        assert not link_toml.exists()
    parsed = tomllib.loads(real_toml.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5.4"
    assert parsed["features"]["multi_agent_v2"] is True
