"""Offline F/H checks. No system services, installers, real credentials or HTTP servers."""
from __future__ import annotations

import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock

import check_source_binding as binding
import pytest
from check_legacy_restore import verify_history, verify_restored_credentials
from mock_center import MatrixState, _make_handler

from codex_tg.backups import Backups
from codex_tg.credentials import Credentials
from codex_tg.storage import UnifiedStorage

MATRIX = Path(__file__).resolve().parent
ENGLISH = MATRIX.parents[1] / "gateway/codex_tg/locales/en.json"
REPLY = json.loads(ENGLISH.read_bytes())["queue.empty"]


def vault_bytes() -> bytes:
    versions = {
        rev: {"engine": "codex", "auth": "api_key", "base_url": f"https://{rev}.example.invalid", "api_key": f"fixture-{rev}"}
        for rev in ("previous", "current")
    }
    return json.dumps({"active": {"codex": "current"}, "versions": versions}, indent=2).encode()


def test_f_managed_restore_round_trip(tmp_path: Path) -> None:
    data, home, project = tmp_path / "data", tmp_path / "workspaces", tmp_path / "legacy"
    data.mkdir()
    home.mkdir()
    admin = tmp_path / "admin.env"
    inbox = data / "inbox.key"
    credentials = data / "credentials.json"
    admin.write_bytes(b"synthetic environment")
    inbox.write_bytes(b"i" * 32)
    credentials.write_bytes(vault_bytes())
    database = data / "gateway.db"
    with UnifiedStorage(database) as storage:
        sessions = storage.sessions
        sessions.ensure_chat(10001, 10001)
        sessions.bind_group(-10007, 10001, "Matrix group")
        sessions.upsert_workspace("dm:10001", chat_id=10001, cwd=str(project), session_id="thread-v320")
        sessions.set_dm_cwd_session(10001, "codex", str(project), "thread-v320")
        sessions.set_dm_cwd_session(10001, "codex", str(project / "previous"), "previous-v320")
        sessions.upsert_workspace("topic:-10007:12", chat_id=-10007, topic_id=12, engine="claude",
                                  cwd=str(project / "topic"), session_id="topic-v320")
        for key in ("dm:10001", "topic:-10007:12"):
            storage.db.set_meta("locale:" + key, "zh-CN")
            storage.db.set_meta("timezone:" + key, "Asia/Shanghai")
        storage.db.set_meta("matrix-v320", "retained")
        with storage.db.transaction() as db:
            db.execute("INSERT INTO tasks(chat_id,user_id,workspace_key,text,status,created_at,completed_at,final_response,cwd) "
                       "VALUES(10001,10001,'dm:10001','legacy task','DONE',1,2,'preserved output',?)", (str(project),))
    backup = Backups(data, environment=admin, codex_home=tmp_path / "codex", workspace_root=home, managed_environment=True)
    item = backup.create("matrix-managed")
    files = backup.read(item.name)["files"]
    assert base64.b64decode(files["credentials"], validate=True) == vault_bytes()
    assert "environment" not in files and "inbox-key" not in files
    with closing(sqlite3.connect(database)) as db, db:
        verify_history(db, project)
        db.execute("DELETE FROM dm_cwd_sessions")
        db.execute("UPDATE authorized_groups SET active=0")
        db.execute("DELETE FROM meta WHERE key LIKE 'locale:%' OR key LIKE 'timezone:%'")
    credentials.write_bytes(b'{"versions":{},"active":{}}')
    assert backup.restore(item.name, 10001, 10001).is_file()
    verify_restored_credentials(vault_bytes(), credentials.read_bytes())
    assert Credentials(credentials).get("claude") == {}
    assert admin.read_bytes() == b"synthetic environment" and inbox.read_bytes() == b"i" * 32
    with closing(sqlite3.connect(database)) as db:
        verify_history(db, project)
        for change in ("DELETE FROM dm_cwd_sessions WHERE session_id='previous-v320'", "UPDATE authorized_groups SET active=0",
                       "UPDATE workspaces SET session_id=NULL WHERE topic_id=12", "DELETE FROM meta WHERE key='timezone:topic:-10007:12'"):
            db.execute(change)
            with pytest.raises(AssertionError):
                verify_history(db, project)
            db.rollback()


@pytest.mark.parametrize("revision", ["current", "previous"])
@pytest.mark.parametrize("field", ["engine", "auth", "base_url", "api_key", "extra"])
def test_f_rejects_any_changed_credential_field(revision: str, field: str) -> None:
    restored = json.loads(Credentials.managed_restore_bytes(vault_bytes()))
    restored["versions"][revision][field] = "changed"
    with pytest.raises(AssertionError):
        verify_restored_credentials(vault_bytes(), json.dumps(restored).encode())


def test_f_only_allows_one_new_inactive_claude_revision() -> None:
    original = vault_bytes()
    restored = json.loads(Credentials.managed_restore_bytes(original))
    active, versions = restored["active"], restored["versions"]
    ref = active["claude"]
    for invalid in (
        json.loads(original), {**restored, "unexpected": True},
        {**restored, "active": {**active, "codex": "previous"}},
        {**restored, "active": {**active, "claude": "current"}},
        {**restored, "active": {**active, "other": ref}},
        {**restored, "versions": {k: v for k, v in versions.items() if k != "previous"}},
        {**restored, "versions": {**versions, "another": versions[ref]}},
        {**restored, "versions": {**versions, ref: {**versions[ref], "api_key": ""}}},
        {**restored, "versions": {**versions, ref: {"engine": "claude", "auth": "login"}}},
    ):
        with pytest.raises(AssertionError):
            verify_restored_credentials(original, json.dumps(invalid).encode())
    with pytest.raises(ValueError, match="Duplicate"):
        verify_restored_credentials(original, b'{"active":{},' + json.dumps(restored).encode()[1:])


@pytest.fixture
def center(tmp_path: Path) -> MatrixState:
    (tmp_path / "claim-template.json").write_text('{"telegram_bot_token":"fixture"}', encoding="ascii")
    (tmp_path / "release-public.pem").write_bytes(b"fixture")
    state = MatrixState(public_base_url="https://example.invalid", installer_path=tmp_path / "unused",
                        releases_dir=tmp_path, fixtures_dir=tmp_path, cache_dir=None, state_dir=tmp_path)
    state.shutdown_event.set()  # No actual long-poll delay in these in-process tests.
    return state


def poll(state: MatrixState, offset: int) -> list[dict[str, Any]]:
    result = state.handle_telegram("fixture", "getUpdates", {"offset": offset})[1]["result"]
    assert isinstance(result, list)
    return result


def send(state: MatrixState, text: str, chat: int = 10001) -> None:
    state.handle_telegram("fixture", "sendMessage", {"chat_id": chat, "text": text})


def test_h_restart_is_separate_from_update_actions(center: MatrixState) -> None:
    assert center.arm_binding_restart()[0] == 409
    assert center.queue_update("request")[0] == 200
    assert center.queue_binding("x" * 24)[0] == center.arm_binding_restart()[0] == 409
    assert center.binding_restart_summary()[0] == 409
    assert "binding_restart" not in center.telegram_summary()
    assert poll(center, 0)[0]["message"]["text"] == "/update normal"


def test_h_already_waiting_poll_cannot_take_new_process_update(center: MatrixState, monkeypatch: pytest.MonkeyPatch) -> None:
    waiting, resume = Event(), Event()

    def pause_old_poll(timeout: float) -> None:
        waiting.set()
        assert resume.wait(5)

    center.queue_binding("x" * 24)
    monkeypatch.setattr(center.shutdown_event, "wait", pause_old_poll)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(poll, center, 504)
        try:
            assert waiting.wait(5)
            assert center.arm_binding_restart()[0] == 200
            assert [u["update_id"] for u in poll(center, 504)] == [504]
        finally:
            resume.set()
        assert old.result(timeout=5) == []
    assert center.binding_restart_summary()[1]["deliveries"] == 1


@pytest.mark.parametrize("first", [0, 502, 503, 505, 506])
def test_h_wrong_first_poll_cannot_be_hidden_by_later_polls(center: MatrixState, first: int) -> None:
    center.queue_binding("x" * 24)
    center.arm_binding_restart()
    poll(center, first)
    poll(center, 504)
    send(center, REPLY)
    poll(center, 505)
    with pytest.raises(RuntimeError, match="first restart poll"):
        binding.restart_observed(center.binding_restart_summary()[1], REPLY)


@pytest.mark.parametrize("ack_first", [True, False])
def test_h_restart_waits_for_both_ack_and_single_reply(center: MatrixState, ack_first: bool) -> None:
    assert center.queue_binding("x" * 24)[0] == 200
    assert [u["update_id"] for u in poll(center, 503)] == [503]
    assert poll(center, 504) == []
    send(center, REPLY)  # A reply from the old process must not count.
    assert center.arm_binding_restart()[0] == 200
    assert center.arm_binding_restart()[0] == center.queue_update("request")[0] == 409
    assert not binding.restart_observed(center.binding_restart_summary()[1], REPLY)
    (update,) = poll(center, 504)
    assert update["update_id"] == 504 and update["message"]["text"] == "/queue"
    assert update["message"]["from"]["id"] == update["message"]["chat"]["id"] == 10001
    send(center, "online")
    if ack_first:
        assert poll(center, 505) == []
    else:
        send(center, REPLY)
    assert not binding.restart_observed(center.binding_restart_summary()[1], REPLY)
    if ack_first:
        send(center, REPLY)
    assert poll(center, 505) == poll(center, 505) == []
    assert binding.restart_observed(center.binding_restart_summary()[1], REPLY)
    send(center, REPLY)
    with pytest.raises(RuntimeError, match="Duplicate"):
        binding.restart_observed(center.binding_restart_summary()[1], REPLY)
    poll(center, 504)
    assert center.binding_restart_summary()[1]["deliveries"] == 2
    with pytest.raises(RuntimeError, match="first restart poll"):
        binding.restart_observed(center.binding_restart_summary()[1], REPLY)


def test_h_no_argument_install_then_fresh_done_rows_and_cursor(tmp_path: Path, center: MatrixState, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path, env = tmp_path / "gateway.db", tmp_path / "fixture.env"
    env.write_text("ALLOWED_USER_ID=10001\nALLOWED_CHAT_ID=10001\nCODEX_TG_AUTH=login\nCODEX_TG_ENABLE_CLAUDE=0\n", encoding="ascii")
    monkeypatch.setattr(binding, "DB", db_path)
    monkeypatch.setattr(binding, "ENV_FILE", env)
    monkeypatch.setattr(binding, "ENGLISH", ENGLISH)
    monkeypatch.setattr(binding, "require_isolated_gateway", lambda: 18080)
    install = Mock()
    monkeypatch.setattr(binding, "interactive_install", install)
    center.queue_binding("x" * 24)

    # Connect the real client and the two handler methods in memory, without opening a socket.
    client = Mock()
    handler = _make_handler(center)

    def request(method: str, route: str, body: str = "{}", headers: Any = None) -> None:
        assert route == "/_matrix/telegram/binding-restart"
        exchange = Mock(path=route)
        exchange._read_json_body.return_value = json.loads(body)
        getattr(handler, "do_" + method)(exchange)
        status, response = exchange._send_json.call_args.args
        client.getresponse.return_value.status = status
        client.getresponse.return_value.read.return_value = json.dumps(response).encode()

    client.request.side_effect = request
    monkeypatch.setattr("http.client.HTTPConnection", Mock(return_value=client))
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript("CREATE TABLE inbound_updates(update_id, state); INSERT INTO inbound_updates VALUES(503, 'DONE');"
                         "CREATE TABLE meta(key, value); INSERT INTO meta VALUES('telegram_offset','504'); CREATE TABLE tasks(id);")
        binding.main([])
        binding.main(["--arm-restart"])
        assert not binding.inbox_ready(db, restart=True)
        poll(center, 504)
        db.executescript("INSERT INTO inbound_updates VALUES(504,'PROCESSING'); UPDATE meta SET value='505';")
        assert not binding.inbox_ready(db, restart=True)
        poll(center, 505)
        send(center, REPLY)
        db.executescript("UPDATE inbound_updates SET state='DONE';")
        binding.main(["--verify-restart"])
        install.assert_called_once_with(18080)
        for change in ("INSERT INTO tasks VALUES(1)", "INSERT INTO inbound_updates VALUES(502,'DONE')",
                       "UPDATE meta SET value='504'", "UPDATE inbound_updates SET state='UNCERTAIN' WHERE update_id=504"):
            db.execute(change)
            with pytest.raises(RuntimeError):
                binding.inbox_ready(db, restart=True)
            db.rollback()


def test_f_only_changes_the_vault_comparison_during_managed_restore() -> None:
    script = (MATRIX / "run_scenario.sh").read_text("utf-8")
    f = script.split("run_scenario_f() {", 1)[1].split("run_scenario_g() {", 1)[0]
    legacy, rest = f.split("before = backup.restore(", 1)
    managed, rollback = rest.split("rollback --accept-rollback", 1)
    assert "snapshot_hashes /tmp/f-credentials.json /opt/codex-tg/data/credentials.json" in legacy
    assert "snapshot_hashes /tmp/f-admin.json /etc/codex-tg.env /opt/codex-tg/data/inbox.key" in legacy
    assert "verify_hashes /tmp/f-credentials.json" in legacy.split("F did not reach injected failure")[1].split("F rollback target mismatch")[0]
    assert "verify_hashes /tmp/f-credentials.json" in legacy.split('assert_health "$CANDIDATE"')[1]
    assert "verify_restored_credentials(old, credentials.read_bytes())" in managed
    assert "verify_hashes /tmp/f-credentials.json" not in managed
    assert "verify_hashes /tmp/f-admin.json" in managed and "verify_hashes /tmp/f-user.json" in managed
    assert "verify_hashes /tmp/f-restored.json" in managed.split('assert_health "$CANDIDATE"')[1]
    for manifest in ("f-user", "f-credentials", "f-before"):
        assert f"verify_hashes /tmp/{manifest}.json" in rollback.split("systemctl restart")[0]


def test_h_restart_window_is_armed_between_processes_and_rechecked_after_stop() -> None:
    script = (MATRIX / "run_scenario.sh").read_text("utf-8")
    h = script.split("run_scenario_h() {", 1)[1].split("\n}", 1)[0]
    for step in ("check_source_binding.py\n", "systemctl stop codex-tg.service", "--arm-restart",
                 "systemctl start codex-tg.service", 'assert_health "$CANDIDATE" codex', "--verify-restart",
                 "self_host.py uninstall", "--verify-restart"):
        assert step in h
        h = h.split(step, 1)[1]
