"""Unit tests for CallbackRouter, _command_helpers, OpsMenuService, _ops_actions, and diagnostics."""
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
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codex_tg import diagnostics
from codex_tg.app import Gateway
from codex_tg.engine import CompactOutcome, GoalSpec, GoalStatus
from codex_tg.models import ProviderModel
from codex_tg.router._command_helpers import (
    clear_workspace_goal,
    parse_goal_arguments,
    pause_workspace_goal,
    render_status_text,
)
from codex_tg.router._ops_actions import default_update_launcher


async def _make_gw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    launcher_rc: int = 0,
    launcher_error: Exception | None = None,
) -> tuple[Gateway, FakeEngine, FakeEngine, FakeTelegram]:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cfg = make_test_config(tmp_path)
    tg = FakeTelegram()
    catalog = FakeModelCatalog(
        {
            "codex": [ProviderModel("gpt-6.2-sol", "GPT 6.2")],
            "claude": [ProviderModel("sonnet", "Sonnet")],
        }
    )
    codex = FakeEngine("codex", display_name="Codex", compact_outcome=CompactOutcome.COMPACTED, codex_home=codex_home)
    claude = FakeEngine("claude", display_name="Claude Code", compact_outcome=CompactOutcome.AUTO_MANAGED)

    async def _launcher(_mode: str) -> int:
        if launcher_error is not None:
            raise launcher_error
        return launcher_rc

    gw = Gateway(
        cfg,
        engines=[codex, claude],
        telegram=tg,
        model_catalog=catalog,
        default_cwd=str(tmp_path),
        update_launcher=_launcher,
        board_min_edit_interval=0.0,
    )
    codex.goal_store = gw.storage.goals
    claude.goal_store = gw.storage.goals
    gw.credentials.save("codex", "https://codex.relay.invalid/v1", "sk-codex-1234567890abcd")
    gw.credentials.save("claude", "https://claude.relay.invalid/v1", "sk-ant-abcdef1234567890")
    await gw.start()
    return gw, codex, claude, tg


# ---------------------------------------------------------------------------
# _command_helpers.py: parse_goal_arguments, pause/clear goal, render_status_text
# ---------------------------------------------------------------------------


def test_parse_goal_arguments_all_flags_and_errors() -> None:
    spec = parse_goal_arguments(
        "重构模块 --max-turns 8 --token-budget=150000 --max-budget-usd 3.5 --max-runtime-seconds=900 --custom=keep"
    )
    assert spec == GoalSpec(
        objective="重构模块 --custom=keep",
        max_turns=8,
        token_budget=150000,
        max_budget_usd=3.5,
        max_runtime_seconds=900,
    )

    multiline = "保留  两个空格\n    print('{source}')\n\n用户提供的文本"
    assert parse_goal_arguments(f"--max-turns 3 {multiline} --token-budget 10").objective == multiline
    spec_eq = parse_goal_arguments("--max-turns=4 --token-budget 5000 --max-budget-usd=1.25 --max-runtime-seconds 60 fix")
    assert spec_eq.objective == "fix"
    assert spec_eq.max_turns == 4
    assert spec_eq.token_budget == 5000
    assert spec_eq.max_budget_usd == 1.25
    assert spec_eq.max_runtime_seconds == 60

    for bad_arg, expected_msg in (
        ("--max-turns", "缺少数值"),
        ("obj --max-turns abc", "正整数"),
        ("obj --max-turns 0", "正整数"),
        ("obj --token-budget nope", "正整数"),
        ("obj --token-budget -5", "正整数"),
        ("obj --max-budget-usd nope", "正数"),
        ("obj --max-budget-usd 0", "正数"),
        ("obj --max-budget-usd inf", "正数"),
        ("obj --max-budget-usd NaN", "正数"),
        ("obj --max-runtime-seconds nope", "正整数"),
        ("obj --max-runtime-seconds -1", "正整数"),
        ("--max-turns 3", "请提供目标描述"),
    ):
        with pytest.raises(ValueError, match=expected_msg):
            parse_goal_arguments(bad_arg)


@pytest.mark.asyncio
async def test_goal_pause_clear_and_status_render_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, _claude, tg = await _make_gw(tmp_path, monkeypatch)
    try:
        ws = gw.workspace_manager.resolve_workspace(gw.config.allowed_chat_id)
        assert "没有正在进行的 Goal" in await pause_workspace_goal(gw.router_ctx, ws)
        assert "没有活跃或已暂停的 Goal" in await clear_workspace_goal(gw.router_ctx, ws)

        # Create active goal in storage and pause / clear it
        goal = await gw.storage.goals.aupsert_goal(
            goal_id="goal-test-1",
            workspace_key=ws.workspace_key,
            chat_id=gw.config.allowed_chat_id,
            engine="codex",
            session_id="sess-g1",
            objective="Finish stage 6",
            max_turns=5,
        )
        assert "已暂停" in await pause_workspace_goal(gw.router_ctx, ws)
        refreshed = await gw.storage.goals.aget_goal(goal.goal_id)
        assert refreshed is not None and refreshed.status == GoalStatus.PAUSED

        assert "已清除" in await clear_workspace_goal(gw.router_ctx, ws)
        cleared = await gw.storage.goals.aget_goal(goal.goal_id)
        assert cleared is not None and cleared.status == GoalStatus.CLEARED

        # render_status_text tolerates network_status() raising
        async def broken_net() -> dict[str, str]:
            raise RuntimeError("net fail")

        monkeypatch.setattr(tg, "network_status", broken_net)
        status_text = await render_status_text(gw.router_ctx, ws)
        assert "Telegram 网络：UNKNOWN" in status_text
        assert "当前 Goal：无" in status_text
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# callbacks.py: empty/unknown/steer/goal/queue/session/task callbacks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_router_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, codex, _claude, tg = await _make_gw(tmp_path, monkeypatch)
    try:
        ws = gw.workspace_manager.resolve_workspace(gw.config.allowed_chat_id)

        # Empty callback data & unknown prefix
        await gw.callback_router.handle({"id": "c0", "data": ""}, ws, chat_id=2002, topic_id=None, sender_id=1001)
        assert tg.answers[-1]["text"] == "无效按钮" and tg.answers[-1]["show_alert"] is True

        await gw.callback_router.handle({"id": "c1", "data": "bogus:1"}, ws, chat_id=2002, topic_id=None, sender_id=1001)
        assert "已过期或不支持" in tg.answers[-1]["text"]

        # steer: bad action + missing token with message_id=0 (uses send)
        await gw.callback_router.handle({"id": "c2", "data": "steer:bad:tok"}, ws, chat_id=2002, topic_id=None, sender_id=1001)
        assert "无效纠偏按钮" in tg.answers[-1]["text"]

        await gw.callback_router.handle(
            {"id": "c3", "data": "steer:queue:expired-tok"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert tg.sent[-1]["text"].startswith("⚠️ ")

        # goal: pause, clear, unknown (with message_id=0 and message_id>0)
        await gw.callback_router.handle(
            {"id": "c4", "data": "goal:pause"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "没有正在进行的 Goal" in tg.sent[-1]["text"]

        await gw.callback_router.handle(
            make_callback("goal:clear", callback_id="c5", message_id=77),
            ws,
            chat_id=2002,
            topic_id=None,
            sender_id=1001,
        )
        assert "没有活跃或已暂停的 Goal" in tg.edits[-1]["text"]

        await gw.callback_router.handle(
            {"id": "c6", "data": "goal:weird"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "未知 Goal 操作" in tg.answers[-1]["text"]

        # q: refresh, clear, unknown
        await gw.callback_router.handle(
            make_callback("q:refresh", callback_id="c7", message_id=78),
            ws,
            chat_id=2002,
            topic_id=None,
            sender_id=1001,
        )
        assert tg.answers[-1]["text"] == "已刷新"

        await gw.callback_router.handle(
            make_callback("q:clear", callback_id="c8", message_id=78),
            ws,
            chat_id=2002,
            topic_id=None,
            sender_id=1001,
        )
        assert "已清空" in tg.answers[-1]["text"]

        await gw.callback_router.handle(
            {"id": "c9", "data": "q:bad"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "未知队列操作" in tg.answers[-1]["text"]

        # sess: malformed, unknown, busy rejection, select_session error, select_session ok (message_id=0)
        await gw.callback_router.handle(
            {"id": "s1", "data": "sess:only"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "无效会话按钮" in tg.answers[-1]["text"]

        await gw.callback_router.handle(
            {"id": "s2", "data": "sess:other:1"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "未知会话操作" in tg.answers[-1]["text"]

        monkeypatch.setattr(gw.router_ctx, "is_workspace_busy", lambda _k: True)
        await gw.callback_router.handle(
            {"id": "s3", "data": "sess:sel:abc123"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "暂时不能切换会话" in tg.answers[-1]["text"]
        monkeypatch.setattr(gw.router_ctx, "is_workspace_busy", lambda _k: False)

        # select_session raises
        async def fail_select(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("session not found")

        monkeypatch.setattr(gw.workspace_manager, "select_session", fail_select)
        await gw.callback_router.handle(
            {"id": "s4", "data": "sess:sel:missing"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert tg.answers[-1]["show_alert"] is True
        monkeypatch.undo()

        # select_session succeeds with message_id=0 (uses send)
        created = await codex.create_session(
            cwd=ws.cwd, model=ws.model, effort=ws.effort, workspace_key=ws.workspace_key
        )
        await gw.callback_router.handle(
            {"id": "s5", "data": f"sess:sel:{created.session_id}"},
            ws,
            chat_id=2002,
            topic_id=None,
            sender_id=1001,
        )
        assert "已切换至" in tg.sent[-1]["text"]

        # task: routed through CallbackRouter
        await gw.callback_router.handle(
            {"id": "t0", "data": "task:bad"}, ws, chat_id=2002, topic_id=None, sender_id=1001
        )
        assert "无效的任务按钮" in tg.answers[-1]["text"]
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# ops_menu.py & _ops_actions.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ops_menu_files_tasks_backup_syncconfig_update_and_diagnose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw, _codex, _claude, tg = await _make_gw(tmp_path, monkeypatch, launcher_rc=1)
    try:
        ws = gw.workspace_manager.resolve_workspace(gw.config.allowed_chat_id)

        # /sendfile empty & nonexistent error & valid file
        await gw.handle_message(make_message("/sendfile", message_id=1))
        assert "用法：/sendfile" in tg.sent[-1]["text"]
        await gw.handle_message(make_message(f"/sendfile {tmp_path / 'nope.bin'}", message_id=2))
        assert "文件发送登记失败" in tg.sent[-1]["text"]

        sample = tmp_path / "deliverable.txt"
        sample.write_text("deliverable body", encoding="utf-8")
        await gw.handle_message(make_message(f"/sendfile {sample}", message_id=3))
        assert "已加入后台发送队列" in tg.sent[-1]["text"]

        # Artifact resend branches: missing, READY (already queued), FAILED (immediate), UNKNOWN (confirm)
        await gw.ops_menu._handle_file_resend(ws, 2002, 9999)
        assert "未找到成品 F9999" in tg.sent[-1]["text"]

        artifacts = await gw.storage.artifacts.alist_artifacts(2002, 5)
        aid = int(artifacts[0]["id"])
        await gw.ops_menu._handle_file_resend(ws, 2002, aid)
        assert "已在发送队列中" in tg.sent[-1]["text"]

        await gw.storage.artifacts.aset_state(aid, "FAILED", error="net")
        await gw.ops_menu._handle_file_resend(ws, 2002, aid)
        assert "已加入重发队列" in tg.sent[-1]["text"]

        await gw.storage.artifacts.aset_state(aid, "UNKNOWN", error="ambiguous")
        await gw.ops_menu._handle_file_resend(ws, 2002, aid)
        confirm_cb = tg.keyboards[-1]["keyboard"][0][0]["callback_data"]
        await gw.handle_callback(make_callback(confirm_cb, callback_id="f-ok", message_id=200))
        assert "已确认加入重发队列" in tg.edits[-1]["text"]

        # Replaying same confirm token reports expired
        await gw.handle_callback(make_callback(confirm_cb, callback_id="f-exp", message_id=200))
        assert "已过期" in tg.answers[-1]["text"]

        # /tasks empty, invalid ID, missing detail, retryable & non-retryable, task card callbacks
        await gw.handle_message(make_message("/tasks", message_id=4))
        assert "暂无任务历史记录" in tg.sent[-1]["text"]
        await gw.handle_message(make_message("/tasks notanid", message_id=5))
        assert "用法：/tasks" in tg.sent[-1]["text"]
        await gw.handle_message(make_message("/tasks 999", message_id=6))
        assert "未找到任务 #999" in tg.sent[-1]["text"]

        tid, _pos, _total = gw.storage.tasks.enqueue(
            user_id=1001,
            chat_id=2002,
            thread_id="thr-retry",
            text="retry me",
            attachments=[],
            cwd=str(tmp_path),
            engine="codex",
            workspace_key=ws.workspace_key,
        )
        # Non-retryable while QUEUED
        await gw.handle_callback(make_callback(f"ops:retry:{tid}", callback_id="r-no", message_id=201))
        assert "仅可重试" in tg.sent[-1]["text"]

        gw.storage.tasks.fail(tid, "boom")
        await gw.handle_message(make_message(f"/tasks #{tid}", message_id=7))
        assert f"任务 #{tid}" in tg.keyboards[-1]["text"]

        # task:detail, task:stop (not running), task:unknown
        await gw.ops_menu.handle_task_card_callback("td1", f"task:detail:{tid}", 2002)
        await gw.ops_menu.handle_task_card_callback("ts1", f"task:stop:{tid}", 2002)
        assert "已不在运行" in tg.answers[-1]["text"]
        await gw.ops_menu.handle_task_card_callback("tu1", f"task:other:{tid}", 2002)
        assert "未知任务操作" in tg.answers[-1]["text"]

        # ops:cancel, ops:unknown, ops:repair + confirm
        await gw.handle_callback(make_callback("ops:cancel", callback_id="oc1", message_id=202))
        assert "操作已取消" in tg.edits[-1]["text"]
        await gw.handle_callback(make_callback("ops:wat", callback_id="ow1", message_id=202))
        assert "未知运维操作" in tg.answers[-1]["text"]

        await gw.handle_callback(make_callback("ops:repair", callback_id="or1", message_id=203))
        repair_confirm = tg.keyboards[-1]["keyboard"][0][0]["callback_data"]
        await gw.handle_callback(make_callback(repair_confirm, callback_id="or2", message_id=204))
        assert "已修复" in tg.edits[-1]["text"]

        # /syncconfig invalid arg & busy guard
        await gw.handle_message(make_message("/syncconfig bogus", message_id=8))
        assert "用法：/syncconfig" in tg.sent[-1]["text"]
        monkeypatch.setattr(gw.router_ctx, "is_any_busy", lambda: True)
        await gw.handle_message(make_message("/syncconfig run", message_id=9))
        assert "请空闲后再执行" in tg.sent[-1]["text"]
        monkeypatch.setattr(gw.router_ctx, "is_any_busy", lambda: False)

        # /backup empty list + empty menu + bkp:create + failure
        for existing_bkp in gw.backups.list():
            existing_bkp.unlink()
        await gw.handle_message(make_message("/backup list", message_id=10))
        assert "暂无加密配置备份" in tg.sent[-1]["text"]
        await gw.handle_message(make_message("/backup", message_id=13))
        assert "暂无历史备份" in tg.keyboards[-1]["text"]
        await gw.handle_callback(make_callback("bkp:create", callback_id="bc1", message_id=205))
        assert "加密配置备份已创建" in tg.sent[-1]["text"]

        # /update invalid mode & launcher exit!=0
        await gw.handle_message(make_message("/update invalidmode", message_id=11))
        assert "更新模式无效" in tg.sent[-1]["text"]
        await gw.handle_message(make_message("/update normal", message_id=12))
        confirmation = tg.keyboards[-1]
        assert "normal" in confirmation["text"]
        await gw.handle_callback(
            make_callback(confirmation["keyboard"][0][0]["callback_data"], message_id=confirmation["message_id"])
        )
        assert "升级服务没有确认请求" in tg.sent[-1]["text"]
        assert "/diagnose" in tg.sent[-1]["text"]
        assert "sudo systemctl start codex-tg-update@normal.service" in tg.sent[-1]["text"]
        assert gw.storage.db.get_meta("update_requested_at") == "0"

        # /diagnose with repairable=True and exception path
        async def fake_diag_repair(_ctx: Any) -> tuple[str, bool]:
            return "diag report", True

        monkeypatch.setattr("codex_tg.router.ops_menu.diagnose", fake_diag_repair)
        await gw.ops_menu.handle_diagnose(2002)
        await asyncio.sleep(0.05)
        assert any("修复目录权限" in str(k["keyboard"]) for k in tg.keyboards)

        async def fake_diag_fail(_ctx: Any) -> tuple[str, bool]:
            raise RuntimeError("diag crash")

        monkeypatch.setattr("codex_tg.router.ops_menu.diagnose", fake_diag_fail)
        await gw.ops_menu.handle_diagnose(2002)
        await asyncio.sleep(0.05)
        assert any("一键诊断失败" in m["text"] for m in tg.sent)
    finally:
        await gw.close()


# ---------------------------------------------------------------------------
# diagnostics.py & default_update_launcher
# ---------------------------------------------------------------------------


def test_memory_status_respects_limits_and_unavailable_metrics(tmp_path: Path) -> None:
    info = tmp_path / "meminfo"
    assert diagnostics.memory_status(info, tmp_path)[0] == "未检测"
    info.write_text("MemTotal: 1048576 kB\nMemAvailable: 524288 kB\n", encoding="ascii")
    (tmp_path / "memory.max").write_text("max", encoding="ascii")
    assert diagnostics.memory_status(info, tmp_path) == ("正常", "主机可用 512 / 1024 MiB（50%）")
    (tmp_path / "memory.max").write_text(str(256 * 1024**2), encoding="ascii")
    (tmp_path / "memory.current").write_text(str(240 * 1024**2), encoding="ascii")
    assert diagnostics.memory_status(info, tmp_path) == ("偏低", "容器可用 16 / 256 MiB（6%）")
    info.write_text("MemTotal: 0 kB\nMemAvailable: 0 kB\n", encoding="ascii")
    assert diagnostics.memory_status(info, tmp_path)[0] == "未检测"


@pytest.mark.asyncio
async def test_diagnostics_systemd_release_verify_and_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # systemd_state: active, timeout, OSError
    class _FakeProc:
        def __init__(self, out: bytes = b"active\n", hang: bool = False) -> None:
            self._out = out
            self._hang = hang
            self.killed = False

        async def communicate(self) -> tuple[bytes, bytes]:
            if self._hang:
                await asyncio.sleep(10)
            return self._out, b""

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            return 0

    async def fake_exec_ok(*_a: Any, **_k: Any) -> _FakeProc:
        return _FakeProc(b"active\n")

    monkeypatch.setattr(diagnostics.asyncio, "create_subprocess_exec", fake_exec_ok)
    assert await diagnostics.systemd_state("codex-tg.service") == "active"

    # default_update_launcher
    submitted: list[str] = []
    monkeypatch.setattr("codex_tg.updater.update_request.request_update", lambda mode: submitted.append(mode) or 0)
    assert await default_update_launcher("normal") == 0
    assert await default_update_launcher("normal\nforce") != 0
    assert submitted == ["normal"]

    async def fake_exec_oserr(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("no systemctl")

    monkeypatch.setattr(diagnostics.asyncio, "create_subprocess_exec", fake_exec_oserr)
    assert await diagnostics.systemd_state("codex-tg.service") == "systemctl 不可用"

    # Full diagnose() covering dual-key Ed25519 verification (release + config template), telegram failure, artifact status, backup read failure
    gw, _codex, _claude, tg = await _make_gw(tmp_path, monkeypatch)
    try:
        release_priv = Ed25519PrivateKey.generate()
        config_priv = Ed25519PrivateKey.generate()
        gw.config.release_public_key_path.write_bytes(
            release_priv.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        gw.config.config_public_key_path.write_bytes(
            config_priv.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        rel_manifest_bytes = json.dumps({"version": "3.0.2"}).encode()
        rel_sig_bytes = release_priv.sign(rel_manifest_bytes)
        cfg_manifest_bytes = json.dumps({"format": 1, "version": "5"}).encode()
        cfg_sig_bytes = config_priv.sign(cfg_manifest_bytes)

        def dual_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/releases/latest.json"):
                return httpx.Response(200, content=rel_manifest_bytes)
            if req.url.path.endswith("/releases/latest.json.sig"):
                return httpx.Response(200, content=rel_sig_bytes)
            if req.url.path.endswith("/config-templates/latest.json"):
                return httpx.Response(200, content=cfg_manifest_bytes)
            if req.url.path.endswith("/config-templates/latest.json.sig"):
                return httpx.Response(200, content=cfg_sig_bytes)
            return httpx.Response(404)

        real_async = httpx.AsyncClient
        monkeypatch.delenv("CODEX_TG_CONFIG_TEMPLATE_URL", raising=False)
        monkeypatch.setattr(
            diagnostics.httpx,
            "AsyncClient",
            lambda **_kw: real_async(transport=httpx.MockTransport(dual_handler)),
        )
        monkeypatch.setattr(tg, "get_me", lambda: (_ for _ in ()).throw(RuntimeError("tg unreachable")))

        # Corrupt the latest backup so decrypt check reports failure + add an artifact row
        latest_bkp = gw.backups.list()[0]
        latest_bkp.write_bytes(b"corrupted-backup")
        sample = tmp_path / "a.txt"
        sample.write_text("hi", encoding="utf-8")
        await gw.delivery.register_manual_file(sample, 2002, workspace_key="dm:2002:/tmp")

        from codex_tg.i18n import locale_scope, t
        from codex_tg.updater import host

        monkeypatch.setattr(host, "restricted_user_namespaces", lambda: True)
        with locale_scope("en"):
            english_report, _ = await diagnostics.diagnose(gw.router_ctx)
            assert "AppArmor" in english_report and t("diagnose.sandbox_notice") in english_report
        report, _repairable = await diagnostics.diagnose(gw.router_ctx)
        assert t("diagnose.sandbox_notice") in report and t("diagnose.sandbox_notice") not in english_report
        monkeypatch.setattr(host, "restricted_user_namespaces", lambda: False)
        assert "最新 3.0.2 / Ed25519 验签通过" in report
        assert "配置模板：正常 · 最新 v5 / Ed25519 验签通过" in report
        assert "Telegram Bot API：异常" in report
        assert "解密校验失败" in report
        assert "最近文件 a.txt" in report

        # Config template signed by release_priv (wrong key) MUST fail while Release still passes!
        cfg_sig_bytes = release_priv.sign(cfg_manifest_bytes)
        bad_cfg_report, _ = await diagnostics.diagnose(gw.router_ctx)
        assert "AppArmor" not in bad_cfg_report
        assert "最新 3.0.2 / Ed25519 验签通过" in bad_cfg_report
        assert "配置模板：异常 · 下载或验签失败：InvalidSignature" in bad_cfg_report

        # Local CODEX_TG_CONFIG_TEMPLATE_URL file verification path
        local_manifest = tmp_path / "local-template.json"
        local_manifest.write_bytes(cfg_manifest_bytes)
        local_manifest.with_name(local_manifest.name + ".sig").write_bytes(config_priv.sign(cfg_manifest_bytes))
        monkeypatch.setenv("CODEX_TG_CONFIG_TEMPLATE_URL", str(local_manifest))
        local_report, _ = await diagnostics.diagnose(gw.router_ctx)
        assert "配置模板：正常 · 最新 v5 / Ed25519 验签通过" in local_report
        monkeypatch.delenv("CODEX_TG_CONFIG_TEMPLATE_URL", raising=False)

        # Missing config public key reports 未配置
        gw.config.config_public_key_path.unlink()
        missing_cfg_report, _ = await diagnostics.diagnose(gw.router_ctx)
        assert "配置模板：未配置 · 未找到配置模板签名公钥" in missing_cfg_report
    finally:
        await gw.close()


@pytest.mark.asyncio
async def test_settings_custom_model_input_uses_is_valid_model_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for Major-2: /settings custom model allows [1m] suffixes and blocks '..' and >128 chars."""
    gw, _codex, _claude, tg = await _make_gw(tmp_path, monkeypatch)
    try:
        ws = gw.workspace_manager.resolve_workspace(2002, chat_type="private")
        gw.workspace_manager.switch_engine(ws.workspace_key, "claude", registry=gw.registry)
        gw.workspace_manager.set_model(ws.workspace_key, "sonnet")

        # Open /settings -> model panel -> custom model prompt
        await gw.handle_message(make_message("/settings", message_id=1))
        mid = tg.keyboards[-1]["message_id"]
        await gw.handle_callback(make_callback("cfg:model", message_id=mid))
        flat_btns = [btn for row in tg.edits[-1]["keyboard"] for btn in row]
        custom_cb = next(b["callback_data"] for b in flat_btns if ":custom:0" in b["callback_data"])
        await gw.handle_callback(make_callback(custom_cb, message_id=mid))

        # 1) Reject path traversal ('a..b', 'a/../etc/passwd') and >128-char model ('a' * 125 + '[1m]')
        for idx, bad_model in enumerate(
            ("a..b", "a/../etc/passwd", "a" * 125 + "[1m]", "opus[]", "opus[1m"),
            start=10,
        ):
            await gw.handle_message(make_message(bad_model, message_id=idx))
            err_reply = tg.sent[-1]["text"]
            assert "模型 ID 格式无效" in err_reply
            assert "opus[1m]" in err_reply
            assert ".." in err_reply
            assert "128" in err_reply
            # Pending input remains active and model stays unchanged
            assert gw.pending_inputs.get(ws.workspace_key) is not None
            current_ws = gw.workspace_manager.get_workspace(ws.workspace_key)
            assert current_ws is not None and current_ws.model == "sonnet"

        # 2) Accept valid Claude [1m] suffix models ('opus[1m]' and 'sonnet[1m]')
        await gw.handle_message(make_message("opus[1m]", message_id=20))
        assert tg.sent[-1]["text"] == "✓ 已将模型设置为 opus[1m]。"
        assert gw.pending_inputs.get(ws.workspace_key) is None
        ws_after_opus = gw.workspace_manager.get_workspace(ws.workspace_key)
        assert ws_after_opus is not None and ws_after_opus.model == "opus[1m]"

        gw.pending_inputs.set(ws.workspace_key, {"kind": "custom_model", "engine": "claude"})
        await gw.handle_message(make_message("sonnet[1m]", message_id=21))
        assert tg.sent[-1]["text"] == "✓ 已将模型设置为 sonnet[1m]。"
        ws_after_sonnet = gw.workspace_manager.get_workspace(ws.workspace_key)
        assert ws_after_sonnet is not None and ws_after_sonnet.model == "sonnet[1m]"
    finally:
        await gw.close()
