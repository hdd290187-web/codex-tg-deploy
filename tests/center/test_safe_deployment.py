"""End-to-end trust boundaries for synthetic, offline deployments and signed templates."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import pytest
import tomlkit
from fastapi.testclient import TestClient

from codex_deploy.config import Settings, official_endpoint, validated_base_url
from codex_deploy.db import Database
from codex_deploy.services.provider_service import ProviderModelsService
from codex_deploy.services.template_service import TemplateService, default_config_template, template_issues
from codex_tg.updater.config_init import render_and_merge_codex_config

from .conftest import login_and_get_csrf, patch_telegram_binding

API = "/codex-deploy/api"
CUSTOM = "https://provider.example.invalid/project/v1"


def _bind(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    patch_telegram_binding(monkeypatch)
    headers = {"X-CSRF-Token": login_and_get_csrf(client)}
    assert client.post(f"{API}/telegram/verify", json={"bot_token": "900100:" + "A" * 30}, headers=headers).is_success
    assert client.post(f"{API}/telegram/bind", headers=headers).json()["bound"]
    return headers


def test_official_custom_login_and_codex_only_claims_are_isolated(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = center_client
    headers = _bind(client, monkeypatch)
    for mode, key, base in [("official", "official-synthetic", ""), ("custom", "custom-synthetic", CUSTOM),
                            ("login", "", ""), ("unconfigured", "", "")]:
        request = {"codex_auth_mode": mode, "claude_auth_mode": "unconfigured", "api_key": key, "base_url": base, "execution_mode": "workspace",
                   "model": "default", "expected_bot_id": 900100, "expected_user_id": 55501}
        created = client.post(f"{API}/deployments", json=request, headers=headers)
        assert created.status_code == 200
        token = created.json()["command"].split("/i/")[1].split()[0]
        claim = client.post(f"{API}/install/claim/{token}", json={}).json()
        assert claim["codex_auth_mode"] == mode and claim["execution_mode"] == "workspace"
        assert claim["api_key"] == key and claim["base_url"] == (official_endpoint("codex") if mode == "official" else base)
        assert claim["claude_auth_mode"] == "unconfigured" and not claim["claude_api_key"] and not claim["claude_base_url"]
        config = tomlkit.loads(render_and_merge_codex_config(claim)).unwrap()
        assert config["sandbox_mode"] == "workspace-write" and "model_context_window" not in config
        assert "model" not in config and "review_model" not in config
        if mode == "login":
            assert config["model_provider"] == "openai" and "model_providers" not in config
        if mode == "custom":
            assert config["model_providers"]["codex_tg"]["base_url"] == CUSTOM
            assert "model_catalog_url" not in config["model_providers"]["codex_tg"]
            assert "official-synthetic" not in json.dumps(claim)
    for invalid in (
        {"execution_mode": "full"}, {"sandbox_mode": "danger-full-access"}, {"run_as": "root"},
        {"codex_auth_mode": "unconfigured", "api_key": "synthetic"},
        {"codex_auth_mode": "official", "base_url": CUSTOM, "api_key": "synthetic"},
        {"codex_auth_mode": "login", "api_key": "synthetic"},
        {"codex_auth_mode": "custom", "base_url": official_endpoint("claude"), "api_key": "synthetic"},
        {"claude_auth_mode": "custom", "claude_base_url": official_endpoint("codex"), "claude_api_key": "synthetic"},
        {"codex_auth_mode": "official", "api_key": "synthetic", "claude_auth_mode": "custom",
         "claude_api_key": "synthetic", "claude_base_url": CUSTOM},
        {"claude_auth_mode": "login"}, {"arbitrary-secret-name": "synthetic"},
    ):
        rejected = client.post(f"{API}/deployments", json=invalid, headers=headers)
        assert rejected.status_code == 422 and "synthetic" not in rejected.text
        assert "arbitrary-secret-name" not in rejected.text and "code" in rejected.json()["detail"]
    for invalid in ({"expected_bot_id": 9}, {"expected_user_id": 7}):
        assert client.post(f"{API}/deployments", json=invalid, headers=headers).status_code == 409


@pytest.mark.parametrize(("request_body", "expected"), [
    ({}, {}),
    ({"codex_auth_mode": None, "claude_auth_mode": None}, {}),
    ({"base_url": "", "api_key": "", "claude_base_url": "", "claude_api_key": ""}, {}),
    ({"base_url": official_endpoint("codex"), "api_key": "synthetic"}, {"codex_auth_mode": "official"}),
    ({"claude_base_url": CUSTOM, "claude_api_key": "synthetic"}, {"claude_auth_mode": "custom"}),
    ({"codex_auth_mode": "login"}, {"codex_auth_mode": "login"}),
    ({"claude_auth_mode": "unconfigured"}, {"claude_auth_mode": "unconfigured"}),
    ({"codex_auth_mode": "unconfigured"}, {"codex_auth_mode": "unconfigured"}),
])
def test_claim_retains_legacy_omissions_and_explicit_disconnects(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch,
    request_body: dict[str, str | None], expected: dict[str, str],
) -> None:
    headers = _bind(center_client, monkeypatch)
    created = center_client.post(f"{API}/deployments", json=request_body, headers=headers)
    assert created.is_success
    token = created.json()["command"].split("/i/")[1].split()[0]
    claimed = center_client.post(f"{API}/install/claim/{token}", json={})
    assert claimed.is_success
    claim = claimed.json()
    assert {k: v for k, v in claim.items() if k.endswith("_auth_mode")} == expected
    for key in ("base_url", "api_key", "claude_base_url", "claude_api_key"):
        assert claim[key] == request_body.get(key, "")


def test_official_and_custom_catalog_get_only_no_auth_or_path_fallback(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = center_client
    headers = {"X-CSRF-Token": login_and_get_csrf(client)}
    requests = []

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET" and not request.content and not request.headers.get("cookie")
        return httpx.Response(401, text="never reflect this upstream body", headers={"Set-Cookie": "untrusted=1"})

    async def dns(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34"]

    service = ProviderModelsService(http_client=httpx.AsyncClient(transport=httpx.MockTransport(capture)), dns_resolver=dns)
    monkeypatch.setattr(client.app.state, "provider_service", service)
    for engine, mode, base in (("codex", "official", ""), ("claude", "official", ""),
                               ("codex", "custom", CUSTOM), ("claude", "custom", CUSTOM)):
        key = f"{engine}-{mode}-synthetic"
        result = client.post(f"{API}/provider/models", headers=headers,
                             json={"engine": engine, "auth_mode": mode, "base_url": base, "api_key": key})
        assert result.json()["code"] == "provider.auth" and result.json()["params"]["status"] == 401
        assert key not in result.text and "never reflect" not in result.text
        req = requests[-1]
        assert str(req.url) == (base or official_endpoint(engine) + ("/v1" if engine == "claude" else "")) + "/models"
        if engine == "claude":
            assert req.headers["x-api-key"] == key and "authorization" not in req.headers
        else:
            assert req.headers["authorization"] == "Bearer " + key and "x-api-key" not in req.headers
    for mode, base in (("official", CUSTOM), ("custom", official_endpoint("codex")), ("custom", "")):
        invalid = client.post(f"{API}/provider/models", headers=headers,
                              json={"engine": "codex", "auth_mode": mode, "base_url": base, "api_key": "synthetic"})
        assert invalid.status_code == 400
    assert len(requests) == 4


@pytest.mark.parametrize("url", [
    "http://public.example.invalid/v1", "https://good.invalid@else.invalid/", "https://@else.invalid/",
    "https://host.invalid:0", "https://host.invalid:65536", "https://host.invalid:/v1", "https://[::1",
    "https://host.invalid/%2E%2E/private", "https://host.invalid/../private", "https://host.invalid/#",
    "https://host.invalid/?", "https://host.invalid\\@other.invalid", "https://0177.0.0.1/v1",
    "https://host.invalid/$(id)", "https://host.invalid/';echo", "https://host.invalid/path\nsecond",
])
def test_no_shell_or_ambiguous_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validated_base_url(url, public_center=True)


def test_https_cookie_and_expiry_boundaries(center_settings: Settings) -> None:
    from codex_deploy.app import create_app

    from .conftest import TEST_PASSWORD

    origin = "https://center.example.invalid"
    secure = dataclasses.replace(center_settings, public_base_url=origin + "/codex-deploy", secure_cookie=True)
    with TestClient(create_app(secure), base_url=origin) as client:
        login = client.post(f"{API}/login", headers={"Origin": origin}, json={"password": TEST_PASSWORD})
        assert all(attr in login.headers["set-cookie"] for attr in ("Secure", "SameSite=strict", "HttpOnly", "Path=/codex-deploy/"))
        with client.app.state.db.connect() as conn:
            conn.execute("UPDATE sessions SET expires_at=?", (int(time.time()),))
        assert client.get(f"{API}/deployments").status_code == 401
    with pytest.raises(ValueError):
        dataclasses.replace(center_settings, public_base_url="http://public.example.invalid/codex-deploy")


def test_installer_command_pins_script_before_execution(
    center_client: TestClient, center_settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    client = center_client
    headers = _bind(client, monkeypatch)
    center_settings.installer_template.write_text(
        "# __PUBLIC_BASE_URL__ __CLAIM_TOKEN__ __RELEASE_PUBLIC_KEY_B64__\nprintf ok > marker\n", encoding="utf-8",
    )
    result = client.post(f"{API}/deployments", json={}, headers=headers).json()
    command = result["command"]
    assert "| bash" not in command and "--max-redirs 0" in command
    token = command.split("/i/")[1].split()[0]
    script = client.get(f"/codex-deploy/i/{token}").content
    assert result["installer_sha256"] == hashlib.sha256(script).hexdigest()
    assert result["installer_sha256"] in command
    bash = shutil.which("bash") if os.name != "nt" else str(Path(os.environ["PROGRAMFILES"]) / "Git/bin/bash.exe")
    assert bash and Path(bash).is_file()
    # This shell function consumes the URL locally. No external curl or privileged installer runs.
    prefix = '''set -eu
export TMPDIR="$PWD"
curl() { cat >/dev/null; cat fixture > "${!#}"; }
'''
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC") if k in os.environ}
    for changed in (True, False):
        (tmp_path / "fixture").write_bytes(script + (b"# changed" if changed else b""))
        proc = subprocess.run([bash, "--norc", "--noprofile", "-s"], input=(prefix + command + "\n").encode(),
                              capture_output=True, cwd=tmp_path, env=env, timeout=10)
        assert (proc.returncode != 0) == changed
        assert (tmp_path / "marker").exists() is not changed
        assert not list(tmp_path.glob("tmp.*"))
    assert (tmp_path / "marker").read_bytes() == b"ok"


def test_template_validation_locales_secret_history_and_signed_cache_recovery(
    center_client: TestClient, center_settings: Settings,
) -> None:
    client = center_client
    headers = {"X-CSRF-Token": login_and_get_csrf(client)}
    codex = default_config_template("codex")
    claude = default_config_template("claude")
    for engine, content in (
        ("codex", codex.replace('"workspace-write"', '"danger-full-access"')),
        ("codex", codex + '\n[profiles.unsafe]\nsandbox_mode="danger-full-access"'),
        ("codex", codex + '\n[model_providers.codex_tg.env_http_headers]\nX="HOME"'),
        ("codex", codex + '\n[hooks]\ncommand="echo"'),
        ("codex", codex.replace(official_endpoint("codex"), CUSTOM)),
        ("codex", codex.replace('"CODEX_TG_API_KEY"', '"OTHER_ENV"')),
        ("claude", claude.replace("dontAsk", "bypassPermissions")),
        ("claude", '{"apiKeyHelper":"echo"}'), ("claude", '{"hooks":{"PreToolUse":[{}]}}'),
        ("claude", '{"permissions":{"allow":["Bash(*)"]}}'), ("claude", '{"model":"first","model":"second"}'),
        ("claude", '{"env":{"ANTHROPIC_BASE_URL":"https://other.invalid"}}'),
        ("claude", '{"mcpServers":{"cmd":{"command":"test"}}}'),
    ):
        assert template_issues(engine, content)
        assert client.post(f"{API}/config/templates", headers=headers, json={"engine": engine,"content": content}).status_code == 422
    secret = "opaque-synthetic-marker"
    body = {"engine": "codex", "content": codex + "\n# password=" + secret}
    messages = []
    for lang in ("zh-CN", "en"):
        result = client.post(f"{API}/config/templates/validate", json=body, headers={**headers, "Accept-Language": lang})
        assert result.json()["issues"] == [{"code": "config.invalidSecret", "params": {}}]
        assert secret not in result.text
        messages.append(result.json()["errors"][0])
    assert messages[0] != messages[1]
    db = client.app.state.db
    with db.connect() as conn:
        conn.execute("UPDATE config_template_snapshots SET envelope_json=?", (json.dumps({"spoofed": secret}),))
    service = TemplateService(db, center_settings)
    assert secret.encode() not in service.initialize_cache().envelope_bytes
    db.put_config_template("codex", body["content"], hashlib.sha256(body["content"].encode()).hexdigest())
    assert db.config_template("codex", 1)["content"] == body["content"]
    client.app.state.template_service.initialize_cache()
    assert client.get("/codex-deploy/config-templates/latest.json").status_code == 409
    history = client.get(f"{API}/config/templates")
    assert history.json()["review_required"] == ["codex"] and secret not in history.text
    assert client.get(f"{API}/config/templates/codex/1").json()["redacted"]
    assert client.post(f"{API}/config/templates/codex/1/rollback", json={}, headers=headers).status_code == 422
    assert client.post(f"{API}/config/templates", json={"engine":"codex", "content":codex}, headers=headers).is_success
    assert client.get("/codex-deploy/config-templates/latest.json").json()["codex"]["version"] == 2
    assert db.config_template("codex", 1)["content"] == body["content"]


def test_v6_migration_preserves_custom_revisions_and_updates_exact_defaults_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_deploy import db as db_module

    path = tmp_path / "synthetic-v5.db"
    db = Database(path)
    stock = {"codex": 'model = "old"\n', "claude": '{"permissions":{"defaultMode":"bypassPermissions"}}\n'}
    monkeypatch.setattr(db_module, "_V320_DEFAULTS", {k:hashlib.sha256(v.encode()).hexdigest() for k,v in stock.items()})
    custom = stock["codex"] + "# local notes\n"
    for engine, text in (("codex", stock["codex"]), ("codex", custom), ("claude", stock["claude"].replace("\n", "\r\n"))):
        db.put_config_template(engine, text, hashlib.sha256(text.encode()).hexdigest())
    db.set_manifest_version(14)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=6")
        conn.execute("ALTER TABLE bot_bindings DROP COLUMN confirmation_hash")
        conn.execute("ALTER TABLE bot_bindings DROP COLUMN confirmation_expires_at")
    for _ in range(2):
        upgraded = Database(path)
        assert upgraded.get_manifest_version() == 15
        assert upgraded.schema_version() == 6
        assert [r["content"] for r in upgraded.config_templates("codex")] == [custom, stock["codex"]]
        assert [r["content"] for r in upgraded.config_templates("claude")] == [
            default_config_template("claude"), stock["claude"].replace("\n", "\r\n")]


def test_expired_or_corrupt_claim_cannot_leave_a_live_install_session(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = center_client
    headers = _bind(client, monkeypatch)
    db = client.app.state.db
    for expired in (True, False):
        created = client.post(f"{API}/deployments", headers=headers, json={}).json()
        token = created["command"].split("/i/")[1].split()[0]
        with db.connect() as conn:
            if expired:
                conn.execute("UPDATE deployments SET expires_at=? WHERE id=?", (int(time.time()), created["id"]))
            else:
                conn.execute("UPDATE deployments SET secret_encrypted='invalid' WHERE id=?", (created["id"],))
        assert client.post(f"{API}/install/claim/{token}", json={}).status_code == 410
        stored = db.deployment(created["id"])
        assert stored["secret_encrypted"] is None and stored["install_session_hash"] is None
        assert stored["status"] == ("EXPIRED" if expired else "FAILED")


def test_unconfigured_engine_quarantine_does_not_block_codex_only(
    center_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = center_client
    headers = _bind(client, monkeypatch)
    unsafe = '{"permissions":{"defaultMode":"bypassPermissions"}}'
    client.app.state.db.put_config_template("claude", unsafe, hashlib.sha256(unsafe.encode()).hexdigest())
    client.app.state.template_service.initialize_cache()
    body = {"codex_auth_mode": "official", "api_key": "synthetic-codex"}
    assert client.post(f"{API}/deployments", headers=headers, json=body).is_success
    both = {**body, "claude_auth_mode": "official", "claude_api_key": "synthetic-claude"}
    assert client.post(f"{API}/deployments", headers=headers, json=both).status_code == 409
    assert client.get(f"{API}/config/templates").json()["review_required"] == ["claude"]


def test_component_diagnostics_and_release_route_never_export_private_files(
    center_client: TestClient, center_settings: Settings,
) -> None:
    client = center_client
    login_and_get_csrf(client)
    db = client.app.state.db
    job = db.create_component_sync_job("check", requested_by="web")
    secret = "opaque-diagnostic-fixture"
    detail = f"password={secret}"
    db.finish_component_sync_job(job["id"], "FAILED", error_summary=detail, log_summary=detail,
                                 checks=[{"name": "safe", "detail": detail, "passed": False}])
    for suffix in ("status", f"jobs/{job['id']}"):
        response = client.get(f"{API}/components/{suffix}")
        assert response.is_success and secret not in response.text and "REDACTED" in response.text
    for name in ("private.pem", "debug.log", "secret.json", "history/temporary.db"):
        target = center_settings.release_dir / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(secret, encoding="utf-8")
        assert client.get(f"/codex-deploy/releases/{name}").status_code == 404
    assert "master_key" not in repr(center_settings) and "token_pepper" not in repr(center_settings)
