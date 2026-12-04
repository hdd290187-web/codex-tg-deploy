"""Tests for ProgressBoard, Sanitizer, humanize_error, formatters, and Telegram 429/Topics."""
from __future__ import annotations

import asyncio
import json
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
    TurnStatus,
    UsageEvent,
)
from codex_tg.telegram import Telegram, TelegramRateLimitError
from codex_tg.ui import (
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
        model="gpt-5.6-sol",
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
    # First attempt hit 429 and scheduled delayed retry for 5.0s
    assert len(tg.edits) == 1
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(tg.edits) == 2
    assert 5.0 in clock.sleeps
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

    # Non-blocking 1: repeated cumulative UsageEvent updates must refresh board.usage every time
    clock = _Clock(1.0)
    tg = _FakeBoardTelegram()
    board = ProgressBoard(
        tg,
        chat_id=9,
        task_id=99,
        engine_name="Codex",
        cwd="/workspace/demo",
        model="gpt-5.6-sol",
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
    assert board.usage is not None and board.usage.effective_total_tokens == 1_200

    await board.handle_event(
        UsageEvent(
            session_id="s-cum",
            usage=TokenUsage(input_tokens=3_000, output_tokens=500, total_tokens=3_500, context_window=200_000),
            is_cumulative=True,
        )
    )
    assert board.usage is not None and board.usage.effective_total_tokens == 3_500
    card_text, _ = board.render_card()
    assert "3,500 / 200,000" in card_text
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
        model="gpt-5.6-sol",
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

