"""Execute a Claude turn and relay incremental stream-json events."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config_files import atomic_write, claude_snapshot
from ..credentials import checked_workspace, endpoint_ready
from ._claude_command import (
    build_claude_command,
    build_claude_environment,
    build_user_content,
    find_session_path,
    validate_effort,
    validate_model,
)
from ._claude_runtime import (
    ActiveTurn,
    ClaudeRuntimeState,
)
from ._engine_secrets import (
    scrub_runtime_text,
)
from .claude_ops import (
    close_turn_stdin,
    terminate_process,
)
from .claude_parser import ClaudeStreamParser, opt_str
from .protocol import (
    CompactEvent,
    EventCallback,
    TurnCompletedEvent,
    TurnRequest,
    TurnResult,
    TurnStatus,
    UsageEvent,
    dispatch_event,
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

    if request.session.engine_id != "claude" or request.workspace_key != request.session.workspace_key:
        raise ValueError("Claude request and session workspace mismatch")
    cwd = checked_workspace(request.session.cwd)
    if cwd != request.session.cwd:
        raise ValueError("Claude requires a canonical working directory")
    content = build_user_content(request.prompt, request.attachments)
    settings, user_servers = claude_snapshot(state.config.data_dir / "settings.json")
    if force_auto_compact is True:
        settings["autoCompactEnabled"] = True

    endpoint_override = request.metadata.get("endpoint")
    ep_base_url: str | None = None
    ep_api_key: str | None = None
    ep_auth: str | None = None
    if "endpoint" in request.metadata:
        if (
            not isinstance(endpoint_override, Mapping)
            or endpoint_override.get("engine", "claude") != "claude"
            or endpoint_override.get("auth", "api_key") not in ("api_key", "bearer")
            or not endpoint_ready(endpoint_override)
        ):
            raise ValueError("Incomplete or mismatched Claude endpoint revision")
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

    if not (env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN")):
        raise RuntimeError("Configure Claude API credentials before submitting a task")

    settings_dir = tempfile.TemporaryDirectory(
        prefix=".turn-settings-",
        dir=state.config.data_dir,
    )
    try:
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
            read_only={"Edit", "Write"}.issubset(settings["permissions"].get("deny", [])),
        )

        spawn_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": state.config.stream_buffer_limit,
        }
        if os.name == "posix":
            spawn_kwargs["start_new_session"] = True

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
                        if isinstance(ev, CompactEvent) or (isinstance(ev, UsageEvent) and not ev.is_cumulative):
                            if ev.usage is None:
                                state.session_usage.pop(session_id, None)
                            else:
                                state.session_usage[session_id] = ev.usage
                                if ev.usage.context_window is not None:
                                    state.session_context_windows[session_id] = ev.usage.context_window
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
                context_usage=parser.latest_usage,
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
                context_usage=parser.latest_usage,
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
            err_msg = scrub_runtime_text(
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
                context_usage=parser.latest_usage,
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
                context_usage=parser.latest_usage,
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
