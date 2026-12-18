"""Comprehensive command, <= 2-level callback tree, settings, syncconfig, backup, diagnose, and ops tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from _commander_doubles import (
    FakeEngine,
    FakeModelCatalog,
    FakeTelegram,
    make_callback,
    make_message,
    make_test_config,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_updater import _make_components_fixture

from codex_tg.app import Gateway
from codex_tg.config_defaults import CodexTemplateOptions, render_claude_settings, render_codex_config
from codex_tg.engine import CompactOutcome, GoalStatus, TokenUsage
from codex_tg.models import ProviderModel
from codex_tg.router import SUPPORTED_COMMANDS, TELEGRAM_MENU_COMMANDS, telegram_menu_commands
from codex_tg.router.context import AUXILIARY_COMMANDS
from codex_tg.storage import make_dm_workspace_key


def _flatten_buttons(keyboard: list[list[dict[str, str]]]) -> list[dict[str, str]]:
    return [btn for row in keyboard for btn in row]


def _make_signed_manifest(
    tmp_path: Path,
    codex_toml: str,
    claude_json: str,
    *,
    version: int = 1,
    signing_key: Ed25519PrivateKey | None = None,
    write_config_pub: bool = True,
) -> tuple[Path, Path]:
    private_key = signing_key or Ed25519PrivateKey.generate()
    pub_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pub_path = tmp_path / "config.pub"
    if write_config_pub:
        pub_path.write_bytes(pub_pem)

    manifest = {
        "format": 1,
        "version": str(version),
        "codex": {
            "version": str(version),
            "sha256": hashlib.sha256(codex_toml.encode("utf-8")).hexdigest(),
            "content": codex_toml,
        },
        "claude": {
            "version": str(version),
            "sha256": hashlib.sha256(claude_json.encode("utf-8")).hexdigest(),
            "content": claude_json,
        },
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    manifest_path = tmp_path / "latest.json"
    manifest_path.write_bytes(manifest_bytes)
    manifest_path.with_name("latest.json.sig").write_bytes(private_key.sign(manifest_bytes))
    return manifest_path, pub_path


async def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    models_by_engine: dict[str, list[ProviderModel]] | None = None,
    update_calls: list[str] | None = None,
    release_base_url: str = "https://example.invalid/releases",
) -> tuple[Gateway, FakeEngine, FakeEngine, FakeTelegram, FakeModelCatalog]:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cfg = make_test_config(tmp_path, release_base_url=release_base_url)
    tg = FakeTelegram()
    catalog = FakeModelCatalog(
        models_by_engine
        or {
            "codex": [ProviderModel(f"gpt-5.{i}", f"GPT-5.{i}") for i in range(1, 12)],
            "claude": [ProviderModel(f"claude-sonnet-4-{i}", f"Claude Sonnet 4.{i}") for i in range(1, 12)],
        }
    )
    codex = FakeEngine(
        "codex",
        display_name="Codex",
        compact_outcome=CompactOutcome.COMPACTED,
        codex_home=codex_home,
    )
    claude = FakeEngine(
        "claude",
        display_name="Claude Code",
        compact_outcome=CompactOutcome.AUTO_MANAGED,
    )

    async def _fake_update_launcher(mode: str) -> int:
        if update_calls is not None:
            update_calls.append(mode)
        return 0

    gw = Gateway(
        cfg,
        engines=[codex, claude],
        telegram=tg,
        model_catalog=catalog,
        default_cwd=str(tmp_path),
        update_launcher=_fake_update_launcher,
        board_min_edit_interval=0.0,
    )
    codex.goal_store = gw.storage.goals
    claude.goal_store = gw.storage.goals
    gw.credentials.save("codex", "https://codex.relay.invalid/v1", "sk-codex-" + "1234567890abcdef")
    gw.credentials.save("claude", "https://claude.relay.invalid/v1", "sk-ant-" + "abcdef1234567890")
    await gw.start()
    return gw, codex, claude, tg, catalog


@pytest.mark.asyncio
async def test_menu_commands_strict_limit_and_set_my_commands_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = "help status new sessions cd models context goal stop queue tasks files settings diagnose update"
    assert [name for name, _ in TELEGRAM_MENU_COMMANDS] == expected.split()
    assert not set(expected.split()).intersection(AUXILIARY_COMMANDS)
    assert all(0 < len(description) <= 256 for _, description in TELEGRAM_MENU_COMMANDS)

    gw, _codex, _claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        assert tg.command_languages == ["", "zh"]
        assert tg.commands_set == [list(TELEGRAM_MENU_COMMANDS), list(telegram_menu_commands("zh-CN"))]
        assert [name for name, _ in tg.commands_set[1]] == expected.split()
        assert not tg.webhook_deleted
        await gw.handle_message(make_message("/help", message_id=1))
        guide = tg.sent[-1]["text"]
        assert gw.config.version in guide
        assert all(command in guide for command in SUPPORTED_COMMANDS - {"/start", "/help"})
        await gw.handle_message(make_message("/models", message_id=2))
        assert "模型目录" in tg.keyboards[-1]["text"]
        assert "工具 未知" in tg.keyboards[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_all_legacy_v1_v2_aliases_removed_and_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_aliases = (
        "/pwd",
        "/clearqueue",
        "/resume",
        "/engine",
        "/model",
        "/reasoning",
        "/planreasoning",
        "/endpoint",
        "/codexprompt",
        "/configstatus",
        "/configexport",
        "/restore",
        "/updatecodex",
        "/updateclaude",
        "/version",
        "/log",
        "/inbox",
    )
    for alias in legacy_aliases:
        assert alias not in SUPPORTED_COMMANDS

    gw, _codex, _claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        for idx, alias in enumerate(legacy_aliases, start=1):
            await gw.handle_message(make_message(alias, message_id=idx))
            reply = tg.sent[-1]["text"]
            assert "不支持的命令" in reply
            assert "/start" in reply and "/settings" in reply
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_inline_button_tree_depth_strictly_at_most_two_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _codex, _claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        # Traverse Depth 1 -> Depth 2 of /settings and verify ZERO Depth 3 navigation submenus.
        await gw.handle_message(make_message("/settings", message_id=1))
        home_kb = tg.keyboards[-1]
        home_mid = home_kb["message_id"]
        depth1_callbacks = [b["callback_data"] for b in _flatten_buttons(home_kb["keyboard"])]
        assert depth1_callbacks == [
            "cfg:engine",
            "cfg:model",
            "cfg:effort",
            "cfg:endpoint",
            "cfg:instructions",
            "cfg:groups",
            "cfg:language",
        ]

        # None of Depth-2 panels may contain sub-navigation prefixes (other than cfg:home back).
        for cb in depth1_callbacks:
            await gw.handle_callback(make_callback(cb, message_id=home_mid))
            edited = tg.edits[-1]
            depth2_callbacks = [b["callback_data"] for b in _flatten_buttons(edited["keyboard"])]
            nav_targets = [c for c in depth2_callbacks if c.startswith("cfg:") and c != "cfg:home"]
            assert nav_targets == [], f"Unexpected 3rd-level menu under {cb}: {nav_targets}"
            assert "cfg:home" in depth2_callbacks

            if cb == "cfg:endpoint":
                # Both engines MUST expose direct leaf actions on the SAME Depth-2 card.
                assert "ep:cfg:codex" in depth2_callbacks
                assert "ep:key:codex" in depth2_callbacks
                assert "ep:test:codex" in depth2_callbacks
                assert "ep:cfg:claude" in depth2_callbacks
                assert "ep:key:claude" in depth2_callbacks
                assert "ep:test:claude" in depth2_callbacks

        # Verify Depth-1 operational commands have flat/<=2-level menus.
        for cmd in ("/syncconfig", "/backup", "/update", "/queue"):
            await gw.handle_message(make_message(cmd, message_id=20))
            kb = tg.keyboards[-1]["keyboard"]
            assert len(_flatten_buttons(kb)) >= 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_compact_codex_native_vs_claude_honest_auto_compact_with_cache_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        dm_ws = make_dm_workspace_key(2002)
        ws = gw.workspace_manager.resolve_workspace(2002)

        # Codex session with usage -> native compaction.
        ws = gw.workspace_manager.persist_session_id(ws, "codex-s1")
        codex.usage_by_session["codex-s1"] = TokenUsage(
            input_tokens=15_000,
            output_tokens=2_500,
            cached_input_tokens=4_000,
            total_tokens=17_500,
            context_window=1_050_000,
        )
        await gw.handle_message(make_message("/compact", message_id=1))
        assert codex.compacted_sessions == ["codex-s1"]
        codex_reply = tg.sent[-1]["text"]
        assert "上下文压缩完成" in codex_reply
        assert "17,500" in codex_reply

        await gw.handle_message(make_message("/context", message_id=3))
        panel = tg.keyboards[-1]
        assert "17,500 / 1,050,000 (1.7%)" in panel["text"]
        assert "剩余约 1,032,500 tokens" in panel["text"]
        assert panel["text"].count("手动请求") == 1
        await gw.handle_callback(make_callback("ctx:compact", message_id=panel["message_id"]))
        await gw.handle_callback(make_callback("ctx:refresh", message_id=panel["message_id"]))
        assert tg.edits[-1]["message_id"] == panel["message_id"]
        assert tg.edits[-1]["text"].count("手动请求") == 2

        # Switch to Claude -> honest auto-compact report with cache read/creation tokens, zero fake prompt turn!
        ws = gw.workspace_manager.switch_engine(dm_ws, "claude", registry=gw.registry)
        ws = gw.workspace_manager.persist_session_id(ws, "claude-s1")
        claude.usage_by_session["claude-s1"] = TokenUsage(
            input_tokens=4_000,
            output_tokens=900,
            cached_input_tokens=18_500,
            cache_creation_input_tokens=3_200,
            context_window=200_000,
            total_cost_usd=0.042,
        )
        await gw.handle_message(make_message("/compact", message_id=2))
        assert claude.compacted_sessions == ["claude-s1"]
        assert len(claude.run_requests) == 0
        claude_reply = tg.sent[-1]["text"]
        assert "自动压缩由引擎管理" in claude_reply
        assert "缓存读取 18,500" in claude_reply
        assert "缓存写入 3,200" in claude_reply
        await gw.handle_message(make_message("/context", message_id=4))
        assert "暂无已完成的压缩" in tg.keyboards[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_status_shows_version_engine_goal_and_dual_engine_realtime_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        dm_ws = make_dm_workspace_key(2002)
        ws = gw.workspace_manager.resolve_workspace(2002)
        ws = gw.workspace_manager.persist_session_id(ws, "codex-live-1")
        ws = gw.workspace_manager.switch_engine(dm_ws, "claude", registry=gw.registry)
        ws = gw.workspace_manager.persist_session_id(ws, "claude-live-1")

        codex.usage_by_session["codex-live-1"] = TokenUsage(
            input_tokens=22_000, output_tokens=3_000, total_tokens=25_000, context_window=1_050_000
        )
        claude.usage_by_session["claude-live-1"] = TokenUsage(
            input_tokens=5_000,
            output_tokens=1_200,
            cached_input_tokens=14_000,
            cache_creation_input_tokens=2_100,
            context_window=200_000,
            total_cost_usd=0.031,
        )
        await gw.storage.goals.aupsert_goal(
            goal_id="goal-status-1",
            workspace_key=dm_ws,
            chat_id=2002,
            engine="claude",
            session_id="claude-live-1",
            objective="完成全栈重构与安全验收",
            status=GoalStatus.ACTIVE,
            turns_completed=3,
            max_turns=10,
            tokens_used=45_000,
            token_budget=200_000,
        )

        await gw.handle_message(make_message("/status", message_id=10))
        reply = tg.sent[-1]["text"]
        assert "v3.0.0-test" in reply
        assert "Claude Code" in reply
        assert "Codex" in reply
        assert "完成全栈重构与安全验收" in reply
        assert "25,000" in reply
        assert "缓存读取 14,000" in reply
        assert "缓存写入 2,100" in reply
        assert "sk-codex-" not in reply and "sk-ant-" not in reply
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_settings_full_flow_engine_model_effort_endpoint_instructions_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, claude, tg, catalog = await _make_env(tmp_path, monkeypatch)
    try:
        dm_ws = make_dm_workspace_key(2002)
        await gw.handle_message(make_message("/settings", message_id=1))
        mid = tg.keyboards[-1]["message_id"]

        # 1) Engine switch -> Claude Code
        await gw.handle_callback(make_callback("cfg:engine", message_id=mid))
        await gw.handle_callback(make_callback("eng:set:claude", message_id=mid))
        assert gw.workspace_manager.get_workspace(dm_ws).engine == "claude"  # type: ignore[union-attr]

        # 2) Model catalog -> paginate -> refresh -> select -> custom model
        await gw.handle_callback(make_callback("cfg:model", message_id=mid))
        assert ("claude", True) in catalog.calls
        mdl_btns = _flatten_buttons(tg.edits[-1]["keyboard"])
        next_btn = next(b for b in mdl_btns if ":pg:1" in b["callback_data"])
        await gw.handle_callback(make_callback(next_btn["callback_data"], message_id=mid))
        assert "第 2/2 页" in tg.edits[-1]["text"]

        ref_btn = next(b for b in _flatten_buttons(tg.edits[-1]["keyboard"]) if ":ref:0" in b["callback_data"])
        await gw.handle_callback(make_callback(ref_btn["callback_data"], message_id=mid))

        sel_btn = next(b for b in _flatten_buttons(tg.edits[-1]["keyboard"]) if ":sel:2" in b["callback_data"])
        await gw.handle_callback(make_callback(sel_btn["callback_data"], message_id=mid))
        assert gw.workspace_manager.get_workspace(dm_ws).model == "claude-sonnet-4-3"  # type: ignore[union-attr]

        custom_btn = next(b for b in _flatten_buttons(tg.edits[-1]["keyboard"]) if ":custom:0" in b["callback_data"])
        await gw.handle_callback(make_callback(custom_btn["callback_data"], message_id=mid))
        assert "自定义模型 ID" in tg.sent[-1]["text"] and "/cancel" in tg.sent[-1]["text"]
        assert "gpt-6.3-astra" not in tg.sent[-1]["text"]
        await gw.handle_message(make_message("opus[1m]", message_id=2))
        assert gw.workspace_manager.get_workspace(dm_ws).model == "opus[1m]"  # type: ignore[union-attr]

        # 3) Effort / Plan Effort (all 5 Claude levels including max)
        await gw.handle_callback(make_callback("cfg:effort", message_id=mid))
        eff_cbs = {b["callback_data"] for b in _flatten_buttons(tg.edits[-1]["keyboard"])}
        for lvl in ("low", "medium", "high", "xhigh", "max"):
            assert f"eff:set:{lvl}" in eff_cbs
            assert f"eff:plan:{lvl}" in eff_cbs
        await gw.handle_callback(make_callback("eff:set:max", message_id=mid))
        await gw.handle_callback(make_callback("eff:plan:xhigh", message_id=mid))
        ws_after_eff = gw.workspace_manager.get_workspace(dm_ws)
        assert ws_after_eff is not None
        assert ws_after_eff.effort == "max"
        assert ws_after_eff.plan_effort == "xhigh"

        # 4) Endpoint config (URL + Key -> delete message, apply, mask, then separately confirm paid probe)
        await gw.handle_callback(make_callback("cfg:endpoint", message_id=mid))
        assert "****cdef" in tg.edits[-1]["text"]
        await gw.handle_callback(make_callback("ep:cfg:claude", message_id=mid))
        await gw.handle_message(make_message("https://new-claude.relay.invalid/v1", message_id=3))
        new_key = "sk-ant-" + "NewSecretKeyValue123456"
        await gw.handle_message(make_message(new_key, message_id=4))
        assert (2002, 4) in tg.deleted
        assert gw.credentials.get("claude")["base_url"] == "https://new-claude.relay.invalid/v1"
        assert gw.credentials.get("claude")["api_key"] == new_key
        assert not claude.probe_calls
        assert "未调用模型" in tg.sent[-1]["text"]
        assert gw.storage.db.get_meta("endpoint_state:claude") == "UNTESTED"
        assert all(new_key not in m["text"] for m in tg.sent)

        await gw.handle_callback(make_callback("ep:test:claude", message_id=mid))
        confirmation = tg.keyboards[-1]
        assert "收费" in confirmation["text"] and not claude.probe_calls
        confirm = confirmation["keyboard"][0][0]["callback_data"]
        await gw.handle_callback(make_callback(confirm, message_id=confirmation["message_id"]))
        assert claude.probe_calls == [("https://new-claude.relay.invalid/v1", new_key)]
        assert "连接测试" in tg.sent[-1]["text"]
        assert new_key not in tg.sent[-1]["text"]

        # 5) Pre-instructions (edit text + sync AGENTS.md + show raw + off/on + clear confirm + .txt)
        await gw.handle_callback(make_callback("cfg:instructions", message_id=mid))
        await gw.handle_callback(make_callback("ins:edit", message_id=mid))
        await gw.handle_message(make_message("Always reply in concise Chinese and run pytest.", message_id=5))
        agents_md = (tmp_path / "codex_home" / "AGENTS.md")
        assert agents_md.is_file()
        assert "Always reply in concise Chinese" in agents_md.read_text("utf-8")

        await gw.handle_callback(make_callback("ins:show", message_id=mid))
        assert "Always reply in concise Chinese" in tg.sent[-1]["text"]

        await gw.handle_callback(make_callback("ins:off", message_id=mid))
        assert not agents_md.exists()
        await gw.handle_callback(make_callback("ins:on", message_id=mid))
        assert agents_md.is_file()

        await gw.handle_callback(make_callback("ins:clear", message_id=mid))
        confirm_btn = next(
            b for b in _flatten_buttons(tg.edits[-1]["keyboard"]) if b["callback_data"].startswith("ins:confirm:")
        )
        await gw.handle_callback(make_callback(confirm_btn["callback_data"], message_id=mid))
        assert gw.prompt_store.read() == ""
        assert not agents_md.exists()

        # Upload UTF-8 .txt pre-instructions deletes source message!
        tg.download_payloads["inst-txt"] = b"From txt instructions"
        await gw.handle_callback(make_callback("ins:edit", message_id=mid))
        await gw.handle_message(
            make_message(
                "",
                message_id=6,
                document={"file_id": "inst-txt", "file_name": "rules.txt", "file_size": 21},
            )
        )
        assert (2002, 6) in tg.deleted
        assert "From txt instructions" in agents_md.read_text("utf-8")
        assert len(codex.synced_instructions) >= 4

        # 6) Private group bind via /bindgroup & view/unbind in /settings -> cfg:groups
        group_id = -100333444
        await gw.handle_message(
            make_message("/bindgroup", chat_id=group_id, chat_type="supergroup", chat_title="Team Lab", message_id=7)
        )
        assert gw.workspace_manager.is_group_authorized(group_id)
        await gw.handle_callback(make_callback("cfg:groups", message_id=mid))
        assert "Team Lab" in tg.edits[-1]["text"]
        await gw.handle_callback(make_callback(f"grp:unbind:{group_id}", message_id=mid))
        assert gw.workspace_manager.is_group_authorized(group_id)
        unbind = tg.edits[-1]["keyboard"][0][0]["callback_data"]
        await gw.handle_callback(make_callback(unbind, message_id=mid))
        assert not gw.workspace_manager.is_group_authorized(group_id)
        await gw.handle_callback(make_callback(unbind, message_id=mid))
        assert "已过期" in tg.answers[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_syncconfig_three_way_merge_conflict_resolution_status_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_template = render_codex_config(CodexTemplateOptions(model="template-model"))
    claude_template = render_claude_settings()
    manifest_path, _pub_path = _make_signed_manifest(tmp_path, codex_template, claude_template, version=2)
    monkeypatch.setenv("CODEX_TG_CONFIG_TEMPLATE_URL", str(manifest_path))

    # Pre-seed a conflicting local Codex config.toml (model differs from template).
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(exist_ok=True)
    local_conflict = codex_template.replace('model = "template-model"', 'model = "local-custom-model"')
    assert local_conflict != codex_template
    (codex_home / "config.toml").write_text(local_conflict, encoding="utf-8")

    gw, codex, claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        # 1) /syncconfig menu -> sync:run detects conflict and offers sync:local / sync:template.
        await gw.handle_message(make_message("/syncconfig", message_id=1))
        menu_mid = tg.keyboards[-1]["message_id"]
        await gw.handle_callback(make_callback("sync:run", message_id=menu_mid))
        conflict_kb = tg.keyboards[-1]
        assert "冲突" in conflict_kb["text"]
        conflict_cbs = {b["callback_data"] for b in _flatten_buttons(conflict_kb["keyboard"])}
        assert {"sync:local", "sync:template"} == conflict_cbs

        # 2) Resolve conflict choosing template -> both engines reloaded polymorphically!
        await gw.handle_callback(make_callback("sync:template", message_id=conflict_kb["message_id"]))
        assert "同步完成" in tg.sent[-1]["text"]
        assert codex.reload_count == 1
        assert claude.reload_count == 1
        assert 'model = "template-model"' in (codex_home / "config.toml").read_text("utf-8")
        await gw.handle_callback(make_callback("sync:template", message_id=conflict_kb["message_id"]))
        assert tg.answers[-1]["show_alert"] and "已过期" in tg.answers[-1]["text"]
        assert codex.reload_count == claude.reload_count == 1

        # 3) /syncconfig status
        await gw.handle_message(make_message("/syncconfig status", message_id=2))
        assert "模板 v2" in tg.sent[-1]["text"]

        # 4) /syncconfig export -> sends redacted files and deletes temp export files on disk!
        docs_before = len(tg.documents)
        await gw.handle_message(make_message("/syncconfig export", message_id=3))
        assert len(tg.documents) == docs_before + 2
        assert list(gw.data_dir.glob("agent-config-*-export-*.txt")) == []
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_backup_create_list_and_confirmed_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _codex, _claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        dm_ws = make_dm_workspace_key(2002)
        gw.workspace_manager.set_model(dm_ws, "before-backup-model")

        await gw.handle_message(make_message("/backup create", message_id=1))
        create_reply = tg.sent[-1]["text"]
        assert "加密配置备份已创建：" in create_reply
        created_name = create_reply.split("加密配置备份已创建：", 1)[1].strip()

        await gw.handle_message(make_message("/backup list", message_id=2))
        assert created_name in tg.sent[-1]["text"]

        # Mutate model after backup, then restore via /backup inline menu + confirmation!
        gw.workspace_manager.set_model(dm_ws, "mutated-model")
        assert gw.workspace_manager.get_workspace(dm_ws).model == "mutated-model"  # type: ignore[union-attr]

        await gw.handle_message(make_message("/backup", message_id=3))
        bkp_kb = tg.keyboards[-1]
        restore_btn = next(
            b for b in _flatten_buttons(bkp_kb["keyboard"]) if b["callback_data"] == f"bkp:restore:{created_name}"
        )
        await gw.handle_callback(make_callback(restore_btn["callback_data"], message_id=bkp_kb["message_id"]))
        confirm_kb = tg.keyboards[-1]
        confirm_btn = next(
            b for b in _flatten_buttons(confirm_kb["keyboard"]) if b["callback_data"].startswith("ops:confirm:")
        )
        await gw.handle_callback(make_callback(confirm_btn["callback_data"], message_id=confirm_kb["message_id"]))
        assert "已恢复备份" in tg.edits[-1]["text"]
        assert gw.workspace_manager.get_workspace(dm_ws).model == "before-backup-model"  # type: ignore[union-attr]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_update_preview_checks_signed_notes_and_components_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[str] = []
    gw, _, claude, tg, _ = await _make_env(tmp_path, monkeypatch, update_calls=launched)
    try:
        gw.router_ctx.config = replace(gw.config, version="3.1.3")
        health = await claude.health_check()

        async def cli_health():
            return replace(health, version="2.1.332 (Claude Code)")

        monkeypatch.setattr(claude, "health_check", cli_health)
        private = Ed25519PrivateKey.generate()
        gw.config.release_public_key_path.write_bytes(private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ))
        release = json.dumps({
            "version": "3.2.0", "archive": "codex-tg-3.2.0.tar.gz", "sha256": "a" * 64,
            "notes": "版本说明示例",
        }).encode()
        components, sig, _ = _make_components_fixture(tmp_path, private)
        files = {
            "latest.json": release, "latest.json.sig": private.sign(release),
            "components.json": components.read_bytes(), "components.json.sig": sig.read_bytes(),
        }

        def download(url: str, path: Path, **kwargs: object) -> int:
            return path.write_bytes(files[url.rsplit("/", 1)[-1]])

        monkeypatch.setattr("codex_tg.router.update_panel.download_file", download)
        await gw.handle_message(make_message("/update check", message_id=1))
        panel = tg.keyboards[-1]
        assert "3.1.3 → 3.2.0 · 可更新" in panel["text"]
        assert "版本说明示例" in panel["text"]
        assert "0.174.0 → 0.174.0 · 已是最新" in panel["text"]
        assert "2.1.332 → 2.1.335 · 可更新" in panel["text"]
        files["latest.json.sig"] = bytes(64)
        await gw.handle_callback(make_callback("upd:check", message_id=panel["message_id"]))
        refresh = tg.edits[-1]["text"]
        assert "版本说明示例" not in refresh and "3.2.0" not in refresh
        assert "未验证" in refresh and "2.1.335" in refresh
        assert not launched
        files["latest.json.sig"] = private.sign(release)
        await gw.handle_callback(make_callback("upd:all", message_id=panel["message_id"]))
        assert not launched
        confirm = tg.keyboards[-1]
        await gw.handle_callback(
            make_callback(confirm["keyboard"][0][0]["callback_data"], message_id=confirm["message_id"])
        )
        assert launched == ["all"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_update_menu_and_mode_trigger_with_busy_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[str] = []
    gw, codex, _claude, tg, _catalog = await _make_env(
        tmp_path, monkeypatch, update_calls=launched
    )
    try:
        await gw.handle_message(make_message("/update", message_id=1))
        upd_kb = tg.keyboards[-1]
        upd_cbs = {b["callback_data"] for b in _flatten_buttons(upd_kb["keyboard"])}
        assert upd_cbs == {"upd:normal", "upd:force", "upd:codex", "upd:claude", "upd:all", "upd:check"}

        await gw.handle_callback(make_callback("upd:codex", message_id=upd_kb["message_id"]))
        assert launched == []
        update_confirmation = tg.keyboards[-1]
        update_callback = update_confirmation["keyboard"][0][0]["callback_data"]
        assert "codex" in update_confirmation["text"]
        await gw.handle_callback(make_callback(update_callback, message_id=update_confirmation["message_id"]))
        await gw.handle_callback(make_callback(update_callback, message_id=update_confirmation["message_id"]))
        assert "已过期" in tg.answers[-1]["text"]
        assert launched == ["codex"]
        assert "已启动独立更新任务" in tg.sent[-1]["text"]

        # Clear recent update timestamp and verify busy task blocks /update.
        gw.storage.db.set_meta("update_requested_at", "0")
        dm_ws = make_dm_workspace_key(2002)
        codex.entered_events[dm_ws] = asyncio.Event()
        codex.release_gates[dm_ws] = asyncio.Event()
        await gw.handle_message(make_message("运行中任务阻塞升级", message_id=2))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        await gw.handle_message(make_message("/update claude", message_id=3))
        assert launched == ["codex"]
        assert "请空闲后再升级" in tg.sent[-1]["text"]

        codex.release_gates[dm_ws].set()
        for _ in range(100):
            if gw.scheduler.active_count() == 0:
                break
            await asyncio.sleep(0.02)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_diagnose_files_sendfile_tasks_retry_sessions_and_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, _claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        # 1) /diagnose runs asynchronously in background and sanitizes report.
        await gw.handle_message(make_message("/diagnose", message_id=1))
        await gw.wait_background()
        diag_msgs = [m["text"] for m in tg.sent if "Gateway 一键诊断" in m["text"]]
        assert len(diag_msgs) == 1
        assert "SQLite：正常" in diag_msgs[0]
        assert "内存：" in diag_msgs[0] and "WAL" in diag_msgs[0]
        assert "sk-codex-" not in diag_msgs[0]

        # 2) /sendfile + /files resend (DELIVERED direct & UNKNOWN confirm).
        deliverable = tmp_path / "report.txt"
        deliverable.write_text("clean report content\n", encoding="utf-8")
        await gw.handle_message(make_message(f"/sendfile {deliverable}", message_id=2))
        assert "已加入后台发送队列" in tg.sent[-1]["text"]
        arts = gw.storage.artifacts.list_artifacts(2002, 5)
        assert len(arts) == 1
        aid = int(arts[0]["id"])
        gw.storage.artifacts.set_state(aid, "UNKNOWN", "ambiguous")

        await gw.handle_message(make_message("/files", message_id=3))
        files_kb = tg.keyboards[-1]
        await gw.handle_callback(make_callback(f"ops:file:{aid}", message_id=files_kb["message_id"]))
        confirm_kb = tg.keyboards[-1]
        confirm_btn = next(
            b for b in _flatten_buttons(confirm_kb["keyboard"]) if b["callback_data"].startswith("ops:confirm:")
        )
        await gw.handle_callback(make_callback(confirm_btn["callback_data"], message_id=confirm_kb["message_id"]))
        assert gw.storage.artifacts.get_artifact(aid, 2002)["status"] == "READY"  # type: ignore[index]

        # 3) /tasks + detail + confirmed retry in current workspace!
        codex.next_error = "simulated transient error"
        await gw.handle_message(make_message("需要重试的任务", message_id=4))
        for _ in range(100):
            if len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0:
                break
            await asyncio.sleep(0.02)
        failed_tid = gw.storage.tasks.task_history(2002, 1)[0]["id"]

        await gw.handle_message(make_message("/retry " + "9" * 100, message_id=40))
        assert "用法：/retry" in tg.sent[-1]["text"]
        await gw.handle_message(make_message(f"/retry #{failed_tid}", message_id=41))
        first = tg.keyboards[-1]
        assert "避免重复执行" in first["text"]
        confirm, cancel = _flatten_buttons(first["keyboard"])
        await gw.handle_callback(make_callback(cancel["callback_data"], message_id=first["message_id"]))
        await gw.handle_callback(make_callback(confirm["callback_data"], message_id=first["message_id"]))
        assert "已过期" in tg.answers[-1]["text"]
        assert len(codex.run_requests) == 1

        await gw.handle_message(make_message("/tasks", message_id=5))
        tasks_kb = tg.keyboards[-1]
        await gw.handle_callback(make_callback(f"ops:task:{failed_tid}", message_id=tasks_kb["message_id"]))
        detail_kb = tg.keyboards[-1]
        assert any(b["callback_data"] == f"ops:retry:{failed_tid}" for b in _flatten_buttons(detail_kb["keyboard"]))
        await gw.handle_callback(make_callback(f"ops:retry:{failed_tid}", message_id=detail_kb["message_id"]))
        retry_confirm_kb = tg.keyboards[-1]
        retry_btn = next(
            b for b in _flatten_buttons(retry_confirm_kb["keyboard"]) if b["callback_data"].startswith("ops:confirm:")
        )
        await gw.handle_callback(make_callback(retry_btn["callback_data"], message_id=retry_confirm_kb["message_id"]))
        for _ in range(100):
            if len(codex.run_requests) == 2 and gw.scheduler.active_count() == 0:
                break
            await asyncio.sleep(0.02)
        assert codex.run_requests[1].prompt == "需要重试的任务"

        # 4) /sessions pagination + selection & /new fresh session!
        codex.sessions_catalog = [
            {"id": f"hist-sess-{i:02d}", "title": f"历史对话 {i}", "updated_at": 1_700_000_000 + i}
            for i in range(1, 12)
        ]
        await gw.handle_message(make_message("/sessions", message_id=6))
        sess_kb = tg.keyboards[-1]
        assert any(b["callback_data"] == "sess:page:1" for b in _flatten_buttons(sess_kb["keyboard"]))
        await gw.handle_callback(make_callback("sess:page:1", message_id=sess_kb["message_id"]))
        assert "第 2 页" in tg.edits[-1]["text"]

        await gw.handle_callback(make_callback("sess:sel:hist-sess-10", message_id=sess_kb["message_id"]))
        dm_ws = make_dm_workspace_key(2002)
        assert gw.workspace_manager.get_workspace(dm_ws).session_id == "hist-sess-10"  # type: ignore[union-attr]

        await gw.handle_message(make_message("/new", message_id=7))
        new_sid = gw.workspace_manager.get_workspace(dm_ws).session_id  # type: ignore[union-attr]
        assert new_sid is not None and new_sid != "hist-sess-10"

        # 5) /start, /bindgroup DM guide + group unbind, and /cancel clearing pending_input
        await gw.handle_message(make_message("/start", message_id=8))
        assert "/goal" in tg.sent[-1]["text"] and "/settings" in tg.sent[-1]["text"]

        await gw.handle_message(make_message("/bindgroup", message_id=9))
        assert "绑定方法" in tg.sent[-1]["text"]

        grp = -100666777
        await gw.handle_message(make_message("/bindgroup", chat_id=grp, chat_type="supergroup", chat_title="G", message_id=10))
        assert gw.workspace_manager.is_group_authorized(grp)
        await gw.handle_message(make_message("/bindgroup unbind", chat_id=grp, chat_type="supergroup", message_id=11))
        assert not gw.workspace_manager.is_group_authorized(grp)

        gw.pending_inputs.set(dm_ws, {"kind": "custom_model", "engine": "codex"})
        await gw.handle_message(make_message("/cancel", message_id=12))
        assert gw.pending_inputs.get(dm_ws) is None
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_tasks_and_live_callbacks_stay_in_their_original_topic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _, _, tg, _ = await _make_env(tmp_path, monkeypatch)
    try:
        group = -100333555
        await gw.handle_message(make_message("/bindgroup", chat_id=group, chat_type="supergroup"))
        ws = gw.workspace_manager.resolve_workspace(group, 11, "supergroup")
        tid, _, _ = gw.storage.tasks.enqueue(
            user_id=1001, chat_id=group, thread_id="t11", text="topic eleven", attachments=[],
            workspace_key=ws.workspace_key, topic_id=11, cwd=str(tmp_path), engine="codex", status="ERROR",
        )
        await gw.handle_message(make_message("/tasks", chat_id=group, chat_type="supergroup", topic_id=11, message_id=2))
        assert "topic eleven" in tg.keyboards[-1]["text"]
        await gw.handle_message(make_message("/tasks", chat_id=group, chat_type="supergroup", topic_id=22, message_id=3))
        assert "暂无任务历史" in tg.sent[-1]["text"]
        await gw.handle_message(make_message(f"/tasks {tid}", chat_id=group, chat_type="supergroup", topic_id=22, message_id=4))
        assert "未找到任务" in tg.sent[-1]["text"]
        for action in ("detail", "stop"):
            await gw.handle_callback(make_callback(f"task:{action}:{tid}", chat_id=group, chat_type="supergroup", topic_id=22))
            assert "当前工作区" in tg.answers[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_backup_restore_with_bound_private_group_hot_reloads_and_rejects_foreign_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, claude, tg, catalog = await _make_env(tmp_path, monkeypatch)
    try:
        dm_ws = make_dm_workspace_key(2002)
        group_id = -100333555
        # Bind a private group -> creates extra row in `chats` table for the admin user
        await gw.handle_message(
            make_message("/bindgroup", chat_id=group_id, chat_type="supergroup", chat_title="BackupGroup", message_id=1)
        )
        assert gw.workspace_manager.is_group_authorized(group_id)

        # Save baseline state: model, credentials, pre-instructions + AGENTS.md
        orig_codex_key = "sk-codex-" + "BackupBaselineKey111111"
        gw.credentials.save("codex", "https://orig-codex.relay.invalid/v1", orig_codex_key)
        gw.workspace_manager.set_model(dm_ws, "baseline-backup-model")
        gw.router_ctx.save_pre_instructions("BASELINE_INSTRUCTION_BEFORE_BACKUP")
        gw.router_ctx.set_pre_instructions_enabled(True)
        agents_md = tmp_path / "codex_home" / "AGENTS.md"
        assert "BASELINE_INSTRUCTION_BEFORE_BACKUP" in agents_md.read_text(encoding="utf-8")

        # Create encrypted backup while bound group exists (len(chats) >= 2!)
        await gw.handle_message(make_message("/backup create", message_id=2))
        create_reply = tg.sent[-1]["text"]
        assert "加密配置备份已创建：" in create_reply
        created_name = create_reply.split("加密配置备份已创建：", 1)[1].strip()

        # Mutate credentials, model, pre-instructions, and AGENTS.md
        mutated_key = "sk-codex-" + "MutatedAfterBackup999999"
        gw.credentials.save("codex", "https://mutated-codex.relay.invalid/v1", mutated_key)
        gw.workspace_manager.set_model(dm_ws, "mutated-after-backup")
        gw.router_ctx.save_pre_instructions("MUTATED_INSTRUCTION_AFTER_BACKUP")
        catalog.cache["codex"] = (9999999999.0, "stale", [])  # prime cache to verify invalidation

        apply_codex_before = len(codex.applied_endpoints)
        apply_claude_before = len(claude.applied_endpoints)
        reload_codex_before = codex.reload_count
        reload_claude_before = claude.reload_count

        # Restore via /backup menu -> bkp:restore:<name> -> ops:confirm:<token>
        await gw.handle_message(make_message("/backup", message_id=3))
        bkp_kb = tg.keyboards[-1]
        restore_btn = next(
            b for b in _flatten_buttons(bkp_kb["keyboard"]) if b["callback_data"] == f"bkp:restore:{created_name}"
        )
        await gw.handle_callback(make_callback(restore_btn["callback_data"], message_id=bkp_kb["message_id"]))
        confirm_kb = tg.keyboards[-1]
        confirm_btn = next(
            b for b in _flatten_buttons(confirm_kb["keyboard"]) if b["callback_data"].startswith("ops:confirm:")
        )
        await gw.handle_callback(make_callback(confirm_btn["callback_data"], message_id=confirm_kb["message_id"]))

        assert "已恢复备份" in tg.edits[-1]["text"]
        # 1) Bound group & model restored cleanly
        assert gw.workspace_manager.is_group_authorized(group_id)
        assert gw.workspace_manager.get_workspace(dm_ws).model == "baseline-backup-model"  # type: ignore[union-attr]
        # 2) Credentials hot-reloaded in memory & disk
        assert gw.credentials.get("codex")["base_url"] == "https://orig-codex.relay.invalid/v1"
        assert gw.credentials.get("codex")["api_key"] == orig_codex_key
        # 3) ModelCatalog cache invalidated
        assert catalog.cache == {}
        # 4) Pre-instructions & AGENTS.md resynced
        assert "BASELINE_INSTRUCTION_BEFORE_BACKUP" in agents_md.read_text(encoding="utf-8")
        # 5) Engines hot-reloaded polymorphically
        assert len(codex.applied_endpoints) > apply_codex_before
        assert len(claude.applied_endpoints) > apply_claude_before
        assert codex.reload_count > reload_codex_before
        assert claude.reload_count > reload_claude_before

        # Security check: Backups.restore MUST reject backups containing a foreign user_id
        # even when the legitimate admin DM (chat_id=2002, user_id=1001) is present!
        gw.storage.sessions.ensure_chat(99999, -100999888)
        foreign_bkp = gw.backups.create("foreign-user-row")
        with pytest.raises(Exception, match="只能恢复当前 Telegram 授权身份的配置"):
            gw.backups.restore(foreign_bkp.name, 2002, 1001)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_startup_initial_config_sync_invokes_polymorphic_engine_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_template = render_codex_config()
    claude_template = render_claude_settings()
    manifest_path, _pub_path = _make_signed_manifest(tmp_path, codex_template, claude_template, version=3)
    monkeypatch.setenv("CODEX_TG_CONFIG_TEMPLATE_URL", str(manifest_path))

    gw, codex, claude, _tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        assert gw.config_sync.status("codex")["template_version"] == "3"
        assert gw.config_sync.status("claude")["template_version"] == "3"
        assert codex.reload_count == 1
        assert claude.reload_count == 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_syncconfig_dual_public_key_isolation_via_command_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/syncconfig MUST verify with config.pub and reject manifests signed by release.pub's private key."""
    codex_template = render_codex_config()
    claude_template = render_claude_settings()

    release_priv = Ed25519PrivateKey.generate()
    config_priv = Ed25519PrivateKey.generate()
    release_pub_pem = release_priv.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    config_pub_pem = config_priv.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert release_pub_pem != config_pub_pem

    (tmp_path / "release.pub").write_bytes(release_pub_pem)
    (tmp_path / "config.pub").write_bytes(config_pub_pem)

    # First sign the manifest with the WRONG key (release_priv) so startup auto-sync also rejects it.
    manifest_path, _ = _make_signed_manifest(
        tmp_path,
        codex_template,
        claude_template,
        version=5,
        signing_key=release_priv,
        write_config_pub=False,
    )
    monkeypatch.setenv("CODEX_TG_CONFIG_TEMPLATE_URL", str(manifest_path))

    gw, codex, claude, tg, _catalog = await _make_env(tmp_path, monkeypatch)
    try:
        assert gw.config_sync.public_key == gw.config.config_public_key_path
        assert gw.config_sync.public_key != gw.config.release_public_key_path
        # Startup sync must NOT have accepted a release-key-signed manifest!
        assert gw.config_sync.status("codex")["template_version"] is None
        assert codex.reload_count == 0
        assert claude.reload_count == 0

        # /syncconfig run with release-key-signed manifest MUST fail signature verification!
        await gw.handle_message(make_message("/syncconfig run", message_id=10))
        assert "配置同步失败" in tg.sent[-1]["text"]
        assert "配置模板签名校验失败" in tg.sent[-1]["text"]
        assert codex.reload_count == 0
        assert claude.reload_count == 0

        # Re-sign with the dedicated CONFIG private key -> /syncconfig run succeeds and reloads engines!
        _make_signed_manifest(
            tmp_path,
            codex_template,
            claude_template,
            version=5,
            signing_key=config_priv,
            write_config_pub=False,
        )
        await gw.handle_message(make_message("/syncconfig run", message_id=11))
        assert "配置模板同步完成" in tg.sent[-1]["text"]
        assert "v5" in tg.sent[-1]["text"]
        assert gw.config_sync.status("codex")["template_version"] == "5"
        assert gw.config_sync.status("claude")["template_version"] == "5"
        assert codex.reload_count == 1
        assert claude.reload_count == 1
    finally:
        await gw.close()


