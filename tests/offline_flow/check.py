"""Validate durable state independently of the Gateway and its Python objects."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from . import api


def pristine(database: Path) -> bool:
    """No inbound message or job may predate the installed service's release gate."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return (db.execute("SELECT 1 FROM inbound_updates LIMIT 1").fetchone() is None
                and db.execute("SELECT 1 FROM tasks LIMIT 1").fetchone() is None
                and db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone() in (None, ("0",)))


def running(database: Path, *, tool: bool = False) -> bool:
    """The request must occur between the durable claim and completion."""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("""
            SELECT id, status, source_ref, text, started_at IS NOT NULL, completed_at, final_response FROM tasks
        """).fetchall()
        return rows == [(1, "RUNNING", f"telegram:{api.OWNER}:{api.UPDATE}", api.CHECK_PROMPT if tool else api.PROMPT, 1, None, None)]


def finished(database: Path) -> str:
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute("SELECT status FROM tasks WHERE reply_pending=0 AND completed_at IS NOT NULL").fetchone()
        return row[0] if row else ""


def valid(database: Path, workspace: Path, *, denied: bool = False, tool: bool = False) -> bool:
    """Require one causal chain with the original owner, source, model and directory."""
    terminal = "ERROR" if denied else "DONE"
    key = f"dm:{api.OWNER}"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            return False
        inbox = db.execute("SELECT update_id, state, payload, replayable, error FROM inbound_updates").fetchall()
        offset = db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone()
        if inbox != [(api.UPDATE, "DONE", None, 1, None)] or offset != (str(api.UPDATE + 1),):
            return False
        tasks = db.execute("""
            SELECT id, status, engine, user_id, chat_id, workspace_key, cwd, kind, source_ref, text, model,
                   reply_pending, final_response, error IS NOT NULL, topic_id, length(endpoint_ref) > 0,
                   created_at <= started_at AND started_at <= completed_at
            FROM tasks
        """).fetchall()
        if tasks != [(1, terminal, "codex", api.OWNER, api.OWNER, key, str(workspace), "task",
                     f"telegram:{api.OWNER}:{api.UPDATE}", api.CHECK_PROMPT if tool else api.PROMPT, api.MODEL, 0,
                     None if denied else (api.CHECK_FINAL if tool else api.FINAL), int(denied), None, 1, 1)]:
            return False
        events = db.execute("SELECT kind FROM events WHERE task_id=1").fetchall()
        tools = [row[0] for row in db.execute("SELECT summary FROM events WHERE task_id=1 AND kind='TOOL' ORDER BY id")]
        if tool:
            if (denied or len(tools) != 2 or any("python3 -I -B checks.py" not in item for item in tools)
                    or "(exit " in tools[0] or not tools[1].endswith("(exit 0)")):
                return False
        elif tools:
            return False
        if events.count((terminal,)) != 1 or any(kind in {"SUBAGENT", "REPLY_PENDING", "REPLY_BLOCKED"}
                                                  for kind, in events):
            return False
        if denied:
            return db.execute("SELECT 1 FROM events WHERE kind='ENGINE_START_ERROR'").fetchone() is not None
        if db.execute("SELECT 1 FROM events WHERE kind IN ('ERROR','ENGINE_START_ERROR')").fetchone():
            return False
        sessions = db.execute("""
            SELECT w.workspace_key, w.engine, w.model, w.cwd
            FROM workspaces w JOIN dm_cwd_sessions s USING (chat_id, engine, cwd, session_id)
            WHERE w.mode='dm' AND w.topic_id IS NULL AND length(w.session_id)>0 AND w.chat_id=?
        """, (api.OWNER,)).fetchall()
        return sessions == [(key, "codex", api.MODEL, str(workspace))]
