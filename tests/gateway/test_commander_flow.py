"""End-to-end Telegram Commander flow tests driving real Gateway, Scheduler, WorkspaceManager, ProgressBoard, Inbox, and Batches."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from _commander_doubles import (
    FakeEngine,
    FakeModelCatalog,
    FakeTelegram,
    make_callback,
    make_message,
    make_test_config,
)

from codex_tg.app import Gateway
from codex_tg.engine import SteerOutcome
from codex_tg.storage import make_dm_workspace_key, make_topic_workspace_key


async def _wait_until(predicate: Any, *, timeout: float = 4.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.02)


async def _build_gateway(
    tmp_path: Path,
    *,
    codex_kwargs: dict[str, Any] | None = None,
    claude_kwargs: dict[str, Any] | None = None,
    default_cwd: str | None = None,
) -> tuple[Gateway, FakeEngine, FakeEngine, FakeTelegram]:
    cfg = make_test_config(tmp_path)
    tg = FakeTelegram()
    codex = FakeEngine("codex", display_name="Codex", **(codex_kwargs or {}))
    claude = FakeEngine("claude", display_name="Claude Code", **(claude_kwargs or {}))
    gw = Gateway(
        cfg,
        engines=[codex, claude],
        telegram=tg,
        model_catalog=FakeModelCatalog(),
        default_cwd=default_cwd or str(tmp_path),
        board_min_edit_interval=0.0,
    )
    codex.goal_store = gw.storage.goals
    claude.goal_store = gw.storage.goals
    gw.credentials.save("codex", "https://codex.relay.invalid/v1", "sk-codex-" + "1234567890abcdef")
    gw.credentials.save("claude", "https://claude.relay.invalid/v1", "sk-ant-" + "abcdef1234567890")
    await gw.start()
    return gw, codex, claude, tg


@pytest.mark.asyncio
async def test_dm_cd_project_isolation_and_context_restore(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        await gw.handle_message(make_message(f"/cd {proj_a}", message_id=1))
        await gw.handle_message(make_message("初始化项目 A", message_id=2))
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        sess_a = codex.run_requests[0].session.session_id
        assert Path(codex.run_requests[0].session.cwd) == proj_a.resolve()

        await gw.handle_message(make_message(f"/cd {proj_b}", message_id=3))
        await gw.handle_message(make_message("初始化项目 B", message_id=4))
        await _wait_until(lambda: len(codex.run_requests) == 2 and gw.scheduler.active_count() == 0)
        sess_b = codex.run_requests[1].session.session_id
        assert sess_b != sess_a
        assert Path(codex.run_requests[1].session.cwd) == proj_b.resolve()

        await gw.handle_message(make_message(f"/cd {proj_a}", message_id=5))
        assert "已恢复该目录历史会话" in tg.sent[-1]["text"]
        await gw.handle_message(make_message("继续项目 A", message_id=6))
        await _wait_until(lambda: len(codex.run_requests) == 3 and gw.scheduler.active_count() == 0)
        assert codex.run_requests[2].session.session_id == sess_a
        assert any(sid == sess_a and Path(cwd) == proj_a.resolve() for sid, cwd in codex.resumed_sessions)

        await gw.handle_message(make_message("/cd", message_id=7))
        assert str(proj_a.resolve()) in tg.sent[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_multi_topic_true_parallel_execution_and_nonblocking_commands(tmp_path: Path) -> None:
    proj_a = tmp_path / "topic_a"
    proj_b = tmp_path / "topic_b"
    proj_a.mkdir()
    proj_b.mkdir()
    group_chat = -100777888

    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        # Admin binds private supergroup.
        await gw.handle_message(
            make_message(
                "/bindgroup",
                chat_id=group_chat,
                chat_type="supergroup",
                chat_title="Ops Forum",
                topic_id=101,
                message_id=10,
            )
        )
        assert gw.workspace_manager.is_group_authorized(group_chat)

        ws_a = make_topic_workspace_key(group_chat, 101)
        ws_b = make_topic_workspace_key(group_chat, 202)
        await gw.handle_message(
            make_message(f"/cd {proj_a}", chat_id=group_chat, chat_type="supergroup", topic_id=101, message_id=11)
        )
        await gw.handle_message(
            make_message(f"/cd {proj_b}", chat_id=group_chat, chat_type="supergroup", topic_id=202, message_id=12)
        )

        # Gate both topic workspaces so they overlap in flight simultaneously.
        codex.entered_events[ws_a] = asyncio.Event()
        codex.entered_events[ws_b] = asyncio.Event()
        codex.release_gates[ws_a] = asyncio.Event()
        codex.release_gates[ws_b] = asyncio.Event()

        await gw.handle_message(
            make_message("Topic A 长任务", chat_id=group_chat, chat_type="supergroup", topic_id=101, message_id=13)
        )
        await asyncio.wait_for(codex.entered_events[ws_a].wait(), timeout=3.0)

        # While Topic A is actively executing, submit Topic B and verify true parallel overlap.
        await gw.handle_message(
            make_message("Topic B 长任务", chat_id=group_chat, chat_type="supergroup", topic_id=202, message_id=14)
        )
        await asyncio.wait_for(codex.entered_events[ws_b].wait(), timeout=3.0)
        assert codex.max_concurrent_turns >= 2
        assert gw.scheduler.active_count() == 2

        # Commands during active long tasks MUST return immediately without blocking.
        before_sent = len(tg.sent)
        before_kb = len(tg.keyboards)
        for idx, cmd in enumerate(("/status", "/files", "/tasks", "/cd", "/queue", "/settings"), start=20):
            await asyncio.wait_for(
                gw.handle_message(
                    make_message(cmd, chat_id=group_chat, chat_type="supergroup", topic_id=101, message_id=idx)
                ),
                timeout=1.5,
            )
        assert len(tg.sent) > before_sent
        assert len(tg.keyboards) > before_kb
        assert gw.scheduler.active_count() == 2

        # Release both barriers and verify topic thread isolation on final responses.
        codex.release_gates[ws_a].set()
        codex.release_gates[ws_b].set()
        await _wait_until(lambda: gw.scheduler.active_count() == 0)

        topic_a_replies = [m["text"] for m in tg.sent if m["chat_id"] == group_chat and m["message_thread_id"] == 101]
        topic_b_replies = [m["text"] for m in tg.sent if m["chat_id"] == group_chat and m["message_thread_id"] == 202]
        assert any("Topic A 长任务" in t for t in topic_a_replies)
        assert any("Topic B 长任务" in t for t in topic_b_replies)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_strict_auth_rejects_unauthorized_groups_and_non_admin_users(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        # Bind one authorized group first.
        auth_group = -100555
        await gw.handle_message(
            make_message("/bindgroup", chat_id=auth_group, chat_type="supergroup", chat_title="Private", message_id=1)
        )
        sent_before = len(tg.sent)
        kb_before = len(tg.keyboards)
        ans_before = len(tg.answers)

        # 1) Unauthorized group from admin user.
        await gw.handle_message(make_message("hello", chat_id=-100999, chat_type="supergroup", message_id=2))
        # 2) Non-admin in DM.
        await gw.handle_message(make_message("/status", user_id=9999, chat_id=2002, chat_type="private", message_id=3))
        # 3) Non-admin inside authorized group.
        await gw.handle_message(
            make_message("steal secrets", user_id=9999, chat_id=auth_group, chat_type="supergroup", message_id=4)
        )
        # 4) Non-admin trying /bindgroup bootstrap in unbound group.
        await gw.handle_message(
            make_message("/bindgroup", user_id=9999, chat_id=-100888, chat_type="supergroup", message_id=5)
        )
        assert not gw.workspace_manager.is_group_authorized(-100888)
        # 5) Unauthorized callbacks (non-admin and unbound group).
        await gw.handle_callback(make_callback("cfg:home", user_id=9999, chat_id=2002, chat_type="private"))
        await gw.handle_callback(make_callback("cfg:home", user_id=1001, chat_id=-100999, chat_type="supergroup"))
        await gw.handle_callback(make_callback("cfg:home", user_id=9999, chat_id=auth_group, chat_type="supergroup"))

        assert len(tg.sent) == sent_before
        assert len(tg.keyboards) == kb_before
        assert len(tg.answers) == ans_before
        assert len(codex.run_requests) == 0
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_inflight_ordinary_message_queues_without_interrupting_active_task(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)
        codex.entered_events[dm_ws] = asyncio.Event()
        codex.release_gates[dm_ws] = asyncio.Event()

        await gw.handle_message(make_message("第一个长任务", message_id=1))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        await gw.handle_message(make_message("第二个排队任务", message_id=2))
        assert codex.interrupted_workspaces == []
        assert "已加入队列" in tg.sent[-1]["text"]

        await gw.handle_message(make_message("/queue", message_id=3))
        assert "第二个排队任务" in tg.keyboards[-1]["text"]

        # Release first task and verify second executes sequentially without interrupting first.
        codex.release_gates[dm_ws].set()
        await _wait_until(lambda: len(codex.run_requests) == 2 and gw.scheduler.active_count() == 0)
        assert [r.prompt for r in codex.run_requests] == ["第一个长任务", "第二个排队任务"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_live_steer_command_and_reply_to_progress_card(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)
        codex.entered_events[dm_ws] = asyncio.Event()
        codex.release_gates[dm_ws] = asyncio.Event()

        await gw.handle_message(make_message("实现新功能", message_id=1))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        # 1) /steer command injects live instruction.
        await gw.handle_message(make_message("/steer 优先补全边界单测", message_id=2))
        assert len(codex.steered_requests) == 1
        assert codex.steered_requests[0].instruction == "优先补全边界单测"
        assert "已将纠偏指令实时注入" in tg.sent[-1]["text"]

        # 2) Replying directly to active ProgressBoard card triggers live steer!
        card_mid = gw.scheduler.active_run(dm_ws).board.message_id  # type: ignore[union-attr]
        assert card_mid is not None
        await gw.handle_message(
            make_message("顺便验证脱敏路径", message_id=3, reply_to_message_id=card_mid)
        )
        assert len(codex.steered_requests) == 2
        assert codex.steered_requests[1].instruction == "顺便验证脱敏路径"

        codex.release_gates[dm_ws].set()
        await _wait_until(lambda: gw.scheduler.active_count() == 0)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_steer_unsupported_fallback_queue_and_interrupt_rerun_buttons(tmp_path: Path) -> None:
    gw, _codex, claude, tg = await _build_gateway(
        tmp_path,
        claude_kwargs={
            "steer_outcome": SteerOutcome.UNSUPPORTED,
            "steer_detail": "当前 Claude CLI 回合无法动态注入 stdin 纠偏",
        },
    )
    try:
        dm_ws = make_dm_workspace_key(2002)
        gw.workspace_manager.switch_engine(dm_ws, "claude", registry=gw.registry)

        # Case 1: Click "加入队列" button -> active task continues, steer instruction queues behind.
        claude.entered_events[dm_ws] = asyncio.Event()
        gate1 = asyncio.Event()
        claude.release_gates[dm_ws] = gate1

        await gw.handle_message(make_message("Claude 任务 A", message_id=10))
        await asyncio.wait_for(claude.entered_events[dm_ws].wait(), timeout=3.0)

        await gw.handle_message(make_message("/steer 排队补充方案", message_id=11))
        fallback_kb = tg.keyboards[-1]
        assert "无法动态注入" in fallback_kb["text"]
        btns = [btn for row in fallback_kb["keyboard"] for btn in row]
        queue_btn = next(b for b in btns if b["callback_data"].startswith("steer:queue:"))
        rerun_btn = next(b for b in btns if b["callback_data"].startswith("steer:rerun:"))
        assert queue_btn["text"] == "加入队列"
        assert rerun_btn["text"] == "中断并重跑"

        await gw.handle_callback(
            make_callback(queue_btn["callback_data"], message_id=fallback_kb["message_id"])
        )
        assert claude.interrupted_workspaces == []
        gate1.set()
        await _wait_until(lambda: len(claude.run_requests) == 2 and gw.scheduler.active_count() == 0)
        assert claude.run_requests[1].prompt == "排队补充方案"

        # Case 2: Reply to progress card -> click "中断并重跑" -> interrupts active & runs new task.
        claude.entered_events[dm_ws] = asyncio.Event()
        gate2 = asyncio.Event()
        claude.release_gates[dm_ws] = gate2

        await gw.handle_message(make_message("Claude 任务 B", message_id=20))
        await asyncio.wait_for(claude.entered_events[dm_ws].wait(), timeout=3.0)
        card_mid = gw.scheduler.active_run(dm_ws).board.message_id  # type: ignore[union-attr]
        assert card_mid is not None

        await gw.handle_message(
            make_message("立即中断改做方案 C", message_id=21, reply_to_message_id=card_mid)
        )
        fallback_kb2 = tg.keyboards[-1]
        rerun_btn2 = next(
            b
            for row in fallback_kb2["keyboard"]
            for b in row
            if b["callback_data"].startswith("steer:rerun:")
        )
        # Allow the rerun task to finish immediately once started.
        claude.release_gates.pop(dm_ws, None)
        await gw.handle_callback(
            make_callback(rerun_btn2["callback_data"], message_id=fallback_kb2["message_id"])
        )
        await _wait_until(lambda: len(claude.run_requests) == 4 and gw.scheduler.active_count() == 0)
        assert dm_ws in claude.interrupted_workspaces
        assert claude.run_requests[-1].prompt == "立即中断改做方案 C"
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_goal_progress_card_inplace_refresh_and_stop_graceful_interrupt(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)
        codex.entered_events[dm_ws] = asyncio.Event()
        codex.release_gates[dm_ws] = asyncio.Event()

        await gw.handle_message(
            make_message("/goal 构建完整监控看板 --max-turns 6 --token-budget 120000", message_id=1)
        )
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)
        assert len(codex.goal_requests) == 1
        assert codex.goal_requests[0].goal is not None
        assert codex.goal_requests[0].goal.max_turns == 6
        assert codex.goal_requests[0].goal.token_budget == 120000

        # Progress card should show waiting status and rich plan/subagent/tool details.
        run = gw.scheduler.active_run(dm_ws)
        assert run is not None
        card_mid = run.board.message_id
        assert card_mid is not None
        await _wait_until(
            lambda: any(
                e["message_id"] == card_mid and "步骤清单" in e["text"] and "子代理看板" in e["text"]
                for e in tg.edits
            )
        )
        card_edits = [e["text"] for e in tg.edits if e["message_id"] == card_mid]
        assert any("等待模型响应" in txt for txt in card_edits)
        assert any("步骤清单" in txt and "子代理看板" in txt for txt in card_edits)

        # /goal with no args displays active goal status with pause/clear inline buttons.
        await gw.handle_message(make_message("/goal", message_id=2))
        goal_kb = tg.keyboards[-1]
        assert "构建完整监控看板" in goal_kb["text"]
        cb_data = {b["callback_data"] for row in goal_kb["keyboard"] for b in row}
        assert {"goal:pause", "goal:clear"} <= cb_data

        # /stop gracefully interrupts active goal run.
        await gw.handle_message(make_message("/stop", message_id=3))
        await _wait_until(lambda: gw.scheduler.active_count() == 0)
        assert dm_ws in codex.interrupted_workspaces
        assert any(
            e["message_id"] == card_mid and "已中断" in e["text"]
            for e in tg.edits
        )

        # /goal clear cleans persisted goal cleanly.
        await gw.handle_message(make_message("/goal clear", message_id=4))
        assert "已清除" in tg.sent[-1]["text"]
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_batch_manual_multi_message_run_and_cancel_lifecycle(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        tg.download_payloads["doc-1"] = b"alpha content"
        tg.download_payloads["doc-2"] = b"beta content"

        await gw.handle_message(make_message("/batch", message_id=1))
        assert "手动批量模式已开启" in tg.sent[-1]["text"]

        await gw.handle_message(
            make_message(
                "合并分析这两个文件",
                message_id=2,
                document={"file_id": "doc-1", "file_name": "a.txt", "mime_type": "text/plain"},
            )
        )
        await gw.handle_message(
            make_message(
                "",
                message_id=3,
                document={"file_id": "doc-2", "file_name": "b.txt", "mime_type": "text/plain"},
            )
        )
        await gw.handle_message(make_message("/run", message_id=4))
        await gw.batches.process()
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        assert "合并分析这两个文件" in codex.run_requests[0].prompt
        assert len(codex.run_requests[0].attachments) == 2

        # Second batch cancelled via /cancel must not execute any task.
        await gw.handle_message(make_message("/batch", message_id=5))
        await gw.handle_message(make_message("不该执行的批次内容", message_id=6))
        await gw.handle_message(make_message("/cancel", message_id=7))
        await gw.batches.process()
        assert "批次已取消" in tg.sent[-1]["text"]
        assert len(codex.run_requests) == 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_inbox_durable_idempotent_deduplication(tmp_path: Path) -> None:
    gw, codex, _claude, _tg = await _build_gateway(tmp_path)
    try:
        update_ok = {"update_id": 500, "message": make_message("幂等测试任务", message_id=50)}
        update_unauth = {
            "update_id": 501,
            "message": make_message("非法消息", user_id=8888, chat_id=-100404, chat_type="supergroup", message_id=51),
        }
        inserted1 = await gw.inbox.areceive([update_ok, update_unauth])
        inserted2 = await gw.inbox.areceive([update_ok])
        assert inserted1 == 2
        assert inserted2 == 0

        while await gw.inbox.adispatch_one():
            pass
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        assert len(codex.run_requests) == 1
        assert codex.run_requests[0].prompt == "幂等测试任务"
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_raw_secret_interception_deletion_and_full_pipeline_redaction(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        raw_api_key = "sk-proj-" + "SecretKeyLeaked9876543210"
        await gw.handle_message(make_message(raw_api_key, message_id=77))
        assert (2002, 77) in tg.deleted
        assert len(codex.run_requests) == 0
        assert all(raw_api_key not in m["text"] for m in tg.sent)

        # Engine failure carrying bot token, api key, and sensitive path must be fully redacted.
        codex.next_error = (
            f"Relay rejected {raw_api_key} token={gw.config.telegram_token} "
            "reading /etc/codex-tg.env"
        )
        await gw.handle_message(make_message("触发脱敏错误测试", message_id=78))
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)

        all_outputs = [m["text"] for m in tg.sent] + [e["text"] for e in tg.edits] + [k["text"] for k in tg.keyboards]
        joined = "\n".join(all_outputs)
        assert raw_api_key not in joined
        assert gw.config.telegram_token not in joined
        assert "/etc/codex-tg.env" not in joined
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_resilient_startup_single_engine_failure_does_not_block_other(tmp_path: Path) -> None:
    gw, codex, claude, _tg = await _build_gateway(
        tmp_path, claude_kwargs={"fail_start": True}
    )
    try:
        assert codex.started is True
        assert claude.started is False
        assert codex.delivery_mcp is not None
        assert codex.delivery_mcp["env"]["CODEX_TG_DELIVERY_TOKEN"] == gw.delivery.delivery_token

        # Loopback HealthServer responds cleanly with degraded status and zero secrets.
        port = gw.health.bound_port
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            resp = await client.get(f"http://127.0.0.1:{port}/health")
        assert resp.status_code == 200
        payload = json.loads(resp.text)
        assert payload["gateway"] == "degraded"
        assert payload["engines"]["codex"]["healthy"] is True
        assert payload["engines"]["claude"]["healthy"] is False
        assert gw.config.telegram_token not in resp.text

        # Healthy engine still handles tasks normally.
        await gw.handle_message(make_message("容错启动任务", message_id=90))
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_dm_inflight_cd_and_engine_switch_queue_isolation_and_no_state_clobber(
    tmp_path: Path,
) -> None:
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    gw, codex, claude, _tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)

        # 1) Establish Codex session in proj_a
        await gw.handle_message(make_message(f"/cd {proj_a}", message_id=1))
        await gw.handle_message(make_message("proj_a 初始任务", message_id=2))
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        sess_codex_a = codex.run_requests[0].session.session_id
        assert gw.workspace_manager.get_workspace(dm_ws).session_id == sess_codex_a  # type: ignore[union-attr]

        # 2) Start Task 1 in proj_a (blocked on gate); while running, /cd proj_b -> queue Task 2 -> /cd proj_a back
        codex.entered_events[dm_ws] = asyncio.Event()
        gate1 = asyncio.Event()
        codex.release_gates[dm_ws] = gate1

        await gw.handle_message(make_message("proj_a 运行中任务", message_id=3))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        await gw.handle_message(make_message(f"/cd {proj_b}", message_id=4))
        assert gw.workspace_manager.get_workspace(dm_ws).session_id is None  # type: ignore[union-attr]

        await gw.handle_message(make_message("proj_b 排队任务", message_id=5))

        await gw.handle_message(make_message(f"/cd {proj_a}", message_id=6))
        ws_back_a = gw.workspace_manager.get_workspace(dm_ws)
        assert ws_back_a is not None
        assert Path(ws_back_a.cwd) == proj_a.resolve()
        assert ws_back_a.session_id == sess_codex_a

        # Release Task 1 and let queued Task 2 run to completion without blocking
        codex.release_gates.pop(dm_ws, None)
        gate1.set()
        await _wait_until(lambda: len(codex.run_requests) == 3 and gw.scheduler.active_count() == 0)

        task2_req = codex.run_requests[2]
        assert task2_req.prompt == "proj_b 排队任务"
        assert Path(task2_req.session.cwd) == proj_b.resolve()
        # Task 2 MUST NOT inherit proj_a's session_id!
        assert task2_req.session.session_id != sess_codex_a
        sess_codex_b = task2_req.session.session_id

        # DM workspace MUST still point to proj_a with sess_codex_a (not clobbered by Task 2)!
        ws_after_task2 = gw.workspace_manager.get_workspace(dm_ws)
        assert ws_after_task2 is not None
        assert Path(ws_after_task2.cwd) == proj_a.resolve()
        assert ws_after_task2.session_id == sess_codex_a

        # Switching to proj_b now restores Task 2's persisted session cleanly
        await gw.handle_message(make_message(f"/cd {proj_b}", message_id=7))
        assert gw.workspace_manager.get_workspace(dm_ws).session_id == sess_codex_b  # type: ignore[union-attr]
        await gw.handle_message(make_message(f"/cd {proj_a}", message_id=8))
        assert gw.workspace_manager.get_workspace(dm_ws).session_id == sess_codex_a  # type: ignore[union-attr]

        # 3) Cross-engine switch during in-flight Codex turn: switch to Claude -> queue Task 4 -> switch back to Codex
        codex.entered_events[dm_ws] = asyncio.Event()
        gate3 = asyncio.Event()
        codex.release_gates[dm_ws] = gate3

        await gw.handle_message(make_message("Codex 运行中任务 3", message_id=9))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        gw.workspace_manager.switch_engine(dm_ws, "claude", registry=gw.registry)
        await gw.handle_message(make_message("Claude 排队任务 4", message_id=10))
        gw.workspace_manager.switch_engine(dm_ws, "codex", registry=gw.registry)

        codex.release_gates.pop(dm_ws, None)
        gate3.set()
        await _wait_until(
            lambda: len(codex.run_requests) == 4
            and len(claude.run_requests) == 1
            and gw.scheduler.active_count() == 0
        )

        # Task 4 MUST run on ClaudeEngine with a genuine Claude SessionHandle (never Codex session)
        task4_req = claude.run_requests[0]
        assert task4_req.prompt == "Claude 排队任务 4"
        assert task4_req.session.engine_id == "claude"
        assert task4_req.session.session_id != sess_codex_a
        assert task4_req.session.session_id.startswith("claude-sess-")
        sess_claude_a = task4_req.session.session_id

        # DM workspace MUST still be Codex in proj_a with sess_codex_a (no clobber!)
        ws_final = gw.workspace_manager.get_workspace(dm_ws)
        assert ws_final is not None
        assert ws_final.engine == "codex"
        assert Path(ws_final.cwd) == proj_a.resolve()
        assert ws_final.session_id == sess_codex_a

        # Switching to Claude restores Task 4's isolated Claude session
        ws_claude = gw.workspace_manager.switch_engine(dm_ws, "claude", registry=gw.registry)
        assert ws_claude.session_id == sess_claude_a
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_queued_task_honors_immutable_prompt_revision_and_unbound_bindgroup_leaves_no_orphan_workspace(
    tmp_path: Path,
) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)
        gw.router_ctx.save_pre_instructions("RULE_V1_IMMUTABLE")
        gw.router_ctx.set_pre_instructions_enabled(True)

        codex.entered_events[dm_ws] = asyncio.Event()
        gate = asyncio.Event()
        codex.release_gates[dm_ws] = gate

        await gw.handle_message(make_message("首任务阻塞", message_id=1))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)

        # Enqueue Task 2 while v1 prompt is active (records immutable codex_prompt_ref)
        await gw.handle_message(make_message("次任务应使用 V1 指令快照", message_id=2))

        # Mutate pre-instructions to v2 while Task 2 is still queued
        gw.router_ctx.save_pre_instructions("RULE_V2_UPDATED")

        codex.release_gates.pop(dm_ws, None)
        gate.set()
        await _wait_until(lambda: len(codex.run_requests) == 2 and gw.scheduler.active_count() == 0)

        assert codex.run_requests[1].developer_instructions == "RULE_V1_IMMUTABLE"

        # Unbound group sending /bindgroup unbind MUST NOT leave an orphan workspaces row
        unbound_group = -100912345
        await gw.handle_message(
            make_message("/bindgroup unbind", chat_id=unbound_group, chat_type="supergroup", message_id=3)
        )
        assert "未在授权列表中" in tg.sent[-1]["text"]
        assert gw.workspace_manager.get_workspace(make_topic_workspace_key(unbound_group, 0)) is None
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_cross_chat_secret_message_id_does_not_swallow_authorized_group_message(
    tmp_path: Path,
) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        group_chat = -100444555
        await gw.handle_message(
            make_message("/bindgroup", chat_id=group_chat, chat_type="supergroup", chat_title="SecLab", message_id=1)
        )
        assert gw.workspace_manager.is_group_authorized(group_chat)

        # Bare API key sent in DM with message_id=42 -> deleted & marked secret for DM only
        leaked_key = "sk-proj-" + "CrossChatSecretCollision12345"
        await gw.handle_message(make_message(leaked_key, chat_id=2002, message_id=42))
        assert (2002, 42) in tg.deleted
        assert len(codex.run_requests) == 0

        # Authorized group message sharing the SAME message_id=42 MUST NOT be swallowed!
        await gw.handle_message(
            make_message(
                "群组正常指令不被跨Chat误杀",
                chat_id=group_chat,
                chat_type="supergroup",
                topic_id=7,
                message_id=42,
            )
        )
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        assert codex.run_requests[0].prompt == "群组正常指令不被跨Chat误杀"
        assert any(m["chat_id"] == group_chat and m["message_thread_id"] == 7 for m in tg.sent)

        # Same message_id=42 replayed in DM MUST still be suppressed
        await gw.handle_message(make_message("DM 重复投递旧 secret message_id", chat_id=2002, message_id=42))
        assert len(codex.run_requests) == 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_live_codex_endpoint_update_and_probe_defer_reload_until_idle(tmp_path: Path) -> None:
    gw, codex, _claude, tg = await _build_gateway(tmp_path)
    try:
        dm_ws = make_dm_workspace_key(2002)
        codex.entered_events[dm_ws] = asyncio.Event()
        gate = asyncio.Event()
        codex.release_gates[dm_ws] = gate

        await gw.handle_message(make_message("正在执行中的长任务", message_id=1))
        await asyncio.wait_for(codex.entered_events[dm_ws].wait(), timeout=3.0)
        assert codex.has_active_runs() is True

        apply_calls_before = len(codex.apply_endpoint_calls)
        cfg_calls_before = len(codex.configure_endpoint_calls)

        # Trigger /settings -> cfg:endpoint -> ep:cfg:codex while Codex task is active
        await gw.handle_message(make_message("/settings", message_id=2))
        mid = tg.keyboards[-1]["message_id"]
        await gw.handle_callback(make_callback("cfg:endpoint", message_id=mid))
        await gw.handle_callback(make_callback("ep:cfg:codex", message_id=mid))
        await gw.handle_message(make_message("https://deferred-codex.relay.invalid/v1", message_id=3))
        new_key = "sk-codex-" + "DeferredReloadSafe987654"
        await gw.handle_message(make_message(new_key, message_id=4))

        # MUST defer live restart: configure_endpoint called, apply_endpoint NOT called while active
        assert len(codex.apply_endpoint_calls) == apply_calls_before
        assert len(codex.configure_endpoint_calls) == cfg_calls_before + 1
        assert "将在当前运行任务结束后生效" in tg.sent[-1]["text"]
        assert new_key not in tg.sent[-1]["text"]
        assert codex.interrupted_workspaces == []

        # Probing endpoint while busy must also NOT call apply_endpoint or interrupt active turn
        await gw.handle_callback(make_callback("ep:test:codex", message_id=mid))
        assert not codex.probe_calls
        confirmation = tg.keyboards[-1]
        assert "收费" in confirmation["text"]
        await gw.handle_callback(
            make_callback(confirmation["keyboard"][0][0]["callback_data"], message_id=confirmation["message_id"])
        )
        assert len(codex.probe_calls) == 1
        assert len(codex.apply_endpoint_calls) == apply_calls_before
        assert "连接测试" in tg.sent[-1]["text"]
        assert codex.interrupted_workspaces == []

        # Release active task -> finishes cleanly and runner flushes deferred reload!
        codex.release_gates.pop(dm_ws, None)
        gate.set()
        await _wait_until(lambda: gw.scheduler.active_count() == 0)
        assert codex.pending_reload_flushes >= 1
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_commander_flow_waiting_status_shared_chat_edit_gate_terminal_dedup_and_no_task_leak(
    tmp_path: Path,
) -> None:
    proj_a = tmp_path / "gate_a"
    proj_b = tmp_path / "gate_b"
    proj_a.mkdir()
    proj_b.mkdir()
    group_chat = -100666777

    cfg = make_test_config(tmp_path)
    tg = FakeTelegram()
    codex = FakeEngine("codex", display_name="Codex")
    codex.emit_rich_events = False
    claude = FakeEngine("claude", display_name="Claude Code")
    claude.emit_rich_events = False
    gw = Gateway(
        cfg,
        engines=[codex, claude],
        telegram=tg,
        model_catalog=FakeModelCatalog(),
        default_cwd=str(tmp_path),
        board_min_edit_interval=0.0,
    )
    gw.credentials.save("codex", "https://codex.relay.invalid/v1", "sk-codex-" + "1234567890abcdef")
    await gw.start()
    try:
        # 1. Single DM fast task: transitions to ⏳ 等待模型响应…, TurnCompletedEvent causes 0 duplicate
        #    in-progress edits, and finish() delivers final card cleanly with usage & zero dangling tasks.
        await gw.handle_message(make_message("极速任务测试", message_id=1))
        await _wait_until(lambda: len(codex.run_requests) == 1 and gw.scheduler.active_count() == 0)
        dm_card_mid = tg.keyboards[0]["message_id"]
        dm_edits = [e["text"] for e in tg.edits if e["message_id"] == dm_card_mid]
        assert any("⏳ 等待模型响应…" in txt for txt in dm_edits)
        # Expect waiting edit + UsageEvent edit + single terminal edit (TurnCompletedEvent adds 0 edits)
        assert len(dm_edits) == 3
        assert sum(1 for txt in dm_edits if "🚀" in txt and "1,900 / 200,000" in txt) == 1
        assert "✅" in dm_edits[-1] and "1,900 / 200,000" in dm_edits[-1]
        assert gw.scheduler.edit_gate_registry.active_boards_for(2002) == 0

        # 2. Multi-Topic parallel runs inside same supergroup share the EXACT same ChatEditGate!
        await gw.handle_message(
            make_message(
                "/bindgroup",
                chat_id=group_chat,
                chat_type="supergroup",
                chat_title="Shared Gate Forum",
                topic_id=11,
                message_id=10,
            )
        )
        ws_a = make_topic_workspace_key(group_chat, 11)
        ws_b = make_topic_workspace_key(group_chat, 22)
        await gw.handle_message(
            make_message(f"/cd {proj_a}", chat_id=group_chat, chat_type="supergroup", topic_id=11, message_id=11)
        )
        await gw.handle_message(
            make_message(f"/cd {proj_b}", chat_id=group_chat, chat_type="supergroup", topic_id=22, message_id=12)
        )
        codex.entered_events[ws_a] = asyncio.Event()
        codex.entered_events[ws_b] = asyncio.Event()
        codex.release_gates[ws_a] = asyncio.Event()
        codex.release_gates[ws_b] = asyncio.Event()

        await gw.handle_message(
            make_message("Topic A gate", chat_id=group_chat, chat_type="supergroup", topic_id=11, message_id=13)
        )
        await asyncio.wait_for(codex.entered_events[ws_a].wait(), timeout=3.0)
        await gw.handle_message(
            make_message("Topic B gate", chat_id=group_chat, chat_type="supergroup", topic_id=22, message_id=14)
        )
        await asyncio.wait_for(codex.entered_events[ws_b].wait(), timeout=3.0)

        run_a = gw.scheduler.active_run(ws_a)
        run_b = gw.scheduler.active_run(ws_b)
        assert run_a is not None and run_b is not None
        assert run_a.board.edit_gate is run_b.board.edit_gate
        shared_gate = run_a.board.edit_gate
        assert shared_gate.active_boards == 2
        assert shared_gate.effective_heartbeat_interval(5.0) == 8.0
        assert shared_gate.effective_min_interval(2.0) == 3.0

        codex.release_gates[ws_a].set()
        codex.release_gates[ws_b].set()
        await _wait_until(lambda: gw.scheduler.active_count() == 0)

        assert shared_gate.active_boards == 0
        dangling_hb = [
            t
            for t in asyncio.all_tasks()
            if t.get_name().startswith("progress-heartbeat:") and not t.done()
        ]
        assert dangling_hb == []
    finally:
        await gw.close()

