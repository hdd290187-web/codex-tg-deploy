"""Pure SQLite helper functions backing :mod:`codex_tg.storage.sessions`."""
from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from .db import StorageDB

VALID_ENGINES: frozenset[str] = frozenset({"codex", "claude"})
VALID_WORKSPACE_MODES: frozenset[str] = frozenset({"dm", "topic"})


def validate_engine(engine: str) -> str:
    if engine not in VALID_ENGINES:
        raise ValueError(f"unsupported engine: {engine!r}")
    return engine


def opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


# ------------------------------------------------------------------
# Authorized groups
# ------------------------------------------------------------------


def bind_group_row(
    db: StorageDB,
    chat_id: int,
    bound_by_user_id: int,
    title: str = "",
) -> dict[str, Any]:
    now = int(time.time())
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO authorized_groups(chat_id, title, bound_by_user_id, bound_at, active)
            VALUES(?, ?, ?, ?, 1)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = excluded.title,
                bound_by_user_id = excluded.bound_by_user_id,
                bound_at = excluded.bound_at,
                active = 1
            """,
            (chat_id, title, bound_by_user_id, now),
        )
        row = conn.execute(
            "SELECT * FROM authorized_groups WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
    assert row is not None
    return dict(row)


def unbind_group_row(db: StorageDB, chat_id: int) -> bool:
    with db.transaction() as conn:
        cursor = conn.execute(
            "UPDATE authorized_groups SET active=0 WHERE chat_id=? AND active=1",
            (chat_id,),
        )
        return cursor.rowcount > 0


def is_group_authorized_row(db: StorageDB, chat_id: int, owner: int | None = None) -> bool:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM authorized_groups WHERE chat_id=? AND active=1 AND (? IS NULL OR bound_by_user_id=?)",
            (chat_id, owner, owner),
        ).fetchone()
    return row is not None


def list_authorized_group_rows(db: StorageDB, active_only: bool = True) -> list[dict[str, Any]]:
    sql = (
        "SELECT * FROM authorized_groups WHERE active=1 ORDER BY bound_at DESC, chat_id ASC"
        if active_only
        else "SELECT * FROM authorized_groups ORDER BY active DESC, bound_at DESC, chat_id ASC"
    )
    with db.connect() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(row) for row in rows]


# ------------------------------------------------------------------
# Workspaces (DM & private group Topics)
# ------------------------------------------------------------------


def get_workspace_row(db: StorageDB, workspace_key: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM workspaces WHERE workspace_key=?",
            (workspace_key,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_topic_workspace_row(db: StorageDB, chat_id: int, topic_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM workspaces WHERE chat_id=? AND topic_id=?",
            (chat_id, topic_id),
        ).fetchone()
    return dict(row) if row is not None else None


def upsert_workspace_row(
    db: StorageDB,
    workspace_key: str,
    *,
    chat_id: int,
    topic_id: int | None = None,
    mode: str | None = None,
    cwd: str = "/",
    engine: str = "codex",
    model: str | None = None,
    effort: str | None = None,
    plan_effort: str | None = None,
    session_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not workspace_key.strip():
        raise ValueError("workspace_key must be non-empty")
    resolved_engine = validate_engine(engine)
    resolved_mode = mode if mode is not None else ("topic" if topic_id is not None else "dm")
    if resolved_mode not in VALID_WORKSPACE_MODES:
        raise ValueError(f"unsupported workspace mode: {resolved_mode!r}")
    if resolved_mode == "topic" and topic_id is None:
        raise ValueError("topic workspace requires topic_id")
    if resolved_mode == "dm" and topic_id is not None:
        raise ValueError("dm workspace must not set topic_id")

    now = int(time.time())
    encoded_meta = json.dumps(dict(metadata), ensure_ascii=False) if metadata is not None else None
    insert_meta = encoded_meta if encoded_meta is not None else "{}"
    resolved_cwd = cwd or "/"

    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO workspaces(
                workspace_key, chat_id, topic_id, mode, cwd, engine,
                model, effort, plan_effort, session_id, metadata_json,
                created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_key) DO UPDATE SET
                chat_id = excluded.chat_id,
                topic_id = excluded.topic_id,
                mode = excluded.mode,
                cwd = excluded.cwd,
                engine = excluded.engine,
                model = excluded.model,
                effort = excluded.effort,
                plan_effort = excluded.plan_effort,
                session_id = excluded.session_id,
                metadata_json = CASE
                    WHEN ? IS NOT NULL THEN excluded.metadata_json
                    ELSE workspaces.metadata_json
                END,
                updated_at = excluded.updated_at
            """,
            (
                workspace_key,
                chat_id,
                topic_id,
                resolved_mode,
                resolved_cwd,
                resolved_engine,
                model,
                effort,
                plan_effort,
                session_id,
                insert_meta,
                now,
                now,
                encoded_meta,
            ),
        )
        row = conn.execute(
            "SELECT * FROM workspaces WHERE workspace_key=?",
            (workspace_key,),
        ).fetchone()
    assert row is not None
    return dict(row)


def list_workspace_rows(
    db: StorageDB,
    chat_id: int | None = None,
    mode: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if chat_id is not None:
        clauses.append("chat_id=?")
        params.append(chat_id)
    if mode is not None:
        if mode not in VALID_WORKSPACE_MODES:
            raise ValueError(f"unsupported workspace mode: {mode!r}")
        clauses.append("mode=?")
        params.append(mode)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM workspaces{where} ORDER BY updated_at DESC, workspace_key ASC"
    with db.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def delete_workspace_row(db: StorageDB, workspace_key: str) -> bool:
    with db.transaction() as conn:
        cursor = conn.execute(
            "DELETE FROM workspaces WHERE workspace_key=?",
            (workspace_key,),
        )
        return cursor.rowcount > 0


def update_workspace_session_row(
    db: StorageDB,
    workspace_key: str,
    session_id: str | None,
) -> bool:
    with db.transaction() as conn:
        cursor = conn.execute(
            "UPDATE workspaces SET session_id=?, updated_at=? WHERE workspace_key=?",
            (session_id, int(time.time()), workspace_key),
        )
        return cursor.rowcount > 0


# ------------------------------------------------------------------
# DM per-cwd isolated session mappings
# ------------------------------------------------------------------


def get_dm_cwd_session_row(
    db: StorageDB,
    chat_id: int,
    engine: str,
    cwd: str,
) -> dict[str, Any] | None:
    resolved_engine = validate_engine(engine)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM dm_cwd_sessions WHERE chat_id=? AND engine=? AND cwd=?",
            (chat_id, resolved_engine, cwd or "/"),
        ).fetchone()
    return dict(row) if row is not None else None


def set_dm_cwd_session_row(
    db: StorageDB,
    chat_id: int,
    engine: str,
    cwd: str,
    session_id: str,
    *,
    model: str | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    resolved_engine = validate_engine(engine)
    resolved_cwd = cwd or "/"
    now = int(time.time())
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO dm_cwd_sessions(chat_id, engine, cwd, session_id, model, effort, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, engine, cwd) DO UPDATE SET
                session_id = excluded.session_id,
                model = COALESCE(excluded.model, dm_cwd_sessions.model),
                effort = COALESCE(excluded.effort, dm_cwd_sessions.effort),
                updated_at = excluded.updated_at
            """,
            (chat_id, resolved_engine, resolved_cwd, session_id, model, effort, now),
        )
        row = conn.execute(
            "SELECT * FROM dm_cwd_sessions WHERE chat_id=? AND engine=? AND cwd=?",
            (chat_id, resolved_engine, resolved_cwd),
        ).fetchone()
    assert row is not None
    return dict(row)


def list_dm_cwd_session_rows(
    db: StorageDB,
    chat_id: int,
    engine: str | None = None,
) -> list[dict[str, Any]]:
    with db.connect() as conn:
        if engine is not None:
            resolved_engine = validate_engine(engine)
            rows = conn.execute(
                """
                SELECT * FROM dm_cwd_sessions
                WHERE chat_id=? AND engine=?
                ORDER BY updated_at DESC, cwd ASC
                """,
                (chat_id, resolved_engine),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM dm_cwd_sessions
                WHERE chat_id=?
                ORDER BY updated_at DESC, engine ASC, cwd ASC
                """,
                (chat_id,),
            ).fetchall()
    return [dict(row) for row in rows]


def clear_dm_cwd_session_row(db: StorageDB, chat_id: int, engine: str, cwd: str) -> bool:
    resolved_engine = validate_engine(engine)
    with db.transaction() as conn:
        cursor = conn.execute(
            "DELETE FROM dm_cwd_sessions WHERE chat_id=? AND engine=? AND cwd=?",
            (chat_id, resolved_engine, cwd or "/"),
        )
        return cursor.rowcount > 0


# ------------------------------------------------------------------
# Legacy chats / thread_counters / codex_prompt_state
# ------------------------------------------------------------------


def ensure_chat_row(
    db: StorageDB,
    user_id: int,
    chat_id: int,
    *,
    model: str,
    reasoning_effort: str,
    plan_reasoning_effort: str,
    model_verified: bool,
    active_engine: str,
    claude_model: str,
    claude_effort: str,
    claude_verified: bool,
) -> None:
    now = int(time.time())
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO chats(
                chat_id, user_id, model, reasoning_effort, plan_reasoning_effort,
                model_verified, active_engine, claude_model, claude_effort,
                claude_verified, created_at, last_active_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                user_id = excluded.user_id,
                model_verified = CASE
                    WHEN chats.model IS NULL THEN excluded.model_verified
                    ELSE chats.model_verified
                END,
                model = COALESCE(chats.model, excluded.model),
                reasoning_effort = COALESCE(chats.reasoning_effort, excluded.reasoning_effort),
                plan_reasoning_effort = COALESCE(
                    chats.plan_reasoning_effort, excluded.plan_reasoning_effort
                ),
                claude_model = COALESCE(chats.claude_model, excluded.claude_model),
                claude_effort = COALESCE(chats.claude_effort, excluded.claude_effort),
                last_active_at = excluded.last_active_at
            """,
            (
                chat_id,
                user_id,
                model,
                reasoning_effort,
                plan_reasoning_effort,
                int(model_verified),
                active_engine,
                claude_model,
                claude_effort,
                int(claude_verified),
                now,
                now,
            ),
        )


def fetch_chat_settings_row(db: StorageDB, chat_id: int) -> dict[str, Any]:
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT model, reasoning_effort, plan_reasoning_effort, model_verified,
                   active_engine, claude_model, claude_effort, claude_verified
            FROM chats WHERE chat_id=?
            """,
            (chat_id,),
        ).fetchone()
    if row is None:
        raise KeyError(f"chat {chat_id} is not registered")
    return dict(row)


def update_chat_settings_row(
    db: StorageDB,
    chat_id: int,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    plan_reasoning_effort: str | None = None,
    model_verified: bool | None = None,
    active_engine: str | None = None,
    claude_model: str | None = None,
    claude_effort: str | None = None,
    claude_verified: bool | None = None,
) -> dict[str, Any]:
    assignments: list[str] = []
    values: list[Any] = []
    for column, value in (
        ("model", model),
        ("reasoning_effort", reasoning_effort),
        ("plan_reasoning_effort", plan_reasoning_effort),
        ("active_engine", active_engine),
        ("claude_model", claude_model),
        ("claude_effort", claude_effort),
    ):
        if value is not None:
            assignments.append(f"{column}=?")
            values.append(value)
    if model_verified is not None:
        assignments.append("model_verified=?")
        values.append(int(model_verified))
    if claude_verified is not None:
        assignments.append("claude_verified=?")
        values.append(int(claude_verified))
    if not assignments:
        return fetch_chat_settings_row(db, chat_id)
    assignments.append("last_active_at=?")
    values.extend((int(time.time()), chat_id))
    with db.transaction() as conn:
        cursor = conn.execute(
            f"UPDATE chats SET {','.join(assignments)} WHERE chat_id=?",
            values,
        )
        if cursor.rowcount != 1:
            raise KeyError(f"chat {chat_id} is not registered")
    return fetch_chat_settings_row(db, chat_id)


def get_engine_session_val(db: StorageDB, chat_id: int, engine: str) -> str | None:
    validate_engine(engine)
    column = "thread_id" if engine == "codex" else "claude_session_id"
    with db.connect() as conn:
        row = conn.execute(f"SELECT {column} FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
    return opt_str(row[column]) if row is not None else None


def set_engine_session_val(
    db: StorageDB,
    chat_id: int,
    engine: str,
    session_id: str | None,
) -> None:
    validate_engine(engine)
    column = "thread_id" if engine == "codex" else "claude_session_id"
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE chats SET {column}=?, last_active_at=? WHERE chat_id=?",
            (session_id, int(time.time()), chat_id),
        )


def get_claude_conversation_key_val(db: StorageDB, chat_id: int) -> str | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT claude_conversation_key FROM chats WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
    return opt_str(row["claude_conversation_key"]) if row is not None else None


def set_claude_conversation_key_val(db: StorageDB, chat_id: int, key: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chats SET claude_conversation_key=?, last_active_at=? WHERE chat_id=?",
            (key, int(time.time()), chat_id),
        )


def select_claude_session_rows(
    db: StorageDB,
    chat_id: int,
    session_id: str,
    baseline: int,
) -> None:
    now = int(time.time())
    with db.transaction() as conn:
        conn.execute(
            """
            UPDATE chats
            SET claude_session_id=?, claude_conversation_key=?, last_active_at=?
            WHERE chat_id=?
            """,
            (session_id, session_id, now, chat_id),
        )
        conn.execute(
            """
            INSERT INTO thread_counters(
                thread_id, chat_id, last_task_number, created_at, last_selected_at
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                last_selected_at = excluded.last_selected_at
            """,
            (session_id, chat_id, max(0, baseline), now, now),
        )


def get_thread_id_val(db: StorageDB, chat_id: int) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT thread_id FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
    return opt_str(row["thread_id"]) if row is not None else None


def set_thread_id_val(db: StorageDB, chat_id: int, thread_id: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chats SET thread_id=?, last_active_at=? WHERE chat_id=?",
            (thread_id, int(time.time()), chat_id),
        )


def get_workdir_val(db: StorageDB, chat_id: int, engine: str) -> str:
    if engine not in VALID_ENGINES:
        raise ValueError("invalid engine")
    column = f"{engine}_cwd"
    with db.connect() as conn:
        row = conn.execute(f"SELECT {column} FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
    return str(row[0] or "/") if row is not None else "/"


def set_workdir_val(db: StorageDB, chat_id: int, engine: str, path: str) -> None:
    if engine not in VALID_ENGINES:
        raise ValueError("invalid engine")
    column = f"{engine}_cwd"
    with db.transaction() as conn:
        conn.execute(f"UPDATE chats SET {column}=? WHERE chat_id=?", (path, chat_id))


def has_thread_counter_val(db: StorageDB, thread_id: str) -> bool:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM thread_counters WHERE thread_id=?",
            (thread_id,),
        ).fetchone()
    return row is not None


def register_thread_row(
    db: StorageDB,
    chat_id: int,
    thread_id: str,
    baseline: int = 0,
) -> None:
    now = int(time.time())
    safe_baseline = max(0, int(baseline))
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO thread_counters(
                thread_id, chat_id, last_task_number, created_at, last_selected_at
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                last_task_number = MAX(
                    thread_counters.last_task_number, excluded.last_task_number
                ),
                last_selected_at = excluded.last_selected_at
            """,
            (thread_id, chat_id, safe_baseline, now, now),
        )


def get_thread_task_number_val(db: StorageDB, thread_id: str) -> int:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT last_task_number FROM thread_counters WHERE thread_id=?",
            (thread_id,),
        ).fetchone()
    return int(row["last_task_number"]) if row is not None else 0


def get_codex_prompt_state_dict(db: StorageDB) -> dict[str, Any]:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT enabled, updated_at, length, sha256 FROM codex_prompt_state WHERE id=1"
        ).fetchone()
    if row is None:
        return {"enabled": 0, "updated_at": None, "length": 0, "sha256": ""}
    return dict(row)


def set_codex_prompt_state_row(
    db: StorageDB,
    *,
    enabled: bool,
    updated_at: int,
    length: int,
    sha256: str,
) -> None:
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO codex_prompt_state(id, enabled, updated_at, length, sha256)
            VALUES(1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at,
                length = excluded.length,
                sha256 = excluded.sha256
            """,
            (int(enabled), updated_at, length, sha256),
        )
