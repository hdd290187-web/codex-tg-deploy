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


@pytest.mark.parametrize("header", ["Authorization", "PROXY-authorization", "X-Api-Key", " authorization "])
def test_credential_headers_are_rejected_without_blocking_actor_flag(header: str) -> None:
    template = config_defaults.render_codex_config() + "\n[model_providers.codex_tg.http_headers]\n"
    template += 'x-openai-actor-authorization = "true"\n'
    assert template_service_mod.validate_template_content("codex", template) == []
    errors = template_service_mod.validate_template_content("codex", template + f'"{header}" = "opaque"\n')
    assert any("credentials" in error for error in errors)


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
    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as first:
        first_manifest = first.get("/codex-deploy/config-templates/latest.json").content
        first_sig = first.get("/codex-deploy/config-templates/latest.json.sig").content

    # Delete private key before restarting app.
    center_settings.config_signing_private_key_path.unlink()

    def forbid_private_key(_path: object) -> object:
        raise AssertionError("startup hydration should reuse verified SQLite snapshot")

    monkeypatch.setattr(template_service_mod, "load_ed25519_private_key", forbid_private_key)

    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as second:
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
        config_defaults.CodexTemplateOptions(model="gpt-6.2-sol", effort="max")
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
            "permissions": {"defaultMode": "dontAsk"},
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
    assert res_cred.json()["issues"][0] == {"code": "config.invalidSecret", "params": {}}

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
        config_defaults.CodexTemplateOptions(model="gpt-6.2-sol", effort="high")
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
        config_defaults.CodexTemplateOptions(model="gpt-6.2-sol", effort="max")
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


def test_config_defaults_official_default_legacy_detail_and_home_ssr_prefill(
    center_client: TestClient,
    center_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /api/config/defaults (zero private-key access), official defaults, legacy detail, and SSR."""
    # Unauthenticated requests are rejected with 401.
    assert center_client.get("/codex-deploy/api/config/defaults").status_code == 401
    assert center_client.get("/codex-deploy/api/config/templates/default/codex").status_code == 401

    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    # Verify GET /api/config/defaults never touches private key.
    saved_key_bytes = center_settings.config_signing_private_key_path.read_bytes()
    center_settings.config_signing_private_key_path.unlink()
    monkeypatch.setattr(
        template_service_mod,
        "load_ed25519_private_key",
        lambda _path: (_ for _ in ()).throw(AssertionError("defaults endpoint must not touch private key")),
    )

    defaults_resp = center_client.get("/codex-deploy/api/config/defaults")
    assert defaults_resp.status_code == 200
    defaults_data = defaults_resp.json()
    assert defaults_data["manifest_version"] == "0"
    assert defaults_data["codex"]["model"] == "default"
    assert defaults_data["codex"]["reasoning_effort"] == "medium"
    assert defaults_data["codex"]["plan_reasoning_effort"] == "medium"
    assert defaults_data["codex"]["verbosity"] == "medium"
    assert defaults_data["codex"]["baseline_version"] == config_defaults.CODEX_BASELINE_VERSION
    assert defaults_data["codex"]["efforts"] == list(config_defaults.CODEX_REASONING_EFFORTS)
    assert "none" in defaults_data["codex"]["efforts"]
    assert "ultra" in defaults_data["codex"]["efforts"]
    assert defaults_data["codex"]["presets"] == list(config_defaults.CODEX_MODEL_PRESETS)
    assert defaults_data["claude"]["model"] == "sonnet"
    assert defaults_data["claude"]["effort"] == "high"
    assert defaults_data["claude"]["baseline_version"] == "2.1.332"
    assert defaults_data["claude"]["efforts"] == list(config_defaults.CLAUDE_EFFORT_LEVELS)
    assert "opus[1m]" in defaults_data["claude"]["presets"]
    assert defaults_data["managed_fields"]["codex"]
    assert defaults_data["managed_fields"]["claude"]

    # /api/config/templates exposes managed_fields and baseline alongside existing fields.
    tpl_list = center_client.get("/codex-deploy/api/config/templates").json()
    assert tpl_list["baseline"] == {"codex": config_defaults.CODEX_BASELINE_VERSION, "claude": "2.1.332"}
    assert tpl_list["managed_fields"] == defaults_data["managed_fields"]

    # Official default endpoints for codex/claude + 404 on unknown engine.
    off_codex = center_client.get("/codex-deploy/api/config/templates/default/codex")
    assert off_codex.status_code == 200
    assert off_codex.json()["content"] == config_defaults.render_codex_config()
    assert off_codex.json()["schema_era"] == "v3.1"
    assert off_codex.json()["baseline_version"] == config_defaults.CODEX_BASELINE_VERSION

    off_claude = center_client.get("/codex-deploy/api/config/templates/default/claude")
    assert off_claude.status_code == 200
    assert off_claude.json()["content"] == config_defaults.render_claude_settings()
    assert off_claude.json()["baseline_version"] == "2.1.332"

    assert center_client.get("/codex-deploy/api/config/templates/default/unknown").status_code == 404

    # Legacy archive detail endpoint (404 when missing or unknown engine, 200 when present).
    assert center_client.get("/codex-deploy/api/config/templates/legacy/unknown/1").status_code == 404
    assert center_client.get("/codex-deploy/api/config/templates/legacy/codex/999").status_code == 404
    with center_client.app.state.db.connect() as conn:
        cursor = conn.execute(
            """INSERT INTO config_template_legacy_archive(
                engine, original_version, content, sha256, created_at, archived_at, reason
            ) VALUES('codex', 1, 'model = "old"\n', ?, 100, 200, 'test_archive')""",
            (hashlib.sha256(b'model = "old"\n').hexdigest(),),
        )
        archive_id = int(cursor.lastrowid or 0)
    legacy_resp = center_client.get(f"/codex-deploy/api/config/templates/legacy/codex/{archive_id}")
    assert legacy_resp.status_code == 200
    assert legacy_resp.json()["id"] == archive_id
    assert legacy_resp.json()["content"] == 'model = "old"\n'

    # Before customizing plan_reasoning_effort (default high == high), #custom-plan is unchecked and #plan-row hidden.
    default_home_html = center_client.get("/codex-deploy/").text
    assert '<input id="custom-plan" type="checkbox">' in default_home_html
    assert '<label id="plan-row" class="hidden">' in default_home_html

    # Restore signing key, save customized templates, and confirm /api/config/defaults + Home SSR update!
    monkeypatch.undo()
    center_settings.config_signing_private_key_path.write_bytes(saved_key_bytes)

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

    updated_defaults = center_client.get("/codex-deploy/api/config/defaults").json()
    assert updated_defaults["manifest_version"] == "2"
    assert updated_defaults["codex"]["model"] == "gpt-6.2-astra"
    assert updated_defaults["codex"]["reasoning_effort"] == "medium"
    assert updated_defaults["codex"]["plan_reasoning_effort"] == "ultra"
    assert updated_defaults["claude"]["model"] == "opus[1m]"
    assert updated_defaults["claude"]["effort"] == "max"

    home_html = center_client.get("/codex-deploy/").text
    assert 'id="model" value="gpt-6.2-astra"' in home_html
    assert '<option value="medium" selected>medium</option>' in home_html
    assert '<option value="ultra" selected>ultra</option>' in home_html
    assert '<input id="custom-plan" type="checkbox" checked>' in home_html
    assert '<label id="plan-row">' in home_html
    assert '<label id="plan-row" class="hidden">' not in home_html
    assert 'id="claude-model" value="opus[1m]"' in home_html
    assert '<option value="max" selected>max</option>' in home_html
