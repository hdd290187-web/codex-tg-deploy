"""Loopback Bot API and Responses fixtures. Nothing from an HTTP client is executed or logged."""
from __future__ import annotations

import json
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import Any

HOST = "127.0.0.1"
VERSION = "0.173.0"
MODEL = "gpt-5.4"  # A wire-format example only. No inference or model catalog is required.
BOT_ID = 900001
BOT = f"{BOT_ID}:" + "synthetic_offline_fixture"
KEY = "synthetic-offline-engine"
OWNER = 710001
UPDATE = 101
PROMPT = "Offline fixture. Reply with the simulated acknowledgement only. Do not use tools or modify files."
FINAL = "[Simulated] Offline acknowledgement received. 回环验收完成。"
CHECK_PROMPT = "Offline fixture. Run only python3 -I -B checks.py in this workspace once. Report the simulated result."
CHECK_FINAL = "[Simulated] Workspace checks passed. 工作区自检通过。"
MAX_BODY = 2 * 1024 * 1024


def isolated_network(platform: str, interfaces: list[tuple[int, str]]) -> bool:
    return platform == "linux" and [name for _, name in interfaces] == ["lo"]


def offline() -> bool:
    try:
        return sys.platform == "linux" and isolated_network(sys.platform, socket.if_nameindex())
    except (AttributeError, OSError):
        return False


def encoded(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def stream(final: str = FINAL) -> tuple[bytes, bytes]:
    """Split before completion so that the real SDK has to forward a live delta."""
    events: list[bytes] = []

    def emit(name: str, **fields: object) -> None:
        event = {"type": name, "sequence_number": len(events), **fields}
        events.append(b"event: " + name.encode() + b"\ndata: " + encoded(event) + b"\n\n")

    response: dict[str, Any] = {"id": "resp_offline", "object": "response", "model": MODEL, "created_at": 1700000000,
                "output": [], "status": "in_progress"}
    message: dict[str, Any] = {"type": "message", "role": "assistant", "id": "msg_offline", "phase": "final_answer",
               "content": [], "status": "in_progress"}
    part = {"type": "output_text", "text": "", "annotations": []}
    index = {"item_id": message["id"], "output_index": 0, "content_index": 0}
    emit("response.created", response=response)
    emit("response.in_progress", response=response)
    emit("response.output_item.added", output_index=0, item=message)
    emit("response.content_part.added", part=part, **index)
    emit("response.output_text.delta", delta=final[:24], **index)
    split = len(events)
    emit("response.output_text.delta", delta=final[24:], **index)
    emit("response.output_text.done", text=final, **index)
    part["text"] = final
    emit("response.content_part.done", part=part, **index)
    message.update(content=[part], status="completed")
    emit("response.output_item.done", output_index=0, item=message)
    response.update(output=[message], status="completed", usage={"input_tokens": 25, "output_tokens": 15,
                    "total_tokens": 40, "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0}})
    emit("response.completed", response=response)
    return b"".join(events[:split]), b"".join(events[split:])


def fixed_request(body: dict[str, Any], *, prompt: str = PROMPT) -> bool:
    if body.get("model") != MODEL or body.get("stream") is not True:
        return False
    items = body.get("input")
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        return False
    # Codex can prepend environmental context and developer instructions. Never
    # treat their text, a tool result, or a substring match as the task.
    prompts = []
    for item in items:
        if item.get("type", "message") != "message":
            return False
        if item.get("role") in {"developer", "system"}:
            continue
        parts = item.get("content")
        if item.get("role") != "user" or not isinstance(parts, list) or not parts:
            return False
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "input_text" or not isinstance(part.get("text"), str):
                return False
            text = part["text"]
            if text.strip().startswith("<environment_context>") and text.strip().endswith("</environment_context>"):
                continue
            prompts.append(text)
    return prompts == [prompt]


@dataclass
class Evidence:
    """Track receipts only. Do not retain request bodies, credentials or chat transcripts."""

    prompt = PROMPT
    final = FINAL
    expected_requests = 1
    required_empty_hooks = 1

    methods: set[str] = field(default_factory=set)
    menus: set[str] = field(default_factory=set)
    empty_hooks: int = 0
    empty_poll: bool = False
    offered: bool = False
    acknowledged: bool = False
    next_id: int = 200
    card: int | None = None
    writing: threading.Event = field(default_factory=threading.Event)
    terminal: str = ""
    delivered: int = 0
    failure_hint: bool = False
    poll_cancelled: threading.Event = field(default_factory=threading.Event)
    requests: int = 0
    streamed: bool = False
    error: str = ""
    memory_denied: int = 0

    def block_memory(self, body: dict[str, Any]) -> bool:
        """Decline the installed CLI's separate memory request. Never issue SSE for it."""
        items = body.get("input")
        model = body.get("model")
        if (self.memory_denied or not self.offered or self.card is None or self.terminal
                or body.get("stream") is not True or body.get("tools") or model == MODEL
                or not isinstance(model, str) or not model.startswith("gpt-") or not isinstance(items, list)
                or len(items) != 5 or not all(isinstance(item, dict) for item in items)
                or items[0].get("type", "message") == "message" or items[-1].get("role") != "user"
                or any(prompt.encode() in encoded(items) for prompt in (PROMPT, CHECK_PROMPT))):
            return False
        parts = items[-1].get("content")
        if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
            return False
        text = parts[0].get("text")
        if not isinstance(text, str) or not all(word in text.lower() for word in ("memory_summary", "rollout", "consolidat", "memories")):
            return False
        self.memory_denied = 1
        return True

    def response(self, body: dict[str, Any]) -> tuple[bytes, bytes]:
        if self.requests or not fixed_request(body):
            raise ValueError
        self.requests = 1
        return stream()

    def updates_released(self) -> bool:
        return True

    def telegram(self, method: str, body: dict[str, Any]) -> Any:
        self.methods.add(method)
        if method == "getMe":
            return {"id": BOT_ID, "is_bot": True, "first_name": "Offline", "username": "offline_fixture_bot"}
        if method == "getWebhookInfo":
            pending = int(self.offered and not self.acknowledged)
            if not self.offered:
                self.empty_hooks += 1
            return {"url": "", "has_custom_certificate": False, "pending_update_count": pending}
        if method == "setMyCommands" and body.get("commands"):
            self.menus.add(body.get("language_code", ""))
            return True
        if method == "getUpdates":
            # An owner-binding poll must never receive an executable task. Only a running
            # Gateway with initialized menus can receive a new message after an empty poll.
            if (type(body.get("offset")) is not int or body.get("allowed_updates") != ["message", "callback_query"]
                    or "getMe" not in self.methods or self.empty_hooks < self.required_empty_hooks
                    or not {"", "zh"} <= self.menus):
                raise ValueError
            if body["offset"] == 0 and not self.offered:
                if not self.updates_released():
                    return []
                if not self.empty_poll:
                    self.empty_poll = True
                    return []
                self.offered = True
                return [{"update_id": UPDATE, "message": {
                    "message_id": 11, "date": int(time.time()), "text": self.prompt,
                    "from": {"id": OWNER, "is_bot": False, "first_name": "Fixture", "language_code": "en"},
                    "chat": {"id": OWNER, "type": "private"},
                }}]
            if self.offered and body.get("offset") == UPDATE + 1:
                self.acknowledged = True
                return []
            raise ValueError
        if method not in {"sendMessage", "editMessageText"} or body.get("chat_id") != OWNER:
            raise ValueError
        text = body["text"]
        if not isinstance(text, str) or not 0 < len(text) <= 4096 or body.get("message_thread_id") is not None:
            raise ValueError
        rows = body.get("reply_markup", {}).get("inline_keyboard", [])
        buttons = {button.get("callback_data") for row in rows for button in row}
        if method == "sendMessage":
            self.next_id += 1
            message_id = self.next_id
            if "task:detail:1" in buttons:
                if self.card is not None or "task:stop:1" not in buttons or MODEL not in text:
                    raise ValueError
                self.card = message_id
            elif text == self.final:
                if self.terminal != "DONE" or self.delivered:
                    raise ValueError
                self.delivered += 1
            elif "/retry 1" in text:
                self.failure_hint = True
        else:
            message_id = body["message_id"]
            if self.card is None or message_id != self.card or "task:detail:1" not in buttons or self.terminal:
                raise ValueError
            if "task:stop:1" in buttons:
                if self.requests == self.expected_requests and "✍" in text:
                    self.writing.set()
            elif text.startswith("✅"):
                self.terminal = "DONE"
            elif text.startswith("❌"):
                self.terminal = "ERROR"
            else:
                raise ValueError
        return {"message_id": message_id, "chat": {"id": OWNER, "type": "private"}}

    def complete(self) -> bool:
        return (not self.error and {"getMe", "getWebhookInfo", "getUpdates"} <= self.methods
                and self.empty_hooks >= self.required_empty_hooks and self.empty_poll
                and {"", "zh"} <= self.menus and self.offered and self.acknowledged
                and self.requests == self.expected_requests and self.streamed and self.writing.is_set()
                and self.card is not None and self.terminal == "DONE" and self.delivered == 1 and not self.failure_hint)


class Fixtures(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, port: int = 0) -> None:
        self.state = Evidence()
        self.installed = False
        self.task_running: Callable[[], bool] | None = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        super().__init__((HOST, port), Handler)
        self.port = self.server_address[1]
        self.origin = f"http://{HOST}:{self.port}"
        self.thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse lookup, which is unnecessary here.
        TCPServer.server_bind(self)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.stopped.set()
        if self.thread.is_alive():
            self.shutdown()
            self.thread.join()
        self.server_close()

    def fail(self, code: str) -> None:
        with self.lock:
            self.state.error = self.state.error or code

    def handle_error(self, request: Any, client_address: Any) -> None:
        self.fail("HTTP_IO")


class Handler(BaseHTTPRequestHandler):
    server: Fixtures

    def log_message(self, format: str, *args: Any) -> None:
        pass  # BaseHTTPRequestHandler would log the token-bearing request path.

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.server.fail("HTTP_PROTOCOL")
        self.reply({"ok": False}, code)

    def reply(self, payload: object, status: int = 200) -> None:
        data = encoded(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.dispatch()

    def do_POST(self) -> None:
        self.dispatch()

    def dispatch(self) -> None:
        server = self.server
        self.connection.settimeout(5)
        try:
            if (self.client_address[0] != HOST or self.headers.get_all("Host") != [f"{HOST}:{server.port}"]
                    or "Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers):
                raise ValueError
            auth = self.headers.get_all("Authorization", [])
            if self.command == "GET":
                if self.path not in {"/v1/models", f"/v1/models?client_version={VERSION}"} or auth != [f"Bearer {KEY}"]:
                    raise ValueError
                self.reply({"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "fixture"}]})
                return
            size = int(self.headers.get("Content-Length", "0"))
            if size == 0 and self.path in {f"/bot{BOT}/getMe", f"/bot{BOT}/getWebhookInfo"}:
                body = {}  # The installed self-test issues a bodyless POST.
            elif 0 < size <= MAX_BODY and self.headers.get_content_type() == "application/json":
                body = json.loads(self.rfile.read(size))
            else:
                raise ValueError
            if not isinstance(body, dict) or BOT.encode() in encoded(body) or KEY.encode() in encoded(body):
                raise ValueError
            if self.path == "/v1/responses":
                try:
                    if auth != [f"Bearer {KEY}"]:
                        server.fail("RESPONSES_AUTH")
                        raise ValueError
                    with server.lock:
                        if server.installed and server.state.block_memory(body):
                            chunks = None
                        else:
                            chunks = server.state.response(body)
                except ValueError:
                    server.fail("RESPONSES_CONTRACT")
                    raise
                if chunks is None:
                    self.reply({"error": {"message": "Local fixture declines background requests.",
                                         "type": "invalid_request_error"}}, 400)
                    return
                if server.task_running is not None and not server.task_running():
                    server.fail("SQLITE_CHAIN")
                    raise ValueError
                self.respond_sse(*chunks)
                return
            prefix = f"/bot{BOT}/"
            if auth or not self.path.startswith(prefix):
                raise ValueError
            with server.lock:
                result = server.state.telegram(self.path[len(prefix):], body)
            if result == []:
                # Gateway.run cancels the outstanding long poll during shutdown.
                # Only an empty poll after a terminal receipt can be discarded.
                if server.stopped.wait(0.15):
                    return
                try:
                    self.reply({"ok": True, "result": []})
                except ConnectionError:
                    if not (server.state.delivered == 1 or server.state.failure_hint):
                        raise
                    server.state.poll_cancelled.set()
                return
            self.reply({"ok": True, "result": result})
        except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
            self.send_error(400)
        except OSError:
            if not server.stopped.is_set():
                server.fail("HTTP_IO")

    def respond_sse(self, first: bytes, last: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(first)
        self.wfile.flush()
        if not last:
            return
        if not self.server.state.writing.wait(10):
            self.server.fail("NO_LIVE_DELTA")
        self.wfile.write(last)
        self.wfile.flush()
        self.server.state.streamed = True


def serve() -> int:
    """Optional standalone fixture in an empty, disconnected systemd guest."""
    if sys.argv[1:]:
        print("FAIL NO_ARGUMENTS_EXPECTED")
        return 2
    if not offline():
        print("BLOCKED LINUX_LOOPBACK_ONLY_REQUIRED")
        return 3
    try:
        server = Fixtures(18765)
        server.installed = True
    except OSError:
        print("FAIL FIXTURE_BIND")
        return 7
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        server.start()
        print("READY OFFLINE_HTTP", flush=True)
        deadline = time.monotonic() + 600
        announced = False
        while time.monotonic() < deadline and not stop.wait(0.1):
            if server.state.error:
                print("FAIL", server.state.error, flush=True)
                return 7
            if server.state.terminal == "ERROR":
                print("FAIL GATEWAY_TASK", flush=True)
                return 6
            if not announced and server.state.complete():
                print("PASS HTTP_ONLY sse=1 progress=edited reply=received", flush=True)
                announced = True
        if server.state.complete():
            return 0
        print("FAIL INCOMPLETE_HTTP")
        return 11
    finally:
        server.close()


if __name__ == "__main__":
    raise SystemExit(serve())
