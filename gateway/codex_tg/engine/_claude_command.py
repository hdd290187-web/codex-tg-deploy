"""Claude command, input and process environment construction."""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ..config_defaults import (
    CLAUDE_EFFORT_LEVELS,
)
from ..config_files import claude_snapshot
from ..credentials import clean_environment
from ._claude_runtime import (
    GOAL_BLOCKED_MARKER,
    GOAL_COMPLETE_MARKER,
    UNSET,
    ClaudeEngineConfig,
    UnsetType,
)
from .claude_parser import truncate_summary
from .protocol import (
    AttachmentRef,
)

_SUPPORTED_IMAGE_MIMES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)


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
