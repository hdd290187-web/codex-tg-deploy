"""SQLite (WAL) persistence layer with explicit versioned schema migrations."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Final

from .security import redact

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib

# Canonical JSON SHA-256 fingerprints of unmodified legacy v3.0.x default templates.
_LEGACY_V300_CODEX_CANON_SHA256: Final[str] = (
    "bb117c9a105d9b16761e91b4c68515c5dbb62cda3d2230f6957b2ee7e46bca9e"
)
_LEGACY_V301_CODEX_CANON_SHA256: Final[str] = (
    "dceb2296343937c576d38c99971c2b4535b2892faf859b5a4028088350d5b1dc"
)
_LEGACY_V30X_CLAUDE_CANON_SHA256: Final[str] = (
    "7d3ea64cc32f8e965b329bc8b1ab2bb0aae762434ec33df63850fee5b248a1e2"
)
_LEGACY_CODEX_DEFAULT_HASHES: Final[frozenset[str]] = frozenset(
    {_LEGACY_V300_CODEX_CANON_SHA256, _LEGACY_V301_CODEX_CANON_SHA256}
)
_MANIFEST_VERSION_META_KEY: Final[str] = "config_manifest_version"
# Exact v3.1.3 rendered text, including comments; preserve edited templates.
_V313_CODEX_TEXT_SHA256: Final[str] = "1ee07ae7b35327304bc5cf2e07e9dc12233fa13bf6ec22e16b1743b06f07ff36"

# Exact LF-normalized release templates. Even a comment is an administrator edit.
_V320_DEFAULTS: Final[dict[str, str]] = {
    "codex": "c20251db60cd4c21552f1b0aa73e43b74d3f6c80785546874e961fb708fe5afb",
    "claude": "b0fb6fc34d08288621e96be59e193f99ba7c3117ad6dde2a4cd4e43a89c57357",
}

CORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id_hash TEXT PRIMARY KEY,
    csrf_hash TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    attempted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time ON login_attempts(ip, attempted_at);
CREATE TABLE IF NOT EXISTS bot_bindings (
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
CREATE TABLE IF NOT EXISTS deployments (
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
CREATE INDEX IF NOT EXISTS idx_deployments_created ON deployments(created_at DESC);
CREATE TABLE IF NOT EXISTS config_templates (
    engine TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    schema_era TEXT NOT NULL DEFAULT 'v3.0',
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(engine, version)
);
CREATE TABLE IF NOT EXISTS config_template_legacy_archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    engine TEXT NOT NULL,
    original_version INTEGER NOT NULL,
    content TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    archived_at INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_config_legacy_engine
    ON config_template_legacy_archive(engine, original_version DESC);
CREATE TABLE IF NOT EXISTS config_template_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL,
    codex_version INTEGER NOT NULL,
    claude_version INTEGER NOT NULL,
    manifest_json TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    signature_b64 TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS component_releases (
    id TEXT PRIMARY KEY,
    codex_version TEXT NOT NULL,
    codex_cli_version TEXT NOT NULL,
    claude_version TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    signature_b64 TEXT NOT NULL,
    archive_path TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    verification_summary TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    activated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_component_releases_created
    ON component_releases(created_at DESC);
CREATE TABLE IF NOT EXISTS component_sync_jobs (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    target_release_id TEXT,
    requested_by TEXT NOT NULL,
    status TEXT NOT NULL,
    candidate_codex_version TEXT,
    candidate_claude_version TEXT,
    published_release_id TEXT,
    error_summary TEXT,
    log_summary TEXT NOT NULL DEFAULT '',
    checks_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_component_sync_jobs_created
    ON component_sync_jobs(created_at DESC);
CREATE TABLE IF NOT EXISTS center_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


def _canonical_doc_sha256(parsed: object) -> str:
    """Compute a stable SHA-256 fingerprint for a parsed TOML/JSON document."""
    canonical = json.dumps(
        parsed,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _import_config_defaults() -> Any:
    try:
        from codex_tg import config_defaults
    except ModuleNotFoundError:
        gateway_dir = str(Path(__file__).resolve().parents[2] / "gateway")
        if gateway_dir not in sys.path:
            sys.path.insert(0, gateway_dir)
        from codex_tg import config_defaults
    return config_defaults


def _safe_json_list(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _safe_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: redact(value) if isinstance(value, str) else value for key, value in item.items()
         if key in {"name", "passed", "detail", "duration_ms"}}
        for item in checks
    ]


def _decode_job_row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    for key in ("error_summary", "log_summary"):
        if item.get(key):
            item[key] = redact(str(item[key]))
    item["checks"] = _safe_checks(_safe_json_list(item.get("checks_json")))
    item["checks_json"] = json.dumps(item["checks"], ensure_ascii=False, separators=(",", ":"))
    return item


def _as_row(value: object) -> sqlite3.Row | None:
    return value if isinstance(value, sqlite3.Row) else None


class Database:
    """Thread-safe SQLite database wrapper with WAL mode and explicit migrations."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._run_migrations()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _run_migrations(self) -> None:
        with self._lock:
            conn = self.connect()
            try:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at INTEGER NOT NULL
                    )"""
                )
                migrations: tuple[tuple[int, str, Any], ...] = (
                    (1, "001_v3_core_schema", self._migration_001_core_schema),
                    (2, "002_upgrade_legacy_config_templates_to_v3", self._migration_002_upgrade_legacy_templates),
                    (3, "003_v301_codex_websocket_default", self._migration_003_v301_codex_websocket_default),
                    (
                        4,
                        "004_v310_defaults_and_manifest_counter",
                        self._migration_004_v310_defaults_and_manifest_counter,
                    ),
                    (5, "005_codex_astra_defaults", self._migration_005_codex_astra_defaults),
                    (6, "006_binding_confirmation_and_safe_defaults", self._migration_006_safe_defaults),
                )
                applied_rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
                applied = {int(row["version"]) for row in applied_rows}
                for version, name, func in migrations:
                    if version in applied:
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        # Another worker may have migrated while we waited for the writer lock.
                        if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone():
                            conn.rollback()
                            continue
                        func(conn)
                        conn.execute(
                            "INSERT INTO schema_migrations(version, name, applied_at) VALUES(?, ?, ?)",
                            (version, name, int(time.time())),
                        )
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise
            finally:
                conn.close()

    @staticmethod
    def _migration_001_core_schema(conn: sqlite3.Connection) -> None:
        for statement in CORE_SCHEMA_SQL.strip().split(";"):
            sql = statement.strip()
            if sql:
                conn.execute(sql)
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(config_templates)").fetchall()
        }
        if "schema_era" not in columns:
            conn.execute("ALTER TABLE config_templates ADD COLUMN schema_era TEXT NOT NULL DEFAULT 'v3.0'")
        if "note" not in columns:
            conn.execute("ALTER TABLE config_templates ADD COLUMN note TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _migration_002_upgrade_legacy_templates(conn: sqlite3.Connection) -> None:
        """Archive pre-v3.0 templates and append authoritative v3.0 templates.

        Fresh databases with empty ``config_templates`` remain empty so virtual
        v0 defaults apply until an administrator saves v1.
        """
        defaults = _import_config_defaults()
        now = int(time.time())
        for engine in ("codex", "claude"):
            rows = conn.execute(
                "SELECT engine, version, content, sha256, created_at FROM config_templates "
                "WHERE engine=? ORDER BY version ASC",
                (engine,),
            ).fetchall()
            if not rows:
                continue

            default_content = str(defaults.render_default_template(engine))
            default_sha = hashlib.sha256(default_content.encode("utf-8")).hexdigest()
            latest_row = rows[-1]
            latest_content = str(latest_row["content"])
            latest_report = defaults.validate_template_text(engine, latest_content)
            latest_matches_v3_default = bool(latest_report.valid and latest_content == default_content)

            for row in rows:
                conn.execute(
                    """INSERT INTO config_template_legacy_archive(
                        engine, original_version, content, sha256, created_at, archived_at, reason
                    ) VALUES(?, ?, ?, ?, ?, ?, ?)""",
                    (
                        engine,
                        int(row["version"]),
                        str(row["content"]),
                        str(row["sha256"]),
                        int(row["created_at"]),
                        now,
                        "v2.4.1_to_v3.0_auto_migration",
                    ),
                )
                conn.execute(
                    "UPDATE config_templates SET schema_era='v2.4.1', note=? WHERE engine=? AND version=?",
                    ("v2.4.1 历史模板（升级前留存）", engine, int(row["version"])),
                )

            if not latest_matches_v3_default:
                next_version = int(latest_row["version"]) + 1
                conn.execute(
                    """INSERT INTO config_templates(
                        engine, version, content, sha256, created_at, schema_era, note
                    ) VALUES(?, ?, ?, ?, ?, 'v3.0', ?)""",
                    (
                        engine,
                        next_version,
                        default_content,
                        default_sha,
                        now,
                        "v3.0 权威默认模板（自动迁移升级）",
                    ),
                )
            else:
                conn.execute(
                    "UPDATE config_templates SET schema_era='v3.0', note=? WHERE engine=? AND version=?",
                    ("v3.0 权威默认模板（已合规）", engine, int(latest_row["version"])),
                )

    @staticmethod
    def _migration_003_v301_codex_websocket_default(conn: sqlite3.Connection) -> None:
        """Upgrade unmodified v3.0.0 default Codex template via canonical fingerprint.

        Fresh databases remain empty (virtual v0 uses the current default). Customized
        templates and templates already upgraded are left untouched with zero duplicate revisions.
        """
        latest_row = conn.execute(
            "SELECT version, content FROM config_templates WHERE engine='codex' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if latest_row is None:
            return

        raw_content = str(latest_row["content"]).lstrip("\ufeff")
        try:
            parsed: object = tomllib.loads(raw_content)
        except (tomllib.TOMLDecodeError, UnicodeError):
            return

        if _canonical_doc_sha256(parsed) != _LEGACY_V300_CODEX_CANON_SHA256:
            return

        defaults = _import_config_defaults()
        next_version = int(latest_row["version"]) + 1
        upgraded_content = str(defaults.render_codex_config())
        upgraded_sha = hashlib.sha256(upgraded_content.encode("utf-8")).hexdigest()
        conn.execute(
            """INSERT INTO config_templates(
                engine, version, content, sha256, created_at, schema_era, note
            ) VALUES('codex', ?, ?, ?, ?, 'v3.1', ?)""",
            (
                next_version,
                upgraded_content,
                upgraded_sha,
                int(time.time()),
                "Codex 默认模板（HTTP SSE）",
            ),
        )

    @staticmethod
    def _migration_004_v310_defaults_and_manifest_counter(conn: sqlite3.Connection) -> None:
        """Create ``center_meta``, upgrade unmodified v3.0.x defaults, and seed manifest counter."""
        now = int(time.time())
        conn.execute(
            """CREATE TABLE IF NOT EXISTS center_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )"""
        )

        # Snapshot baseline before any template revisions are appended by migration 004.
        snap_rows = conn.execute("SELECT version FROM config_template_snapshots").fetchall()
        snap_max = 0
        for snap_row in snap_rows:
            try:
                parsed_ver = int(str(snap_row["version"]).strip())
            except (TypeError, ValueError):
                continue
            if parsed_ver > snap_max:
                snap_max = parsed_ver

        pre_codex_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM config_templates WHERE engine='codex'"
        ).fetchone()
        pre_claude_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM config_templates WHERE engine='claude'"
        ).fetchone()
        pre_codex_v = int(pre_codex_row["v"]) if pre_codex_row else 0
        pre_claude_v = int(pre_claude_row["v"]) if pre_claude_row else 0
        pre_004_sum = pre_codex_v + pre_claude_v

        defaults = _import_config_defaults()
        upgraded_any = False

        latest_codex = conn.execute(
            "SELECT version, content FROM config_templates WHERE engine='codex' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if latest_codex is not None:
            raw_codex = str(latest_codex["content"]).lstrip("\ufeff")
            try:
                parsed_codex: object = tomllib.loads(raw_codex)
            except (tomllib.TOMLDecodeError, UnicodeError):
                parsed_codex = None
            if parsed_codex is not None and _canonical_doc_sha256(parsed_codex) in _LEGACY_CODEX_DEFAULT_HASHES:
                next_codex_ver = int(latest_codex["version"]) + 1
                codex_v31 = str(defaults.render_codex_config())
                codex_sha = hashlib.sha256(codex_v31.encode("utf-8")).hexdigest()
                conn.execute(
                    """INSERT INTO config_templates(
                        engine, version, content, sha256, created_at, schema_era, note
                    ) VALUES('codex', ?, ?, ?, ?, 'v3.1', ?)""",
                    (
                        next_codex_ver,
                        codex_v31,
                        codex_sha,
                        now,
                        "Codex 默认模板（HTTP SSE）",
                    ),
                )
                upgraded_any = True

        latest_claude = conn.execute(
            "SELECT version, content FROM config_templates WHERE engine='claude' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if latest_claude is not None:
            raw_claude = str(latest_claude["content"]).lstrip("\ufeff")
            try:
                parsed_claude: object = json.loads(raw_claude)
            except (ValueError, UnicodeError):
                parsed_claude = None
            if parsed_claude is not None and _canonical_doc_sha256(parsed_claude) == _LEGACY_V30X_CLAUDE_CANON_SHA256:
                next_claude_ver = int(latest_claude["version"]) + 1
                claude_v31 = str(defaults.render_claude_settings())
                claude_sha = hashlib.sha256(claude_v31.encode("utf-8")).hexdigest()
                conn.execute(
                    """INSERT INTO config_templates(
                        engine, version, content, sha256, created_at, schema_era, note
                    ) VALUES('claude', ?, ?, ?, ?, 'v3.1', ?)""",
                    (
                        next_claude_ver,
                        claude_v31,
                        claude_sha,
                        now,
                        "v3.1.0 权威默认模板（精简空表，默认 sonnet / high）",
                    ),
                )
                upgraded_any = True

        has_any_templates = pre_codex_v > 0 or pre_claude_v > 0
        has_any_snapshots = bool(snap_rows)
        base_ver = max(snap_max, pre_004_sum)
        if not has_any_templates and not has_any_snapshots:
            manifest_version = 0
        elif upgraded_any:
            manifest_version = max(base_ver, 0) + 1
        else:
            manifest_version = base_ver

        conn.execute(
            """INSERT INTO center_meta(key, value, updated_at) VALUES(?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (_MANIFEST_VERSION_META_KEY, str(manifest_version), now),
        )

    @staticmethod
    def _migration_005_codex_astra_defaults(conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT version, content FROM config_templates WHERE engine='codex' ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return  # Virtual v0 is always rendered from the current defaults.
        previous = str(row["content"]).replace("\r\n", "\n")
        if hashlib.sha256(previous.encode()).hexdigest() != _V313_CODEX_TEXT_SHA256:
            return
        content = str(_import_config_defaults().render_codex_config())
        now = int(time.time())
        conn.execute(
            """INSERT INTO config_templates(engine, version, content, sha256, created_at, schema_era, note)
               VALUES('codex', ?, ?, ?, ?, 'v3.1', ?)""",
            (int(row["version"]) + 1, content, hashlib.sha256(content.encode()).hexdigest(), now,
             "Updated stock Codex template"),
        )
        conn.execute(
            "UPDATE center_meta SET value=CAST(value AS INTEGER)+1, updated_at=? WHERE key=?",
            (now, _MANIFEST_VERSION_META_KEY),
        )

    @staticmethod
    def _migration_006_safe_defaults(conn: sqlite3.Connection) -> None:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(bot_bindings)")}
        if "confirmation_hash" not in columns:
            conn.execute("ALTER TABLE bot_bindings ADD COLUMN confirmation_hash TEXT")
        if "confirmation_expires_at" not in columns:
            conn.execute("ALTER TABLE bot_bindings ADD COLUMN confirmation_expires_at INTEGER")

        changed = False
        now = int(time.time())
        for engine, fingerprint in _V320_DEFAULTS.items():
            row = conn.execute(
                "SELECT version,content FROM config_templates WHERE engine=? ORDER BY version DESC LIMIT 1",
                (engine,),
            ).fetchone()
            if row is None:  # Virtual v0 is rendered from the current gateway defaults.
                continue
            previous = str(row["content"]).replace("\r\n", "\n")
            if hashlib.sha256(previous.encode()).hexdigest() != fingerprint:
                continue
            content = str(_import_config_defaults().render_default_template(engine))
            if previous == content:
                continue
            conn.execute(
                """INSERT INTO config_templates(engine, version, content, sha256, created_at, schema_era, note)
                   VALUES(?, ?, ?, ?, ?, 'v3.1', 'Updated stock template for workspace isolation')""",
                (engine, int(row["version"]) + 1, content, hashlib.sha256(content.encode()).hexdigest(), now),
            )
            changed = True
        if changed:
            conn.execute(
                "UPDATE center_meta SET value=CAST(value AS INTEGER)+1,updated_at=? WHERE key=?",
                (now, _MANIFEST_VERSION_META_KEY),
            )

    def schema_version(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row else 0
        finally:
            conn.close()

    def applied_migrations(self) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def cleanup(self, now: int | None = None) -> None:
        now = int(time.time()) if now is None else now
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
                conn.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (now - 86400,))
                conn.execute("DELETE FROM bot_bindings WHERE expires_at <= ?", (now,))
                conn.execute(
                    "UPDATE deployments SET status='EXPIRED', secret_encrypted=NULL "
                    "WHERE status='WAITING' AND expires_at <= ?",
                    (now,),
                )
                conn.execute(
                    """UPDATE deployments SET status='FAILED',completed_at=?,secret_encrypted=NULL,
                       install_session_hash=NULL,install_session_expires_at=NULL,
                       error_summary=COALESCE(error_summary,'installation session expired')
                       WHERE status='CLAIMED' AND install_session_expires_at IS NOT NULL
                         AND install_session_expires_at <= ?""",
                    (now, now),
                )
                conn.execute(
                    "UPDATE deployments SET install_session_hash=NULL, install_session_expires_at=NULL "
                    "WHERE install_session_expires_at IS NOT NULL AND install_session_expires_at <= ?",
                    (now,),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def create_session(self, sid_hash: str, csrf_hash: str, ip: str, expires_at: int) -> None:
        now = int(time.time())
        conn = self.connect()
        try:
            conn.execute(
                "INSERT INTO sessions(id_hash,csrf_hash,ip,created_at,expires_at) VALUES(?,?,?,?,?)",
                (sid_hash, csrf_hash, ip, now, expires_at),
            )
        finally:
            conn.close()

    def session(self, sid_hash: str) -> sqlite3.Row | None:
        conn = self.connect()
        try:
            return _as_row(
                conn.execute(
                    "SELECT * FROM sessions WHERE id_hash=? AND expires_at>?",
                    (sid_hash, int(time.time())),
                ).fetchone()
            )
        finally:
            conn.close()

    def ensure_session_csrf_hash(self, sid_hash: str, csrf_hash: str) -> None:
        """One-time upgrade for pre-v3.0 sessions whose stored csrf_hash differs."""
        with self._lock:
            conn = self.connect()
            try:
                conn.execute(
                    "UPDATE sessions SET csrf_hash=? WHERE id_hash=? AND csrf_hash!=?",
                    (csrf_hash, sid_hash, csrf_hash),
                )
            finally:
                conn.close()

    def delete_session(self, sid_hash: str) -> None:
        conn = self.connect()
        try:
            conn.execute("DELETE FROM sessions WHERE id_hash=?", (sid_hash,))
        finally:
            conn.close()

    def reserve_login_attempt(self, ip: str, *, limit: int, window: int) -> int | None:
        """Rate-limit concurrent password checks across workers before starting Argon2."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            row = conn.execute(
                "SELECT count(*) AS n FROM login_attempts WHERE ip=? AND attempted_at>?", (ip, now - window),
            ).fetchone()
            count = int(row["n"])
            if count >= limit:
                conn.rollback()
                return None
            conn.execute("INSERT INTO login_attempts(ip,attempted_at) VALUES(?,?)", (ip, now))
            conn.commit()
            return count
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def clear_failed_logins(self, ip: str) -> None:
        conn = self.connect()
        try:
            conn.execute("DELETE FROM login_attempts WHERE ip=?", (ip,))
        finally:
            conn.close()

    def put_binding(self, values: dict[str, Any]) -> bool:
        conn = self.connect()
        try:
            result = conn.execute(
                """INSERT INTO bot_bindings(
                    session_hash,token_encrypted,bot_id,username,display_name,update_offset,expires_at,
                    confirmation_hash,confirmation_expires_at
                ) SELECT :session_hash,:token_encrypted,:bot_id,:username,:display_name,:update_offset,:expires_at,
                         :confirmation_hash,:confirmation_expires_at
                  WHERE EXISTS (SELECT 1 FROM sessions WHERE id_hash=:session_hash AND expires_at>:now)
                ON CONFLICT(session_hash) DO UPDATE SET
                    token_encrypted=excluded.token_encrypted, bot_id=excluded.bot_id,
                    username=excluded.username, display_name=excluded.display_name,
                    update_offset=excluded.update_offset, user_id=NULL, chat_id=NULL,
                    confirmation_hash=excluded.confirmation_hash, confirmation_expires_at=excluded.confirmation_expires_at,
                    expires_at=excluded.expires_at""",
                {"confirmation_hash": None, "confirmation_expires_at": None, **values, "now": int(time.time())},
            )
            return result.rowcount == 1
        finally:
            conn.close()

    def binding(self, session_hash: str) -> sqlite3.Row | None:
        conn = self.connect()
        try:
            return _as_row(
                conn.execute(
                    "SELECT * FROM bot_bindings WHERE session_hash=? AND expires_at>?",
                    (session_hash, int(time.time())),
                ).fetchone()
            )
        finally:
            conn.close()

    def consume_webhook_confirmation(self, session_hash: str, bot_id: int, digest: str, encrypted: str) -> bool:
        """Atomically spend approval before the irreversible call, including on network failure."""
        conn = self.connect()
        try:
            now = int(time.time())
            result = conn.execute(
                """UPDATE bot_bindings SET confirmation_hash=NULL
                   WHERE session_hash=? AND bot_id=? AND token_encrypted=? AND confirmation_hash=?
                     AND confirmation_expires_at>? AND expires_at>? AND user_id IS NULL
                     AND EXISTS (SELECT 1 FROM sessions WHERE id_hash=session_hash AND expires_at>?)""",
                (session_hash, bot_id, encrypted, digest, now, now, now),
            )
            return result.rowcount == 1
        finally:
            conn.close()

    def activate_binding(self, session_hash: str, previous: str, encrypted: str, expires_at: int) -> bool:
        conn = self.connect()
        try:
            now = int(time.time())
            result = conn.execute(
                """UPDATE bot_bindings SET token_encrypted=?, confirmation_expires_at=NULL, expires_at=?
                   WHERE session_hash=? AND token_encrypted=? AND confirmation_hash IS NULL
                     AND confirmation_expires_at>? AND expires_at>?
                     AND EXISTS (SELECT 1 FROM sessions WHERE id_hash=session_hash AND expires_at>?)""",
                (encrypted, expires_at, session_hash, previous, now, now, now),
            )
            return result.rowcount == 1
        finally:
            conn.close()

    def update_binding_poll(
        self, session_hash: str, previous: str, offset: int, user_id: int | None, chat_id: int | None,
        encrypted: str,
    ) -> bool:
        """A delayed poll must never bind a replacement bot or overwrite the first owner."""
        conn = self.connect()
        try:
            now = int(time.time())
            result = conn.execute(
                """UPDATE bot_bindings SET update_offset=MAX(update_offset, ?),user_id=?,chat_id=?,token_encrypted=?
                   WHERE session_hash=? AND token_encrypted=? AND user_id IS NULL AND expires_at>?
                     AND confirmation_expires_at IS NULL
                     AND EXISTS (SELECT 1 FROM sessions WHERE id_hash=session_hash AND expires_at>?)""",
                (offset, user_id, chat_id, encrypted, session_hash, previous, now, now),
            )
            return result.rowcount == 1
        finally:
            conn.close()

    def create_deployment(self, values: dict[str, Any], session_hash: str, binding: str) -> bool:
        conn = self.connect()
        try:
            result = conn.execute(
                """INSERT INTO deployments(
                    id,token_hash,secret_encrypted,status,gateway_version,created_at,expires_at,progress_json
                ) SELECT :id,:token_hash,:secret_encrypted,'WAITING',:gateway_version,:created_at,:expires_at,'[]'
                  WHERE EXISTS (SELECT 1 FROM bot_bindings b JOIN sessions s ON s.id_hash=b.session_hash
                      WHERE b.session_hash=:session AND b.token_encrypted=:binding AND b.user_id=b.chat_id
                        AND b.user_id>0 AND b.confirmation_expires_at IS NULL AND b.expires_at>:now AND s.expires_at>:now)""",
                {**values, "session": session_hash, "binding": binding, "now": int(time.time())},
            )
            return result.rowcount == 1
        finally:
            conn.close()

    def deployment(self, deployment_id: str) -> sqlite3.Row | None:
        conn = self.connect()
        try:
            return _as_row(conn.execute("SELECT * FROM deployments WHERE id=?", (deployment_id,)).fetchone())
        finally:
            conn.close()

    def deployment_by_token(self, hashed: str) -> sqlite3.Row | None:
        conn = self.connect()
        try:
            return _as_row(conn.execute("SELECT * FROM deployments WHERE token_hash=?", (hashed,)).fetchone())
        finally:
            conn.close()

    def claim(self, hashed: str, session_hash: str, session_expires: int) -> sqlite3.Row | None:
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = int(time.time())
                row = _as_row(conn.execute("SELECT * FROM deployments WHERE token_hash=?", (hashed,)).fetchone())
                if not row or row["status"] != "WAITING" or not row["secret_encrypted"]:
                    conn.rollback()
                    return None
                if row["expires_at"] <= now:
                    conn.execute("UPDATE deployments SET status='EXPIRED',secret_encrypted=NULL WHERE id=?", (row["id"],))
                    conn.commit()
                    return None
                updated = conn.execute(
                    """UPDATE deployments SET status='CLAIMED',secret_encrypted=NULL,claimed_at=?,install_session_hash=?,
                       install_session_expires_at=?,progress_json=?
                       WHERE id=? AND status='WAITING'""",
                    (
                        now,
                        session_hash,
                        session_expires,
                        json.dumps([{"stage": "CLAIMED", "at": now}], separators=(",", ":")),
                        row["id"],
                    ),
                )
                if updated.rowcount != 1:
                    conn.rollback()
                    return None
                conn.commit()
                return row
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def install_session(self, deployment_id: str, session_hash: str) -> sqlite3.Row | None:
        conn = self.connect()
        try:
            return _as_row(
                conn.execute(
                    """SELECT * FROM deployments WHERE id=? AND install_session_hash=?
                       AND status='CLAIMED' AND install_session_expires_at>?""",
                    (deployment_id, session_hash, int(time.time())),
                ).fetchone()
            )
        finally:
            conn.close()

    def record_install_event(
        self, deployment_id: str, install_hash: str, stage: str, detail: str = "", *, finished: bool = False,
    ) -> bool:
        """Check authorization and append or finalize under the same cross-process writer lock."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            row = conn.execute(
                """SELECT progress_json FROM deployments WHERE id=? AND status='CLAIMED'
                   AND install_session_hash=? AND install_session_expires_at>?""",
                (deployment_id, install_hash, now),
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            progress = _safe_json_list(row["progress_json"])
            progress.append({"stage": stage[:48], "detail": detail[:240], "at": now})
            encoded = json.dumps(progress[-80:], separators=(",", ":"), ensure_ascii=False)
            if finished:
                conn.execute(
                    """UPDATE deployments SET progress_json=?,status=?,completed_at=?,error_summary=?,
                       install_session_hash=NULL,install_session_expires_at=NULL,secret_encrypted=NULL WHERE id=?""",
                    (encoded, stage, now, detail[:500] or None, deployment_id),
                )
            else:
                conn.execute("UPDATE deployments SET progress_json=? WHERE id=?", (encoded, deployment_id))
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def recent(self, limit: int = 10) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """SELECT id, status, gateway_version, created_at, completed_at, error_summary, progress_json
                   FROM deployments ORDER BY created_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        result: list[dict[str, Any]] = []
        for row in rows:
            progress = _safe_json_list(row["progress_json"])
            last_stage = str(progress[-1].get("stage", "")) if progress else ""
            result.append(
                {
                    "id": str(row["id"]),
                    "status": str(row["status"] or "UNKNOWN"),
                    "gateway_version": str(row["gateway_version"] or "0.0.0"),
                    "created_at": int(row["created_at"] or 0),
                    "completed_at": int(row["completed_at"]) if row["completed_at"] is not None else None,
                    "error_summary": str(row["error_summary"]) if row["error_summary"] else None,
                    "last_stage": last_stage,
                }
            )
        return result

    def config_templates(self, engine: str, limit: int = 20) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """SELECT engine, version, content, sha256, created_at, schema_era, note
                   FROM config_templates WHERE engine=? ORDER BY version DESC LIMIT ?""",
                (engine, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def config_template(self, engine: str, version: int | None = None) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            if version is None:
                row = conn.execute(
                    """SELECT engine, version, content, sha256, created_at, schema_era, note
                       FROM config_templates WHERE engine=? ORDER BY version DESC LIMIT 1""",
                    (engine,),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT engine, version, content, sha256, created_at, schema_era, note
                       FROM config_templates WHERE engine=? AND version=?""",
                    (engine, version),
                ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def legacy_config_templates(self, engine: str) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """SELECT id, engine, original_version, content, sha256, created_at, archived_at, reason
                   FROM config_template_legacy_archive
                   WHERE engine=? ORDER BY original_version DESC, id DESC""",
                (engine,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def legacy_config_template(self, engine: str, archive_id: int) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                """SELECT id, engine, original_version, content, sha256, created_at, archived_at, reason
                   FROM config_template_legacy_archive
                   WHERE engine=? AND id=?""",
                (engine, archive_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_manifest_version(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT value FROM center_meta WHERE key=?",
                (_MANIFEST_VERSION_META_KEY,),
            ).fetchone()
            if row is None:
                return 0
            try:
                return max(0, int(str(row["value"]).strip()))
            except (TypeError, ValueError):
                return 0
        finally:
            conn.close()

    def set_manifest_version(self, version: int) -> None:
        if version < 0:
            raise ValueError("manifest version must be non-negative")
        now = int(time.time())
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT INTO center_meta(key, value, updated_at) VALUES(?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (_MANIFEST_VERSION_META_KEY, str(version), now),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def next_config_template_version(self, engine: str) -> int:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 AS next_v FROM config_templates WHERE engine=?",
                (engine,),
            ).fetchone()
            return int(row["next_v"]) if row else 1
        finally:
            conn.close()

    def put_config_template(
        self,
        engine: str,
        content: str,
        sha256: str,
        *,
        schema_era: str = "v3.1",
        note: str = "",
    ) -> int:
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 AS next_v FROM config_templates WHERE engine=?",
                    (engine,),
                ).fetchone()
                version = int(row["next_v"])
                conn.execute(
                    """INSERT INTO config_templates(
                        engine, version, content, sha256, created_at, schema_era, note
                    ) VALUES(?, ?, ?, ?, ?, ?, ?)""",
                    (engine, version, content, sha256, int(time.time()), schema_era, note),
                )
                conn.commit()
                return version
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def put_config_template_with_snapshot(
        self,
        *,
        engine: str,
        expected_version: int,
        expected_manifest_version: int,
        content: str,
        sha256: str,
        schema_era: str = "v3.1",
        note: str = "",
        snapshot_version: str,
        codex_version: int,
        claude_version: int,
        manifest_json: str,
        manifest_sha256: str,
        signature_b64: str,
        envelope_json: str,
        created_at: int,
    ) -> int:
        """Atomically persist a template revision, signed snapshot, and manifest counter."""
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 AS next_v FROM config_templates WHERE engine=?",
                    (engine,),
                ).fetchone()
                actual_next = int(row["next_v"]) if row else 1
                if actual_next != expected_version:
                    raise RuntimeError(
                        f"concurrent config template update detected for {engine}: "
                        f"expected v{expected_version}, found v{actual_next}"
                    )
                meta_row = conn.execute(
                    "SELECT value FROM center_meta WHERE key=?",
                    (_MANIFEST_VERSION_META_KEY,),
                ).fetchone()
                current_manifest = 0
                if meta_row is not None:
                    try:
                        current_manifest = max(0, int(str(meta_row["value"]).strip()))
                    except (TypeError, ValueError):
                        current_manifest = 0
                if (
                    current_manifest + 1 != expected_manifest_version
                    or snapshot_version != str(expected_manifest_version)
                ):
                    raise RuntimeError(
                        "concurrent config manifest update detected: "
                        f"expected manifest v{expected_manifest_version}, found v{current_manifest + 1}"
                    )
                conn.execute(
                    """INSERT INTO config_templates(
                        engine, version, content, sha256, created_at, schema_era, note
                    ) VALUES(?, ?, ?, ?, ?, ?, ?)""",
                    (engine, expected_version, content, sha256, created_at, schema_era, note),
                )
                conn.execute(
                    """INSERT INTO config_template_snapshots(
                        version, codex_version, claude_version,
                        manifest_json, manifest_sha256, signature_b64, envelope_json, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        snapshot_version,
                        codex_version,
                        claude_version,
                        manifest_json,
                        manifest_sha256,
                        signature_b64,
                        envelope_json,
                        created_at,
                    ),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO center_meta(key, value, updated_at)
                       VALUES(?, ?, ?)""",
                    (_MANIFEST_VERSION_META_KEY, str(expected_manifest_version), created_at),
                )
                conn.commit()
                return expected_version
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def save_template_snapshot(
        self,
        version: str,
        codex_version: int,
        claude_version: int,
        manifest_json: str,
        manifest_sha256: str,
        signature_b64: str,
        envelope_json: str,
        created_at: int | None = None,
    ) -> int:
        now = created_at if created_at is not None else int(time.time())
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    """INSERT INTO config_template_snapshots(
                        version, codex_version, claude_version,
                        manifest_json, manifest_sha256, signature_b64, envelope_json, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        version,
                        codex_version,
                        claude_version,
                        manifest_json,
                        manifest_sha256,
                        signature_b64,
                        envelope_json,
                        now,
                    ),
                )
                try:
                    ver_int = int(str(version).strip())
                except (TypeError, ValueError):
                    ver_int = -1
                if ver_int >= 0:
                    conn.execute(
                        """INSERT OR REPLACE INTO center_meta(key, value, updated_at)
                           VALUES(?, ?, ?)""",
                        (_MANIFEST_VERSION_META_KEY, str(ver_int), now),
                    )
                conn.commit()
                return int(cursor.lastrowid or 0)
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def latest_template_snapshot(self) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                """SELECT id, version, codex_version, claude_version,
                          manifest_json, manifest_sha256, signature_b64, envelope_json, created_at
                   FROM config_template_snapshots ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @contextmanager
    def component_transaction(self, connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        """Commit the ACTIVE pointer and its job result together, or join the caller's transaction."""
        if connection is not None:
            if not connection.in_transaction:
                raise RuntimeError("组件事务未开启")
            yield connection
            return
        with self._lock, closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def upsert_component_release(
        self,
        *,
        release_id: str,
        codex_version: str,
        codex_cli_version: str,
        claude_version: str,
        manifest_json: str,
        manifest_sha256: str,
        signature_b64: str,
        archive_path: str,
        status: str,
        source: str,
        verification_summary: str = "",
        created_at: int | None = None,
        activated_at: int | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        now = created_at if created_at is not None else int(time.time())
        active_ts = activated_at if activated_at is not None else (now if status == "ACTIVE" else None)
        with self.component_transaction(connection) as conn:
            if status == "ACTIVE":
                conn.execute(
                    "UPDATE component_releases SET status='ARCHIVED' WHERE status='ACTIVE' AND id!=?",
                    (release_id,),
                )
            conn.execute(
                """INSERT INTO component_releases(
                    id, codex_version, codex_cli_version, claude_version,
                    manifest_json, manifest_sha256, signature_b64, archive_path,
                    status, source, verification_summary, created_at, activated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    codex_version=excluded.codex_version,
                    codex_cli_version=excluded.codex_cli_version,
                    claude_version=excluded.claude_version,
                    manifest_json=excluded.manifest_json,
                    manifest_sha256=excluded.manifest_sha256,
                    signature_b64=excluded.signature_b64,
                    archive_path=excluded.archive_path,
                    status=excluded.status,
                    source=excluded.source,
                    verification_summary=excluded.verification_summary,
                    activated_at=excluded.activated_at""",
                (
                    release_id,
                    codex_version,
                    codex_cli_version,
                    claude_version,
                    manifest_json,
                    manifest_sha256,
                    signature_b64,
                    archive_path,
                    status,
                    source,
                    redact(verification_summary),
                    now,
                    active_ts,
                ),
            )

    def list_component_releases(self, limit: int = 30, *, offset: int = 0) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """SELECT id, codex_version, codex_cli_version, claude_version,
                          manifest_json, manifest_sha256, signature_b64, archive_path,
                          status, source, verification_summary, created_at, activated_at
                   FROM component_releases ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_component_release(self, release_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                """SELECT id, codex_version, codex_cli_version, claude_version,
                          manifest_json, manifest_sha256, signature_b64, archive_path,
                          status, source, verification_summary, created_at, activated_at
                   FROM component_releases WHERE id=?""",
                (release_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def active_component_release(self, *, connection: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        with nullcontext(connection) if connection is not None else closing(self.connect()) as conn:
            row = conn.execute(
                """SELECT id, codex_version, codex_cli_version, claude_version,
                          manifest_json, manifest_sha256, signature_b64, archive_path,
                          status, source, verification_summary, created_at, activated_at
                   FROM component_releases WHERE status='ACTIVE'
                   ORDER BY activated_at DESC, created_at DESC LIMIT 1"""
            ).fetchone()
            return dict(row) if row else None

    def activate_component_release(
        self, release_id: str, *, connection: sqlite3.Connection | None = None
    ) -> None:
        now = int(time.time())
        with self.component_transaction(connection) as conn:
            existing = conn.execute("SELECT id FROM component_releases WHERE id=?", (release_id,)).fetchone()
            if not existing:
                raise KeyError(f"component release not found: {release_id}")
            conn.execute("UPDATE component_releases SET status='ARCHIVED' WHERE status='ACTIVE'")
            conn.execute(
                "UPDATE component_releases SET status='ACTIVE', activated_at=? WHERE id=?",
                (now, release_id),
            )

    def create_component_sync_job(
        self,
        action: str,
        *,
        requested_by: str,
        target_release_id: str | None = None,
        status: str = "PENDING",
        job_id: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        jid = job_id or uuid.uuid4().hex[:16]
        started_at = now if status == "RUNNING" else None
        with self.component_transaction(connection) as conn:
            conn.execute(
                """INSERT INTO component_sync_jobs(
                    id, action, target_release_id, requested_by, status,
                    created_at, started_at, checks_json, log_summary
                ) VALUES(?, ?, ?, ?, ?, ?, ?, '[]', '')""",
                (jid, action, target_release_id, requested_by, status, now, started_at),
            )
            row = conn.execute("SELECT * FROM component_sync_jobs WHERE id=?", (jid,)).fetchone()
            assert row is not None
            return _decode_job_row(row)

    def get_component_sync_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM component_sync_jobs WHERE id=?", (job_id,)).fetchone()
            return _decode_job_row(row) if row else None
        finally:
            conn.close()

    def latest_component_sync_job(self) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM component_sync_jobs ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            return _decode_job_row(row) if row else None
        finally:
            conn.close()

    def list_component_sync_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM component_sync_jobs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_decode_job_row(row) for row in rows]
        finally:
            conn.close()

    def fail_interrupted_component_jobs(self, *, except_id: str | None = None) -> None:
        """Only the exclusive signer calls this after reconciling any recorded switch."""
        with self.component_transaction() as conn:
            conn.execute(
                """UPDATE component_sync_jobs SET status='FAILED', completed_at=?,
                   error_summary='COMPONENT_SYNC_INTERRUPTED', log_summary='COMPONENT_SYNC_INTERRUPTED'
                   WHERE status='RUNNING' AND (? IS NULL OR id<>?)""",
                (int(time.time()), except_id, except_id),
            )

    def claim_next_pending_sync_job(self) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """SELECT * FROM component_sync_jobs
                       WHERE status='PENDING'
                       ORDER BY created_at ASC, rowid ASC LIMIT 1"""
                ).fetchone()
                if not row:
                    conn.rollback()
                    return None
                updated = conn.execute(
                    "UPDATE component_sync_jobs SET status='RUNNING', started_at=? WHERE id=? AND status='PENDING'",
                    (now, row["id"]),
                )
                if updated.rowcount != 1:
                    conn.rollback()
                    return None
                claimed = conn.execute("SELECT * FROM component_sync_jobs WHERE id=?", (row["id"],)).fetchone()
                conn.commit()
                return _decode_job_row(claimed) if claimed else None
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def mark_component_sync_job_running(self, job_id: str) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            conn = self.connect()
            try:
                conn.execute(
                    "UPDATE component_sync_jobs SET status='RUNNING', started_at=COALESCE(started_at, ?) WHERE id=?",
                    (now, job_id),
                )
                row = conn.execute("SELECT * FROM component_sync_jobs WHERE id=?", (job_id,)).fetchone()
                return _decode_job_row(row) if row else None
            finally:
                conn.close()

    def finish_component_sync_job(
        self,
        job_id: str,
        status: str,
        *,
        candidate_codex_version: str | None = None,
        candidate_claude_version: str | None = None,
        published_release_id: str | None = None,
        error_summary: str | None = None,
        log_summary: str = "",
        checks: list[dict[str, Any]] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        now = int(time.time())
        checks_json = json.dumps(_safe_checks(checks or []), ensure_ascii=False, separators=(",", ":"))
        with self.component_transaction(connection) as conn:
            updated = conn.execute(
                """UPDATE component_sync_jobs SET
                    status=?,
                    candidate_codex_version=COALESCE(?, candidate_codex_version),
                    candidate_claude_version=COALESCE(?, candidate_claude_version),
                    published_release_id=?,
                    error_summary=?,
                    log_summary=?,
                    checks_json=?,
                    started_at=COALESCE(started_at, ?),
                    completed_at=?
                   WHERE id=? AND (? OR status='RUNNING')""",
                (
                    status,
                    candidate_codex_version,
                    candidate_claude_version,
                    published_release_id,
                    redact(error_summary or "")[:1000] or None,
                    redact(log_summary)[:4000],
                    checks_json,
                    now,
                    now,
                    job_id,
                    connection is None,
                ),
            )
            if connection is not None and updated.rowcount != 1:
                raise RuntimeError("组件发布任务已失效")
