"""Exercise real workspace preferences and callbacks with synthetic engines and Telegram."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from _commander_doubles import FakeEngine, FakeModelCatalog, FakeTelegram, make_callback, make_message, make_test_config

from codex_tg.app import Gateway
from codex_tg.credentials import official_base_url
from codex_tg.i18n import current_locale, workspace_scope
from codex_tg.models import ProviderModel
from codex_tg.storage import WorkspaceRecord


@pytest.fixture
async def local_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("CODEX_TG_EXECUTION_MODE", raising=False)
    config = make_test_config(tmp_path)
    tg = FakeTelegram()
    engine = FakeEngine("codex", display_name="Codex", codex_home=tmp_path / "cli")
    catalog = FakeModelCatalog({"codex": [ProviderModel("example-model", "Example Model")]})
    gw = Gateway(
        config,
        seed_from_environment=False,
        engines=[engine],
        telegram=tg,
        model_catalog=catalog,
        default_cwd=str(tmp_path),
    )
    gw.credentials.save("codex", "https://one.invalid/api", "synth-credential-for-one")
    gw.workspace_manager.bind_group(-49, 1001, "Synthetic group")
    try:
        yield gw, tg, engine, catalog
    finally:
        await gw.close()


async def _command(gw: Gateway, ws: WorkspaceRecord, text: str, *, language: str = "en") -> None:
    kind = "private" if ws.mode == "dm" else "supergroup"
    message = make_message(text, chat_id=ws.chat_id, topic_id=ws.topic_id, chat_type=kind, language_code=language)
    with workspace_scope(gw.storage, ws.workspace_key, language):
        await gw.command_router.handle(
            message, ws, chat_id=ws.chat_id, topic_id=ws.topic_id, chat_type=kind, sender_id=1001
        )


async def _click(gw: Gateway, ws: WorkspaceRecord, data: str, *, sender: int = 1001, language: str = "en") -> None:
    callback = make_callback(data, chat_id=ws.chat_id, topic_id=ws.topic_id, user_id=sender, language_code=language)
    with workspace_scope(gw.storage, ws.workspace_key, language):
        await gw.callback_router.handle(callback, ws, chat_id=ws.chat_id, topic_id=ws.topic_id, sender_id=sender)


async def _input(gw: Gateway, ws: WorkspaceRecord, text: str, message_id: int) -> None:
    with workspace_scope(gw.storage, ws.workspace_key, "en"):
        assert await gw.settings_menu.handle_pending_input(
            ws, make_message(text, message_id=message_id), text, ws.chat_id
        )


def _buttons(panel: dict[str, Any]) -> list[str]:
    return [button["callback_data"] for row in panel["keyboard"] for button in row]


async def test_preferences_and_language_do_not_bleed_across_topics(local_gateway) -> None:
    gw, tg, _, _ = local_gateway
    a, b = [gw.workspace_manager.resolve_workspace(-49, topic, "supergroup") for topic in (1, 2)]
    dm = gw.workspace_manager.resolve_workspace(2002)
    await asyncio.gather(_command(gw, a, "/language en", language="zh"), _command(gw, b, "/language zh-CN"))
    gw.bot = await tg.get_me()
    await _command(gw, dm, "/language@codex_tg_test_bot en")
    await _command(gw, b, "/timezone UTC+05:45")
    with workspace_scope(gw.storage, b.workspace_key, "en"):
        assert current_locale() == "zh-CN"
    await asyncio.gather(_command(gw, a, "/help", language="zh"), _command(gw, b, "/help", language="en"))
    messages = {msg["message_thread_id"]: msg["text"] for msg in tg.sent}
    assert "First task" in messages[1] and "首次使用" in messages[2]
    assert all("/timezone" in m and "/language" in m for m in messages.values())
    await _click(gw, a, "cfg:language")
    assert "everyone in this topic" in tg.edits[-1]["text"]
    assert {"lang:en", "lang:zh-CN", "tz:UTC", "tz:Asia/Shanghai", "cfg:home"} == set(_buttons(tg.edits[-1]))
    await _click(gw, a, "lang:zh-CN")
    assert "已保存" in tg.answers[-1]["text"] and "本话题" in tg.edits[-1]["text"]
    await _click(gw, a, "tz:Asia/Shanghai")
    await _click(gw, a, "lang:en")
    await _click(gw, a, "tz:../bad")
    assert tg.answers[-1]["show_alert"] and "Unknown time zone" in tg.answers[-1]["text"]
    await _command(gw, a, "/language invalid")
    assert "Unsupported language" in tg.keyboards[-1]["text"]
    assert gw.storage.db.get_meta("timezone:topic:-49:1") == "Asia/Shanghai"
    assert gw.storage.db.get_meta("timezone:topic:-49:2") == "UTC+05:45"
    assert gw.storage.db.get_meta("locale:topic:-49:1") == "en"
    assert gw.storage.db.get_meta("locale:topic:-49:2") == "zh-CN"
    assert gw.storage.db.get_meta("locale:dm:2002") == "en"
    assert gw.storage.db.get_meta("timezone:dm:2002") == ""
    assert current_locale() == "zh-CN"


async def test_english_panels_and_custom_model_preserve_user_text(local_gateway) -> None:
    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    for cmd in (
        "/help",
        "/status",
        "/settings",
        "/tasks",
        "/queue",
        "/files",
        "/models",
        "/context",
        "/goal",
        "/language",
        "/timezone",
        "/syncconfig",
        "/backup",
        "/update",
        "/cancel",
        "/stop",
        "/retry nope",
        "/nope",
    ):
        await _command(gw, ws, cmd)
    for callback in (
        "cfg:home",
        "cfg:engine",
        "cfg:model",
        "cfg:effort",
        "cfg:endpoint",
        "cfg:instructions",
        "cfg:groups",
        "q:refresh",
        "ctx:refresh",
        "task:detail:777",
        "mdl:expired:sel:2",
        "cfg:unknown",
        "random:button",
    ):
        await _click(gw, ws, callback)
    for panel in [*tg.sent, *tg.keyboards, *tg.edits, *tg.answers]:
        assert not re.search("[\u3400-\u9fff]", panel["text"]), panel["text"]
        for row in panel.get("keyboard", []):
            for button in row:
                assert len(button["callback_data"].encode("utf-8")) <= 64
                assert button["text"] == "简体中文" or not re.search("[\u3400-\u9fff]", button["text"])
    assert any("Vision Unknown" in msg["text"] and "Tools Unknown" in msg["text"] for msg in tg.edits)
    assert any("Execution mode: workspace" in msg["text"] for msg in tg.sent)
    assert not any("full" in data for panel in [*tg.edits, *tg.keyboards] for data in _buttons(panel))
    await _click(gw, ws, "cfg:model")
    await _click(gw, ws, next(data for data in _buttons(tg.edits[-1]) if ":custom:" in data))
    await _input(gw, ws, "model-v2.1", 10)
    assert "model-v2.1" in tg.sent[-1]["text"]
    user_text = "检查 README <body> *_& {user}"
    tid, _, _ = gw.storage.tasks.enqueue(
        user_id=1001,
        chat_id=2002,
        thread_id="offline",
        text=user_text,
        attachments=[],
        cwd=ws.cwd,
        engine="codex",
        workspace_key=ws.workspace_key,
    )
    await _command(gw, ws, "/queue")
    assert user_text in tg.keyboards[-1]["text"]
    await _command(gw, ws, "/tasks")
    assert user_text in tg.keyboards[-1]["text"] and "Queued" in tg.keyboards[-1]["text"]
    assert _buttons(tg.keyboards[-1]) == [f"ops:task:{tid}"]
    await _click(gw, ws, "eng:set:claude")
    assert tg.answers[-1]["show_alert"]


async def test_credential_change_requires_fresh_key_and_paid_probe_consent(local_gateway) -> None:
    gw, tg, engine, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    await _click(gw, ws, "ep:cfg:codex")
    await _input(gw, ws, "https://two.invalid/path", 20)
    assert "Telegram" in tg.sent[-1]["text"] and "local" in tg.sent[-1]["text"]
    await _input(gw, ws, "synth-credential-for-one", 21)
    assert "new key" in tg.sent[-1]["text"]
    assert gw.credentials.get("codex")["base_url"] == "https://one.invalid/api"
    assert not engine.probe_calls and not engine.apply_endpoint_calls
    await _click(gw, ws, "ep:official:codex")
    assert official_base_url("codex") in tg.sent[-1]["text"]
    await _input(gw, ws, "synth-new-official-key", 22)
    assert (2002, 22) in tg.deleted
    assert gw.credentials.get("codex")["base_url"] == official_base_url("codex")
    assert not engine.probe_calls and "No model request" in tg.sent[-1]["text"]
    await _click(gw, ws, "ep:test:codex")
    confirm, cancel = _buttons(tg.keyboards[-1])
    assert "charge" in tg.keyboards[-1]["text"] and official_base_url("codex") in tg.keyboards[-1]["text"]
    await _click(gw, ws, cancel)
    await _click(gw, ws, confirm)
    assert not engine.probe_calls and tg.answers[-1]["show_alert"]
    await _click(gw, ws, "ep:test:codex")
    confirm, _ = _buttons(tg.keyboards[-1])
    gw.credentials.save("codex", "https://two.invalid/api", "synth-credential-for-two")
    await _click(gw, ws, confirm)
    assert not engine.probe_calls and "changed" in tg.answers[-1]["text"]
    await _click(gw, ws, "ep:test:codex")
    confirm, _ = _buttons(tg.keyboards[-1])
    token = confirm.rsplit(":", 1)[-1]
    pending = gw.router_ctx._confirm_tokens
    pending[token] = replace(pending[token], expires_at=0.0)
    await _click(gw, ws, confirm)
    assert not engine.probe_calls and "expired" in tg.answers[-1]["text"]
    await _click(gw, ws, "ep:test:codex")
    confirm, _ = _buttons(tg.keyboards[-1])
    await _click(gw, ws, confirm, sender=9876)
    assert not engine.probe_calls
    engine.probe_result = (False, "failure synth-credential-for-two", "api_key")
    await asyncio.gather(_click(gw, ws, confirm), _click(gw, ws, confirm))
    assert engine.probe_calls == [("https://two.invalid/api", "synth-credential-for-two")]
    assert gw.storage.db.get_meta("endpoint_state:codex") == "ERROR"
    rendered = json.dumps([tg.edits, tg.keyboards, tg.sent, tg.answers])
    assert "synth-credential" not in rendered and "synth-new-official-key" not in rendered
    assert "synth-credential" not in gw.storage.db.get_meta("pending_inputs_v3")


async def test_cli_login_no_key_forwarding_or_telegram_elevation(
    local_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, tg, engine, catalog = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    gw.credentials.save("codex", "", "", "login")
    await _command(gw, ws, "/settings")
    assert "Local Codex CLI login" in tg.keyboards[-1]["text"]
    await _command(gw, ws, "/models")
    assert not catalog.calls and "Enter a model ID manually" in tg.keyboards[-1]["text"]
    await _click(gw, ws, "ep:test:codex")
    assert not engine.probe_calls and "on the host" in tg.answers[-1]["text"]
    await _click(gw, ws, "cfg:full")
    await _command(gw, ws, "/permissions full")
    await _command(gw, ws, "/status")
    assert "Execution mode: workspace" in tg.sent[-1]["text"]
    called: list[str] = []

    async def submit(workspace, *, user_id, goal_spec):
        from types import SimpleNamespace

        called.append(goal_spec.objective)
        return SimpleNamespace(task_id=19, queue_position=1, queued_behind_active=False)

    monkeypatch.setattr(gw.scheduler, "submit_goal", submit)
    await _command(gw, ws, "/goal 保留原文 {objective} --max-turns 1")
    assert called == ["保留原文 {objective}"]
    assert "Started goal #19" in tg.sent[-1]["text"] and called[0] in tg.sent[-1]["text"]
    assert not engine.probe_calls and gw.credentials.get("codex")["api_key"] == ""


async def test_topic_files_replay_and_private_settings_boundaries(local_gateway) -> None:
    gw, tg, engine, _ = local_gateway
    a, b = [gw.workspace_manager.resolve_workspace(-49, topic, "supergroup") for topic in (1, 2)]
    files = gw.storage.artifacts
    aid = files.add_artifact(
        None, -49, "sample-a.txt", "source-a", "store-a", 10, "a", workspace_key=a.workspace_key, topic_id=1
    )
    files.set_state(aid, "UNKNOWN")
    for i in range(12):
        files.add_artifact(
            None,
            -49,
            f"sample-b-{i}.txt",
            f"source-b-{i}",
            f"store-b-{i}",
            5,
            str(i),
            workspace_key=b.workspace_key,
            topic_id=2,
        )
    await _command(gw, a, "/files")
    assert "sample-a.txt" in tg.keyboards[-1]["text"] and "sample-b" not in tg.keyboards[-1]["text"]
    await _click(gw, b, f"ops:file:{aid}")
    assert "not found" in tg.sent[-1]["text"]
    await _click(gw, a, f"ops:file:{aid}")
    confirm, _ = _buttons(tg.keyboards[-1])
    await _click(gw, b, confirm)
    assert tg.answers[-1]["show_alert"] and files.get_artifact(aid, -49)["status"] == "UNKNOWN"
    await _click(gw, a, confirm)
    assert files.get_artifact(aid, -49)["status"] == "READY"
    for data in (
        "ep:cfg:codex",
        "ep:key:codex",
        "ep:test:codex",
        "ins:show",
        "cfg:endpoint",
        "sync:export",
        "bkp:create",
        "upd:all",
    ):
        await _click(gw, a, data)
        assert tg.answers[-1]["show_alert"] and "private chat" in tg.answers[-1]["text"]
    assert not engine.probe_calls and gw.pending_inputs.get(a.workspace_key) is None
    assert not tg.documents


async def test_long_session_identifier_uses_bounded_one_time_reference(local_gateway) -> None:
    gw, tg, engine, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    long_id = "会话" * 24
    engine.sessions_catalog = [{"id": long_id, "title": "用户标题 <&>"}, {"id": "legacy-id", "title": "Second"}]
    await _command(gw, ws, "/sessions")
    ref, regular = _buttons(tg.keyboards[-1])
    assert ref.startswith("sess:ref:") and len(ref.encode("utf-8")) <= 64
    assert regular == "sess:sel:legacy-id"
    await _click(gw, ws, ref)
    assert engine.resumed_sessions[-1][0] == long_id
    await _click(gw, ws, ref)
    assert tg.answers[-1]["show_alert"] and len(engine.resumed_sessions) == 1
    await _click(gw, ws, regular)
    assert engine.resumed_sessions[-1][0] == "legacy-id"
    await _click(gw, ws, "sess:sel:" + "界" * 22)
    assert tg.answers[-1]["show_alert"] and len(engine.resumed_sessions) == 2


async def test_instructions_cancel_invalidates_old_clear_button(local_gateway) -> None:
    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    instruction = "保留原文 <T>& {value}"
    gw.router_ctx.save_pre_instructions(instruction)
    await _click(gw, ws, "ins:show")
    assert instruction in tg.sent[-1]["text"]
    await _click(gw, ws, "ins:clear")
    confirm, cancel = _buttons(tg.edits[-1])
    await _click(gw, ws, cancel)
    await _click(gw, ws, confirm)
    assert tg.answers[-1]["show_alert"] and gw.prompt_store.read() == instruction
    assert "expired" in tg.answers[-1]["text"]
    assert current_locale() == "zh-CN"


async def test_background_batches_recover_workspace_language_and_preserve_notes(
    local_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, tg, _, _ = local_gateway
    submitted = []

    async def submit(prompt, attachments, **kwargs):
        submitted.append((kwargs["workspace_key"], prompt, current_locale()))
        return 100 + len(submitted)

    monkeypatch.setattr(gw, "submit_batch_task", submit)
    for topic, language in ((1, "zh-CN"), (2, "en")):
        key = f"topic:-49:{topic}"
        with workspace_scope(gw.storage, key, language):
            for mid, text in enumerate(("/batch", "用户 Note <tag> {value}", "/run"), topic * 10):
                message = make_message(text, chat_id=-49, chat_type="supergroup", topic_id=topic, message_id=mid)
                assert await gw.batches.handle(message, workspace_key=key, topic_id=topic)
    await gw.batches.process()
    assert submitted == [
        ("topic:-49:1", "用户 Note <tag> {value}", "zh-CN"),
        ("topic:-49:2", "用户 Note <tag> {value}", "en"),
    ]
    replies = {msg["message_thread_id"]: msg["text"] for msg in tg.sent}
    assert "批次" in replies[1] and "submitted as task" in replies[2]


async def test_english_diagnostics_and_internal_errors(local_gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_tg import diagnostics
    from codex_tg.ui import humanize_error

    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)

    async def state(_unit):
        return "active"

    monkeypatch.setattr(diagnostics, "systemd_state", state)
    monkeypatch.setattr(diagnostics, "codex_components", lambda: {"paired": False})
    await _command(gw, ws, "/diagnose")
    await gw.wait_background()
    report = tg.sent[-1]["text"]
    assert "Gateway diagnostics" in report and "SQLite: OK" in report
    assert "No config.toml" in report and "synth-credential" not in report
    assert not re.search("[\u3400-\u9fff]", report)
    with workspace_scope(gw.storage, ws.workspace_key):
        assert "secrets" in humanize_error("文件疑似包含密钥或凭据，已阻止自动交付")
        assert "signature" in humanize_error("配置模板签名校验失败")
        assert humanize_error("模型报错 {x} <>&") == "模型报错 {x} <>&"


async def test_stale_key_entry_and_credential_rotation_during_probe(
    local_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, tg, engine, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    await _click(gw, ws, "ep:key:codex")
    gw.credentials.save("codex", "https://two.invalid/api", "synth-credential-for-two")
    await _input(gw, ws, "do-not-store", 90)
    assert gw.credentials.get("codex")["api_key"] == "synth-credential-for-two"
    assert "changed" in tg.sent[-1]["text"] and not engine.probe_calls
    assert "do-not-store" not in str(tg.sent) and (2002, 90) in tg.deleted

    async def rotate(*args, **kwargs):
        gw.credentials.save("codex", "https://three.invalid/api", "synth-credential-for-three")
        return True, "OK", "api_key"

    monkeypatch.setattr(engine, "probe_endpoint", rotate)
    await _click(gw, ws, "ep:test:codex")
    await _click(gw, ws, _buttons(tg.keyboards[-1])[0])
    assert "changed" in tg.sent[-1]["text"]
    assert gw.credentials.get("codex")["api_key"] == "synth-credential-for-three"
    assert not gw.storage.db.get_meta("endpoint_state:codex")


def _history(gw: Gateway, ws: WorkspaceRecord, sid: str, *, status: str = "DONE", owner: int = 1001) -> int:
    tid, _, _ = gw.storage.tasks.enqueue(
        user_id=owner,
        chat_id=ws.chat_id,
        thread_id=sid,
        text=f"Task for {sid}",
        attachments=[],
        cwd=ws.cwd,
        engine=ws.engine,
        session_id=sid,
        status=status,
        workspace_key=ws.workspace_key,
        topic_id=ws.topic_id,
    )
    return tid


async def test_topic_history_is_filtered_on_every_page_and_on_old_buttons(local_gateway) -> None:
    gw, tg, engine, _ = local_gateway
    a, b = [gw.workspace_manager.resolve_workspace(-49, topic, "supergroup") for topic in (1, 2)]
    dm = gw.workspace_manager.resolve_workspace(2002)
    own = _history(gw, a, "topic-a")
    foreign = _history(gw, b, "topic-b", status="ERROR")
    _history(gw, dm, "private")
    _history(gw, a, "former-owner", owner=999)
    for index in range(10):
        _history(gw, b, f"sibling-{index}")
    engine.sessions_catalog = [{"id": f"sibling-{i}", "title": f"sibling title {i}"} for i in range(8)]
    engine.sessions_catalog.extend(
        {"id": sid, "title": f"title for {sid}"} for sid in ("private", "topic-b", "topic-a", "former-owner", "unknown")
    )
    await _command(gw, a, "/sessions")
    assert _buttons(tg.keyboards[-1]) == ["sess:page:1"]
    assert "sibling" not in str(tg.keyboards[-1])
    await _click(gw, a, "sess:page:1")
    assert _buttons(tg.edits[-1]) == ["sess:sel:topic-a", "sess:page:0"]
    assert "title for topic-a" in str(tg.edits[-1])
    for sid in ("private", "topic-b", "sibling-1", "unknown", "former-owner"):
        await _click(gw, a, f"sess:sel:{sid}")
        assert tg.answers[-1]["show_alert"]
    assert not engine.resumed_sessions
    await _click(gw, a, "sess:sel:topic-a")
    assert engine.resumed_sessions[-1][0] == "topic-a"
    await _command(gw, a, "/tasks")
    assert _buttons(tg.keyboards[-1]) == [f"ops:task:{own}"]
    await _command(gw, a, f"/tasks {foreign}")
    assert "Task for topic-b" not in tg.sent[-1]["text"]
    previous = len(tg.keyboards)
    for prefix in ("task:detail", "task:stop", "ops:task", "ops:retry"):
        await _click(gw, a, f"{prefix}:{foreign}")
    assert len(tg.keyboards) == previous
    assert "Task for topic-b" not in str([tg.keyboards, tg.edits, tg.sent])
    await _click(gw, dm, "sess:page:1")
    assert "sess:sel:private" in _buttons(tg.edits[-1])
    assert "sess:sel:topic-a" not in _buttons(tg.edits[-1])
    await _click(gw, dm, "sess:sel:topic-b")
    assert tg.answers[-1]["show_alert"] and len(engine.resumed_sessions) == 1
    gw.workspace_manager.unbind_group(-49)
    await _click(gw, a, "sess:sel:topic-a")
    assert tg.answers[-1]["show_alert"] and len(engine.resumed_sessions) == 1


async def test_rooted_topic_and_dm_cwd_history_and_manual_files(
    local_gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, tg, engine, _ = local_gateway
    root = tmp_path.resolve()
    config = replace(gw.config, workspace_root=root)
    gw.config = gw.router_ctx.config = gw.workspace_manager.config = config
    gw.delivery.workspace_root = root
    dm = gw.workspace_manager.resolve_workspace(2002)
    a, b = [gw.workspace_manager.resolve_workspace(-49, topic, "supergroup") for topic in (3, 4)]
    assert Path(a.cwd) == root / "topics" / "-49" / "3"
    folder = root / "second-project"
    folder.mkdir()
    _history(gw, dm, "first-dm")
    gw.workspace_manager.persist_session_id(dm, "first-dm")
    second = gw.workspace_manager.change_directory(dm.workspace_key, str(folder))
    _history(gw, second, "second-dm")
    _history(gw, a, "first-topic")
    _history(gw, b, "second-topic")
    engine.sessions_catalog = [
        {"id": sid, "title": sid} for sid in ("first-dm", "second-dm", "first-topic", "second-topic", "unbound")
    ]
    await _command(gw, second, "/sessions")
    assert _buttons(tg.keyboards[-1]) == ["sess:sel:second-dm"]
    await _click(gw, second, "sess:sel:first-dm")
    assert tg.answers[-1]["show_alert"] and not engine.resumed_sessions
    restored = gw.workspace_manager.change_directory(dm.workspace_key, dm.cwd)
    assert restored.session_id == "first-dm"
    await _command(gw, restored, "/sessions")
    assert _buttons(tg.keyboards[-1]) == ["sess:sel:first-dm"]
    await _command(gw, a, "/sessions")
    assert _buttons(tg.keyboards[-1]) == ["sess:sel:first-topic"]
    await _click(gw, a, "sess:sel:second-topic")
    assert tg.answers[-1]["show_alert"] and not engine.resumed_sessions
    await _click(gw, a, "sess:sel:first-topic")
    assert engine.resumed_sessions[-1][0] == "first-topic"
    sample = Path(a.cwd) / "sample.txt"
    sample.write_text("An offline file", encoding="utf-8")
    await _command(gw, b, f"/sendfile {sample}")
    assert not gw.storage.artifacts.list_artifacts(-49)
    await _command(gw, a, f"/sendfile {sample}")
    row = gw.storage.artifacts.list_artifacts(-49)[0]
    assert (row["workspace_key"], row["topic_id"]) == (a.workspace_key, 3)
    captured = []

    async def register(path, chat_id, *, workspace_key, topic_id):
        captured.append((chat_id, workspace_key, topic_id))
        return 10

    monkeypatch.setattr(gw.delivery, "register_manual_file", register)
    await gw.handle_message(make_message("/sendfile example.txt", language_code="en"))
    await gw.handle_message(
        make_message("/sendfile example.txt", chat_type="supergroup", chat_id=-49, language_code="en")
    )
    assert captured == [(2002, dm.workspace_key, None), (-49, "topic:-49:0", 0)]


@pytest.mark.parametrize("language", ["en", "zh-CN"])
async def test_standalone_update_and_sync_do_not_contact_unconfigured_sources(
    local_gateway,
    language: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_tg import diagnostics
    from codex_tg.router import update_panel

    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    config = replace(gw.config, release_base_url="")
    gw.router_ctx.config = gw.config = config
    gw.config_sync.release_base = ""
    config.release_public_key_path.write_text("dummy test key", encoding="ascii")
    config.config_public_key_path.write_text("dummy test key", encoding="ascii")
    monkeypatch.delenv("CODEX_TG_CONFIG_TEMPLATE_URL", raising=False)
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("unexpected request")
        pytest.fail("No release or template source is configured")

    async def active(unit):
        return "active"

    monkeypatch.setattr(update_panel, "_read_release", forbidden)
    monkeypatch.setattr(gw.ops_menu, "_update_launcher", forbidden)
    monkeypatch.setattr(gw.config_sync, "sync", forbidden)
    monkeypatch.setattr(diagnostics.httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(diagnostics, "systemd_state", active)
    monkeypatch.setattr(diagnostics, "codex_components", lambda: {"paired": False})
    for action in ("/update", "/update check", "/update all", "/syncconfig run", "/syncconfig template"):
        await _command(gw, ws, action, language=language)
        text = tg.sent[-1]["text"]
        assert "/backup create" in text and "installer/self_host.py upgrade --manifest" in text
        assert "latest.json.sig" in text and "--public-key" in text and "self_host.py check" in text
        assert ("本机安装" in text) == (language == "zh-CN")
    await _command(gw, ws, "/syncconfig", language=language)
    assert _buttons(tg.keyboards[-1]) == ["sync:status", "sync:export"]
    assert "CODEX_TG_CONFIG_TEMPLATE_URL" in tg.keyboards[-1]["text"]
    for action in ("upd:check", "upd:all", "upd:confirm:stale"):
        await _click(gw, ws, action)
        assert "self_host.py upgrade" in tg.edits[-1]["text"] and not _buttons(tg.edits[-1])
    await _click(gw, ws, "sync:run")
    assert "self_host.py upgrade" in tg.sent[-1]["text"]
    await _command(gw, ws, "/diagnose")
    await gw.wait_background()
    assert "/update" in tg.sent[-1]["text"] and "/syncconfig" in tg.sent[-1]["text"]
    assert not calls and not gw.backups.list()
    monkeypatch.setenv("CODEX_TG_CONFIG_TEMPLATE_URL", str(gw.data_dir / "example.json"))
    await _command(gw, ws, "/syncconfig")
    assert "sync:run" in _buttons(tg.keyboards[-1])
    assert "self_host.py upgrade" in tg.keyboards[-1]["text"]


@pytest.mark.parametrize("kind", ["update", "retry_task", "restore_backup"])
async def test_sensitive_buttons_expire_recheck_identity_and_are_single_use(
    local_gateway,
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    gw, tg, _, _ = local_gateway
    ctx = gw.router_ctx
    ws = gw.workspace_manager.resolve_workspace(2002)
    other = gw.workspace_manager.resolve_workspace(-49, 1, "supergroup")
    tid = _history(gw, ws, "retry-source", status="INTERRUPTED")
    backup = gw.backups.create("synthetic")
    actions: list[tuple[Any, ...]] = []

    async def launch(mode):
        actions.append(("update", mode))
        return 0

    def restore(name, chat_id, user_id):
        actions.append(("restore_backup", name, chat_id, user_id))
        return backup

    async def retry(workspace, task_id, *, user_id):
        actions.append(("retry_task", task_id, workspace.workspace_key, user_id))
        return SimpleNamespace(task_id=88, queue_position=1)

    monkeypatch.setattr(gw.ops_menu, "_update_launcher", launch)
    monkeypatch.setattr(gw.scheduler, "retry_task", retry)
    monkeypatch.setattr(gw.backups, "restore", restore)

    async def request() -> str:
        old_button = {
            "update": "upd:normal",
            "retry_task": f"ops:retry:{tid}",
            "restore_backup": f"bkp:restore:{backup.name}",
        }
        await _click(gw, ws, old_button[kind])
        assert "two minutes" in tg.keyboards[-1]["text"]
        return _buttons(tg.keyboards[-1])[0]

    first = await request()
    token = first.rsplit(":", 1)[-1]
    ctx._confirm_tokens[token] = replace(ctx._confirm_tokens[token], expires_at=0.0)
    await _click(gw, ws, first)
    assert tg.answers[-1]["show_alert"] and not actions
    replaced = await request()
    confirmation = await request()
    await _click(gw, ws, replaced)
    assert tg.answers[-1]["show_alert"] and not actions
    token = confirmation.rsplit(":", 1)[-1]
    await _click(gw, ws, confirmation, sender=888)
    await _click(gw, other, confirmation)
    await _click(gw, other, f"ops:cancel:{token}")
    await _click(gw, ws, f"ep:confirm:{token}")
    previous = ctx.config
    ctx.config = replace(ctx.config, allowed_user_id=888)
    await _click(gw, ws, confirmation, sender=888)
    assert _is_expired(tg) and not actions and token in ctx._confirm_tokens
    ctx.config = previous
    await asyncio.gather(_click(gw, ws, confirmation), _click(gw, ws, confirmation))
    assert actions == [
        {
            "retry_task": (kind, tid, ws.workspace_key, 1001),
            "restore_backup": (kind, backup.name, 2002, 1001),
            "update": (kind, "normal"),
        }[kind]
    ]
    await _click(gw, ws, confirmation)
    assert _is_expired(tg) and len(actions) == 1


def _is_expired(tg: FakeTelegram) -> bool:
    return bool(tg.answers[-1]["show_alert"] and "expired" in tg.answers[-1]["text"])


async def test_sensitive_confirmations_refuse_modified_targets(local_gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    backup = gw.backups.create("synthetic")
    tid = _history(gw, ws, "retry-source", status="ERROR")

    def unexpected(*args, **kwargs):
        pytest.fail("A changed target must not execute")

    monkeypatch.setattr(gw.ops_menu, "_update_launcher", unexpected)
    monkeypatch.setattr(gw.scheduler, "retry_task", unexpected)
    monkeypatch.setattr(gw.backups, "restore", unexpected)
    await _command(gw, ws, "/update force")
    confirmation = _buttons(tg.keyboards[-1])[0]
    gw.router_ctx.config = replace(gw.router_ctx.config, release_base_url="https://other.invalid")
    await _click(gw, ws, confirmation)
    assert _is_expired(tg)
    await _click(gw, ws, f"bkp:restore:{backup.name}")
    confirmation = _buttons(tg.keyboards[-1])[0]
    backup.write_bytes(b"synthetic replacement")
    await _click(gw, ws, confirmation)
    assert "no longer available" in tg.edits[-1]["text"]
    await _command(gw, ws, f"/retry {tid}")
    confirmation = _buttons(tg.keyboards[-1])[0]
    gw.credentials.save("codex", "https://rotated.invalid/v1", "synth-rotated-key")
    await _click(gw, ws, confirmation)
    assert "expired" in tg.edits[-1]["text"]
    await _command(gw, ws, f"/retry {tid}")
    confirmation = _buttons(tg.keyboards[-1])[0]
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE tasks SET user_id=888 WHERE id=?", (tid,))
    await _click(gw, ws, confirmation)
    assert "expired" in tg.edits[-1]["text"]
    await _click(gw, ws, f"ops:task:{tid}")
    assert "not found" in tg.sent[-1]["text"]
    await _click(gw, ws, f"ops:retry:{tid}")
    assert "Only failed or interrupted" in tg.sent[-1]["text"]


async def test_legacy_clear_buttons_are_bound_to_original_queue_and_goal(local_gateway) -> None:
    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    old = _history(gw, ws, "queued-old", status="QUEUED")
    await _click(gw, ws, "q:clear")
    confirm = _buttons(tg.edits[-1])[0]
    assert confirm.startswith("q:confirm:") and gw.storage.tasks.queue_count() == 1
    new = _history(gw, ws, "queued-new", status="QUEUED")
    await _click(gw, ws, confirm)
    assert gw.storage.tasks.task(old, 2002)["status"] == "CANCELLED"
    assert gw.storage.tasks.task(new, 2002)["status"] == "QUEUED"
    await _click(gw, ws, confirm)
    assert _is_expired(tg) and gw.storage.tasks.queue_count() == 1
    goals = gw.storage.goals
    await goals.aupsert_goal(
        goal_id="old-goal",
        workspace_key=ws.workspace_key,
        chat_id=2002,
        engine="codex",
        session_id="old-session",
        objective="Review tests",
    )
    await _click(gw, ws, "goal:clear")
    old_confirm = _buttons(tg.edits[-1])[0]
    assert old_confirm.startswith("goal:confirm:") and "Review tests" in tg.edits[-1]["text"]
    await goals.aclear_goal("old-session")
    await goals.aupsert_goal(
        goal_id="new-goal",
        workspace_key=ws.workspace_key,
        chat_id=2002,
        engine="codex",
        session_id="new-session",
        objective="Do not clear this",
    )
    await _click(gw, ws, old_confirm)
    assert "expired" in tg.edits[-1]["text"] and goals.get_goal("new-goal").status == "active"
    await _click(gw, ws, "goal:clear")
    fresh_confirm = _buttons(tg.edits[-1])[0]
    await _click(gw, ws, fresh_confirm)
    assert goals.get_goal("new-goal").status == "cleared"
    await _click(gw, ws, fresh_confirm)
    assert _is_expired(tg)


@pytest.mark.parametrize("during_download", [True, False])
async def test_batch_stops_when_group_binding_is_revoked(
    local_gateway, monkeypatch: pytest.MonkeyPatch, during_download: bool
) -> None:
    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(-49, 2, "supergroup")
    attempts = []

    async def download(message):
        attempts.append(message["message_id"])
        gw.workspace_manager.unbind_group(-49)
        return []

    async def no_submit(*args, **kwargs):
        pytest.fail("A revoked group cannot submit a queued upload batch")

    monkeypatch.setattr(gw, "save_attachment", download)
    monkeypatch.setattr(gw, "submit_batch_task", no_submit)
    for mid, text in enumerate(("/batch", "Read this file", "/run"), 90):
        await gw.handle_message(
            make_message(text, chat_id=-49, chat_type="supergroup", topic_id=2, language_code="en", message_id=mid)
        )
    assert gw.batches.open_batches(-49, ws.workspace_key)
    if not during_download:
        gw.workspace_manager.unbind_group(-49)
    rendered = (len(tg.sent), len(tg.edits))
    await gw.batches.process()
    assert not gw.batches.open_batches(-49, ws.workspace_key)
    assert attempts == ([91] if during_download else [])
    assert (len(tg.sent), len(tg.edits)) == rendered


async def test_saved_revision_and_probe_exceptions_never_echo_secrets(
    local_gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, tg, engine, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    key = "fake-credential-isolation-123"

    async def fail(*args, **kwargs):
        raise ValueError(f"provider returned {key}")

    monkeypatch.setattr(engine, "apply_endpoint", fail)
    await _click(gw, ws, "ep:key:codex")
    await _input(gw, ws, key, 411)
    assert gw.credentials.get("codex")["api_key"] == key
    assert "were saved" in tg.sent[-1]["text"] and "No model request" in tg.sent[-1]["text"]
    assert not engine.probe_calls and (2002, 411) in tg.deleted
    monkeypatch.setattr(engine, "probe_endpoint", fail)
    await _click(gw, ws, "ep:test:codex")
    await _click(gw, ws, _buttons(tg.keyboards[-1])[0])
    assert "verify any charges" in tg.sent[-1]["text"]
    assert gw.storage.db.get_meta("endpoint_state:codex") == "ERROR"
    assert key not in str([tg.keyboards, tg.sent, tg.edits, tg.answers])


async def test_long_secrets_redacted_before_keyboard_and_task_preview_limits(local_gateway) -> None:
    from codex_tg.ui import format_goal_summary

    gw, tg, _, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    secret = "offline-private-fragment-" + "x" * 320
    gw.sanitizer.add_secret(secret)
    tid = _history(gw, ws, "visible", status="QUEUED")
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE tasks SET text=? WHERE id=?", ("Inspect " + secret, tid))
    gw.storage.artifacts.add_artifact(
        None, 2002, secret + ".txt", "input", "vault", 1, "digest", workspace_key=ws.workspace_key
    )
    for cmd in ("/queue", "/tasks", f"/tasks {tid}", "/files"):
        await _command(gw, ws, cmd)
    cards = str([tg.keyboards, tg.sent, tg.edits])
    assert "[REDACTED]" in cards and "offline-private" not in cards
    summary = format_goal_summary({"objective": secret, "detail": secret}, sanitizer=gw.sanitizer)
    assert summary.count("[REDACTED]") == 2 and "offline-private" not in summary


async def test_rooted_topic_delivery_list_and_legacy_resend_share_the_same_scope(
    local_gateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_tg.delivery import call_tool

    gw, tg, _, _ = local_gateway
    root = tmp_path.resolve()
    config = replace(gw.config, workspace_root=root)
    gw.config = gw.router_ctx.config = gw.workspace_manager.config = config
    gw.delivery.workspace_root = root
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(root))
    here, other = [gw.workspace_manager.resolve_workspace(-49, n, "supergroup") for n in (11, 12)]
    local = Path(here.cwd) / "report-here.txt"
    sibling = Path(other.cwd) / "report-other.txt"
    for report in (local, sibling):
        report.write_text("Synthetic report", encoding="utf-8")
    tid = _history(gw, here, "delivery-source", status="QUEUED")
    assert gw.storage.tasks.claim_next(here.workspace_key)["id"] == tid
    gw.delivery.register_active_task(
        tid,
        engine=here.engine,
        chat_id=here.chat_id,
        workspace_key=here.workspace_key,
        topic_id=here.topic_id,
        cwd=here.cwd,
    )
    try:
        monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", str(tid))
        with workspace_scope(gw.storage, here.workspace_key, "en"):
            result = call_tool(
                gw.data_dir,
                config.database_path,
                gw.delivery.delivery_token,
                here.engine,
                config.allowed_chat_id,
                config.allowed_user_id,
                "telegram_send_file",
                {"paths": [str(local), str(sibling)]},
                env_file=tmp_path / "synthetic.env",
            )
        sent, blocked = result["files"]
        assert sent["status"] == "READY" and blocked["status"] == "REJECTED"
        assert "outside" in blocked["reason"]
        aid = sent["id"]
        await _command(gw, here, "/files")
        assert _buttons(tg.keyboards[-1]) == [f"ops:file:{aid}"]
        assert local.name in tg.keyboards[-1]["text"] and sibling.name not in tg.keyboards[-1]["text"]
        await _command(gw, other, "/files")
        assert local.name not in tg.sent[-1]["text"]
        gw.storage.artifacts.set_state(aid, "DELIVERED")
        await gw.handle_callback(make_callback(f"ops:file:{aid}", chat_type="supergroup", chat_id=-49, topic_id=12))
        assert gw.storage.artifacts.get_artifact(aid, -49)["status"] == "DELIVERED"
        await gw.handle_callback(make_callback(f"ops:file:{aid}", chat_type="supergroup", chat_id=-49, topic_id=11))
        assert gw.storage.artifacts.get_artifact(aid, -49)["status"] == "READY"
    finally:
        gw.delivery.unregister_active_task(tid)


@pytest.mark.parametrize(("language", "label"), [("en", "Sign-in required"), ("zh-CN", "需要登录")])
async def test_diagnostics_explain_service_login_and_do_not_require_curl(
    local_gateway, monkeypatch: pytest.MonkeyPatch, language: str, label: str,
) -> None:
    from codex_tg import diagnostics
    from codex_tg.engine.protocol import EngineHealth
    from codex_tg.i18n import t

    gw, tg, engine, _ = local_gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    gw.credentials.save("codex", "", "", "login")

    async def health():
        return EngineHealth(True, t("auth.codex_login_required"), "0.173.0", {"login_required": True})

    async def state(_unit):
        return "active"

    monkeypatch.setattr(engine, "health_check", health)
    monkeypatch.setattr(diagnostics, "systemd_state", state)
    monkeypatch.setattr(diagnostics, "codex_components", lambda: {"paired": True, "cli_installation": "absent"})
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None if name == "curl" else "/usr/bin/" + name)
    await _command(gw, ws, "/diagnose", language=language)
    await gw.wait_background()
    report = tg.sent[-1]["text"]
    assert label in report and "sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login --device-auth" in report
    assert "curl" not in report and "READY" not in report
