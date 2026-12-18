"""Claude health checks, context summary, session listing and endpoint probes."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..config_defaults import (
    CLAUDE_BASELINE_VERSION,
)
from ..config_files import atomic_write
from ..credentials import clean_environment, normalized_endpoint
from ..storage.sanitize import redact_secret_patterns
from ._claude_command import (
    build_claude_command,
    build_claude_environment,
    find_session_path,
    normalize_auto_compact_threshold,
    validate_effort,
    validate_model,
)
from ._claude_runtime import (
    ClaudeEngineConfig,
    ClaudeRuntimeState,
    SubprocessProtocol,
)
from .claude_ops import (
    terminate_process,
)
from .protocol import (
    CompactOutcome,
    CompactResult,
    EngineHealth,
)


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
            env=clean_environment(),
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


def build_honest_compact_result(
    state: ClaudeRuntimeState,
    session_id: str,
) -> CompactResult:
    """Honest ``/compact`` report: never spawns a subprocess or fakes a prompt."""
    usage = state.session_usage.get(session_id)
    cli_threshold, percent = normalize_auto_compact_threshold(state.config.auto_compact_threshold)
    threshold_label = f"{percent}%" if percent else cli_threshold or "auto"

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
        endpoint = normalized_endpoint("claude", base_url, api_key)
        validated_url, validated_key = endpoint["base_url"], endpoint["api_key"]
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
