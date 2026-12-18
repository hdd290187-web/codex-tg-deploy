"""Offline regression tests for the optional Claude CLI and its stream-json protocol."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, NoReturn
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from codex_tg.engine import claude_ops
from codex_tg.engine.claude import ClaudeEngine, ClaudeEngineConfig, ClaudeStreamParser
from codex_tg.engine.protocol import (
    AgentEvent,
    CompactEvent,
    ErrorEvent,
    ErrorSeverity,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    SteerOutcome,
    SteerRequest,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnStatus,
    UsageEvent,
)
from codex_tg.storage.db import StorageDB
from codex_tg.storage.goals import GoalStore

PROBE_URL = "https://candidate.invalid"
PROBE_KEY = "synthetic-candidate"


@pytest.fixture(autouse=True)
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        os,
        "environ",
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "PATH": str(home),
            "CODEX_HOME": str(home / ".codex"),
            "CODEX_TG_WORKSPACE_ROOT": str(tmp_path),
            "ANTHROPIC_API_KEY": "synthetic-inherited-key",
            "ANTHROPIC_AUTH_TOKEN": "synthetic-inherited-token",
            "HTTPS_PROXY": "https://proxy.invalid",
        },
    )

    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Unexpected external process or network access")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


@pytest.fixture
def config(tmp_path: Path) -> ClaudeEngineConfig:
    return ClaudeEngineConfig(
        command=str(tmp_path / "missing-cli"),
        data_dir=tmp_path / "profile",
        endpoint_base_url="https://configured.invalid",
        endpoint_api_key="synthetic-configured",
    )


def _reply(stdout: str, stderr: str = "", code: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=code, communicate=AsyncMock(return_value=(stdout.encode(), stderr.encode())))


async def test_optional_cli_unavailable_or_no_longer_executable(config: ClaudeEngineConfig) -> None:
    missing = await ClaudeEngine(config).health_check()
    assert not missing.healthy and missing.version is None
    assert config.command is not None and config.command in missing.detail

    factory = AsyncMock(side_effect=[_reply("2.1.332\n"), PermissionError("access denied"), _reply("", "bad CLI", 7)])
    engine = ClaudeEngine(config, process_factory=factory)
    assert (await engine.health_check()).version == "2.1.332"
    denied = await engine.health_check()
    assert not denied.healthy and denied.version is None and "access denied" in denied.detail
    failed = await engine.health_check()
    assert not failed.healthy and "bad CLI" in failed.detail
    for launch in factory.await_args_list:
        assert launch.args == (config.command, "--version")
        assert not any(key.startswith("ANTHROPIC_") for key in launch.kwargs["env"])


async def test_probe_retries_only_with_fresh_isolated_bearer_config(
    config: ClaudeEngineConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CODEX_TG_EXECUTION_MODE", "full")
    config.delivery_mcp = {"command": "unused", "env": {"CODEX_TG_DELIVERY_TOKEN": "synthetic-delivery"}}
    denied = _reply(json.dumps({"type": "result", "is_error": True, "errors": ["HTTP 403", "forbidden"]}))
    success = _reply('\nstartup banner\n[]\n{"type":"result","result":"ready"}\n')
    factory = AsyncMock(side_effect=[denied, success])
    engine = ClaudeEngine(config, process_factory=factory)
    ok, detail, auth = await engine.probe_endpoint(PROBE_URL + "/", PROBE_KEY)
    assert ok and auth == "bearer", detail
    assert factory.await_count == 2
    dirs = set()
    for launch, proc, key in zip(
        factory.await_args_list, (denied, success), ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), strict=True
    ):
        argv, env = launch.args, launch.kwargs["env"]
        cwd = Path(launch.kwargs["cwd"])
        dirs.add(cwd)
        assert cwd.parent == tmp_path and not cwd.exists()
        assert Path(env["CLAUDE_CONFIG_DIR"]) == cwd == Path(argv[argv.index("--settings") + 1]).parent
        assert {k: v for k, v in env.items() if k.startswith("ANTHROPIC_")} == {
            "ANTHROPIC_BASE_URL": PROBE_URL,
            key: PROBE_KEY,
        }
        assert "HTTPS_PROXY" not in env and "CODEX_TG_DELIVERY_TOKEN" not in env
        assert "--restricted" in argv and "--no-session-persistence" in argv and "--mcp-config" not in argv
        assert argv[argv.index("--tools") + 1] == ""
        payload = proc.communicate.await_args.args[0]
        assert json.loads(payload)["session_id"] == argv[argv.index("--session-id") + 1]
        assert PROBE_KEY not in str(argv) and PROBE_KEY.encode() not in payload
    assert len(dirs) == 2
    assert engine.build_environment()["ANTHROPIC_API_KEY"] == "synthetic-configured"
    assert not config.data_dir.exists()


@pytest.mark.parametrize(
    ("stdout", "stderr", "code", "reason"),
    [
        ('{"type":"result","result":"ok"}', "exited early", 9, "exited early"),
        ('{"type":"assistant"}\n{', "", 0, "missing result"),
        ('{"type":"result","is_error":true,"result":"quota synthetic-candidate"}', "other error", 0, "quota"),
    ],
)
async def test_probe_requires_successful_exit_and_result_without_retrying_unrelated_errors(
    config: ClaudeEngineConfig, stdout: str, stderr: str, code: int, reason: str
) -> None:
    factory = AsyncMock(return_value=_reply(stdout, stderr, code))
    engine = ClaudeEngine(config, process_factory=factory)
    ok, detail, auth = await engine.probe_endpoint(PROBE_URL, PROBE_KEY)
    assert not ok and auth == "api_key" and reason in detail and PROBE_KEY not in detail
    factory.assert_awaited_once()
    assert not Path(factory.await_args_list[-1].kwargs["cwd"]).exists()


async def test_probe_refuses_invalid_input_and_scrubs_launch_errors(config: ClaudeEngineConfig) -> None:
    factory = AsyncMock(side_effect=OSError(f"launch failed for {PROBE_KEY}"))
    engine = ClaudeEngine(config, process_factory=factory)
    ok, detail, _ = await engine.probe_endpoint(PROBE_URL, PROBE_KEY, model=f"invalid {PROBE_KEY}")
    assert not ok and PROBE_KEY not in detail
    factory.assert_not_awaited()
    ok, detail, _ = await engine.probe_endpoint(PROBE_URL, PROBE_KEY)
    assert not ok and "launch failed" in detail and PROBE_KEY not in detail
    factory.assert_awaited_once()
    assert not Path(factory.await_args_list[-1].kwargs["cwd"]).exists()


async def test_probe_timeout_reaps_unresponsive_child_before_removing_settings(config: ClaudeEngineConfig) -> None:
    child = SimpleNamespace(
        returncode=None,
        communicate=AsyncMock(side_effect=asyncio.TimeoutError),
        terminate=Mock(),
        kill=Mock(),
    )
    factory = AsyncMock(return_value=child)

    async def wait_for_exit() -> int:
        assert Path(factory.await_args_list[-1].kwargs["cwd"]).is_dir()
        child.terminate.assert_called_once_with()
        if not child.kill.called:
            raise asyncio.TimeoutError
        child.returncode = -9
        return -9

    child.wait = AsyncMock(side_effect=wait_for_exit)
    ok, detail, auth = await ClaudeEngine(config, process_factory=factory).probe_endpoint(PROBE_URL, PROBE_KEY)
    assert not ok and "超时" in detail and auth == "api_key"
    factory.assert_awaited_once()
    child.terminate.assert_called_once_with()
    child.kill.assert_called_once_with()
    assert child.wait.await_count == 2
    assert not Path(factory.await_args_list[-1].kwargs["cwd"]).exists()


async def test_history_and_resume_agree_on_latest_top_level_conversation(config: ClaudeEngineConfig) -> None:
    engine = ClaudeEngine(config)
    assert (await engine.list_sessions())["items"] == []
    root = config.data_dir / "projects"
    first, second = str(uuid4()), str(uuid4())

    def history(project: str, sid: str, timestamp: int, *records: Mapping[str, object]) -> Path:
        path = root / project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "user", "sessionId": sid, **record}) for record in records]
        path.write_text("broken line\n" + "\n".join(lines) + "\n", encoding="utf-8")
        os.utime(path, (timestamp, timestamp))
        return path

    hidden = {"message": {"content": "must stay hidden"}}
    old = history("old", first, 1_700_000_000, hidden)
    history("new", "invalid-id", 1_700_000_400, hidden)
    history("new/nested", str(uuid4()), 1_700_000_400, hidden)
    history("new", str(uuid4()), 1_700_000_400, {**hidden, "isSidechain": True})
    latest = history(
        "new",
        first,
        1_700_000_300,
        {**hidden, "sessionId": second},
        {**hidden, "isSidechain": True},
        {**hidden, "isMeta": True},
        {**hidden, "isCompactSummary": True},
        {**hidden, "turnCompanion": True},
        {"message": {"content": 42}},
        {"message": {"content": [{"type": "tool_result", "text": "ignored"}, {"type": "text", "text": "首次\n 提问"}]}},
    )
    history("other", second, 1_700_000_200, hidden, {"type": "custom-title", "customTitle": "自定义 标题"})
    page = await engine.list_sessions(page=-1, limit=1)
    assert page["items"] == [{"id": first, "title": "首次 提问", "updated_at": 1_700_000_300}]
    assert page["page"] == 0 and page["has_next"] and not page["has_previous"]
    page = await engine.list_sessions(page=99, limit=1)
    assert page["page"] == 1 and not page["has_next"] and page["has_previous"]
    assert page["items"] == [{"id": second, "title": "自定义 标题", "updated_at": 1_700_000_200}]
    argv = engine.build_command(session_id=first, resume=True)
    assert argv[argv.index("--resume") + 1] == str(latest)
    with pytest.raises(ValueError, match="resume path"):
        engine.build_command(session_id=first, resume_target=str(old))
    with latest.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"type": "custom-title", "sessionId": first, "customTitle": "新标题"}) + "\n")
    os.utime(latest, (1_700_000_300, 1_700_000_300))
    assert (await engine.list_sessions())["items"][0]["title"] == "新标题"


async def test_history_skips_unreadable_transcript_and_retries_later(
    config: ClaudeEngineConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = config.data_dir / "projects" / "example"
    folder.mkdir(parents=True)
    blocked, visible = str(uuid4()), str(uuid4())
    for sid in (blocked, visible):
        message = {"sessionId": sid, "type": "user", "message": {"content": "hello"}}
        (folder / f"{sid}.jsonl").write_text(json.dumps(message), encoding="utf-8")
    engine = ClaudeEngine(config)
    original_open = Path.open

    def open_transcript(path: Path, *args: Any, **kwargs: Any) -> IO[Any]:
        if path == folder / f"{blocked}.jsonl":
            raise PermissionError("temporarily locked")
        stream: IO[Any] = original_open(path, *args, **kwargs)
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", open_transcript)
        assert [item["id"] for item in (await engine.list_sessions())["items"]] == [visible]
    assert {item["id"] for item in (await engine.list_sessions())["items"]} == {blocked, visible}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"exit_code": 0}, 0),
        ({"exit_code": 0, "exitCode": 9}, 0),
        ({"exit_code": " -2 ", "exitCode": 0}, -2),
        ({"exitCode": 0}, 0),
        ({"exit_code": None, "exitCode": " 7 "}, 7),
        ({"exit_code": "unknown", "exitCode": 5}, 5),
        ({"exit_code": False}, None),
        ({}, None),
    ],
)
def test_tool_exit_code_keeps_zero_and_prefers_first_valid_spelling(
    fields: dict[str, object], expected: int | None
) -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn")
    tool = {"type": "tool_use", "name": "Bash", "id": "check", "input": {"command": "example"}}
    parser.feed_event({"type": "assistant", "message": {"content": [tool]}})
    block = {"type": "tool_result", "tool_use_id": "check", "content": "done", **fields}
    (activity,) = parser.feed_event({"type": "user", "message": {"content": [block]}})
    assert isinstance(activity, ToolActivityEvent) and activity.exit_code == expected


def test_multi_edit_correlates_paths_and_structured_results_when_tools_finish_out_of_order() -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn")
    edits = [{"path": "b.py"}, {"file_path": "a.py"}, None, {"file_path": " c.py "}]
    tools = [
        {"type": "tool_use", "name": "MultiEdit", "id": "edit", "input": {"file_path": "a.py", "edits": edits}},
        {"type": "tool_use", "name": "Read", "id": "read", "input": {"file_path": "notes.txt"}},
    ]
    started, _ = parser.feed_event({"type": "assistant", "message": {"content": tools}})
    assert isinstance(started, ToolActivityEvent) and started.file_paths == ("a.py", "b.py", "c.py")
    results = [
        {"type": "tool_result", "tool_use_id": "read", "content": {"text": "首行\n尾行"}},
        {
            "type": "tool_result",
            "tool_use_id": "edit",
            "is_error": True,
            "exit_code": " 17 ",
            "content": [
                "修改失败",
                {"type": "image", "data": "ignored"},
                {"text": "冲突"},
                {"type": "text", "content": "b.py"},
            ],
        },
    ]
    read, edit = parser.feed_event({"type": "user", "message": {"content": results}})
    assert isinstance(read, ToolActivityEvent) and read.status == ToolActivityStatus.COMPLETED
    assert read.file_paths == ("notes.txt",) and read.detail == "首行 尾行"
    assert isinstance(edit, ToolActivityEvent) and edit.status == ToolActivityStatus.FAILED
    assert edit.activity_id == started.activity_id and edit.file_paths == started.file_paths
    assert edit.exit_code == 17 and edit.detail == "修改失败 冲突 b.py"


@pytest.mark.parametrize(
    ("content", "detail"),
    [({"状态": "完成"}, '{"状态": "完成"}'), (None, None), ("  \n ", None), ("字" * 450, "字" * 399 + "…")],
)
def test_tool_progress_keeps_unicode_and_limits_preview_size(content: object, detail: str | None) -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn")
    tool = {"type": "tool_use", "name": "mcp__telegram__telegram_file_status", "id": "delivery"}
    parser.feed_event({"type": "assistant", "message": {"content": [tool]}})
    result = {"type": "tool_result", "tool_use_id": "delivery", "content": content}
    (finished,) = parser.feed_event({"type": "user", "message": {"content": [result]}})
    assert isinstance(finished, ToolActivityEvent) and finished.detail == detail


class _Stream:
    """In-memory pipe pair. Only the test or an engine interrupt can end the stream."""

    def __init__(self, *events: dict[str, object]) -> None:
        self.returncode: int | None = None
        self.stdin = Mock(drain=AsyncMock(), is_closing=Mock(return_value=False))
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data((json.dumps(event, ensure_ascii=False) + "\n").encode())

    def finish(self, code: int = 0, stderr: bytes = b"") -> None:
        self.returncode = code
        self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()

    async def wait(self) -> int:
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self.finish(-15)


async def _turn(engine: ClaudeEngine, topic: str = "topic:a") -> TurnRequest:
    session = await engine.create_session(cwd=str(Path.home().resolve()), workspace_key=topic)
    return TurnRequest(session=session, workspace_key=topic, prompt="继续")


async def test_disconnected_engine_refuses_ambient_credentials_before_launch(config: ClaudeEngineConfig) -> None:
    factory = AsyncMock()
    engine = ClaudeEngine(config, process_factory=factory)
    turn = await _turn(engine)
    await engine.apply_endpoint(None, None)
    with pytest.raises(RuntimeError, match="credentials"):
        await engine.run_turn(turn)
    factory.assert_not_awaited()
    assert not engine.has_active_runs() and not list(config.data_dir.glob(".turn-settings-*"))


async def test_compaction_replaces_live_usage_and_resumed_turn_keeps_window_not_bill(
    config: ClaudeEngineConfig,
) -> None:
    first = _Stream(
        {"type": "system", "subtype": "init", "model": "main", "context_window": " 100000 "},
        {"type": "assistant", "message": {"usage": {"input_tokens": 91000}}},
        {
            "type": "system",
            "subtype": "compact_boundary",
            "message": "已压缩",
            "usage": {"input_tokens": " 800 ", "output_tokens": 20.0, "cache_read_input_tokens": "unknown"},
        },
        {
            "type": "result",
            "result": "完成",
            "total_cost_usd": " 0.125 ",
            "model_usage": {
                "main": {"contextWindow": "invalid"},
                "unavailable": None,
                "large": {"context_window": "200000"},
                "small": {"contextWindow": 32000},
            },
            "usage": {"input_tokens": 320000, "output_tokens": 400},
        },
    )
    second = _Stream(
        {"type": "assistant", "message": {"usage": {"input_tokens": 42, "cache_creation_input_tokens": -5}}},
        {"type": "result", "result": "继续完成", "total_cost_usd": "unavailable"},
    )
    first.finish()
    second.finish()
    factory = AsyncMock(side_effect=[first, second])
    engine = ClaudeEngine(config, process_factory=factory)
    turn = await _turn(engine)
    events: list[AgentEvent] = []
    result = await engine.run_turn(turn, on_event=events.append)
    (boundary,) = [event for event in events if isinstance(event, CompactEvent)]
    assert boundary.detail == "已压缩"
    assert boundary.usage == TokenUsage(input_tokens=800, output_tokens=20, context_window=100000)
    assert result.usage == TokenUsage(
        input_tokens=320000, output_tokens=400, context_window=200000, total_cost_usd=0.125
    )
    assert [e.usage for e in events if isinstance(e, UsageEvent) and e.is_cumulative] == [result.usage]
    report = await engine.compact(turn.session.session_id)
    assert (
        report.usage
        == result.context_usage
        == TokenUsage(input_tokens=800, output_tokens=20, context_window=200000, total_cost_usd=0.125)
    )
    assert "820 / 200,000" in report.detail
    followup = await engine.run_turn(turn)
    argv = factory.await_args_list[-1].args
    assert argv[argv.index("--resume") + 1] == turn.session.session_id
    assert followup.usage == followup.context_usage == TokenUsage(input_tokens=42, context_window=200000)
    assert engine.latest_usage(turn.session.session_id) == followup.context_usage


@pytest.mark.parametrize(("code", "reason"), [(0, "without emitting a result"), (23, "code 23")])
async def test_turn_preserves_partial_output_but_does_not_resume_after_failure(
    config: ClaudeEngineConfig, code: int, reason: str
) -> None:
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "部分输出"}}
    failed = _Stream({"type": "stream_event", "event": delta})
    if code:
        failed.stdout.feed_data(b'{"type":"result","subtype":"success"}\n')
    failed.finish(code)
    retry = _Stream({"type": "result", "result": "ok"})
    retry.finish()
    factory = AsyncMock(side_effect=[failed, retry])
    engine = ClaudeEngine(config, process_factory=factory)
    turn = await _turn(engine)
    events: list[AgentEvent] = []
    result = await engine.run_turn(turn, on_event=events.append)
    assert result.status == TurnStatus.FAILED and result.error and reason in result.error
    assert result.final_text == "部分输出"
    assert [e.result for e in events if isinstance(e, TurnCompletedEvent)] == [result]
    assert (await engine.run_turn(turn)).status == TurnStatus.COMPLETED
    assert "--session-id" in factory.await_args_list[-1].args and "--resume" not in factory.await_args_list[-1].args
    assert not engine.has_active_runs() and not list(config.data_dir.glob(".turn-settings-*"))


async def test_reported_failure_keeps_measured_usage_without_inventing_a_context_limit(
    config: ClaudeEngineConfig,
) -> None:
    child = _Stream(
        {"type": "assistant", "message": {"usage": {"input_tokens": "1600", "output_tokens": "  "}}},
        {"type": "result", "is_error": True, "subtype": "error_max_turns"},
    )
    child.finish(0, stderr=b"generic diagnostic")
    factory = AsyncMock(return_value=child)
    engine = ClaudeEngine(config, process_factory=factory)
    turn = await _turn(engine)
    result = await engine.run_turn(turn)
    assert result.status == TurnStatus.FAILED and result.error == "error_max_turns"
    report = await engine.compact(turn.session.session_id)
    assert report.usage == TokenUsage(input_tokens=1600)
    assert "1,600 tokens" in report.detail and "1,600 /" not in report.detail
    factory.assert_awaited_once()


def _progress(text: str) -> dict[str, object]:
    return {
        "type": "assistant",
        "message": {"usage": {"input_tokens": 80}, "content": [{"type": "text", "text": text}]},
    }


@pytest.mark.parametrize("source", ["errors", "result", "subtype"])
async def test_error_callback_and_failed_reply_do_not_echo_endpoint_credentials(
    config: ClaudeEngineConfig, source: str
) -> None:
    configured = "synthetic-configured"
    override = "opaque.turn.value"
    header = "opaque-header-value"
    diagnostic = f"denied {configured} and {override}, Authorization: Bearer {header}"
    terminal: dict[str, object] = {"type": "result", "is_error": True, "subtype": "error_during_execution"}
    terminal[source] = [diagnostic, "retry later"] if source == "errors" else diagnostic
    child = _Stream(_progress("partial"), terminal)
    child.finish(1)
    engine = ClaudeEngine(config, process_factory=AsyncMock(return_value=child))
    turn = await _turn(engine)
    request = TurnRequest(
        turn.session,
        turn.prompt,
        turn.workspace_key,
        metadata={"endpoint": {"base_url": PROBE_URL, "api_key": override, "auth": "bearer"}},
    )
    events: list[AgentEvent] = []
    result = await engine.run_turn(request, on_event=events.append)
    (error,) = [e for e in events if isinstance(e, ErrorEvent)]
    assert error.message and error.severity == ErrorSeverity.ERROR and not error.recoverable
    assert error.session_id == turn.session.session_id and error.turn_id == result.turn_id
    if source != "subtype":
        assert error.code == "error_during_execution"
    for secret in (configured, override, header):
        assert secret not in repr(error)
        assert secret not in repr(result)
    assert result.status == TurnStatus.FAILED and result.final_text == "partial"
    assert result.error and "denied" in result.error and "[REDACTED]" in result.error
    if source == "errors":
        assert "retry later" in result.error
    assert [e.result for e in events if isinstance(e, TurnCompletedEvent)] == [result]


async def test_topic_steer_and_stop_ignore_stale_turns_and_leave_other_topic_running(
    config: ClaudeEngineConfig,
) -> None:
    first, second = _Stream(_progress("A")), _Stream(_progress("B"))
    factory = AsyncMock(side_effect=[first, second])
    engine = ClaudeEngine(config, process_factory=factory)
    a, b = await _turn(engine), await _turn(engine, "topic:b")
    progress: asyncio.Queue[TextDeltaEvent] = asyncio.Queue()

    def observe(event: AgentEvent) -> None:
        if isinstance(event, TextDeltaEvent):
            progress.put_nowait(event)

    tasks = []
    try:
        for turn in (a, b):
            tasks.append(asyncio.create_task(engine.run_turn(turn, on_event=observe)))
            current = await asyncio.wait_for(progress.get(), 5)
            assert current.session_id == turn.session.session_id
        assert current.turn_id
        absent = await engine.steer(SteerRequest("topic:other", "", "无目标"))
        assert absent.outcome == SteerOutcome.NO_ACTIVE_TURN
        stale = await engine.steer(SteerRequest(b.workspace_key, b.session.session_id, "过期", turn_id="old"))
        assert stale.outcome == SteerOutcome.NO_ACTIVE_TURN and stale.can_queue and not stale.can_interrupt_and_rerun
        assert not await engine.interrupt(b.workspace_key, turn_id="old")
        sent = await engine.steer(SteerRequest(b.workspace_key, "", "只改 B"))
        assert sent.outcome == SteerOutcome.INJECTED and sent.session_id == b.session.session_id
        assert second.stdin.write.call_count == 2
        assert json.loads(second.stdin.write.call_args.args[0])["message"]["content"] == [
            {"type": "text", "text": "只改 B"}
        ]
        assert await engine.interrupt(b.workspace_key, turn_id=current.turn_id)
        stopped = await asyncio.wait_for(tasks[1], 5)
        assert stopped.status == TurnStatus.INTERRUPTED and stopped.final_text == "B"
        second.stdin.close.assert_called_once_with()
        first.stdin.write.assert_called_once()
        first.stdin.close.assert_not_called()
        assert engine.has_active_runs() and first.returncode is None
        first.stdout.feed_data(b'{"type":"result","result":"done"}\n')
        first.finish()
        assert (await asyncio.wait_for(tasks[0], 5)).status == TurnStatus.COMPLETED
        assert not engine.has_active_runs()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("group_denied", [False, True])
async def test_cancelled_stream_reaps_stubborn_process_group_or_falls_back_to_child(
    config: ClaudeEngineConfig, monkeypatch: pytest.MonkeyPatch, group_denied: bool
) -> None:
    # Replace the entire signal boundary before simulating an asyncio process, even on POSIX.
    kill_group = Mock(side_effect=PermissionError if group_denied else None)
    monkeypatch.setattr(claude_ops, "os", SimpleNamespace(name="posix", killpg=kill_group))
    monkeypatch.setattr(claude_ops, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9))
    pipes = _Stream(_progress("草稿"))
    child = Mock(spec=asyncio.subprocess.Process, pid=2**40, returncode=None)
    child.stdin, child.stdout, child.stderr = pipes.stdin, pipes.stdout, pipes.stderr
    child.wait.side_effect = [asyncio.TimeoutError, -9]
    engine = ClaudeEngine(config, process_factory=AsyncMock(return_value=child))
    ready = asyncio.Event()
    events: list[AgentEvent] = []

    def observe(event: AgentEvent) -> None:
        events.append(event)
        if isinstance(event, TextDeltaEvent):
            ready.set()

    task = asyncio.create_task(engine.run_turn(await _turn(engine), on_event=observe))
    try:
        await asyncio.wait_for(ready.wait(), 5)
    finally:
        task.cancel()
        (outcome,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert task.cancelled() and isinstance(outcome, asyncio.CancelledError)
    assert kill_group.call_args_list == [call(child.pid, 15), call(child.pid, 9)]
    assert child.terminate.call_count == child.kill.call_count == int(group_denied)
    assert child.wait.await_count == 2
    child.stdin.close.assert_called_once_with()
    assert not any(isinstance(event, TurnCompletedEvent) for event in events)
    assert not engine.has_active_runs() and not list(config.data_dir.glob(".turn-settings-*"))


@pytest.mark.parametrize("by_session", [True, False], ids=["session", "workspace"])
@pytest.mark.parametrize("current", [False, True], ids=["previous-turn", "current-turn"])
async def test_goal_interrupt_must_match_live_turn_even_when_completion_marker_has_arrived(
    config: ClaudeEngineConfig, by_session: bool, current: bool
) -> None:
    first = _Stream({"type": "result", "result": "working"})
    first.finish()
    second = _Stream({"type": "result", "result": "done [GOAL_COMPLETE]", "usage": {"input_tokens": 12}})
    engine = ClaudeEngine(config, process_factory=AsyncMock(side_effect=[first, second]))
    turn = await _turn(engine)
    previous_id: str | None = None
    acknowledgements: list[bool] = []

    async def stop(event: AgentEvent) -> None:
        nonlocal previous_id
        if isinstance(event, GoalStateEvent) and event.status == GoalStatus.ACTIVE:
            previous_id = event.turn_id
        if isinstance(event, UsageEvent) and event.is_cumulative:
            assert previous_id and event.turn_id and previous_id != event.turn_id
            stopped = await engine.interrupt(
                turn.workspace_key,
                session_id=event.session_id if by_session else None,
                turn_id=event.turn_id if current else previous_id,
            )
            acknowledgements.append(stopped)
            if second.returncode is None:
                second.finish()

    result = await asyncio.wait_for(engine.run_goal(turn, on_event=stop), 5)
    assert result.final_text == "done [GOAL_COMPLETE]"
    assert result.goal_status == (GoalStatus.PAUSED if current else GoalStatus.COMPLETED)
    assert result.status == (TurnStatus.INTERRUPTED if current else TurnStatus.COMPLETED)
    assert acknowledgements == [current]
    assert second.returncode == (-15 if current else 0)
    assert result.metadata["turns_completed"] == (1 if current else 2)


@pytest.mark.parametrize("targeted", [True, False], ids=["stale-id", "stop-goal"])
async def test_only_an_unqualified_stop_can_pause_a_goal_before_its_first_turn(
    config: ClaudeEngineConfig, targeted: bool
) -> None:
    child = _Stream({"type": "result", "result": "finished [GOAL_COMPLETE]"})
    child.finish()
    factory = AsyncMock(return_value=child)
    engine = ClaudeEngine(config, process_factory=factory)
    turn = await _turn(engine)
    acknowledgements: list[bool] = []

    async def stop(event: AgentEvent) -> None:
        if isinstance(event, GoalStateEvent) and event.status == GoalStatus.ACTIVE:
            acknowledgements.append(
                await engine.interrupt(
                    turn.workspace_key, session_id=event.session_id, turn_id="expired" if targeted else None
                )
            )

    result = await engine.run_goal(turn, on_event=stop)
    assert acknowledgements == [not targeted]
    assert result.goal_status == (GoalStatus.COMPLETED if targeted else GoalStatus.PAUSED)
    assert factory.await_count == int(targeted)


@pytest.mark.parametrize("control", ["pause", "clear"])
async def test_goal_control_during_stream_stops_continuation_and_persists_partial_usage(
    config: ClaudeEngineConfig, tmp_path: Path, control: str
) -> None:
    child = _Stream(_progress("阶段成果"))
    factory = AsyncMock(return_value=child)
    expected = GoalStatus.PAUSED if control == "pause" else GoalStatus.CLEARED
    async with StorageDB(tmp_path / "goals.sqlite") as db:
        store = GoalStore(db)
        engine = ClaudeEngine(config, process_factory=factory, goal_store=store)
        turn = await _turn(engine)
        goal = GoalSpec(objective="生成报告", goal_id="report", token_budget=1000, max_turns=3)
        request = TurnRequest(session=turn.session, workspace_key=turn.workspace_key, prompt=turn.prompt, goal=goal)
        events: list[AgentEvent] = []

        async def observe(event: AgentEvent) -> None:
            events.append(event)
            if isinstance(event, TextDeltaEvent):
                stop = engine.pause_goal if control == "pause" else engine.clear_goal
                ack = await stop(event.session_id)
                assert ack.status == expected and ack.goal_id == goal.goal_id and ack.objective == goal.objective

        result = await asyncio.wait_for(engine.run_goal(request, on_event=observe), 5)
        assert result.status == TurnStatus.INTERRUPTED and result.goal_status == expected
        assert result.final_text == "阶段成果" and result.usage and result.usage.effective_total_tokens == 80
        assert [e.status for e in events if isinstance(e, GoalStateEvent)] == [GoalStatus.ACTIVE, expected]
        assert [e.result for e in events if isinstance(e, TurnCompletedEvent)] == [result]
        record = await store.aget_goal("report")
        assert record and record.status == expected.value and record.last_turn_id == result.turn_id
        assert record.tokens_used == 80 and record.turns_completed == 0
        factory.assert_awaited_once()
        assert child.returncode == -15 and not engine.has_active_runs()
        assert not list(config.data_dir.glob(".turn-settings-*"))


async def test_workspace_stop_retains_paused_goal_until_cleared_without_database(config: ClaudeEngineConfig) -> None:
    child = _Stream(_progress("草稿"))
    engine = ClaudeEngine(config, process_factory=AsyncMock(return_value=child))
    turn = await _turn(engine)

    async def stop(event: AgentEvent) -> None:
        if isinstance(event, TextDeltaEvent):
            assert not await engine.interrupt("other-topic")
            assert await engine.interrupt(turn.workspace_key)

    result = await asyncio.wait_for(engine.run_goal(turn, on_event=stop), 5)
    assert result.goal_status == GoalStatus.PAUSED
    paused = await engine.pause_goal(turn.session.session_id)
    cleared = await engine.clear_goal(turn.session.session_id)
    assert paused.status == GoalStatus.PAUSED and cleared.status == GoalStatus.CLEARED
    assert paused.goal_id == cleared.goal_id == result.metadata["goal_id"]
    assert paused.turn_id == cleared.turn_id == result.turn_id
    assert paused.tokens_used == cleared.tokens_used == 80
    assert (await engine.pause_goal(turn.session.session_id)).goal_id is None
    assert (await engine.clear_goal(turn.session.session_id)).goal_id is None
