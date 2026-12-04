"""Atomic Ed25519 config template signature cache, envelope, and validator tests."""
from __future__ import annotations

import base64
import hashlib
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.services import template_service as template_service_mod
from codex_tg import config_defaults

from .conftest import login_and_get_csrf


def test_get_endpoints_never_touch_private_key_and_self_verify(
    center_client: TestClient,
    center_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /config-templates/latest.{json,json.sig,envelope.json} must strictly use cached snapshot."""
    # Remove private key file from disk AND sabotage load_ed25519_private_key.
    center_settings.config_signing_private_key_path.unlink()

    def forbid_private_key(_path: object) -> object:
        raise AssertionError("GET endpoints must never load Ed25519 private key")

    monkeypatch.setattr(template_service_mod, "load_ed25519_private_key", forbid_private_key)

    manifest_resp = center_client.get("/codex-deploy/config-templates/latest.json")
    sig_resp = center_client.get("/codex-deploy/config-templates/latest.json.sig")
    env_resp = center_client.get("/codex-deploy/config-templates/latest.envelope.json")

    assert manifest_resp.status_code == 200
    assert sig_resp.status_code == 200
    assert env_resp.status_code == 200

    # Headers must carry matching ETag and X-Template-Version.
    expected_sha = hashlib.sha256(manifest_resp.content).hexdigest()
    expected_etag = f'"{expected_sha}"'
    for resp in (manifest_resp, sig_resp, env_resp):
        assert resp.headers.get("etag") == expected_etag
        assert resp.headers.get("x-template-version") == "0"
        assert resp.headers.get("cache-control") == "no-store"

    # Verify raw Ed25519 signature against public key.
    public_key = serialization.load_pem_public_key(center_settings.config_public_key_path.read_bytes())
    public_key.verify(sig_resp.content, manifest_resp.content)

    # Single-request envelope must be byte-identical to latest.json + latest.json.sig and self-verifying.
    envelope = env_resp.json()
    assert envelope["algorithm"] == "ed25519"
    assert envelope["version"] == "0"
    assert envelope["manifest_sha256"] == expected_sha
    decoded_manifest = base64.b64decode(envelope["manifest_b64"])
    decoded_sig = base64.b64decode(envelope["signature_b64"])
    assert decoded_manifest == manifest_resp.content
    assert decoded_sig == sig_resp.content
    public_key.verify(decoded_sig, decoded_manifest)
    assert envelope["manifest"] == manifest_resp.json()


def test_restart_hydrates_valid_snapshot_from_sqlite_without_private_key(
    center_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When DB already holds a valid matching snapshot, startup hydrates without private key."""
    with TestClient(create_app(center_settings), base_url="http://testserver") as first:
        first_manifest = first.get("/codex-deploy/config-templates/latest.json").content
        first_sig = first.get("/codex-deploy/config-templates/latest.json.sig").content

    # Delete private key before restarting app.
    center_settings.config_signing_private_key_path.unlink()

    def forbid_private_key(_path: object) -> object:
        raise AssertionError("startup hydration should reuse verified SQLite snapshot")

    monkeypatch.setattr(template_service_mod, "load_ed25519_private_key", forbid_private_key)

    with TestClient(create_app(center_settings), base_url="http://testserver") as second:
        assert second.get("/codex-deploy/config-templates/latest.json").content == first_manifest
        assert second.get("/codex-deploy/config-templates/latest.json.sig").content == first_sig


def test_save_and_rollback_atomically_refresh_signed_cache(
    center_client: TestClient,
    center_settings: Settings,
) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    public_key = serialization.load_pem_public_key(center_settings.config_public_key_path.read_bytes())

    codex_v1 = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(model="gpt-5.6-sol", effort="max")
    )
    res1 = center_client.post(
        "/codex-deploy/api/config/templates",
        json={"engine": "codex", "content": codex_v1, "note": "enable max effort"},
        headers=headers,
    )
    assert res1.status_code == 200
    assert res1.json()["version"] == 1
    assert res1.json()["manifest_version"] == "1"

    claude_v1 = config_defaults.render_claude_settings(
        config_defaults.ClaudeTemplateOptions(model="opus", effort="max")
    )
    res2 = center_client.post(
        "/codex-deploy/api/config/templates",
        json={"engine": "claude", "content": claude_v1, "note": "claude opus max"},
        headers=headers,
    )
    assert res2.status_code == 200
    assert res2.json()["version"] == 1
    assert res2.json()["manifest_version"] == "2"

    # Rollback Codex to default v0 creates Codex v2 -> manifest version 3.
    rb = center_client.post(
        "/codex-deploy/api/config/templates/codex/0/rollback",
        json={},
        headers=headers,
    )
    assert rb.status_code == 200
    rb_data = rb.json()
    assert rb_data["version"] == 2
    assert rb_data["rolled_back_from"] == 0
    assert rb_data["manifest_version"] == "3"

    manifest_resp = center_client.get("/codex-deploy/config-templates/latest.json")
    sig_resp = center_client.get("/codex-deploy/config-templates/latest.json.sig")
    env_resp = center_client.get("/codex-deploy/config-templates/latest.envelope.json")
    assert manifest_resp.headers["x-template-version"] == "3"
    assert env_resp.json()["version"] == "3"
    public_key.verify(sig_resp.content, manifest_resp.content)
    parsed = manifest_resp.json()
    assert parsed["codex"]["version"] == 2
    assert parsed["claude"]["version"] == 1
    assert parsed["codex"]["content"] == config_defaults.render_codex_config()
    assert parsed["claude"]["content"] == claude_v1


def test_validate_endpoint_v3_rules_positive_and_negative(center_client: TestClient) -> None:
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # Missing X-CSRF-Token must be rejected with 403.
    no_csrf = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": config_defaults.render_codex_config()},
    )
    assert no_csrf.status_code == 403

    # Valid Codex default template.
    ok_codex = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": config_defaults.render_codex_config()},
        headers=headers,
    )
    assert ok_codex.status_code == 200
    assert ok_codex.json() == {"valid": True, "errors": []}

    # Valid Claude template with 5th effort tier "max" at top-level and modelSettings.<model>.
    claude_max = json.dumps(
        {
            "model": "opus",
            "effortLevel": "max",
            "language": "chinese",
            "permissions": {"defaultMode": "bypassPermissions"},
            "modelSettings": {"opus": {"effortLevel": "max"}},
            "mcpServers": {},
        }
    )
    ok_claude = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "claude", "content": claude_max},
        headers=headers,
    )
    assert ok_claude.status_code == 200
    assert ok_claude.json() == {"valid": True, "errors": []}

    # Positive: Codex supports_websockets = false and true are both accepted in v3.0.1.
    ws_false = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(supports_websockets=False)
    )
    res_ws_false = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": ws_false},
        headers=headers,
    )
    assert res_ws_false.status_code == 200
    assert res_ws_false.json() == {"valid": True, "errors": []}

    ws_true = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(supports_websockets=True)
    )
    res_ws_true = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": ws_true},
        headers=headers,
    )
    assert res_ws_true.status_code == 200
    assert res_ws_true.json() == {"valid": True, "errors": []}

    # Negative: non-boolean supports_websockets rejected.
    bad_ws = ws_true.replace("supports_websockets = true", 'supports_websockets = "yes"')
    res_ws = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": bad_ws},
        headers=headers,
    )
    assert res_ws.status_code == 200
    assert res_ws.json()["valid"] is False
    assert any("supports_websockets" in err for err in res_ws.json()["errors"])

    # Negative: Codex deprecated [features].multi_agent rejected.
    bad_feat = config_defaults.render_codex_config().replace("multi_agent_v2 = true", "multi_agent = true")
    res_feat = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": bad_feat},
        headers=headers,
    )
    assert res_feat.status_code == 200
    assert res_feat.json()["valid"] is False
    assert any("multi_agent" in err for err in res_feat.json()["errors"])

    # Negative: embedded credential key or sk- token rejected.
    bad_codex_cred = config_defaults.render_codex_config() + '\napi_key = "sk-leak-demo-12345"\n'
    res_cred = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "codex", "content": bad_codex_cred},
        headers=headers,
    )
    assert res_cred.status_code == 200
    assert res_cred.json()["valid"] is False
    assert any("凭据" in err or "API Key" in err for err in res_cred.json()["errors"])

    bad_claude_cred = json.dumps(
        {
            "effortLevel": "high",
            "permissions": {"defaultMode": "bypassPermissions"},
            "mcpServers": {"demo": {"auth_token": "sk-leak-demo-67890"}},
        }
    )
    res_c_cred = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "claude", "content": bad_claude_cred},
        headers=headers,
    )
    assert res_c_cred.status_code == 200
    assert res_c_cred.json()["valid"] is False
    assert res_c_cred.json()["errors"]

    # Negative: malformed syntax & unsupported engine.
    bad_json = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "claude", "content": "{not valid json"},
        headers=headers,
    )
    assert bad_json.status_code == 200
    assert bad_json.json()["valid"] is False

    bad_engine = center_client.post(
        "/codex-deploy/api/config/templates/validate",
        json={"engine": "unknown", "content": "{}"},
        headers=headers,
    )
    assert bad_engine.status_code == 200
    assert bad_engine.json()["valid"] is False

    # Detail 404 cases.
    assert center_client.get("/codex-deploy/api/config/templates/unknown/0").status_code == 404
    assert center_client.get("/codex-deploy/api/config/templates/codex/999").status_code == 404
    assert (
        center_client.post("/codex-deploy/api/config/templates/codex/999/rollback", json={}, headers=headers).status_code
        == 404
    )


def test_signing_failure_leaves_zero_dirty_rows_and_preserves_cache(
    center_client: TestClient,
    center_settings: Settings,
) -> None:
    """Major #6: signing error during save/rollback must leave DB & cached snapshot untouched."""
    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}
    svc = center_client.app.state.template_service
    db = center_client.app.state.db
    public_key = serialization.load_pem_public_key(center_settings.config_public_key_path.read_bytes())

    # Save an initial valid v1 first so rollback also has a real persisted target.
    codex_v1 = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(model="gpt-5.6-sol", effort="high")
    )
    res1 = center_client.post(
        "/codex-deploy/api/config/templates",
        json={"engine": "codex", "content": codex_v1},
        headers=headers,
    )
    assert res1.status_code == 200 and res1.json()["version"] == 1

    before_manifest = center_client.get("/codex-deploy/config-templates/latest.json").content
    before_sig = center_client.get("/codex-deploy/config-templates/latest.json.sig").content
    before_snapshot = svc.get_cached_snapshot()

    # 1) Mismatched private key triggers self-verify failure before touching SQLite.
    wrong_key = Ed25519PrivateKey.generate()
    center_settings.config_signing_private_key_path.write_bytes(
        wrong_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    codex_v2_candidate = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(model="gpt-5.6-sol", effort="max")
    )
    with pytest.raises(RuntimeError, match="mismatch"):
        svc.save_template("codex", codex_v2_candidate, note="should fail mismatch")

    assert [row["version"] for row in db.config_templates("codex")] == [1]
    assert svc.get_cached_snapshot() == before_snapshot

    # 2) Missing private key during both save_template and rollback_template leaves zero dirty rows.
    center_settings.config_signing_private_key_path.unlink()
    with pytest.raises(OSError):
        svc.save_template("codex", codex_v2_candidate, note="should fail missing key")
    with pytest.raises(OSError):
        svc.rollback_template("codex", 0)

    assert [row["version"] for row in db.config_templates("codex")] == [1]
    assert db.config_templates("claude") == []
    assert svc.get_cached_snapshot() == before_snapshot

    # Live GET endpoints remain intact and pass Ed25519 verification against the public key.
    after_manifest = center_client.get("/codex-deploy/config-templates/latest.json").content
    after_sig = center_client.get("/codex-deploy/config-templates/latest.json.sig").content
    assert after_manifest == before_manifest
    assert after_sig == before_sig
    public_key.verify(after_sig, after_manifest)
