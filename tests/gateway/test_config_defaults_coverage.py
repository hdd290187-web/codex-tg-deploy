"""Comprehensive validation edge-case and in-process CLI tests for codex_tg.config_defaults."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from codex_tg import config_defaults as cd


def test_config_defaults_codex_validation_branches() -> None:
    assert cd._is_valid_http_url(123) is False
    assert cd._is_valid_http_url("   ") is False
    assert cd._is_valid_http_url("ftp://example.invalid") is False
    assert cd._is_valid_http_url("https://example.invalid/v1") is True

    with pytest.raises(ValueError, match="Invalid CodexTemplateOptions"):
        cd.build_codex_config(cd.CodexTemplateOptions(base_url="not-a-url"))

    with pytest.raises(ValueError, match="Unsupported engine"):
        cd.render_default_template("unknown")

    assert cd.validate_codex_config("not-a-dict") == ["TOML 根节点必须是对象"]

    # Missing model_provider & non-dict model_providers
    errs_missing = cd.validate_codex_config({"model_providers": "bad"})
    assert any("缺少有效的 model_provider" in e for e in errs_missing)
    assert any("model_providers 必须是对象" in e for e in errs_missing)

    # Provider table missing for model_provider
    errs_no_tbl = cd.validate_codex_config({"model_provider": "p1", "model_providers": {}})
    assert any("没有对应的 [model_providers.p1]" in e for e in errs_no_tbl)

    # Active provider is not a dict
    errs_bad_prov = cd.validate_codex_config({"model_provider": "p1", "model_providers": {"p1": "str"}})
    assert any("model_providers.p1 必须是对象" in e for e in errs_bad_prov)

    # All invalid fields on active provider + secondary provider errors + top-level / features / agents errors
    doc = cd.build_codex_config()
    doc["model"] = "   "
    doc["model_providers"]["codex_tg"].update(
        {
            "name": "",
            "wire_api": "chat_completions",
            "base_url": "ftp://invalid",
            "env_key": "",
            "requires_openai_auth": "no",
            "supports_websockets": "yes",
            "request_max_retries": -1,
        }
    )
    doc["model_providers"]["sec_non_dict"] = "bad"
    doc["model_providers"]["sec_ws_false"] = {"supports_websockets": False}
    doc["model_providers"]["sec_ws_bad"] = {"supports_websockets": 1}
    doc["model_providers"]["sec_no_ws"] = {"name": "ok"}
    doc["features"] = {"goals": "yes"}
    doc["agents"] = {
        "enabled": "yes",
        "max_threads": 0,
        "role_empty": {},
        "role_bad": {"description": "", "config_file": "", "nickname_candidates": ["ok", ""]},
    }
    errs = cd.validate_codex_config(doc)
    for expected in (
        "缺少非空 name",
        "wire_api 必须为 'responses'",
        "base_url 无效",
        "env_key 必须是非空字符串",
        "requires_openai_auth 必须是布尔值",
        "provider codex_tg 的 supports_websockets 必须是布尔值",
        "request_max_retries 必须是非负整数",
        "model_providers.sec_non_dict 必须是对象",
        "provider sec_ws_bad 的 supports_websockets 必须是布尔值",
        "model 必须是非空字符串",
        "[features].goals 必须是布尔值",
        "[agents].enabled 必须是布尔值",
        "[agents].max_threads 必须是正整数",
        "[agents.role_empty] 必须定义非空 description 或 config_file",
        "[agents.role_bad].description 必须是非空字符串",
        "[agents.role_bad].config_file 必须是非空字符串",
        "[agents.role_bad].nickname_candidates 必须是非空字符串数组",
    ):
        assert any(expected in e for e in errs), f"missing {expected!r} in {errs}"
    assert not any("sec_ws_false" in e for e in errs)

    # Non-dict features & non-dict agents
    doc2 = cd.build_codex_config()
    doc2["features"] = "bad"
    doc2["agents"] = "bad"
    errs2 = cd.validate_codex_config(doc2)
    assert any("[features] 必须是表对象" in e for e in errs2)
    assert any("[agents] 必须是表对象" in e for e in errs2)

    # Empty string base_url present in provider must be rejected, while omitted base_url is accepted
    doc_empty_url = cd.build_codex_config()
    doc_empty_url["model_providers"]["codex_tg"]["base_url"] = ""
    assert any("base_url 无效" in e for e in cd.validate_codex_config(doc_empty_url))

    # Context window / compact token limit single-field and negative int edge cases
    assert cd.validate_codex_config(
        cd.build_codex_config(cd.CodexTemplateOptions(context_window=272_000, auto_compact_token_limit=None))
    ) == []
    assert cd.validate_codex_config(
        cd.build_codex_config(cd.CodexTemplateOptions(context_window=None, auto_compact_token_limit=220_000))
    ) == []
    doc_neg_ctx = cd.build_codex_config()
    doc_neg_ctx["model_context_window"] = 0
    doc_neg_ctx["model_auto_compact_token_limit"] = -10
    errs_limits = cd.validate_codex_config(doc_neg_ctx)
    assert any("model_context_window 必须是正整数" in e for e in errs_limits)
    assert any("model_auto_compact_token_limit 必须是正整数" in e for e in errs_limits)

    # New [agents] scalar fields validation branches
    doc_bad_agents = cd.build_codex_config()
    doc_bad_agents["agents"]["default_subagent_model"] = "../bad"
    doc_bad_agents["agents"]["default_subagent_reasoning_effort"] = "invalid"
    doc_bad_agents["agents"]["interrupt_message"] = 1
    errs_agents = cd.validate_codex_config(doc_bad_agents)
    assert any("[agents].default_subagent_model 无效" in e for e in errs_agents)
    assert any("[agents].default_subagent_reasoning_effort=" in e for e in errs_agents)
    assert any("[agents].interrupt_message 必须是布尔值" in e for e in errs_agents)


def test_config_defaults_claude_validation_and_template_text_errors() -> None:
    cfg_with_mcp = cd.build_claude_settings(
        cd.ClaudeTemplateOptions(mcp_servers={"delivery": {"command": "python"}})
    )
    assert cfg_with_mcp["mcpServers"]["delivery"] == {"command": "python"}

    with pytest.raises(ValueError, match="Invalid ClaudeTemplateOptions"):
        cd.build_claude_settings(cd.ClaudeTemplateOptions(effort="invalid"))

    assert cd.validate_claude_settings([]) == ["JSON 根节点必须是对象"]

    bad_claude = {
        "model": "",
        "language": 123,
        "permissions": "not-dict",
        "modelSettings": "not-dict",
        "mcpServers": "not-dict",
    }
    errs = cd.validate_claude_settings(bad_claude)
    assert any("model 必须是非空字符串" in e for e in errs)
    assert any("language 必须是非空字符串" in e for e in errs)
    assert any("permissions 必须是对象" in e for e in errs)
    assert any("modelSettings 必须是按模型名映射的对象" in e for e in errs)
    assert any("mcpServers 必须是对象" in e for e in errs)

    bad_nested = {
        "modelSettings": {"opus": "not-dict"},
        "mcpServers": {"srv": "not-dict"},
    }
    errs_nested = cd.validate_claude_settings(bad_nested)
    assert any("modelSettings.opus 必须是对象" in e for e in errs_nested)
    assert any("mcpServers.srv 必须是对象" in e for e in errs_nested)

    # validate_template_text syntax errors & unsupported engine
    bad_toml = cd.validate_template_text("codex", "broken = [toml")
    assert bad_toml.valid is False and "TOML 无效" in bad_toml.errors[0]

    bad_json = cd.validate_template_text("claude", "{broken")
    assert bad_json.valid is False and "JSON 无效" in bad_json.errors[0]

    with pytest.raises(ValueError, match="Unsupported engine"):
        cd.validate_template_text("other", "{}")


def test_config_defaults_cli_main_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # render to stdout (plain)
    assert cd.main(["render", "--engine", "codex"]) == 0
    assert 'model_provider = "codex_tg"' in capsys.readouterr().out

    # render to file with --json
    claude_out = tmp_path / "sub" / "settings.json"
    assert cd.main(["render", "--engine", "claude", "--output", str(claude_out), "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["engine"] == "claude"
    assert claude_out.is_file()

    # render to file without --json (silent stdout)
    codex_out = tmp_path / "config.toml"
    assert cd.main(["render", "--engine", "codex", "--output", str(codex_out)]) == 0
    assert capsys.readouterr().out == ""
    assert codex_out.is_file()

    # validate valid file (plain + --json)
    assert cd.main(["validate", "--engine", "codex", str(codex_out)]) == 0
    assert "OK (codex baseline" in capsys.readouterr().out

    assert cd.main(["validate", "--engine", "claude", str(claude_out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True

    # validate missing file (plain + --json)
    missing = tmp_path / "missing.toml"
    assert cd.main(["validate", "--engine", "codex", str(missing)]) == 1
    assert "配置文件不存在" in capsys.readouterr().err

    assert cd.main(["validate", "--engine", "claude", str(missing), "--json"]) == 1
    missing_json = json.loads(capsys.readouterr().out)
    assert missing_json["valid"] is False

    # validate invalid stdin (plain)
    monkeypatch.setattr(cd.sys, "stdin", io.StringIO('{"effortLevel": "ultra"}'))
    assert cd.main(["validate", "--engine", "claude", "-"]) == 1
    assert "ERROR:" in capsys.readouterr().err
