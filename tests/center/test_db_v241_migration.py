"""Real v2.4.1 5-table SQLite migration, legacy archive, and read-only audit tests."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.db import Database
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

    # First open executes migrations 001, 002, and 003 (003 does not duplicate v3.0.1 default from 002).
    db = Database(center_settings.database_path)
    assert db.schema_version() == 3
    applied = db.applied_migrations()
    assert [m["version"] for m in applied] == [1, 2, 3]

    # Re-opening DB must be completely idempotent (no duplicate archives or extra versions).
    db_again = Database(center_settings.database_path)
    assert db_again.schema_version() == 3
    assert len(db_again.config_templates("codex")) == 2
    assert len(db_again.config_templates("claude")) == 2
    assert len(db_again.legacy_config_templates("codex")) == 1
    assert len(db_again.legacy_config_templates("claude")) == 1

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
    with TestClient(create_app(center_settings), base_url="http://testserver") as client:
        csrf = login_and_get_csrf(client)
        headers = {"X-CSRF-Token": csrf}

        # Home page renders legacy deployment records cleanly with gentle "v2 历史" marker.
        home = client.get("/codex-deploy/")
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
        assert "v1" in rb_codex.json()["detail"]

        rb_claude = client.post("/codex-deploy/api/config/templates/claude/1/rollback", json={}, headers=headers)
        assert rb_claude.status_code == 422
        assert "v1" in rb_claude.json()["detail"]


def test_fresh_database_keeps_config_templates_empty_until_first_save(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    assert db.schema_version() == 3
    assert db.config_templates("codex") == []
    assert db.config_templates("claude") == []
    assert db.legacy_config_templates("codex") == []


def _seed_v300_database(db_path: Path, codex_content: str) -> None:
    """Create a schema-v2 (v3.0.0) database with one codex template at version 2."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Bootstrap full v3 core schema, then roll back migration 3 marker and seed codex rows.
    Database(db_path)
    now = int(time.time()) - 600
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM schema_migrations WHERE version >= 3")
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
        conn.commit()
    finally:
        conn.close()


def test_migration_003_upgrades_unmodified_v300_default_and_refreshes_signed_cache(
    center_settings: Settings,
) -> None:
    v300_default = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(supports_websockets=True)
    )
    _seed_v300_database(center_settings.database_path, v300_default)

    db = Database(center_settings.database_path)
    assert db.schema_version() == 3
    assert [m["version"] for m in db.applied_migrations()] == [1, 2, 3]

    rows = db.config_templates("codex")
    assert [r["version"] for r in rows] == [3, 2, 1]
    assert rows[0]["content"] == config_defaults.render_codex_config()
    assert rows[0]["schema_era"] == "v3.0"
    assert "HTTP SSE" in rows[0]["note"]
    # Previous v3.0.0 template remains untouched in history.
    assert rows[1]["content"] == v300_default
    assert rows[2]["content"] == LEGACY_CODEX_V241

    # Re-opening must be idempotent (no v4 appended).
    db_again = Database(center_settings.database_path)
    assert [r["version"] for r in db_again.config_templates("codex")] == [3, 2, 1]

    # App startup refreshes Ed25519 signed snapshot to codex v3.
    with TestClient(create_app(center_settings), base_url="http://testserver") as client:
        manifest = client.get("/codex-deploy/config-templates/latest.json").json()
        assert manifest["codex"]["version"] == 3
        assert manifest["codex"]["content"] == config_defaults.render_codex_config()


def test_migration_003_preserves_user_customized_v300_template(tmp_path: Path) -> None:
    customized = config_defaults.render_codex_config(
        config_defaults.CodexTemplateOptions(
            model="gpt-5.6-custom",
            supports_websockets=True,
        )
    )
    db_path = tmp_path / "customized.db"
    _seed_v300_database(db_path, customized)

    db = Database(db_path)
    assert db.schema_version() == 3
    rows = db.config_templates("codex")
    # Must NOT overwrite or append a new version.
    assert [r["version"] for r in rows] == [2, 1]
    assert rows[0]["content"] == customized


def test_migration_003_ignores_malformed_latest_toml_safely(tmp_path: Path) -> None:
    db_path = tmp_path / "malformed.db"
    _seed_v300_database(db_path, "broken = [toml")

    db = Database(db_path)
    assert db.schema_version() == 3
    rows = db.config_templates("codex")
    assert [r["version"] for r in rows] == [2, 1]
