"""Multi-tab stable CSRF tests ensuring zero GET writes and zero cross-tab 403s."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.security import token_hash
from codex_tg import config_defaults

from .conftest import extract_csrf, login_and_get_csrf, patch_telegram_binding


def test_multitab_home_and_config_share_identical_csrf_without_db_writes(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    csrf_initial = login_and_get_csrf(center_client)

    # Record stored csrf_hash in SQLite before opening multiple tabs.
    with center_client.app.state.db.connect() as conn:
        before_rows = conn.execute("SELECT id_hash, csrf_hash FROM sessions").fetchall()
    assert len(before_rows) == 1
    stored_csrf_hash = str(before_rows[0]["csrf_hash"])

    # Fail test immediately if any GET page tries to mutate sessions.csrf_hash.
    def fail_on_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("GET request must not write csrf_hash to SQLite")

    monkeypatch.setattr(Database, "ensure_session_csrf_hash", fail_on_write)

    tab1 = center_client.get("/codex-deploy/")
    tab2 = center_client.get("/codex-deploy/config")
    tab1_again = center_client.get("/codex-deploy/")
    assert tab1.status_code == tab2.status_code == tab1_again.status_code == 200

    csrf_tab1 = extract_csrf(tab1.text)
    csrf_tab2 = extract_csrf(tab2.text)
    csrf_tab1_again = extract_csrf(tab1_again.text)
    assert csrf_initial == csrf_tab1 == csrf_tab2 == csrf_tab1_again

    with center_client.app.state.db.connect() as conn:
        after_rows = conn.execute("SELECT csrf_hash FROM sessions").fetchall()
    assert len(after_rows) == 1
    assert str(after_rows[0]["csrf_hash"]) == stored_csrf_hash


def test_cross_tab_concurrent_mutations_succeed_without_403(
    center_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_telegram_binding(monkeypatch)
    login_and_get_csrf(center_client)

    tab1_csrf = extract_csrf(center_client.get("/codex-deploy/").text)
    tab2_csrf = extract_csrf(center_client.get("/codex-deploy/config").text)
    assert tab1_csrf == tab2_csrf

    # Tab 2 saves Codex config template.
    codex_toml = config_defaults.render_codex_config()
    save_codex = center_client.post(
        "/codex-deploy/api/config/templates",
        json={"engine": "codex", "content": codex_toml, "note": "tab2 save"},
        headers={"X-CSRF-Token": tab2_csrf},
    )
    assert save_codex.status_code == 200

    # Without reloading Tab 1, Tab 1 verifies Telegram bot and triggers component check.
    verify_bot = center_client.post(
        "/codex-deploy/api/telegram/verify",
        json={"bot_token": "900100:" + "M" * 30},
        headers={"X-CSRF-Token": tab1_csrf},
    )
    assert verify_bot.status_code == 200

    check_comp = center_client.post(
        "/codex-deploy/api/components/check",
        json={},
        headers={"X-CSRF-Token": tab1_csrf},
    )
    assert check_comp.status_code == 200

    # Without reloading Tab 2, Tab 2 saves Claude config template.
    claude_json = config_defaults.render_claude_settings()
    save_claude = center_client.post(
        "/codex-deploy/api/config/templates",
        json={"engine": "claude", "content": claude_json, "note": "tab2 claude"},
        headers={"X-CSRF-Token": tab2_csrf},
    )
    assert save_claude.status_code == 200

    # Back to Tab 1: bind & create deployment using original Tab 1 CSRF.
    headers = {"X-CSRF-Token": tab1_csrf}
    assert center_client.post("/codex-deploy/api/telegram/bind", json={}, headers=headers).json()["bound"] is True
    deploy = center_client.post(
        "/codex-deploy/api/deployments",
        json={},
        headers={"X-CSRF-Token": tab1_csrf},
    )
    assert deploy.status_code == 200


def test_missing_or_forged_csrf_rejected_with_403(center_client: TestClient) -> None:
    login_and_get_csrf(center_client)
    endpoints = (
        ("/codex-deploy/api/telegram/verify", {"bot_token": "900100:" + "A" * 30}),
        ("/codex-deploy/api/telegram/bind", {}),
        ("/codex-deploy/api/telegram/confirm-webhook", {"bot_id": 900100, "confirmation_token": "test"}),
        ("/codex-deploy/api/deployments", {}),
        ("/codex-deploy/api/components/check", {}),
        ("/codex-deploy/api/components/rollback", {"release_id": "demo"}),
        ("/codex-deploy/api/config/templates/validate", {"engine": "claude", "content": "{}"}),
        ("/codex-deploy/api/config/templates", {"engine": "claude", "content": "{}"}),
        ("/codex-deploy/api/config/templates/claude/0/rollback", {}),
        ("/codex-deploy/api/logout", {}),
    )
    for path, payload in endpoints:
        assert center_client.post(path, json=payload).status_code == 403, f"missing CSRF allowed on {path}"
        assert (
            center_client.post(path, json=payload, headers={"X-CSRF-Token": "forged-token"}).status_code == 403
        ), f"forged CSRF allowed on {path}"


def test_logout_invalidates_all_open_tabs(center_client: TestClient) -> None:
    login_and_get_csrf(center_client)
    tab1_csrf = extract_csrf(center_client.get("/codex-deploy/").text)
    tab2_csrf = extract_csrf(center_client.get("/codex-deploy/config").text)

    out = center_client.post("/codex-deploy/api/logout", headers={"X-CSRF-Token": tab1_csrf})
    assert out.status_code == 200

    assert (
        center_client.post(
            "/codex-deploy/api/components/check",
            json={},
            headers={"X-CSRF-Token": tab1_csrf},
        ).status_code
        == 401
    )
    assert (
        center_client.post(
            "/codex-deploy/api/config/templates",
            json={"engine": "claude", "content": config_defaults.render_claude_settings()},
            headers={"X-CSRF-Token": tab2_csrf},
        ).status_code
        == 401
    )


def test_legacy_random_csrf_session_upgrades_once_and_converges(
    center_client: TestClient,
    center_settings: Settings,
) -> None:
    login_and_get_csrf(center_client)
    # Simulate a pre-v3.0 session row holding a legacy random csrf_hash.
    with center_client.app.state.db.connect() as conn:
        conn.execute("UPDATE sessions SET csrf_hash=?", (token_hash("legacy-random", center_settings.token_pepper),))

    csrf_home = extract_csrf(center_client.get("/codex-deploy/").text)
    csrf_config = extract_csrf(center_client.get("/codex-deploy/config").text)
    assert csrf_home == csrf_config

    resp = center_client.post(
        "/codex-deploy/api/components/check",
        json={},
        headers={"X-CSRF-Token": csrf_config},
    )
    assert resp.status_code == 200
