"""Tests for ProgressBoard, Sanitizer, humanize_error, formatters, and Telegram 429/Topics."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from codex_tg.engine import (
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    ErrorSeverity,
    GoalStateEvent,
    GoalStatus,
    PlanStep,
    PlanStepEvent,
    PlanStepStatus,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnResult,
    TurnStatus,
    UsageEvent,
)
from codex_tg.telegram import Telegram, TelegramRateLimitError
from codex_tg.ui import (
    ChatEditGate,
    ChatEditGateRegistry,
    ProgressBoard,
    Sanitizer,
    format_duration,
    format_goal_summary,
    format_short_id,
    format_timestamp_utc,
    format_token_usage,
    humanize_error,
    is_probable_secret,
    mask_secret,
    truncate_line,
)


class _Clock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class _FakeBoardTelegram:
    def __init__(self) -> None:
        self.sent_cards: list[tuple[int, str, list[list[dict[str, str]]], int | None]] = []
        self.edits: list[tuple[int, int, str, list[list[dict[str, str]]]]] = []
        self.fail_next_429: list[float] = []

    async def send_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        message_thread_id: int | None = None,
    ) -> int:
        self.sent_cards.append((chat_id, text, keyboard, message_thread_id))
        return 500 + len(self.sent_cards)

    async def edit_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        if self.fail_next_429:
            wait = self.fail_next_429.pop(0)
            if raise_on_rate_limit:
                raise TelegramRateLimitError("Too Many Requests", retry_after=wait)
        self.edits.append((chat_id, message_id, text, keyboard))


# ---------------------------------------------------------------------------
# 1. Single-card throttling, coalescing, dedup, and Telegram 429 backoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_progress_board_throttling_coalescing_and_429_backoff() -> None:
    clock = _Clock(10.0)
    tg = _FakeBoardTelegram()
    board = ProgressBoard(
        tg,
        chat_id=-100123,
        topic_id=77,
        task_id=42,
        display_number=3,
        engine_name="Codex",
        cwd="/opt/project",
        model="gpt-6.2-sol",
        effort="xhigh",
        min_edit_interval=1.5,
        clock=clock,
        sleeper=clock.sleep,
    )

    msg_id = await board.start()
    assert msg_id == 501
    assert tg.sent_cards[0][3] == 77
    assert tg.sent_cards[0][2] == [
        [
            {"text": "查看详情", "callback_data": "task:detail:42"},
            {"text": "停止", "callback_data": "task:stop:42"},
        ]
    ]

    # Rapid burst inside 1.5s interval -> coalesced into a SINGLE delayed edit
    for idx in range(5):
        await board.handle_event(
            ToolActivityEvent(
                session_id="s1",
                activity_id=f"cmd-{idx}",
                kind=ToolActivityKind.COMMAND,
                name="shell",
                status=ToolActivityStatus.COMPLETED,
                command=f"pytest -k case_{idx}",
                exit_code=0,
            )
        )
    # No immediate edits happened inside interval
    assert len(tg.edits) == 0
    # Yield so scheduled delayed flush executes once
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(tg.edits) == 1
    assert clock.sleeps == [1.5]
    assert "pytest -k case_4" in tg.edits[0][2]

    # Unchanged render does not fire redundant edit (dedup)
    await board.request_render()
    assert len(tg.edits) == 1

    # Simulate Telegram HTTP 429 with retry_after=5.0 -> backs off cleanly, never crashes or spams
    clock.now += 2.0  # past min_edit_interval
    tg.fail_next_429.append(5.0)
    await board.handle_event(
        ToolActivityEvent(
            session_id="s1",
            activity_id="cmd-rate",
            kind=ToolActivityKind.FILE_EDIT,
            name="apply_patch",
            status=ToolActivityStatus.COMPLETED,
            file_paths=("gateway/codex_tg/telegram.py",),
        )
    )
    # First attempt hit 429 and scheduled delayed retry for 5.0s + [0.5, 1.5]s jitter
    assert len(tg.edits) == 1
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(tg.edits) == 2
    assert any(5.5 <= s <= 6.5 for s in clock.sleeps)
    assert "gateway/codex_tg/telegram.py" in tg.edits[-1][2]

    # Terminal state keeps ONLY '查看详情' and removes '停止'
    await board.finish(status=TurnStatus.COMPLETED, summary="执行完成")
    assert tg.edits[-1][3] == [[{"text": "查看详情", "callback_data": "task:detail:42"}]]
    assert "✅" in tg.edits[-1][2]
    await board.close()


# ---------------------------------------------------------------------------
# 2. Plan checklist, dual-engine SubAgents (with parent_tool_use_id), concrete tools,
#    dual-engine TokenUsage, detail view & restrained critical alerts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_progress_board_rich_events_subagents_usage_detail_and_restrained_alerts() -> None:
    clock = _Clock(50.0)
    tg = _FakeBoardTelegram()
    alerts: list[str] = []

    async def _on_alert(msg: str) -> None:
        alerts.append(msg)

    board = ProgressBoard(
        tg,
        chat_id=9,
        task_id=88,
        engine_name="Claude Code",
        cwd="/workspace/demo",
        model="opus",
        effort="max",
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
        alert_callback=_on_alert,
    )
    await board.start()

    # Plan checklist with all 4 statuses
    await board.handle_event(
        PlanStepEvent(
            session_id="s-cl",
            explanation="重构阶段 3 模块",
            steps=(
                PlanStep(step="升级 Telegram 客户端", status=PlanStepStatus.COMPLETED),
                PlanStep(step="实现 ProgressBoard 卡片", status=PlanStepStatus.IN_PROGRESS),
                PlanStep(step="编写单元测试", status=PlanStepStatus.PENDING),
                PlanStep(step="等待外部确认", status=PlanStepStatus.BLOCKED),
            ),
        )
    )

    # SubAgents: one active (Claude parent_tool_use_id correlation) + one completed (Codex-style)
    await board.handle_event(
        SubAgentEvent(
            session_id="s-cl",
            agent_id="toolu_agent_1",
            status=SubAgentStatus.RUNNING,
            label="代码审查子代理",
            prompt_summary="检查异步锁与边界条件",
            parent_tool_use_id="toolu_agent_1",
        )
    )
    await board.handle_event(
        ToolActivityEvent(
            session_id="s-cl",
            activity_id="sub-read-1",
            kind=ToolActivityKind.FILE_READ,
            name="Read",
            status=ToolActivityStatus.COMPLETED,
            file_paths=("gateway/codex_tg/scheduler/task_scheduler.py",),
            parent_tool_use_id="toolu_agent_1",
        )
    )
    await board.handle_event(
        TextDeltaEvent(
            session_id="s-cl",
            delta="已发现 1 处并发边界并建议加锁",
            parent_tool_use_id="toolu_agent_1",
        )
    )
    await board.handle_event(
        SubAgentEvent(
            session_id="s-cl",
            agent_id="codex-collab-2",
            status=SubAgentStatus.COMPLETED,
            label="测试子代理",
            prompt_summary="验证静态检查",
            action="ruff check 0 errors",
        )
    )

    # Concrete tool activities (command, file edit, MCP, web search)
    await board.handle_event(
        ToolActivityEvent(
            session_id="s-cl",
            activity_id="t-cmd",
            kind=ToolActivityKind.COMMAND,
            name="Bash",
            status=ToolActivityStatus.COMPLETED,
            command="pytest tests/gateway/",
            exit_code=0,
        )
    )
    await board.handle_event(
        ToolActivityEvent(
            session_id="s-cl",
            activity_id="t-mcp",
            kind=ToolActivityKind.MCP,
            name="telegram_send_file",
            status=ToolActivityStatus.COMPLETED,
            summary="report.pdf",
        )
    )
    await board.handle_event(
        ToolActivityEvent(
            session_id="s-cl",
            activity_id="t-web",
            kind=ToolActivityKind.WEB_SEARCH,
            name="WebSearch",
            status=ToolActivityStatus.COMPLETED,
            summary="Telegram Bot API message_thread_id",
        )
    )

    # Claude TokenUsage with cache_read + cache_creation + cost
    await board.handle_event(
        UsageEvent(
            session_id="s-cl",
            usage=TokenUsage(
                input_tokens=4500,
                output_tokens=1200,
                cached_input_tokens=32000,
                cache_creation_input_tokens=8000,
                context_window=200_000,
                total_cost_usd=0.0425,
            ),
        )
    )
    await board.handle_event(
        CompactEvent(
            session_id="s-cl",
            outcome=CompactOutcome.AUTO_MANAGED,
            detail="已启用自动压缩（80%）",
        )
    )

    # Non-critical events MUST NOT spam alerts
    await board.handle_event(
        GoalStateEvent(
            session_id="s-cl",
            goal_id="g1",
            status=GoalStatus.ACTIVE,
            objective="完成全部测试",
            turns_completed=2,
            max_turns=10,
            tokens_used=45700,
            token_budget=500000,
        )
    )
    await board.handle_event(
        ErrorEvent(
            session_id="s-cl",
            message="transient retry warning",
            severity=ErrorSeverity.WARNING,
        )
    )
    assert alerts == []

    # Critical events DO trigger restrained alerts (and deduplicate repeats)
    await board.handle_event(
        GoalStateEvent(
            session_id="s-cl",
            goal_id="g1",
            status=GoalStatus.BLOCKED,
            objective="完成全部测试",
            detail="等待用户提供外部回调地址",
        )
    )
    await board.handle_event(
        GoalStateEvent(
            session_id="s-cl",
            goal_id="g1",
            status=GoalStatus.BLOCKED,
            objective="完成全部测试",
            detail="重复状态不应刷屏",
        )
    )
    await board.handle_event(
        ErrorEvent(
            session_id="s-cl",
            message="HTTP 429 rate limit exceeded",
            severity=ErrorSeverity.ERROR,
        )
    )
    assert len(alerts) == 2

    card_text, _ = board.render_card()
    # Plan steps icons
    assert "✅ 升级 Telegram 客户端" in card_text
    assert "🔄 实现 ProgressBoard 卡片" in card_text
    assert "⏳ 编写单元测试" in card_text
    assert "⛔ 等待外部确认" in card_text
    # Subagents active + finished + correlated tool & forwarded text
    assert "活跃 1 · 已结束 1" in card_text
    assert "代码审查子代理" in card_text
    assert "已发现 1 处并发边界" in card_text
    assert "task_scheduler.py" in card_text
    assert "测试子代理" in card_text
    # Real tool details, zero vague copy
    assert "pytest tests/gateway/" in card_text
    assert "telegram_send_file" in card_text
    assert "Telegram Bot API message_thread_id" in card_text
    assert "正在执行系统操作" not in card_text
    # Claude token breakdown including cache_read, cache_creation, and cost
    assert "45,700 / 200,000" in card_text
    assert "缓存读取 32,000" in card_text
    assert "缓存写入 8,000" in card_text
    assert "$0.0425" in card_text

    # Detail view contains full context
    detail = board.render_detail()
    assert "完整步骤（4 项）" in detail
    assert "子代理记录（共 2 个）" in detail
    assert "pytest tests/gateway/" in detail
    assert "已发现 1 处并发边界" in detail
    await board.close()


# ---------------------------------------------------------------------------
# 3. Full-pipeline Sanitizer, humanize_error, and formatting helpers
# ---------------------------------------------------------------------------


def test_sanitizer_full_pipeline_and_humanize_error(monkeypatch: pytest.MonkeyPatch) -> None:
    bot_token = "987654321:" + "AbCdEfGhIjKlMnOpQrStUvWx"
    openai_key = "sk-" + "oai9" * 9
    anthropic_key = "sk-ant-" + "cl99" * 8
    xai_key = "xai-" + "x999" * 6
    groq_key = "gsk_" + "g888" * 6
    tavily_key = "tvly-" + "t777" * 6
    gh_key = "ghp_" + "A1b2C3d4E5" * 4
    aws_key = "AKIA" + "1234567890ABCDEF"
    pem_block = (
        "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAtestbody\n"
        "-----END " + "RSA PRIVATE KEY-----"
    )
    delivery_tok = "deliv-" + "z" * 24
    env_secret = "env-secret-value-998877"
    pre_instruction = "ALWAYS_KEEP_THIS_SYSTEM_POLICY_CONFIDENTIAL"
    monkeypatch.setenv("CUSTOM_RELAY_API_KEY", env_secret)

    sanitizer = Sanitizer(
        secrets_provider=lambda: [delivery_tok],
        static_secrets=[bot_token],
        instructions_provider=lambda: [pre_instruction],
        include_env_secrets=True,
    )

    sample = "\n".join(
        [
            f"Bot: {bot_token}",
            f"Auth: Authorization: Bearer {openai_key}",
            "Basic: Authorization: Basic dXNlcjpwYXNzMTIzNDU2",
            f"Keys: {openai_key} {anthropic_key} {xai_key} {groq_key} {tavily_key} {gh_key} {aws_key}",
            f"Delivery: {delivery_tok} Env: {env_secret}",
            f"PEM: {pem_block}",
            "Paths: /etc/codex-tg.env /opt/codex-tg/data/credentials.json /opt/codex-tg/data/inbox.key",
            "More paths: /opt/codex-tg/data/backup.key /opt/codex-tg/data/delivery-context.json /etc/keys/tls.pem /root/.ssh/id_ed25519",
            f"Prompt leak: {pre_instruction}",
        ]
    )

    redacted = sanitizer.sanitize(sample)
    for forbidden in (
        bot_token,
        openai_key,
        anthropic_key,
        xai_key,
        groq_key,
        tavily_key,
        gh_key,
        aws_key,
        "MIIEowIBAAKCAQEAtestbody",
        delivery_tok,
        env_secret,
        "/etc/codex-tg.env",
        "credentials.json",
        "inbox.key",
        "backup.key",
        "delivery-context.json",
        "tls.pem",
        "/root/.ssh/id_ed25519",
        pre_instruction,
    ):
        assert forbidden not in redacted, f"Secret/path leaked: {forbidden}"

    assert "[REDACTED_PATH]" in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "[INSTRUCTIONS_REDACTED]" in redacted

    # humanize_error covers relay/auth/429/timeout/rollout/dir/exit and sanitizes
    assert "短输入" in humanize_error("illegal short-input distillation / heartbeat probing", sanitizer)
    assert "401/403" in humanize_error(f"HTTP 401 unauthorized key={openai_key}", sanitizer)
    assert openai_key not in humanize_error(f"HTTP 401 unauthorized key={openai_key}", sanitizer)
    assert "429" in humanize_error("HTTP 429 too many requests", sanitizer)
    assert "超时" in humanize_error(TimeoutError("read timed out"), sanitizer)
    assert "新会话" in humanize_error("no rollout found for thread id th-9", sanitizer)
    assert "目录" in humanize_error("FileNotFoundError: /missing/dir", sanitizer)
    assert "异常退出" in humanize_error("Claude Code failed: exit code 1", sanitizer)

    # Utility formatters
    assert mask_secret(None) == "未配置"
    assert mask_secret("abcd") == "****"
    assert mask_secret("1234567890").endswith("7890")
    assert is_probable_secret(openai_key) is True
    assert is_probable_secret(bot_token) is True
    assert is_probable_secret("普通中文消息") is False

    codex_usage = TokenUsage(
        input_tokens=10_000,
        output_tokens=2_000,
        cached_input_tokens=6_000,
        reasoning_output_tokens=1_200,
        total_tokens=12_000,
        context_window=1_050_000,
    )
    formatted_codex = format_token_usage(codex_usage)
    assert "12,000 / 1,050,000" in formatted_codex
    assert "推理 1,200" in formatted_codex
    assert format_token_usage(None) == "暂无上下文用量统计"

    assert "进行中" in format_goal_summary(
        GoalStateEvent(session_id="s1", status=GoalStatus.ACTIVE, objective="部署服务", turns_completed=1, max_turns=5)
    )
    assert format_short_id("1234567890abcdef", 8) == "12345678"
    assert format_duration(3665) == "1h 01m"
    assert format_timestamp_utc(0) == "从未"
    assert format_timestamp_utc(1700000000).endswith("UTC")
    assert truncate_line("hello   world\nfrom   test", 12).endswith("…")


# ---------------------------------------------------------------------------
# 4. Telegram client: 429 raise_on_rate_limit / retry backoff, Topics params, setMyCommands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telegram_client_429_topics_and_set_my_commands(tmp_path: Path) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []
    call_count = 0

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        method = request.url.path.rsplit("/", 1)[-1]
        if request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content.decode("utf-8"))
        else:
            body = {"raw_multipart": request.content.decode("utf-8", errors="ignore")}
        captured.append((method, body))

        if method == "editMessageText" and body.get("text") == "trigger-429-raise":
            return httpx.Response(
                429,
                json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}},
            )
        if method == "sendMessage" and body.get("text") == "trigger-429-retry" and call_count == 2:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"ok": False, "description": "Too Many Requests"},
            )
        if method == "editMessageText" and body.get("text") == "not-modified":
            return httpx.Response(
                400,
                json={"ok": False, "description": "Bad Request: message is not modified"},
            )
        if method == "sendDocument":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 901, "document": {"file_id": "fid-ok"}}},
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 700 + call_count}})

    tg = Telegram("123456:" + "K" * 24, sleeper=_fake_sleep)
    await tg.client.aclose()
    tg.client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        # 1) raise_on_rate_limit=True raises TelegramRateLimitError with retry_after=7.0
        with pytest.raises(TelegramRateLimitError) as exc_info:
            await tg.edit_keyboard(10, 20, "trigger-429-raise", [], raise_on_rate_limit=True)
        assert exc_info.value.retry_after == 7.0

        # 2) raise_on_rate_limit=False retries using Retry-After header (3 + 1 = 4.0s)
        ids = await tg.send(10, "trigger-429-retry", message_thread_id=55, reply_to_message_id=12)
        assert len(ids) == 1
        assert sleeps == [4.0]
        send_payload = [b for m, b in captured if m == "sendMessage"][-1]
        assert send_payload["message_thread_id"] == 55
        assert send_payload["reply_to_message_id"] == 12

        # 3) edit_keyboard & edit ignore 'message is not modified'
        await tg.edit_keyboard(10, 20, "not-modified", [])
        await tg.edit(10, 20, "not-modified")

        # 4) send_keyboard & send_document include message_thread_id & reply_to_message_id
        kb_id = await tg.send_keyboard(10, "hi", [], message_thread_id=66, reply_to_message_id=13)
        assert kb_id > 0
        kb_payload = [b for m, b in captured if m == "sendMessage"][-1]
        assert kb_payload["message_thread_id"] == 66 and kb_payload["reply_to_message_id"] == 13

        doc_path = tmp_path / "sample.txt"
        doc_path.write_text("hello", encoding="utf-8")
        doc_res = await tg.send_document(10, doc_path, "cap", message_thread_id=88, reply_to_message_id=14)
        assert doc_res["message_id"] == 901
        raw_mp = [b for m, b in captured if m == "sendDocument"][-1]["raw_multipart"]
        assert "88" in raw_mp and "14" in raw_mp

        # 5) set_my_commands calls setMyCommands
        await tg.set_my_commands([("/status", "查看状态"), {"command": "goal", "description": "长期目标"}])
        cmd_payload = [b for m, b in captured if m == "setMyCommands"][-1]
        assert cmd_payload == {
            "commands": [
                {"command": "status", "description": "查看状态"},
                {"command": "goal", "description": "长期目标"},
            ]
        }
    finally:
        await tg.close()


@pytest.mark.asyncio
async def test_humanize_error_uses_cd_not_legacy_pwd_and_cumulative_usage_updates_repeatedly() -> None:
    # Blocking 6: user-facing error text must reference /cd, never removed /pwd
    err_msg = humanize_error(FileNotFoundError("/missing/project"))
    assert "/pwd" not in err_msg
    assert "/cd" in err_msg

    # A billing total alone cannot determine the active context window.
    clock = _Clock(1.0)
    tg = _FakeBoardTelegram()
    board = ProgressBoard(
        tg,
        chat_id=9,
        task_id=99,
        engine_name="Codex",
        cwd="/workspace/demo",
        model="gpt-6.2-sol",
        effort="xhigh",
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
    )
    await board.start()
    await board.handle_event(
        UsageEvent(
            session_id="s-cum",
            usage=TokenUsage(input_tokens=1_000, output_tokens=200, total_tokens=1_200, context_window=200_000),
            is_cumulative=True,
        )
    )
    assert board.cumulative_usage is not None and board.cumulative_usage.effective_total_tokens == 1_200
    assert board.usage is None
    assert "1,200 / 200,000" not in board.render_card()[0]
    live = TokenUsage(input_tokens=700, output_tokens=100, total_tokens=800, context_window=200_000)
    await board.handle_event(UsageEvent(session_id="s-cum", usage=live, is_cumulative=False))

    await board.handle_event(
        UsageEvent(
            session_id="s-cum",
            usage=TokenUsage(input_tokens=3_000, output_tokens=500, total_tokens=3_500, context_window=200_000),
            is_cumulative=True,
        )
    )
    assert board.cumulative_usage is not None and board.cumulative_usage.effective_total_tokens == 3_500
    assert board.usage is live
    card_text, _ = board.render_card()
    assert "800 / 200,000" in card_text
    assert "3,500 / 200,000" not in card_text
    await board.handle_event(CompactEvent(session_id="s-cum", outcome=CompactOutcome.COMPACTED))
    assert board.usage is None
    assert "800 / 200,000" not in board.render_card()[0]
    await board.close()


@pytest.mark.asyncio
async def test_codex_will_retry_error_notification_updates_card_in_place_without_alerts() -> None:
    """ErrorNotification(will_retry=True) -> map_codex_notification -> ProgressBoard must never spam alerts."""
    from openai_codex.generated import v2_all as v2
    from openai_codex.models import Notification

    from codex_tg.engine.codex_events import map_codex_notification

    clock = _Clock(10.0)
    tg = _FakeBoardTelegram()
    alerts: list[str] = []

    async def _on_alert(msg: str) -> None:
        alerts.append(msg)

    board = ProgressBoard(
        tg,
        chat_id=42,
        task_id=7,
        engine_name="Codex",
        cwd="/workspace/demo",
        model="gpt-6.2-sol",
        effort="xhigh",
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
        alert_callback=_on_alert,
    )
    await board.start()
    assert len(tg.sent_cards) == 1
    assert len(tg.edits) == 0

    for attempt in (1, 2):
        notif = Notification(
            method="error",
            payload=v2.ErrorNotification(
                thread_id="thr-ws",
                turn_id="turn-ws",
                will_retry=True,
                error=v2.TurnError(
                    message=f"Reconnecting... {attempt}/5 (websocket upgrade rejected)",
                ),
            ),
        )
        mapped = map_codex_notification(
            notif,
            default_session_id="thr-ws",
            default_turn_id="turn-ws",
        )
        assert len(mapped.events) == 1
        err_event = mapped.events[0]
        assert isinstance(err_event, ErrorEvent)
        assert err_event.severity == ErrorSeverity.WARNING
        assert err_event.recoverable is True
        await board.handle_event(err_event)

    # Strictly in-place card edits only: zero extra cards, zero alert callbacks.
    assert alerts == []
    assert len(tg.sent_cards) == 1
    assert len(tg.edits) == 2
    assert "Reconnecting... 2/5" in tg.edits[-1][2]
    await board.close()


# ---------------------------------------------------------------------------
# 5. Phase 13 (v3.1.2): Adaptive Heartbeat, Per-Chat Gate, Thinking/Streaming,
#    Terminal Dedup, Short-Task Restraint, and Truncation-Boundary Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_progress_board_deterministic_heartbeat_ticks_and_real_sleep_cleanup() -> None:
    # Part A: Deterministic fake clock + step sleeper zero-wait verification of 5s heartbeat ticks.
    clock = _Clock(100.0)
    tg = _FakeBoardTelegram()
    tick_gate: asyncio.Queue[None] = asyncio.Queue()
    hb_sleeps: list[float] = []

    async def _step_heartbeat_sleep(seconds: float) -> None:
        hb_sleeps.append(seconds)
        await tick_gate.get()
        clock.now += seconds

    board = ProgressBoard(
        tg,
        chat_id=1001,
        task_id=11,
        engine_name="Codex",
        cwd="/workspace/app",
        clock=clock,
        sleeper=clock.sleep,
        heartbeat_interval=5.0,
        heartbeat_sleeper=_step_heartbeat_sleep,
    )
    await board.start("正在准备运行环境…")
    assert "（0s）" in tg.sent_cards[0][1]
    assert board.edit_gate.active_boards == 1

    # Advance two 5s heartbeat ticks deterministically without real sleeping.
    await asyncio.sleep(0)
    assert hb_sleeps == [5.0]
    tick_gate.put_nowait(None)
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(tg.edits) == 1
    assert "（5s）" in tg.edits[0][2]

    assert hb_sleeps == [5.0, 5.0]
    tick_gate.put_nowait(None)
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(tg.edits) == 2
    assert "（10s）" in tg.edits[1][2]

    await board.finish(status=TurnStatus.COMPLETED, summary="执行完成")
    assert board._ticker_task is None
    assert board._flush_task is None
    assert board.edit_gate.active_boards == 0
    await board.close()

    # Part B: Real asyncio.sleep with short interval (0.03s) + accelerated clock & zero leak on close().
    tg2 = _FakeBoardTelegram()
    base_real = asyncio.get_running_loop().time()

    def _accelerated_clock() -> float:
        return 10.0 + (asyncio.get_running_loop().time() - base_real) * 200.0

    board2 = ProgressBoard(
        tg2,
        chat_id=1002,
        task_id=12,
        engine_name="Claude Code",
        min_edit_interval=0.0,
        clock=_accelerated_clock,
        heartbeat_interval=0.03,
    )
    await board2.start()
    deadline = asyncio.get_running_loop().time() + 1.5
    while len(tg2.edits) == 0 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert len(tg2.edits) >= 1
    assert board2._ticker_task is not None and not board2._ticker_task.done()

    # Exception / abrupt close path cancels ticker cleanly with zero dangling heartbeat tasks.
    await board2.close()
    assert board2._ticker_task is None
    assert board2._flush_task is None
    assert board2.edit_gate.active_boards == 0
    dangling = [
        t
        for t in asyncio.all_tasks()
        if t.get_name() == "progress-heartbeat:12" and not t.done()
    ]
    assert dangling == []


@pytest.mark.asyncio
async def test_per_chat_gate_multi_topic_scaling_and_shared_min_spacing() -> None:
    clock = _Clock(50.0)
    registry = ChatEditGateRegistry(clock=clock, jitter_fn=lambda: 1.0)
    gate = registry.get_gate(-100777)
    assert registry.get_gate(-100777) is gate
    assert registry.peek_gate(-100777) is gate
    assert registry.peek_gate(-100999) is None

    # Verify adaptive heartbeat scaling: N=1->5s, N=2->8s, N=3->12s, N=4->15s, N=5->15s
    expected = {1: 5.0, 2: 8.0, 3: 12.0, 4: 15.0, 5: 15.0}
    for count in range(1, 6):
        gate.register_board(count)
        assert gate.active_boards == count
        assert gate.effective_heartbeat_interval(5.0) == expected[count]
        assert gate.effective_min_interval(2.0) == (2.0 if count == 1 else 3.0)

    # Unregister idempotently back to 0
    for count in range(1, 6):
        gate.unregister_board(count)
        gate.unregister_board(count)
    assert gate.active_boards == 0
    assert registry.active_boards_for(-100777) == 0

    # Two concurrent boards on same chat_id enforce >= 3.0s shared edit spacing.
    tg = _FakeBoardTelegram()
    b1 = ProgressBoard(
        tg,
        chat_id=-100777,
        topic_id=10,
        task_id=1,
        engine_name="Codex",
        min_edit_interval=2.0,
        clock=clock,
        sleeper=clock.sleep,
        edit_gate=gate,
        heartbeat_interval=0.0,
    )
    b2 = ProgressBoard(
        tg,
        chat_id=-100777,
        topic_id=20,
        task_id=2,
        engine_name="Claude Code",
        min_edit_interval=2.0,
        clock=clock,
        sleeper=clock.sleep,
        edit_gate=gate,
        heartbeat_interval=0.0,
    )
    await b1.start()
    await b2.start()
    assert gate.active_boards == 2
    assert b1._effective_heartbeat_interval() == 0.0

    # Advance 2.5s -> b1 can edit (first shared edit in chat); records gate.last_edit_at = 52.5
    clock.now = 52.5
    await b1.set_status("步骤 A")
    assert len(tg.edits) == 1

    # 0.5s later (t=53.0): b2 wants to edit -> shared min spacing is 3.0s (earliest=55.5 -> delay=2.5s)
    clock.now = 53.0
    await b2.set_status("步骤 B")
    assert len(tg.edits) == 1
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(tg.edits) == 2
    assert clock.sleeps == [2.5]
    assert clock.now == pytest.approx(55.5)

    await b1.finish()
    await b2.finish()
    assert gate.active_boards == 0


@pytest.mark.asyncio
async def test_shared_429_backoff_jitter_slowdown_decay_heartbeat_drop_and_terminal_priority() -> None:
    # 1) Default jitter stays strictly within [0.5, 1.5]s.
    jitter_clock = _Clock(100.0)
    jitter_gate = ChatEditGate(-100888, clock=jitter_clock)
    for i in range(25):
        jitter_clock.now = 100.0 + i * 20.0
        wait = jitter_gate.record_rate_limit(4.0)
        assert 4.5 <= wait <= 5.5

    # 2) Deterministic shared 429 across two boards + 1.5x slowdown cap at 15.0s + decay on 3 successes.
    clock = _Clock(100.0)
    gate = ChatEditGate(-100555, clock=clock, jitter_fn=lambda: 1.0)
    tg = _FakeBoardTelegram()
    b1 = ProgressBoard(
        tg,
        chat_id=-100555,
        topic_id=1,
        task_id=101,
        engine_name="Codex",
        min_edit_interval=2.0,
        clock=clock,
        sleeper=clock.sleep,
        edit_gate=gate,
        heartbeat_interval=0.0,
    )
    b2 = ProgressBoard(
        tg,
        chat_id=-100555,
        topic_id=2,
        task_id=102,
        engine_name="Codex",
        min_edit_interval=2.0,
        clock=clock,
        sleeper=clock.sleep,
        edit_gate=gate,
        heartbeat_interval=0.0,
    )
    await b1.start()
    await b2.start()

    # Board 1 hits 429 (retry_after=5.0 + jitter=1.0 = 6.0s) -> shared across chat!
    clock.now = 105.0
    tg.fail_next_429.append(5.0)
    await b1.set_status("触发限流")
    assert gate.backoff_until == pytest.approx(111.0)
    assert gate.slowdown_factor == pytest.approx(1.5)
    assert gate.effective_min_interval(2.0) == pytest.approx(4.5)  # max(2,3) * 1.5

    # Heartbeat during backoff MUST silently drop without piling up or scheduling _flush_task.
    clock.now = 107.0
    hb_ok = await b2.flush(priority="heartbeat")
    assert hb_ok is False
    assert b2._flush_task is None

    # Repeated 429s cap effective_min_interval strictly at 15.0s.
    for _ in range(8):
        gate.record_rate_limit(1.0, now=107.0)
    assert gate.effective_min_interval(2.0) == pytest.approx(15.0)
    assert gate.effective_heartbeat_interval(5.0) == pytest.approx(15.0)

    # Terminal finish() on b2 respects shared backoff_until, retries on its own 429, and reliably delivers!
    clock.now = 107.0
    # Clear pending b1 delayed flush so we measure b2 terminal cleanly
    await b1.close()
    assert gate.active_boards == 1
    tg.fail_next_429.append(2.0)  # Terminal attempt 1 hits 429 -> waits 3.0s -> attempt 2 succeeds!
    clock.sleeps.clear()
    await b2.finish(status=TurnStatus.COMPLETED, summary="终态可靠送达")
    assert len(clock.sleeps) == 2
    assert clock.sleeps[0] == pytest.approx(4.0)  # remaining shared backoff (111.0 - 107.0)
    assert clock.sleeps[1] == pytest.approx(3.0)  # retry_after 2.0 + jitter 1.0
    assert "✅" in tg.edits[-1][2]
    assert tg.edits[-1][3] == [[{"text": "查看详情", "callback_data": "task:detail:102"}]]
    assert gate.active_boards == 0

    # 3) Slowdown decay back to 1.0 after consecutive successes (3 successes per step).
    decay_gate = ChatEditGate(-100666, clock=_Clock(0.0), jitter_fn=lambda: 0.5)
    decay_gate.record_rate_limit(2.0, now=10.0)
    assert decay_gate.slowdown_factor == pytest.approx(1.5)
    decay_gate.record_success(now=15.0)
    decay_gate.record_success(now=20.0)
    assert decay_gate.slowdown_factor == pytest.approx(1.5)
    decay_gate.record_success(now=25.0)
    assert decay_gate.slowdown_factor == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_progress_board_thinking_streaming_phases_and_boundary_sanitization() -> None:
    clock = _Clock(10.0)
    tg = _FakeBoardTelegram()
    api_key = "sk-proj-" + "BoundarySecretKey1234567890ABCD"
    bot_tok = "123456789:" + "BoundaryBotTokenXYZ9876543210"
    pem_block = (
        "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAboundarySecretBody9999\n"
        "-----END " + "RSA PRIVATE KEY-----"
    )
    sanitizer = Sanitizer(static_secrets=[bot_tok], include_env_secrets=False)
    board = ProgressBoard(
        tg,
        chat_id=55,
        task_id=55,
        engine_name="Codex",
        cwd="/workspace/demo",
        sanitizer=sanitizer,
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
        heartbeat_interval=0.0,
    )

    # 1. Initial environment preparation -> waiting for model response
    await board.start("正在准备运行环境…")
    assert "→ 正在准备运行环境…" in tg.sent_cards[0][1]
    await board.set_status("⏳ 等待模型响应…")
    assert "→ ⏳ 等待模型响应…" in tg.edits[-1][2]

    # 2. Empty thinking event -> 深度思考中…
    await board.handle_event(TextDeltaEvent(session_id="s1", delta="", is_thinking=True))
    assert "→ 💭 深度思考中…" in tg.edits[-1][2]

    # 3. Thinking summary containing secrets right across the ~80-char truncation boundary
    prefix = "A" * 62 + " "
    await board.handle_event(
        TextDeltaEvent(
            session_id="s1",
            delta=f"First line\n{prefix}{api_key} {bot_tok} /etc/codex-tg.env /root/.ssh/id_ed25519",
            is_thinking=True,
        )
    )
    card_secret, _ = board.render_card()
    assert "→ 💭 思考中：" in card_secret
    for leaked in (
        api_key,
        api_key[:12],
        bot_tok,
        bot_tok[:12],
        "/etc/codex-tg.env",
        "/root/.ssh/id_ed25519",
    ):
        assert leaked not in card_secret

    # Multiline PEM block in thinking must also be redacted BEFORE picking the last line
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta=f"\n{pem_block}", is_thinking=True)
    )
    card_pem, _ = board.render_card()
    assert "MIIEowIBAAKCAQEAboundarySecretBody9999" not in card_pem
    assert "[REDACTED_PRIVATE_KEY]" in card_pem

    # 4. Active tool takes priority over thinking line
    await board.handle_event(
        ToolActivityEvent(
            session_id="s1",
            activity_id="cmd-1",
            kind=ToolActivityKind.COMMAND,
            name="Bash",
            status=ToolActivityStatus.STARTED,
            command="pytest -q",
        )
    )
    card_tool, _ = board.render_card()
    assert "🛠️ 最近执行" in card_tool
    assert "pytest -q" in card_tool
    assert "💭" not in card_tool

    # 5. Tool completes -> new thinking clears stale pre-tool thinking AND coexists with 🛠️ 最近执行
    await board.handle_event(
        ToolActivityEvent(
            session_id="s1",
            activity_id="cmd-1",
            kind=ToolActivityKind.COMMAND,
            name="Bash",
            status=ToolActivityStatus.COMPLETED,
            command="pytest -q",
            exit_code=0,
        )
    )
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta="整理全部修改并核对测试结果", is_thinking=True)
    )
    # Duplicate completion summary tail must not duplicate text
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta="整理全部修改并核对测试结果", is_thinking=True)
    )
    card_after_tool, _ = board.render_card()
    assert "🛠️ 最近执行" in card_after_tool
    assert "→ 💭 思考中：整理全部修改并核对测试结果" in card_after_tool
    assert card_after_tool.count("整理全部修改并核对测试结果") == 1

    # 6. Streaming response text -> ✍️ 生成回复中… coexists with completed tools
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta="以下是最终修改摘要与测试结论。", is_thinking=False)
    )
    card_gen, _ = board.render_card()
    assert "🛠️ 最近执行" in card_gen
    assert "→ ✍️ 生成回复中…" in card_gen
    assert "💭" not in card_gen

    # 7. Active subagent takes priority over generating line; once completed, generating resumes
    await board.handle_event(
        SubAgentEvent(
            session_id="s1",
            agent_id="sub-1",
            status=SubAgentStatus.RUNNING,
            label="审查子代理",
        )
    )
    card_sub_active, _ = board.render_card()
    assert "🤖 子代理看板" in card_sub_active
    assert "✍️" not in card_sub_active
    await board.handle_event(
        SubAgentEvent(
            session_id="s1",
            agent_id="sub-1",
            status=SubAgentStatus.COMPLETED,
            label="审查子代理",
        )
    )
    card_sub_done, _ = board.render_card()
    assert "→ ✍️ 生成回复中…" in card_sub_done

    # 8. Terminal finish removes 💭 / ✍️ indicators
    await board.finish(status=TurnStatus.COMPLETED, summary="执行完成")
    final_text = tg.edits[-1][2]
    assert "✅" in final_text
    assert "💭" not in final_text
    assert "✍️" not in final_text
    await board.close()


@pytest.mark.asyncio
async def test_turn_completed_event_dedup_and_short_task_restraint() -> None:
    # Part A: TurnCompletedEvent updates usage only with ZERO redundant in-progress edits.
    clock = _Clock(10.0)
    tg = _FakeBoardTelegram()
    board = ProgressBoard(
        tg,
        chat_id=77,
        task_id=77,
        engine_name="Codex",
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
        heartbeat_interval=0.0,
    )
    await board.start()
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta="快速回答", is_thinking=False)
    )
    edits_before = len(tg.edits)
    assert edits_before == 1

    final_usage = TokenUsage(input_tokens=800, output_tokens=200, total_tokens=1000, context_window=200_000)
    await board.handle_event(
        TurnCompletedEvent(
            session_id="s1",
            turn_id="t1",
            result=TurnResult(
                engine_id="codex",
                session_id="s1",
                turn_id="t1",
                status=TurnStatus.COMPLETED,
                final_text="快速回答",
                usage=final_usage,
            ),
        )
    )
    assert len(tg.edits) == edits_before
    assert board._flush_task is None
    assert board.usage == final_usage

    await board.finish(status=TurnStatus.COMPLETED, summary="执行完成")
    assert len(tg.edits) == edits_before + 1
    assert "✅" in tg.edits[-1][2]
    assert "1,000 / 200,000" in tg.edits[-1][2]
    await board.close()

    # Part B: Ultra-short task (< 1.5s) under default min_edit_interval=2.0s never flickers intermediate frames.
    short_clock = _Clock(200.0)
    short_tg = _FakeBoardTelegram()
    short_board = ProgressBoard(
        short_tg,
        chat_id=78,
        task_id=78,
        engine_name="Codex",
        clock=short_clock,
        sleeper=short_clock.sleep,
        heartbeat_interval=0.0,
    )
    assert short_board._min_edit_interval == pytest.approx(2.0)
    await short_board.start("正在准备运行环境…")
    short_clock.now = 200.2
    await short_board.set_status("⏳ 等待模型响应…")
    short_clock.now = 200.6
    await short_board.handle_event(TextDeltaEvent(session_id="s2", delta="思考", is_thinking=True))
    short_clock.now = 201.0
    await short_board.handle_event(TextDeltaEvent(session_id="s2", delta="OK", is_thinking=False))
    assert len(short_tg.edits) == 0

    short_clock.now = 201.2
    await short_board.finish(status=TurnStatus.COMPLETED, summary="执行完成")
    assert len(short_tg.edits) == 1
    assert "✅" in short_tg.edits[0][2]
    assert "已完成" in short_tg.edits[0][2]
    await short_board.close()


@pytest.mark.asyncio
async def test_b1_b2_b3_nb1_sanitization_before_truncation_unclosed_pem_and_redos_guard() -> None:
    from codex_tg.ui._stream_buffer import format_thinking_preview

    sanitizer = Sanitizer(include_env_secrets=False)

    # [NB1] _SENSITIVE_PATH_RE must resist O(2^n) ReDoS while preserving sensitive path redaction.
    for payload in ("cat " + "d/" * 40 + "foo", "cat /" + "seg/" * 80 + "plain.txt"):
        t0 = time.perf_counter()
        res = sanitizer.sanitize(payload)
        assert time.perf_counter() - t0 < 0.2
        assert res == payload
    assert "[REDACTED_PATH]" in sanitizer.sanitize("cat /opt/" + "x" * 80 + "/credentials.json")
    assert "[REDACTED_PATH]" in sanitizer.sanitize("cat /etc/keys/server.pem /root/.ssh/id_ed25519")

    # [B1] Activity descriptions & on_event_logged MUST sanitize BEFORE truncation.
    clock = _Clock(10.0)
    tg = _FakeBoardTelegram()
    logged: list[tuple[str, str]] = []
    board = ProgressBoard(
        tg,
        chat_id=91,
        task_id=91,
        engine_name="Claude Code",
        sanitizer=sanitizer,
        min_edit_interval=0.0,
        clock=clock,
        sleeper=clock.sleep,
        heartbeat_interval=0.0,
        on_event_logged=lambda k, s: logged.append((k, s)),
    )
    await board.start()

    secret_key = "sk-ant-" + "SUPERSECRETKEY1234567890"
    await board.handle_event(
        SubAgentEvent(
            session_id="s1",
            agent_id="sub-sec",
            status=SubAgentStatus.RUNNING,
            label="Security Subagent",
            parent_tool_use_id="sub-sec",
        )
    )
    await board.handle_event(
        ToolActivityEvent(
            session_id="s1",
            activity_id="cmd-key-boundary",
            kind=ToolActivityKind.COMMAND,
            name="Bash",
            status=ToolActivityStatus.COMPLETED,
            command="curl " + "a" * 82 + " " + secret_key,
            parent_tool_use_id="sub-sec",
        )
    )
    await board.handle_event(
        ToolActivityEvent(
            session_id="s1",
            activity_id="cmd-path-boundary",
            kind=ToolActivityKind.COMMAND,
            name="Bash",
            status=ToolActivityStatus.COMPLETED,
            command="cat /opt/" + "x" * 80 + "/credentials.json",
        )
    )

    card_b1, _ = board.render_card()
    detail_b1 = board.render_detail()
    all_b1 = "\n".join([card_b1, detail_b1, *(msg for _k, msg in logged)])
    for forbidden in (secret_key, "sk-ant-SUPE", "SUPERSECRET", "credentials.json", "credentia"):
        assert forbidden not in all_b1

    # [B2] SubAgentTrack.append_text MUST sanitize BEFORE 1200-char sliding window truncation.
    long_sub_text = ("x" * 194) + " " + secret_key + " " + ("y" * 1173)
    assert len(long_sub_text) == 1400
    assert long_sub_text.index(secret_key) == 195
    await board.handle_event(
        TextDeltaEvent(
            session_id="s1",
            delta=long_sub_text,
            is_thinking=False,
            parent_tool_use_id="sub-sec",
        )
    )
    await board.handle_event(
        SubAgentEvent(
            session_id="s1",
            agent_id="sub-sec-2",
            status=SubAgentStatus.RUNNING,
            label="Subagent 2",
            text_delta=long_sub_text,
        )
    )
    card_b2, _ = board.render_card()
    detail_b2 = board.render_detail()
    for view in (card_b2, detail_b2):
        assert "SUPERSECRETKEY1234567890" not in view
        assert "SUPERSECRET" not in view
        assert "sk-ant-SUPE" not in view

    # End subagents so main thinking renders on card
    await board.handle_event(
        SubAgentEvent(session_id="s1", agent_id="sub-sec", status=SubAgentStatus.COMPLETED)
    )
    await board.handle_event(
        SubAgentEvent(session_id="s1", agent_id="sub-sec-2", status=SubAgentStatus.COMPLETED)
    )

    # [B3a] Short unclosed PEM private key (including Proc-Type / DEK-Info headers) never leaks body.
    pem_hdr = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_end = "-----END " + "RSA PRIVATE KEY-----"
    unclosed_short = (
        f"{pem_hdr}\n"
        "Proc-Type: 4,ENCRYPTED\n"
        "DEK-Info: AES-128-CBC,0123456789ABCDEF\n\n"
        "MIIEowIBAAKCAQEAleakedBase64BodyLine1\n"
        "MIIEowIBAAKCAQEAleakedBase64BodyLine2"
    )
    preview_short = format_thinking_preview(unclosed_short, sanitizer=sanitizer)
    assert "MIIEowIBAAKCAQEAleakedBase64BodyLine1" not in preview_short
    assert "MIIEowIBAAKCAQEAleakedBase64BodyLine2" not in preview_short
    assert "DEK-Info" not in preview_short
    assert "[REDACTED_PRIVATE_KEY]" in preview_short

    await board.handle_event(TextDeltaEvent(session_id="s1", delta=unclosed_short, is_thinking=True))
    card_pem_short, _ = board.render_card()
    assert "MIIEowIBAAKCAQEAleakedBase64BodyLine1" not in card_pem_short
    assert "MIIEowIBAAKCAQEAleakedBase64BodyLine2" not in card_pem_short

    # [B3b] Cross-chunk streaming unclosed PEM (> 1200 chars) followed by split END + normal thinking.
    await board.handle_event(TextDeltaEvent(session_id="s1", delta="reset", is_thinking=False))
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta=f"排查密钥中：\n{pem_hdr}\n", is_thinking=True)
    )
    for idx in range(25):
        body_chunk = f"MIIEowIBAAKCAQEAStreamSecretChunk{idx:02d}" + ("A" * 28) + "\n"
        await board.handle_event(TextDeltaEvent(session_id="s1", delta=body_chunk, is_thinking=True))
        mid_card, _ = board.render_card()
        assert f"StreamSecretChunk{idx:02d}" not in mid_card
        assert "MIIEowIBAAKCAQEA" not in mid_card

    # Split END marker across two chunks, then normal thinking resumes cleanly.
    await board.handle_event(
        TextDeltaEvent(session_id="s1", delta=pem_end[:12], is_thinking=True)
    )
    await board.handle_event(
        TextDeltaEvent(
            session_id="s1",
            delta=pem_end[12:] + "\n正常思考继续：校验服务健康状态",
            is_thinking=True,
        )
    )
    recovered_card, _ = board.render_card()
    assert "MIIEowIBAAKCAQEA" not in recovered_card
    assert "→ 💭 思考中：正常思考继续：校验服务健康状态" in recovered_card
    await board.close()


@pytest.mark.asyncio
async def test_nb2_nb3_direct_event_flush_respects_board_interval_and_restart_no_ticker_leak() -> None:
    clock = _Clock(50.0)
    tg = _FakeBoardTelegram()
    board = ProgressBoard(
        tg,
        chat_id=92,
        task_id=92,
        engine_name="Codex",
        min_edit_interval=2.0,
        clock=clock,
        sleeper=clock.sleep,
        heartbeat_interval=5.0,
    )
    await board.start("初始状态")
    first_ticker = board._ticker_task
    assert first_ticker is not None and not first_ticker.done()

    # [NB3] Repeated start() cancels previous ticker cleanly without leaking tasks.
    await board.start("重复启动")
    assert first_ticker.done()
    assert board._ticker_task is not None and board._ticker_task is not first_ticker

    # [NB2] Direct flush(priority="event") inside min_edit_interval MUST defer instead of bypassing.
    clock.now = 50.5
    board._status_line = "直接 flush 测试"
    flushed_early = await board.flush(priority="event")
    assert flushed_early is False
    assert len(tg.edits) == 0
    assert board._flush_task is not None

    # Allow scheduled delayed flush to fire at 52.0s.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(tg.edits) == 1
    assert clock.sleeps == [1.5]
    assert clock.now == pytest.approx(52.0)

    await board.close()
    assert board._ticker_task is None
    assert board._flush_task is None


async def test_progress_cards_keep_task_locale_when_callbacks_arrive_in_another_context() -> None:
    """The same edit gate may service two concurrent topics with different languages."""
    from codex_tg.i18n import current_locale, locale_scope

    tg = _FakeBoardTelegram()
    clock = _Clock()
    gate = ChatEditGate(-49, clock=clock, multi_board_min_interval=0, jitter_fn=lambda: 0.0)
    alerts: list[str] = []

    async def alert(text: str) -> None:
        alerts.append(text)

    def board(task_id: int, language: str) -> ProgressBoard:
        with locale_scope(language):
            return ProgressBoard(
                tg,
                chat_id=-49,
                topic_id=task_id,
                task_id=task_id,
                engine_name="Codex",
                clock=clock,
                sleeper=clock.sleep,
                min_edit_interval=0,
                heartbeat_interval=0,
                alert_callback=alert,
                edit_gate=gate,
            )

    en, zh = board(10, "en"), board(20, "zh-CN")
    await asyncio.gather(en.start(), zh.start())
    assert "Preparing the workspace" in en.render_card()[0] and "正在准备运行环境" in zh.render_card()[0]
    assert _callback_text(en)["task:stop:10"] == "Stop"
    assert _callback_text(zh)["task:stop:20"] == "停止"
    model_text = "模型原文 <tag> *_` {id}"
    plan = PlanStepEvent("session", steps=(PlanStep(model_text, PlanStepStatus.IN_PROGRESS),))
    await asyncio.gather(en.handle_event(plan), zh.handle_event(plan))
    with locale_scope("en"):
        await asyncio.gather(
            en.handle_event(ErrorEvent("session", "HTTP 429")), zh.handle_event(ErrorEvent("session", "HTTP 429"))
        )
        assert "Details" in en.render_detail() and model_text in en.render_detail()
    assert current_locale() == "zh-CN"
    assert any("rate limit" in text and "#10" in text for text in alerts)
    assert any("限流" in text and "#20" in text for text in alerts)
    assert all(model_text in b.render_card()[0] for b in (en, zh))
    await asyncio.gather(en.finish(), zh.finish(status=TurnStatus.INTERRUPTED))
    assert "Completed" in en.render_card()[0] and "已中断" in zh.render_card()[0]
    assert _callback_text(en) == {"task:detail:10": "Details"}
    assert _callback_text(zh) == {"task:detail:20": "查看详情"}
    assert gate.active_boards == 0


def _callback_text(board: ProgressBoard) -> dict[str, str]:
    return {b["callback_data"]: b["text"] for row in board.render_card()[1] for b in row}


@pytest.mark.parametrize("fallback_fails", [False, True])
async def test_terminal_card_fallback_keeps_original_topic_and_language(
    fallback_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from codex_tg.i18n import locale_scope
    from codex_tg.telegram import TelegramError

    tg = _FakeBoardTelegram()
    logged: list[tuple[str, str]] = []
    with locale_scope("en"):
        board = ProgressBoard(
            tg,
            chat_id=-49,
            topic_id=7,
            task_id=12,
            engine_name="Codex",
            heartbeat_interval=0,
            on_event_logged=lambda kind, detail: logged.append((kind, detail)),
        )
    await board.start()

    async def missing(*args, **kwargs):
        raise TelegramError("sensitive detail from synthetic error")

    monkeypatch.setattr(tg, "edit_keyboard", missing)
    if fallback_fails:
        monkeypatch.setattr(tg, "send_keyboard", missing)
    await board.finish()
    assert board.edit_gate.active_boards == 0
    assert "sensitive detail" not in caplog.text
    if fallback_fails:
        assert logged == [("CARD_DELIVERY_FAILED", "TelegramError")]
        assert len(tg.sent_cards) == 1
    else:
        assert not logged and len(tg.sent_cards) == 2
        chat, text, keyboard, topic = tg.sent_cards[-1]
        assert (chat, topic) == (-49, 7) and "Completed" in text
        assert keyboard == [[{"text": "Details", "callback_data": "task:detail:12"}]]
        assert board.message_id == 502


async def test_board_stops_delivering_when_a_group_is_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_tg.telegram import TelegramError

    tg = _FakeBoardTelegram()
    allowed = False
    alerts = []

    async def alert(text):
        alerts.append(text)

    board = ProgressBoard(
        tg,
        chat_id=-49,
        task_id=2,
        topic_id=3,
        engine_name="Codex",
        heartbeat_interval=0,
        min_edit_interval=0,
        can_deliver=lambda: allowed,
        alert_callback=alert,
    )
    with pytest.raises(TelegramError):
        await board.start()
    assert not tg.sent_cards
    allowed = True
    await board.start()
    allowed = False
    await board.handle_event(ErrorEvent("s", "HTTP 429"))
    assert not tg.edits and not alerts

    async def revoke_while_editing(*args, **kwargs):
        nonlocal allowed
        allowed = False
        raise TelegramError("message disappeared")

    allowed = True
    monkeypatch.setattr(tg, "edit_keyboard", revoke_while_editing)
    await board.finish()
    assert not allowed and len(tg.sent_cards) == 1 and not tg.edits
    assert board.edit_gate.active_boards == 0
