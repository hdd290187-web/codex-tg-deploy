"""An SSE function call whose command never depends on the HTTP client or on Telegram input."""
from __future__ import annotations

import json
import re
from typing import Any

from . import api

CALL_ID = "call_offline_check"
COMMAND = "python3 -I -B checks.py"
PARAMETERS: dict[str, dict[str, object]] = {
    "exec_command": {"cmd": COMMAND, "login": False, "yield_time_ms": 10000},
    "shell_command": {"command": COMMAND, "login": False},
}


def select_tool(body: dict[str, Any]) -> str:
    tools = body.get("tools")
    if isinstance(tools, list):
        for name in PARAMETERS:
            for tool in tools:
                if isinstance(tool, dict) and tool.get("type") == "function" and tool.get("name") == name:
                    return name
    raise ValueError


def function_stream(name: str) -> bytes:
    args = json.dumps(PARAMETERS[name], separators=(",", ":"))
    item: dict[str, Any] = {"id": "fc_offline_check", "type": "function_call", "name": name,
                            "call_id": CALL_ID, "arguments": "", "status": "in_progress"}
    response: dict[str, Any] = {"id": "resp_offline_tool", "object": "response", "created_at": 1700000000,
                                "model": api.MODEL, "output": [], "status": "in_progress"}
    events: list[bytes] = []

    def emit(kind: str, **details: object) -> None:
        payload = {"type": kind, "sequence_number": len(events), **details}
        events.append(b"event: " + kind.encode() + b"\ndata: " + api.encoded(payload) + b"\n\n")

    emit("response.created", response=response)
    emit("response.in_progress", response=response)
    emit("response.output_item.added", output_index=0, item=item)
    emit("response.function_call_arguments.delta", item_id=item["id"], output_index=0, delta=args)
    emit("response.function_call_arguments.done", item_id=item["id"], output_index=0, arguments=args, name=name)
    item.update(status="completed", arguments=args)
    emit("response.output_item.done", output_index=0, item=item)
    response.update(status="completed", output=[item], usage={"input_tokens": 25, "output_tokens": 15, "total_tokens": 40})
    emit("response.completed", response=response)
    return b"".join(events)


def verified(body: dict[str, Any], name: str, digest: str) -> bool:
    items = body.get("input")
    if not isinstance(items, list) or len(items) < 3 or not all(isinstance(i, dict) for i in items):
        return False
    messages, call, result = items[:-2], items[-2], items[-1]
    if (not api.fixed_request({**body, "input": messages}, prompt=api.CHECK_PROMPT)
            or call.get("type") != "function_call" or call.get("name") != name or call.get("call_id") != CALL_ID
            or not isinstance(call.get("arguments"), str) or json.loads(call["arguments"]) != PARAMETERS[name]
            or result.get("type") != "function_call_output" or result.get("call_id") != CALL_ID):
        return False
    output = result.get("output")
    if not isinstance(output, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return False
    marker = "OFFLINE_CHECK_OK_" + digest
    return (output.count(marker) == 1 and bool(re.search(r"^Process exited with code 0$", output, re.M))
            and output.strip().endswith("Output:\n" + marker))
