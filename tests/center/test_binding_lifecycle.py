"""Exercise the production router and database with synthetic Telegram responses only."""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.deps import COOKIE_NAME
from codex_deploy.security import install_log_redaction, redact, token_hash

from .conftest import TEST_PASSWORD, login_and_get_csrf, patch_telegram_binding

API = "/codex-deploy/api"
BOT_TOKEN = "1234567:" + "A" * 31
ORIGIN = "http://127.0.0.1"


class LocalBot:
    """Telegram Bot API fixture. Unknown requests fail closed."""

    def __init__(self) -> None:
        self.url = "https://hook.example.invalid/DO-NOT-EXPOSE"
        self.deletes = 0
        self.calls: list[str] = []
        self.updates: list[dict[str, Any]] = []
        self.fail_delete = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append(method)
        assert request.method == "POST"
        if method == "getMe":
            result: Any = {"id": 1234567, "username": "local_test_bot", "is_bot": True}
        elif method == "getWebhookInfo":
            result = {"url": self.url}
        elif method == "getUpdates":
            assert not self.url
            assert "allowed_updates" not in json.loads(request.content)
            result = self.updates
        elif method == "deleteWebhook":
            assert json.loads(request.content) == {"drop_pending_updates": False}
            self.deletes += 1
            self.url = ""
            if self.fail_delete:
                raise httpx.ReadTimeout("network failure " + BOT_TOKEN)
            result = True
        else:
            raise AssertionError("unexpected Telegram method")
        return httpx.Response(200, json={"ok": True, "result": result})


@pytest.fixture
def bot(center_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> LocalBot:
    local = LocalBot()
    monkeypatch.setattr(center_client.app.state.http, "_transport", httpx.MockTransport(local))
    return local


def _verify(client: TestClient, csrf: str) -> dict[str, Any]:
    response = client.post(f"{API}/telegram/verify", json={"bot_token": BOT_TOKEN}, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert BOT_TOKEN not in response.text and "DO-NOT-EXPOSE" not in response.text
    return response.json()


def _confirm(client: TestClient, csrf: str, verified: dict[str, Any], bot_id: int = 1234567) -> httpx.Response:
    return client.post(
        f"{API}/telegram/confirm-webhook",
        json={"confirmation_token": verified["confirmation_token"], "bot_id": bot_id},
        headers={"X-CSRF-Token": csrf},
    )


def test_webhook_read_only_verify_and_one_shot_confirmation(
    center_client: TestClient, bot: LocalBot, caplog: pytest.LogCaptureFixture,
) -> None:
    client = center_client
    csrf = login_and_get_csrf(client)
    headers = {"X-CSRF-Token": csrf}
    with caplog.at_level(logging.DEBUG):
        initial = _verify(client, csrf)
        assert initial["confirmation_required"] and initial["webhook_active"] and not initial["webhook_removed"]
        assert "start_url" not in initial and "start_command" not in initial
        assert 0 < initial["confirmation_expires_at"] - int(time.time()) <= 120
        assert bot.calls == ["getMe", "getWebhookInfo"]
        pending = client.get(f"{API}/telegram/bind").json()
        assert pending["confirmation_required"] and "confirmation_token" not in pending
        assert client.post(f"{API}/telegram/bind", headers=headers).status_code == 409
        assert client.post(f"{API}/deployments", headers=headers, json={}).status_code == 409
        with client.app.state.db.connect() as conn:
            row = dict(conn.execute("SELECT * FROM bot_bindings").fetchone())
        for secret in (initial["confirmation_token"], BOT_TOKEN, bot.url):
            assert secret not in json.dumps(row)
        assert _confirm(client, csrf, initial, bot_id=1234568).status_code == 409
        assert _confirm(client, csrf, {"confirmation_token": "wrong"}).status_code == 409
        assert _confirm(client, "forged", initial).status_code == 403
        assert bot.calls == ["getMe", "getWebhookInfo"]
        accepted = _confirm(client, csrf, initial)
        assert accepted.status_code == 200
        assert accepted.json()["webhook_removed"] is True
        assert not accepted.json()["confirmation_required"]
        assert accepted.json()["start_url"].startswith("https://t.me/local_test_bot?start=")
        assert _confirm(client, csrf, initial).status_code == 409
        assert bot.deletes == 1
        assert bot.calls == ["getMe", "getWebhookInfo"] * 2 + ["deleteWebhook"]
        assert client.get(f"{API}/telegram/bind").json()["start_url"] == accepted.json()["start_url"]
        assert "getUpdates" not in bot.calls
    assert BOT_TOKEN not in caplog.text
    assert initial["confirmation_token"] not in caplog.text


def test_webhook_changed_timeout_replacement_and_expiration(
    center_client: TestClient, bot: LocalBot,
) -> None:
    client = center_client
    csrf = login_and_get_csrf(client)
    first = _verify(client, csrf)
    second = _verify(client, csrf)
    assert _confirm(client, csrf, first).status_code == 409
    bot.url = "https://hook.example.invalid/changed"
    assert _confirm(client, csrf, second).json()["detail"]["code"] == "telegram.webhook_changed"
    assert _confirm(client, csrf, second).status_code == 409
    expired = _verify(client, csrf)
    with client.app.state.db.connect() as conn:
        conn.execute("UPDATE bot_bindings SET confirmation_expires_at=?", (int(time.time()),))
    assert _confirm(client, csrf, expired).status_code == 409
    assert bot.deletes == 0
    bot.fail_delete = True
    ambiguous = _verify(client, csrf)
    failure = _confirm(client, csrf, ambiguous)
    assert failure.status_code == 502 and BOT_TOKEN not in failure.text
    assert _confirm(client, csrf, ambiguous).status_code == 409
    assert bot.deletes == 1


def test_webhook_bound_to_session_and_spent_exactly_once_across_workers(
    center_client: TestClient, center_settings: Settings, bot: LocalBot,
) -> None:
    client = center_client
    csrf = login_and_get_csrf(client)
    initial = _verify(client, csrf)
    previous = client.cookies[COOKIE_NAME]
    client.cookies.clear()
    other_csrf = login_and_get_csrf(client)
    _verify(client, other_csrf)
    assert _confirm(client, other_csrf, initial).status_code == 409
    assert bot.deletes == 0
    # Two independent DB handles share no Python lock or process-local confirmation cache.
    dbs = [Database(center_settings.database_path) for _ in range(2)]
    session = token_hash(previous, center_settings.token_pepper)
    row = dbs[0].binding(session)
    assert row is not None
    gate = Barrier(2)

    def spend(db: Database) -> bool:
        gate.wait(timeout=5)
        return db.consume_webhook_confirmation(session, 1234567, row["confirmation_hash"], row["token_encrypted"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(spend, dbs)) == [False, True]


def test_start_is_private_exact_single_use_and_cannot_race_reverification(
    center_client: TestClient, bot: LocalBot, center_settings: Settings,
) -> None:
    bot.url = ""
    client = center_client
    csrf = login_and_get_csrf(client)
    headers = {"X-CSRF-Token": csrf}
    first = _verify(client, csrf)
    assert not first["confirmation_required"] and "confirmation_token" not in first
    session = token_hash(client.cookies[COOKIE_NAME], center_settings.token_pepper)
    db = client.app.state.db
    previous = db.binding(session)["token_encrypted"]
    start = _verify(client, csrf)["start_command"]
    assert not db.update_binding_poll(session, previous, 100, 44, 44, previous)

    def message(n: int, text: str, chat: int = 55, **extra: object) -> dict[str, Any]:
        return {"update_id": n, "message": {"chat": {"id": chat, "type": "private"},
                "from": {"id": 55}, "text": text, **extra}}

    bot.updates = [message(1, first["start_command"]), message(2, start.replace("/start", "/start@another_bot")),
                   message(3, start, chat=66), message(4, "/start 这是测试"), message(5, start, forward_date=17),
                   message(6, start, **{"from": {"id": 55, "is_bot": True}})]
    assert client.post(f"{API}/telegram/bind").status_code == 403
    assert not client.get(f"{API}/telegram/bind").json()["bound"]
    assert "getUpdates" not in bot.calls
    assert not client.post(f"{API}/telegram/bind", headers=headers).json()["bound"]
    bot.updates = [message(1, start), message(7, "old task"),
                   message(8, start.replace("/start", "/start@local_test_bot")), message(9, "/status")]
    bound = client.post(f"{API}/telegram/bind", headers=headers).json()
    assert bound["bound"] and bound["user_id"] == bound["chat_id"] == 55
    assert "start_url" not in bound and "start_command" not in bound
    stored = db.binding(session)
    assert "challenge" not in client.app.state.box.open(stored["token_encrypted"], purpose=f"telegram:{session}")
    assert client.post(f"{API}/telegram/bind", headers=headers).json() == bound
    assert bot.calls.count("getUpdates") == 2
    assert stored["update_offset"] == 9
    created = client.post(f"{API}/deployments", headers=headers, json={}).json()
    token = created["command"].split("/i/")[1].split()[0]
    claimed = client.post(f"{API}/install/claim/{token}", json={})
    assert claimed.status_code == 200 and claimed.json()["telegram_offset"] == 9
    assert client.post(f"{API}/logout", headers=headers).status_code == 200
    assert db.binding(session) is None


def test_login_origin_session_rotation_and_csrf(center_client: TestClient, center_settings: Settings) -> None:
    client = center_client
    for headers in ({}, {"Origin": "null"}, {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}):
        assert client.post(f"{API}/login", json={"password": TEST_PASSWORD}, headers=headers).status_code == 403
    first = login_and_get_csrf(client)
    old = token_hash(client.cookies[COOKIE_NAME], center_settings.token_pepper)
    second = login_and_get_csrf(client)
    assert first != second and client.app.state.db.session(old) is None
    for headers in ({"Origin": "https://elsewhere.invalid", "X-CSRF-Token": second},
                    {"X-CSRF-Token": first}, {"X-CSRF-Token": second, "Sec-Fetch-Site": "cross-site"}):
        assert client.post(f"{API}/logout", headers=headers).status_code == 403
    assert client.post(f"{API}/logout", headers=[("X-CSRF-Token", second)] * 2).status_code == 403


def test_parallel_claim_and_finish_redact_logs_and_reject_replays(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    patch_telegram_binding(monkeypatch)
    client = center_client
    csrf = login_and_get_csrf(client)
    headers = {"X-CSRF-Token": csrf}
    _verify(client, csrf)
    assert client.post(f"{API}/telegram/bind", headers=headers).json()["bound"]
    created = client.post(f"{API}/deployments", headers=headers, json={}).json()
    token = created["command"].split("/i/")[1].split()[0]
    deployment = created["id"]
    db = client.app.state.db

    def claim(_: int) -> httpx.Response:
        return client.post(f"{API}/install/claim/{token}", json={"hostname": "private-host-marker"})

    with caplog.at_level(logging.INFO), ThreadPoolExecutor(max_workers=2) as pool:
        assert client.get(f"/codex-deploy/i/{token}").status_code == 200
        responses = list(pool.map(claim, range(2)))
        assert sorted(r.status_code for r in responses) == [200, 410]
        assert db.deployment(deployment)["secret_encrypted"] is None
        install = next(r.json()["installation_token"] for r in responses if r.status_code == 200)
        auth = {"Authorization": f"Bearer {install}"}
        assert client.post(f"{API}/install/{deployment}/progress", headers=auth,
                           json={"stage": "SYSTEM", "detail": f"{install} password=not-for-logs"}).status_code == 200

        def finish(success: bool) -> int:
            return client.post(f"{API}/install/{deployment}/finish", headers=auth,
                               json={"success": success, "error": f"{install} password=not-for-logs"}).status_code

        assert sorted(pool.map(finish, [True, False])) == [200, 401]
        assert client.post(f"{API}/install/{deployment}/progress", headers=auth,
                           json={"stage": "SYSTEM"}).status_code == 401
    history = client.get(f"{API}/deployments/{deployment}").json()
    assert len([x for x in history["progress"] if x["stage"] in {"SUCCESS", "FAILED"}]) == 1
    for value in (token, install, "not-for-logs", "private-host-marker"):
        assert value not in caplog.text and value not in json.dumps(history)


@pytest.mark.parametrize("family", ["httpx", "httpx2"])
def test_transport_logging_does_not_expose_one_time_urls(family: str, caplog: pytest.LogCaptureFixture) -> None:
    install_log_redaction()
    install_log_redaction()
    core = family.replace("httpx", "httpcore")
    names = [family, core, *(f"{core}.{child}" for child in ("http11", "http2", "connection", "proxy", "socks"))]
    sample = "synthetic-local-claim"
    with caplog.at_level(logging.INFO):
        for name in names:
            logging.getLogger(name).info("POST %s", f"https://example.invalid/api/install/claim/{sample}")
    assert sample not in caplog.text
    for name in names:
        assert any(record.name == name and "claim/[REDACTED]" in record.getMessage() for record in caplog.records)


def test_http_redaction_covers_command_urls_headers_and_bot_paths() -> None:
    value = "synthetic-only-credential"
    sample = f'"apiKey":"{value}" x-api-key: {value} /start {value} ?start={value} /i/{value} '
    sample += f"Cookie: codex_deploy_session={value} /api/install/claim/{value} /bot{BOT_TOKEN}/getMe"
    assert value not in redact(sample) and BOT_TOKEN not in redact(sample)
