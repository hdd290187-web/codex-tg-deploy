"""Exercise Telegram command admission and goal billing with synthetic peers."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from _commander_doubles import FakeEngine, FakeModelCatalog, FakeTelegram, make_callback, make_message, make_test_config

from codex_tg.app import Gateway
from codex_tg.router import SUPPORTED_COMMANDS


@pytest.fixture
async def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("CODEX_TG_EXECUTION_MODE", "workspace")
    telegram = FakeTelegram()
    engines = [FakeEngine("codex", display_name="Codex"), FakeEngine("claude", display_name="Claude Code")]
    gw = Gateway(
        make_test_config(tmp_path, release_base_url=""), engines=engines, telegram=telegram,
        model_catalog=FakeModelCatalog(), default_cwd=str(tmp_path), seed_from_environment=False,
        board_min_edit_interval=0, board_heartbeat_interval=0,
    )
    for engine in engines:
        engine.goal_store = gw.storage.goals
        gw.credentials.save(engine.engine_id, f"https://{engine.engine_id}.invalid/v1", f"synthetic-{engine.engine_id}")
    try:
        yield gw, telegram
    finally:
        await gw.close()


@pytest.mark.parametrize("known", [False, True])
async def test_foreign_commands_never_enter_inbox_or_bootstrap_group(gateway, known: bool) -> None:
    gw, tg = gateway
    if known:
        gw.bot = await tg.get_me()
    bind = make_message("/bindgroup@OtherBot", chat_id=-42, chat_type="supergroup")
    await gw.inbox.areceive([{"update_id": 1, "message": bind}])
    assert not await gw.inbox.adispatch_one()
    assert gw.inbox.store.get_offset() == 2
    await gw.handle_message(bind)
    await gw.command_router.handle_bindgroup_bootstrap(bind, chat_id=-42, chat_type="supergroup", sender_id=1001)
    assert not gw.workspace_manager.is_group_authorized(-42)
    assert not tg.sent

    gw.workspace_manager.bind_group(-42, 1001)
    for command in SUPPORTED_COMMANDS:
        for message in (
            make_message(f"{command}@OtherBot"),
            make_message(f" {command}@OtherBot arg", chat_id=-42, chat_type="supergroup", topic_id=5),
            make_message(f"{command}@OtherBot", document={"file_id": "sample"}),
        ):
            assert not gw.authorized(message), command
    await gw.handle_message(make_message("/bindgroup@OtherBot unbind", chat_id=-42, chat_type="supergroup"))
    assert gw.workspace_manager.is_group_authorized(-42)
    assert not tg.sent and not tg.keyboards


async def test_plain_and_self_addressed_commands_follow_current_bot_identity(gateway) -> None:
    gw, tg = gateway
    own = make_message("/status@CODEX_TG_TEST_BOT", language_code="en")
    for username in (None, "", "  "):
        gw.bot = {"username": username}
        assert not gw.authorized(own)
        await gw.handle_message(own)
    assert not tg.sent
    await gw.handle_message(make_message("/status", language_code="en"))
    assert "Status" in tg.sent[-1]["text"]
    await gw.start()
    assert gw.authorized(own)
    await gw.handle_message(own)
    assert len(tg.sent) == 2 and "Status" in tg.sent[-1]["text"]
    assert gw.authorized(make_message("/cd directory@OtherBot"))
    assert gw.authorized(make_message("Ask @OtherBot for context"))
    for suffix in ("@", "@@codex_tg_test_bot", "@codex_tg_test_bot@OtherBot", "@codex_tg_test_bot_extra"):
        assert not gw.authorized(make_message("/status" + suffix))
    gw.bot = {"username": "RenamedBot"}
    assert not gw.authorized(own)
    assert gw.authorized(make_message("/status@renamedbot"))


async def test_other_recipient_cannot_cancel_input_or_control_batch_or_call_router_directly(gateway) -> None:
    gw, tg = gateway
    gw.bot = await tg.get_me()
    ws = gw.workspace_manager.resolve_workspace(2002)
    await gw.command_router.handle(
        make_message("/status@OtherBot"), ws, chat_id=2002, topic_id=None, chat_type="private", sender_id=1001,
    )
    gw.pending_inputs.set(ws.workspace_key, {"kind": "custom_model", "engine": "codex"})
    await gw.handle_message(make_message("/cancel@OtherBot"))
    assert gw.pending_inputs.get(ws.workspace_key)
    assert not tg.sent and not tg.keyboards
    await gw.handle_message(make_message("/cancel@codex_tg_test_bot"))
    assert gw.pending_inputs.get(ws.workspace_key) is None
    await gw.handle_message(make_message("/batch@codex_tg_test_bot"))
    count = len(tg.sent)
    for text in ("/run@OtherBot", "/cancel@OtherBot", "/batch@OtherBot"):
        await gw.handle_message(make_message(text))
    assert len(tg.sent) == count
    assert len(await gw.storage.batches.aopen_batches(2002)) == 1
    await gw.handle_message(make_message("/cancel"))
    assert not await gw.storage.batches.aopen_batches(2002)


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
async def test_owner_binding_warns_about_visibility_without_assuming_private_or_topics(gateway, locale: str) -> None:
    gw, tg = gateway
    gw.bot = await tg.get_me()
    await gw.handle_message(make_message("/bindgroup", language_code=locale))
    msg = make_message("/bindgroup@Codex_TG_Test_Bot", chat_id=-42, chat_type="supergroup", language_code=locale)
    msg["chat"].update(username="PublicExample", is_forum=False)
    assert not gw.authorized({**msg, "from": {"id": 5000}})
    await gw.handle_message(msg)
    assert gw.workspace_manager.is_group_authorized(-42)
    await gw.handle_callback(make_callback("cfg:groups", language_code=locale))
    for response in (tg.sent[0], tg.sent[1], tg.edits[-1]):
        text = response["text"]
        assert ("members" if locale == "en" else "成员") in text
        assert ("files" if locale == "en" else "文件") in text
        assert "private group" not in text.lower() and "私密群" not in text
    assert "/bindgroup unbind" in tg.sent[1]["text"]
    await gw.handle_message({**msg, "text": "/status"})
    assert ("Group workspace #0" if locale == "en" else "群组工作区 #0") in tg.sent[-1]["text"]
    await gw.handle_message({**msg, "text": "/bindgroup unbind"})
    assert not gw.workspace_manager.is_group_authorized(-42)


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize("option", ["--max-budget-usd 1.50", "--max-budget-usd=1.50"])
async def test_codex_refuses_usd_before_enqueuing_or_starting(gateway, locale: str, option: str) -> None:
    gw, tg = gateway
    await gw.handle_message(make_message(f"/goal Review code {option} --max-turns 3", language_code=locale))
    assert gw.storage.tasks.last_task() is None
    assert not tg.keyboards and not gw.registry.require("codex").goal_requests
    reply = tg.sent[-1]["text"]
    assert "Codex" in reply and "--max-budget-usd" in reply
    assert ("not started" if locale == "en" else "未启动") in reply
    assert ("provider" if locale == "en" else "服务商") in reply


async def _wait_for_goal(gw: Gateway) -> None:
    async def finished() -> None:
        while gw.storage.tasks.last_task()["status"] not in {"DONE", "ERROR"} or gw.scheduler.active_count():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(finished(), timeout=5)
    assert gw.storage.tasks.last_task()["status"] == "DONE"


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_goal_help_and_progress_match_supported_limits(gateway, locale: str, engine: str) -> None:
    gw, tg = gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    gw.workspace_manager.switch_engine(ws.workspace_key, engine, gw.registry)
    for command in ("/help", "/start", "/goal"):
        await gw.handle_message(make_message(command, language_code=locale))
        text = tg.sent[-1]["text"]
        assert "Claude" in text and "--max-budget-usd" in text
        assert ("Claude only" if locale == "en" else "仅 Claude") in text
    option = " --max-budget-usd=1.50" if engine == "claude" else ""
    await gw.handle_message(make_message(f"/goal Review --max-turns 2 --token-budget 9000{option}", language_code=locale))

    await _wait_for_goal(gw)
    spec = gw.registry.require(engine).goal_requests[0].goal
    assert spec.objective == "Review" and spec.max_turns == 2 and spec.token_budget == 9000
    assert spec.max_budget_usd == (1.5 if engine == "claude" else None)
    await gw.handle_message(make_message("/goal", language_code=locale))
    assert "Review" in tg.keyboards[-1]["text"]
    for panel in (tg.edits[-1], tg.keyboards[-1]):
        assert "Claude" in panel["text"] and ("USD" if locale == "en" else "美元") in panel["text"]
        assert ("provider" if locale == "en" else "服务商") in panel["text"]
    if engine == "claude":
        assert any("1.5" in row["text"] and ("between turns" if locale == "en" else "轮次之间") in row["text"] for row in tg.sent)


async def test_plain_binding_without_username_and_self_addressed_goal_without_flags(gateway) -> None:
    gw, tg = gateway
    group = make_message("/bindgroup", chat_id=-74, chat_type="group", language_code="en")
    await gw.handle_message(group)
    assert gw.workspace_manager.is_group_authorized(-74)
    gw.bot = await tg.get_me()
    await gw.handle_message({**group, "text": "/goal@OtherBot Review"})
    assert gw.storage.tasks.last_task() is None
    await gw.handle_message({**group, "text": "/goal@Codex_TG_Test_Bot Review"})
    await _wait_for_goal(gw)
    spec = gw.registry.require("codex").goal_requests[0].goal
    assert spec.objective == "Review" and spec.token_budget is None and spec.max_budget_usd is None


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
async def test_old_codex_goal_with_usd_cannot_be_restarted_by_command_or_button(gateway, locale: str) -> None:
    gw, tg = gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    tid, _, _ = gw.storage.tasks.enqueue(
        user_id=1001, chat_id=2002, thread_id="old", text="Review", attachments=[], cwd=ws.cwd,
        workspace_key=ws.workspace_key, engine="codex", kind="goal", status="INTERRUPTED",
        goal_spec_json=json.dumps({"objective": "Review", "max_budget_usd": 1.5}),
    )
    await gw.handle_message(make_message(f"/retry {tid}", language_code=locale))
    await gw.handle_callback(make_callback(f"ops:retry:{tid}", language_code=locale))
    assert not tg.keyboards and len(tg.sent) == 2
    assert all("--max-budget-usd" in reply["text"] for reply in tg.sent)
    assert gw.storage.tasks.queue_count() == 0


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
async def test_legacy_codex_goal_never_implies_an_enforced_dollar_cap(gateway, locale: str) -> None:
    gw, tg = gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    await gw.storage.goals.aupsert_goal(
        goal_id="old-goal", workspace_key=ws.workspace_key, chat_id=2002, engine="codex",
        session_id="old-session", objective="Review", max_budget_usd=1.5,
    )
    await gw.handle_message(make_message("/goal", language_code=locale))
    text = tg.keyboards[-1]["text"]
    assert "Codex" in text and ("no enforced USD limit" if locale == "en" else "美元上限不生效") in text


@pytest.mark.parametrize(("engine", "amount"), [("codex", None), ("claude", 1.5)])
async def test_supported_goal_retry_keeps_original_options(gateway, engine: str, amount: float | None) -> None:
    gw, tg = gateway
    ws = gw.workspace_manager.resolve_workspace(2002)
    gw.workspace_manager.switch_engine(ws.workspace_key, engine, gw.registry)
    tid, _, _ = gw.storage.tasks.enqueue(
        user_id=1001, chat_id=2002, thread_id="old", text="Review", attachments=[], cwd=ws.cwd,
        workspace_key=ws.workspace_key, engine=engine, kind="goal", status="ERROR",
        goal_spec_json=json.dumps({"objective": "Review", "max_budget_usd": amount, "max_turns": 3}),
    )
    await gw.handle_message(make_message(f"/retry {tid}", language_code="en"))
    button = tg.keyboards[-1]["keyboard"][0][0]["callback_data"]
    assert button.startswith("ops:confirm:")
    await gw.handle_callback(make_callback(button, language_code="en"))
    await _wait_for_goal(gw)
    spec = gw.registry.require(engine).goal_requests[0].goal
    assert spec.max_turns == 3 and spec.max_budget_usd == amount
