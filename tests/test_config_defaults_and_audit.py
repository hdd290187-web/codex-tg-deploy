from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from codex_cli_bin import bundled_codex_path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib

from codex_deploy.app import ConfigTemplateBody, default_config_template
from codex_tg.config_audit import (
    _classify_codex_stderr,
    audit_claude,
    audit_codex,
    validate_claude_document,
    validate_codex_document,
)
from codex_tg.config_defaults import (
    CLAUDE_BASELINE_VERSION,
    CLAUDE_EFFORT_LEVELS,
    CLAUDE_MODEL_PRESETS,
    CODEX_AGENTS_SCALAR_KEYS,
    CODEX_BASELINE_VERSION,
    CODEX_MODEL_PRESETS,
    CODEX_REASONING_EFFORTS,
    CODEX_STABLE_FEATURES,
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_EFFORT,
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_PLAN_EFFORT,
    DEFAULT_CODEX_REASONING_SUMMARY,
    DEFAULT_CODEX_VERBOSITY,
    MANAGED_TEMPLATE_FIELDS,
    ClaudeTemplateOptions,
    CodexTemplateOptions,
    build_claude_settings,
    build_codex_config,
    extract_claude_template_defaults,
    extract_codex_template_defaults,
    is_valid_model_name,
    render_claude_settings,
    render_codex_config,
    render_default_template,
    validate_claude_settings,
    validate_codex_config,
    validate_template_text,
)


def test_codex_default_template_structure_and_real_runtime_audit(tmp_path: Path) -> None:
    assert CODEX_BASELINE_VERSION == "0.174.0"
    assert DEFAULT_CODEX_MODEL == "gpt-6.3-astra"
    assert DEFAULT_CODEX_EFFORT == "xhigh"
    assert DEFAULT_CODEX_PLAN_EFFORT == "xhigh"
    assert DEFAULT_CODEX_REASONING_SUMMARY == "detailed"
    assert DEFAULT_CODEX_VERBOSITY == "medium"
    assert CODEX_MODEL_PRESETS == ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra")
    assert CLAUDE_MODEL_PRESETS == ("sonnet", "opus", "opus[1m]", "sonnet[1m]", "haiku")
    assert set(CODEX_STABLE_FEATURES) == {
        "api_key_model_discovery", "image_generation", "goals", "memories", "multi_agent_v2",
    }
    assert {"default_subagent_model", "default_subagent_reasoning_effort", "interrupt_message"} <= CODEX_AGENTS_SCALAR_KEYS
    assert "codex" in MANAGED_TEMPLATE_FIELDS and "claude" in MANAGED_TEMPLATE_FIELDS

    rendered = render_default_template("codex")
    report = validate_template_text("codex", rendered)
    assert report.valid, report.errors
    assert report.baseline_version == "0.174.0"

    # Ensure zero stale hardcoded context limits or placeholder base_url remain in rendered template.
    assert "1050000" not in rendered
    assert "850000" not in rendered
    assert "https://api.openai.com/v1" not in rendered
    assert "websocket_connect_timeout_ms" not in rendered

    doc = tomllib.loads(rendered)
    assert doc["model_provider"] == "codex_tg"
    assert doc["model"] == "gpt-6.3-astra"
    assert doc["review_model"] == "gpt-6.2-sol"
    assert doc["model_reasoning_effort"] == "xhigh"
    assert doc["plan_mode_reasoning_effort"] == "xhigh"
    assert doc["model_reasoning_summary"] == "detailed"
    assert doc["model_verbosity"] == "medium"
    assert doc["model_context_window"] == 872_000
    assert doc["model_auto_compact_token_limit"] == 740_000
    assert doc["approval_policy"] == "never"
    assert doc["sandbox_mode"] == "danger-full-access"
    assert doc["web_search"] == "live"

    features = doc["features"]
    assert set(features) == set(CODEX_STABLE_FEATURES)
    for flag in CODEX_STABLE_FEATURES:
        assert features[flag] is True
    assert "multi_agent" not in features
    assert "responses_websockets" not in features

    agents = doc["agents"]
    assert agents["enabled"] is True
    assert agents["max_threads"] == 6
    assert agents["job_max_runtime_seconds"] == 1800
    assert "max_concurrent_threads_per_session" not in agents

    provider = doc["model_providers"]["codex_tg"]
    assert provider["name"] == "Codex TG Relay"
    assert provider["base_url"] == "https://api.openzzai.com/v1"
    assert provider["model_catalog_url"] == provider["base_url"] + "/models"
    assert "experimental_bearer_token" not in provider
    assert provider["env_key"] == "CODEX_TG_API_KEY"
    assert provider["wire_api"] == "responses"
    assert provider["requires_openai_auth"] is False
    # Default omits supports_websockets (native HTTP SSE) and documents opt-in via comment.
    assert "supports_websockets" not in provider
    assert "websocket_connect_timeout_ms" not in provider
    non_comment_lines = [
        line.strip() for line in rendered.splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line.startswith("supports_websockets") for line in non_comment_lines)
    comment_lines = [line.strip() for line in rendered.splitlines() if line.strip().startswith("#")]
    assert any("HTTP SSE" in line and "supports_websockets = true" in line for line in comment_lines)
    assert provider["request_max_retries"] == 4
    assert provider["stream_max_retries"] == 5
    assert provider["stream_idle_timeout_ms"] == 300_000

    config_path = tmp_path / "config.toml"
    config_path.write_text(rendered, encoding="utf-8")
    result = audit_codex(config_path, str(bundled_codex_path()))
    assert result.state == "正常", result.detail
    assert "Responses" in result.detail
    assert "context=872000, auto_compact=740000" in result.detail
    assert "WebSocket=default(HTTP SSE)" in result.detail

    # Explicit supports_websockets = true and false are both valid and audited accurately.
    ws_true_text = render_codex_config(
        CodexTemplateOptions(supports_websockets=True, websocket_connect_timeout_ms=15_000)
    )
    ws_true_doc = tomllib.loads(ws_true_text)
    assert ws_true_doc["model_providers"]["codex_tg"]["supports_websockets"] is True
    assert ws_true_doc["model_providers"]["codex_tg"]["websocket_connect_timeout_ms"] == 15_000
    assert "responses_websockets" not in ws_true_doc["features"]
    ws_true_path = tmp_path / "ws_true.toml"
    ws_true_path.write_text(ws_true_text, encoding="utf-8")
    ws_true_audit = audit_codex(ws_true_path, str(bundled_codex_path()))
    assert ws_true_audit.state == "正常", ws_true_audit.detail
    assert "WebSocket=enabled" in ws_true_audit.detail

    ws_false_text = render_codex_config(CodexTemplateOptions(supports_websockets=False))
    ws_false_doc = tomllib.loads(ws_false_text)
    assert ws_false_doc["model_providers"]["codex_tg"]["supports_websockets"] is False
    assert "responses_websockets" not in ws_false_doc["features"]
    ws_false_path = tmp_path / "ws_false.toml"
    ws_false_path.write_text(ws_false_text, encoding="utf-8")
    ws_false_audit = audit_codex(ws_false_path, str(bundled_codex_path()))
    assert ws_false_audit.state == "正常", ws_false_audit.detail
    assert "WebSocket=disabled" in ws_false_audit.detail


def test_codex_template_options_and_agent_role_table(tmp_path: Path) -> None:
    rendered = render_codex_config(
        CodexTemplateOptions(
            provider_id="custom_relay",
            provider_name="Custom Relay",
            base_url="https://relay.example.invalid/v1",
            model="gpt-6.2-sol",
            effort="high",
            context_window=500_000,
            auto_compact_token_limit=400_000,
            agents_max_depth=2,
            agents_default_subagent_model="gpt-6.2-astra",
            agents_default_subagent_reasoning_effort="medium",
            agents_interrupt_message=True,
        )
    )
    doc = tomllib.loads(rendered)
    assert doc["model_provider"] == "custom_relay"
    assert doc["model_reasoning_effort"] == "high"
    assert doc["plan_mode_reasoning_effort"] == "high"
    assert doc["model_context_window"] == 500_000
    assert doc["model_auto_compact_token_limit"] == 400_000
    assert doc["agents"]["max_depth"] == 2
    assert doc["agents"]["default_subagent_model"] == "gpt-6.2-astra"
    assert doc["agents"]["default_subagent_reasoning_effort"] == "medium"
    assert doc["agents"]["interrupt_message"] is True
    assert doc["model_providers"]["custom_relay"]["base_url"] == "https://relay.example.invalid/v1"

    with_role = rendered + '\n[agents.reviewer]\ndescription = "Code reviewer"\nnickname_candidates = ["rev"]\n'
    assert validate_template_text("codex", with_role).valid

    config_path = tmp_path / "config.toml"
    config_path.write_text(with_role, encoding="utf-8")
    result = audit_codex(config_path, str(bundled_codex_path()))
    assert result.state == "正常", result.detail
    assert "context=500000, auto_compact=400000" in result.detail

    # Explicit single-field window overrides (context only, compact only) are valid and clearly summarized.
    ctx_only_path = tmp_path / "ctx_only.toml"
    ctx_only_path.write_text(
        render_codex_config(CodexTemplateOptions(context_window=272_000, auto_compact_token_limit=None)), encoding="utf-8"
    )
    ctx_only_res = audit_codex(ctx_only_path, str(bundled_codex_path()))
    assert ctx_only_res.state == "正常", ctx_only_res.detail
    assert "context=272000, auto_compact=Runtime 默认" in ctx_only_res.detail

    compact_only_path = tmp_path / "compact_only.toml"
    compact_only_path.write_text(
        render_codex_config(CodexTemplateOptions(context_window=None, auto_compact_token_limit=220_000)),
        encoding="utf-8",
    )
    compact_only_res = audit_codex(compact_only_path, str(bundled_codex_path()))
    assert compact_only_res.state == "正常", compact_only_res.detail
    assert "context=Runtime 默认, auto_compact=220000" in compact_only_res.detail


def test_codex_agents_v0174_fields_and_model_name_validation(tmp_path: Path) -> None:
    # Model name validation boundaries (supports Claude [1m] suffix & provider prefixes; blocks traversal/whitespace/control).
    for valid_name in (
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "sonnet",
        "opus[1m]",
        "sonnet[1m]",
        "claude-opus-4-6[1m]",
        "openai/gpt-6.2-sol",
        "a" * 128,
    ):
        assert is_valid_model_name(valid_name) is True, valid_name

    for invalid_name in (
        "",
        " ",
        " opus",
        "opus ",
        "opus[]",
        "opus[1m",
        "../etc/passwd",
        "foo..bar",
        "a\nb",
        "a\rb",
        "a b",
        "opus\n",
        "a" * 129,
        "a" * 125 + "[1m]",
        None,
        123,
    ):
        assert is_valid_model_name(invalid_name) is False, repr(invalid_name)

    # All 8 Codex effort levels (including none and ultra) are accepted for [agents].default_subagent_reasoning_effort.
    for effort in CODEX_REASONING_EFFORTS:
        cfg = build_codex_config(
            CodexTemplateOptions(
                agents_default_subagent_model="openai/gpt-6.2-astra",
                agents_default_subagent_reasoning_effort=effort,
                agents_interrupt_message=False,
            )
        )
        assert validate_codex_config(cfg) == []

    # Real bundled codex audit with [agents] 0.174.0 fields.
    agents_toml = render_codex_config(
        CodexTemplateOptions(
            agents_default_subagent_model="gpt-6.2-astra",
            agents_default_subagent_reasoning_effort="ultra",
            agents_interrupt_message=True,
        )
    )
    agents_path = tmp_path / "agents.toml"
    agents_path.write_text(agents_toml, encoding="utf-8")
    audit_res = audit_codex(agents_path, str(bundled_codex_path()))
    assert audit_res.state == "正常", audit_res.detail

    # Negative validation for new [agents] keys and top-level model format.
    bad_doc = build_codex_config()
    bad_doc["model"] = "../etc/passwd"
    bad_doc["agents"]["default_subagent_model"] = "foo..bar"
    bad_doc["agents"]["default_subagent_reasoning_effort"] = "turbo"
    bad_doc["agents"]["interrupt_message"] = "yes"
    errs = validate_codex_config(bad_doc)
    assert any("model=" in e and "格式无效" in e for e in errs)
    assert any("[agents].default_subagent_model 无效" in e for e in errs)
    assert any("[agents].default_subagent_reasoning_effort=" in e for e in errs)
    assert any("[agents].interrupt_message 必须是布尔值" in e for e in errs)

    # Extraction helpers parse valid custom templates and fall back gracefully on invalid input.
    custom_codex = render_codex_config(
        CodexTemplateOptions(
            model="gpt-6.2-astra",
            effort="medium",
            plan_effort="ultra",
            verbosity="low",
        )
    )
    assert extract_codex_template_defaults(custom_codex) == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "medium",
        "plan_reasoning_effort": "ultra",
        "verbosity": "low",
    }
    assert extract_codex_template_defaults("not = [valid toml") == {
        "model": DEFAULT_CODEX_MODEL,
        "reasoning_effort": DEFAULT_CODEX_EFFORT,
        "plan_reasoning_effort": DEFAULT_CODEX_PLAN_EFFORT,
        "verbosity": DEFAULT_CODEX_VERBOSITY,
    }
    # When plan_mode_reasoning_effort is omitted in template, it follows extracted reasoning_effort.
    assert extract_codex_template_defaults('model = "gpt-6.2-astra"\nmodel_reasoning_effort = "xhigh"\n') == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "xhigh",
        "plan_reasoning_effort": "xhigh",
        "verbosity": DEFAULT_CODEX_VERBOSITY,
    }

    custom_claude = render_claude_settings(ClaudeTemplateOptions(model="opus[1m]", effort="max"))
    assert extract_claude_template_defaults(custom_claude) == {
        "model": "opus[1m]",
        "effort": "max",
    }
    assert extract_claude_template_defaults("{invalid json") == {
        "model": DEFAULT_CLAUDE_MODEL,
        "effort": DEFAULT_CLAUDE_EFFORT,
    }


def test_codex_negative_cases_rejected(tmp_path: Path) -> None:
    base = build_codex_config()

    # 1. supports_websockets omitted / false / true are all valid; non-boolean values must be rejected
    ws_disabled = build_codex_config(CodexTemplateOptions(supports_websockets=False))
    assert validate_codex_config(ws_disabled) == []

    ws_enabled = build_codex_config(CodexTemplateOptions(supports_websockets=True))
    assert validate_codex_config(ws_enabled) == []

    for bad_ws_val in ("yes", 1, "false"):
        ws_bad = build_codex_config()
        ws_bad["model_providers"]["codex_tg"]["supports_websockets"] = bad_ws_val
        errors = validate_codex_config(ws_bad)
        assert any("codex_tg" in e and "supports_websockets 必须是布尔值" in e for e in errors), (
            bad_ws_val,
            errors,
        )

    ws_bad_path = tmp_path / "ws_non_bool.toml"
    ws_bad_path.write_text(
        render_codex_config() + 'supports_websockets = "false"\n',
        encoding="utf-8",
    )
    ws_audit = audit_codex(ws_bad_path)
    assert ws_audit.state == "异常"
    assert "supports_websockets 必须是布尔值" in ws_audit.detail

    gateway_dir = str(Path(__file__).resolve().parents[1] / "gateway")
    ws_bad_cli = subprocess.run(
        [sys.executable, "-m", "codex_tg.config_defaults", "validate", "--engine", "codex", str(ws_bad_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": gateway_dir, "PYTHONUTF8": "1"},
        check=False,
    )
    assert ws_bad_cli.returncode != 0
    assert "supports_websockets" in ws_bad_cli.stderr

    # 1b. Secondary provider with non-bool supports_websockets must be rejected; bool false/true/omitted allowed
    for bad_sec_val in ("yes", 1, "false"):
        secondary_bad = build_codex_config()
        secondary_bad["model_providers"]["backup"] = {
            "name": "Backup",
            "base_url": "https://backup.example.invalid/v1",
            "supports_websockets": bad_sec_val,
        }
        sec_errors = validate_codex_config(secondary_bad)
        assert any("backup" in e and "supports_websockets 必须是布尔值" in e for e in sec_errors), (
            bad_sec_val,
            sec_errors,
        )

    secondary_ok = build_codex_config()
    secondary_ok["model_providers"]["backup_false"] = {"supports_websockets": False}
    secondary_ok["model_providers"]["backup_true"] = {"supports_websockets": True}
    secondary_ok["model_providers"]["backup_omitted"] = {"name": "Backup"}
    assert validate_codex_config(secondary_ok) == []

    # 2. Deprecated [features].multi_agent must be rejected
    deprecated = build_codex_config()
    deprecated["features"]["multi_agent"] = True
    assert any("multi_agent" in e for e in validate_codex_config(deprecated))
    assert validate_codex_document(deprecated) is not None

    # 3. Unknown scalar key in [agents] (e.g. max_spawn_depth = 2) must be rejected
    bad_agents = build_codex_config()
    bad_agents["agents"]["max_spawn_depth"] = 2
    assert any("max_spawn_depth" in e for e in validate_codex_config(bad_agents))

    # 4. Duplicate alias max_threads + max_concurrent_threads_per_session must be rejected
    dup_agents = build_codex_config()
    dup_agents["agents"]["max_concurrent_threads_per_session"] = 6
    assert any("max_concurrent_threads_per_session" in e for e in validate_codex_config(dup_agents))

    # 5. Python bool-as-int trap on context_window, compact_limit, retries, agents
    bool_window = build_codex_config()
    bool_window["model_context_window"] = True
    assert any("model_context_window" in e for e in validate_codex_config(bool_window))

    bool_compact = build_codex_config()
    bool_compact["model_auto_compact_token_limit"] = True
    assert any("model_auto_compact_token_limit" in e for e in validate_codex_config(bool_compact))

    bool_retries = build_codex_config()
    bool_retries["model_providers"]["codex_tg"]["request_max_retries"] = True
    assert any("request_max_retries" in e for e in validate_codex_config(bool_retries))

    # 6. compact >= context must be rejected
    bad_limits = build_codex_config()
    bad_limits["model_context_window"] = 500_000
    bad_limits["model_auto_compact_token_limit"] = 500_000
    assert any("自动压缩阈值" in e for e in validate_codex_config(bad_limits))

    # 7. Invalid enums (including removed approval_policy = "untrusted") must be rejected
    bad_enum = build_codex_config()
    bad_enum["approval_policy"] = "untrusted"
    bad_enum["sandbox_mode"] = "invalid-mode"
    bad_enum["web_search"] = "always"
    bad_enum["model_reasoning_effort"] = "extreme"
    enum_errors = validate_codex_config(bad_enum)
    assert len(enum_errors) >= 4

    # Ensure base itself stayed clean
    assert validate_codex_config(base) == []


def test_codex_audit_detects_unknown_top_level_key_and_stderr_patterns(tmp_path: Path) -> None:
    unknown_key_path = tmp_path / "unknown.toml"
    unknown_key_path.write_text("newer_cli_only = true\n" + render_codex_config(), encoding="utf-8")
    result = audit_codex(unknown_key_path, str(bundled_codex_path()))
    assert result.state == "警告", result.detail
    assert "忽略配置项" in result.detail

    inv = _classify_codex_stderr(
        "ERROR codex_app_server: Invalid configuration; using defaults. bad key"
    )
    assert inv is not None and inv.state == "异常"

    malformed = _classify_codex_stderr(
        "ERROR codex_app_server: Ignoring malformed agent role definition: duplicate field"
    )
    assert malformed is not None and malformed.state == "异常"

    dep = _classify_codex_stderr(
        "ERROR codex_app_server: `[features].multi_agent` is deprecated."
    )
    assert dep is not None and dep.state == "警告"

    ign = _classify_codex_stderr("user (config.toml): `foo` is ignored.")
    assert ign is not None and ign.state == "警告"


def test_claude_default_template_and_all_five_effort_levels(tmp_path: Path) -> None:
    assert CLAUDE_BASELINE_VERSION == "2.1.332"
    assert CLAUDE_EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")

    rendered = render_default_template("claude")
    report = validate_template_text("claude", rendered)
    assert report.valid, report.errors
    assert report.baseline_version == "2.1.332"

    doc = json.loads(rendered)
    assert doc["model"] == "sonnet"
    assert doc["effortLevel"] == "high"
    assert doc["language"] == "chinese"
    assert doc["autoCompactEnabled"] is True
    assert doc["autoMemoryEnabled"] is True
    assert doc["fileCheckpointingEnabled"] is True
    assert doc["showThinkingSummaries"] is True
    assert doc["permissions"] == {"defaultMode": "bypassPermissions"}
    assert "modelSettings" not in doc
    assert "mcpServers" not in doc

    # Explicit [1m] Claude context-window suffix models are accepted; malformed/traversal models rejected.
    for valid_claude_model in ("opus[1m]", "sonnet[1m]", "claude-opus-4-6[1m]"):
        cfg_1m = build_claude_settings(ClaudeTemplateOptions(model=valid_claude_model))
        assert validate_claude_settings(cfg_1m) == []
    for bad_claude_model in ("opus[]", "opus[1m", "../etc/passwd", "a..b", "a\nb", " opus"):
        bad_doc = build_claude_settings()
        bad_doc["model"] = bad_claude_model
        assert any("model" in e for e in validate_claude_settings(bad_doc)), bad_claude_model

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(rendered, encoding="utf-8")
    result = audit_claude(settings_path)
    assert result.state == "正常", result.detail
    assert "bypassPermissions" in result.detail
    assert "--autocompact" in result.detail
    assert "--forward-subagent-text" in result.detail


@pytest.mark.parametrize("effort", ("low", "medium", "high", "xhigh", "max"))
def test_claude_all_five_efforts_accepted_top_level_and_nested(tmp_path: Path, effort: str) -> None:
    rendered = render_claude_settings(
        ClaudeTemplateOptions(
            effort=effort,
            model_settings={"opus": {"effortLevel": effort}},
        )
    )
    report = validate_template_text("claude", rendered)
    assert report.valid, report.errors

    path = tmp_path / f"settings-{effort}.json"
    path.write_text(rendered, encoding="utf-8")
    result = audit_claude(path)
    assert result.state == "正常", result.detail
    assert f"effort={effort}" in result.detail


def test_claude_negative_cases_and_help_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_effort = build_claude_settings()
    bad_effort["effortLevel"] = "ultra"
    assert any("effortLevel" in e for e in validate_claude_settings(bad_effort))

    bad_nested = build_claude_settings()
    bad_nested["modelSettings"] = {"opus": {"effortLevel": "turbo"}}
    assert any("modelSettings.opus.effortLevel" in e for e in validate_claude_settings(bad_nested))

    legacy_shape = {"modelSettings": {"effortLevel": "high"}}
    err = validate_claude_document(legacy_shape)
    assert err is not None and "modelSettings.effortLevel" in err

    bad_perms = build_claude_settings()
    bad_perms["permissions"] = {"defaultMode": "bogus", "deny": "not-a-list"}
    perm_errors = validate_claude_settings(bad_perms)
    assert len(perm_errors) == 2

    bad_bool = build_claude_settings()
    bad_bool["autoCompactEnabled"] = "yes"
    assert any("autoCompactEnabled" in e for e in validate_claude_settings(bad_bool))

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(render_claude_settings(), encoding="utf-8")

    # Mock Claude CLI --help probe with all required v3.0 flags
    def fake_run_ok(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=(
                "Usage: claude [options]\n"
                "  --permission-mode <mode>\n"
                "  --dangerously-skip-permissions\n"
                "  --effort <level>\n"
                "  --autocompact\n"
                "  --forward-subagent-text\n"
                "  --output-format <format>\n"
            ),
            stderr="",
        )

    monkeypatch.setattr("codex_tg.config_audit.subprocess.run", fake_run_ok)
    ok_res = audit_claude(settings_path, "claude")
    assert ok_res.state == "正常", ok_res.detail

    # Mock Claude CLI --help missing --forward-subagent-text
    def fake_run_missing(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="--permission-mode --dangerously-skip-permissions --effort --output-format\n",
            stderr="",
        )

    monkeypatch.setattr("codex_tg.config_audit.subprocess.run", fake_run_missing)
    missing_res = audit_claude(settings_path, "claude")
    assert missing_res.state == "异常"
    assert "--autocompact" in missing_res.detail
    assert "--forward-subagent-text" in missing_res.detail


def test_config_defaults_cli_render_and_validate(tmp_path: Path) -> None:
    gateway_dir = str(Path(__file__).resolve().parents[1] / "gateway")
    cli_env = {**os.environ, "PYTHONPATH": gateway_dir, "PYTHONUTF8": "1"}

    codex_out = tmp_path / "codex.toml"
    proc_render = subprocess.run(
        [
            sys.executable,
            "-m",
            "codex_tg.config_defaults",
            "render",
            "--engine",
            "codex",
            "--output",
            str(codex_out),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_render.returncode == 0, proc_render.stderr
    meta = json.loads(proc_render.stdout)
    assert meta["engine"] == "codex"
    assert meta["baseline_version"] == CODEX_BASELINE_VERSION
    assert codex_out.read_text(encoding="utf-8") == render_default_template("codex")

    proc_val_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "codex_tg.config_defaults",
            "validate",
            "--engine",
            "codex",
            str(codex_out),
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_val_ok.returncode == 0, proc_val_ok.stderr
    assert json.loads(proc_val_ok.stdout)["valid"] is True

    # Stdin validation of Claude template with max effort
    claude_max = render_claude_settings(ClaudeTemplateOptions(effort="max"))
    proc_stdin = subprocess.run(
        [sys.executable, "-m", "codex_tg.config_defaults", "validate", "--engine", "claude", "-"],
        input=claude_max,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_stdin.returncode == 0, proc_stdin.stderr

    # Invalid file (non-bool supports_websockets) exits non-zero with clear error
    bad_file = tmp_path / "bad.toml"
    bad_file.write_text(
        render_codex_config() + 'supports_websockets = "yes"\n',
        encoding="utf-8",
    )
    proc_bad = subprocess.run(
        [sys.executable, "-m", "codex_tg.config_defaults", "validate", "--engine", "codex", str(bad_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_bad.returncode != 0
    assert "supports_websockets" in proc_bad.stderr


def test_deployment_center_uses_single_authoritative_template_source() -> None:
    assert default_config_template("codex") == render_default_template("codex")
    assert default_config_template("claude") == render_default_template("claude")

    claude_max_body = ConfigTemplateBody(
        engine="claude",
        content=render_claude_settings(ClaudeTemplateOptions(effort="max")),
    )
    assert claude_max_body.engine == "claude"

    codex_valid = ConfigTemplateBody(engine="codex", content=render_default_template("codex"))
    assert codex_valid.engine == "codex"

    # Accept explicit supports_websockets = false and supports_websockets = true
    assert (
        ConfigTemplateBody(
            engine="codex",
            content=render_codex_config(CodexTemplateOptions(supports_websockets=False)),
        ).engine
        == "codex"
    )
    assert (
        ConfigTemplateBody(
            engine="codex",
            content=render_codex_config(CodexTemplateOptions(supports_websockets=True)),
        ).engine
        == "codex"
    )

    # Reject non-boolean supports_websockets with explicit readable Chinese message
    with pytest.raises(ValueError, match="supports_websockets 必须是布尔值"):
        ConfigTemplateBody(
            engine="codex",
            content=render_codex_config() + "supports_websockets = 1\n",
        )

    # Reject deprecated [features].multi_agent = true
    with pytest.raises(ValueError, match="multi_agent"):
        ConfigTemplateBody(
            engine="codex",
            content=render_codex_config().replace("multi_agent_v2 = true", "multi_agent = true"),
        )

    # Reject removed approval_policy = "untrusted"
    with pytest.raises(ValueError, match="approval_policy"):
        ConfigTemplateBody(
            engine="codex",
            content=render_codex_config().replace('approval_policy = "never"', 'approval_policy = "untrusted"'),
        )


def test_discovery_flag_does_not_allow_credentials_in_templates() -> None:
    default = render_codex_config()
    for content in (
        default.replace("api_key_model_discovery = true", 'api_key_model_discovery = "opaque"'),
        default + 'experimental_bearer_token = "opaque"\n',
        default + 'api_key_model_discovery = true\n',
    ):
        with pytest.raises(ValueError, match="模板不能包含"):
            ConfigTemplateBody(engine="codex", content=content)


def test_utf8_bom_handled_by_validator_and_cli(tmp_path: Path) -> None:
    codex_bom = "\ufeff" + render_codex_config()
    claude_bom = "\ufeff" + render_claude_settings()

    assert validate_template_text("codex", codex_bom).valid
    assert validate_template_text("claude", claude_bom).valid
    assert ConfigTemplateBody(engine="codex", content=codex_bom).engine == "codex"
    assert ConfigTemplateBody(engine="claude", content=claude_bom).engine == "claude"

    bom_file = tmp_path / "codex-bom.toml"
    bom_file.write_bytes(render_codex_config().encode("utf-8-sig"))
    assert audit_codex(bom_file).state == "正常"

    gateway_dir = str(Path(__file__).resolve().parents[1] / "gateway")
    cli_env = {**os.environ, "PYTHONPATH": gateway_dir, "PYTHONUTF8": "1"}
    proc_file = subprocess.run(
        [sys.executable, "-m", "codex_tg.config_defaults", "validate", "--engine", "codex", str(bom_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_file.returncode == 0, proc_file.stderr

    proc_stdin = subprocess.run(
        [sys.executable, "-m", "codex_tg.config_defaults", "validate", "--engine", "claude", "-"],
        input=claude_bom,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=cli_env,
        check=False,
    )
    assert proc_stdin.returncode == 0, proc_stdin.stderr
