"""Exercise both HTTP boundaries and the real Gateway's fail-closed path on any host."""
from __future__ import annotations

import asyncio
import http.client
import io
import json
import os
import runpy
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import api, check, run


class BoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = api.Fixtures()
        self.addCleanup(self.server.close)
        self.server.start()

    def post(self, path: str, payload: dict[str, Any], **headers: str) -> http.client.HTTPResponse:
        client = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        self.addCleanup(client.close)
        client.request("POST", path, json.dumps(payload), {"Content-Type": "application/json", **headers})
        response = client.getresponse()
        self.addCleanup(response.close)
        return response

    def telegram(self, method: str, **payload: Any) -> Any:
        response = self.post(f"/bot{api.BOT}/{method}", payload)
        self.assertEqual(response.status, 200)
        return json.loads(response.read())["result"]

    def request_body(self) -> dict[str, Any]:
        return {"model": api.MODEL, "stream": True, "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": api.PROMPT}]}
        ]}

    def test_installer_selftest_uses_get_me_without_a_json_body(self) -> None:
        client = http.client.HTTPConnection(api.HOST, self.server.port, timeout=5)
        self.addCleanup(client.close)
        client.request("POST", f"/bot{api.BOT}/getMe")
        response = client.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.read())["result"]["is_bot"])

    def first_update(self) -> Any:
        self.telegram("getMe")
        hook = self.telegram("getWebhookInfo")
        self.assertEqual(hook["url"], "")
        self.assertIs(type(hook["pending_update_count"]), int)
        self.assertEqual(hook["pending_update_count"], 0)
        for language in ("", "zh"):
            self.telegram("setMyCommands", language_code=language, commands=[{"command": "help"}])
        allowed = ["message", "callback_query"]
        self.assertEqual(self.telegram("getUpdates", offset=0, allowed_updates=allowed), [])
        self.assertFalse(self.server.state.offered)
        update, = self.telegram("getUpdates", offset=0, allowed_updates=allowed)
        return update

    def test_offset_and_private_owner(self) -> None:
        update = self.first_update()
        message = update["message"]
        self.assertEqual(message["from"]["id"], message["chat"]["id"])
        self.assertEqual(message["chat"]["type"], "private")
        self.assertEqual(message["text"], api.PROMPT)
        self.assertEqual(self.telegram("getWebhookInfo")["pending_update_count"], 1)
        self.assertEqual(self.telegram("getUpdates", offset=update["update_id"] + 1,
                                       allowed_updates=["message", "callback_query"]), [])
        self.assertEqual(self.telegram("getWebhookInfo")["pending_update_count"], 0)

    def test_installed_owner_sees_no_backlog_then_a_fresh_message_after_release(self) -> None:
        from . import installed_api

        settings = json.loads((run.HERE / "install.json").read_bytes())
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True), patch.dict(sys.modules):
            verify_bot = runpy.run_path(str(run.ROOT / "installer/self_host.py"))["verify_bot"]

        def request(token: str, method: str, **body: Any) -> Any:
            self.assertTrue(token == api.BOT)
            self.assertIn(method, {"getMe", "getWebhookInfo"})
            return self.telegram(method, **body)

        allowed = ["message", "callback_query"]
        for state in (installed_api.GatedEvidence(), installed_api.ToolEvidence("a" * 64)):
            self.server.state = state
            with tempfile.TemporaryDirectory(dir=run.HERE if os.name == "nt" else "/tmp") as tmp, \
                    patch.object(installed_api, "CONTROL", Path(tmp)), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(verify_bot(settings, "install", None, request=request), "offline_fixture_bot")
                self.assertEqual(state.empty_hooks, 1)
                self.telegram("getMe")
                hook = self.telegram("getWebhookInfo")
                self.assertEqual((hook["url"], hook["pending_update_count"]), ("", 0))
                for language in ("", "zh"):
                    self.telegram("setMyCommands", language_code=language, commands=[{"command": "help"}])
                self.assertEqual(self.telegram("getUpdates", offset=0, allowed_updates=allowed), [])
                self.assertFalse(state.empty_poll or state.offered)
                (Path(tmp) / "release").touch()
                self.assertEqual(self.telegram("getUpdates", offset=0, allowed_updates=allowed), [])
                self.assertTrue(state.empty_poll and not state.offered)
                with self.assertRaises(ValueError):
                    state.telegram("getUpdates", {"offset": 0, "allowed_updates": ["message"]})
                update, = self.telegram("getUpdates", offset=0, allowed_updates=allowed)
                self.assertEqual(update["message"]["text"], state.prompt)
                with self.assertRaisesRegex(RuntimeError, "^PENDING_BOT_UPDATES$"):
                    verify_bot(settings, "install", None, request=request)
                self.assertFalse(state.acknowledged)
                self.assertEqual(self.telegram("getUpdates", offset=api.UPDATE + 1, allowed_updates=allowed), [])
                self.assertTrue(state.acknowledged)
                self.assertEqual(self.telegram("getWebhookInfo")["pending_update_count"], 0)

    def test_memory_side_request_is_refused_and_never_counts_as_a_turn(self) -> None:
        self.server.installed = True
        state = self.server.state
        state.offered, state.card = True, 201
        data = self.request_body()
        data["model"] = "gpt-fixture-other"
        extra = {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Consolidate memories from rollout and memory_summary"}]}
        data["input"] = [{"type": "context"}, {"role": "developer"}, {"role": "developer"}, {"role": "user"}, extra]
        self.assertFalse(state.block_memory({**data, "tools": [{"type": "function"}]}))
        self.assertFalse(state.block_memory({**data, "model": api.MODEL}))
        result = self.post("/v1/responses", data, Authorization=f"Bearer {api.KEY}")
        self.assertEqual(result.status, 400)
        self.assertEqual((state.memory_denied, state.requests, state.error), (1, 0, ""))
        self.assertFalse(state.complete())
        duplicate = self.post("/v1/responses", data, Authorization=f"Bearer {api.KEY}")
        self.assertEqual(duplicate.status, 400)
        self.assertEqual(state.error, "RESPONSES_CONTRACT")

    def test_extra_user_messages_cannot_hide_behind_fixed_prompt(self) -> None:
        body = self.request_body()
        body["input"].insert(0, {"role": "user", "type": "message", "content": [{"type": "input_text", "text": "extra"}]})
        self.assertFalse(api.fixed_request(body))

    def test_cancelling_an_empty_poll_after_delivery_is_normal_shutdown(self) -> None:
        update = self.first_update()
        state = self.server.state
        state.terminal = "DONE"
        state.delivered = 1
        client = http.client.HTTPConnection(api.HOST, self.server.port, timeout=5)
        self.addCleanup(client.close)
        client.request("POST", f"/bot{api.BOT}/getUpdates", json.dumps({"offset": update["update_id"] + 1, "allowed_updates": ["message", "callback_query"]}),
                       {"Content-Type": "application/json"})
        deadline = time.monotonic() + 2
        while not state.acknowledged and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(state.acknowledged)
        # Gateway cancels the long-poller on shutdown. Close with a reset so this
        # does not depend on whether a late write fits into the TCP send buffer.
        if client.sock is None:
            self.fail("client already closed")
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        client.close()
        self.assertTrue(state.poll_cancelled.wait(2))
        self.assertFalse(state.error)

    def test_wrong_card_cannot_confirm_delivery(self) -> None:
        self.telegram("sendMessage", chat_id=api.OWNER, text=api.MODEL,
                      reply_markup={"inline_keyboard": [[{"callback_data": "task:detail:1"},
                                                         {"callback_data": "task:stop:1"}]]})
        reply = self.post(f"/bot{api.BOT}/editMessageText", {"chat_id": api.OWNER, "text": "done",
                          "message_id": 999, "reply_markup": {"inline_keyboard": [[{"callback_data": "task:detail:1"}]]}})
        self.assertEqual(reply.status, 400)
        self.assertFalse(self.server.state.terminal)
        self.assertFalse(self.server.state.complete())

    def test_sse_reconstructs_one_assistant_message_and_never_emits_tools(self) -> None:
        self.server.state.writing.set()
        result = self.post("/v1/responses", self.request_body(), Authorization=f"Bearer {api.KEY}")
        self.assertEqual(result.status, 200)
        self.assertEqual(result.headers.get_content_type(), "text/event-stream")
        events = [json.loads(line[6:]) for line in result.read().splitlines() if line.startswith(b"data: ")]
        self.assertEqual(events[0]["type"], "response.created")
        self.assertEqual(events[-1]["type"], "response.completed")
        deltas = [event["delta"] for event in events if event["type"] == "response.output_text.delta"]
        self.assertGreater(len(deltas), 1)
        self.assertEqual("".join(deltas), api.FINAL)
        item, = events[-1]["response"]["output"]
        self.assertEqual((item["role"], item["type"], item["content"][0]["text"]), ("assistant", "message", api.FINAL))
        self.assertFalse(any("function_call" in json.dumps(event) for event in events))
        retry = self.post("/v1/responses", self.request_body(), Authorization=f"Bearer {api.KEY}")
        self.assertGreaterEqual(retry.status, 400)
        self.assertTrue(self.server.state.error)

    def test_wrong_destination_auth_or_prompt_fails_without_echoing_body(self) -> None:
        marker = "untrusted-body-must-not-appear"
        body = self.request_body()
        for path, payload, headers in [
            (f"/bot{api.BOT}/getMe", {}, {"Host": "example.invalid"}),
            (f"/bot{api.BOT}/deleteWebhook", {}, {}),
            (f"/bot{api.BOT}/sendMessage", {"chat_id": 42, "text": marker}, {}),
            ("/v1/responses", body, {"Authorization": f"Bearer {marker}"}),
            ("/v1/responses", {**body, "model": marker}, {"Authorization": f"Bearer {api.KEY}"}),
            ("/v1/responses", {**body, "input": [{"role": "user", "content": marker}]},
             {"Authorization": f"Bearer {api.KEY}"}),
        ]:
            response = self.post(path, payload, **headers)
            self.assertGreaterEqual(response.status, 400)
            self.assertNotIn(marker.encode(), response.read())
        self.assertEqual(self.server.state.requests, 0)


class AcceptanceTests(unittest.TestCase):
    def test_sdk_user_agent_suffix_preserves_the_exact_runtime_version(self) -> None:
        from openai_codex._initialize_metadata import validate_initialize_metadata
        from openai_codex.models import InitializeResponse

        handshake = validate_initialize_metadata(InitializeResponse(userAgent="fixture/0.173.0 (Linux; x86_64)"))
        self.assertTrue(handshake.serverInfo and run.pinned_server_version(handshake.serverInfo.version))
        for invalid in [None, "", "0.173.01", "0.173.0-beta.1", "0.174.0 (Linux)", "fixture/0.173.0"]:
            self.assertFalse(run.pinned_server_version(invalid))

    def test_cli_accepts_no_routing_or_prompt_arguments(self) -> None:
        result = subprocess.run([sys.executable, "-I", "-B", str(Path(run.__file__)), "--prompt", "do-not-echo"],
                                env=run.bootstrap_env(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(b"do-not-echo", result.stdout + result.stderr)

    def test_guard_rejects_host_network_and_unexpected_peers(self) -> None:
        self.assertFalse(api.isolated_network("linux", [(1, "lo"), (2, "eth0")]))
        self.assertFalse(api.isolated_network("win32", [(1, "lo")]))
        self.assertFalse(api.isolated_network("linux", []))
        self.assertTrue(api.isolated_network("linux", [(1, "lo")]))
        for dest in [("localhost", 8123), ("127.0.0.1", 9999), ("example.invalid", 8123), ("::1", 8123)]:
            with self.assertRaises(PermissionError):
                run.check_peer(dest, 8123)
        run.check_peer(("127.0.0.1", 8123), 8123)

    def test_platform_shell_probe_is_never_an_authorized_launch(self) -> None:
        server = api.Fixtures()
        self.addCleanup(server.close)
        for deny in (True, False):
            guard = run.LaunchGuard(server, Path("synthetic-binary"), deny_launch=deny)
            with self.assertRaisesRegex(PermissionError, "ISOLATION_POLICY"):
                guard("subprocess.Popen", ("cmd.exe", "cmd.exe /c ver", None, None))
            self.assertTrue(guard.violation)
            self.assertEqual(guard.attempts, 0)

    def test_real_gateway_reports_denied_launch_without_starting_cli(self) -> None:
        # The child audit hook denies every Popen. Success here requires a real ERROR,
        # an edited failure card, an acknowledged retry hint and zero inference calls.
        with tempfile.TemporaryDirectory(dir=run.HERE if os.name == "nt" else "/tmp") as tmp:
            # A clean checkout's verifier can share one temporary profile across all tests.
            profile = {key: tmp for key in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR")}
            profile["CODEX_HOME"] = str(Path(tmp) / "agent")
            with patch.dict(os.environ, profile):
                self.assertEqual(run.supervise(deny_launch=True), 0)
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_standalone_settings_match_the_installer_contract(self) -> None:
        source = Path(__file__).with_name("install.json")
        self.assertTrue(source.is_file())
        values = json.loads(source.read_text("utf-8"))
        self.assertEqual(values, {"telegram_bot_token": api.BOT, "owner_id": api.OWNER, "model": api.MODEL,
                                  "api_key": api.KEY, "base_url": "http://127.0.0.1:18765/v1"})

    def test_standalone_refuses_all_arguments_without_echoing_them(self) -> None:
        result = subprocess.run([sys.executable, "-I", "-B", str(Path(api.__file__)), "--host", "do-not-echo"],
                                env=run.bootstrap_env(), capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(b"do-not-echo", result.stdout + result.stderr)

    def test_environment_has_no_inherited_routing_or_secrets(self) -> None:
        names = set(run.environment(Path.cwd()))
        self.assertTrue({"HOME", "CODEX_HOME", "TMPDIR", "OTEL_SDK_DISABLED"} <= names)
        self.assertFalse(names & {"OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "CODEX_TG_BASE_URL",
                                  "CODEX_TG_TELEGRAM_API_BASE", "TELEGRAM_BOT_TOKEN", "PYTHONPATH"})

    def test_real_progress_and_storage_contracts_without_cli(self) -> None:
        with tempfile.TemporaryDirectory(dir=run.HERE if os.name == "nt" else "/tmp") as tmp:
            root = Path(tmp).resolve()
            for path in (root / "home/.codex", root / "tmp", root / "repo"):
                path.mkdir(parents=True)
            command = ("import sys; sys.path[:0]=sys.argv[1:]; "
                       "from offline_flow.test_flow import receipt_checks; "
                       "import asyncio; asyncio.run(receipt_checks())")
            child = subprocess.run([sys.executable, "-I", "-B", "-c", command, str(run.HERE.parent), str(run.ROOT / "gateway")],
                                   env=run.environment(root), cwd=root / "repo", capture_output=True, timeout=75)
            self.assertEqual(child.returncode, 0)


async def receipt_checks() -> None:
    """Test the protocol consumers separately. There is deliberately no substitute engine here."""
    from openai_codex.generated.v2_all import AgentMessageDeltaNotification
    from openai_codex.models import Notification

    from codex_tg.engine._codex_runtime import CodexEngineConfig
    from codex_tg.engine._codex_sdk import build_sdk_config
    from codex_tg.engine.codex_events import map_codex_notification
    from codex_tg.router import register_bot_commands
    from codex_tg.storage import ChatSettingsRecord, UnifiedStorage
    from codex_tg.telegram import Telegram
    from codex_tg.ui.progress_board import ProgressBoard

    case = unittest.TestCase()
    root = Path.cwd().parent
    server = api.Fixtures()
    server.start()
    guard = run.LaunchGuard(server, run.locked_bundle(), deny_launch=True)
    sys.addaudithook(guard)
    os.environ.update(run.gateway_env(root, server))
    home = root / "home/.codex"
    (home / "config.toml").write_text(run.CONFIG, encoding="utf-8")
    cwd = str(Path.cwd())
    config = build_sdk_config(CodexEngineConfig(codex_home=home, default_cwd=cwd,
                              endpoint_base_url=server.origin + "/v1", endpoint_api_key=api.KEY))
    args = list(config.launch_args_override or ())
    case.assertTrue(guard.expected_launch(sys.executable, args, cwd, dict(config.env or {})))
    for unsafe in ['openai_base_url="https://example.invalid"', 'sandbox_mode="workspace-write"']:
        changed = args[:-3] + ["--config", unsafe] + args[-3:]
        case.assertFalse(guard.expected_launch(sys.executable, changed, cwd, dict(config.env or {})))
    telegram = Telegram(api.BOT)
    board = ProgressBoard(telegram, chat_id=api.OWNER, task_id=1, engine_name="Codex", model=api.MODEL,
                          min_edit_interval=0, heartbeat_interval=0)
    try:
        await telegram.get_me()
        case.assertEqual((await telegram.get_webhook_info())["pending_update_count"], 0)
        await register_bot_commands(telegram)
        case.assertEqual(await telegram.get_updates(0), [])
        update, = await telegram.get_updates(0)
        await telegram.get_updates(update["update_id"] + 1)
        await board.start()
        # Read each frame as it arrives. The stream waits for the real card edit.
        with closing(http.client.HTTPConnection(api.HOST, server.port, timeout=12)) as client:
            body = {"model": api.MODEL, "stream": True, "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "<environment_context></environment_context>"}]},
                {"role": "user", "content": [{"type": "input_text", "text": update["message"]["text"]}]},
            ]}
            client.request("POST", "/v1/responses", json.dumps(body),
                           {"Content-Type": "application/json", "Authorization": f"Bearer {api.KEY}"})
            response = client.getresponse()
            case.assertEqual(response.status, 200)
            text = ""
            while line := await asyncio.to_thread(response.readline):
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                if event["type"] != "response.output_text.delta":
                    continue
                payload = AgentMessageDeltaNotification(thread_id="thread", turn_id="turn", item_id=event["item_id"],
                                                        delta=event["delta"])
                mapped = map_codex_notification(Notification("item/agentMessage/delta", payload),
                                                default_session_id="thread", default_turn_id="turn")
                text += mapped.assistant_delta or ""
                for notification in mapped.events:
                    await board.handle_event(notification)
        await board.finish()
        await telegram.send(api.OWNER, text)
        case.assertTrue(server.state.complete())
        case.assertFalse(guard.violation or guard.attempts)
    finally:
        await board.close()
        await telegram.close()
        server.close()

    # Build a control row through the production repositories. Each mutation below
    # must invalidate the independent observer, including an unacknowledged DONE.
    database, workspace = root / "gateway.db", Path.cwd()
    owner, key, cwd = api.OWNER, f"dm:{api.OWNER}", str(workspace)
    with UnifiedStorage(database) as storage:
        storage.sessions.ensure_chat(owner, owner, ChatSettingsRecord(api.MODEL, "medium", "medium"))
        case.assertTrue(check.pristine(database))
        storage.inbox.enqueue_batch([(api.UPDATE, b"fixture", True)], api.UPDATE + 1)
        case.assertFalse(check.pristine(database))
        storage.inbox.mark_processing(api.UPDATE, replayable=True)
        storage.inbox.mark_done(api.UPDATE)
        storage.sessions.upsert_workspace(key, chat_id=owner, cwd=cwd, session_id="thread", model=api.MODEL)
        storage.sessions.set_dm_cwd_session(owner, "codex", cwd, "thread", model=api.MODEL)
        tid, _, _ = storage.tasks.enqueue(owner, owner, "pending", api.PROMPT, [], cwd=cwd, workspace_key=key,
                                          endpoint_ref="opaque", source_ref=f"telegram:{owner}:{api.UPDATE}")
        case.assertFalse(check.running(database))
        storage.tasks.claim_next(key)
        case.assertTrue(check.running(database))
        storage.tasks.complete(tid, text)
        case.assertFalse(check.running(database))
        storage.tasks.add_event("DONE", "complete", tid)
        case.assertFalse(check.valid(database, workspace))
        storage.tasks.acknowledge_reply(tid)
        case.assertTrue(check.valid(database, workspace))
        storage.tasks.complete(tid, "unrelated")
        case.assertTrue(check.valid(database, workspace))
        storage.tasks.add_event("TOOL", "unexpected", tid)
        case.assertFalse(check.valid(database, workspace))
