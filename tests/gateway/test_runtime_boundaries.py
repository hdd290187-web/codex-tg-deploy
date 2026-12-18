"""Exercise the installed gateway's trust boundaries without live network peers."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from _commander_doubles import FakeEngine, FakeTelegram, make_message, make_test_config

from codex_tg.app import Gateway
from codex_tg.context_history import recent_compactions, record_compaction
from codex_tg.credentials import clean_environment
from codex_tg.engine.protocol import CompactEvent, CompactOutcome
from codex_tg.i18n import current_locale, locale_scope, workspace_scope
from codex_tg.operations import FILE_STATES, TASK_STATES
from codex_tg.scheduler._recovery import drain_replies
from codex_tg.storage import UnifiedStorage
from codex_tg.telegram import resolve_telegram_api_base, safe_error
from codex_tg.ui.formatters import Sanitizer, is_probable_secret
from codex_tg.updater.io_ops import sanitize_detail


def _gateway(tmp_path: Path) -> tuple[Gateway, FakeEngine, FakeTelegram]:
    root = tmp_path / "work"
    root.mkdir(exist_ok=True)
    config = replace(
        make_test_config(tmp_path, release_base_url=""),
        workspace_root=root,
        database_path=tmp_path / "data" / "state.db",
        enable_claude=False,
    )
    engine = FakeEngine("codex", display_name="Codex", codex_home=tmp_path / "cli")
    tg = FakeTelegram()
    gw = Gateway(
        config,
        telegram=tg,
        engines=[engine],
        seed_from_environment=False,
        board_min_edit_interval=0,
        board_heartbeat_interval=0,
    )
    if not gw.credentials.current_ref("codex"):
        gw.credentials.save("codex", "", "", "login")
    return gw, engine, tg


@pytest.fixture
async def service(tmp_path: Path) -> AsyncIterator[tuple[Gateway, FakeEngine, FakeTelegram]]:
    gw, engine, tg = _gateway(tmp_path)
    try:
        await gw.start()
        gw.workspace_manager.bind_group(-47, 1001, "Test group")
        yield gw, engine, tg
    finally:
        await gw.close()


async def _idle(gw: Gateway) -> None:
    async def wait() -> None:
        while await gw.storage.tasks.aqueue_count() or gw.scheduler.active_count() or gw.storage.tasks.list_active():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), 15)


@pytest.mark.parametrize("hook", [{"url": "https://example.invalid/synthetic-webhook"}, {}])
async def test_verification_never_takes_over_unknown_or_existing_webhook(tmp_path: Path, hook: dict[str, str]) -> None:
    gw, engine, tg = _gateway(tmp_path)
    tg.webhook_info = hook
    try:
        with pytest.raises(RuntimeError, match="webhook") as error:
            await gw.start()
        assert "example.invalid" not in str(error.value)
        assert not tg.webhook_deleted and not tg.commands_set and not engine.started
        assert not gw.backups.list()
    finally:
        await gw.close()


async def test_existing_chinese_workspace_and_new_locale_survive_reboot(tmp_path: Path) -> None:
    with UnifiedStorage(tmp_path / "data" / "state.db") as old:
        old.sessions.ensure_chat(1001, 2002)
        old.sessions.upsert_workspace(
            "dm:2002", chat_id=2002, topic_id=None, mode="dm", cwd=str(tmp_path / "work"), engine="codex"
        )
    gw, engine, tg = _gateway(tmp_path)
    try:
        await gw.start()
        assert tuple(gw.registry.engine_ids()) == ("codex",)
        assert engine.started and engine.configure_endpoint_calls == [("", "", "login")]
        assert tg.commands_set and not tg.webhook_deleted and not engine.run_requests
        await gw.handle_message(make_message("/help", language_code="en"))
        assert "首次使用" in tg.sent[-1]["text"]
        assert gw.storage.db.get_meta("timezone:dm:2002") == "Asia/Shanghai"
        await gw.handle_message(make_message("/language en", message_id=2))
        await gw.handle_message(make_message("/timezone UTC+04:30", message_id=3))
        gw.workspace_manager.bind_group(-47, 1001, "New")
        await gw.handle_message(
            make_message("/help", message_id=4, chat_id=-47, chat_type="supergroup", topic_id=81, language_code="zz")
        )
        assert "First task" in tg.sent[-1]["text"]
    finally:
        await gw.close()
    gw, _, tg = _gateway(tmp_path)
    try:
        await gw.start()
        await gw.handle_message(make_message("/help", language_code="zh-TW"))
        assert "First task" in tg.sent[-1]["text"]
        assert gw.storage.db.get_meta("timezone:dm:2002") == "UTC+04:30"
        assert gw.storage.db.get_meta("locale:topic:-47:81") == "en"
    finally:
        await gw.close()


async def test_group_owner_rebinding_and_batch_replay_fail_closed(service, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, engine, tg = service
    manager = gw.workspace_manager
    one, two = [manager.resolve_workspace(-47, n, "supergroup") for n in (1, 2)]
    assert await gw.submit_batch_task("wrong chat", [], chat_id=2002, workspace_key=one.workspace_key) is None
    assert (
        await gw.submit_batch_task("wrong topic", [], chat_id=-47, topic_id=2, workspace_key=one.workspace_key) is None
    )
    monkeypatch.setattr(gw.scheduler, "ensure_worker", lambda _: None)
    source = "telegram:-47:312"
    first = await gw.scheduler.submit_task(one, user_id=1001, text="one", source_ref=source)
    repeat = await gw.scheduler.submit_task(one, user_id=1001, text="one", source_ref=source)
    assert first.task_id == repeat.task_id
    with pytest.raises(ValueError):
        await gw.scheduler.submit_task(two, user_id=1001, text="two", source_ref=source)
    gw.storage.sessions.bind_group(-47, 4567, "Different owner")
    assert not manager.is_group_authorized(-47) and not gw.delivery.is_authorized_delivery_chat(-47)
    before = len(tg.sent)
    await gw.handle_message(make_message("/status", chat_id=-47, chat_type="supergroup", topic_id=1))
    assert len(tg.sent) == before
    assert await gw.submit_batch_task("revoke", [], chat_id=-47, topic_id=1, workspace_key=one.workspace_key) is None
    assert gw.storage.tasks.queue_count() == 1 and not engine.run_requests


async def test_revoke_during_session_start_stops_dispatch(service, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, engine, tg = service
    ws = gw.workspace_manager.resolve_workspace(-47, 10, "supergroup")
    original = engine.create_session

    async def create(**kwargs: Any):
        session = await original(**kwargs)
        gw.workspace_manager.unbind_group(-47)
        return session

    monkeypatch.setattr(engine, "create_session", create)
    result = await gw.scheduler.submit_task(ws, user_id=1001, text="do not run")
    await _idle(gw)
    assert not engine.run_requests and not tg.edits
    assert gw.storage.tasks.task(result.task_id, -47)["status"] == "INTERRUPTED"
    assert not gw.delivery.active_task_ids() and await drain_replies(gw.scheduler) == 0


async def test_revoke_during_running_turn_stops_card_reply_and_deferred_compaction(service) -> None:
    gw, engine, tg = service
    ws = gw.workspace_manager.resolve_workspace(-47, 1, "supergroup")
    gate = engine.release_gates[ws.workspace_key] = asyncio.Event()
    entered = engine.entered_events[ws.workspace_key] = asyncio.Event()
    result = await gw.scheduler.submit_task(ws, user_id=1001, text="private topic result")
    await asyncio.wait_for(entered.wait(), 10)
    assert (await gw.scheduler.request_compact(ws.workspace_key)).deferred
    gw.workspace_manager.unbind_group(-47)
    sent = (len(tg.sent), len(tg.edits), len(tg.keyboards))
    gate.set()
    await _idle(gw)
    assert sent == (len(tg.sent), len(tg.edits), len(tg.keyboards))
    assert not engine.compacted_sessions
    assert gw.storage.tasks.task(result.task_id, -47)["status"] == "DONE"
    assert not gw.storage.tasks.pending_replies() and await drain_replies(gw.scheduler) == 0


async def test_endpoint_rotation_blocks_cross_provider_dispatch_and_retry(service) -> None:
    gw, engine, _ = service
    left, right = [gw.workspace_manager.resolve_workspace(-47, n, "supergroup") for n in (1, 2)]
    gate = engine.release_gates[left.workspace_key] = asyncio.Event()
    entered = engine.entered_events[left.workspace_key] = asyncio.Event()
    await gw.scheduler.submit_task(left, user_id=1001, text="old destination")
    await asyncio.wait_for(entered.wait(), 10)
    await gw.router_ctx.save_endpoint("codex", "https://first.invalid/v1", "synthetic-first-binding")
    blocked = await gw.scheduler.submit_task(right, user_id=1001, text="new destination")

    async def done() -> None:
        while gw.storage.tasks.task(blocked.task_id, -47)["status"] in {"RUNNING", "QUEUED"}:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(done(), 10)
    assert len(engine.run_requests) == 1
    assert engine.run_requests[0].metadata["endpoint"]["auth"] == "login"
    assert gw.storage.tasks.task(blocked.task_id, -47)["status"] == "ERROR"
    gate.set()
    await _idle(gw)
    assert not gw.scheduler._endpoint_users["codex"]
    await gw.router_ctx.save_endpoint("codex", "https://second.invalid/v1", "synthetic-second-binding")
    with locale_scope("en"), pytest.raises(ValueError, match="endpoint has changed"):
        await gw.scheduler.retry_task(right, blocked.task_id, user_id=1001)
    await gw.scheduler.submit_task(right, user_id=1001, text="reviewed destination")
    await _idle(gw)
    assert [r.prompt for r in engine.run_requests] == ["old destination", "reviewed destination"]
    assert engine.run_requests[-1].metadata["endpoint"]["base_url"] == "https://second.invalid/v1"


async def test_topic_and_file_boundaries_apply_to_real_stdio_child(service, tmp_path: Path) -> None:
    gw, engine, _ = service
    left, right = [gw.workspace_manager.resolve_workspace(-47, n, "supergroup") for n in (1, 2)]
    here, sibling = Path(left.cwd), Path(right.cwd)
    report, hidden = here / "测试-summary.txt", sibling / "other.txt"
    report.write_text("three checks passed\n", encoding="utf-8")
    hidden.write_text("unrelated data\n", encoding="utf-8")
    with pytest.raises(ValueError):
        gw.workspace_manager.change_directory(left.workspace_key, right.cwd)
    with pytest.raises(ValueError):
        await gw.delivery.register_manual_file(hidden, -47, workspace_key=left.workspace_key, topic_id=1)
    with pytest.raises(ValueError):
        await gw.delivery.register_manual_file(report, -47, workspace_key=left.workspace_key, topic_id=2)
    # Python's normal working directory import would shadow the installed package.
    (here / "codex_tg.py").write_text('raise RuntimeError("imported local module")\n', encoding="utf-8")
    gate = engine.release_gates[left.workspace_key] = asyncio.Event()
    entered = engine.entered_events[left.workspace_key] = asyncio.Event()
    task = await gw.scheduler.submit_task(left, user_id=1001, text="return report")
    await asyncio.wait_for(entered.wait(), 10)
    desc = gw.delivery.delivery_config("codex")
    requests = [
        {"id": 1, "method": "initialize"},
        {
            "id": 2,
            "method": "tools/call",
            "params": {"name": "telegram_send_file", "arguments": {"paths": [str(report), str(hidden)]}},
        },
    ]
    env = {
        **clean_environment(),
        **desc["env"],
        "CODEX_TG_ENV_FILE": str(tmp_path / "synthetic.env"),
        "CODEX_TG_DELIVERY_TASK_ID": str(task.task_id),
    }
    proc = await asyncio.to_thread(
        subprocess.run,
        [desc["command"], *desc["args"]],
        cwd=here,
        env=env,
        timeout=30,
        check=True,
        input="".join(json.dumps({**message, "jsonrpc": "2.0"}) + "\n" for message in requests).encode(),
        capture_output=True,
    )
    result = [json.loads(row)["result"] for row in proc.stdout.splitlines()]
    assert result[0]["serverInfo"]["name"] == "codex-tg-files"
    assert not result[1]["isError"]
    files = json.loads(result[1]["content"][0]["text"])["files"]
    assert [file["status"] for file in files] == ["READY", "REJECTED"]
    artifact = gw.storage.artifacts.get_artifact(files[0]["id"], -47)
    assert artifact["name"] == report.name
    assert artifact["topic_id"] == 1 and artifact["workspace_key"] == left.workspace_key
    gate.set()
    await _idle(gw)
    assert not gw.delivery.delivery_context.exists()


async def test_file_borders_rechecked_for_queued_work(service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, engine, _ = service
    ws = gw.workspace_manager.resolve_workspace(-47, 1, "supergroup")
    folder = Path(ws.cwd) / "sample"
    folder.mkdir()
    ws = gw.workspace_manager.change_directory(ws.workspace_key, str(folder))
    with monkeypatch.context() as patch:
        patch.setattr(gw.scheduler, "ensure_worker", lambda _: None)
        task = await gw.scheduler.submit_task(ws, user_id=1001, text="wait")
    folder.rmdir()
    if os.name == "posix":
        folder.symlink_to(tmp_path, target_is_directory=True)
    else:
        # Windows hosts may not have permission to create symbolic links.
        folder.write_text("no longer a directory", encoding="utf-8")
    await gw.scheduler.start_pending_workers()
    await _idle(gw)
    assert not engine.run_requests and gw.storage.tasks.task(task.task_id, -47)["status"] == "ERROR"


async def test_managed_backup_keeps_environment_and_rejects_cross_topic_directories(service, tmp_path: Path) -> None:
    gw, _, _ = service
    left, right = [gw.workspace_manager.resolve_workspace(-47, n, "supergroup") for n in (1, 2)]
    env = tmp_path / "codex-tg.env"
    env.write_text("CODEX_TG_EXECUTION_MODE=workspace\n", encoding="utf-8")
    gw.storage.db.set_meta("locale:" + left.workspace_key, "zh-CN")
    gw.storage.db.set_meta("timezone:" + left.workspace_key, "UTC-02:00")
    saved = gw.backups.create()
    assert "environment" not in gw.backups.read(saved.name)["files"]
    assert not (tmp_path / "data" / "gateway.db").exists()
    gw.storage.db.set_meta("locale:" + left.workspace_key, "en")
    gw.storage.db.set_meta("timezone:" + left.workspace_key, "UTC")
    gw.backups.restore(saved.name, 2002, 1001)
    assert gw.storage.db.get_meta("locale:" + left.workspace_key) == "zh-CN"
    assert gw.storage.db.get_meta("timezone:" + left.workspace_key) == "UTC-02:00"
    assert env.read_text(encoding="utf-8") == "CODEX_TG_EXECUTION_MODE=workspace\n"
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE workspaces SET cwd=? WHERE workspace_key=?", (right.cwd, left.workspace_key))
    invalid = gw.backups.create()
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE workspaces SET cwd=? WHERE workspace_key=?", (left.cwd, left.workspace_key))
    with locale_scope("en"), pytest.raises(ValueError, match="outside the permitted workspace"):
        gw.backups.restore(invalid.name, 2002, 1001)
    assert gw.workspace_manager.get_workspace(left.workspace_key).cwd == left.cwd
    with pytest.raises(ValueError):
        gw.backups.restore(saved.name, 2002, 123)


async def test_real_writer_lock_releases_without_blocking_event_loop_or_losing_locale(service) -> None:
    gw, _, _ = service
    db = gw.storage.db
    with sqlite3.connect(gw.config.database_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with locale_scope("en"):
            write = asyncio.create_task(db.aset_meta("test:write", "ok"))
            await asyncio.sleep(0.06)
            assert not write.done()
            writer.rollback()
            await asyncio.wait_for(write, timeout=10)
            assert db.get_meta("test:write") == "ok"
            assert await db.run(current_locale) == "en"
            assert FILE_STATES["FAILED"] == "Delivery failed" and TASK_STATES["DONE"] == "Completed"
    with locale_scope("zh-CN"):
        assert await db.run(current_locale) == "zh-CN"
        assert "失败" in FILE_STATES["FAILED"] and "完成" in TASK_STATES["DONE"]


async def test_local_compaction_history_renders_legacy_rows_in_selected_zone(service) -> None:
    gw, _, _ = service
    key = "dm:2002"
    gw.storage.db.set_meta("compact_history:codex:" + key, json.dumps([{"source": "手动请求", "at": 0}]))
    await record_compaction(gw.storage, key, "codex", CompactEvent("sample", CompactOutcome.COMPACTED, timestamp=0))
    gw.storage.db.set_meta("locale:" + key, "en")
    gw.storage.db.set_meta("timezone:" + key, "UTC+06:30")
    with workspace_scope(gw.storage, key):
        assert await recent_compactions(gw.storage, key, "codex") == [
            "01-01 06:30 UTC+06:30 · Engine notification",
            "01-01 06:30 UTC+06:30 · Manual request",
        ]
    with locale_scope("zh-CN", "Asia/Shanghai"):
        assert "08:00 Asia/Shanghai · 引擎通知" in (await recent_compactions(gw.storage, key, "codex"))[0]


async def test_migrated_locations_remain_blocked_and_cannot_overwrite_a_new_binding(service, tmp_path: Path) -> None:
    gw, engine, tg = service
    manager = gw.workspace_manager
    old = tmp_path / "legacy"
    old.mkdir()
    root = tmp_path / "work"
    topic = manager.resolve_workspace(-47, 21, "supergroup")
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE workspaces SET cwd=?,session_id='legacy-session'", (str(old),))
    gw.storage.sessions.set_dm_cwd_session(2002, "codex", str(old), "legacy-session")
    saved = gw.backups.create()
    gw.backups.restore(saved.name, 2002, 1001)
    assert gw.backups.preserved_locations == 2
    await gw.handle_message(
        make_message("report", language_code="en", chat_id=-47, chat_type="supergroup", topic_id=21)
    )
    assert "/cd" in tg.sent[-1]["text"] and topic.cwd in tg.sent[-1]["text"] and not engine.run_requests
    manager.change_directory("dm:2002", str(root))
    manager.change_directory(topic.workspace_key, topic.cwd)
    gw.backups.restore(saved.name, 2002, 1001)
    for key, path in [("dm:2002", str(root)), (topic.workspace_key, topic.cwd)]:
        active = manager.get_workspace(key)
        assert active.cwd == path and active.session_id is None
    assert gw.storage.sessions.get_dm_cwd_session(2002, "codex", str(old)).session_id == "legacy-session"
    with pytest.raises(ValueError):
        manager.change_directory("dm:2002", str(old))


async def test_legacy_restore_preserves_new_per_directory_sessions(service, tmp_path: Path) -> None:
    gw, _, _ = service
    manager = gw.workspace_manager
    old = tmp_path / "pre-migration"
    old.mkdir()
    root = tmp_path / "work"
    project = root / "new"
    project.mkdir()
    with gw.storage.db.transaction() as conn:
        conn.execute("UPDATE workspaces SET cwd=?,session_id='legacy-session'", (str(old),))
    saved = gw.backups.create()
    manager.persist_session_id(manager.change_directory("dm:2002", str(project)), "new-project")
    manager.persist_session_id(manager.change_directory("dm:2002", str(root)), "new-root")
    gw.backups.restore(saved.name, 2002, 1001)
    assert gw.backups.preserved_locations == 1
    assert manager.get_workspace("dm:2002").session_id == "new-root"
    assert manager.change_directory("dm:2002", str(project)).session_id == "new-project"
    assert manager.change_directory("dm:2002", str(root)).session_id == "new-root"
    with pytest.raises(ValueError):
        manager.change_directory("dm:2002", str(old))


async def test_duplicate_updates_have_one_atomic_dispatch_and_no_steer_replay(
    service, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _, _ = service
    inbox = gw.inbox
    message = make_message("ordinary")
    update = {"message": message, "update_id": 9}
    for field in ("reply_to_message", "document", "photo", "video", "audio", "media_group_id"):
        assert not inbox._is_replayable({**update, "message": {**message, field: "present"}})
    assert await inbox.areceive([update, update]) == 1
    assert await inbox.areceive([update]) == 0
    record = inbox.store.next_received()
    assert record is not None
    called = 0

    async def same_record():
        return record

    async def handle(*args):
        nonlocal called
        called += 1
        await asyncio.sleep(0.03)

    monkeypatch.setattr(inbox.store, "anext_received", same_record)
    monkeypatch.setattr(gw, "handle_message", handle)
    assert all(await asyncio.gather(inbox.adispatch_one(), inbox.adispatch_one()))
    assert called == 1 and inbox.store.get_update(9).state == "DONE"
    assert not inbox.store.mark_processing(9, replayable=True)


async def test_idle_inbox_wakes_for_update_committed_during_empty_read(
    service, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _, _ = service
    inbox = gw.inbox
    read, committed, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0
    original = inbox.store.anext_received

    async def next_record():
        nonlocal calls
        calls += 1
        row = await original()
        if calls == 1:
            read.set()
            await committed.wait()
        return row

    async def handle(*args):
        delivered.set()

    monkeypatch.setattr(inbox.store, "anext_received", next_record)
    monkeypatch.setattr(gw, "handle_message", handle)
    worker = asyncio.create_task(inbox.dispatch())
    try:
        await asyncio.wait_for(read.wait(), 5)
        await inbox.areceive([{"message": make_message("wake"), "update_id": 12}])
        committed.set()
        await asyncio.wait_for(delivered.wait(), 3)
        await asyncio.sleep(0.6)
        assert calls == 3  # Stale read, one claim, one empty read. No idle polling.
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_unexpected_background_exit_cannot_hide_behind_healthy_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, _ = _gateway(tmp_path)

    async def stop_dispatch():
        raise OSError("private internal detail")

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(gw.inbox, "poll", idle)
    monkeypatch.setattr(gw.inbox, "dispatch", stop_dispatch)
    with pytest.raises(RuntimeError, match="inbox-dispatch") as exc:
        await asyncio.wait_for(gw.run(), timeout=12)
    assert engine.closed and gw.stop_event.is_set() and "private internal detail" not in str(exc.value)


@pytest.mark.parametrize("ending", ["A", "-", "_"])
async def test_bot_api_paths_and_inline_keys_are_never_delivered(service, ending: str) -> None:
    gw, engine, tg = service
    token = "123456789:" + "x" * 32 + ending
    msg = f"check https://example.invalid/bot{token}/getMe"
    assert is_probable_secret(msg)
    assert token not in safe_error(msg, "")
    assert token not in Sanitizer(include_env_secrets=False).sanitize(msg)
    assert token not in sanitize_detail(msg, env={})
    await gw.handle_message(make_message(msg, language_code="en"))
    assert not engine.run_requests and gw.storage.tasks.last_task() is None
    assert not any(token in reply["text"] for reply in tg.sent)
    path = gw.config.workspace_root / "report.txt"
    path.write_text(msg, encoding="utf-8")
    with pytest.raises(ValueError):
        await gw.delivery.register_manual_file(path, 2002, workspace_key="dm:2002")


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid:0",
        "https://host:99999",
        "https://@host/",
        "https://example.invalid%20word",
        "https://example.invalid/with space",
        "https://example.invalid/path?",
        "https://example.invalid/#",
    ],
)
def test_telegram_base_rejects_ambiguous_addresses(url: str) -> None:
    with pytest.raises(ValueError):
        resolve_telegram_api_base(raw=url)
