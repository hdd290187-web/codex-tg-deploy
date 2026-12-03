"""Authenticated dual-engine stdio JSON-RPC 2.0 MCP server for Telegram file delivery."""
from __future__ import annotations

import hmac
import json
import os
import shlex
import sys
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

from .artifacts import Artifacts
from .credentials import Credentials
from .storage import UnifiedStorage

TOOLS: list[dict[str, Any]] = [
    {
        "name": "telegram_send_file",
        "description": (
            "Send existing VPS files to the current Telegram user when they ask to receive/download them. "
            "Accepts absolute file paths from any normal working directory; no delivery directory is required. "
            "Queues immutable copies for background upload, with large-file splitting and retries. "
            "QUEUED is not a delivery receipt; use telegram_file_status to check. "
            "Do not send unrequested or credential files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 40,
                }
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
    },
    {
        "name": "telegram_file_status",
        "description": (
            "Check Telegram file delivery receipts for this task; "
            "reports queued, sending, delivered or failed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]

_ENV_SECRET_MARKERS: tuple[str, ...] = ("TOKEN", "KEY", "SECRET", "PASSWORD")


def _load_env_secrets(env_path: Path) -> list[str]:
    if not env_path.is_file() or env_path.is_symlink():
        return []
    found: list[str] = []
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        upper_key = key.strip().upper()
        if not any(marker in upper_key for marker in _ENV_SECRET_MARKERS):
            continue
        try:
            parts = shlex.split(value)
        except ValueError:
            stripped = value.strip().strip("'\"")
            parts = [stripped] if stripped else []
        found.extend(p for p in parts if len(p) >= 6)
    return found


def _scrub_reason(reason: str, secrets: Sequence[str]) -> str:
    cleaned = reason
    for secret in secrets:
        if len(secret) >= 6 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned[:300]


def _load_delivery_context(data: Path) -> dict[str, Any]:
    context_path = data / "delivery-context.json"
    try:
        if context_path.is_symlink():
            raise ValueError("File tool has no active authorized task")
        parsed = json.loads(context_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("File tool has no active authorized task") from exc
    if not isinstance(parsed, dict):
        raise ValueError("File tool has no active authorized task")
    return parsed


def call_tool(
    data: Path,
    database: Path,
    token: str,
    engine: str,
    chat_id: int,
    user_id: int,
    name: str,
    arguments: dict[str, Any],
    *,
    env_file: Path | None = None,
) -> dict[str, Any]:
    """Authenticate and execute a single MCP delivery tool call."""
    data = Path(data)
    database = Path(database)
    context = _load_delivery_context(data)

    expected_token = str(context.get("token", ""))
    if (
        not token
        or not expected_token
        or not hmac.compare_digest(expected_token, token)
        or context.get("engine") != engine
    ):
        raise ValueError("File tool has no active authorized task")

    expires_at = context.get("expires_at")
    if expires_at is not None and float(expires_at) < time.time():
        raise ValueError("File tool context expired")

    if "task_id" not in context:
        raise ValueError("File tool has no active authorized task")

    with UnifiedStorage(database) as storage:
        task = storage.tasks.task(int(context["task_id"]), chat_id)
        if (
            not task
            or task["status"] != "RUNNING"
            or task["engine"] != engine
            or int(task["user_id"]) != int(user_id)
        ):
            raise ValueError("File tool task is not authorized or no longer running")

        if name == "telegram_file_status":
            rows = storage.artifacts.list_task_artifacts(int(task["id"]), chat_id)
            return {
                "files": [
                    {
                        "id": row["id"],
                        "name": row["name"],
                        "size": row["size"],
                        "status": row["status"],
                        "error": row["error"],
                    }
                    for row in rows
                ]
            }

        if name != "telegram_send_file":
            raise ValueError("Unknown file tool")

        if not isinstance(arguments, dict):
            raise ValueError("arguments must be an object")

        paths = arguments.get("paths")
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= 40
            or not all(isinstance(p, str) for p in paths)
        ):
            raise ValueError("paths must contain 1-40 absolute file paths")

        protected: list[str] = list(Credentials(data / "credentials.json").secrets())
        if len(token) >= 6:
            protected.append(token)
        resolved_env = (
            Path(env_file)
            if env_file is not None
            else Path(os.environ.get("CODEX_TG_ENV_FILE", "/etc/codex-tg.env"))
        )
        protected.extend(_load_env_secrets(resolved_env))

        artifacts = Artifacts(data, storage, lambda: protected)
        files: list[dict[str, Any]] = []
        for path_str in dict.fromkeys(paths):
            try:
                record = artifacts.register(
                    Path(path_str),
                    chat_id,
                    int(task["id"]),
                    workspace_key=task.get("workspace_key"),
                    topic_id=task.get("topic_id"),
                )
                item = storage.artifacts.get_artifact(record, chat_id)
                assert item is not None
                files.append(
                    {
                        "id": record,
                        "name": item["name"],
                        "status": item["status"],
                        "size": item["size"],
                    }
                )
            except zipfile.BadZipFile:
                files.append(
                    {
                        "path": path_str,
                        "status": "REJECTED",
                        "reason": "压缩包格式损坏，无法安全检查",
                    }
                )
            except (OSError, ValueError) as exc:
                # Never echo arbitrary file bytes, API responses, or credential values.
                raw_reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                files.append(
                    {
                        "path": path_str,
                        "status": "REJECTED",
                        "reason": _scrub_reason(raw_reason, protected),
                    }
                )

        return {
            "files": files,
            "receipt": "Only DELIVERED means Telegram confirmed receipt. READY/SENDING are pending.",
        }


def _write_jsonrpc(out_stream: TextIO, payload: dict[str, Any]) -> None:
    out_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    out_stream.flush()


def serve(
    data: Path,
    database: Path,
    engine: str,
    chat_id: int,
    user_id: int,
    *,
    token: str | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    env_file: Path | None = None,
) -> None:
    """Run the stdio JSON-RPC 2.0 MCP loop for Codex or Claude Code."""
    effective_token = token if token is not None else os.environ.get("CODEX_TG_DELIVERY_TOKEN", "")
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    for line in in_stream:
        if not line.strip():
            continue
        request: Any = None
        try:
            request = json.loads(line)
        except ValueError:
            _write_jsonrpc(
                out_stream,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32602, "message": "Invalid request"},
                },
            )
            continue

        if not isinstance(request, dict):
            _write_jsonrpc(
                out_stream,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32602, "message": "Invalid request"},
                },
            )
            continue

        if "id" not in request:
            # JSON-RPC 2.0 notifications (e.g., notifications/initialized) receive no response.
            continue

        req_id = request["id"]
        try:
            method = request.get("method")
            params = request.get("params")
            if params is None:
                params = {}
            if not isinstance(method, str) or not isinstance(params, dict):
                raise TypeError("invalid method or params")

            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "codex-tg-files", "version": "1.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                tool_name = params.get("name")
                tool_args = params.get("arguments")
                if tool_args is None:
                    tool_args = {}
                if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
                    raise TypeError("invalid tools/call params")
                try:
                    value = call_tool(
                        data,
                        database,
                        effective_token,
                        engine,
                        chat_id,
                        user_id,
                        tool_name,
                        tool_args,
                        env_file=env_file,
                    )
                    result = {
                        "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                        "isError": False,
                    }
                except Exception as exc:
                    message = (
                        str(exc)
                        if isinstance(exc, ValueError)
                        else f"File tool failed: {type(exc).__name__}"
                    )
                    result = {
                        "content": [{"type": "text", "text": message}],
                        "isError": True,
                    }
            else:
                _write_jsonrpc(
                    out_stream,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": "Method not found"},
                    },
                )
                continue

            _write_jsonrpc(
                out_stream,
                {"jsonrpc": "2.0", "id": req_id, "result": result},
            )
        except (ValueError, KeyError, TypeError):
            _write_jsonrpc(
                out_stream,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid request"},
                },
            )


if __name__ == "__main__":
    serve(
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        sys.argv[3],
        int(sys.argv[4]),
        int(sys.argv[5]),
    )
