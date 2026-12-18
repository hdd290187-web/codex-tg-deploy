#!/usr/bin/env python3
"""In-container local HTTP server emulating Deployment Center v3.0, signed releases, and Telegram Bot API."""
from __future__ import annotations

import argparse
import base64
import json
import re
import secrets
import signal
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

VALID_TAMPER_MODES = frozenset(
    {"none", "bad-release-sig", "bad-components-sig", "bad-tarball-sha256", "bad-latest-sig"}
)
VALID_COMPONENT_SOURCES = frozenset({"upstream", "cache"})


def _corrupt_bytes(data: bytes) -> bytes:
    if not data:
        return b"\xff"
    return data[:-1] + bytes([data[-1] ^ 0xFF])


@dataclass
class BindingRestart:
    first_offset: int | None = None
    wrong_offset: bool = False
    deliveries: int = 0
    acknowledged: bool = False
    message_start: int = 0


class MatrixState:
    """Thread-safe state shared across all HTTP request handler threads."""

    def __init__(
        self,
        *,
        public_base_url: str,
        installer_path: Path,
        releases_dir: Path,
        fixtures_dir: Path,
        cache_dir: Path | None,
        state_dir: Path,
        migrate_script_path: Path | None = None,
        active_version: str = "3.0.0",
        component_source: str = "upstream",
    ) -> None:
        self.public_base_url = public_base_url.rstrip("/")
        self.installer_path = installer_path
        self.migrate_script_path = migrate_script_path
        self.releases_dir = releases_dir.resolve()
        self.fixtures_dir = fixtures_dir.resolve()
        self.cache_dir = cache_dir.resolve() if cache_dir is not None else None
        self.state_dir = state_dir.resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self.public_key_pem = (self.fixtures_dir / "release-public.pem").read_bytes()
        self.public_key_b64 = base64.b64encode(self.public_key_pem).decode("ascii")
        config_pub_path = self.fixtures_dir / "config-template-public.pem"
        self.config_public_key_pem: bytes | None = (
            config_pub_path.read_bytes() if config_pub_path.is_file() else None
        )
        self.config_public_key_b64: str = (
            base64.b64encode(self.config_public_key_pem).decode("ascii")
            if self.config_public_key_pem is not None
            else ""
        )
        self.claim_template: dict[str, Any] = json.loads(
            (self.fixtures_dir / "claim-template.json").read_text(encoding="utf-8")
        )
        self.telegram_token = str(self.claim_template["telegram_bot_token"])

        self.lock = threading.Lock()
        self.shutdown_event = threading.Event()
        self.active_version = active_version
        self.tamper_mode = "none"
        self.component_source = component_source
        self.deployments: dict[str, dict[str, Any]] = {}
        self.token_to_id: dict[str, str] = {}
        self.telegram_counts: dict[str, int] = {}
        self.telegram_messages: list[dict[str, Any]] = []
        self._message_seq = 100
        self.webhook_active = False
        self.takeovers: list[bool] = []
        self.updates: list[dict[str, Any]] = []
        self.binding_restart: BindingRestart | None = None
        self.confirmation: tuple[int, str] | None = None
        self.callback_alerts: dict[str, bool] = {}
        self.latest_signatures = 0

    def _persist_locked(self) -> None:
        snapshot = {
            "active_version": self.active_version,
            "tamper_mode": self.tamper_mode,
            "component_source": self.component_source,
            "deployments": self.deployments,
            "telegram_counts": self.telegram_counts,
            "telegram_messages": self.telegram_messages[-100:],
        }
        tmp = self.state_dir / "state.json.tmp"
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_dir / "state.json")

    def create_deployment(self, version: str | None = None) -> dict[str, Any]:
        with self.lock:
            target_version = (version or self.active_version).strip()
            dep_id = f"dep-{secrets.token_hex(6)}"
            claim_token = f"matrix-claim-secret-{secrets.token_hex(18)}"
            record: dict[str, Any] = {
                "deployment_id": dep_id,
                "claim_token": claim_token,
                "version": target_version,
                "status": "WAITING",
                "claimed_count": 0,
                "claim_metadata": None,
                "installation_token": None,
                "progress": [],
                "finish": None,
            }
            self.deployments[dep_id] = record
            self.token_to_id[claim_token] = dep_id
            self._persist_locked()
            return {
                "deployment_id": dep_id,
                "claim_token": claim_token,
                "install_url": f"{self.public_base_url}/i/{claim_token}",
                "version": target_version,
            }

    def render_installer(self, token: str) -> tuple[int, str]:
        with self.lock:
            dep_id = self.token_to_id.get(token)
            if dep_id is None:
                return HTTPStatus.NOT_FOUND, "not found\n"
            record = self.deployments[dep_id]
            if record["status"] != "WAITING":
                return HTTPStatus.GONE, "deployment token expired or used\n"
        installer = (self.fixtures_dir / "install-3.2.0.sh") if record["version"] == "3.2.0" else self.installer_path
        template = installer.read_text(encoding="utf-8")
        rendered = (
            template.replace("__PUBLIC_BASE_URL__", self.public_base_url)
            .replace("__CLAIM_TOKEN__", token)
            .replace("__RELEASE_PUBLIC_KEY_B64__", self.public_key_b64)
        )
        return HTTPStatus.OK, rendered

    def render_migrate_script(self) -> tuple[int, str]:
        if self.migrate_script_path is None or not self.migrate_script_path.is_file():
            return HTTPStatus.SERVICE_UNAVAILABLE, "migrate script template missing\n"
        if not self.config_public_key_b64:
            return HTTPStatus.SERVICE_UNAVAILABLE, "config template public key missing\n"
        template = self.migrate_script_path.read_text(encoding="utf-8")
        rendered = template.replace("__PUBLIC_BASE_URL__", self.public_base_url).replace(
            "__CONFIG_PUBLIC_KEY_B64__", self.config_public_key_b64
        )
        return HTTPStatus.OK, rendered

    def claim(self, token: str, meta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            dep_id = self.token_to_id.get(token)
            if dep_id is None:
                return HTTPStatus.GONE, {"detail": "deployment token expired or already used"}
            record = self.deployments[dep_id]
            if record["status"] != "WAITING":
                return HTTPStatus.GONE, {"detail": "deployment token expired or already used"}
            install_token = f"matrix-install-secret-{secrets.token_hex(16)}"
            record["status"] = "CLAIMED"
            record["claimed_count"] += 1
            record["claim_metadata"] = meta
            record["installation_token"] = install_token
            version = str(record["version"])
            payload: dict[str, Any] = {
                **self.claim_template,
                "deployment_id": dep_id,
                "installation_token": install_token,
                "release_base_url": f"{self.public_base_url}/releases",
                "release_manifest_url": f"{self.public_base_url}/releases/codex-tg-{version}.json",
                "components_manifest_url": f"{self.public_base_url}/releases/components.json",
                "gateway_version": version,
            }
            if version == "3.2.0":
                codex, claude = json.loads((self.fixtures_dir / "templates-3.2.0.json").read_bytes())
                payload.update(codex_config_template=codex, claude_config_template=claude,
                               model="gpt-6.3-astra", reasoning_effort="xhigh", plan_reasoning_effort="xhigh")
            self._persist_locked()
            return HTTPStatus.OK, payload

    def record_progress(self, dep_id: str, auth_header: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            record = self.deployments.get(dep_id)
            if record is None or auth_header != f"Bearer {record['installation_token']}":
                return HTTPStatus.UNAUTHORIZED, {"detail": "unauthorized"}
            record["progress"].append(
                {
                    "stage": str(body.get("stage", "")),
                    "detail": str(body.get("detail", "")),
                    "at": int(time.time()),
                }
            )
            self._persist_locked()
            return HTTPStatus.OK, {"ok": True}

    def record_finish(self, dep_id: str, auth_header: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            record = self.deployments.get(dep_id)
            if record is None or auth_header != f"Bearer {record['installation_token']}":
                return HTTPStatus.UNAUTHORIZED, {"detail": "unauthorized"}
            success = bool(body.get("success", False))
            error = body.get("error")
            record["finish"] = {"success": success, "error": error}
            record["status"] = "SUCCEEDED" if success else "FAILED"
            self._persist_locked()
            return HTTPStatus.OK, {"ok": True}

    def get_deployment(self, dep_id: str) -> dict[str, Any] | None:
        with self.lock:
            record = self.deployments.get(dep_id)
            return json.loads(json.dumps(record)) if record is not None else None

    def set_control(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            if "webhook_active" in body:
                self.webhook_active = body["webhook_active"] is True
            if "active_version" in body and body["active_version"]:
                self.active_version = str(body["active_version"]).strip()
            if "tamper_mode" in body and body["tamper_mode"] is not None:
                mode = str(body["tamper_mode"]).strip()
                if mode not in VALID_TAMPER_MODES:
                    return HTTPStatus.BAD_REQUEST, {"detail": f"invalid tamper_mode: {mode}"}
                self.tamper_mode = mode
            if "component_source" in body and body["component_source"] is not None:
                src = str(body["component_source"]).strip()
                if src not in VALID_COMPONENT_SOURCES:
                    return HTTPStatus.BAD_REQUEST, {"detail": f"invalid component_source: {src}"}
                self.component_source = src
            self._persist_locked()
            return HTTPStatus.OK, {
                "active_version": self.active_version,
                "tamper_mode": self.tamper_mode,
                "component_source": self.component_source,
            }

    def resolve_release_asset(self, name: str) -> tuple[Path | None, bool]:
        if not name or Path(name).name != name or ".." in name:
            return None, False
        with self.lock:
            active_ver = self.active_version
            tamper = self.tamper_mode
            source = self.component_source
            if name == "latest.json.sig":
                self.latest_signatures += 1

        if name == "latest.json":
            target = self.releases_dir / f"codex-tg-{active_ver}.json"
            return (target if target.is_file() else None), False
        if name == "latest.json.sig":
            target = self.releases_dir / f"codex-tg-{active_ver}.json.sig"
            corrupt = tamper in {"bad-latest-sig", "bad-release-sig"}
            return (target if target.is_file() else None), corrupt
        if name in {"components.json", "components.json.sig"}:
            suffix = ".sig" if name.endswith(".sig") else ""
            cached_candidate = self.releases_dir / f"components-cached.json{suffix}"
            upstream_candidate = self.releases_dir / f"components-upstream.json{suffix}"
            if source == "cache" and cached_candidate.is_file():
                target = cached_candidate
            elif upstream_candidate.is_file():
                target = upstream_candidate
            else:
                target = self.releases_dir / name
            corrupt = name == "components.json.sig" and tamper == "bad-components-sig"
            return (target if target.is_file() else None), corrupt

        target = self.releases_dir / name
        if not target.is_file():
            return None, False
        if name.endswith(".json.sig") and tamper == "bad-release-sig":
            return target, True
        if name.endswith(".tar.gz") and tamper == "bad-tarball-sha256":
            return target, True
        return target, False

    def resolve_cache_asset(self, rel_path: str) -> Path | None:
        if self.cache_dir is None:
            return None
        cleaned = unquote(rel_path).lstrip("/")
        if not cleaned or ".." in Path(cleaned).parts:
            return None
        candidate = (self.cache_dir / cleaned).resolve()
        if candidate != self.cache_dir and self.cache_dir not in candidate.parents:
            return None
        return candidate if candidate.is_file() else None

    @staticmethod
    def _binding_update(index: int, text: str) -> dict[str, Any]:
        return {
            "update_id": index,
            "message": {"message_id": index, "date": int(time.time()), "text": text,
                        "from": {"id": 10001, "is_bot": False, "language_code": "en"},
                        "chat": {"id": 10001, "type": "private"}},
        }

    def queue_binding(self, challenge: str) -> tuple[int, dict[str, Any]]:
        """Only emit a fixed, local owner sequence. No caller-supplied instructions."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{24}", challenge):
            return HTTPStatus.BAD_REQUEST, {"ok": False}
        with self.lock:
            if self.updates:
                return HTTPStatus.CONFLICT, {"ok": False}
            for index, text in enumerate(("/batch", "/start " + challenge, "/status"), start=501):
                self.updates.append(self._binding_update(index, text))
            return HTTPStatus.OK, {"ok": True}

    def arm_binding_restart(self) -> tuple[int, dict[str, Any]]:
        """Only H's stopped, already bound gateway can start this observation window."""
        with self.lock:
            if self.binding_restart is not None or [u["update_id"] for u in self.updates] != [501, 502, 503]:
                return HTTPStatus.CONFLICT, {"ok": False}
            self.binding_restart = BindingRestart()
            return HTTPStatus.OK, {"ok": True}

    def binding_restart_summary(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            probe = self.binding_restart
            if probe is None:
                return HTTPStatus.CONFLICT, {"ok": False}
            return HTTPStatus.OK, {
                "first_offset": probe.first_offset,
                "wrong_offset": probe.wrong_offset,
                "deliveries": probe.deliveries,
                "acknowledged": probe.acknowledged,
                "send_messages": self.telegram_messages[probe.message_start:],
            }

    def queue_update(self, action: str) -> tuple[int, dict[str, Any]]:
        """The isolated guest may only enqueue a fixed owner command and its original button."""
        with self.lock:
            serial = len(self.updates) + 1
            owner = {"id": 10001, "first_name": "Matrix", "is_bot": False, "language_code": "en"}
            chat = {"id": owner["id"], "type": "private"}
            update: dict[str, Any] = {"update_id": 100000 + serial}
            if action in ("request", "status") and serial == 1:
                text = "/status" if action == "status" else "/update normal"
                update["message"] = {"message_id": 90, "date": int(time.time()), "from": owner, "chat": chat,
                                     "text": text, "entities": [{"offset": 0, "length": 7, "type": "bot_command"}]}
            elif (action, serial) in (("confirm", 2), ("replay", 3)) and self.confirmation:
                message_id, data = self.confirmation
                update["callback_query"] = {
                    "id": "matrix-" + action, "from": owner, "chat_instance": "matrix", "data": data,
                    "message": {"message_id": message_id, "chat": chat, "date": int(time.time()),
                                "from": {"id": 999001, "is_bot": True, "first_name": "CodexTGMatrix"}},
                }
            else:
                return HTTPStatus.CONFLICT, {"ok": False}
            self.updates.append(update)
            return HTTPStatus.OK, {"ok": True}

    def handle_telegram(self, token: str, method: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if token != self.telegram_token:
            return HTTPStatus.UNAUTHORIZED, {"ok": False, "description": "Unauthorized"}
        with self.lock:
            self.telegram_counts[method] = self.telegram_counts.get(method, 0) + 1
            if method == "getWebhookInfo":
                url = "https://webhook.example.invalid/private" if self.webhook_active else ""
                return HTTPStatus.OK, {"ok": True, "result": {"url": url, "pending_update_count": len(self.updates)}}
            if method == "deleteWebhook":
                self.takeovers.append(payload.get("drop_pending_updates") is False)
                self.webhook_active = False
            if method == "getUpdates":
                offset = int(payload.get("offset") or 0)
                probe = self.binding_restart
                if probe is not None:
                    # An earlier empty long poll already waiting outside the lock cannot
                    # consume this update. Keep the first offset even if a later poll recovers.
                    if probe.first_offset is None:
                        probe.first_offset = offset
                        probe.message_start = len(self.telegram_messages)
                        if offset == 504:
                            self.updates.append(self._binding_update(504, "/queue"))
                    elif offset == 505:
                        probe.acknowledged = True
                    else:
                        probe.wrong_offset = True
                updates = [item for item in self.updates if item["update_id"] >= offset]
                if probe is not None:
                    probe.deliveries += sum(item["update_id"] == 504 for item in updates)
                if updates:
                    return HTTPStatus.OK, {"ok": True, "result": updates}
            if method == "answerCallbackQuery":
                self.callback_alerts[str(payload.get("callback_query_id"))] = payload.get("show_alert") is True
            if method == "sendMessage":
                self._message_seq += 1
                msg_id = self._message_seq
                markup = payload.get("reply_markup") or {}
                if str(payload.get("chat_id")) == "10001" and isinstance(markup, dict):
                    for row in markup.get("inline_keyboard", []):
                        for button in row:
                            data = button.get("callback_data", "")
                            if data.startswith("upd:confirm:") and self.confirmation is None:
                                self.confirmation = (msg_id, data)
                self.telegram_messages.append(
                    {
                        "message_id": msg_id,
                        "chat_id": payload.get("chat_id"),
                        "text": str(payload.get("text", ""))[:500],
                    }
                )
                self._persist_locked()
                return HTTPStatus.OK, {
                    "ok": True,
                    "result": {
                        "message_id": msg_id,
                        "chat": {"id": payload.get("chat_id", 10001), "type": "private"},
                        "text": str(payload.get("text", "")),
                    },
                }

        if method == "getMe":
            return HTTPStatus.OK, {
                "ok": True,
                "result": {
                    "id": 999001,
                    "is_bot": True,
                    "first_name": "CodexTGMatrix",
                    "username": "codex_tg_matrix_bot",
                },
            }
        if method == "getUpdates":
            self.shutdown_event.wait(0.5)
            return HTTPStatus.OK, {"ok": True, "result": []}
        return HTTPStatus.OK, {"ok": True, "result": True}

    def telegram_summary(self) -> dict[str, Any]:
        with self.lock:
            return {
                "counts": dict(self.telegram_counts),
                "confirmation_ready": self.confirmation is not None,
                "callback_alerts": dict(self.callback_alerts),
                "latest_signatures": self.latest_signatures,
                "webhook_active": self.webhook_active,
                "kept_pending_updates": list(self.takeovers),
                "send_messages": list(self.telegram_messages),
            }


def _make_handler(state: MatrixState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            length = int(raw_len) if raw_len and raw_len.isdigit() else 0
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if extra_headers:
                    for header_name, header_val in extra_headers.items():
                        self.send_header(header_name, header_val)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

        def _stream_file(self, path: Path, *, corrupt: bool = False) -> None:
            if corrupt:
                self._send_bytes(
                    HTTPStatus.OK,
                    _corrupt_bytes(path.read_bytes()),
                    "application/octet-stream",
                )
                return
            size = path.stat().st_size
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Connection", "close")
                self.end_headers()
                with path.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/_matrix/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/_matrix/telegram/binding-restart":
                status, resp = state.binding_restart_summary()
                self._send_json(status, resp)
                return
            if path == "/_matrix/telegram/calls":
                self._send_json(HTTPStatus.OK, state.telegram_summary())
                return
            if path.startswith("/_matrix/deployments/"):
                dep_id = path.split("/_matrix/deployments/", 1)[1]
                record = state.get_deployment(dep_id)
                if record is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"detail": "not found"})
                else:
                    self._send_json(HTTPStatus.OK, record)
                return
            if path == "/codex-deploy/migrate-v3.sh":
                status, text = state.render_migrate_script()
                self._send_bytes(
                    status,
                    text.encode("utf-8"),
                    "text/x-shellscript; charset=utf-8",
                    extra_headers={"Cache-Control": "no-store"},
                )
                return
            if path.startswith("/codex-deploy/i/"):
                token = path.split("/codex-deploy/i/", 1)[1]
                status, text = state.render_installer(token)
                self._send_bytes(status, text.encode("utf-8"), "text/x-shellscript; charset=utf-8")
                return
            if path.startswith("/codex-deploy/releases/"):
                filename = path.split("/codex-deploy/releases/", 1)[1]
                target, corrupt = state.resolve_release_asset(filename)
                if target is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"detail": "release asset not found"})
                    return
                self._stream_file(target, corrupt=corrupt)
                return
            if path.startswith("/codex-deploy/cache/"):
                rel = path.split("/codex-deploy/cache/", 1)[1]
                target = state.resolve_cache_asset(rel)
                if target is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"detail": "cached asset not found"})
                    return
                self._stream_file(target, corrupt=False)
                return
            if path.startswith("/bot"):
                rest = path[4:]
                if "/" in rest:
                    token, method = rest.split("/", 1)
                    status, resp = state.handle_telegram(token, method, {})
                    self._send_json(status, resp)
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "not found"})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            body = self._read_json_body()
            if path == "/_matrix/telegram/binding":
                status, resp = state.queue_binding(str(body.get("challenge", "")))
                self._send_json(status, resp)
                return
            if path == "/_matrix/telegram/binding-restart":
                status, resp = state.arm_binding_restart()
                self._send_json(status, resp)
                return
            if path == "/_matrix/telegram/update":
                status, resp = state.queue_update(str(body.get("action", "")))
                self._send_json(status, resp)
                return
            if path == "/_matrix/deployments":
                created = state.create_deployment(body.get("version"))
                self._send_json(HTTPStatus.OK, created)
                return
            if path == "/_matrix/control":
                status, resp = state.set_control(body)
                self._send_json(status, resp)
                return
            if path.startswith("/codex-deploy/api/install/claim/"):
                token = path.split("/codex-deploy/api/install/claim/", 1)[1]
                status, resp = state.claim(token, body)
                self._send_json(status, resp)
                return
            if path.startswith("/codex-deploy/api/install/") and path.endswith("/progress"):
                dep_id = path[len("/codex-deploy/api/install/") : -len("/progress")]
                auth = self.headers.get("Authorization", "")
                status, resp = state.record_progress(dep_id, auth, body)
                self._send_json(status, resp)
                return
            if path.startswith("/codex-deploy/api/install/") and path.endswith("/finish"):
                dep_id = path[len("/codex-deploy/api/install/") : -len("/finish")]
                auth = self.headers.get("Authorization", "")
                status, resp = state.record_finish(dep_id, auth, body)
                self._send_json(status, resp)
                return
            if path.startswith("/bot"):
                rest = path[4:]
                if "/" in rest:
                    token, method = rest.split("/", 1)
                    status, resp = state.handle_telegram(token, method, body)
                    self._send_json(status, resp)
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "not found"})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Mock Deployment Center + Telegram API for installer matrix.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--migrate-script", type=Path, default=None)
    parser.add_argument("--releases-dir", type=Path, required=True)
    parser.add_argument("--fixtures-dir", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--initial-version", default="3.0.0")
    parser.add_argument("--component-source", choices=("upstream", "cache"), default="upstream")
    args = parser.parse_args()

    state = MatrixState(
        public_base_url=f"http://{args.host}:{args.port}/codex-deploy",
        installer_path=args.installer,
        migrate_script_path=args.migrate_script,
        releases_dir=args.releases_dir,
        fixtures_dir=args.fixtures_dir,
        cache_dir=args.cache_dir,
        state_dir=args.state_dir,
        active_version=args.initial_version,
        component_source=args.component_source,
    )

    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = ReusableThreadingHTTPServer((args.host, args.port), _make_handler(state))

    def _shutdown(_signum: int, _frame: Any) -> None:
        state.shutdown_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        state.shutdown_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
