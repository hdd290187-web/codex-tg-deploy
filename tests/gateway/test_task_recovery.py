"""Task recovery against a real on-disk gateway database and fake network peers."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from _commander_doubles import FakeEngine, FakeTelegram, make_test_config

from codex_tg.app import Gateway
from codex_tg.context_history import recent_compactions
from codex_tg.engine.protocol import (
    CompactEvent,
    CompactOutcome,
    CompactResult,
    GoalSpec,
    TokenUsage,
    TurnResult,
    TurnStatus,
    UsageEvent,
)
from codex_tg.scheduler._recovery import drain_replies


async def _gateway(root: Path) -> tuple[Gateway, FakeEngine, FakeTelegram]:
    tg = FakeTelegram()
    engine = FakeEngine("codex", display_name="Codex")
    gw = Gateway(
        make_test_config(root), engines=[engine, FakeEngine("claude", display_name="Claude Code")],
        telegram=tg, default_cwd=str(root), board_min_edit_interval=0,
    )
    gw.credentials.save("codex", "https://example.invalid/v1", "fake-test-credential")
    await gw.start()
    return gw, engine, tg


async def _wait_idle(gw: Gateway) -> None:
    async def wait() -> None:
        while await gw.storage.tasks.aqueue_count() or gw.scheduler.active_count() or gw.storage.tasks.list_active():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout=5)


@pytest.mark.asyncio
async def test_restart_recovers_budget_without_replaying_claimed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _, _ = await _gateway(tmp_path)
    spec = GoalSpec(objective="finish", max_turns=5, token_budget=8000, max_runtime_seconds=70, auto_compact=False)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        monkeypatch.setattr(gw.scheduler, "ensure_worker", lambda key: None)
        old = await gw.scheduler.submit_task(ws, text="inspect once", user_id=1001)
        assert await gw.storage.tasks.aclaim_next(workspace_key=ws.workspace_key)
        queued = await gw.scheduler.submit_goal(ws, user_id=1001, goal_spec=spec)
    finally:
        await gw.close()

    gw, engine, tg = await _gateway(tmp_path)
    try:
        assert await gw.scheduler.start_pending_workers() == 1
        await _wait_idle(gw)
        assert not engine.run_requests
        assert engine.goal_requests[0].goal == spec
        assert gw.storage.tasks.task(queued.task_id, 2002)["status"] == "DONE"
        assert gw.storage.tasks.task(old.task_id, 2002)["status"] == "INTERRUPTED"
        assert await drain_replies(gw.scheduler) == 1
        assert f"/retry {old.task_id}" in tg.sent[-1]["text"]
        with pytest.raises(ValueError, match="当前工作区"):
            await gw.scheduler.retry_task(ws, old.task_id, user_id=9999)
        with pytest.raises(ValueError, match="已完成"):
            await gw.scheduler.retry_task(ws, queued.task_id, user_id=1001)
        first, duplicate = await asyncio.gather(*(
            gw.scheduler.retry_task(ws, old.task_id, user_id=1001) for _ in range(2)
        ))
        assert first.task_id == duplicate.task_id != old.task_id
        await _wait_idle(gw)
        assert [r.prompt for r in engine.run_requests] == ["inspect once"]
    finally:
        await gw.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_id", ["claude", "codex"])
async def test_restart_honors_old_dollar_budget_or_rejects_it_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine_id: str,
) -> None:
    gw, _, _ = await _gateway(tmp_path)
    spec = GoalSpec(objective="finish", max_turns=5, token_budget=8000, max_budget_usd=2.5, auto_compact=False)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        ws = gw.workspace_manager.switch_engine(ws.workspace_key, engine_id, gw.registry)
        monkeypatch.setattr(gw.scheduler, "ensure_worker", lambda key: None)
        queued = await gw.scheduler.submit_goal(ws, user_id=1001, goal_spec=spec)
    finally:
        await gw.close()
    gw, _, tg = await _gateway(tmp_path)
    try:
        assert await gw.scheduler.start_pending_workers() == 1
        await _wait_idle(gw)
        engine = gw.registry.require(engine_id)
        row = gw.storage.tasks.task(queued.task_id, 2002)
        assert not engine.run_requests
        if engine_id == "claude":
            assert engine.goal_requests[0].goal == spec
            assert row["status"] == "DONE"
        else:
            assert not engine.goal_requests and row["status"] == "ERROR"
            assert "--max-budget-usd" in tg.sent[-1]["text"] and "/retry" not in tg.sent[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_telegram_outage_replays_reply_only_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, tg = await _gateway(tmp_path)

    async def offline(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("simulated offline")

    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        monkeypatch.setattr(tg, "send", offline)
        job = await gw.scheduler.submit_task(ws, text="single turn", user_id=1001)
        await _wait_idle(gw)
        assert len(engine.run_requests) == 1
        assert gw.storage.tasks.task(job.task_id, 2002)["status"] == "DONE"
        assert await drain_replies(gw.scheduler) == 0
        assert gw.storage.tasks.pending_replies()[0]["id"] == job.task_id
    finally:
        await gw.close()

    gw, engine, tg = await _gateway(tmp_path)
    try:
        assert await gw.scheduler.start_pending_workers() == 0
        assert await drain_replies(gw.scheduler) == 1
        assert await drain_replies(gw.scheduler) == 0
        assert not engine.run_requests
        assert "single turn" in tg.sent[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_recovery_skips_live_reply_acknowledged_mid_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, tg = await _gateway(tmp_path)
    live_started = asyncio.Event()
    finish_live = asyncio.Event()
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        old, _, _ = gw.storage.tasks.enqueue(1001, 2002, "t", "old", [], workspace_key=ws.workspace_key)
        assert gw.storage.tasks.claim_next(ws.workspace_key)
        gw.storage.tasks.complete(old, "older result")
        send = tg.send

        async def delayed_send(chat_id: int, text: str, **kwargs: Any) -> list[int]:
            if "older result" in text:
                finish_live.set()
                await _wait_idle(gw)
            elif "live result" in text:
                live_started.set()
                await finish_live.wait()
            return await send(chat_id, text, **kwargs)

        monkeypatch.setattr(tg, "send", delayed_send)
        await gw.scheduler.submit_task(ws, text="live result", user_id=1001)
        await asyncio.wait_for(live_started.wait(), timeout=5)
        assert await drain_replies(gw.scheduler) == 1
        assert len(engine.run_requests) == 1
        assert sum("live result" in item["text"] for item in tg.sent) == 1
        assert not gw.storage.tasks.pending_replies()
    finally:
        finish_live.set()
        await gw.close()


@pytest.mark.asyncio
async def test_corrupt_attachments_do_not_block_following_task(tmp_path: Path) -> None:
    gw, engine, _ = await _gateway(tmp_path)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        bad, _, _ = gw.storage.tasks.enqueue(
            1001, 2002, "t", "incomplete", [], workspace_key=ws.workspace_key, cwd=ws.cwd
        )
        with gw.storage.db.transaction() as conn:
            conn.execute("UPDATE tasks SET attachments_json='[' WHERE id=?", (bad,))
        gw.scheduler._worker_idle_timeout = 0.05
        good = await gw.scheduler.submit_task(ws, text="next", user_id=1001)
        await asyncio.wait_for(gw.scheduler._workers[ws.workspace_key], timeout=5)
        assert gw.storage.tasks.task(bad, 2002)["status"] == "ERROR"
        assert gw.storage.tasks.task(good.task_id, 2002)["status"] == "DONE"
        assert [request.prompt for request in engine.run_requests] == ["next"]
        with pytest.raises(ValueError, match="附件"):
            await gw.scheduler.retry_task(ws, bad, user_id=1001)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_pending_workspaces_not_capped_and_revoked_chat_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, tg = await _gateway(tmp_path)
    try:
        gw.workspace_manager.bind_group(-700, 1001)
        ws = gw.workspace_manager.resolve_workspace(-700, 8, chat_type="supergroup")
        with monkeypatch.context() as ctx:
            keys: list[str] = []
            ctx.setattr(gw.scheduler, "ensure_worker", keys.append)
            job = await gw.scheduler.submit_task(ws, user_id=1001, text="private")
            await gw.storage.tasks.aclaim_next(workspace_key=ws.workspace_key)
            await gw.storage.tasks.acomplete(job.task_id, "private response")
            await gw.scheduler.submit_task(ws, user_id=1001, text="should not start")
            with gw.storage.db.transaction() as conn:
                conn.executemany(
                    "INSERT INTO tasks (user_id, chat_id, workspace_key, text, status, created_at) "
                    "VALUES (1001, 2002, ?, 'stub', 'QUEUED', 1)",
                    [(f"lane:{i}",) for i in range(201)],
                )
            assert await gw.scheduler.start_pending_workers() == 202
        gw.workspace_manager.unbind_group(-700)
        gw.scheduler.ensure_worker(ws.workspace_key)
        await asyncio.wait_for(gw.scheduler._workers[ws.workspace_key], timeout=8)
        assert await drain_replies(gw.scheduler) == 0
        assert not engine.run_requests
        assert all(x["chat_id"] != -700 for x in tg.sent)
        assert not gw.storage.tasks.pending_replies()
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_revoked_group_cannot_receive_live_terminal_reply(tmp_path: Path) -> None:
    gw, engine, tg = await _gateway(tmp_path)
    try:
        gw.workspace_manager.bind_group(-700, 1001)
        ws = gw.workspace_manager.resolve_workspace(-700, 8, chat_type="supergroup")
        started = engine.entered_events[ws.workspace_key] = asyncio.Event()
        release = engine.release_gates[ws.workspace_key] = asyncio.Event()
        job = await gw.scheduler.submit_task(ws, text="private result", user_id=1001)
        await asyncio.wait_for(started.wait(), timeout=5)
        gw.workspace_manager.unbind_group(-700)
        release.set()
        await _wait_idle(gw)
        assert gw.storage.tasks.task(job.task_id, -700)["status"] == "DONE"
        assert not any("private result" in item["text"] for item in tg.sent)
        assert not gw.storage.tasks.pending_replies()
        assert any(ev["kind"] == "REPLY_BLOCKED" for ev in gw.storage.tasks.recent_events())
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_interrupted_turn_offline_keeps_retry_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, tg = await _gateway(tmp_path)

    async def offline(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("simulated offline")

    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        started = engine.entered_events[ws.workspace_key] = asyncio.Event()
        engine.release_gates[ws.workspace_key] = asyncio.Event()
        job = await gw.scheduler.submit_task(ws, text="stop this", user_id=1001)
        await asyncio.wait_for(started.wait(), timeout=5)
        with monkeypatch.context() as ctx:
            ctx.setattr(tg, "send", offline)
            ctx.setattr(tg, "edit_keyboard", offline)
            assert await gw.scheduler.stop_task(job.task_id)
            await _wait_idle(gw)
        assert gw.storage.tasks.task(job.task_id, 2002)["status"] == "INTERRUPTED"
        assert await drain_replies(gw.scheduler) == 1
        assert f"/retry {job.task_id}" in tg.sent[-1]["text"]
        assert len(engine.run_requests) == 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_context_usage_tracks_selected_session_and_engine(tmp_path: Path) -> None:
    gw, engine, _ = await _gateway(tmp_path)
    try:
        manager = gw.workspace_manager
        ws = manager.resolve_workspace(2002)
        key = ws.workspace_key
        await gw.scheduler.submit_task(ws, text="first session", user_id=1001)
        await _wait_idle(gw)
        original = engine.run_requests[0].session.session_id
        usage = engine.usage_by_session.pop(original)
        assert gw.scheduler.latest_usage(key) == usage
        other = tmp_path / "other"
        other.mkdir()
        manager.change_directory(key, str(other))
        assert gw.scheduler.latest_usage(key) is None
        ws = manager.change_directory(key, str(tmp_path))
        assert gw.scheduler.latest_usage(key) == usage
        ws = manager.persist_session_id(ws, "fresh")
        assert gw.scheduler.latest_usage(key) is None
        engine.usage_by_session["fresh"] = TokenUsage(input_tokens=123)
        assert gw.scheduler.latest_usage(key) == engine.usage_by_session["fresh"]
        ws = manager.switch_engine(key, "claude")
        manager.persist_session_id(ws, "claude-new")
        engine.usage_by_session["claude-new"] = TokenUsage(input_tokens=456)
        assert gw.scheduler.latest_usage(key, "codex") is None
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_manual_compaction_invalidates_only_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, _ = await _gateway(tmp_path)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        key = ws.workspace_key
        await gw.scheduler.submit_task(ws, text="before compaction", user_id=1001)
        await _wait_idle(gw)
        previous = gw.scheduler.latest_usage(key)
        assert previous is not None
        fresh = TokenUsage(input_tokens=100)
        results = iter((
            (CompactOutcome.FAILED, None),
            (CompactOutcome.COMPACTED, None),
            (CompactOutcome.COMPACTED, fresh),
        ))

        async def compact(session_id: str, *, cwd: str) -> CompactResult:
            outcome, usage = next(results)
            return CompactResult(outcome, "compact", session_id, usage=usage)

        monkeypatch.setattr(engine, "compact", compact)
        await gw.scheduler.request_compact(key)
        assert gw.scheduler.latest_usage(key) == previous
        await gw.scheduler.request_compact(key)
        assert gw.scheduler.latest_usage(key) is None
        await gw.scheduler.request_compact(key)
        assert gw.scheduler.latest_usage(key) == fresh
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_automatic_compaction_invalidates_usage_until_next_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, engine, _ = await _gateway(tmp_path)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        previous = TokenUsage(input_tokens=12000)
        fresh = TokenUsage(input_tokens=100)

        async def run(request: Any, *, on_event: Any) -> TurnResult:
            sid = request.session.session_id
            if request.prompt == "first":
                engine.usage_by_session[sid] = previous
                await on_event(UsageEvent(sid, previous))
                await on_event(CompactEvent(sid, CompactOutcome.COMPACTED))
                await on_event(UsageEvent(sid, previous, is_cumulative=True))
            else:
                await on_event(CompactEvent(sid, CompactOutcome.COMPACTED, usage=fresh))
            return TurnResult("codex", sid, "turn", TurnStatus.COMPLETED, "ok")

        monkeypatch.setattr(engine, "run_turn", run)
        for prompt, expected in (("first", None), ("second", fresh)):
            job = await gw.scheduler.submit_task(ws, text=prompt, user_id=1001)
            await _wait_idle(gw)
            assert gw.storage.tasks.task(job.task_id, 2002)["status"] == "DONE"
            assert gw.scheduler.latest_usage(ws.workspace_key) == expected
            current = gw.workspace_manager.resolve_workspace(2002)
            assert gw.router_ctx.workspace_usage_for_engine(current, "codex") == expected
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_claude_context_is_not_cumulative_billing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _, _ = await _gateway(tmp_path)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002)
        ws = gw.workspace_manager.switch_engine(ws.workspace_key, "claude")
        live = TokenUsage(input_tokens=2000, context_window=100000)
        billed = TokenUsage(input_tokens=99000, context_window=100000)

        async def run(request: Any, *, on_event: Any) -> TurnResult:
            sid = request.session.session_id
            if request.prompt == "first":
                await on_event(UsageEvent(sid, live))
                await on_event(CompactEvent(sid, CompactOutcome.COMPACTED, usage=live))
            await on_event(UsageEvent(sid, billed, is_cumulative=True))
            return TurnResult(
                "claude", sid, "turn", TurnStatus.COMPLETED, "ok", usage=billed,
                context_usage=live if request.prompt == "first" else None,
            )

        monkeypatch.setattr(gw.registry.require("claude"), "run_turn", run)
        for prompt in ("first", "second"):
            item = await gw.scheduler.submit_task(ws, user_id=1001, text=prompt)
            await _wait_idle(gw)
            assert gw.storage.tasks.task(item.task_id, 2002)["status"] == "DONE"
            assert gw.scheduler.latest_usage(ws.workspace_key, "claude") == live
        entries = await recent_compactions(gw.storage, ws.workspace_key, "claude")
        assert len(entries) == 1 and "2,000" in entries[0]
    finally:
        await gw.close()
