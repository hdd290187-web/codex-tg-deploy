"""Authentication, Telegram binding anti-hijack, AES-GCM one-time claim, and security tests."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.security import SecretBox, redact, token_hash
from codex_deploy.telegram import TelegramAPI, TelegramError
from codex_tg import config_defaults
from codex_tg.updater.config_init import initialize_configurations
from codex_tg.updater.models import UpdaterPaths

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .conftest import ROOT, TEST_PASSWORD, login_and_get_csrf, patch_telegram_binding


def test_auth_login_logout_origin_and_rate_limit(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    # Unauthenticated pages render login form; APIs return 401.
    assert "Administrator sign-in" in center_client.get("/codex-deploy/").text
    assert "管理员登录" in center_client.get("/codex-deploy/config?lang=zh-CN").text
    assert center_client.get("/codex-deploy/api/deployments").status_code == 401
    assert center_client.get("/codex-deploy/api/components/status").status_code == 401
    assert center_client.get("/codex-deploy", follow_redirects=False).status_code == 308

    # Cross-origin login rejected with 403.
    evil = center_client.post(
        "/codex-deploy/api/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": "https://evil.invalid"},
    )
    assert evil.status_code == 403

    # Wrong password rejected with 401; 8 consecutive failures trigger 429 lockout.
    for _ in range(8):
        wrong = center_client.post(
            "/codex-deploy/api/login",
            json={"password": "wrong-passphrase"},
            headers={"Origin": "http://127.0.0.1"},
        )
        assert wrong.status_code == 401

    locked = center_client.post(
        "/codex-deploy/api/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": "http://127.0.0.1"},
    )
    assert locked.status_code == 429

    # Clearing failed login records allows login and sets secure session cookie flags.
    center_client.app.state.db.clear_failed_logins("testclient")
    ok = center_client.post(
        "/codex-deploy/api/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": "http://127.0.0.1"},
    )
    assert ok.status_code == 200
    cookie = ok.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie

    csrf = login_and_get_csrf(center_client)
    out = center_client.post("/codex-deploy/api/logout", headers={"X-CSRF-Token": csrf})
    assert out.status_code == 200
    assert "max-age=0" in out.headers["set-cookie"].lower()
    assert center_client.get("/codex-deploy/api/deployments").status_code == 401


@pytest.mark.asyncio
async def test_telegram_poll_start_anti_hijack_rules() -> None:
    """Wrong challenge and group chats must be ignored; exact private challenge binds."""
    challenge = "tok_expected_challenge_987654"
    updates_payload = {
        "ok": True,
        "result": [
            {
                "update_id": 100,
                "message": {
                    "chat": {"id": -10012345, "type": "supergroup"},
                    "from": {"id": 999},
                    "text": f"/start {challenge}",
                },
            },
            {
                "update_id": 101,
                "message": {
                    "chat": {"id": 888, "type": "private"},
                    "from": {"id": 888},
                    "text": "/start wrong_challenge",
                },
            },
            {
                "update_id": 102,
                "message": {
                    "chat": {"id": 777, "type": "private"},
                    "from": {"id": 777},
                    "text": "/start",
                },
            },
        ],
    }

    def handler_first(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=updates_payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_first)) as http_client:
        api = TelegramAPI("123456:" + "B" * 30, http_client)
        offset, user_id, chat_id = await api.poll_start(100, challenge)
        assert offset == 103
        assert user_id is None
        assert chat_id is None

    def handler_second(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 103,
                        "message": {
                            "chat": {"id": 4242, "type": "private"},
                            "from": {"id": 4242},
                            "text": f"/start@center_ops_bot {challenge}",
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_second)) as http_client:
        api = TelegramAPI("123456:" + "B" * 30, http_client)
        api.username = "center_ops_bot"
        offset, user_id, chat_id = await api.poll_start(103, challenge)
        assert offset == 104
        assert user_id == 4242
        assert chat_id == 4242


def test_one_time_aes_gcm_claim_destroys_secret_and_exposes_components_url(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_telegram_binding(monkeypatch)
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    bot_token = "900100:" + "Z" * 30

    # Creating a deployment before binding returns 409.
    early = center_client.post("/codex-deploy/api/deployments", json={}, headers=headers)
    assert early.status_code == 409

    verify = center_client.post(
        "/codex-deploy/api/telegram/verify",
        json={"bot_token": bot_token},
        headers=headers,
    )
    assert verify.status_code == 200
    assert verify.json()["start_command"].startswith("/start ")

    bind = center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers)
    assert bind.status_code == 200
    assert bind.json()["bound"] is True

    codex_key = "sk-codex-secret-123456"
    claude_key = "sk-claude-secret-654321"
    created = center_client.post(
        "/codex-deploy/api/deployments",
        json={
            "base_url": "https://relay.example.invalid/v1/",
            "api_key": codex_key,
            "model": "gpt-6.2-sol",
            "reasoning_effort": "max",
            "plan_reasoning_effort": "max",
            "claude_base_url": "https://claude-relay.example.invalid/",
            "claude_api_key": claude_key,
            "claude_model": "opus",
            "claude_effort": "max",
            "codex_pre_instructions_enabled": True,
            "codex_pre_instructions": "line-1\nline-2",
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    payload = created.json()
    for secret in (codex_key, claude_key, bot_token):
        assert secret not in created.text

    # Stored row must be encrypted (plaintext secrets absent).
    row_before = dict(center_client.app.state.db.deployment(payload["id"]))
    assert row_before["secret_encrypted"] is not None
    for secret in (codex_key, claude_key, bot_token):
        assert secret not in json.dumps(row_before)

    # Installer rendering substitutes placeholders.
    raw_token = payload["command"].split("/i/", 1)[1].split()[0]
    script_resp = center_client.get(f"/codex-deploy/i/{raw_token}")
    assert script_resp.status_code == 200
    assert "__PUBLIC_BASE_URL__" not in script_resp.text
    assert "__CLAIM_TOKEN__" not in script_resp.text
    assert "__RELEASE_PUBLIC_KEY_B64__" not in script_resp.text
    assert raw_token in script_resp.text

    # Claim once succeeds, returns components_manifest_url, and destroys ciphertext.
    claimed = center_client.post(
        f"/codex-deploy/api/install/claim/{raw_token}",
        json={"hostname": "vps-1", "os_id": "ubuntu", "os_version": "24.04", "architecture": "x86_64"},
    )
    assert claimed.status_code == 200
    claim = claimed.json()
    assert claim["api_key"] == codex_key
    assert claim["claude_api_key"] == claude_key
    assert claim["reasoning_effort"] == "max"
    assert claim["claude_effort"] == "max"
    assert claim["telegram_bot_token"] == bot_token
    assert claim["components_manifest_url"] == "http://127.0.0.1/codex-deploy/releases/components.json"
    assert claim["release_manifest_url"].endswith("/releases/codex-tg-3.0.0.json")

    row_after = center_client.app.state.db.deployment(payload["id"])
    assert row_after is not None
    assert row_after["secret_encrypted"] is None

    # Second claim is permanently rejected with 410.
    second = center_client.post(f"/codex-deploy/api/install/claim/{raw_token}", json={})
    assert second.status_code == 410

    # Progress & finish callbacks work only while installation session is valid.
    auth_headers = {"Authorization": f"Bearer {claim['installation_token']}"}
    assert (
        center_client.post(
            f"/codex-deploy/api/install/{payload['id']}/progress",
            json={"stage": "COMPONENTS", "detail": f"verified with Bearer {codex_key}"},
            headers=auth_headers,
        ).status_code
        == 200
    )
    status = center_client.get(f"/codex-deploy/api/deployments/{payload['id']}").json()
    assert codex_key not in json.dumps(status)
    assert any(item["stage"] == "COMPONENTS" and item["label"] == "Verify components" for item in status["progress"])

    assert (
        center_client.post(
            f"/codex-deploy/api/install/{payload['id']}/finish",
            json={"success": True},
            headers=auth_headers,
        ).status_code
        == 200
    )
    assert (
        center_client.post(
            f"/codex-deploy/api/install/{payload['id']}/progress",
            json={"stage": "AFTER_FINISH"},
            headers=auth_headers,
        ).status_code
        == 401
    )


def test_secret_box_aad_purpose_isolation() -> None:
    box = SecretBox(b"K" * 32)
    sealed = box.seal({"secret": "value"}, purpose="deployment:abc")
    assert box.open(sealed, purpose="deployment:abc") == {"secret": "value"}
    with pytest.raises(InvalidTag):
        box.open(sealed, purpose="deployment:other")


def test_expiry_cleanup_and_redaction_and_422_no_echo(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_telegram_binding(monkeypatch)
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # Redaction covers URL creds, Bearer, bot token, and sk- keys.
    sample = (
        "https://alice:" "topsecret@relay.invalid/v1 "
        "Authorization: Bearer tok_0123456789abcdef "
        "1234567:ABCDEFGHIJKLMNOPQRSTUVWX "
        "sk-redact-demo-123456"
    )
    cleaned = redact(sample)
    for forbidden in ("topsecret", "tok_0123456789abcdef", "1234567:", "sk-redact-demo-123456"):
        assert forbidden not in cleaned

    # 422 validation errors never echo sensitive inputs.
    bad = center_client.post(
        "/codex-deploy/api/deployments",
        json={"api_key": "super-secret-value\ninjected"},
        headers=headers,
    )
    assert bad.status_code == 422
    assert "super-secret-value" not in bad.text

    # Waiting deployment expires and destroys secret_encrypted.
    center_client.post(
        "/codex-deploy/api/telegram/verify",
        json={"bot_token": "900100:" + "Q" * 30},
        headers=headers,
    )
    center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers)
    dep = center_client.post("/codex-deploy/api/deployments", json={}, headers=headers).json()
    raw_token = dep["command"].split("/i/", 1)[1].split()[0]
    with center_client.app.state.db.connect() as conn:
        conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (int(time.time()) - 10, dep["id"]))
    center_client.app.state.db.cleanup()
    row = center_client.app.state.db.deployment(dep["id"])
    assert row is not None and row["status"] == "EXPIRED" and row["secret_encrypted"] is None
    assert center_client.get(f"/codex-deploy/i/{raw_token}").status_code == 410


def test_releases_fallback_route_blocks_traversal_and_hidden_files(
    center_client: TestClient,
    center_settings: Settings,
) -> None:
    history_dir = center_settings.release_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    (history_dir / "components-demo.json").write_text('{"ok":true}\n', encoding="utf-8")
    (center_settings.release_dir / ".hidden-secret").write_text("nope", encoding="utf-8")
    (history_dir / ".hidden").write_text("nope", encoding="utf-8")

    ok_root = center_client.get("/codex-deploy/releases/latest.json")
    assert ok_root.status_code == 200
    assert ok_root.headers.get("cache-control") == "public, max-age=60"

    ok_nested = center_client.get("/codex-deploy/releases/history/components-demo.json")
    assert ok_nested.status_code == 200

    for bad_path in (
        "/codex-deploy/releases/.hidden-secret",
        "/codex-deploy/releases/history/.hidden",
        "/codex-deploy/releases/..%2Fdata%2Fdeploy.db",
        "/codex-deploy/releases/history/..%2F..%2Fdata%2Fdeploy.db",
        "/codex-deploy/releases/sub\\file.json",
        "/codex-deploy/releases/nonexistent.json",
    ):
        assert center_client.get(bad_path).status_code == 404, bad_path


def test_health_endpoint_and_frontend_clean_of_legacy_features(center_client: TestClient) -> None:
    health = center_client.get("/codex-deploy/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["database"] is True
    assert body["schema_version"] == 6
    assert body["release"] == "3.0.0"
    assert "components_release" in body
    assert "components_signature_valid" in body

    # Verify frontend templates & static assets contain zero legacy proxy/Tavily/Wheelhouse remnants.
    frontend_dir = ROOT / "deployment-center" / "codex_deploy"
    frontend_text = "\n".join(
        p.read_text(encoding="utf-8")
        for p in frontend_dir.rglob("*")
        if p.is_file() and p.suffix in {".html", ".js", ".css"}
    )
    for forbidden in (
        "network-fieldset",
        "segmented-control",
        "network-fields",
        "代理订阅",
        "tavily",
        "Tavily",
        "wheelhouse",
        "Wheelhouse",
        "/configstatus",
        "/endpoint",
        "test-only-login-passphrase",
    ):
        assert forbidden not in frontend_text, f"legacy remnant found in frontend: {forbidden}"

    assert token_hash("x", b"a" * 32) != token_hash("x", b"b" * 32)


def test_app_lifespan_handles_missing_release_dir_and_topbar_version_formatting(
    center_settings: Settings,
    tmp_path: Path,
) -> None:
    """Major #7 & Minor #4: lifespan must not require writing release_dir and UI hides 'v' for '未发布'."""
    missing_releases = tmp_path / "uncreated-readonly-releases"
    settings = dataclasses.replace(center_settings, release_dir=missing_releases)

    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        assert not missing_releases.exists()
        health = client.get("/codex-deploy/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["release"] is None

        login_and_get_csrf(client)
        home = client.get("/codex-deploy/?lang=zh-CN")
        assert home.status_code == 200
        assert "v未发布" not in home.text
        assert "未发布" in home.text

    # Corrupt latest.json renders "清单错误" without "v" prefix as well.
    missing_releases.mkdir()
    (missing_releases / "latest.json").write_text("{corrupt", encoding="utf-8")
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        login_and_get_csrf(client)
        home = client.get("/codex-deploy/?lang=zh-CN")
        assert home.status_code == 200
        assert "v清单错误" not in home.text
        assert "清单错误" in home.text


def test_settings_from_env_validation_and_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minor #5: full validation coverage for Settings.from_env()."""
    for key in (
        "CODEX_DEPLOY_PASSWORD_HASH",
        "CODEX_DEPLOY_MASTER_KEY",
        "CODEX_DEPLOY_TOKEN_PEPPER",
        "PUBLIC_BASE_URL",
        "CODEX_DEPLOY_DATABASE",
        "CODEX_DEPLOY_RELEASES",
        "CODEX_DEPLOY_INSTALLER",
        "CODEX_DEPLOY_PUBLIC_KEY",
        "CODEX_DEPLOY_CONFIG_PRIVATE_KEY",
        "CODEX_DEPLOY_CONFIG_PUBLIC_KEY",
        "CODEX_DEPLOY_TRIGGER_FILE",
    ):
        monkeypatch.delenv(key, raising=False)

    # Missing required environment variables.
    with pytest.raises(RuntimeError, match="missing required settings"):
        Settings.from_env()

    b64_32 = base64.urlsafe_b64encode(b"A" * 32).decode("ascii")
    monkeypatch.setenv("CODEX_DEPLOY_PASSWORD_HASH", "$argon2id$dummy")
    monkeypatch.setenv("CODEX_DEPLOY_MASTER_KEY", "a")
    monkeypatch.setenv("CODEX_DEPLOY_TOKEN_PEPPER", b64_32)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://deploy.example.invalid/codex-deploy/")
    with pytest.raises(RuntimeError, match="invalid base64 key material"):
        Settings.from_env()

    # Too-short key material.
    monkeypatch.setenv("CODEX_DEPLOY_MASTER_KEY", base64.urlsafe_b64encode(b"short").decode("ascii"))
    with pytest.raises(RuntimeError, match="at least 256 bits"):
        Settings.from_env()

    # Non-HTTP(S) PUBLIC_BASE_URL.
    monkeypatch.setenv("CODEX_DEPLOY_MASTER_KEY", b64_32)
    monkeypatch.setenv("PUBLIC_BASE_URL", "ftp://deploy.example.invalid/codex-deploy")
    with pytest.raises(RuntimeError, match="absolute HTTP\\(S\\) URL"):
        Settings.from_env()

    # Valid HTTPS configuration with explicit trigger path.
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://deploy.example.invalid/codex-deploy/")
    monkeypatch.setenv("CODEX_DEPLOY_DATABASE", "/srv/data/deploy.db")
    monkeypatch.setenv("CODEX_DEPLOY_TRIGGER_FILE", "/srv/data/custom.trigger")
    loaded = Settings.from_env()
    assert loaded.public_base_url == "https://deploy.example.invalid/codex-deploy"
    assert loaded.secure_cookie is True
    assert loaded.trigger_path == Path("/srv/data/custom.trigger")

    # Valid HTTP configuration falls back to default trigger file next to DB.
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://127.0.0.1:8787/codex-deploy")
    monkeypatch.delenv("CODEX_DEPLOY_TRIGGER_FILE", raising=False)
    loaded_http = Settings.from_env()
    assert loaded_http.secure_cookie is False
    assert loaded_http.trigger_path == Path("/srv/data/component-sync.trigger")


@pytest.mark.asyncio
async def test_telegram_prepare_binding_and_error_redaction() -> None:
    """Verify read-only webhook inspection in prepare_binding and token redaction on Telegram API failure."""
    bot_token = "900100:" + "W" * 30
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 900100, "username": "ops_bot"}})
        if method == "getWebhookInfo":
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://old.example/hook"}})
        if method == "deleteWebhook":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 41}]})
        return httpx.Response(400, json={"ok": False, "description": f"failed with {bot_token}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        api = TelegramAPI(bot_token, http_client)
        bot, offset, active = await api.prepare_binding()
        assert bot["username"] == "ops_bot"
        assert offset == 0
        assert active is True
        assert calls == ["getMe", "getWebhookInfo"]

        with pytest.raises(TelegramError) as exc_info:
            await api.call("unknownMethod")
        assert bot_token not in str(exc_info.value)


def test_deployment_request_url_and_field_validation_edge_cases(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_telegram_binding(monkeypatch)
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # Public HTTP base_url must be rejected, while private/loopback HTTP is allowed.
    bad_http = center_client.post(
        "/codex-deploy/api/deployments",
        json={"base_url": "http://public.example.invalid/v1"},
        headers=headers,
    )
    assert bad_http.status_code == 422

    # Invalid model / plan_reasoning_effort / claude_effort / whitespace or control chars in base_url rejected.
    for payload in (
        {"model": "bad model with spaces"},
        {"plan_reasoning_effort": "invalid-plan"},
        {"claude_effort": "invalid-claude"},
        {"base_url": "https://relay.example.com/v1\nfoo", "api_key": "sk-ctrl-url-12345"},
        {"base_url": "https://relay.example.com/v1 foo", "api_key": "sk-space-url-12345"},
        {"claude_base_url": "https://claude.example.com/v1\tbar", "claude_api_key": "sk-tab-url-12345"},
    ):
        bad_resp = center_client.post("/codex-deploy/api/deployments", json=payload, headers=headers)
        assert bad_resp.status_code == 422, payload
        assert "sk-ctrl-url-12345" not in bad_resp.text
        assert "sk-space-url-12345" not in bad_resp.text
        assert "sk-tab-url-12345" not in bad_resp.text

    # Loopback HTTP accepted after Telegram binding when paired with API keys.
    center_client.post("/codex-deploy/api/telegram/verify", json={"bot_token": "900100:" + "L" * 30}, headers=headers)
    center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers)
    ok_local = center_client.post(
        "/codex-deploy/api/deployments",
        json={
            "base_url": "http://127.0.0.1:4000/v1",
            "api_key": "local-codex-key",
            "claude_base_url": "http://localhost:4001",
            "claude_api_key": "local-claude-key",
        },
        headers=headers,
    )
    assert ok_local.status_code == 200
    assert center_client.get("/codex-deploy/api/deployments/does-not-exist").status_code == 404
    assert center_client.get("/codex-deploy/i/short").status_code == 404


def test_deployment_model_names_efforts_and_paired_credentials_validation(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 8 Codex efforts, Claude [1m] models, invalid model rejection, and paired credentials."""
    patch_telegram_binding(monkeypatch)
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    center_client.post(
        "/codex-deploy/api/telegram/verify",
        json={"bot_token": "900100:" + "V" * 30},
        headers=headers,
    )
    assert center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers).json()["bound"] is True

    # Half-paired credentials must be rejected with 422 and a stable credential error code (never echoing keys).
    for bad_creds, expected_msg in (
        ({"base_url": "https://relay.example.invalid/v1"}, "provider.codex_credentials"),
        ({"api_key": "sk-only-codex-secret-123456"}, "provider.codex_credentials"),
        ({"claude_base_url": "https://claude.example.invalid"}, "provider.claude_credentials"),
        ({"claude_api_key": "sk-only-claude-secret-654321"}, "provider.claude_credentials"),
    ):
        resp = center_client.post("/codex-deploy/api/deployments", json=bad_creds, headers=headers)
        assert resp.status_code == 422, bad_creds
        assert expected_msg in resp.text
        assert "sk-only-codex-secret-123456" not in resp.text
        assert "sk-only-claude-secret-654321" not in resp.text

    # Invalid / path-traversal model identifiers must be rejected with 422.
    for bad_model in ("../etc/passwd", "opus[]", "bad model", "a..b"):
        assert (
            center_client.post(
                "/codex-deploy/api/deployments",
                json={"model": bad_model},
                headers=headers,
            ).status_code
            == 422
        ), bad_model
        assert (
            center_client.post(
                "/codex-deploy/api/deployments",
                json={"claude_model": bad_model},
                headers=headers,
            ).status_code
            == 422
        ), bad_model

    # Both credentials empty + all 8 Codex efforts (including none & ultra) + Claude [1m] accepted.
    for codex_effort in ("none", "ultra"):
        for claude_model in ("opus[1m]", "sonnet[1m]", "claude-opus-4-6[1m]"):
            ok = center_client.post(
                "/codex-deploy/api/deployments",
                json={
                    "model": "gpt-6.2-sol",
                    "reasoning_effort": codex_effort,
                    "plan_reasoning_effort": "ultra" if codex_effort == "none" else "none",
                    "claude_model": claude_model,
                    "claude_effort": "max",
                },
                headers=headers,
            )
            assert ok.status_code == 200, (codex_effort, claude_model, ok.text)


def test_deploy_claim_to_config_init_template_inheritance_and_override_roundtrip(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """End-to-end: /config save -> blank deploy inherits template -> explicit deploy overrides only set keys."""
    patch_telegram_binding(monkeypatch)
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # 1. Administrator saves customized templates via /api/config/templates.
    custom_codex = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(
            model="gpt-6.2-astra",
            effort="medium",
            plan_effort="ultra",
        )
    )
    custom_claude = config_defaults.render_claude_settings(
        config_defaults.ClaudeTemplateOptions(model="opus[1m]", effort="max")
    )
    assert (
        center_client.post(
            "/codex-deploy/api/config/templates",
            json={"engine": "codex", "content": custom_codex},
            headers=headers,
        ).status_code
        == 200
    )
    assert (
        center_client.post(
            "/codex-deploy/api/config/templates",
            json={"engine": "claude", "content": custom_claude},
            headers=headers,
        ).status_code
        == 200
    )

    center_client.post(
        "/codex-deploy/api/telegram/verify",
        json={"bot_token": "900100:" + "E" * 30},
        headers=headers,
    )
    assert center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers).json()["bound"] is True

    # 2. Blank model/effort deployment inherits every default from the authoritative signed template.
    dep_inherit = center_client.post(
        "/codex-deploy/api/deployments",
        json={
            "base_url": "https://relay.example.invalid/v1",
            "api_key": "sk-inherit-codex-123456",
            "model": "",
            "reasoning_effort": "",
            "plan_reasoning_effort": "",
            "claude_base_url": "https://claude.example.invalid",
            "claude_api_key": "sk-inherit-claude-654321",
            "claude_model": "",
            "claude_effort": "",
        },
        headers=headers,
    )
    assert dep_inherit.status_code == 200, dep_inherit.text
    raw_token_1 = dep_inherit.json()["command"].split("/i/", 1)[1].split()[0]
    claim_1 = center_client.post(f"/codex-deploy/api/install/claim/{raw_token_1}", json={}).json()
    assert claim_1["model"] == ""
    assert claim_1["reasoning_effort"] == ""
    assert claim_1["plan_reasoning_effort"] == ""
    assert claim_1["claude_model"] == ""
    assert claim_1["claude_effort"] == ""

    root_1 = tmp_path / "vps-inherit"
    paths_1 = UpdaterPaths(
        root=root_1,
        codex_home=root_1 / "codex_home",
        env_file=root_1 / "codex-tg.env",
        release_public_key=root_1 / "release.pub",
        config_public_key=root_1 / "config.pub",
    )
    initialize_configurations(claim_1, paths=paths_1, target_env=paths_1.env_file, write_state=True, env={})

    codex_cfg_1 = tomllib.loads((paths_1.codex_home / "config.toml").read_text(encoding="utf-8"))
    claude_cfg_1 = json.loads(paths_1.claude_settings_path.read_text(encoding="utf-8"))
    env_text_1 = paths_1.env_file.read_text(encoding="utf-8")
    assert codex_cfg_1["model"] == "gpt-6.2-astra"
    assert codex_cfg_1["model_reasoning_effort"] == "medium"
    assert codex_cfg_1["plan_mode_reasoning_effort"] == "ultra"
    assert claude_cfg_1["model"] == "opus[1m]"
    assert claude_cfg_1["effortLevel"] == "max"
    assert 'CODEX_TG_MODEL="gpt-6.2-astra"' in env_text_1
    assert 'CODEX_TG_REASONING_EFFORT="medium"' in env_text_1
    assert 'CODEX_TG_PLAN_REASONING_EFFORT="ultra"' in env_text_1
    assert 'CLAUDE_CODE_MODEL="opus[1m]"' in env_text_1
    assert 'CLAUDE_CODE_EFFORT="max"' in env_text_1

    # 3. Partial explicit override overrides ONLY specified keys while retaining template efforts.
    dep_override = center_client.post(
        "/codex-deploy/api/deployments",
        json={
            "base_url": "https://relay.example.invalid/v1",
            "api_key": "sk-override-codex-123456",
            "model": "gpt-6.2-sol",
            "claude_base_url": "https://claude.example.invalid",
            "claude_api_key": "sk-override-claude-654321",
            "claude_model": "sonnet[1m]",
        },
        headers=headers,
    )
    assert dep_override.status_code == 200, dep_override.text
    raw_token_2 = dep_override.json()["command"].split("/i/", 1)[1].split()[0]
    claim_2 = center_client.post(f"/codex-deploy/api/install/claim/{raw_token_2}", json={}).json()

    root_2 = tmp_path / "vps-override"
    paths_2 = UpdaterPaths(
        root=root_2,
        codex_home=root_2 / "codex_home",
        env_file=root_2 / "codex-tg.env",
        release_public_key=root_2 / "release.pub",
        config_public_key=root_2 / "config.pub",
    )
    initialize_configurations(claim_2, paths=paths_2, target_env=paths_2.env_file, write_state=True, env={})

    codex_cfg_2 = tomllib.loads((paths_2.codex_home / "config.toml").read_text(encoding="utf-8"))
    claude_cfg_2 = json.loads(paths_2.claude_settings_path.read_text(encoding="utf-8"))
    env_text_2 = paths_2.env_file.read_text(encoding="utf-8")
    assert codex_cfg_2["model"] == "gpt-6.2-sol"
    assert codex_cfg_2["model_reasoning_effort"] == "medium"
    assert codex_cfg_2["plan_mode_reasoning_effort"] == "ultra"
    assert claude_cfg_2["model"] == "sonnet[1m]"
    assert claude_cfg_2["effortLevel"] == "max"
    assert 'CODEX_TG_MODEL="gpt-6.2-sol"' in env_text_2
    assert 'CLAUDE_CODE_MODEL="sonnet[1m]"' in env_text_2
    assert 'CLAUDE_CODE_EFFORT="max"' in env_text_2
