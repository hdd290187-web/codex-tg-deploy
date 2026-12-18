"""Comprehensive unit and protocol-replay tests for ClaudeEngine (Claude Code 2.1.332)."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from codex_tg.config_defaults import (
    CLAUDE_BASELINE_VERSION,
    CLAUDE_EFFORT_LEVELS,
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
)
from codex_tg.engine.claude import (
    GOAL_BLOCKED_MARKER,
    GOAL_COMPLETE_MARKER,
    ClaudeEngine,
    ClaudeEngineConfig,
    ClaudeStreamParser,
)
from codex_tg.engine.protocol import (
    AgentEngine,
    AgentEvent,
    AttachmentRef,
    CompactEvent,
    CompactOutcome,
    ErrorEvent,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    PlanStepEvent,
    PlanStepStatus,
    SteerOutcome,
    SteerRequest,
    SubAgentEvent,
    SubAgentStatus,
    TextDeltaEvent,
    TokenUsage,
    ToolActivityEvent,
    ToolActivityKind,
    ToolActivityStatus,
    TurnCompletedEvent,
    TurnRequest,
    TurnStatus,
    UsageEvent,
)
from codex_tg.storage.db import StorageDB
from codex_tg.storage.goals import GoalStore


@pytest.fixture(autouse=True)
def isolate_workspaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("CODEX_TG_EXECUTION_MODE", raising=False)


class FakeStdin:
    """In-memory async stdin double capturing NDJSON frames written by ClaudeEngine."""

    def __init__(
        self,
        *,
        fail_on_write_index: int | None = None,
        fail_error: type[BaseException] = BrokenPipeError,
        initially_closing: bool = False,
    ) -> None:
        self.writes: list[bytes] = []
        self.frames: list[dict[str, Any]] = []
        self.closed: bool = initially_closing
        self._fail_on_write_index = fail_on_write_index
        self._fail_error = fail_error
        self.write_event: asyncio.Event = asyncio.Event()
        self.on_frame: list[asyncio.Event] = []

    def write(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError("stdin already closed")
        idx = len(self.writes)
        if self._fail_on_write_index is not None and idx >= self._fail_on_write_index:
            raise self._fail_error("simulated broken pipe")
        self.writes.append(data)
        for line in data.decode("utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped:
                self.frames.append(json.loads(stripped))
        self.write_event.set()
        for waiter in self.on_frame:
            waiter.set()

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed


class FakeStreamReader:
    """Async line/chunk stream double backed by an asyncio.Queue."""

    def __init__(self, initial_lines: Sequence[bytes | str] = ()) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._closed: bool = False
        for item in initial_lines:
            raw = item if isinstance(item, bytes) else (item + "\n").encode("utf-8")
            self._queue.put_nowait(raw)

    def feed_line(self, line: bytes | str) -> None:
        if self._closed:
            return
        raw = line if isinstance(line, bytes) else (line + "\n").encode("utf-8")
        self._queue.put_nowait(raw)

    def feed_json(self, obj: Mapping[str, Any]) -> None:
        self.feed_line(json.dumps(dict(obj), ensure_ascii=False))

    def feed_eof(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(None)

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iter_lines()

    async def _iter_lines(self) -> AsyncIterator[bytes]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def read(self, n: int = -1) -> bytes:
        _ = n
        item = await self._queue.get()
        if item is None:
            return b""
        return item


class FakeSubprocess:
    """Asyncio subprocess double supporting live streaming, steer, and termination."""

    def __init__(
        self,
        *,
        pid: int = 4242,
        returncode: int = 0,
        stdout_lines: Sequence[bytes | str] = (),
        stderr_bytes: bytes = b"",
        auto_eof: bool = True,
        stdin: FakeStdin | None = None,
        version_stdout: bytes = b"",
    ) -> None:
        self._pid = pid
        self._final_returncode = returncode
        self._returncode: int | None = None
        self._done = asyncio.Event()
        self._stdin = stdin if stdin is not None else FakeStdin()
        self._stdout = FakeStreamReader(stdout_lines)
        self._stderr = FakeStreamReader([stderr_bytes] if stderr_bytes else ())
        self._version_stdout = version_stdout
        self.terminated: bool = False
        self.killed: bool = False
        if auto_eof:
            self._stdout.feed_eof()
            self._stderr.feed_eof()
            self._returncode = returncode
            self._done.set()

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def stdin(self) -> FakeStdin | None:
        return self._stdin

    @property
    def stdout(self) -> FakeStreamReader | None:
        return self._stdout

    @property
    def stderr(self) -> FakeStreamReader | None:
        return self._stderr

    def finish(self, returncode: int | None = None) -> None:
        if returncode is not None:
            self._final_returncode = returncode
        self._returncode = self._final_returncode
        self._stdout.feed_eof()
        self._stderr.feed_eof()
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return self._returncode if self._returncode is not None else 0

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        _ = input
        if self._returncode is None:
            self._returncode = self._final_returncode
            self._done.set()
        return self._version_stdout, b""

    def terminate(self) -> None:
        self.terminated = True
        if self._returncode is None:
            self._returncode = -15
        self._stdout.feed_eof()
        self._stderr.feed_eof()
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        if self._returncode is None:
            self._returncode = -9
        self._stdout.feed_eof()
        self._stderr.feed_eof()
        self._done.set()


def _make_ndjson(events: Sequence[Mapping[str, Any]]) -> list[str]:
    return [json.dumps(dict(ev), ensure_ascii=False) for ev in events]


def _make_turn_events(
    session_id: str,
    *,
    final_text: str,
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read: int = 500,
    cache_create: int = 100,
    cost_usd: float = 0.015,
    context_window: int = 200_000,
    model: str = "claude-sonnet-4-6",
) -> list[dict[str, Any]]:
    return [
        {
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": model,
            "tools": ["Bash", "Read", "Edit", "TodoWrite", "Agent"],
        },
        {
            "type": "assistant",
            "message": {
                "model": model,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_create,
                },
                "content": [{"type": "text", "text": final_text}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": session_id,
            "result": final_text,
            "total_cost_usd": cost_usd,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
            "modelUsage": {
                model: {"contextWindow": context_window},
            },
        },
    ]


# ---------------------------------------------------------------------------
# 1. Protocol contract, capabilities, build_command(), build_environment()
# ---------------------------------------------------------------------------


def test_compaction_records_only_confirmed_main_session_usage() -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn", context_window=200_000)
    parser.feed_event({"type": "assistant", "message": {"usage": {"input_tokens": 120_000}}})
    for subtype in ("compact_pending", "compact_failed"):
        assert not parser.feed_event({"type": "system", "subtype": subtype})
    event = {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"postTokens": 0}}
    assert not parser.feed_event({**event, "parent_tool_use_id": "agent"})
    assert parser.latest_usage and parser.latest_usage.input_tokens == 120_000
    boundary = parser.feed_event(event)
    assert len(boundary) == 1 and isinstance(boundary[0], CompactEvent)
    assert parser.latest_usage == boundary[0].usage == TokenUsage(total_tokens=0, context_window=200_000)
    assert not parser.feed_event({
        "type": "stream_event",
        "parent_tool_use_id": "agent",
        "event": {"type": "message_delta", "usage": {"output_tokens": 500}},
    })


def test_claude_billing_without_usage_sample_is_not_live_context() -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn", context_window=200_000)
    events = parser.feed_event({"type": "result", "usage": {"input_tokens": 500_000}})
    assert parser.latest_usage is None
    assert parser.final_usage and parser.final_usage.input_tokens == 500_000
    assert len(events) == 1 and isinstance(events[0], UsageEvent) and events[0].is_cumulative


def test_claude_duplicate_usage_and_compact_events_do_not_replay_old_context() -> None:
    parser = ClaudeStreamParser(session_id="session", turn_id="turn", context_window=200_000)
    usage = {"input_tokens": 12_000, "output_tokens": 300}
    start = {"type": "message_start", "message": {"usage": usage}}
    assert len(parser.feed_event({"type": "stream_event", "event": start})) == 1
    assert not parser.feed_event({"type": "assistant", "message": {"usage": usage}})
    boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "compact-1"}
    assert len(parser.feed_event(boundary)) == 1
    assert parser.latest_usage is None
    parser.feed_event({"type": "assistant", "message": {"usage": {"input_tokens": 100}}})
    assert not parser.feed_event(boundary)
    assert parser.latest_usage == TokenUsage(input_tokens=100, context_window=200_000)
    assert not parser.feed_event({
        "type": "result",
        "parent_tool_use_id": "agent",
        "usage": {"input_tokens": 900_000},
    })
    assert not parser.got_result
    result = parser.feed_event({"type": "result", "usage": {"input_tokens": 12_100}})
    assert len(result) == 1 and isinstance(result[0], UsageEvent) and result[0].is_cumulative


def test_protocol_compliance_and_capabilities(tmp_path: Path) -> None:
    engine = ClaudeEngine(ClaudeEngineConfig(command="/usr/local/bin/claude", data_dir=tmp_path))
    typed_engine: AgentEngine = engine

    assert isinstance(engine, AgentEngine)
    assert typed_engine.engine_id == "claude"

    caps = typed_engine.capabilities
    assert caps.engine_id == "claude"
    assert caps.display_name == "Claude Code"
    assert caps.baseline_version == CLAUDE_BASELINE_VERSION
    assert caps.supports_native_goal is False
    assert caps.supports_live_steer is True
    assert caps.supports_native_compact is False
    assert caps.supports_auto_compact is True
    assert caps.supports_subagent_tracking is True
    assert caps.supports_plan_steps is True
    assert caps.supports_websockets is False
    assert caps.supports_mcp is True
    assert caps.supported_efforts == CLAUDE_EFFORT_LEVELS
    assert "xhigh" in caps.supported_efforts
    assert "max" in caps.supported_efforts


def test_build_command_flags_efforts_autocompact_and_isolated_mcp(
    tmp_path: Path,
) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "model": DEFAULT_CLAUDE_MODEL,
                "effortLevel": DEFAULT_CLAUDE_EFFORT,
                "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]},
                "mcpServers": {
                    "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]}
                },
            }
        ),
        encoding="utf-8",
    )
    delivery_mcp = {"command": "python3", "args": ["-m", "codex_tg.delivery_mcp"]}
    cfg = ClaudeEngineConfig(
        command="/opt/codex-tg/claude/current",
        data_dir=tmp_path,
        delivery_mcp=delivery_mcp,
        auto_compact=True,
        auto_compact_threshold="auto",
        forward_subagent_text=True,
    )
    engine = ClaudeEngine(cfg)
    sid = "11111111-1111-4111-8111-111111111111"

    # All 5 effort tiers must be accepted, including xhigh & max.
    for effort in ("low", "medium", "high", "xhigh", "max"):
        cmd = engine.build_command(
            session_id=sid,
            model="claude-opus-4-6",
            effort=effort,
            developer_instructions="Use concise Chinese replies.",
        )
        assert cmd[0] == "/opt/codex-tg/claude/current"
        assert "-p" in cmd
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"
        assert cmd[cmd.index("--input-format") + 1] == "stream-json"
        assert "--verbose" in cmd
        assert "--include-partial-messages" in cmd
        assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
        assert cmd[cmd.index("--permission-prompts") + 1] == "none"
        assert "--restricted" in cmd
        assert "--dangerously-skip-permissions" not in cmd
        assert "Bash" not in cmd[cmd.index("--tools") + 1]
        assert cmd[cmd.index("--effort") + 1] == effort
        assert cmd[cmd.index("--model") + 1] == "claude-opus-4-6"
        assert "--autocompact" in cmd
        # The CLI requires a threshold argument, even for auto.
        ac_idx = cmd.index("--autocompact")
        assert cmd[ac_idx + 1] == "auto"
        assert "--forward-subagent-text" in cmd
        assert cmd[cmd.index("--session-id") + 1] == sid
        assert cmd[cmd.index("--append-system-prompt") + 1] == "Use concise Chinese replies."

        # The gateway alone supplies the delivery MCP.
        mcp_raw = cmd[cmd.index("--mcp-config") + 1]
        mcp_obj = json.loads(mcp_raw)
        assert "github" not in mcp_obj["mcpServers"]
        assert mcp_obj["mcpServers"]["telegram"] == delivery_mcp
        assert "--strict-mcp-config" in cmd

        # --restricted already ignores project and user settings.
        assert "--setting-sources" not in cmd
        assert not any(arg.startswith("--setting-sources") for arg in cmd)

    # Reject invalid efforts and forbidden --setting-sources extra arg.
    for bad_effort in ("", "none", "ultra", "--danger", "high extra"):
        with pytest.raises(ValueError, match="effort"):
            engine.build_command(session_id=sid, effort=bad_effort)

    with pytest.raises(ValueError, match="--setting-sources"):
        engine.build_command(session_id=sid, extra_args=("--setting-sources", ""))


def test_build_command_custom_autocompact_thresholds_and_resume(tmp_path: Path) -> None:
    sid = "22222222-2222-4222-8222-222222222222"
    cfg_pct = ClaudeEngineConfig(
        command="/usr/bin/claude",
        data_dir=tmp_path,
        auto_compact=True,
        auto_compact_threshold="80%",
        forward_subagent_text=False,
    )
    engine_pct = ClaudeEngine(cfg_pct)
    cmd_pct = engine_pct.build_command(session_id=sid)
    assert cmd_pct[cmd_pct.index("--autocompact") + 1] == "auto"
    assert engine_pct.build_environment()["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "80"
    assert "--forward-subagent-text" not in cmd_pct
    env_pct = engine_pct.build_environment()
    assert env_pct["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "80"

    cfg_tokens = ClaudeEngineConfig(
        command="/usr/bin/claude",
        data_dir=tmp_path,
        auto_compact=True,
        auto_compact_threshold=150000,
    )
    engine_tokens = ClaudeEngine(cfg_tokens)
    cmd_tokens = engine_tokens.build_command(session_id=sid)
    assert cmd_tokens[cmd_tokens.index("--autocompact") + 1] == "150000"
    env_tokens = engine_tokens.build_environment()
    assert "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" not in env_tokens

    cfg_off = ClaudeEngineConfig(
        command="/usr/bin/claude",
        data_dir=tmp_path,
        auto_compact=False,
    )
    engine_off = ClaudeEngine(cfg_off)
    cmd_off = engine_off.build_command(session_id=sid)
    assert "--autocompact" not in cmd_off

    # Disk session JSONL triggers --resume <path>.
    project_dir = tmp_path / "projects" / "demo-proj"
    project_dir.mkdir(parents=True)
    session_file = project_dir / f"{sid}.jsonl"
    session_file.write_text("{}\n", encoding="utf-8")
    cmd_resume = engine_pct.build_command(session_id=sid)
    assert cmd_resume[cmd_resume.index("--resume") + 1] == str(session_file)
    assert "--session-id" not in cmd_resume


def test_build_environment_auth_modes_and_checkpointing(tmp_path: Path) -> None:
    fake_api_key = "sk-ant-" + "t" * 36
    cfg = ClaudeEngineConfig(
        command="/usr/bin/claude",
        data_dir=tmp_path,
        endpoint_base_url="https://relay.example.com/anthropic",
        endpoint_api_key=fake_api_key,
        endpoint_auth="api_key",
    )
    engine = ClaudeEngine(cfg)
    env_key = engine.build_environment(settings={"fileCheckpointingEnabled": True})
    assert env_key["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    assert env_key["ANTHROPIC_BASE_URL"] == "https://relay.example.com/anthropic"
    assert env_key["ANTHROPIC_API_KEY"] == fake_api_key
    assert "ANTHROPIC_AUTH_TOKEN" not in env_key
    assert "IS_SANDBOX" not in env_key
    assert env_key["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] == "true"

    env_bearer = engine.build_environment(endpoint_auth="bearer")
    assert env_bearer["ANTHROPIC_AUTH_TOKEN"] == fake_api_key
    assert "ANTHROPIC_API_KEY" not in env_bearer


async def test_start_and_health_check_with_fake_process_factory(tmp_path: Path) -> None:
    seen_args: list[tuple[str, ...]] = []

    async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = kwargs
        seen_args.append(args)
        return FakeSubprocess(version_stdout=b"2.1.332 (Claude Code)\n")

    engine = ClaudeEngine(
        ClaudeEngineConfig(command="/opt/claude/bin/claude", data_dir=tmp_path),
        process_factory=fake_factory,
    )
    await engine.start()
    health = await engine.health_check()

    assert health.healthy is True
    assert health.version == "2.1.332 (Claude Code)"
    assert seen_args[-1] == ("/opt/claude/bin/claude", "--version")
    await engine.close()


# ---------------------------------------------------------------------------
# 2. Full stream-json event parser & async run_turn replay
# ---------------------------------------------------------------------------


async def test_full_stream_json_replay_events_subagents_tools_and_usage(
    tmp_path: Path,
) -> None:
    sid = "33333333-3333-4333-8333-333333333333"
    sample_png = tmp_path / "shot.png"
    sample_png.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    sample_doc = tmp_path / "notes.txt"
    sample_doc.write_text("hello", encoding="utf-8")

    replay_records: list[dict[str, Any]] = [
        # 1. system.init + system.compact_boundary
        {
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": "claude-opus-4-6",
            "tools": ["Bash", "Edit", "Read", "WebSearch", "TodoWrite", "Agent"],
        },
        {
            "type": "system",
            "subtype": "compact_boundary",
            "compactMetadata": {"trigger": "auto", "pre_tokens": 162000, "post_tokens": 24000},
        },
        # 2. stream_event: message_start usage + thinking_delta + main text_delta + message_delta usage
        {
            "type": "stream_event",
            "event": {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 10,
                        "cache_read_input_tokens": 8000,
                        "cache_creation_input_tokens": 400,
                    }
                },
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "Checking repository layout..."},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "开始"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "分析。"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "message_delta",
                "usage": {"output_tokens": 55},
            },
        },
        # 3. assistant message with usage + TodoWrite + TaskCreate/TaskUpdate + Agent + concrete tools
        {
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-6",
                "usage": {
                    "input_tokens": 1500,
                    "output_tokens": 350,
                    "cache_read_input_tokens": 9000,
                    "cache_creation_input_tokens": 600,
                },
                "content": [
                    {"type": "text", "text": "开始分析。"},
                    {
                        "type": "tool_use",
                        "id": "toolu_todo_1",
                        "name": "TodoWrite",
                        "input": {
                            "todos": [
                                {"id": "t1", "content": "Inspect codebase", "status": "completed"},
                                {
                                    "id": "t2",
                                    "content": "Patch claude engine",
                                    "status": "in_progress",
                                    "activeForm": "Patching claude.py",
                                },
                                {"id": "t3", "content": "Run pytest", "status": "pending"},
                                {"id": "t4", "content": "Deploy prod", "status": "blocked"},
                            ]
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_agent_1",
                        "name": "Agent",
                        "input": {
                            "description": "Audit auth module",
                            "subagent_type": "Explore",
                            "model": "haiku",
                            "prompt": "Find all token verification paths.",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_agent_fail",
                        "name": "Agent",
                        "input": {
                            "description": "Run flaky probe",
                            "subagent_type": "general-purpose",
                            "prompt": "Try connecting to offline endpoint.",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_bash_1",
                        "name": "Bash",
                        "input": {"command": "pytest -q", "description": "Run test suite"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_edit_1",
                        "name": "Edit",
                        "input": {"file_path": "/repo/app.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_read_1",
                        "name": "Read",
                        "input": {"file_path": "/repo/README.md"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_web_1",
                        "name": "WebSearch",
                        "input": {"query": "Claude Code 2.1.332 stream-json"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_mcp_1",
                        "name": "mcp__telegram__telegram_send_file",
                        "input": {"path": "/tmp/report.pdf", "caption": "Final report"},
                    },
                ],
            },
        },
        # 4. Forwarded sub-agent stream_event text + assistant text + nested tool_use under parent_tool_use_id
        {
            "type": "stream_event",
            "parent_tool_use_id": "toolu_agent_1",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Subagent scanning auth.py..."},
            },
        },
        {
            "type": "assistant",
            "parent_tool_use_id": "toolu_agent_1",
            "message": {
                "usage": {"input_tokens": 100, "output_tokens": 20},
                "content": [
                    {"type": "text", "text": "Found 2 JWT checks."},
                    {
                        "type": "tool_use",
                        "id": "toolu_sub_grep",
                        "name": "Grep",
                        "input": {"pattern": "verify_jwt", "path": "/repo/auth"},
                    },
                ],
            },
        },
        # 5. TaskCreate & TaskUpdate incremental plan updates
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_tc_1",
                        "name": "TaskCreate",
                        "input": {"taskId": "task-99", "subject": "Verify final report"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_tu_1",
                        "name": "TaskUpdate",
                        "input": {"taskId": "task-99", "status": "completed"},
                    },
                ]
            },
        },
        # 6. user tool_result blocks completing tools and sub-agents (success & error)
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_sub_grep",
                        "content": "auth/jwt.py:42",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_agent_1",
                        "content": "Auth audit succeeded with zero issues.",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_agent_fail",
                        "content": "Connection refused",
                        "is_error": True,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bash_1",
                        "content": "12 passed",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_edit_1",
                        "content": "File updated",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_read_1",
                        "content": "# Readme",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_web_1",
                        "content": "3 results found",
                        "is_error": False,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_mcp_1",
                        "content": "Sent report.pdf",
                        "is_error": False,
                    },
                ]
            },
        },
        # 7. Final result with total_cost_usd + modelUsage.contextWindow
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "result": "全部审计与修复已完成。",
            "total_cost_usd": 0.1234,
            "usage": {
                "input_tokens": 2000,
                "output_tokens": 500,
                "cache_read_input_tokens": 12000,
                "cache_creation_input_tokens": 1000,
            },
            "modelUsage": {
                "claude-opus-4-6": {"contextWindow": 200000},
                "claude-haiku-4-5": {"contextWindow": 100000},
            },
        },
    ]

    fake_proc = FakeSubprocess(stdout_lines=_make_ndjson(replay_records))
    spawned_cmds: list[tuple[str, ...]] = []

    async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = kwargs
        spawned_cmds.append(args)
        return fake_proc

    engine = ClaudeEngine(
        ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
        process_factory=fake_factory,
    )
    session = await engine.resume_session(
        sid,
        cwd=str(tmp_path),
        workspace_key="dm:1001",
        model="claude-opus-4-6",
        effort="xhigh",
    )

    events: list[AgentEvent] = []
    request = TurnRequest(
        session=session,
        prompt="审计并修复认证模块",
        workspace_key="dm:1001",
        attachments=(
            AttachmentRef(path=str(sample_png), filename="shot.png", mime_type="image/png", caption="报错截图"),
            AttachmentRef(path=str(sample_doc), filename="notes.txt", mime_type="text/plain"),
        ),
    )
    result = await engine.run_turn(request, on_event=events.append)

    # Verify TurnResult & usage math
    assert result.status == TurnStatus.COMPLETED
    assert result.final_text == "全部审计与修复已完成。"
    assert result.usage is not None
    assert result.usage.input_tokens == 2000
    assert result.usage.output_tokens == 500
    assert result.usage.cached_input_tokens == 12000
    assert result.usage.cache_creation_input_tokens == 1000
    assert result.usage.effective_total_tokens == 15500
    assert result.usage.context_window == 200000
    assert result.usage.total_cost_usd == pytest.approx(0.1234)
    assert result.usage.context_utilization_ratio == pytest.approx(15500 / 200000)

    # Verify initial stdin payload contained text + base64 image + file reference
    assert fake_proc.stdin is not None
    assert len(fake_proc.stdin.frames) == 1
    sent_blocks = fake_proc.stdin.frames[0]["message"]["content"]
    assert any(b["type"] == "image" and b["source"]["media_type"] == "image/png" for b in sent_blocks)
    assert any(b["type"] == "text" and "notes.txt" in b["text"] for b in sent_blocks)
    assert fake_proc.stdin.closed is True

    # Verify CompactEvent from system.compact_boundary
    compact_events = [e for e in events if isinstance(e, CompactEvent)]
    assert len(compact_events) == 1
    assert compact_events[0].outcome == CompactOutcome.COMPACTED
    assert compact_events[0].detail is not None
    assert "pre_tokens=162000" in compact_events[0].detail

    # Verify TextDeltaEvent (thinking + main text + forwarded subagent text)
    text_events = [e for e in events if isinstance(e, TextDeltaEvent)]
    assert any(e.is_thinking and "Checking repository" in e.delta for e in text_events)
    main_text = "".join(e.delta for e in text_events if not e.is_thinking and e.parent_tool_use_id is None)
    assert main_text == "开始分析。"
    sub_text = "".join(e.delta for e in text_events if e.parent_tool_use_id == "toolu_agent_1")
    assert "Subagent scanning auth.py..." in sub_text
    assert "Found 2 JWT checks." in sub_text

    # Verify PlanStepEvent from TodoWrite + TaskCreate/TaskUpdate
    plan_events = [e for e in events if isinstance(e, PlanStepEvent)]
    assert len(plan_events) == 3
    todo_statuses = {s.step_id: s.status for s in plan_events[0].steps}
    assert todo_statuses == {
        "t1": PlanStepStatus.COMPLETED,
        "t2": PlanStepStatus.IN_PROGRESS,
        "t3": PlanStepStatus.PENDING,
        "t4": PlanStepStatus.BLOCKED,
    }
    latest_steps = {s.step_id: s.status for s in plan_events[-1].steps}
    assert latest_steps["task-99"] == PlanStepStatus.COMPLETED

    # Verify SubAgentEvent full state machine (RUNNING -> forwarded text -> COMPLETED / FAILED)
    subagent_events = [e for e in events if isinstance(e, SubAgentEvent)]
    agent1_events = [e for e in subagent_events if e.agent_id == "toolu_agent_1"]
    assert agent1_events[0].status == SubAgentStatus.RUNNING
    assert agent1_events[0].label == "Audit auth module"
    assert agent1_events[0].model == "haiku"
    assert any(e.text_delta == "Subagent scanning auth.py..." for e in agent1_events)
    assert any(e.text_delta == "Found 2 JWT checks." for e in agent1_events)
    assert agent1_events[-1].status == SubAgentStatus.COMPLETED
    assert agent1_events[-1].error is None

    agent_fail_events = [e for e in subagent_events if e.agent_id == "toolu_agent_fail"]
    assert agent_fail_events[0].status == SubAgentStatus.RUNNING
    assert agent_fail_events[-1].status == SubAgentStatus.FAILED
    assert agent_fail_events[-1].error == "Connection refused"

    # Verify ToolActivityEvent across all kinds + nested parent_tool_use_id
    tool_events = [e for e in events if isinstance(e, ToolActivityEvent)]
    started_by_name = {e.name: e for e in tool_events if e.status == ToolActivityStatus.STARTED}
    completed_by_name = {e.name: e for e in tool_events if e.status == ToolActivityStatus.COMPLETED}
    assert started_by_name["Bash"].kind == ToolActivityKind.COMMAND
    assert started_by_name["Bash"].command == "pytest -q"
    assert started_by_name["Edit"].kind == ToolActivityKind.FILE_EDIT
    assert started_by_name["Edit"].file_paths == ("/repo/app.py",)
    assert started_by_name["Read"].kind == ToolActivityKind.FILE_READ
    assert started_by_name["Grep"].kind == ToolActivityKind.FILE_READ
    assert started_by_name["Grep"].parent_tool_use_id == "toolu_agent_1"
    assert started_by_name["WebSearch"].kind == ToolActivityKind.WEB_SEARCH
    assert started_by_name["mcp__telegram__telegram_send_file"].kind == ToolActivityKind.MCP
    assert set(started_by_name) == set(completed_by_name)

    # Verify UsageEvent (non-cumulative assistant + cumulative result) and TurnCompletedEvent
    usage_events = [e for e in events if isinstance(e, UsageEvent)]
    assert any(not e.is_cumulative and e.usage.effective_total_tokens == 11450 for e in usage_events)
    cumulative = [e for e in usage_events if e.is_cumulative]
    assert len(cumulative) == 1
    assert cumulative[0].usage.context_window == 200000
    assert isinstance(events[-1], TurnCompletedEvent)
    assert events[-1].result == result

    # Verify engine cached main session usage properly
    # The bill spans several calls and sub-agents, not the current context.
    assert result.context_usage is not None
    assert result.context_usage.effective_total_tokens == 11450
    assert result.context_usage.context_window == 200000
    assert engine.latest_usage(sid) == result.context_usage
    assert all(e.usage.effective_total_tokens != 120 for e in usage_events)
    assert compact_events[0].usage is not None
    assert compact_events[0].usage.effective_total_tokens == 24000


def test_stream_parser_error_result_emits_error_event() -> None:
    parser = ClaudeStreamParser(session_id="sess-err", turn_id="turn-1", model="sonnet")
    emitted = parser.feed_event(
        {
            "type": "result",
            "subtype": "error_max_turns",
            "is_error": True,
            "errors": ["API quota exceeded"],
            "session_id": "sess-err",
        }
    )
    assert parser.got_result is True
    assert parser.is_error is True
    assert "API quota exceeded" in parser.error_message
    error_events = [e for e in emitted if isinstance(e, ErrorEvent)]
    assert len(error_events) == 1
    assert error_events[0].code == "error_max_turns"


# ---------------------------------------------------------------------------
# 3. /goal continuous advancement, guardrails, interrupt, pause & clear
# ---------------------------------------------------------------------------


async def test_run_goal_multi_turn_completes_and_persists_to_sqlite(tmp_path: Path) -> None:
    db = StorageDB(tmp_path / "gateway.db")
    goal_store = GoalStore(db)
    spawned_cmds: list[tuple[str, ...]] = []
    call_idx = 0

    try:
        async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            nonlocal call_idx
            _ = kwargs
            spawned_cmds.append(args)
            call_idx += 1
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
            if call_idx == 1:
                text = "Step 1 done: refactored models."
            elif call_idx == 2:
                text = "Step 2 done: updated tests."
            else:
                text = f"All checks green. {GOAL_COMPLETE_MARKER}"
            return FakeSubprocess(
                stdout_lines=_make_ndjson(
                    _make_turn_events(
                        sid,
                        final_text=text,
                        input_tokens=400,
                        output_tokens=100,
                        cache_read=200,
                        cache_create=50,
                        cost_usd=0.02,
                    )
                )
            )

        # Even if config.auto_compact=False, /goal must force --autocompact.
        engine = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path, auto_compact=False),
            goal_store=goal_store,
            process_factory=fake_factory,
        )
        session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:42")
        events: list[AgentEvent] = []

        result = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Refactor models and make tests pass",
                workspace_key="dm:42",
                goal=GoalSpec(
                    objective="Refactor models and make tests pass",
                    max_turns=5,
                    goal_id="goal-complete-1",
                ),
                metadata={"chat_id": 42},
            ),
            on_event=events.append,
        )

        assert call_idx == 3
        assert result.status == TurnStatus.COMPLETED
        assert result.goal_status == GoalStatus.COMPLETED
        assert GOAL_COMPLETE_MARKER in result.final_text
        assert result.usage is not None
        assert result.usage.effective_total_tokens == 3 * 750
        assert result.usage.total_cost_usd == pytest.approx(0.06)
        assert result.context_usage is not None
        assert result.context_usage.effective_total_tokens == 750
        assert engine.latest_usage(result.session_id) == result.context_usage

        # Every goal turn forced --autocompact, and turns 2 & 3 resumed the session.
        assert all("--autocompact" in cmd for cmd in spawned_cmds)
        assert "--session-id" in spawned_cmds[0]
        assert "--resume" in spawned_cmds[1]
        assert "--resume" in spawned_cmds[2]

        # SQLite GoalStore persisted final completed record.
        record = await goal_store.aget_goal("goal-complete-1")
        assert record is not None
        assert record.status == GoalStatus.COMPLETED.value
        assert record.turns_completed == 3
        assert record.tokens_used == 2250
        assert record.cost_usd == pytest.approx(0.06)
        assert record.completed_at is not None

        goal_events = [e for e in events if isinstance(e, GoalStateEvent)]
        assert goal_events[0].status == GoalStatus.ACTIVE
        assert goal_events[-1].status == GoalStatus.COMPLETED
        assert isinstance(events[-1], TurnCompletedEvent)
        assert events[-1].result.goal_status == GoalStatus.COMPLETED
    finally:
        await db.aclose()


async def test_run_goal_guardrails_max_turns_token_and_cost_budget(tmp_path: Path) -> None:
    db = StorageDB(tmp_path / "guardrails.db")
    goal_store = GoalStore(db)

    try:
        def make_factory(tokens_per_turn: int, cost_per_turn: float) -> Any:
            async def _factory(*args: str, **kwargs: Any) -> FakeSubprocess:
                _ = kwargs
                sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
                return FakeSubprocess(
                    stdout_lines=_make_ndjson(
                        _make_turn_events(
                            sid,
                            final_text="Still working on milestone...",
                            input_tokens=tokens_per_turn,
                            output_tokens=0,
                            cache_read=0,
                            cache_create=0,
                            cost_usd=cost_per_turn,
                        )
                    )
                )

            return _factory

        # 1) max_turns guardrail
        eng_turns = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=make_factory(500, 0.01),
        )
        s1 = await eng_turns.create_session(cwd=str(tmp_path), workspace_key="dm:1")
        res_turns = await eng_turns.run_goal(
            TurnRequest(
                session=s1,
                prompt="Endless work",
                workspace_key="dm:1",
                goal=GoalSpec(objective="Endless work", max_turns=2, goal_id="goal-max-turns"),
                metadata={"chat_id": 1},
            )
        )
        assert res_turns.goal_status == GoalStatus.BUDGET_LIMITED
        rec1 = await goal_store.aget_goal("goal-max-turns")
        assert rec1 is not None
        assert rec1.status == GoalStatus.BUDGET_LIMITED.value
        assert rec1.turns_completed == 2

        # 2) token_budget guardrail
        eng_tok = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=make_factory(600, 0.01),
        )
        s2 = await eng_tok.create_session(cwd=str(tmp_path), workspace_key="dm:2")
        res_tok = await eng_tok.run_goal(
            TurnRequest(
                session=s2,
                prompt="Heavy work",
                workspace_key="dm:2",
                goal=GoalSpec(
                    objective="Heavy work",
                    max_turns=10,
                    token_budget=1000,
                    goal_id="goal-token-budget",
                ),
                metadata={"chat_id": 2},
            )
        )
        assert res_tok.goal_status == GoalStatus.BUDGET_LIMITED
        rec2 = await goal_store.aget_goal("goal-token-budget")
        assert rec2 is not None
        assert rec2.status == GoalStatus.BUDGET_LIMITED.value
        assert rec2.turns_completed == 2
        assert rec2.tokens_used == 1200

        # 3) max_budget_usd guardrail
        eng_usd = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=make_factory(200, 0.35),
        )
        s3 = await eng_usd.create_session(cwd=str(tmp_path), workspace_key="dm:3")
        res_usd = await eng_usd.run_goal(
            TurnRequest(
                session=s3,
                prompt="Expensive work",
                workspace_key="dm:3",
                goal=GoalSpec(
                    objective="Expensive work",
                    max_turns=10,
                    max_budget_usd=0.50,
                    goal_id="goal-usd-budget",
                ),
                metadata={"chat_id": 3},
            )
        )
        assert res_usd.goal_status == GoalStatus.BUDGET_LIMITED
        rec3 = await goal_store.aget_goal("goal-usd-budget")
        assert rec3 is not None
        assert rec3.status == GoalStatus.BUDGET_LIMITED.value
        assert rec3.turns_completed == 2
        assert rec3.cost_usd == pytest.approx(0.70)
    finally:
        await db.aclose()


async def test_run_goal_blocked_marker_and_mid_run_interrupt_pause_clear(
    tmp_path: Path,
) -> None:
    db = StorageDB(tmp_path / "goal_ctrl.db")
    goal_store = GoalStore(db)

    try:
        # Part A: mid-run /stop (interrupt) gracefully terminates subprocess and persists PAUSED.
        turn2_started = asyncio.Event()
        turn2_proc_holder: list[FakeSubprocess] = []
        turn_count = 0

        async def interrupt_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            nonlocal turn_count
            _ = kwargs
            turn_count += 1
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
            if turn_count == 1:
                return FakeSubprocess(
                    stdout_lines=_make_ndjson(
                        _make_turn_events(sid, final_text="Turn 1 done", input_tokens=300, output_tokens=50)
                    )
                )
            proc = FakeSubprocess(auto_eof=False)
            turn2_proc_holder.append(proc)
            turn2_started.set()
            return proc

        engine = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=interrupt_factory,
        )
        session = await engine.create_session(cwd=str(tmp_path), workspace_key="topic:99:7")
        events: list[AgentEvent] = []

        goal_task = asyncio.create_task(
            engine.run_goal(
                TurnRequest(
                    session=session,
                    prompt="Build full deployment pipeline",
                    workspace_key="topic:99:7",
                    goal=GoalSpec(
                        objective="Build full deployment pipeline",
                        max_turns=10,
                        goal_id="goal-interrupt-1",
                    ),
                    metadata={"chat_id": 99, "topic_id": 7},
                ),
                on_event=events.append,
            )
        )

        await asyncio.wait_for(turn2_started.wait(), timeout=5.0)
        # Wait briefly until turn 2 registers as active turn and writes initial prompt
        await asyncio.wait_for(turn2_proc_holder[0].stdin.write_event.wait(), timeout=5.0)  # type: ignore[union-attr]

        interrupted = await engine.interrupt("topic:99:7", session_id=session.session_id)
        assert interrupted is True

        result = await asyncio.wait_for(goal_task, timeout=5.0)
        assert result.status == TurnStatus.INTERRUPTED
        assert result.goal_status == GoalStatus.PAUSED
        assert turn2_proc_holder[0].terminated is True or turn2_proc_holder[0].killed is True

        paused_rec = await goal_store.aget_goal("goal-interrupt-1")
        assert paused_rec is not None
        assert paused_rec.status == GoalStatus.PAUSED.value
        assert paused_rec.turns_completed == 1

        assert any(
            isinstance(e, GoalStateEvent) and e.status == GoalStatus.PAUSED for e in events
        )
        assert isinstance(events[-1], TurnCompletedEvent)
        assert events[-1].result.status == TurnStatus.INTERRUPTED
        assert events[-1].result.goal_status == GoalStatus.PAUSED

        # Part B: pause_goal and clear_goal persist properly to SQLite.
        pause_ev = await engine.pause_goal(session.session_id)
        assert pause_ev.status == GoalStatus.PAUSED
        assert pause_ev.goal_id == "goal-interrupt-1"

        clear_ev = await engine.clear_goal(session.session_id)
        assert clear_ev.status == GoalStatus.CLEARED
        assert clear_ev.goal_id == "goal-interrupt-1"

        cleared_rec = await goal_store.aget_goal("goal-interrupt-1")
        assert cleared_rec is not None
        assert cleared_rec.status == GoalStatus.CLEARED.value

        # Part C: [GOAL_BLOCKED] transitions cleanly to BLOCKED.
        async def blocked_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            _ = kwargs
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
            return FakeSubprocess(
                stdout_lines=_make_ndjson(
                    _make_turn_events(
                        sid,
                        final_text=f"Need production DNS credentials. {GOAL_BLOCKED_MARKER}",
                    )
                )
            )

        eng_blocked = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=blocked_factory,
        )
        s_blk = await eng_blocked.create_session(cwd=str(tmp_path), workspace_key="dm:55")
        blk_res = await eng_blocked.run_goal(
            TurnRequest(
                session=s_blk,
                prompt="Configure prod DNS",
                workspace_key="dm:55",
                goal=GoalSpec(objective="Configure prod DNS", goal_id="goal-blocked-1"),
                metadata={"chat_id": 55},
            )
        )
        assert blk_res.status == TurnStatus.COMPLETED
        assert blk_res.goal_status == GoalStatus.BLOCKED
        blk_rec = await goal_store.aget_goal("goal-blocked-1")
        assert blk_rec is not None
        assert blk_rec.status == GoalStatus.BLOCKED.value
    finally:
        await db.aclose()


# ---------------------------------------------------------------------------
# 4. steer() live stream-json injection and structured degradation
# ---------------------------------------------------------------------------


async def test_steer_live_injection_writes_stream_json_and_returns_injected(
    tmp_path: Path,
) -> None:
    proc = FakeSubprocess(auto_eof=False)
    proc_started = asyncio.Event()

    async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        proc_started.set()
        return proc

    engine = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            allow_live_steer=True,
        ),
        process_factory=fake_factory,
    )
    session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:steer")

    turn_task = asyncio.create_task(
        engine.run_turn(
            TurnRequest(
                session=session,
                prompt="Start refactoring module A",
                workspace_key="dm:steer",
            )
        )
    )

    await asyncio.wait_for(proc_started.wait(), timeout=5.0)
    assert proc.stdin is not None
    await asyncio.wait_for(proc.stdin.write_event.wait(), timeout=5.0)
    # Stdin must remain open for live steering before result arrives.
    assert proc.stdin.closed is False

    steer_res = await engine.steer(
        SteerRequest(
            workspace_key="dm:steer",
            session_id=session.session_id,
            instruction="优先保留向后兼容 API",
            attachments=(AttachmentRef(path="/tmp/spec.md", filename="spec.md"),),
        )
    )
    assert steer_res.outcome == SteerOutcome.INJECTED
    assert steer_res.session_id == session.session_id
    assert steer_res.turn_id is not None

    # Verify exact stream-json frame written to subprocess stdin
    assert len(proc.stdin.frames) == 2
    steered_frame = proc.stdin.frames[1]
    assert steered_frame["type"] == "user"
    assert steered_frame["session_id"] == session.session_id
    steered_content = steered_frame["message"]["content"]
    assert steered_content[0] == {"type": "text", "text": "优先保留向后兼容 API"}
    assert "/tmp/spec.md" in steered_content[1]["text"]

    # Emit final result and verify stdin closes and turn finishes cleanly.
    for ev in _make_turn_events(session.session_id, final_text="已按纠偏保留兼容 API。"):
        assert proc.stdout is not None
        proc.stdout.feed_json(ev)
    proc.finish(0)

    turn_res = await asyncio.wait_for(turn_task, timeout=5.0)
    assert turn_res.status == TurnStatus.COMPLETED
    assert turn_res.final_text == "已按纠偏保留兼容 API。"
    assert proc.stdin.closed is True


async def test_steer_structured_degradation_and_no_active_turn(tmp_path: Path) -> None:
    # 1) No active turn -> NO_ACTIVE_TURN
    engine_idle = ClaudeEngine(ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path))
    idle_res = await engine_idle.steer(
        SteerRequest(workspace_key="dm:idle", session_id="missing-session", instruction="pivot")
    )
    assert idle_res.outcome == SteerOutcome.NO_ACTIVE_TURN
    assert idle_res.can_queue is True
    assert idle_res.can_interrupt_and_rerun is False

    # 2) allow_live_steer=False -> UNSUPPORTED with queue/rerun guidance
    proc_disabled = FakeSubprocess(auto_eof=False)
    started_disabled = asyncio.Event()

    async def factory_disabled(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        started_disabled.set()
        return proc_disabled

    engine_disabled = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            allow_live_steer=False,
        ),
        process_factory=factory_disabled,
    )
    s_dis = await engine_disabled.create_session(cwd=str(tmp_path), workspace_key="dm:dis")
    t_dis = asyncio.create_task(
        engine_disabled.run_turn(TurnRequest(session=s_dis, prompt="hi", workspace_key="dm:dis"))
    )
    await asyncio.wait_for(started_disabled.wait(), timeout=5.0)
    assert proc_disabled.stdin is not None
    await asyncio.wait_for(proc_disabled.stdin.write_event.wait(), timeout=5.0)

    res_dis = await engine_disabled.steer(
        SteerRequest(workspace_key="dm:dis", session_id=s_dis.session_id, instruction="change plan")
    )
    assert res_dis.outcome == SteerOutcome.UNSUPPORTED
    assert res_dis.can_queue is True
    assert res_dis.can_interrupt_and_rerun is True

    for ev in _make_turn_events(s_dis.session_id, final_text="done"):
        assert proc_disabled.stdout is not None
        proc_disabled.stdout.feed_json(ev)
    proc_disabled.finish(0)
    await asyncio.wait_for(t_dis, timeout=5.0)

    # 3) BrokenPipeError on second write -> UNSUPPORTED (never falsely claims INJECTED)
    broken_stdin = FakeStdin(fail_on_write_index=1, fail_error=BrokenPipeError)
    proc_broken = FakeSubprocess(auto_eof=False, stdin=broken_stdin)
    started_broken = asyncio.Event()

    async def factory_broken(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        started_broken.set()
        return proc_broken

    engine_broken = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            allow_live_steer=True,
        ),
        process_factory=factory_broken,
    )
    s_brk = await engine_broken.create_session(cwd=str(tmp_path), workspace_key="dm:brk")
    t_brk = asyncio.create_task(
        engine_broken.run_turn(TurnRequest(session=s_brk, prompt="hi", workspace_key="dm:brk"))
    )
    await asyncio.wait_for(started_broken.wait(), timeout=5.0)
    await asyncio.wait_for(broken_stdin.write_event.wait(), timeout=5.0)

    res_brk = await engine_broken.steer(
        SteerRequest(workspace_key="dm:brk", session_id=s_brk.session_id, instruction="adjust")
    )
    assert res_brk.outcome == SteerOutcome.UNSUPPORTED
    assert res_brk.can_queue is True
    assert res_brk.can_interrupt_and_rerun is True

    for ev in _make_turn_events(s_brk.session_id, final_text="done"):
        assert proc_broken.stdout is not None
        proc_broken.stdout.feed_json(ev)
    proc_broken.finish(0)
    await asyncio.wait_for(t_brk, timeout=5.0)


# ---------------------------------------------------------------------------
# 5. Honest compact() — zero subprocess calls, live token usage & threshold
# ---------------------------------------------------------------------------


async def test_honest_compact_never_spawns_subprocess_and_reports_live_usage(
    tmp_path: Path,
) -> None:
    spawn_calls = 0

    async def counting_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        nonlocal spawn_calls
        _ = kwargs
        spawn_calls += 1
        sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
        return FakeSubprocess(
            stdout_lines=_make_ndjson(
                _make_turn_events(
                    sid,
                    final_text="Analysis ready.",
                    input_tokens=4000,
                    output_tokens=1000,
                    cache_read=40000,
                    cache_create=5000,
                    context_window=200000,
                )
            )
        )

    engine = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            auto_compact=True,
            auto_compact_threshold="80%",
        ),
        process_factory=counting_factory,
    )
    session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:cmp")
    await engine.run_turn(
        TurnRequest(session=session, prompt="Analyze repo", workspace_key="dm:cmp")
    )
    assert spawn_calls == 1

    # Calling compact() MUST NOT spawn any subprocess or send any summary prompt!
    compact_result = await engine.compact(session.session_id, cwd=str(tmp_path))
    assert spawn_calls == 1
    assert compact_result.outcome == CompactOutcome.AUTO_MANAGED
    assert compact_result.auto_compact_enabled is True
    assert compact_result.session_id == session.session_id
    assert compact_result.usage == TokenUsage(
        input_tokens=4000,
        output_tokens=1000,
        cached_input_tokens=40000,
        cache_creation_input_tokens=5000,
        total_tokens=None,
        context_window=200000,
        total_cost_usd=0.015,
    )
    assert compact_result.usage is not None
    assert compact_result.usage.effective_total_tokens == 50000
    assert "--autocompact" in compact_result.detail
    assert "80%" in compact_result.detail
    assert "25.0%" in compact_result.detail
    assert "50,000" in compact_result.detail

    # When auto_compact is disabled, compact() honestly reports UNSUPPORTED with zero spawns.
    disabled_spawns = 0

    async def forbidden_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        nonlocal disabled_spawns
        _ = (args, kwargs)
        disabled_spawns += 1
        raise AssertionError("compact() must never spawn a subprocess")

    engine_off = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            auto_compact=False,
            auto_compact_threshold="auto",
        ),
        process_factory=forbidden_factory,
    )
    off_result = await engine_off.compact("session-no-usage")
    assert disabled_spawns == 0
    assert off_result.outcome == CompactOutcome.UNSUPPORTED
    assert off_result.auto_compact_enabled is False
    assert off_result.usage is None
    assert "auto" in off_result.detail


# ---------------------------------------------------------------------------
# 6. Additional edge cases: recovery, runtime guardrail, failures, Task alias
# ---------------------------------------------------------------------------


async def test_run_goal_resume_from_sqlite_and_runtime_and_failure_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = StorageDB(tmp_path / "goal_edges.db")
    goal_store = GoalStore(db)

    try:
        # 1) Seed a paused goal in SQLite and resume it to completion
        session_id = "44444444-4444-4444-8444-444444444444"
        await goal_store.aupsert_goal(
            "goal-recover-1",
            "dm:77",
            77,
            "claude",
            session_id,
            "Finish migration",
            status=GoalStatus.PAUSED,
            tokens_used=500,
            turns_completed=1,
            max_turns=4,
            cost_usd=0.05,
            time_used_seconds=12,
        )

        async def complete_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            _ = kwargs
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
            return FakeSubprocess(
                stdout_lines=_make_ndjson(
                    _make_turn_events(
                        sid,
                        final_text=f"Migration done {GOAL_COMPLETE_MARKER}",
                        input_tokens=400,
                        output_tokens=100,
                        cache_read=0,
                        cache_create=0,
                        cost_usd=0.03,
                    )
                )
            )

        engine = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=complete_factory,
        )
        session = await engine.resume_session(session_id, cwd=str(tmp_path), workspace_key="dm:77")
        rec_res = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Resume migration",
                workspace_key="dm:77",
                goal=GoalSpec(objective="Finish migration", max_turns=4, goal_id="goal-recover-1"),
                metadata={"chat_id": 77},
            )
        )
        assert rec_res.status == TurnStatus.COMPLETED
        assert rec_res.goal_status == GoalStatus.COMPLETED
        rec_row = await goal_store.aget_goal("goal-recover-1")
        assert rec_row is not None
        assert rec_row.turns_completed == 2
        assert rec_row.tokens_used == 1000
        assert rec_row.cost_usd == pytest.approx(0.08)

        # 2) max_runtime_seconds guardrail triggers BUDGET_LIMITED
        clock = [100.0]

        def fake_monotonic() -> float:
            val = clock[0]
            clock[0] += 35.0
            return val

        monkeypatch.setattr("codex_tg.engine.claude.time.monotonic", fake_monotonic)

        async def slow_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            _ = kwargs
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
            return FakeSubprocess(
                stdout_lines=_make_ndjson(_make_turn_events(sid, final_text="Working..."))
            )

        eng_rt = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=slow_factory,
        )
        s_rt = await eng_rt.create_session(cwd=str(tmp_path), workspace_key="dm:78")
        rt_res = await eng_rt.run_goal(
            TurnRequest(
                session=s_rt,
                prompt="Long task",
                workspace_key="dm:78",
                goal=GoalSpec(
                    objective="Long task",
                    max_turns=10,
                    max_runtime_seconds=60,
                    goal_id="goal-runtime-1",
                ),
                metadata={"chat_id": 78},
            )
        )
        assert rt_res.goal_status == GoalStatus.BUDGET_LIMITED
        rt_row = await goal_store.aget_goal("goal-runtime-1")
        assert rt_row is not None
        assert rt_row.status == GoalStatus.BUDGET_LIMITED.value

        # 3) Failed turn inside /goal transitions goal to FAILED immediately
        async def failing_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            _ = (args, kwargs)
            return FakeSubprocess(returncode=1, stderr_bytes=b"upstream 502 bad gateway")

        eng_fail = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=failing_factory,
        )
        s_fail = await eng_fail.create_session(cwd=str(tmp_path), workspace_key="dm:79")
        fail_res = await eng_fail.run_goal(
            TurnRequest(
                session=s_fail,
                prompt="Run failing step",
                workspace_key="dm:79",
                goal=GoalSpec(objective="Run failing step", goal_id="goal-fail-1"),
                metadata={"chat_id": 79},
            )
        )
        assert fail_res.status == TurnStatus.FAILED
        assert fail_res.goal_status == GoalStatus.FAILED
        assert fail_res.error is not None
        assert "502" in fail_res.error
        fail_row = await goal_store.aget_goal("goal-fail-1")
        assert fail_row is not None
        assert fail_row.status == GoalStatus.FAILED.value
    finally:
        await db.aclose()


async def test_steer_when_stdin_externally_closed_returns_unsupported(tmp_path: Path) -> None:
    stdin = FakeStdin()
    proc = FakeSubprocess(auto_eof=False, stdin=stdin)
    started = asyncio.Event()

    async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        started.set()
        return proc

    engine = ClaudeEngine(
        ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path, allow_live_steer=True),
        process_factory=fake_factory,
    )
    session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:closed")
    task = asyncio.create_task(
        engine.run_turn(TurnRequest(session=session, prompt="work", workspace_key="dm:closed"))
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    await asyncio.wait_for(stdin.write_event.wait(), timeout=5.0)

    # Simulate pipe closing externally mid-turn
    stdin.close()
    res = await engine.steer(
        SteerRequest(workspace_key="dm:closed", session_id=session.session_id, instruction="pivot")
    )
    assert res.outcome == SteerOutcome.UNSUPPORTED
    assert res.can_queue is True
    assert res.can_interrupt_and_rerun is True

    for ev in _make_turn_events(session.session_id, final_text="done"):
        assert proc.stdout is not None
        proc.stdout.feed_json(ev)
    proc.finish(0)
    await asyncio.wait_for(task, timeout=5.0)


def test_stream_parser_task_alias_deletion_and_failed_tool_other() -> None:
    parser = ClaudeStreamParser(session_id="sess-misc", turn_id="turn-misc")

    # TaskCreate without explicit id -> synthetic "1", then TaskUpdate delete
    e1 = parser.feed_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tc1",
                        "name": "TaskCreate",
                        "input": {"subject": "Draft spec"},
                    },
                    {
                        "type": "tool_use",
                        "id": "sub1",
                        "name": "Task",
                        "input": {
                            "subagent_type": "Plan",
                            "description": "Design schema",
                            "prompt": "Outline tables",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "custom1",
                        "name": "CustomTool",
                        "input": {"description": "Run custom check"},
                    },
                ]
            },
        }
    )
    assert any(isinstance(e, PlanStepEvent) and len(e.steps) == 1 and e.steps[0].step_id == "1" for e in e1)
    assert any(isinstance(e, SubAgentEvent) and e.agent_id == "sub1" and e.action == "Task" for e in e1)
    assert any(isinstance(e, ToolActivityEvent) and e.kind == ToolActivityKind.OTHER for e in e1)

    # Forwarded subagent text + aggregation
    parser.feed_event(
        {
            "type": "stream_event",
            "parent_tool_use_id": "sub1",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Part A. "}},
        }
    )
    parser.feed_event(
        {
            "type": "assistant",
            "parent_tool_use_id": "sub1",
            "message": {"content": [{"type": "text", "text": "Part B."}]},
        }
    )
    assert parser.subagent_text("sub1") == "Part A. Part B."

    # Delete task "1" and fail CustomTool
    e2 = parser.feed_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_del",
                        "name": "TaskUpdate",
                        "input": {"taskId": "1", "status": "deleted"},
                    }
                ]
            },
        }
    )
    assert any(isinstance(e, PlanStepEvent) and e.steps == () for e in e2)

    e3 = parser.feed_event(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "custom1",
                        "content": "exit status 2",
                        "is_error": True,
                    }
                ]
            },
        }
    )
    assert any(
        isinstance(e, ToolActivityEvent)
        and e.activity_id == "custom1"
        and e.status == ToolActivityStatus.FAILED
        for e in e3
    )


async def test_run_turn_unexpected_session_id_and_health_check_timeout(tmp_path: Path) -> None:
    async def wrong_sid_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        return FakeSubprocess(
            stdout_lines=_make_ndjson(
                _make_turn_events("wrong-session-id", final_text="oops")
            )
        )

    engine = ClaudeEngine(
        ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
        process_factory=wrong_sid_factory,
    )
    session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:mismatch")
    res = await engine.run_turn(
        TurnRequest(session=session, prompt="hello", workspace_key="dm:mismatch")
    )
    assert res.status == TurnStatus.FAILED
    assert res.error is not None
    assert "unexpected session id" in res.error

    class HangingVersionProc(FakeSubprocess):
        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            _ = input
            await asyncio.sleep(5.0)
            return b"", b""

    async def timeout_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = (args, kwargs)
        return HangingVersionProc(auto_eof=False)

    eng_timeout = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            version_timeout_seconds=0.05,
        ),
        process_factory=timeout_factory,
    )
    health = await eng_timeout.health_check()
    assert health.healthy is False
    assert "超时" in health.detail


async def test_run_goal_intra_turn_runtime_timeout_interrupts_subprocess_and_persists(
    tmp_path: Path,
) -> None:
    db = StorageDB(tmp_path / "goal_intra_timeout.db")
    goal_store = GoalStore(db)
    spawned_procs: list[FakeSubprocess] = []

    try:
        async def hanging_turn_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            _ = (args, kwargs)
            proc = FakeSubprocess(auto_eof=False)
            assert proc.stdout is not None
            proc.stdout.feed_json(
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": "partial progress before hang"},
                    },
                }
            )
            spawned_procs.append(proc)
            return proc

        engine = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=hanging_turn_factory,
        )
        session = await engine.create_session(cwd=str(tmp_path), workspace_key="dm:intra-timeout")
        events: list[AgentEvent] = []

        result = await asyncio.wait_for(
            engine.run_goal(
                TurnRequest(
                    session=session,
                    prompt="Run long hanging build",
                    workspace_key="dm:intra-timeout",
                    goal=GoalSpec(
                        objective="Run long hanging build",
                        max_turns=5,
                        max_runtime_seconds=1,
                        goal_id="goal-intra-timeout-1",
                    ),
                    metadata={"chat_id": 88},
                ),
                on_event=events.append,
            ),
            timeout=5.0,
        )

        # Must terminate inside turn 1 without launching a second turn.
        assert len(spawned_procs) == 1
        assert spawned_procs[0].terminated is True or spawned_procs[0].killed is True
        assert result.status == TurnStatus.INTERRUPTED
        assert result.goal_status == GoalStatus.BUDGET_LIMITED
        assert "partial progress before hang" in result.final_text

        # Events must include GoalStateEvent(BUDGET_LIMITED) and terminal TurnCompletedEvent.
        goal_events = [e for e in events if isinstance(e, GoalStateEvent)]
        assert goal_events[0].status == GoalStatus.ACTIVE
        assert goal_events[-1].status == GoalStatus.BUDGET_LIMITED
        assert isinstance(events[-1], TurnCompletedEvent)
        assert events[-1].result.status == TurnStatus.INTERRUPTED
        assert events[-1].result.goal_status == GoalStatus.BUDGET_LIMITED

        # GoalStore SQLite must persist budget_limited with runtime accounted.
        record = await goal_store.aget_goal("goal-intra-timeout-1")
        assert record is not None
        assert record.status == GoalStatus.BUDGET_LIMITED.value
        assert record.time_used_seconds >= 1
        assert record.turns_completed == 0
    finally:
        await db.aclose()


async def test_run_turn_injects_per_turn_delivery_task_id_without_mutating_shared_config(
    tmp_path: Path,
) -> None:
    spawned_cmds: list[tuple[str, ...]] = []
    spawned_mcp: list[dict[str, Any]] = []
    base_mcp = {
        "command": "python3",
        "args": ["-m", "codex_tg.delivery_mcp"],
        "env": {"CODEX_TG_DELIVERY_TOKEN": "tok-shared"},
    }

    async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
        _ = kwargs
        spawned_cmds.append(args)
        assert "tok-shared" not in str(args)
        private_mcp = Path(args[args.index("--mcp-config") + 1])
        spawned_mcp.append(json.loads(private_mcp.read_text(encoding="utf-8"))["mcpServers"]["telegram"])
        sid = args[args.index("--session-id") + 1]
        return FakeSubprocess(stdout_lines=_make_ndjson(_make_turn_events(sid, final_text="ok")))

    engine = ClaudeEngine(
        ClaudeEngineConfig(
            endpoint_api_key="synthetic-key",
            command="/usr/bin/claude",
            data_dir=tmp_path,
            delivery_mcp=base_mcp,
        ),
        process_factory=fake_factory,
    )
    assert engine.has_active_runs() is False

    s1 = await engine.create_session(cwd=str(tmp_path), workspace_key="topic:-1001:10")
    s2 = await engine.create_session(cwd=str(tmp_path), workspace_key="topic:-1001:20")
    await engine.run_turn(
        TurnRequest(session=s1, prompt="turn 1", workspace_key="topic:-1001:10", metadata={"task_id": 101})
    )
    await engine.run_turn(
        TurnRequest(session=s2, prompt="turn 2", workspace_key="topic:-1001:20", metadata={"task_id": 202})
    )
    assert len(spawned_cmds) == 2

    mcp1, mcp2 = spawned_mcp
    assert all(not Path(cmd[cmd.index("--mcp-config") + 1]).exists() for cmd in spawned_cmds)
    assert mcp1["env"]["CODEX_TG_DELIVERY_TASK_ID"] == "101"
    assert mcp2["env"]["CODEX_TG_DELIVERY_TASK_ID"] == "202"
    assert mcp1["env"]["CODEX_TG_DELIVERY_TOKEN"] == "tok-shared"
    assert mcp2["env"]["CODEX_TG_DELIVERY_TOKEN"] == "tok-shared"
    # Shared delivery_mcp dict MUST remain unmutated!
    assert "CODEX_TG_DELIVERY_TASK_ID" not in base_mcp["env"]
    assert engine.config.delivery_mcp is not None
    assert "CODEX_TG_DELIVERY_TASK_ID" not in engine.config.delivery_mcp.get("env", {})


@pytest.mark.asyncio
async def test_terminate_process_posix_killpg_isolation_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX terminate_process must never killpg arbitrary host PIDs for fakes and must fall back on killpg error."""
    import os as real_os
    import types

    from codex_tg.engine import claude_ops

    killpg_calls: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        raise ProcessLookupError("no such process group")

    fake_os = types.SimpleNamespace(name="posix", killpg=fake_killpg)
    monkeypatch.setattr(claude_ops, "os", fake_os)
    monkeypatch.setattr(claude_ops.signal, "SIGKILL", 9, raising=False)

    # 1) Non-asyncio.subprocess.Process test double must bypass killpg and call proc.terminate() directly.
    fake_proc = FakeSubprocess(pid=4242, auto_eof=False)
    await asyncio.wait_for(claude_ops.terminate_process(fake_proc), timeout=2.0)
    assert killpg_calls == []
    assert fake_proc.terminated is True
    assert real_os.name in {"nt", "posix"}

    # 2) Real asyncio.subprocess.Process subclass falls back cleanly to terminate() if killpg raises ProcessLookupError.
    class _FakeRealProcess(asyncio.subprocess.Process):
        def __init__(self) -> None:
            self._pid = 98765
            self._rc: int | None = None
            self._done = asyncio.Event()
            self.terminated = False

        @property
        def pid(self) -> int:  # type: ignore[override]
            return self._pid

        @property
        def returncode(self) -> int | None:  # type: ignore[override]
            return self._rc

        def terminate(self) -> None:
            self.terminated = True
            self._rc = -15
            self._done.set()

        def kill(self) -> None:
            self._rc = -9
            self._done.set()

        async def wait(self) -> int:
            await self._done.wait()
            return self._rc if self._rc is not None else 0

    real_like = _FakeRealProcess()
    await asyncio.wait_for(claude_ops.terminate_process(real_like), timeout=2.0)
    assert len(killpg_calls) == 1 and killpg_calls[0][0] == 98765
    assert real_like.terminated is True


@pytest.mark.asyncio
async def test_run_goal_strips_endpoint_and_secrets_while_preserving_runtime_endpoint_override(
    tmp_path: Path,
) -> None:
    """SEC-P8-01: ClaudeEngine.run_goal keeps in-memory endpoint override working while never persisting secrets."""
    import sqlite3

    sentinel_key = "sk-ant-" + "claudegoal" + "_" + "abcdefghij" * 3
    sentinel_opaque = "opaque-claude-auth-token-556677"
    sentinel_header_tok = "bearer-claude-hdr-9988776655"

    db_path = tmp_path / "claude_goal_sec.db"
    db = StorageDB(db_path)
    goal_store = GoalStore(db)
    spawned_envs: list[dict[str, str]] = []
    should_fail = False

    try:
        async def fake_factory(*args: str, **kwargs: Any) -> FakeSubprocess:
            spawned_envs.append(dict(kwargs.get("env") or {}))
            sid = (
                args[args.index("--session-id") + 1]
                if "--session-id" in args
                else args[args.index("--resume") + 1]
            )
            if should_fail:
                return FakeSubprocess(
                    stdout_lines=[],
                    stderr_bytes=f"Upstream auth failed for {sentinel_key} / {sentinel_opaque}".encode(),
                    returncode=1,
                )
            return FakeSubprocess(
                stdout_lines=_make_ndjson(
                    _make_turn_events(
                        sid,
                        final_text=f"Secure goal done. {GOAL_COMPLETE_MARKER}",
                        input_tokens=300,
                        output_tokens=80,
                        cost_usd=0.01,
                    )
                )
            )

        engine = ClaudeEngine(
            ClaudeEngineConfig(command="/usr/bin/claude", endpoint_api_key="synthetic-key", data_dir=tmp_path),
            goal_store=goal_store,
            process_factory=fake_factory,
        )
        session = await engine.create_session(cwd=str(tmp_path), workspace_key="topic:-1008:9")

        request_metadata: dict[str, Any] = {
            "chat_id": -1008,
            "topic_id": 9,
            "task_id": 808,
            "cwd": str(tmp_path),
            "model": "sonnet",
            "effort": "high",
            "thread_id": "thr-claude-sec",
            "session_id": session.session_id,
            "endpoint": {
                "engine": "claude",
                "base_url": "https://claude-relay.example.invalid",
                "api_key": sentinel_key,
                "auth": "bearer",
                "auth_token": sentinel_opaque,
                "headers": {"Authorization": f"Bearer {sentinel_header_tok}"},
            },
            "api_key": sentinel_key,
            "auth_token": sentinel_opaque,
            "headers": {"X-API-Key": sentinel_key},
            "secret": "opaque-claude-secret-1",
            "password": "opaque-claude-password-1",
            "cookie": "sid=opaque-claude-cookie-1",
        }

        result = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Run secure Claude goal",
                workspace_key="topic:-1008:9",
                model="sonnet",
                effort="high",
                goal=GoalSpec(
                    objective="Run secure Claude goal",
                    max_turns=3,
                    goal_id="goal-claude-sec-1",
                ),
                metadata=request_metadata,
            )
        )
        assert result.status == TurnStatus.COMPLETED
        assert result.goal_status == GoalStatus.COMPLETED

        # Runtime in-memory endpoint override MUST still reach the Claude subprocess env!
        assert len(spawned_envs) == 1
        assert spawned_envs[0].get("ANTHROPIC_BASE_URL") == "https://claude-relay.example.invalid"
        assert spawned_envs[0].get("ANTHROPIC_AUTH_TOKEN") == sentinel_key

        # Inspect raw SQLite row directly: zero 'endpoint' key and zero sentinel fragments.
        raw_conn = sqlite3.connect(db_path)
        try:
            row = raw_conn.execute(
                "SELECT * FROM goals WHERE goal_id=?",
                ("goal-claude-sec-1",),
            ).fetchone()
            col_names = [desc[0] for desc in raw_conn.execute("SELECT * FROM goals LIMIT 0").description]
        finally:
            raw_conn.close()
        assert row is not None
        row_map = dict(zip(col_names, row, strict=True))
        full_row_text = json.dumps(row_map, ensure_ascii=False)
        for forbidden in (
            '"endpoint"',
            sentinel_key,
            sentinel_opaque,
            sentinel_header_tok,
            "opaque-claude-secret-1",
            "opaque-claude-password-1",
            "opaque-claude-cookie-1",
        ):
            assert forbidden not in full_row_text

        persisted_meta = json.loads(str(row_map["metadata_json"]))
        assert "endpoint" not in persisted_meta
        assert persisted_meta == {
            "chat_id": -1008,
            "topic_id": 9,
            "task_id": 808,
            "cwd": str(tmp_path),
            "model": "sonnet",
            "effort": "high",
            "thread_id": "thr-claude-sec",
            "session_id": session.session_id,
        }

        # Failing Claude goal whose stderr echoes sentinel keys scrubs both TurnResult.error and goals.detail.
        should_fail = True
        failed = await engine.run_goal(
            TurnRequest(
                session=session,
                prompt="Trigger Claude stderr scrub",
                workspace_key="topic:-1008:9",
                goal=GoalSpec(
                    objective="Trigger Claude stderr scrub",
                    max_turns=2,
                    goal_id="goal-claude-sec-err",
                ),
                metadata=request_metadata,
            )
        )
        assert failed.status == TurnStatus.FAILED
        assert failed.error is not None
        assert sentinel_key not in failed.error
        assert sentinel_opaque not in failed.error
        err_rec = goal_store.get_goal("goal-claude-sec-err")
        assert err_rec is not None and err_rec.detail is not None
        assert sentinel_key not in err_rec.detail
        assert sentinel_opaque not in err_rec.detail
    finally:
        db.close()


def test_claude_stream_parser_content_block_start_thinking_tools_agent_and_checklist() -> None:
    """content_block_start provides early thinking/tool/subagent feedback cleanly."""
    parser = ClaudeStreamParser(session_id="sess-cbs", turn_id="turn-cbs", model="sonnet")

    # 1. Empty thinking content_block_start lights up thinking WITHOUT blocking assistant backfill.
    ev_think_empty = parser.feed_event(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
        }
    )
    assert len(ev_think_empty) == 1
    assert isinstance(ev_think_empty[0], TextDeltaEvent)
    assert ev_think_empty[0].is_thinking is True
    assert ev_think_empty[0].delta == ""
    assert None not in parser.streamed_thinking_scopes

    # Since no thinking_delta followed, assistant thinking block MUST still backfill.
    ev_backfill = parser.feed_event(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "thinking", "thinking": "Assistant backfilled thought"}]
            },
        }
    )
    assert any(
        isinstance(e, TextDeltaEvent) and e.is_thinking and e.delta == "Assistant backfilled thought"
        for e in ev_backfill
    )

    # 2. Non-empty thinking content_block_start marks scope so assistant duplicate is suppressed.
    ev_think_init = parser.feed_event(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "Initial thought"},
            },
        }
    )
    assert len(ev_think_init) == 1
    assert isinstance(ev_think_init[0], TextDeltaEvent)
    assert ev_think_init[0].is_thinking is True
    assert ev_think_init[0].delta == "Initial thought"
    assert None in parser.streamed_thinking_scopes
    ev_dedup = parser.feed_event(
        {
            "type": "assistant",
            "message": {"content": [{"type": "thinking", "thinking": "Initial thought"}]},
        }
    )
    assert not any(isinstance(e, TextDeltaEvent) and e.is_thinking for e in ev_dedup)

    # 3. Early tool_use feedback across Bash/Read/Edit/MCP/custom seamlessly upgrades & completes.
    early_cases = [
        ("toolu_bash_e", "Bash", ToolActivityKind.COMMAND),
        ("toolu_read_e", "Read", ToolActivityKind.FILE_READ),
        ("toolu_edit_e", "Edit", ToolActivityKind.FILE_EDIT),
        ("toolu_mcp_e", "mcp__telegram__telegram_send_file", ToolActivityKind.MCP),
        ("toolu_custom_e", "CustomInspect", ToolActivityKind.OTHER),
    ]
    for tid, tname, expected_kind in early_cases:
        early = parser.feed_event(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {"type": "tool_use", "id": tid, "name": tname},
                },
            }
        )
        assert len(early) == 1
        assert isinstance(early[0], ToolActivityEvent)
        assert early[0].activity_id == tid
        assert early[0].kind == expected_kind
        assert early[0].status == ToolActivityStatus.IN_PROGRESS
        assert early[0].summary == tname
        assert tid in parser.active_tools

    # Full assistant tool_use enriches Bash with command, then tool_result marks COMPLETED.
    enriched = parser.feed_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bash_e",
                        "name": "Bash",
                        "input": {"command": "pytest -q", "description": "Run tests"},
                    }
                ]
            },
        }
    )
    assert len(enriched) == 1
    assert isinstance(enriched[0], ToolActivityEvent)
    assert enriched[0].status == ToolActivityStatus.STARTED
    assert enriched[0].command == "pytest -q"

    completed = parser.feed_event(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bash_e",
                        "content": "all passed",
                        "is_error": False,
                    }
                ]
            },
        }
    )
    assert len(completed) == 1
    assert isinstance(completed[0], ToolActivityEvent)
    assert completed[0].status == ToolActivityStatus.COMPLETED
    assert completed[0].command == "pytest -q"

    # 4. Agent content_block_start registers subagent early and preserves forwarded_chunks on update.
    ev_agent_start = parser.feed_event(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "id": "toolu_ag_e", "name": "Agent"},
            },
        }
    )
    assert len(ev_agent_start) == 1
    assert isinstance(ev_agent_start[0], SubAgentEvent)
    assert ev_agent_start[0].agent_id == "toolu_ag_e"
    assert ev_agent_start[0].status == SubAgentStatus.RUNNING
    assert ev_agent_start[0].action == "Agent"

    # Forwarded subagent chunk arrives before full assistant Agent tool_use block
    parser.feed_event(
        {
            "type": "stream_event",
            "parent_tool_use_id": "toolu_ag_e",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Early subagent chunk."},
            },
        }
    )
    ev_agent_full = parser.feed_event(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_ag_e",
                        "name": "Agent",
                        "input": {
                            "description": "Audit tests",
                            "model": "haiku",
                            "prompt": "Check parser",
                        },
                    }
                ]
            },
        }
    )
    assert len(ev_agent_full) == 1
    assert isinstance(ev_agent_full[0], SubAgentEvent)
    assert ev_agent_full[0].label == "Audit tests"
    assert parser.subagent_text("toolu_ag_e") == "Early subagent chunk."

    # 5. Checklist meta-tools (TodoWrite/TaskCreate/TaskUpdate) are skipped on content_block_start.
    for meta_tool in ("TodoWrite", "TaskCreate", "TaskUpdate"):
        skipped = parser.feed_event(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {
                        "type": "tool_use",
                        "id": f"toolu_{meta_tool}",
                        "name": meta_tool,
                    },
                },
            }
        )
        assert skipped == []
        assert f"toolu_{meta_tool}" not in parser.active_tools

    # 6. Malformed content_block or missing id/name safely returns [].
    assert (
        parser.feed_event(
            {"type": "stream_event", "event": {"type": "content_block_start", "content_block": "bad"}}
        )
        == []
    )
    assert (
        parser.feed_event(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {"type": "tool_use", "name": "Bash"},
                },
            }
        )
        == []
    )


@pytest.mark.asyncio
async def test_claude_task_subagent_content_block_start_no_orphan_activity_on_progress_board() -> None:
    """[B4] content_block_start(Task) must defer to assistant tool_use so thinking/generating resume."""
    from codex_tg.ui import ProgressBoard

    class _MemTg:
        def __init__(self) -> None:
            self.edits: list[str] = []

        async def send_keyboard(self, *_args: Any, **_kwargs: Any) -> int:
            return 701

        async def edit_keyboard(self, _cid: int, _mid: int, text: str, *_args: Any, **_kw: Any) -> None:
            self.edits.append(text)

    parser = ClaudeStreamParser(session_id="sess-task-b4", turn_id="turn-b4", model="sonnet")
    tg = _MemTg()
    board = ProgressBoard(
        tg,
        chat_id=10,
        task_id=10,
        engine_name="Claude Code",
        min_edit_interval=0.0,
        heartbeat_interval=0.0,
    )
    await board.start()
    try:
        # 1. content_block_start for legacy Task subagent tool emits NO premature ToolActivityEvent.
        ev_start = parser.feed_event(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {"type": "tool_use", "id": "toolu_task_1", "name": "Task"},
                },
            }
        )
        assert ev_start == []
        assert "toolu_task_1" not in parser.active_tools

        # 2. Full assistant Task tool_use classifies as SubAgentEvent(RUNNING).
        ev_sub_start = parser.feed_event(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_task_1",
                            "name": "Task",
                            "input": {
                                "subagent_type": "Explore",
                                "description": "Audit routes",
                                "prompt": "Check all auth guards",
                            },
                        }
                    ]
                },
            }
        )
        assert len(ev_sub_start) == 1
        assert isinstance(ev_sub_start[0], SubAgentEvent)
        for ev in ev_sub_start:
            await board.handle_event(ev)

        # 3. user tool_result completes the subagent cleanly.
        ev_sub_done = parser.feed_event(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_task_1",
                            "content": "All guards verified",
                            "is_error": False,
                        }
                    ]
                },
            }
        )
        for ev in ev_sub_done:
            await board.handle_event(ev)

        # 4. Subsequent thinking_delta and text_delta render normally (zero orphaned active tool!).
        for rec in (
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "整理子代理审计结果"},
                },
            },
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "全部鉴权守卫已通过检查。"},
                },
            },
        ):
            for ev in parser.feed_event(rec):
                await board.handle_event(ev)

        assert any("→ 💭 思考中：整理子代理审计结果" in t for t in tg.edits)
        card_final, _ = board.render_card()
        assert "→ ✍️ 生成回复中…" in card_final
    finally:
        await board.close()







