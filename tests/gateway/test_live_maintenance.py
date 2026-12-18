"""Regressions for simultaneous maintenance, live tasks, configuration restore and template sync."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import tomlkit
from test_runtime_boundaries import _gateway, _idle

from codex_tg.activity import acquire_activity
from codex_tg.backups import Backups
from codex_tg.config_defaults import render_default_template
from codex_tg.config_sync import ConfigSync
from codex_tg.storage import UnifiedStorage


async def test_claim_holds_shared_lock_through_run_and_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gw, engine, _ = _gateway(tmp_path)
    await gw.start()
    ws = gw.workspace_manager.resolve_workspace(2002)
    release = engine.release_gates[ws.workspace_key] = asyncio.Event()
    entered = engine.entered_events[ws.workspace_key] = asyncio.Event()
    claim = gw.storage.tasks.aclaim_next
    observations = []

    async def observe_claim(**kwargs: Any):
        lock = acquire_activity(gw.data_dir, exclusive=True)
        observations.append(lock is None)
        if lock is not None:
            lock.close()
        return await claim(**kwargs)

    monkeypatch.setattr(gw.storage.tasks, "aclaim_next", observe_claim)
    try:
        await gw.scheduler.submit_task(ws, user_id=1001, text="read the project")
        await asyncio.wait_for(entered.wait(), 15)
        assert observations == [True]
        assert acquire_activity(gw.data_dir, exclusive=True) is None
        shared = acquire_activity(gw.data_dir)
        assert shared is not None
        shared.close()
        release.set()
        await _idle(gw)
        for _ in range(100):
            lock = acquire_activity(gw.data_dir, exclusive=True)
            if lock is not None:
                lock.close()
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("An idle worker retained its task lock")
    finally:
        release.set()
        await gw.close()


async def test_maintenance_does_not_claim_or_lose_queued_tasks(tmp_path: Path) -> None:
    gw, engine, _ = _gateway(tmp_path)
    await gw.start()
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        lock = acquire_activity(gw.data_dir, exclusive=True)
        assert lock is not None
        with lock:
            queued = await gw.scheduler.submit_task(ws, user_id=1001, text="after maintenance")
            await asyncio.sleep(0.15)
            assert gw.storage.tasks.task(queued.task_id, 2002)["status"] == "QUEUED"
            assert not engine.run_requests
        await _idle(gw)
        assert len(engine.run_requests) == 1 and gw.storage.tasks.task(queued.task_id, 2002)["status"] == "DONE"
    finally:
        await gw.close()


async def test_restore_reinstates_merge_bases_and_exact_workspace_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "templates"
    home = tmp_path / "home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    backups = Backups(data, codex_home=home, managed_environment=True)
    with UnifiedStorage(data / "gateway.db") as store:
        store.sessions.ensure_chat(111, 111)
        store.db.set_meta("locale:dm:111", "en")
        store.db.set_meta("telegram_offset", "701")
    sync = ConfigSync(data, "", data / "unused.pub")

    def payload(n: int, effort: str, language: str) -> dict[str, Any]:
        codex = tomlkit.loads(render_default_template("codex"))
        codex["model_reasoning_effort"] = effort
        claude = json.loads(render_default_template("claude"))
        claude["language"] = language
        return {"version": n, "codex": {"content": tomlkit.dumps(codex), "version": n},
                "claude": {"content": json.dumps(claude), "version": n}}

    one, two = payload(1, "medium", "english"), payload(2, "high", "chinese")
    assert not (await sync._apply(one, None, None, {}))["conflicts"]
    original = backups.create()
    with UnifiedStorage(data / "gateway.db") as store:
        store.db.set_meta("timezone:dm:111", "UTC+04:30")
        store.db.set_meta("locale:dm:111", "zh-CN")
        store.db.set_meta("endpoint_state:claude", "READY")
        store.db.set_meta("telegram_offset", "702")
    assert not (await sync._apply(two, None, None, {}))["conflicts"]
    backups.restore(original.name, 111, 111)
    with UnifiedStorage(data / "gateway.db") as store:
        assert store.db.get_meta("telegram_offset") == "702"
        assert store.db.get_meta("locale:dm:111") == "en"
        assert store.db.get_meta("timezone:dm:111") == ""
        assert store.db.get_meta("endpoint_state:claude") == ""
    for engine, path in [("codex", "codex.toml"), ("claude", "claude.json")]:
        assert sync.status(engine)["template_version"] == "1"
        assert (data / "config-template-state" / path).read_text("utf-8") == one[engine]["content"]
    assert not (await sync._apply(two, None, None, {}))["conflicts"]
    assert tomlkit.loads((home / "config.toml").read_text("utf-8"))["model_reasoning_effort"] == "high"
    assert json.loads((data / "claude/settings.json").read_bytes())["language"] == "chinese"


def test_activity_lock_refuses_multiple_links(tmp_path: Path) -> None:
    existing = tmp_path / "preserved"
    existing.write_bytes(b"keep")
    (tmp_path / "activity.lock").hardlink_to(existing)
    for exclusive in (False, True):
        with pytest.raises(RuntimeError, match="UNSAFE_STATE_LOCK"):
            acquire_activity(tmp_path, exclusive=exclusive)
    assert existing.read_bytes() == b"keep"


@pytest.mark.parametrize(("table", "field", "pending", "done"), [
    ("tasks", "status", "QUEUED", "DONE"),
    ("tasks", "status", "RECEIVING", "FAILED"),
    ("tasks", "status", "STOPPING", "STOPPED"),
    ("tasks", "status", "RUNNING", "DONE"),
    ("inbound_updates", "state", "RECEIVED", "DONE"),
    ("inbound_updates", "state", "PROCESSING", "DONE"),
    ("upload_batches", "state", "OPEN", "SUBMITTED"),
    ("upload_batches", "state", "SUBMITTING", "CANCELLED"),
    ("goals", "status", "active", "complete"),
    ("artifacts", "status", "SENDING", "SENT"),
])
def test_grant_check_reads_pending_state_without_updating_the_database(
    tmp_path: Path, table: str, field: str, pending: str, done: str,
) -> None:
    import sqlite3
    from contextlib import closing

    from codex_tg.updater import mode_guard

    database = tmp_path / "gateway.db"
    with closing(sqlite3.connect(database)) as conn:
        for name in ("tasks", "inbound_updates", "upload_batches", "goals", "artifacts"):
            conn.execute(f"CREATE TABLE {name}(state TEXT, status TEXT)")
        conn.execute(f"INSERT INTO {table}({field}) VALUES(?)", (pending,))
        conn.commit()
        before = database.read_bytes()
        assert mode_guard.pending(database)
        assert database.read_bytes() == before
        conn.execute(f"UPDATE {table} SET {field}=?", (done,))
        conn.commit()
        assert not mode_guard.pending(database)


def test_grant_check_refuses_invalid_storage_and_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_tg.updater import mode_guard

    database = tmp_path / "gateway.db"
    monkeypatch.setattr(mode_guard.os, "geteuid", lambda: 1001, raising=False)
    assert mode_guard.main([]) == 2 and mode_guard.main([str(database)]) == 2
    assert not database.exists()
    database.write_bytes(b"invalid")
    assert mode_guard.main([str(database)]) == 2
    (tmp_path / "extra-link").hardlink_to(database)
    assert mode_guard.main([str(database)]) == 2
    monkeypatch.setattr(mode_guard, "pending", lambda _: True)
    assert mode_guard.main([str(database)]) == mode_guard.BUSY_EXIT != 1
    monkeypatch.setattr(mode_guard, "pending", lambda _: False)
    assert mode_guard.main([str(database)]) == 0
    monkeypatch.setattr(mode_guard.os, "geteuid", lambda: 0)
    assert mode_guard.main([str(database)]) == 2


@pytest.mark.parametrize(("setting", "expected"), [("1\n", True), ("0\n", False), ("-1", False), ("", False), (None, False)])
def test_restricted_user_namespace_notice_only_when_reported_by_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None, expected: bool,
) -> None:
    from types import SimpleNamespace

    from codex_tg.updater import host

    policy = tmp_path / "kernel-flag"
    if setting is not None:
        policy.write_text(setting, encoding="ascii")
    monkeypatch.setattr(host, "Path", lambda _: policy)
    monkeypatch.setattr(host, "sys", SimpleNamespace(platform="linux"))
    assert host.restricted_user_namespaces() is expected
    monkeypatch.setattr(host, "sys", SimpleNamespace(platform="win32"))
    assert not host.restricted_user_namespaces()
