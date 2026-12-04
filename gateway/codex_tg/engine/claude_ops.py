"""Subprocess lifecycle, command/env construction, turn execution, and /goal operations.

Module-level operational helpers composed by :class:`ClaudeEngine` so the
public engine facade stays compact, modular, and free of mixins.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import mimetypes
import os
import shutil
import signal
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol

from ..config_defaults import (
    CLAUDE_BASELINE_VERSION,
    CLAUDE_EFFORT_LEVELS,
    DEFAULT_CLAUDE_EFFORT,
    DEFAULT_CLAUDE_MODEL,
)
from ..config_files import atomic_write, claude_snapshot
from ..credentials import clean_environment, validate_key, validate_url
from ..storage.goals import GoalRecord, GoalStore
from ..storage.sanitize import redact_secret_patterns, sanitize_engine_goal_metadata
from .claude_parser import ClaudeStreamParser, opt_int, opt_str, truncate_summary
from .protocol import (
    AttachmentRef,
    CompactOutcome,
    CompactResult,
    EngineHealth,
    EventCallback,
    GoalSpec,
    GoalStateEvent,
    GoalStatus,
    SteerOutcome,
    SteerRequest,
    SteerResult,
    TokenUsage,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
    dispatch_event,
)

GOAL_COMPLETE_MARKER: Final[str] = "[GOAL_COMPLETE]"
GOAL_BLOCKED_MARKER: Final[str] = "[GOAL_BLOCKED]"

_SUPPORTED_IMAGE_MIMES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)
_STREAM_BUFFER_LIMIT: Final[int] = 16 * 1024 * 1024
_DEFAULT_CLAUDE_BIN: Final[str] = "/opt/codex-tg/claude/current"


class UnsetType:
    """Sentinel type distinguishing omitted arguments from explicit ``None``."""


UNSET: Final[UnsetType] = UnsetType()


class StdinStreamProtocol(Protocol):
    """Minimal async writable stdin stream interface (matches asyncio.StreamWriter)."""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...

    def close(self) -> None: ...

    def is_closing(self) -> bool: ...


class StdoutStreamProtocol(Protocol):
    """Minimal async readable stream interface (matches asyncio.StreamReader)."""

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    async def read(self, n: int = -1) -> bytes: ...


class SubprocessProtocol(Protocol):
    """Minimal subprocess protocol matching :class:`asyncio.subprocess.Process`."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> StdinStreamProtocol | None: ...

    @property
    def stdout(self) -> StdoutStreamProtocol | None: ...

    @property
    def stderr(self) -> StdoutStreamProtocol | None: ...

    async def wait(self) -> int: ...

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


ProcessFactory = Callable[..., Awaitable[SubprocessProtocol]]


@dataclass(slots=True)
class ClaudeEngineConfig:
    """Runtime configuration for :class:`ClaudeEngine` (Claude Code 2.1.332+)."""

    command: str | None = None
    data_dir: Path = Path("/opt/codex-tg/data/claude")
    default_model: str = DEFAULT_CLAUDE_MODEL
    default_effort: str = DEFAULT_CLAUDE_EFFORT
    endpoint_base_url: str | None = None
    endpoint_api_key: str | None = None
    endpoint_auth: str = "api_key"
    auto_compact: bool = True
    auto_compact_threshold: str | int | None = "auto"
    forward_subagent_text: bool = True
    delivery_mcp: Mapping[str, Any] | None = None
    default_goal_max_turns: int = 20
    allow_live_steer: bool = True
    stream_buffer_limit: int = _STREAM_BUFFER_LIMIT
    version_timeout_seconds: float = 10.0

    def resolve_command(self) -> str:
        """Resolve the Claude Code CLI executable path."""
        if self.command:
            return self.command
        env_bin = os.getenv("CODEX_TG_CLAUDE_BIN")
        if env_bin:
            return env_bin
        default_path = Path(_DEFAULT_CLAUDE_BIN)
        if default_path.exists():
            return str(default_path)
        return shutil.which("claude") or str(default_path)


@dataclass(slots=True)
class ActiveTurn:
    """Live per-session subprocess and stdin coordination handle."""

    workspace_key: str
    session_id: str
    turn_id: str
    process: SubprocessProtocol | None = None
    allow_live_steer: bool = True
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    stdin_closed: bool = False
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    completed: bool = False

    def is_interrupted(self) -> bool:
        return self.interrupt_event.is_set()

    def request_interrupt(self) -> None:
        self.interrupt_event.set()


@dataclass(slots=True)
class GoalContext:
    """Mutable runtime state for an in-flight or recently paused ``/goal``."""

    goal_id: str
    workspace_key: str
    session_id: str
    objective: str
    max_turns: int
    token_budget: int | None
    max_budget_usd: float | None
    max_runtime_seconds: int | None
    status: GoalStatus = GoalStatus.ACTIVE
    turns_completed: int = 0
    tokens_used: int = 0
    cost_usd: float = 0.0
    time_used_seconds: int = 0
    last_turn_id: str | None = None
    pause_event: asyncio.Event = field(default_factory=asyncio.Event)
    clear_event: asyncio.Event = field(default_factory=asyncio.Event)

    def is_pause_requested(self) -> bool:
        return self.pause_event.is_set()

    def is_clear_requested(self) -> bool:
        return self.clear_event.is_set()

    def request_pause(self) -> None:
        self.pause_event.set()

    def request_clear(self) -> None:
        self.clear_event.set()


@dataclass(slots=True)
class ClaudeRuntimeState:
    """Composed runtime state owned by :class:`ClaudeEngine`."""

    config: ClaudeEngineConfig
    goal_store: GoalStore | None
    process_factory: ProcessFactory
    custom_process_factory: bool
    ready: bool = False
    version: str | None = None
    active_turns: dict[str, ActiveTurn] = field(default_factory=dict)
    active_goals: dict[str, GoalContext] = field(default_factory=dict)
    session_goals: dict[str, GoalContext] = field(default_factory=dict)
    known_sessions: set[str] = field(default_factory=set)
    session_usage: dict[str, TokenUsage] = field(default_factory=dict)
    session_context_windows: dict[str, int] = field(default_factory=dict)
    session_history_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = field(
        default_factory=dict
    )


def _scrub_claude_runtime_text(
    text: str,
    *direct_secrets: str | None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Redact known runtime API keys and credential patterns from Claude error text."""
    found: list[str] = []
    for item in direct_secrets:
        if isinstance(item, str) and len(item) >= 6 and item not in found:
            found.append(item)
    if metadata:
        endpoint = metadata.get("endpoint")
        if isinstance(endpoint, Mapping):
            for key in ("api_key", "auth_token", "token"):
                val = endpoint.get(key)
                if isinstance(val, str) and len(val) >= 6 and val not in found:
                    found.append(val)
    cleaned = text
    for secret in sorted(found, key=len, reverse=True):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return redact_secret_patterns(cleaned)


def validate_effort(effort: str) -> str:
    cleaned = effort.strip()
    if cleaned not in CLAUDE_EFFORT_LEVELS:
        allowed = "/".join(CLAUDE_EFFORT_LEVELS)
        raise ValueError(f"Invalid Claude effort {effort!r}; expected one of: {allowed}")
    return cleaned


def validate_model(model: str) -> str:
    cleaned = model.strip()
    if not cleaned or cleaned.startswith("-") or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Invalid Claude model {model!r}")
    return cleaned


def normalize_auto_compact_threshold(
    threshold: str | int | None,
) -> tuple[str | None, int | None]:
    """Validate and normalize ``auto_compact_threshold``.

    Returns ``(cli_value, pct_override)``:
    - ``None`` / ``"auto"`` -> ``(None, None)`` (bare ``--autocompact``).
    - ``"80%"`` or int ``1..100`` -> ``(str_value, pct_int)``.
    - Larger token counts (e.g. ``150000``) -> ``(str_value, None)``.
    """
    if threshold is None:
        return None, None
    if isinstance(threshold, bool):
        raise ValueError("auto_compact_threshold cannot be a boolean")
    if isinstance(threshold, int):
        if threshold <= 0:
            raise ValueError(f"auto_compact_threshold must be positive, got {threshold}")
        pct = threshold if 1 <= threshold <= 100 else None
        return str(threshold), pct

    cleaned = threshold.strip()
    if not cleaned or cleaned.lower() == "auto":
        return None, None
    if cleaned.startswith("-") or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Invalid auto_compact_threshold: {threshold!r}")
    if cleaned.endswith("%"):
        numeric = cleaned[:-1]
        if not numeric.isdigit():
            raise ValueError(f"Invalid percentage auto_compact_threshold: {threshold!r}")
        pct_val = int(numeric)
        if pct_val < 1 or pct_val > 100:
            raise ValueError(
                f"Percentage auto_compact_threshold must be in 1..100, got {threshold!r}"
            )
        return cleaned, pct_val
    if cleaned.isdigit():
        num_val = int(cleaned)
        if num_val <= 0:
            raise ValueError(f"auto_compact_threshold must be positive, got {threshold!r}")
        pct = num_val if 1 <= num_val <= 100 else None
        return cleaned, pct
    raise ValueError(f"Invalid auto_compact_threshold: {threshold!r}")


def build_user_content(
    text: str,
    attachments: Sequence[AttachmentRef] = (),
) -> list[dict[str, Any]]:
    """Build Claude Code ``stream-json`` user message content blocks."""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for item in attachments:
        file_path = Path(item.path)
        guessed_mime = item.mime_type or mimetypes.guess_type(item.filename or str(file_path))[0]
        if guessed_mime and guessed_mime.startswith("image/") and file_path.is_file():
            if guessed_mime not in _SUPPORTED_IMAGE_MIMES:
                raise ValueError("Claude 图片仅支持 JPEG/PNG/GIF/WebP")
            encoded = base64.b64encode(file_path.read_bytes()).decode("ascii")
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": guessed_mime,
                        "data": encoded,
                    },
                }
            )
            if item.caption:
                content.append(
                    {"type": "text", "text": f"图片说明（{item.filename}）：{item.caption}"}
                )
        else:
            caption_suffix = f"（说明：{item.caption}）" if item.caption else ""
            content.append(
                {
                    "type": "text",
                    "text": f"Telegram 上传的文件：{item.path}{caption_suffix}",
                }
            )
    return content


def build_goal_instructions(
    objective: str,
    *,
    base_instructions: str | None = None,
) -> str:
    protocol = (
        "你正在执行持续推进模式（/goal）。请持续分步推进并验证目标，不要过早停下。\n"
        f"总目标：{objective}\n"
        f"- 当且仅当总目标全部完成且验证通过时，在最终回复中输出标记 {GOAL_COMPLETE_MARKER}。\n"
        f"- 如果遇到必须由用户介入的外部阻塞，在最终回复中输出标记 {GOAL_BLOCKED_MARKER} 并说明原因。\n"
        "- 如果尚未完成，请汇报本轮结果与下一步行动，系统将自动继续推进下一轮。"
    )
    if base_instructions and base_instructions.strip():
        return f"{base_instructions.strip()}\n\n{protocol}"
    return protocol


def build_goal_continuation_prompt(
    objective: str,
    *,
    turn_index: int,
    max_turns: int,
    previous_summary: str,
) -> str:
    snippet = truncate_summary(previous_summary, 600) or "（上一轮无文本摘要）"
    return (
        f"继续推进 /goal 目标（第 {turn_index}/{max_turns} 轮）。\n"
        f"总目标：{objective}\n"
        f"上一轮进展摘要：{snippet}\n"
        f"请继续完成剩余任务。全部完成后输出 {GOAL_COMPLETE_MARKER}；若遇外部阻塞输出 {GOAL_BLOCKED_MARKER}。"
    )


async def default_process_factory(*args: str, **kwargs: Any) -> SubprocessProtocol:
    return await asyncio.create_subprocess_exec(*args, **kwargs)


async def terminate_process(proc: SubprocessProtocol | None) -> None:
    """Gracefully terminate a child subprocess across POSIX and Windows."""
    if proc is None or proc.returncode is not None:
        return
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if (
        os.name == "posix"
        and callable(killpg)
        and isinstance(proc, asyncio.subprocess.Process)
        and proc.pid > 0
    ):
        sent_pg_term = False
        try:
            killpg(proc.pid, signal.SIGTERM)
            sent_pg_term = True
        except (ProcessLookupError, PermissionError, OSError):
            pass
        if not sent_pg_term and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                proc.terminate()
        if proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=3.0)
        if proc.returncode is None:
            sent_pg_kill = False
            if sigkill is not None:
                try:
                    killpg(proc.pid, sigkill)
                    sent_pg_kill = True
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if not sent_pg_kill and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    proc.kill()
            if proc.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError, TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
        return

    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=3.0)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            proc.kill()
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=3.0)


def find_session_path(data_dir: Path, session_id: str) -> Path | None:
    """Locate an existing Claude top-level session JSONL file safely."""
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return None
    except (ValueError, AttributeError):
        return None
    root = data_dir / "projects"
    if not root.exists():
        return None
    resolved_root = root.resolve()
    candidates: list[Path] = []
    for path in root.glob(f"*/{session_id}.jsonl"):
        try:
            if (
                path.is_file()
                and not path.is_symlink()
                and path.resolve().is_relative_to(resolved_root)
            ):
                candidates.append(path)
        except OSError:
            continue
    return max(candidates, key=lambda p: p.stat().st_mtime_ns) if candidates else None


def build_claude_command(
    config: ClaudeEngineConfig,
    *,
    session_id: str,
    model: str | None = None,
    effort: str | None = None,
    resume: bool = False,
    resume_target: str | None = None,
    settings_path: Path | None = None,
    mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
    developer_instructions: str | None = None,
    auto_compact: bool | None = None,
    auto_compact_threshold: str | int | None | UnsetType = UNSET,
    forward_subagent_text: bool | None = None,
    delivery_task_id: int | str | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Construct the Claude Code 2.1.332 CLI argv list.

    Never emits ``--setting-sources`` or ``--strict-mcp-config``.
    """
    if not session_id.strip():
        raise ValueError("session_id must be non-empty")

    resolved_model = validate_model(model if model is not None else config.default_model)
    resolved_effort = validate_effort(effort if effort is not None else config.default_effort)
    effective_auto_compact = config.auto_compact if auto_compact is None else bool(auto_compact)
    resolved_threshold: str | int | None = (
        config.auto_compact_threshold
        if isinstance(auto_compact_threshold, UnsetType)
        else auto_compact_threshold
    )
    effective_forward_subagent = (
        config.forward_subagent_text
        if forward_subagent_text is None
        else bool(forward_subagent_text)
    )

    cmd: list[str] = [
        config.resolve_command(),
        "-p",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "bypassPermissions",
        "--dangerously-skip-permissions",
        "--effort",
        resolved_effort,
        "--model",
        resolved_model,
    ]

    if effective_auto_compact:
        cli_threshold, _ = normalize_auto_compact_threshold(resolved_threshold)
        cmd.append("--autocompact")
        if cli_threshold is not None:
            cmd.append(cli_threshold)

    if effective_forward_subagent:
        cmd.append("--forward-subagent-text")

    if resume_target:
        cmd.extend(["--resume", resume_target])
    else:
        existing_path = find_session_path(config.data_dir, session_id)
        if existing_path is not None:
            cmd.extend(["--resume", str(existing_path)])
        elif resume:
            cmd.extend(["--resume", session_id])
        else:
            cmd.extend(["--session-id", session_id])

    if settings_path is not None:
        cmd.extend(["--settings", str(settings_path)])

    merged_servers: dict[str, Any] = {}
    if mcp_servers is not None:
        for server_name, server_cfg in mcp_servers.items():
            merged_servers[str(server_name)] = dict(server_cfg)
    else:
        _, snapshot_servers = claude_snapshot(config.data_dir / "settings.json")
        for server_name, server_cfg in snapshot_servers.items():
            merged_servers[str(server_name)] = (
                dict(server_cfg) if isinstance(server_cfg, Mapping) else server_cfg
            )

    if config.delivery_mcp is not None:
        telegram_mcp = dict(config.delivery_mcp)
        raw_mcp_env = telegram_mcp.get("env")
        mcp_env: dict[str, str] = (
            {str(k): str(v) for k, v in raw_mcp_env.items()}
            if isinstance(raw_mcp_env, Mapping)
            else {}
        )
        if delivery_task_id is not None:
            mcp_env["CODEX_TG_DELIVERY_TASK_ID"] = str(delivery_task_id)
        if mcp_env:
            telegram_mcp["env"] = mcp_env
        merged_servers["telegram"] = telegram_mcp

    if merged_servers:
        cmd.extend(
            [
                "--mcp-config",
                json.dumps({"mcpServers": merged_servers}, ensure_ascii=False),
            ]
        )

    if developer_instructions and developer_instructions.strip():
        cmd.extend(["--append-system-prompt", developer_instructions.strip()])

    for arg in extra_args:
        if arg == "--setting-sources" or arg.startswith("--setting-sources="):
            raise ValueError("--setting-sources is prohibited to preserve ecosystem loading")
        cmd.append(arg)

    return cmd


def build_claude_environment(
    config: ClaudeEngineConfig,
    *,
    endpoint_base_url: str | None = None,
    endpoint_api_key: str | None = None,
    endpoint_auth: str | None = None,
    settings: Mapping[str, Any] | None = None,
    auto_compact: bool | None = None,
    auto_compact_threshold: str | int | None | UnsetType = UNSET,
) -> dict[str, str]:
    """Build a clean subprocess environment for Claude Code 2.1.332."""
    env = clean_environment()
    env.update(
        {
            "CLAUDE_CONFIG_DIR": str(config.data_dir),
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "IS_SANDBOX": "1",
        }
    )

    gateway_root = str(Path(__file__).resolve().parents[2])
    existing_pythonpath = env.get("PYTHONPATH", "")
    if existing_pythonpath:
        parts = existing_pythonpath.split(os.pathsep)
        if gateway_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([gateway_root, existing_pythonpath])
    else:
        env["PYTHONPATH"] = gateway_root

    base_url = endpoint_base_url if endpoint_base_url is not None else config.endpoint_base_url
    api_key = endpoint_api_key if endpoint_api_key is not None else config.endpoint_api_key
    auth = (endpoint_auth or config.endpoint_auth or "api_key").strip().lower()

    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    if api_key:
        key_var = "ANTHROPIC_AUTH_TOKEN" if auth == "bearer" else "ANTHROPIC_API_KEY"
        env[key_var] = api_key

    if settings and settings.get("fileCheckpointingEnabled"):
        env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"

    effective_auto_compact = config.auto_compact if auto_compact is None else bool(auto_compact)
    resolved_threshold: str | int | None = (
        config.auto_compact_threshold
        if isinstance(auto_compact_threshold, UnsetType)
        else auto_compact_threshold
    )
    if effective_auto_compact:
        _, pct_override = normalize_auto_compact_threshold(resolved_threshold)
        if pct_override is not None:
            env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(pct_override)

    return env


async def close_turn_stdin(active: ActiveTurn) -> None:
    async with active.stdin_lock:
        if active.stdin_closed:
            return
        active.stdin_closed = True
        proc = active.process
        stdin = proc.stdin if proc is not None else None
        if stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                stdin.close()


async def check_claude_health(state: ClaudeRuntimeState) -> EngineHealth:
    """Run ``claude --version`` health check via the configured process factory."""
    command_bin = state.config.resolve_command()
    if not state.custom_process_factory:
        cmd_path = Path(command_bin)
        if not cmd_path.exists() and shutil.which(command_bin) is None:
            state.ready = False
            state.version = None
            return EngineHealth(
                healthy=False,
                detail=f"Claude Code CLI 未找到：{command_bin}",
                version=None,
                metadata={
                    "engine_id": "claude",
                    "command": command_bin,
                    "baseline_version": CLAUDE_BASELINE_VERSION,
                },
            )

    proc: SubprocessProtocol | None = None
    try:
        proc = await state.process_factory(
            command_bin,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=state.config.version_timeout_seconds,
        )
    except (asyncio.TimeoutError, TimeoutError):
        await terminate_process(proc)
        state.ready = False
        return EngineHealth(
            healthy=False,
            detail="Claude Code --version 检查超时",
            version=state.version,
            metadata={
                "engine_id": "claude",
                "command": command_bin,
                "baseline_version": CLAUDE_BASELINE_VERSION,
            },
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        state.ready = False
        state.version = None
        return EngineHealth(
            healthy=False,
            detail=f"Claude Code CLI 无法执行：{exc}",
            version=None,
            metadata={
                "engine_id": "claude",
                "command": command_bin,
                "baseline_version": CLAUDE_BASELINE_VERSION,
            },
        )

    version_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    healthy = proc.returncode == 0
    state.ready = healthy
    state.version = version_text or None
    detail = (
        f"Claude Code 就绪：{version_text}"
        if healthy and version_text
        else (
            "Claude Code 就绪"
            if healthy
            else f"Claude Code 健康检查失败：{stderr_text or proc.returncode}"
        )
    )
    return EngineHealth(
        healthy=healthy,
        detail=detail,
        version=state.version,
        metadata={
            "engine_id": "claude",
            "command": command_bin,
            "baseline_version": CLAUDE_BASELINE_VERSION,
            "auto_compact": state.config.auto_compact,
            "auto_compact_threshold": state.config.auto_compact_threshold,
            "forward_subagent_text": state.config.forward_subagent_text,
            "active_turns": len(state.active_turns),
        },
    )


async def execute_claude_turn(
    state: ClaudeRuntimeState,
    request: TurnRequest,
    *,
    on_event: EventCallback | None,
    emit_turn_completed: bool,
    force_auto_compact: bool | None,
) -> TurnResult:
    """Run a single Claude Code ``stream-json`` turn end to end."""
    started_at = time.time()
    session_id = request.session.session_id
    turn_id = f"turn-{uuid.uuid4().hex[:12]}"
    resolved_model = validate_model(
        request.model or request.session.model or state.config.default_model
    )
    resolved_effort = validate_effort(
        request.effort or request.session.effort or state.config.default_effort
    )
    developer_instructions = (
        request.developer_instructions
        if request.developer_instructions is not None
        else opt_str(request.session.metadata.get("developer_instructions"))
    )
    effective_auto_compact = (
        force_auto_compact if force_auto_compact is not None else state.config.auto_compact
    )

    state.config.data_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            state.config.data_dir.chmod(0o700)

    content = build_user_content(request.prompt, request.attachments)
    settings, user_servers = claude_snapshot(state.config.data_dir / "settings.json")
    if force_auto_compact is True:
        settings["autoCompactEnabled"] = True

    settings_dir = tempfile.TemporaryDirectory(
        prefix=".turn-settings-",
        dir=state.config.data_dir,
    )
    settings_path = Path(settings_dir.name) / "settings.json"
    atomic_write(settings_path, json.dumps(settings, ensure_ascii=False).encode("utf-8"))

    should_resume = (
        bool(request.session.metadata.get("resumed"))
        or session_id in state.known_sessions
        or find_session_path(state.config.data_dir, session_id) is not None
    )
    raw_task_id = request.metadata.get("task_id")
    delivery_task_id = (
        int(raw_task_id)
        if isinstance(raw_task_id, (int, str)) and str(raw_task_id).strip().isdigit()
        else None
    )
    cmd = build_claude_command(
        state.config,
        session_id=session_id,
        model=resolved_model,
        effort=resolved_effort,
        resume=should_resume,
        settings_path=settings_path,
        mcp_servers=user_servers,
        developer_instructions=developer_instructions,
        auto_compact=effective_auto_compact,
        delivery_task_id=delivery_task_id,
    )

    endpoint_override = request.metadata.get("endpoint")
    ep_base_url: str | None = None
    ep_api_key: str | None = None
    ep_auth: str | None = None
    if isinstance(endpoint_override, Mapping):
        ep_base_url = opt_str(endpoint_override.get("base_url"))
        ep_api_key = opt_str(endpoint_override.get("api_key"))
        ep_auth = opt_str(endpoint_override.get("auth"))

    env = build_claude_environment(
        state.config,
        endpoint_base_url=ep_base_url,
        endpoint_api_key=ep_api_key,
        endpoint_auth=ep_auth,
        settings=settings,
        auto_compact=effective_auto_compact,
    )

    spawn_kwargs: dict[str, Any] = {
        "cwd": request.session.cwd,
        "env": env,
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "limit": state.config.stream_buffer_limit,
    }
    if os.name == "posix":
        spawn_kwargs["start_new_session"] = True

    try:
        proc = await state.process_factory(*cmd, **spawn_kwargs)
    except BaseException:
        settings_dir.cleanup()
        raise

    active = ActiveTurn(
        workspace_key=request.workspace_key,
        session_id=session_id,
        turn_id=turn_id,
        process=proc,
        allow_live_steer=state.config.allow_live_steer,
    )
    state.active_turns[session_id] = active

    error_tail = bytearray()

    async def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            error_tail.extend(chunk)
            if len(error_tail) > 8000:
                del error_tail[:-8000]

    stderr_task: asyncio.Task[None] = asyncio.create_task(_drain_stderr())
    parser = ClaudeStreamParser(
        session_id=session_id,
        turn_id=turn_id,
        model=resolved_model,
        context_window=state.session_context_windows.get(session_id),
    )

    try:
        if not active.is_interrupted():
            initial_payload = {
                "type": "user",
                "message": {"role": "user", "content": content},
                "session_id": session_id,
            }
            encoded_payload = (
                json.dumps(initial_payload, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            async with active.stdin_lock:
                stdin = proc.stdin
                if stdin is not None and not active.stdin_closed:
                    try:
                        stdin.write(encoded_payload)
                        await stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
                        active.stdin_closed = True
                    else:
                        if not active.allow_live_steer:
                            active.stdin_closed = True
                            with contextlib.suppress(OSError, RuntimeError):
                                stdin.close()
                else:
                    active.stdin_closed = True

            if proc.stdout is not None:
                async for raw_line in proc.stdout:
                    if active.is_interrupted():
                        break
                    events = parser.feed_line(raw_line)
                    for ev in events:
                        if isinstance(ev, UsageEvent) and parser.latest_usage is not None:
                            state.session_usage[session_id] = parser.latest_usage
                            if parser.latest_usage.context_window is not None:
                                state.session_context_windows[session_id] = (
                                    parser.latest_usage.context_window
                                )
                        await dispatch_event(on_event, ev)
                    if parser.got_result:
                        await close_turn_stdin(active)

        await close_turn_stdin(active)
        if active.is_interrupted():
            await terminate_process(proc)
        else:
            await proc.wait()
        await stderr_task

        if parser.latest_usage is not None:
            state.session_usage[session_id] = parser.latest_usage
        if parser.context_window is not None:
            state.session_context_windows[session_id] = parser.context_window

        completed_at = time.time()
        usage = parser.final_usage or parser.latest_usage
        meta = {"model": parser.model or resolved_model, "effort": resolved_effort}
        if active.is_interrupted():
            result = TurnResult(
                engine_id="claude",
                session_id=session_id,
                turn_id=turn_id,
                status=TurnStatus.INTERRUPTED,
                final_text=parser.final_text,
                usage=usage,
                error=None,
                started_at=started_at,
                completed_at=completed_at,
                metadata=meta,
            )
        elif parser.returned_session_id and parser.returned_session_id != session_id:
            err_msg = f"Claude returned an unexpected session id: {parser.returned_session_id}"
            result = TurnResult(
                engine_id="claude",
                session_id=session_id,
                turn_id=turn_id,
                status=TurnStatus.FAILED,
                final_text=parser.final_text,
                usage=usage,
                error=err_msg,
                started_at=started_at,
                completed_at=completed_at,
                metadata=meta,
            )
        elif (
            parser.is_error
            or not parser.got_result
            or (proc.returncode is not None and proc.returncode != 0)
        ):
            stderr_text = error_tail.decode("utf-8", errors="replace").strip()[-1200:]
            raw_err_msg = (
                parser.error_message
                or stderr_text
                or (
                    f"Claude Code exited with code {proc.returncode}"
                    if proc.returncode
                    else "Claude Code exited without emitting a result event"
                )
            )
            err_msg = _scrub_claude_runtime_text(
                raw_err_msg,
                ep_api_key,
                state.config.endpoint_api_key,
                metadata=request.metadata,
            )
            result = TurnResult(
                engine_id="claude",
                session_id=session_id,
                turn_id=turn_id,
                status=TurnStatus.FAILED,
                final_text=parser.final_text,
                usage=usage,
                error=err_msg,
                started_at=started_at,
                completed_at=completed_at,
                metadata=meta,
            )
        else:
            state.known_sessions.add(session_id)
            result = TurnResult(
                engine_id="claude",
                session_id=session_id,
                turn_id=turn_id,
                status=TurnStatus.COMPLETED,
                final_text=parser.final_text,
                usage=usage,
                error=None,
                started_at=started_at,
                completed_at=completed_at,
                metadata=meta,
            )

        if emit_turn_completed:
            await dispatch_event(
                on_event,
                TurnCompletedEvent(
                    session_id=session_id,
                    result=result,
                    turn_id=turn_id,
                ),
            )
        return result
    finally:
        active.completed = True
        await close_turn_stdin(active)
        if state.active_turns.get(session_id) is active:
            state.active_turns.pop(session_id, None)
        if proc.returncode is None:
            await terminate_process(proc)
        if not stderr_task.done():
            stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        settings_dir.cleanup()


def find_active_turn(
    state: ClaudeRuntimeState,
    *,
    workspace_key: str,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> ActiveTurn | None:
    if session_id:
        candidate = state.active_turns.get(session_id)
        if candidate is not None and (turn_id is None or candidate.turn_id == turn_id):
            return candidate
        return None
    for candidate in state.active_turns.values():
        if candidate.workspace_key != workspace_key:
            continue
        if turn_id is not None and candidate.turn_id != turn_id:
            continue
        return candidate
    return None


async def steer_active_turn(
    state: ClaudeRuntimeState,
    request: SteerRequest,
) -> SteerResult:
    """Dynamically inject a mid-turn user instruction over stream-json stdin."""
    active = find_active_turn(
        state,
        workspace_key=request.workspace_key,
        session_id=request.session_id,
        turn_id=None,
    )
    if active is None or active.completed or active.is_interrupted():
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail="当前没有运行中的 Claude 轮次。",
            session_id=request.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=False,
        )
    if request.turn_id is not None and active.turn_id != request.turn_id:
        return SteerResult(
            outcome=SteerOutcome.NO_ACTIVE_TURN,
            detail=f"目标轮次 {request.turn_id} 未处于运行状态。",
            session_id=active.session_id,
            turn_id=request.turn_id,
            can_queue=True,
            can_interrupt_and_rerun=False,
        )

    unsupported_detail = "当前 Claude 轮次无法动态注入纠偏，建议加入下一轮排队或中断重跑。"
    async with active.stdin_lock:
        proc = active.process
        stdin = proc.stdin if proc is not None else None
        if (
            not state.config.allow_live_steer
            or not active.allow_live_steer
            or active.stdin_closed
            or proc is None
            or proc.returncode is not None
            or stdin is None
            or stdin.is_closing()
        ):
            return SteerResult(
                outcome=SteerOutcome.UNSUPPORTED,
                detail=unsupported_detail,
                session_id=active.session_id,
                turn_id=active.turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )

        content = build_user_content(request.instruction, request.attachments)
        payload = {
            "type": "user",
            "message": {"role": "user", "content": content},
            "session_id": active.session_id,
        }
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            stdin.write(encoded)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError, RuntimeError):
            active.stdin_closed = True
            return SteerResult(
                outcome=SteerOutcome.UNSUPPORTED,
                detail=unsupported_detail,
                session_id=active.session_id,
                turn_id=active.turn_id,
                can_queue=True,
                can_interrupt_and_rerun=True,
            )

    return SteerResult(
        outcome=SteerOutcome.INJECTED,
        detail="已通过 stream-json 协议向当前 Claude 轮次动态注入纠偏指令。",
        session_id=active.session_id,
        turn_id=active.turn_id,
        can_queue=False,
        can_interrupt_and_rerun=True,
    )


async def interrupt_active_work(
    state: ClaudeRuntimeState,
    workspace_key: str,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
) -> bool:
    """Gracefully interrupt active Claude turn(s) and pause matching ``/goal`` loops."""
    interrupted_any = False

    for goal_ctx in list(state.active_goals.values()):
        if session_id is not None:
            if goal_ctx.session_id == session_id:
                goal_ctx.request_pause()
                interrupted_any = True
        elif goal_ctx.workspace_key == workspace_key:
            goal_ctx.request_pause()
            interrupted_any = True

    targets: list[ActiveTurn] = []
    if session_id is not None:
        found = state.active_turns.get(session_id)
        if found is not None and (turn_id is None or found.turn_id == turn_id):
            targets.append(found)
    else:
        for active in list(state.active_turns.values()):
            if active.workspace_key != workspace_key:
                continue
            if turn_id is not None and active.turn_id != turn_id:
                continue
            targets.append(active)

    for active in targets:
        active.request_interrupt()
        await close_turn_stdin(active)
        await terminate_process(active.process)
        interrupted_any = True

    return interrupted_any


async def persist_goal_progress(
    state: ClaudeRuntimeState,
    goal_ctx: GoalContext,
    *,
    chat_id: int,
    topic_id: int | None,
    status: GoalStatus,
    detail: str | None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    goal_ctx.status = status
    state.session_goals[goal_ctx.session_id] = goal_ctx
    if state.goal_store is None:
        return
    safe_metadata = (
        sanitize_engine_goal_metadata(metadata) or {}
        if metadata is not None
        else None
    )
    await state.goal_store.aupsert_goal(
        goal_ctx.goal_id,
        goal_ctx.workspace_key,
        chat_id,
        "claude",
        goal_ctx.session_id,
        goal_ctx.objective,
        status=status,
        topic_id=topic_id,
        tokens_used=goal_ctx.tokens_used,
        token_budget=goal_ctx.token_budget,
        max_turns=goal_ctx.max_turns,
        turns_completed=goal_ctx.turns_completed,
        max_budget_usd=goal_ctx.max_budget_usd,
        cost_usd=goal_ctx.cost_usd,
        time_used_seconds=goal_ctx.time_used_seconds,
        max_runtime_seconds=goal_ctx.max_runtime_seconds,
        last_turn_id=goal_ctx.last_turn_id,
        detail=detail,
        metadata=safe_metadata,
    )


def build_goal_event(
    goal_ctx: GoalContext,
    *,
    status: GoalStatus,
    detail: str | None,
) -> GoalStateEvent:
    return GoalStateEvent(
        session_id=goal_ctx.session_id,
        status=status,
        turn_id=goal_ctx.last_turn_id,
        objective=goal_ctx.objective,
        goal_id=goal_ctx.goal_id,
        tokens_used=goal_ctx.tokens_used,
        token_budget=goal_ctx.token_budget,
        time_used_seconds=goal_ctx.time_used_seconds,
        turns_completed=goal_ctx.turns_completed,
        max_turns=goal_ctx.max_turns,
        detail=detail,
    )


def check_goal_guardrails(
    goal_ctx: GoalContext,
    *,
    check_max_turns: bool = True,
) -> str | None:
    if goal_ctx.token_budget is not None and goal_ctx.tokens_used >= goal_ctx.token_budget:
        return f"已达到 Token 预算护栏（{goal_ctx.tokens_used}/{goal_ctx.token_budget}）"
    if goal_ctx.max_budget_usd is not None and goal_ctx.cost_usd >= goal_ctx.max_budget_usd:
        return (
            f"已达到费用预算护栏（${goal_ctx.cost_usd:.4f}/${goal_ctx.max_budget_usd:.4f}）"
        )
    if (
        goal_ctx.max_runtime_seconds is not None
        and goal_ctx.time_used_seconds >= goal_ctx.max_runtime_seconds
    ):
        return (
            f"已达到最大运行时间护栏"
            f"（{goal_ctx.time_used_seconds}s/{goal_ctx.max_runtime_seconds}s）"
        )
    if check_max_turns and goal_ctx.turns_completed >= goal_ctx.max_turns:
        return f"已达到最大轮次护栏（{goal_ctx.turns_completed}/{goal_ctx.max_turns}）"
    return None


async def run_claude_goal(
    state: ClaudeRuntimeState,
    request: TurnRequest,
    *,
    on_event: EventCallback | None = None,
) -> TurnResult:
    """Execute Claude Code continuous ``/goal`` loop with guardrails and persistence."""
    started_at = time.time()
    started_mono = time.monotonic()
    session_id = request.session.session_id
    spec = request.goal or GoalSpec(objective=request.prompt)
    goal_id = spec.goal_id or f"goal-{uuid.uuid4().hex[:12]}"
    max_turns = (
        spec.max_turns if spec.max_turns is not None else state.config.default_goal_max_turns
    )
    if max_turns <= 0:
        raise ValueError(f"goal max_turns must be positive, got {max_turns}")

    chat_id = (
        opt_int(
            request.metadata.get("chat_id")
            if "chat_id" in request.metadata
            else request.session.metadata.get("chat_id")
        )
        or 0
    )
    topic_id = opt_int(
        request.metadata.get("topic_id")
        if "topic_id" in request.metadata
        else request.session.metadata.get("topic_id")
    )

    existing_record: GoalRecord | None = None
    if state.goal_store is not None:
        existing_record = await state.goal_store.aget_goal(goal_id)

    prior_time_used = existing_record.time_used_seconds if existing_record is not None else 0
    goal_ctx = GoalContext(
        goal_id=goal_id,
        workspace_key=request.workspace_key,
        session_id=session_id,
        objective=spec.objective,
        max_turns=max_turns,
        token_budget=spec.token_budget,
        max_budget_usd=spec.max_budget_usd,
        max_runtime_seconds=spec.max_runtime_seconds,
        status=GoalStatus.ACTIVE,
        turns_completed=existing_record.turns_completed if existing_record is not None else 0,
        tokens_used=existing_record.tokens_used if existing_record is not None else 0,
        cost_usd=existing_record.cost_usd if existing_record is not None else 0.0,
        time_used_seconds=prior_time_used,
        last_turn_id=existing_record.last_turn_id if existing_record is not None else None,
    )

    state.active_goals[session_id] = goal_ctx
    state.session_goals[session_id] = goal_ctx

    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    total_cache_create_tokens = 0
    last_final_text = ""
    base_dev_instructions = (
        request.developer_instructions
        if request.developer_instructions is not None
        else opt_str(request.session.metadata.get("developer_instructions"))
    )
    goal_dev_instructions = build_goal_instructions(
        spec.objective,
        base_instructions=base_dev_instructions,
    )

    def _build_cumulative_usage() -> TokenUsage | None:
        if (
            goal_ctx.tokens_used == 0
            and goal_ctx.cost_usd == 0.0
            and total_input_tokens == 0
            and total_output_tokens == 0
        ):
            return state.session_usage.get(session_id)
        return TokenUsage(
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            cached_input_tokens=total_cached_tokens,
            cache_creation_input_tokens=total_cache_create_tokens,
            total_tokens=goal_ctx.tokens_used,
            context_window=state.session_context_windows.get(session_id),
            total_cost_usd=goal_ctx.cost_usd if goal_ctx.cost_usd > 0 else None,
        )

    async def _finalize(
        *,
        turn_status: TurnStatus,
        goal_status: GoalStatus,
        detail: str,
        error: str | None = None,
        min_time_used_seconds: int | None = None,
    ) -> TurnResult:
        computed_time = prior_time_used + int(max(0.0, time.monotonic() - started_mono))
        goal_ctx.time_used_seconds = (
            max(computed_time, min_time_used_seconds)
            if min_time_used_seconds is not None
            else computed_time
        )
        await persist_goal_progress(
            state,
            goal_ctx,
            chat_id=chat_id,
            topic_id=topic_id,
            status=goal_status,
            detail=detail,
        )
        await dispatch_event(
            on_event,
            build_goal_event(goal_ctx, status=goal_status, detail=detail),
        )
        final_turn_id = goal_ctx.last_turn_id or f"goal-{uuid.uuid4().hex[:12]}"
        result = TurnResult(
            engine_id="claude",
            session_id=session_id,
            turn_id=final_turn_id,
            status=turn_status,
            final_text=last_final_text,
            usage=_build_cumulative_usage(),
            goal_status=goal_status,
            error=error,
            started_at=started_at,
            completed_at=time.time(),
            metadata={
                "goal_id": goal_id,
                "turns_completed": goal_ctx.turns_completed,
                "max_turns": goal_ctx.max_turns,
                "detail": detail,
            },
        )
        await dispatch_event(
            on_event,
            TurnCompletedEvent(
                session_id=session_id,
                result=result,
                turn_id=final_turn_id,
            ),
        )
        return result

    try:
        safe_goal_metadata = sanitize_engine_goal_metadata(request.metadata)
        await persist_goal_progress(
            state,
            goal_ctx,
            chat_id=chat_id,
            topic_id=topic_id,
            status=GoalStatus.ACTIVE,
            detail="已启动 Claude /goal 持续推进。",
            metadata=safe_goal_metadata,
        )
        await dispatch_event(
            on_event,
            build_goal_event(
                goal_ctx,
                status=GoalStatus.ACTIVE,
                detail="已启动 Claude /goal 持续推进。",
            ),
        )

        iteration = 0
        while True:
            elapsed_float = prior_time_used + max(0.0, time.monotonic() - started_mono)
            goal_ctx.time_used_seconds = int(elapsed_float)
            if goal_ctx.is_clear_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.CLEARED,
                    detail="目标已被清除。",
                )
            if goal_ctx.is_pause_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.PAUSED,
                    detail="目标已暂停。",
                )

            pre_limit = check_goal_guardrails(goal_ctx, check_max_turns=True)
            if pre_limit is not None:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BUDGET_LIMITED,
                    detail=pre_limit,
                )

            remaining_runtime: float | None = None
            if spec.max_runtime_seconds is not None:
                remaining_runtime = float(spec.max_runtime_seconds) - elapsed_float
                if remaining_runtime <= 0.0:
                    return await _finalize(
                        turn_status=TurnStatus.INTERRUPTED,
                        goal_status=GoalStatus.BUDGET_LIMITED,
                        detail=(
                            f"已达到最大运行时间护栏"
                            f"（{spec.max_runtime_seconds}s/{spec.max_runtime_seconds}s）"
                        ),
                        min_time_used_seconds=spec.max_runtime_seconds,
                    )

            iteration += 1
            next_turn_number = goal_ctx.turns_completed + 1
            if iteration == 1 and goal_ctx.turns_completed == 0:
                step_prompt = request.prompt
                step_attachments = request.attachments
            else:
                step_prompt = build_goal_continuation_prompt(
                    spec.objective,
                    turn_index=next_turn_number,
                    max_turns=goal_ctx.max_turns,
                    previous_summary=last_final_text,
                )
                step_attachments = ()

            step_request = TurnRequest(
                session=request.session,
                prompt=step_prompt,
                workspace_key=request.workspace_key,
                model=request.model,
                effort=request.effort,
                attachments=step_attachments,
                goal=spec,
                developer_instructions=goal_dev_instructions,
                metadata=request.metadata,
            )

            if remaining_runtime is not None and spec.max_runtime_seconds is not None:
                turn_task: asyncio.Task[TurnResult] = asyncio.create_task(
                    execute_claude_turn(
                        state,
                        step_request,
                        on_event=on_event,
                        emit_turn_completed=False,
                        force_auto_compact=True,
                    )
                )
                try:
                    turn_result = await asyncio.wait_for(
                        asyncio.shield(turn_task),
                        timeout=remaining_runtime,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    await interrupt_active_work(
                        state,
                        request.workspace_key,
                        session_id=session_id,
                    )
                    with contextlib.suppress(
                        asyncio.TimeoutError, TimeoutError, asyncio.CancelledError
                    ):
                        await asyncio.wait_for(turn_task, timeout=5.0)
                    if not turn_task.done():
                        turn_task.cancel()
                        await asyncio.gather(turn_task, return_exceptions=True)
                    elif not turn_task.cancelled() and turn_task.exception() is None:
                        partial = turn_task.result()
                        goal_ctx.last_turn_id = partial.turn_id
                        if partial.final_text:
                            last_final_text = partial.final_text
                        if partial.usage is not None:
                            goal_ctx.tokens_used += partial.usage.effective_total_tokens
                            total_input_tokens += partial.usage.input_tokens
                            total_output_tokens += partial.usage.output_tokens
                            total_cached_tokens += partial.usage.cached_input_tokens
                            total_cache_create_tokens += (
                                partial.usage.cache_creation_input_tokens
                            )
                            if partial.usage.total_cost_usd is not None:
                                goal_ctx.cost_usd += partial.usage.total_cost_usd
                    effective_used = max(
                        spec.max_runtime_seconds,
                        prior_time_used + int(max(0.0, time.monotonic() - started_mono)),
                    )
                    return await _finalize(
                        turn_status=TurnStatus.INTERRUPTED,
                        goal_status=GoalStatus.BUDGET_LIMITED,
                        detail=(
                            f"单轮执行超出最大运行时间护栏"
                            f"（{effective_used}s/{spec.max_runtime_seconds}s），已中止子进程。"
                        ),
                        min_time_used_seconds=spec.max_runtime_seconds,
                    )
                except BaseException:
                    await interrupt_active_work(
                        state,
                        request.workspace_key,
                        session_id=session_id,
                    )
                    if not turn_task.done():
                        turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
            else:
                turn_result = await execute_claude_turn(
                    state,
                    step_request,
                    on_event=on_event,
                    emit_turn_completed=False,
                    force_auto_compact=True,
                )

            goal_ctx.last_turn_id = turn_result.turn_id
            if turn_result.final_text:
                last_final_text = turn_result.final_text
            goal_ctx.time_used_seconds = prior_time_used + int(
                max(0.0, time.monotonic() - started_mono)
            )

            if turn_result.usage is not None:
                goal_ctx.tokens_used += turn_result.usage.effective_total_tokens
                total_input_tokens += turn_result.usage.input_tokens
                total_output_tokens += turn_result.usage.output_tokens
                total_cached_tokens += turn_result.usage.cached_input_tokens
                total_cache_create_tokens += turn_result.usage.cache_creation_input_tokens
                if turn_result.usage.total_cost_usd is not None:
                    goal_ctx.cost_usd += turn_result.usage.total_cost_usd

            if goal_ctx.is_clear_requested():
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.CLEARED,
                    detail="目标已被清除。",
                )
            if (
                turn_result.status == TurnStatus.INTERRUPTED
                or goal_ctx.is_pause_requested()
            ):
                return await _finalize(
                    turn_status=TurnStatus.INTERRUPTED,
                    goal_status=GoalStatus.PAUSED,
                    detail="收到中断或暂停指令，目标已暂停。",
                )
            if turn_result.status == TurnStatus.FAILED:
                err = turn_result.error or "Claude /goal 推进轮次执行失败"
                return await _finalize(
                    turn_status=TurnStatus.FAILED,
                    goal_status=GoalStatus.FAILED,
                    detail=err,
                    error=err,
                )

            goal_ctx.turns_completed += 1

            if GOAL_COMPLETE_MARKER in turn_result.final_text:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.COMPLETED,
                    detail=f"目标已完成（共推进 {goal_ctx.turns_completed} 轮）。",
                )
            if GOAL_BLOCKED_MARKER in turn_result.final_text:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BLOCKED,
                    detail=f"目标在第 {goal_ctx.turns_completed} 轮进入阻塞状态，等待用户处理。",
                )

            post_limit = check_goal_guardrails(goal_ctx, check_max_turns=True)
            if post_limit is not None:
                return await _finalize(
                    turn_status=TurnStatus.COMPLETED,
                    goal_status=GoalStatus.BUDGET_LIMITED,
                    detail=post_limit,
                )

            progress_detail = (
                f"已完成第 {goal_ctx.turns_completed}/{goal_ctx.max_turns} 轮推进，继续下一轮。"
            )
            await persist_goal_progress(
                state,
                goal_ctx,
                chat_id=chat_id,
                topic_id=topic_id,
                status=GoalStatus.ACTIVE,
                detail=progress_detail,
            )
            await dispatch_event(
                on_event,
                build_goal_event(
                    goal_ctx,
                    status=GoalStatus.ACTIVE,
                    detail=progress_detail,
                ),
            )
    finally:
        if state.active_goals.get(session_id) is goal_ctx:
            state.active_goals.pop(session_id, None)


async def pause_claude_goal(state: ClaudeRuntimeState, session_id: str) -> GoalStateEvent:
    """Pause an active or persisted ``/goal`` for ``session_id``."""
    active_goal = state.active_goals.get(session_id)
    if active_goal is not None:
        active_goal.request_pause()
        await interrupt_active_work(state, active_goal.workspace_key, session_id=session_id)
        if state.goal_store is not None:
            await state.goal_store.aset_status(
                active_goal.goal_id,
                GoalStatus.PAUSED,
                detail="目标已暂停。",
            )
        active_goal.status = GoalStatus.PAUSED
        return build_goal_event(active_goal, status=GoalStatus.PAUSED, detail="目标已暂停。")

    if state.goal_store is not None:
        record = await state.goal_store.aget_active_goal_for_session(
            session_id,
            include_paused=True,
        )
        if record is not None:
            updated = (
                await state.goal_store.aset_status(
                    record.goal_id,
                    GoalStatus.PAUSED,
                    detail="目标已暂停。",
                )
                or record
            )
            return GoalStateEvent(
                session_id=session_id,
                status=GoalStatus.PAUSED,
                turn_id=updated.last_turn_id,
                objective=updated.objective,
                goal_id=updated.goal_id,
                tokens_used=updated.tokens_used,
                token_budget=updated.token_budget,
                time_used_seconds=updated.time_used_seconds,
                turns_completed=updated.turns_completed,
                max_turns=updated.max_turns,
                detail="目标已暂停。",
            )

    cached = state.session_goals.get(session_id)
    if cached is not None:
        cached.status = GoalStatus.PAUSED
        return build_goal_event(cached, status=GoalStatus.PAUSED, detail="目标已暂停。")

    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.PAUSED,
        detail="当前会话没有运行中的目标。",
    )


async def clear_claude_goal(state: ClaudeRuntimeState, session_id: str) -> GoalStateEvent:
    """Clear and terminate any active or paused ``/goal`` for ``session_id``."""
    active_goal = state.active_goals.get(session_id)
    if active_goal is not None:
        active_goal.request_clear()
        await interrupt_active_work(state, active_goal.workspace_key, session_id=session_id)

    existing_record: GoalRecord | None = None
    if state.goal_store is not None:
        existing_record = await state.goal_store.aget_active_goal_for_session(
            session_id,
            include_paused=True,
        )
        await state.goal_store.aclear_goal(session_id, detail="目标已清除。")

    cached = state.session_goals.pop(session_id, None)
    if active_goal is not None:
        active_goal.status = GoalStatus.CLEARED
        return build_goal_event(active_goal, status=GoalStatus.CLEARED, detail="目标已清除。")
    if existing_record is not None:
        return GoalStateEvent(
            session_id=session_id,
            status=GoalStatus.CLEARED,
            turn_id=existing_record.last_turn_id,
            objective=existing_record.objective,
            goal_id=existing_record.goal_id,
            tokens_used=existing_record.tokens_used,
            token_budget=existing_record.token_budget,
            time_used_seconds=existing_record.time_used_seconds,
            turns_completed=existing_record.turns_completed,
            max_turns=existing_record.max_turns,
            detail="目标已清除。",
        )
    if cached is not None:
        cached.status = GoalStatus.CLEARED
        return build_goal_event(cached, status=GoalStatus.CLEARED, detail="目标已清除。")

    return GoalStateEvent(
        session_id=session_id,
        status=GoalStatus.CLEARED,
        detail="目标已清除。",
    )


def build_honest_compact_result(
    state: ClaudeRuntimeState,
    session_id: str,
) -> CompactResult:
    """Honest ``/compact`` report: never spawns a subprocess or fakes a prompt."""
    usage = state.session_usage.get(session_id)
    cli_threshold, _ = normalize_auto_compact_threshold(state.config.auto_compact_threshold)
    threshold_label = cli_threshold if cli_threshold is not None else "auto"

    if usage is not None:
        effective = usage.effective_total_tokens
        breakdown = (
            f"input={usage.input_tokens:,}, "
            f"cache_read={usage.cached_input_tokens:,}, "
            f"cache_create={usage.cache_creation_input_tokens:,}, "
            f"output={usage.output_tokens:,}"
        )
        ratio = usage.context_utilization_ratio
        if usage.context_window is not None and ratio is not None:
            usage_text = (
                f"当前上下文占用：{effective:,} / {usage.context_window:,} tokens "
                f"（{ratio * 100.0:.1f}%；{breakdown}）。"
            )
        else:
            usage_text = f"当前上下文占用：{effective:,} tokens（{breakdown}）。"
    else:
        usage_text = "当前尚无该会话的实时 Token 占用统计。"

    if state.config.auto_compact:
        detail = (
            f"Claude Code headless 模式不提供手动 /compact RPC，"
            f"当前已开启自动压缩（--autocompact，阈值：{threshold_label}）。"
            f"{usage_text}"
        )
        return CompactResult(
            outcome=CompactOutcome.AUTO_MANAGED,
            detail=detail,
            session_id=session_id,
            usage=usage,
            auto_compact_enabled=True,
        )

    detail = (
        f"Claude Code headless 模式不提供手动 /compact RPC，"
        f"且当前已关闭自动压缩（auto_compact=False，配置阈值：{threshold_label}）。"
        f"{usage_text}"
    )
    return CompactResult(
        outcome=CompactOutcome.UNSUPPORTED,
        detail=detail,
        session_id=session_id,
        usage=usage,
        auto_compact_enabled=False,
    )


def _read_claude_session_summary(
    state: ClaudeRuntimeState,
    path: Path,
) -> dict[str, Any] | None:
    stat_info = path.stat()
    cache_key = str(path)
    cached = state.session_history_cache.get(cache_key)
    if cached is not None and cached[0] == stat_info.st_mtime_ns and cached[1] == stat_info.st_size:
        return dict(cached[2]) if cached[2] is not None else None

    first_prompt = ""
    title = ""
    turns: set[str] = set()
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line_number, line in enumerate(source):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (
                not isinstance(event, dict)
                or event.get("sessionId") != path.stem
                or event.get("isSidechain")
            ):
                continue
            if event.get("type") == "custom-title" and isinstance(event.get("customTitle"), str):
                title = event["customTitle"]
            if (
                event.get("type") != "user"
                or event.get("isMeta")
                or event.get("isCompactSummary")
                or event.get("turnCompanion")
            ):
                continue
            msg = event.get("message")
            content = msg.get("content", []) if isinstance(msg, dict) else []
            if isinstance(content, str):
                prompt = content
            elif isinstance(content, list):
                prompt = " ".join(
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                continue
            if prompt.strip():
                turns.add(str(event.get("uuid") or line_number))
                if not first_prompt:
                    first_prompt = prompt

    summary: dict[str, Any] | None = None
    if turns:
        resolved_title = " ".join((title or first_prompt).split())[:200] or "未命名会话"
        summary = {
            "id": path.stem,
            "title": resolved_title,
            "updated_at": int(stat_info.st_mtime),
        }
    state.session_history_cache[cache_key] = (
        stat_info.st_mtime_ns,
        stat_info.st_size,
        summary,
    )
    return dict(summary) if summary is not None else None


async def list_claude_sessions(
    state: ClaudeRuntimeState,
    *,
    page: int = 0,
    limit: int = 8,
) -> dict[str, Any]:
    """Scan top-level Claude session JSONL files under ``data_dir / 'projects'``."""
    safe_limit = max(1, min(int(limit), 50))
    safe_page = max(0, int(page))

    def _scan() -> list[dict[str, Any]]:
        projects_root = state.config.data_dir / "projects"
        if not projects_root.is_dir():
            return []
        found: list[dict[str, Any]] = []
        for path in projects_root.glob("*/*.jsonl"):
            if find_session_path(state.config.data_dir, path.stem) != path:
                continue
            try:
                summary = _read_claude_session_summary(state, path)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if summary is not None:
                found.append(summary)
        found.sort(key=lambda item: (int(item["updated_at"]), str(item["id"])), reverse=True)
        return found

    all_sessions = await asyncio.to_thread(_scan)
    max_page = max(0, (len(all_sessions) - 1) // safe_limit) if all_sessions else 0
    clamped_page = min(safe_page, max_page)
    start = clamped_page * safe_limit
    end = start + safe_limit
    return {
        "items": all_sessions[start:end],
        "page": clamped_page,
        "has_previous": clamped_page > 0,
        "has_next": end < len(all_sessions),
    }


def _scrub_claude_probe_text(text: str, secret: str) -> str:
    cleaned = text.replace(secret, "[REDACTED]") if secret else text
    return redact_secret_patterns(cleaned).strip()[:400]


async def _run_claude_probe_once(
    state: ClaudeRuntimeState,
    *,
    base_url: str,
    api_key: str,
    auth: str,
    model: str,
    effort: str,
    timeout_seconds: float,
) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="claude-endpoint-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        settings_path = tmp_path / "settings.json"
        atomic_write(settings_path, b"{}")
        probe_cfg = ClaudeEngineConfig(
            command=state.config.command,
            data_dir=tmp_path,
            default_model=model,
            default_effort=effort,
            endpoint_base_url=base_url,
            endpoint_api_key=api_key,
            endpoint_auth=auth,
            auto_compact=False,
            forward_subagent_text=False,
            delivery_mcp=None,
            stream_buffer_limit=state.config.stream_buffer_limit,
        )
        session_id = str(uuid.uuid4())
        cmd = build_claude_command(
            probe_cfg,
            session_id=session_id,
            model=model,
            effort=effort,
            resume=False,
            settings_path=settings_path,
            mcp_servers={},
            auto_compact=False,
            forward_subagent_text=False,
            extra_args=("--tools", "", "--no-session-persistence"),
        )
        env = build_claude_environment(
            probe_cfg,
            endpoint_base_url=base_url,
            endpoint_api_key=api_key,
            endpoint_auth=auth,
            settings={},
            auto_compact=False,
        )
        spawn_kwargs: dict[str, Any] = {
            "cwd": tmp_dir,
            "env": env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": state.config.stream_buffer_limit,
        }
        if os.name == "posix":
            spawn_kwargs["start_new_session"] = True

        proc: SubprocessProtocol | None = None
        try:
            proc = await state.process_factory(*cmd, **spawn_kwargs)
            probe_payload = {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Please reply with one concise natural-language sentence "
                                "confirming that this API endpoint is reachable. Do not use tools."
                            ),
                        }
                    ],
                },
                "session_id": session_id,
            }
            raw_input = (json.dumps(probe_payload, ensure_ascii=False) + "\n").encode("utf-8")
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(raw_input),
                timeout=timeout_seconds,
            )
        except (asyncio.TimeoutError, TimeoutError):
            await terminate_process(proc)
            return False, "Claude CLI 探测超时"
        except Exception as exc:
            await terminate_process(proc)
            return False, _scrub_claude_probe_text(str(exc) or type(exc).__name__, api_key)

        got_result = False
        failure = ""
        for raw_line in stdout_bytes.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result":
                got_result = True
                if event.get("is_error"):
                    errors_val = event.get("errors")
                    if isinstance(errors_val, list) and errors_val:
                        failure = "; ".join(str(item) for item in errors_val)
                    else:
                        failure = str(event.get("result") or event.get("subtype") or "result error")

        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        if proc.returncode == 0 and got_result and not failure:
            return True, "Claude CLI 模型调用成功"
        detail = failure or stderr_text[-1200:] or "missing result"
        return False, _scrub_claude_probe_text(detail, api_key)


async def probe_claude_endpoint(
    state: ClaudeRuntimeState,
    base_url: str,
    api_key: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    timeout_seconds: float = 60.0,
) -> tuple[bool, str, str]:
    """Probe a Claude endpoint, auto-detecting ``api_key`` vs ``bearer`` auth."""
    try:
        validated_url = validate_url(base_url)
        validated_key = validate_key(api_key)
        resolved_model = validate_model(model if model is not None else state.config.default_model)
        resolved_effort = validate_effort(
            effort if effort is not None else state.config.default_effort
        )
    except ValueError as exc:
        return False, _scrub_claude_probe_text(str(exc), api_key), "api_key"

    auth_markers = ("401", "403", "authentication", "api key", "unauthorized", "x-api-key")
    last_detail = "Claude 鉴权失败"
    for auth in ("api_key", "bearer"):
        ok, detail = await _run_claude_probe_once(
            state,
            base_url=validated_url,
            api_key=validated_key,
            auth=auth,
            model=resolved_model,
            effort=resolved_effort,
            timeout_seconds=timeout_seconds,
        )
        if ok:
            return True, detail, auth
        last_detail = detail
        if auth == "api_key" and any(marker in detail.lower() for marker in auth_markers):
            continue
        return False, f"Claude CLI 测试失败：{detail}", auth
    return False, f"Claude CLI 测试失败：{last_detail}", "bearer"
