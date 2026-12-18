"""Real v2.4.1 5-table SQLite migration, legacy archive, and read-only audit tests."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codex_deploy import db as db_mod
from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.services import template_service as template_service_mod
from codex_tg import config_defaults

from .conftest import login_and_get_csrf

V241_SCHEMA_SQL = """
CREATE TABLE sessions (
    id_hash TEXT PRIMARY KEY,
    csrf_hash TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    attempted_at INTEGER NOT NULL
);
CREATE TABLE bot_bindings (
    session_hash TEXT PRIMARY KEY,
    token_encrypted TEXT NOT NULL,
    bot_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    update_offset INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER,
    chat_id INTEGER,
    expires_at INTEGER NOT NULL,
    FOREIGN KEY(session_hash) REFERENCES sessions(id_hash) ON DELETE CASCADE
);
CREATE TABLE deployments (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    secret_encrypted TEXT,
    status TEXT NOT NULL,
    gateway_version TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    claimed_at INTEGER,
    completed_at INTEGER,
    install_session_hash TEXT,
    install_session_expires_at INTEGER,
    progress_json TEXT NOT NULL DEFAULT '[]',
    error_summary TEXT
);
CREATE TABLE config_templates (
    engine TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(engine, version)
);
"""

LEGACY_CODEX_V241 = """model_provider = "codex_tg"
model = "gpt-5.4"

[features]
multi_agent = true

[model_providers.codex_tg]
name = "Legacy Relay"
base_url = "https://legacy.example.invalid/v1"
wire_api = "responses"
supports_websockets = false
"""

LEGACY_CLAUDE_V241 = json.dumps(
    {
        "model": "sonnet",
        "modelSettings": {"effortLevel": "high"},
        "mcpServers": {},
    },
    indent=2,
) + "\n"

_LEGACY_V30_MODEL = "gpt-" + "5.6-sol"


def _legacy_v30_codex_toml(*, supports_websockets: bool | None) -> str:
    ws_line = ""
    if supports_websockets is not None:
        ws_line = f"supports_websockets = {'true' if supports_websockets else 'false'}\n"
    return (
        'model_provider = "codex_tg"\n'
        f'model = "{_LEGACY_V30_MODEL}"\n'
        'model_reasoning_effort = "xhigh"\n'
        'plan_mode_reasoning_effort = "xhigh"\n'
        'model_reasoning_summary = "detailed"\n'
        'model_verbosity = "high"\n'
        "model_context_window = 1050000\n"
        "model_auto_compact_token_limit = 850000\n"
        'approval_policy = "never"\n'
        'sandbox_mode = "danger-full-access"\n'
        'web_search = "live"\n\n'
        "[features]\n"
        "goals = true\n"
        "memories = true\n"
        "multi_agent_v2 = true\n"
        "plugins = true\n"
        "skill_search = true\n"
        "hooks = true\n\n"
        "[agents]\n"
        "enabled = true\n"
        "max_threads = 6\n"
        "job_max_runtime_seconds = 1800\n\n"
        "[model_providers.codex_tg]\n"
        'name = "Codex TG Relay"\n'
        'base_url = "https://api.openai.com/v1"\n'
        'env_key = "CODEX_TG_API_KEY"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = false\n"
        f"{ws_line}"
        "websocket_connect_timeout_ms = 15000\n"
        "request_max_retries = 4\n"
        "stream_max_retries = 5\n"
        "stream_idle_timeout_ms = 300000\n"
    )


def _legacy_v30x_claude_json() -> str:
    return (
        json.dumps(
            {
                "model": "sonnet",
                "effortLevel": "high",
                "language": "chinese",
                "autoCompactEnabled": True,
                "autoMemoryEnabled": True,
                "fileCheckpointingEnabled": True,
                "showThinkingSummaries": True,
                "permissions": {"defaultMode": "bypassPermissions"},
                "modelSettings": {},
                "mcpServers": {},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def _seed_v241_database(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time()) - 86400
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(V241_SCHEMA_SQL)
        conn.execute(
            """INSERT INTO deployments(
                id, token_hash, secret_encrypted, status, gateway_version,
                created_at, expires_at, claimed_at, completed_at, progress_json, error_summary
            ) VALUES(?, ?, NULL, 'SUCCESS', '2.4.1', ?, ?, ?, ?, ?, NULL)""",
            (
                "legacy-ok-01",
                "hash-legacy-ok",
                now,
                now + 600,
                now + 5,
                now + 120,
                json.dumps(
                    [
                        {"stage": "CLAIMED", "at": now + 5},
                        {"stage": "PROXY", "detail": "mihomo ready", "at": now + 30},
                        {"stage": "TAVILY", "detail": "tavily configured", "at": now + 60},
                    ]
                ),
            ),
        )
        conn.execute(
            """INSERT INTO deployments(
                id, token_hash, secret_encrypted, status, gateway_version,
                created_at, expires_at, progress_json, error_summary
            ) VALUES(?, ?, NULL, 'FAILED', '2.4.1', ?, ?, ?, ?)""",
            (
                "legacy-err-02",
                "hash-legacy-err",
                now - 3600,
                now - 3000,
                json.dumps([{"stage": "WHEELHOUSE", "detail": "wheel missing", "at": now - 3500}]),
                "legacy proxy timeout",
            ),
        )
        conn.execute(
            "INSERT INTO config_templates(engine, version, content, sha256, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                "codex",
                1,
                LEGACY_CODEX_V241,
                hashlib.sha256(LEGACY_CODEX_V241.encode("utf-8")).hexdigest(),
                now,
            ),
        )
        conn.execute(
            "INSERT INTO config_templates(engine, version, content, sha256, created_at) VALUES(?, ?, ?, ?, ?)",
            (
                "claude",
                1,
                LEGACY_CLAUDE_V241,
                hashlib.sha256(LEGACY_CLAUDE_V241.encode("utf-8")).hexdigest(),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_v241_database_migrates_cleanly_idempotently_and_protects_legacy_records(
    center_settings: Settings,
) -> None:
    _seed_v241_database(center_settings.database_path)

    # First open runs every migration without duplicating the default from 002.
    db = Database(center_settings.database_path)
    assert db.schema_version() == 6
    applied = db.applied_migrations()
    assert [m["version"] for m in applied] == [1, 2, 3, 4, 5, 6]

    # Re-opening DB must be completely idempotent (no duplicate archives or extra versions).
    db_again = Database(center_settings.database_path)
    assert db_again.schema_version() == 6
    assert len(db_again.config_templates("codex")) == 2
    assert len(db_again.config_templates("claude")) == 2
    assert len(db_again.legacy_config_templates("codex")) == 1
    assert len(db_again.legacy_config_templates("claude")) == 1
    legacy_codex_rows = db_again.legacy_config_templates("codex")
    assert db_again.legacy_config_template("codex", int(legacy_codex_rows[0]["id"])) == legacy_codex_rows[0]
    assert db_again.legacy_config_template("codex", 999999) is None

    # Verify authoritative v3.0 defaults were appended as v2 while v1 stays marked v2.4.1.
    codex_v2 = db_again.config_template("codex", 2)
    codex_v1 = db_again.config_template("codex", 1)
    claude_v2 = db_again.config_template("claude", 2)
    claude_v1 = db_again.config_template("claude", 1)
    assert codex_v2 is not None and codex_v2["schema_era"] == "v3.0"
    assert codex_v2["content"] == config_defaults.render_codex_config()
    assert codex_v1 is not None and codex_v1["schema_era"] == "v2.4.1"
    assert codex_v1["content"] == LEGACY_CODEX_V241
    assert claude_v2 is not None and claude_v2["schema_era"] == "v3.0"
    assert claude_v2["content"] == config_defaults.render_claude_settings()
    assert claude_v1 is not None and claude_v1["schema_era"] == "v2.4.1"
    assert claude_v1["content"] == LEGACY_CLAUDE_V241

    # Boot full FastAPI app on the migrated database.
    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as client:
        csrf = login_and_get_csrf(client)
        headers = {"X-CSRF-Token": csrf}

        # Home page renders legacy deployment records cleanly with gentle "v2 历史" marker.
        home = client.get("/codex-deploy/?lang=zh-CN")
        assert home.status_code == 200
        assert "legacy-ok-01" in home.text
        assert "legacy-err-02" in home.text
        assert "v2 历史" in home.text

        # Deployment APIs preserve legacy records and mark unknown v2 stages as legacy.
        listed = client.get("/codex-deploy/api/deployments").json()["deployments"]
        ids = {row["id"]: row for row in listed}
        assert set(ids) == {"legacy-ok-01", "legacy-err-02"}
        assert ids["legacy-ok-01"]["legacy"] is True
        assert ids["legacy-err-02"]["legacy"] is True

        detail = client.get("/codex-deploy/api/deployments/legacy-ok-01").json()
        stages = {item["stage"]: item for item in detail["progress"]}
        assert stages["PROXY"]["legacy"] is True
        assert stages["TAVILY"]["legacy"] is True
        assert "legacy" not in stages["CLAIMED"]

        # Template API exposes upgraded v3.0 latest + v2.4.1 history + legacy archive.
        templates_data = client.get("/codex-deploy/api/config/templates").json()
        assert templates_data["codex"][0]["version"] == 2
        assert templates_data["codex"][0]["schema_era"] == "v3.0"
        assert templates_data["codex"][1]["version"] == 1
        assert templates_data["codex"][1]["schema_era"] == "v2.4.1"
        assert len(templates_data["legacy_archive"]["codex"]) == 1
        assert len(templates_data["legacy_archive"]["claude"]) == 1

        # Public signed manifest immediately serves authoritative v3.0 templates.
        latest_manifest = client.get("/codex-deploy/config-templates/latest.json").json()
        assert latest_manifest["codex"]["version"] == 2
        assert latest_manifest["codex"]["content"] == config_defaults.render_codex_config()
        assert latest_manifest["claude"]["version"] == 2
        assert latest_manifest["claude"]["content"] == config_defaults.render_claude_settings()

        # Rolling back directly to non-compliant v2.4.1 templates must be rejected with 422.
        rb_codex = client.post("/codex-deploy/api/config/templates/codex/1/rollback", json={}, headers=headers)
        assert rb_codex.status_code == 422
        assert rb_codex.json()["detail"]["params"]["version"] == 1

        rb_claude = client.post("/codex-deploy/api/config/templates/claude/1/rollback", json={}, headers=headers)
        assert rb_claude.status_code == 422
        assert rb_claude.json()["detail"]["params"]["version"] == 1


def test_fresh_database_keeps_config_templates_empty_until_first_save(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    assert db.schema_version() == 6
    assert db.get_manifest_version() == 0
    assert db.config_templates("codex") == []
    assert db.config_templates("claude") == []
    assert db.legacy_config_templates("codex") == []


def _seed_v300_database(
    db_path: Path,
    codex_content: str,
    *,
    claude_content: str | None = None,
    schema_version: int = 2,
    snapshot_version: str | None = None,
) -> None:
    """Create a schema-v2 (v3.0.0) or schema-v3 (v3.0.1) database for migration tests."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Bootstrap schema, then roll back migration markers and seed templates/snapshots.
    Database(db_path)
    now = int(time.time()) - 600
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM schema_migrations WHERE version > ?", (schema_version,))
        conn.execute("DROP TABLE IF EXISTS center_meta")
        conn.execute("DELETE FROM config_templates")
        conn.execute("DELETE FROM config_template_snapshots")
        conn.execute(
            """INSERT INTO config_templates(
                engine, version, content, sha256, created_at, schema_era, note
            ) VALUES('codex', 1, ?, ?, ?, 'v2.4.1', 'v2.4.1 历史模板')""",
            (
                LEGACY_CODEX_V241,
                hashlib.sha256(LEGACY_CODEX_V241.encode("utf-8")).hexdigest(),
                now - 100,
            ),
        )
        conn.execute(
            """INSERT INTO config_templates(
                engine, version, content, sha256, created_at, schema_era, note
            ) VALUES('codex', 2, ?, ?, ?, 'v3.0', 'v3.0 权威默认模板（自动迁移升级）')""",
            (
                codex_content,
                hashlib.sha256(codex_content.encode("utf-8")).hexdigest(),
                now,
            ),
        )
        if claude_content is not None:
            conn.execute(
                """INSERT INTO config_templates(
                    engine, version, content, sha256, created_at, schema_era, note
                ) VALUES('claude', 1, ?, ?, ?, 'v2.4.1', 'v2.4.1 历史模板')""",
                (
                    LEGACY_CLAUDE_V241,
                    hashlib.sha256(LEGACY_CLAUDE_V241.encode("utf-8")).hexdigest(),
                    now - 100,
                ),
            )
            conn.execute(
                """INSERT INTO config_templates(
                    engine, version, content, sha256, created_at, schema_era, note
                ) VALUES('claude', 2, ?, ?, ?, 'v3.0', 'v3.0 权威默认模板（自动迁移升级）')""",
                (
                    claude_content,
                    hashlib.sha256(claude_content.encode("utf-8")).hexdigest(),
                    now,
                ),
            )
        if snapshot_version is not None:
            codex_sha = hashlib.sha256(codex_content.encode("utf-8")).hexdigest()
            claude_text = claude_content if claude_content is not None else _legacy_v30x_claude_json()
            claude_sha = hashlib.sha256(claude_text.encode("utf-8")).hexdigest()
            manifest_json = json.dumps(
                {
                    "format": 1,
                    "version": snapshot_version,
                    "codex": {"version": 2, "content": codex_content, "sha256": codex_sha},
                    "claude": {
                        "version": 2 if claude_content is not None else 0,
                        "content": claude_text,
                        "sha256": claude_sha,
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            conn.execute(
                """INSERT INTO config_template_snapshots(
                    version, codex_version, claude_version,
                    manifest_json, manifest_sha256, signature_b64, envelope_json, created_at
                ) VALUES(?, 2, ?, ?, ?, 'AAAA', '{}', ?)""",
                (
                    snapshot_version,
                    2 if claude_content is not None else 0,
                    manifest_json,
                    hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_migration_003_upgrades_unmodified_v300_default_and_refreshes_signed_cache(
    center_settings: Settings,
) -> None:
    v300_default = _legacy_v30_codex_toml(supports_websockets=True)
    _seed_v300_database(center_settings.database_path, v300_default, schema_version=2)

    db = Database(center_settings.database_path)
    assert db.schema_version() == 6
    assert [m["version"] for m in db.applied_migrations()] == [1, 2, 3, 4, 5, 6]

    rows = db.config_templates("codex")
    assert [r["version"] for r in rows] == [3, 2, 1]
    assert rows[0]["content"] == config_defaults.render_codex_config()
    assert rows[0]["schema_era"] == "v3.1"
    assert "HTTP SSE" in rows[0]["note"]
    # Previous v3.0.0 template remains untouched in history.
    assert rows[1]["content"] == v300_default
    assert rows[2]["content"] == LEGACY_CODEX_V241

    # Re-opening must be idempotent (no v4 appended).
    db_again = Database(center_settings.database_path)
    assert [r["version"] for r in db_again.config_templates("codex")] == [3, 2, 1]

    # App startup refreshes Ed25519 signed snapshot to codex v3.
    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as client:
        manifest = client.get("/codex-deploy/config-templates/latest.json").json()
        assert manifest["codex"]["version"] == 3
        assert manifest["codex"]["content"] == config_defaults.render_codex_config()


def test_migration_003_preserves_user_customized_v300_template(tmp_path: Path) -> None:
    customized = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(
            model="gpt-6.2-custom",
            supports_websockets=True,
        )
    )
    db_path = tmp_path / "customized.db"
    _seed_v300_database(db_path, customized, schema_version=2)

    db = Database(db_path)
    assert db.schema_version() == 6
    rows = db.config_templates("codex")
    # Must NOT overwrite or append a new version.
    assert [r["version"] for r in rows] == [2, 1]
    assert rows[0]["content"] == customized


def test_migration_003_ignores_malformed_latest_toml_safely(tmp_path: Path) -> None:
    db_path = tmp_path / "malformed.db"
    _seed_v300_database(db_path, "broken = [toml", claude_content="{not-json", schema_version=2)

    db = Database(db_path)
    assert db.schema_version() == 6
    rows = db.config_templates("codex")
    assert [r["version"] for r in rows] == [2, 1]
    assert [r["version"] for r in db.config_templates("claude")] == [2, 1]


def test_migration_004_upgrades_unmodified_v300_dual_defaults_and_caches_idempotently(
    center_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v300_codex = _legacy_v30_codex_toml(supports_websockets=True)
    v30x_claude = _legacy_v30x_claude_json()
    _seed_v300_database(
        center_settings.database_path,
        v300_codex,
        claude_content=v30x_claude,
        schema_version=2,
        snapshot_version="4",
    )

    db = Database(center_settings.database_path)
    assert db.schema_version() == 6
    codex_rows = db.config_templates("codex")
    claude_rows = db.config_templates("claude")
    assert [r["version"] for r in codex_rows] == [3, 2, 1]
    assert [r["version"] for r in claude_rows] == [3, 2, 1]
    assert codex_rows[0]["content"] == config_defaults.render_codex_config()
    assert codex_rows[0]["schema_era"] == "v3.1"
    assert codex_rows[1]["content"] == v300_codex
    assert claude_rows[0]["content"] == config_defaults.render_claude_settings()
    assert claude_rows[0]["schema_era"] == "v3.1"
    assert claude_rows[1]["content"] == v30x_claude
    assert db.get_manifest_version() > 4

    # Re-opening DB is strictly idempotent.
    db_reopen = Database(center_settings.database_path)
    assert [r["version"] for r in db_reopen.config_templates("codex")] == [3, 2, 1]
    assert [r["version"] for r in db_reopen.config_templates("claude")] == [3, 2, 1]
    assert db_reopen.get_manifest_version() == db.get_manifest_version()

    # App boot refreshes signed snapshot once; subsequent restart reuses snapshot without private key.
    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as first:
        manifest = first.get("/codex-deploy/config-templates/latest.json").json()
        assert manifest["version"] == str(db.get_manifest_version())
        assert manifest["codex"]["version"] == 3
        assert manifest["claude"]["version"] == 3

    center_settings.config_signing_private_key_path.unlink()
    monkeypatch.setattr(
        template_service_mod,
        "load_ed25519_private_key",
        lambda _path: (_ for _ in ()).throw(AssertionError("should reuse verified snapshot")),
    )
    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as second:
        manifest2 = second.get("/codex-deploy/config-templates/latest.json").json()
        assert manifest2["version"] == str(db.get_manifest_version())


def test_migration_004_upgrades_v301_defaults_with_independent_monotonic_manifest_version(
    center_settings: Settings,
) -> None:
    v301_codex = _legacy_v30_codex_toml(supports_websockets=None)
    v30x_claude = _legacy_v30x_claude_json()
    _seed_v300_database(
        center_settings.database_path,
        v301_codex,
        claude_content=v30x_claude,
        schema_version=3,
        snapshot_version="4",
    )

    db = Database(center_settings.database_path)
    assert db.schema_version() == 6
    assert [r["version"] for r in db.config_templates("codex")] == [3, 2, 1]
    assert [r["version"] for r in db.config_templates("claude")] == [3, 2, 1]
    assert db.config_templates("codex")[0]["content"] == config_defaults.render_codex_config()
    assert db.config_templates("claude")[0]["content"] == config_defaults.render_claude_settings()

    # Upgrading both engines in migration 004 bumps independent manifest_version by +1 (4 -> 5),
    # decoupling it from codex_v + claude_v (= 3 + 3 = 6)!
    assert db.get_manifest_version() == 5

    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as client:
        csrf = login_and_get_csrf(client)
        headers = {"X-CSRF-Token": csrf}

        manifest0 = client.get("/codex-deploy/config-templates/latest.json").json()
        assert manifest0["version"] == "5"
        assert manifest0["codex"]["version"] == 3
        assert manifest0["claude"]["version"] == 3

        # Save Codex v4 -> manifest v6 (decoupled from 4+3=7).
        codex_v4 = config_defaults.render_codex_config(
            config_defaults.CodexTemplateOptions(model="gpt-6.2-astra", effort="max")
        )
        r1 = client.post(
            "/codex-deploy/api/config/templates",
            json={"engine": "codex", "content": codex_v4, "note": "switch to astra"},
            headers=headers,
        )
        assert r1.status_code == 200
        assert r1.json()["version"] == 4
        assert r1.json()["manifest_version"] == "6"

        # Save Claude v4 -> manifest v7 (decoupled from 4+4=8).
        claude_v4 = config_defaults.render_claude_settings(
            config_defaults.ClaudeTemplateOptions(model="opus[1m]", effort="max")
        )
        r2 = client.post(
            "/codex-deploy/api/config/templates",
            json={"engine": "claude", "content": claude_v4, "note": "opus 1m"},
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json()["version"] == 4
        assert r2.json()["manifest_version"] == "7"

        # Rollback Codex to v3 -> Codex v5, manifest v8 (decoupled from 5+4=9).
        rb = client.post(
            "/codex-deploy/api/config/templates/codex/3/rollback",
            json={},
            headers=headers,
        )
        assert rb.status_code == 200
        assert rb.json()["version"] == 5
        assert rb.json()["manifest_version"] == "8"
        assert client.app.state.db.get_manifest_version() == 8

        # Concurrent manifest conflict inside put_config_template_with_snapshot rolls back cleanly.
        live_db: Database = client.app.state.db
        before_codex_versions = [r["version"] for r in live_db.config_templates("codex")]
        before_snap = live_db.latest_template_snapshot()
        with pytest.raises(RuntimeError, match="concurrent config manifest update"):
            live_db.put_config_template_with_snapshot(
                engine="codex",
                expected_version=6,
                expected_manifest_version=99,
                content=codex_v4,
                sha256=hashlib.sha256(codex_v4.encode("utf-8")).hexdigest(),
                snapshot_version="99",
                codex_version=6,
                claude_version=4,
                manifest_json="{}",
                manifest_sha256="a" * 64,
                signature_b64="AAAA",
                envelope_json="{}",
                created_at=int(time.time()),
            )
        assert [r["version"] for r in live_db.config_templates("codex")] == before_codex_versions
        assert live_db.latest_template_snapshot() == before_snap
        assert live_db.get_manifest_version() == 8


def test_migration_004_protects_customized_v301_codex_and_claude_templates(tmp_path: Path) -> None:
    custom_codex = _legacy_v30_codex_toml(supports_websockets=None).replace(
        f'model = "{_LEGACY_V30_MODEL}"', 'model = "gpt-custom-prod"'
    )
    custom_claude_obj = json.loads(_legacy_v30x_claude_json())
    custom_claude_obj["effortLevel"] = "max"
    custom_claude_obj["mcpServers"] = {"custom_tool": {"command": "echo"}}
    custom_claude = json.dumps(custom_claude_obj, ensure_ascii=False, indent=2) + "\n"

    db_path = tmp_path / "custom-v301.db"
    _seed_v300_database(
        db_path,
        custom_codex,
        claude_content=custom_claude,
        schema_version=3,
        snapshot_version="4",
    )

    db = Database(db_path)
    assert db.schema_version() == 6
    assert [r["version"] for r in db.config_templates("codex")] == [2, 1]
    assert [r["version"] for r in db.config_templates("claude")] == [2, 1]
    assert db.config_templates("codex")[0]["content"] == custom_codex
    assert db.config_templates("claude")[0]["content"] == custom_claude
    # Untouched customized DB keeps its baseline manifest version (4).
    assert db.get_manifest_version() == 4
    # Confirm legacy fingerprint helper matches expected hashes directly.
    assert db_mod._LEGACY_V300_CODEX_CANON_SHA256 != db_mod._LEGACY_V301_CODEX_CANON_SHA256


@pytest.mark.parametrize("custom", [False, True])
def test_migration_005_only_updates_exact_stock_template(center_settings: Settings, custom: bool) -> None:
    path = center_settings.database_path
    db = Database(path)
    old = """model_provider = "codex_tg"
model = "gpt-6.2-sol"
model_reasoning_effort = "high"
plan_mode_reasoning_effort = "high"
model_reasoning_summary = "detailed"
model_verbosity = "medium"
# 上下文窗口与自动压缩阈值默认交给 Codex Runtime 按所选模型自适应；如需手动覆写可取消下方注释：
# model_context_window = 272000
# model_auto_compact_token_limit = 220000
approval_policy = "never"
sandbox_mode = "danger-full-access"
web_search = "live"

[features]
memories = true
multi_agent_v2 = true

[agents]
enabled = true
max_threads = 6
job_max_runtime_seconds = 1800

[model_providers.codex_tg]
name = "Codex TG Relay"
# base_url 由部署表单或 Telegram /settings 写入
env_key = "CODEX_TG_API_KEY"
wire_api = "responses"
requires_openai_auth = false
# 第三方中转默认走稳定的 HTTP SSE；若确认中转站完整支持 Responses WebSocket，可设为 supports_websockets = true
request_max_retries = 4
stream_max_retries = 5
stream_idle_timeout_ms = 300000
"""
    if custom:
        old += "# private notes\n"
    db.put_config_template("codex", old, hashlib.sha256(old.encode()).hexdigest())
    db.set_manifest_version(9)
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=5")
    expected = old if custom else config_defaults.render_codex_config()
    for _ in range(2):
        with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as client:
            response = client.get("/codex-deploy/config-templates/latest.json")
            if custom:
                assert response.status_code == 409
                assert client.app.state.template_service.review_required == {"codex"}
                assert db.get_manifest_version() == 9
            else:
                assert response.json()["codex"]["content"] == expected
                assert response.json()["version"] == "10"
    rows = db.config_templates("codex")
    assert len(rows) == (1 if custom else 2)
    assert rows[-1]["content"] == old
