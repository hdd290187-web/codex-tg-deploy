"""Explicit, versioned, atomic SQLite schema migrations for CodexTG.

All table definitions across the gateway (sessions, tasks, inbox, upload
batches, artifacts, workspaces, authorized groups, and goals) are consolidated
here so fresh installations and upgrades from legacy v2.4.1 databases share
one authoritative, deterministic migration pipeline.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ..config_defaults import (
    CLAUDE_EFFORT_LEVELS,
    CODEX_REASONING_EFFORTS,
    is_valid_model_name,
)
from .sanitize import sanitize_goal_detail, sanitize_metadata_json


class SchemaMigrationError(RuntimeError):
    """Raised when schema migrations fail validation, ordering, or integrity checks."""


@dataclass(frozen=True, slots=True)
class Migration:
    """Immutable definition of a single forward schema migration."""

    version: int
    name: str
    description: str
    apply: Callable[[sqlite3.Connection], None]
    checksum_seed: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class MigrationRecord:
    """Recorded migration entry persisted in ``schema_migrations``."""

    version: int
    name: str
    applied_at: int
    checksum: str


_SCHEMA_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at INTEGER NOT NULL,
    checksum TEXT NOT NULL
)
""".strip()

_ALLOWED_ALTER_TABLES: frozenset[str] = frozenset(
    {"chats", "tasks", "artifacts", "upload_batches"}
)


def _ensure_columns(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[tuple[str, str]],
) -> None:
    """Idempotently add missing columns to an existing table."""
    if table not in _ALLOWED_ALTER_TABLES:
        raise SchemaMigrationError(f"Unsupported table for column migration: {table!r}")
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, definition in columns:
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


# ---------------------------------------------------------------------------
# Version 1: Unified core schema + legacy v2.4.1 column reconciliation
# ---------------------------------------------------------------------------

_V1_CORE_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS chats (
        chat_id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL,
        thread_id TEXT,
        model TEXT,
        reasoning_effort TEXT,
        plan_reasoning_effort TEXT,
        model_verified INTEGER NOT NULL DEFAULT 0,
        active_engine TEXT NOT NULL DEFAULT 'codex',
        claude_session_id TEXT,
        claude_conversation_key TEXT,
        claude_model TEXT,
        claude_effort TEXT,
        claude_verified INTEGER NOT NULL DEFAULT 0,
        codex_cwd TEXT NOT NULL DEFAULT '/',
        claude_cwd TEXT NOT NULL DEFAULT '/',
        created_at INTEGER NOT NULL,
        last_active_at INTEGER NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        thread_id TEXT,
        thread_task_number INTEGER,
        model TEXT,
        reasoning_effort TEXT,
        plan_reasoning_effort TEXT,
        engine TEXT NOT NULL DEFAULT 'codex',
        session_id TEXT,
        effort TEXT,
        endpoint_ref TEXT,
        codex_prompt_ref TEXT,
        text TEXT NOT NULL,
        attachments_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        started_at INTEGER,
        completed_at INTEGER,
        error TEXT,
        final_response TEXT,
        cwd TEXT NOT NULL DEFAULT '/',
        output_dir TEXT,
        files_collected INTEGER NOT NULL DEFAULT 0,
        kind TEXT NOT NULL DEFAULT 'task',
        source_ref TEXT,
        FOREIGN KEY(chat_id) REFERENCES chats(chat_id)
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS thread_counters (
        thread_id TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        last_task_number INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        last_selected_at INTEGER NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS codex_prompt_state (
        id INTEGER PRIMARY KEY CHECK(id=1),
        enabled INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER,
        length INTEGER NOT NULL DEFAULT 0,
        sha256 TEXT NOT NULL DEFAULT ''
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER REFERENCES tasks(id),
        chat_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        source_path TEXT NOT NULL,
        stored_path TEXT NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'READY',
        error TEXT,
        created_at INTEGER NOT NULL,
        delivered_at INTEGER,
        UNIQUE(task_id, source_path, sha256)
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS artifact_parts (
        artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
        number INTEGER NOT NULL,
        path TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        size INTEGER NOT NULL,
        message_id INTEGER,
        file_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(artifact_id, number)
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS upload_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER UNIQUE REFERENCES tasks(id),
        chat_id INTEGER NOT NULL,
        mode TEXT NOT NULL,
        group_id TEXT,
        state TEXT NOT NULL DEFAULT 'OPEN',
        updated_at REAL NOT NULL,
        progress_id INTEGER
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS upload_members (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        batch_id INTEGER NOT NULL REFERENCES upload_batches(id),
        message_json TEXT NOT NULL,
        attachments_json TEXT,
        error TEXT,
        state TEXT NOT NULL DEFAULT 'PENDING',
        PRIMARY KEY(chat_id, message_id)
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS inbound_updates (
        update_id INTEGER PRIMARY KEY,
        payload BLOB,
        state TEXT NOT NULL,
        replayable INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        error TEXT
    )
    """.strip(),
)

_V1_CHAT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("model", "TEXT"),
    ("reasoning_effort", "TEXT"),
    ("plan_reasoning_effort", "TEXT"),
    ("model_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("active_engine", "TEXT NOT NULL DEFAULT 'codex'"),
    ("claude_session_id", "TEXT"),
    ("claude_conversation_key", "TEXT"),
    ("claude_model", "TEXT"),
    ("claude_effort", "TEXT"),
    ("claude_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("codex_cwd", "TEXT NOT NULL DEFAULT '/'"),
    ("claude_cwd", "TEXT NOT NULL DEFAULT '/'"),
)

_V1_TASK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("thread_id", "TEXT"),
    ("thread_task_number", "INTEGER"),
    ("model", "TEXT"),
    ("reasoning_effort", "TEXT"),
    ("plan_reasoning_effort", "TEXT"),
    ("engine", "TEXT NOT NULL DEFAULT 'codex'"),
    ("session_id", "TEXT"),
    ("effort", "TEXT"),
    ("endpoint_ref", "TEXT"),
    ("codex_prompt_ref", "TEXT"),
    ("cwd", "TEXT NOT NULL DEFAULT '/'"),
    ("output_dir", "TEXT"),
    ("files_collected", "INTEGER NOT NULL DEFAULT 0"),
    ("kind", "TEXT NOT NULL DEFAULT 'task'"),
    ("source_ref", "TEXT"),
)

_V1_INDEX_AND_SEED_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_status_id ON tasks(status, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_thread_number ON tasks(thread_id, thread_task_number) WHERE thread_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_source ON tasks(source_ref) WHERE source_ref IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_tasks_chat ON tasks(chat_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_artifact_task ON artifacts(task_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_batch_state ON upload_batches(chat_id, state, id)",
    "CREATE INDEX IF NOT EXISTS idx_members_batch ON upload_members(batch_id, message_id)",
    "CREATE INDEX IF NOT EXISTS idx_inbound_state ON inbound_updates(state, update_id)",
    "INSERT OR IGNORE INTO codex_prompt_state(id) VALUES(1)",
)


def _apply_v1_unified_core_schema(conn: sqlite3.Connection) -> None:
    for statement in _V1_CORE_TABLE_STATEMENTS:
        conn.execute(statement)
    _ensure_columns(conn, "chats", _V1_CHAT_COLUMNS)
    _ensure_columns(conn, "tasks", _V1_TASK_COLUMNS)
    for statement in _V1_INDEX_AND_SEED_STATEMENTS:
        conn.execute(statement)


# ---------------------------------------------------------------------------
# Version 2: Authorized groups, DM/Topic workspaces, and DM per-cwd sessions
# ---------------------------------------------------------------------------

_V2_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS authorized_groups (
        chat_id INTEGER PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '',
        bound_by_user_id INTEGER NOT NULL,
        bound_at INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1
    )
    """.strip(),
    """
    CREATE TABLE IF NOT EXISTS workspaces (
        workspace_key TEXT PRIMARY KEY,
        chat_id INTEGER NOT NULL,
        topic_id INTEGER,
        mode TEXT NOT NULL DEFAULT 'dm',
        cwd TEXT NOT NULL DEFAULT '/',
        engine TEXT NOT NULL DEFAULT 'codex',
        model TEXT,
        effort TEXT,
        plan_effort TEXT,
        session_id TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """.strip(),
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_workspaces_chat_topic ON workspaces(chat_id, topic_id) WHERE topic_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_workspaces_chat_mode ON workspaces(chat_id, mode)",
    """
    CREATE TABLE IF NOT EXISTS dm_cwd_sessions (
        chat_id INTEGER NOT NULL,
        engine TEXT NOT NULL,
        cwd TEXT NOT NULL,
        session_id TEXT NOT NULL,
        model TEXT,
        effort TEXT,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY(chat_id, engine, cwd)
    )
    """.strip(),
)

_V2_WORKSPACE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("workspace_key", "TEXT"),
    ("topic_id", "INTEGER"),
)

_V2_POST_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_workspace ON tasks(workspace_key, status, id)",
)


def _apply_v2_workspaces_groups_dm_cwd(conn: sqlite3.Connection) -> None:
    for statement in _V2_STATEMENTS:
        conn.execute(statement)
    for table in ("tasks", "artifacts", "upload_batches"):
        _ensure_columns(conn, table, _V2_WORKSPACE_COLUMNS)
    for statement in _V2_POST_INDEX_STATEMENTS:
        conn.execute(statement)


# ---------------------------------------------------------------------------
# Version 3: Dual-engine /goal persistence and runtime lookup indexes
# ---------------------------------------------------------------------------

_V3_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS goals (
        goal_id TEXT PRIMARY KEY,
        workspace_key TEXT NOT NULL,
        chat_id INTEGER NOT NULL,
        topic_id INTEGER,
        engine TEXT NOT NULL,
        session_id TEXT NOT NULL,
        objective TEXT NOT NULL,
        status TEXT NOT NULL,
        tokens_used INTEGER NOT NULL DEFAULT 0,
        token_budget INTEGER,
        max_turns INTEGER,
        turns_completed INTEGER NOT NULL DEFAULT 0,
        max_budget_usd REAL,
        cost_usd REAL NOT NULL DEFAULT 0.0,
        time_used_seconds INTEGER NOT NULL DEFAULT 0,
        max_runtime_seconds INTEGER,
        last_turn_id TEXT,
        detail TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        completed_at INTEGER
    )
    """.strip(),
    "CREATE INDEX IF NOT EXISTS idx_goals_session ON goals(session_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_goals_workspace ON goals(workspace_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_goals_status_updated ON goals(status, updated_at DESC)",
)


def _apply_v3_goals_and_runtime_indexes(conn: sqlite3.Connection) -> None:
    for statement in _V3_STATEMENTS:
        conn.execute(statement)


# ---------------------------------------------------------------------------
# Version 4: Scrub persisted sensitive keys/secrets from goals metadata/detail
# ---------------------------------------------------------------------------

_V4_SEED_MARKER = "v4_sanitize_goal_metadata:goals.metadata_json+detail"


def _apply_v4_sanitize_goal_metadata(conn: sqlite3.Connection) -> None:
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='goals'"
    ).fetchone()
    if table_exists is None:
        return
    rows = conn.execute(
        "SELECT goal_id, metadata_json, detail FROM goals"
    ).fetchall()
    for row in rows:
        goal_id = str(row[0])
        raw_meta = row[1]
        raw_detail = row[2]
        cleaned_meta = sanitize_metadata_json(raw_meta)
        cleaned_detail = (
            sanitize_goal_detail(str(raw_detail))
            if raw_detail is not None
            else None
        )
        if cleaned_meta != raw_meta or cleaned_detail != raw_detail:
            conn.execute(
                "UPDATE goals SET metadata_json = ?, detail = ? WHERE goal_id = ?",
                (cleaned_meta, cleaned_detail, goal_id),
            )


# ---------------------------------------------------------------------------
# Version 5: Idempotent backfill of legacy v2.4.1 chats into DM workspaces
# ---------------------------------------------------------------------------

_V5_SEED_MARKER = "v5_backfill_legacy_chat_workspaces:chats->workspaces+dm_cwd_sessions"
_V5_REQUIRED_TABLES: tuple[str, ...] = ("chats", "workspaces", "dm_cwd_sessions")
_V5_CHAT_SELECT_COLUMNS: tuple[str, ...] = (
    "chat_id",
    "thread_id",
    "model",
    "reasoning_effort",
    "plan_reasoning_effort",
    "active_engine",
    "claude_session_id",
    "claude_model",
    "claude_effort",
    "codex_cwd",
    "claude_cwd",
    "cwd",
    "created_at",
    "last_active_at",
)


def _normalize_v5_cwd(primary: object, fallback: object) -> str:
    for candidate in (primary, fallback):
        if not isinstance(candidate, str):
            continue
        if any(ch in candidate for ch in ("\x00", "\r", "\n")):
            continue
        trimmed = candidate.strip()
        if trimmed.startswith("/"):
            return trimmed
    return "/"


def _normalize_v5_model(raw: object) -> tuple[str | None, str | None]:
    if not isinstance(raw, str):
        return None, None
    trimmed = raw.strip()
    if not trimmed:
        return None, None
    if trimmed.lower() == "default" or not is_valid_model_name(trimmed):
        return None, trimmed[:128]
    return trimmed, None


def _normalize_v5_effort(raw: object, allowed: tuple[str, ...]) -> str | None:
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    return normalized if normalized in allowed else None


def _normalize_v5_session_id(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    return trimmed or None


def _normalize_v5_timestamp(raw: object, default: int) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    if isinstance(raw, str):
        try:
            parsed = int(raw.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return default


def _apply_v5_backfill_legacy_chat_workspaces(conn: sqlite3.Connection) -> None:
    existing_tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not set(_V5_REQUIRED_TABLES).issubset(existing_tables):
        return

    chat_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(chats)")}
    if "chat_id" not in chat_columns:
        return

    group_chat_ids: set[int] = set()
    if "authorized_groups" in existing_tables:
        for row in conn.execute("SELECT chat_id FROM authorized_groups"):
            try:
                group_chat_ids.add(int(row[0]))
            except (TypeError, ValueError):
                continue

    selected_columns = [col for col in _V5_CHAT_SELECT_COLUMNS if col in chat_columns]
    cols_sql = ", ".join(selected_columns)
    rows = conn.execute(f"SELECT {cols_sql} FROM chats ORDER BY chat_id ASC").fetchall()
    now = int(time.time())

    for raw_row in rows:
        row_map: dict[str, object] = dict(zip(selected_columns, raw_row, strict=True))
        raw_chat_id = row_map.get("chat_id")
        if isinstance(raw_chat_id, bool) or not isinstance(raw_chat_id, (int, str)):
            continue
        try:
            chat_id = int(raw_chat_id)
        except ValueError:
            continue
        if chat_id <= 0 or chat_id in group_chat_ids:
            continue

        workspace_key = f"dm:{chat_id}"
        raw_engine = row_map.get("active_engine")
        engine = (
            "claude"
            if isinstance(raw_engine, str) and raw_engine.strip().lower() == "claude"
            else "codex"
        )

        fallback_cwd = row_map.get("cwd")
        codex_cwd = _normalize_v5_cwd(row_map.get("codex_cwd"), fallback_cwd)
        claude_cwd = _normalize_v5_cwd(row_map.get("claude_cwd"), fallback_cwd)
        active_cwd = claude_cwd if engine == "claude" else codex_cwd

        codex_model, legacy_raw_model = _normalize_v5_model(row_map.get("model"))
        codex_effort = _normalize_v5_effort(
            row_map.get("reasoning_effort"), CODEX_REASONING_EFFORTS
        )
        codex_plan_effort = (
            _normalize_v5_effort(
                row_map.get("plan_reasoning_effort"), CODEX_REASONING_EFFORTS
            )
            or codex_effort
        )
        claude_model, legacy_raw_claude_model = _normalize_v5_model(
            row_map.get("claude_model")
        )
        claude_effort = _normalize_v5_effort(
            row_map.get("claude_effort"), CLAUDE_EFFORT_LEVELS
        )

        codex_session_id = _normalize_v5_session_id(row_map.get("thread_id"))
        claude_session_id = _normalize_v5_session_id(row_map.get("claude_session_id"))

        active_model = claude_model if engine == "claude" else codex_model
        active_effort = claude_effort if engine == "claude" else codex_effort
        active_plan_effort = codex_plan_effort if engine == "codex" else None
        active_session_id = claude_session_id if engine == "claude" else codex_session_id

        sessions_meta: dict[str, str] = {}
        cwd_sessions_meta: dict[str, dict[str, str]] = {}
        if codex_session_id is not None:
            sessions_meta["codex"] = codex_session_id
            cwd_sessions_meta["codex"] = {codex_cwd: codex_session_id}
        if claude_session_id is not None:
            sessions_meta["claude"] = claude_session_id
            cwd_sessions_meta["claude"] = {claude_cwd: claude_session_id}

        metadata: dict[str, object] = {
            "sessions": sessions_meta,
            "engine_settings": {
                "codex": {
                    "model": codex_model,
                    "effort": codex_effort,
                    "plan_effort": codex_plan_effort,
                },
                "claude": {
                    "model": claude_model,
                    "effort": claude_effort,
                    "plan_effort": None,
                },
            },
            "cwd_sessions": cwd_sessions_meta,
            "migrated_from_legacy_chats": True,
        }
        if legacy_raw_model is not None:
            metadata["legacy_raw_model"] = legacy_raw_model
        if legacy_raw_claude_model is not None:
            metadata["legacy_raw_claude_model"] = legacy_raw_claude_model

        created_at = _normalize_v5_timestamp(row_map.get("created_at"), now)
        updated_at = _normalize_v5_timestamp(row_map.get("last_active_at"), created_at)

        conn.execute(
            """
            INSERT OR IGNORE INTO workspaces(
                workspace_key, chat_id, topic_id, mode, cwd, engine,
                model, effort, plan_effort, session_id, metadata_json,
                created_at, updated_at
            ) VALUES(?, ?, NULL, 'dm', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workspace_key,
                chat_id,
                active_cwd,
                engine,
                active_model,
                active_effort,
                active_plan_effort,
                active_session_id,
                json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
                created_at,
                updated_at,
            ),
        )

        if codex_session_id is not None:
            conn.execute(
                """
                INSERT OR IGNORE INTO dm_cwd_sessions(
                    chat_id, engine, cwd, session_id, model, effort, updated_at
                ) VALUES(?, 'codex', ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    codex_cwd,
                    codex_session_id,
                    codex_model,
                    codex_effort,
                    updated_at,
                ),
            )
        if claude_session_id is not None:
            conn.execute(
                """
                INSERT OR IGNORE INTO dm_cwd_sessions(
                    chat_id, engine, cwd, session_id, model, effort, updated_at
                ) VALUES(?, 'claude', ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    claude_cwd,
                    claude_session_id,
                    claude_model,
                    claude_effort,
                    updated_at,
                ),
            )


def _build_seed(*parts: object) -> str:
    return "\n---\n".join(str(part).replace("\r\n", "\n").strip() for part in parts)


_V6_STATEMENTS = (
    "ALTER TABLE tasks ADD COLUMN goal_spec_json TEXT",
    "ALTER TABLE tasks ADD COLUMN reply_pending INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX idx_task_pending_reply ON tasks(id) WHERE reply_pending = 1",
)


def _apply_v6_task_recovery(conn: sqlite3.Connection) -> None:
    for statement in _V6_STATEMENTS:
        conn.execute(statement)


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="v1_unified_core_schema",
        description="Consolidate core tables, indexes, and legacy v2.4.1 column migrations.",
        apply=_apply_v1_unified_core_schema,
        checksum_seed=_build_seed(
            _V1_CORE_TABLE_STATEMENTS,
            _V1_CHAT_COLUMNS,
            _V1_TASK_COLUMNS,
            _V1_INDEX_AND_SEED_STATEMENTS,
        ),
    ),
    Migration(
        version=2,
        name="v2_workspaces_groups_dm_cwd",
        description="Add authorized_groups, workspaces, dm_cwd_sessions, and workspace columns.",
        apply=_apply_v2_workspaces_groups_dm_cwd,
        checksum_seed=_build_seed(
            _V2_STATEMENTS,
            _V2_WORKSPACE_COLUMNS,
            _V2_POST_INDEX_STATEMENTS,
        ),
    ),
    Migration(
        version=3,
        name="v3_goals_and_runtime_indexes",
        description="Add goals persistence table and runtime lookup indexes.",
        apply=_apply_v3_goals_and_runtime_indexes,
        checksum_seed=_build_seed(_V3_STATEMENTS),
    ),
    Migration(
        version=4,
        name="v4_sanitize_goal_metadata",
        description="Strip persisted sensitive keys and redact secret patterns from goals metadata and detail.",
        apply=_apply_v4_sanitize_goal_metadata,
        checksum_seed=_build_seed(_V4_SEED_MARKER),
    ),
    Migration(
        version=5,
        name="v5_backfill_legacy_chat_workspaces",
        description="Backfill legacy v2.4.1 chats rows into DM workspaces and dm_cwd_sessions idempotently.",
        apply=_apply_v5_backfill_legacy_chat_workspaces,
        checksum_seed=_build_seed(_V5_SEED_MARKER),
    ),
    Migration(
        version=6,
        name="v6_task_recovery",
        description="Persist queued goal limits and pending task replies atomically.",
        apply=_apply_v6_task_recovery,
        checksum_seed=_build_seed(_V6_STATEMENTS),
    ),
)

LATEST_SCHEMA_VERSION: int = MIGRATIONS[-1].version


def compute_migration_checksum(migration: Migration) -> str:
    """Compute a deterministic SHA-256 checksum for a migration definition."""
    if migration.checksum_seed is not None:
        body = migration.checksum_seed
    else:
        try:
            body = inspect.getsource(migration.apply)
        except (OSError, TypeError):
            module = getattr(migration.apply, "__module__", "")
            qualname = getattr(migration.apply, "__qualname__", repr(migration.apply))
            body = f"{module}.{qualname}"
    normalized = (
        f"version={migration.version}\n"
        f"name={migration.name}\n"
        f"description={migration.description}\n"
        f"body={body}"
    ).replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _schema_migrations_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    return row is not None


def get_applied_migrations(conn: sqlite3.Connection) -> list[MigrationRecord]:
    """Return all recorded migrations ordered by ascending version."""
    if not _schema_migrations_exists(conn):
        return []
    rows = conn.execute(
        "SELECT version, name, applied_at, checksum FROM schema_migrations ORDER BY version ASC"
    ).fetchall()
    return [
        MigrationRecord(
            version=int(row[0]),
            name=str(row[1]),
            applied_at=int(row[2]),
            checksum=str(row[3]),
        )
        for row in rows
    ]


def get_schema_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied schema version, or ``0`` if uninitialized."""
    if not _schema_migrations_exists(conn):
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0]) if row is not None else 0


def _validate_migration_catalog(migrations: Sequence[Migration]) -> list[Migration]:
    seen: set[int] = set()
    ordered = sorted(migrations, key=lambda item: item.version)
    for migration in ordered:
        if migration.version <= 0:
            raise SchemaMigrationError(
                f"Migration version must be a positive integer, got {migration.version}"
            )
        if not migration.name.strip():
            raise SchemaMigrationError(f"Migration v{migration.version} must have a non-empty name")
        if migration.version in seen:
            raise SchemaMigrationError(f"Duplicate migration version detected: v{migration.version}")
        seen.add(migration.version)
    return ordered


def _rollback_if_in_transaction(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.rollback()


def apply_migrations(
    conn: sqlite3.Connection,
    migrations: Sequence[Migration] = MIGRATIONS,
    target_version: int | None = None,
) -> list[MigrationRecord]:
    """Apply pending migrations sequentially and atomically.

    Raises :class:`SchemaMigrationError` if:
    - ``conn`` already has an open transaction;
    - the database has a version newer than the maximum supported version (or
      newer than ``target_version``);
    - any previously applied migration has a mismatched name or checksum.

    Returns the list of newly applied :class:`MigrationRecord` entries; repeated
    invocations on an up-to-date database return an empty list.
    """
    if conn.in_transaction:
        raise SchemaMigrationError("apply_migrations must not be called inside an open transaction")

    ordered = _validate_migration_catalog(migrations)
    by_version = {migration.version: migration for migration in ordered}
    max_supported = ordered[-1].version if ordered else 0

    if target_version is not None and (target_version < 0 or target_version > max_supported):
        raise SchemaMigrationError(
            f"Invalid target_version={target_version}; supported range is 0..{max_supported}"
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_SCHEMA_MIGRATIONS_TABLE_SQL)
        conn.commit()
    except BaseException:
        _rollback_if_in_transaction(conn)
        raise

    applied = get_applied_migrations(conn)
    applied_versions: set[int] = set()
    for record in applied:
        if record.version > max_supported:
            raise SchemaMigrationError(
                f"Database schema version v{record.version} ({record.name}) exceeds "
                f"maximum supported version v{max_supported}; refusing silent downgrade."
            )
        if target_version is not None and record.version > target_version:
            raise SchemaMigrationError(
                f"Database schema version v{record.version} exceeds requested "
                f"target_version v{target_version}; refusing silent downgrade."
            )
        defined = by_version.get(record.version)
        if defined is None:
            raise SchemaMigrationError(
                f"Database contains unknown applied migration v{record.version} ({record.name})."
            )
        expected_checksum = compute_migration_checksum(defined)
        if record.name != defined.name or record.checksum != expected_checksum:
            raise SchemaMigrationError(
                f"Integrity check failed for migration v{record.version}: "
                f"database has ({record.name}, {record.checksum}) but code expects "
                f"({defined.name}, {expected_checksum})."
            )
        applied_versions.add(record.version)

    newly_applied: list[MigrationRecord] = []
    for migration in ordered:
        if migration.version in applied_versions:
            continue
        if target_version is not None and migration.version > target_version:
            break
        checksum = compute_migration_checksum(migration)
        now = int(time.time())
        conn.execute("BEGIN IMMEDIATE")
        try:
            migration.apply(conn)
            conn.execute(
                """
                INSERT INTO schema_migrations(version, name, applied_at, checksum)
                VALUES(?, ?, ?, ?)
                """,
                (migration.version, migration.name, now, checksum),
            )
            conn.commit()
        except BaseException:
            _rollback_if_in_transaction(conn)
            raise
        newly_applied.append(
            MigrationRecord(
                version=migration.version,
                name=migration.name,
                applied_at=now,
                checksum=checksum,
            )
        )
    return newly_applied
