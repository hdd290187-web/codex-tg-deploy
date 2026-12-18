"""Workspace-aware task queue and gateway audit event repository."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ..i18n import t
from .db import StorageDB
from .sessions import ChatSettingsRecord

_VALID_ENGINES: frozenset[str] = frozenset({"codex", "claude"})


def decode_task_attachments(raw: str) -> list[dict[str, Any]]:
    error = t("runtime.invalid_attachments")
    try:
        items = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(error) from exc
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip()
        for item in items
    ):
        raise ValueError(error)
    return items


def _settings_from_row(row: sqlite3.Row) -> ChatSettingsRecord:
    reasoning = str(row["reasoning_effort"] or "medium")
    return ChatSettingsRecord(
        model=str(row["model"] or "default"),
        reasoning_effort=reasoning,
        plan_reasoning_effort=str(row["plan_reasoning_effort"] or reasoning),
        model_verified=bool(row["model_verified"]),
        active_engine=str(row["active_engine"] or "codex"),
        claude_model=str(row["claude_model"] or "sonnet"),
        claude_effort=str(row["claude_effort"] or "high"),
        claude_verified=bool(row["claude_verified"]),
    )


class TaskStore:
    """Repository for task enqueueing, workspace-isolated claiming, and event logs."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    def enqueue(
        self,
        user_id: int,
        chat_id: int,
        thread_id: str,
        text: str,
        attachments: list[dict[str, str]],
        settings: ChatSettingsRecord | None = None,
        engine: str | None = None,
        session_id: str | None = None,
        endpoint_ref: str | None = None,
        codex_prompt_ref: str | None = None,
        cwd: str | None = None,
        kind: str = "task",
        status: str = "QUEUED",
        source_ref: str | None = None,
        batch_id: int | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
        goal_spec_json: str | None = None,
    ) -> tuple[int, int, int]:
        with self.db.transaction() as conn:
            batch = None
            if batch_id is not None:
                batch = conn.execute(
                    "SELECT state, task_id, chat_id, workspace_key, topic_id FROM upload_batches WHERE id=?", (batch_id,)
                ).fetchone()
                if (batch is None or batch["chat_id"] != chat_id or batch["workspace_key"] != workspace_key
                        or batch["topic_id"] != topic_id or batch["state"] not in {"SUBMITTING", "SUBMIT", "OPEN", "SUBMITTED"}):
                    raise ValueError(t("runtime.bad_batch"))
            if source_ref:
                prior = conn.execute(
                    "SELECT id, thread_task_number, user_id, chat_id, workspace_key, topic_id FROM tasks WHERE source_ref=?",
                    (source_ref,),
                ).fetchone()
                if prior is not None:
                    if (prior["user_id"] != user_id or prior["chat_id"] != chat_id or prior["workspace_key"] != workspace_key
                            or prior["topic_id"] != topic_id):
                        raise ValueError(t("runtime.wrong_topic"))
                    prior_id = int(prior["id"])
                    if batch is not None and batch["task_id"] != prior_id:
                        raise ValueError(t("runtime.bad_batch"))
                    return prior_id, 0, int(prior["thread_task_number"] or 0)
            if batch is not None and (batch["state"] == "SUBMITTED" or batch["task_id"] is not None):
                raise ValueError(t("runtime.bad_batch"))

            resolved_settings = settings
            if resolved_settings is None:
                chat_row = conn.execute(
                    """
                    SELECT model, reasoning_effort, plan_reasoning_effort, model_verified,
                           active_engine, claude_model, claude_effort, claude_verified
                    FROM chats WHERE chat_id=?
                    """,
                    (chat_id,),
                ).fetchone()
                if chat_row is None:
                    raise KeyError(f"chat {chat_id} is not registered")
                resolved_settings = _settings_from_row(chat_row)

            now = int(time.time())
            resolved_engine = engine or resolved_settings.active_engine
            if resolved_engine not in _VALID_ENGINES:
                raise ValueError("unsupported engine")

            if cwd:
                resolved_cwd = cwd
            else:
                cwd_col = f"{resolved_engine}_cwd"
                cwd_row = conn.execute(
                    f"SELECT {cwd_col} FROM chats WHERE chat_id=?",
                    (chat_id,),
                ).fetchone()
                resolved_cwd = str(cwd_row[0] or "/") if cwd_row is not None else "/"

            task_effort = (
                resolved_settings.claude_effort
                if resolved_engine == "claude"
                else resolved_settings.reasoning_effort
            )
            task_model = (
                resolved_settings.claude_model
                if resolved_engine == "claude"
                else resolved_settings.model
            )

            conn.execute(
                """
                INSERT INTO thread_counters(
                    thread_id, chat_id, last_task_number, created_at, last_selected_at
                ) VALUES(?, ?, 0, ?, ?)
                ON CONFLICT(thread_id) DO NOTHING
                """,
                (thread_id, chat_id, now, now),
            )
            conn.execute(
                """
                UPDATE thread_counters
                SET last_task_number = last_task_number + 1, last_selected_at = ?
                WHERE thread_id = ?
                """,
                (now, thread_id),
            )
            counter_row = conn.execute(
                "SELECT last_task_number FROM thread_counters WHERE thread_id=?",
                (thread_id,),
            ).fetchone()
            assert counter_row is not None
            thread_number = int(counter_row["last_task_number"])

            cursor = conn.execute(
                """
                INSERT INTO tasks(
                    chat_id, user_id, thread_id, thread_task_number, model,
                    reasoning_effort, plan_reasoning_effort, engine, session_id,
                    effort, endpoint_ref, codex_prompt_ref, text, attachments_json,
                    status, created_at, cwd, kind, source_ref, workspace_key, topic_id, goal_spec_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    user_id,
                    thread_id,
                    thread_number,
                    task_model,
                    task_effort,
                    resolved_settings.plan_reasoning_effort,
                    resolved_engine,
                    session_id,
                    task_effort,
                    endpoint_ref,
                    codex_prompt_ref,
                    text,
                    json.dumps(attachments),
                    status,
                    now,
                    resolved_cwd,
                    kind,
                    source_ref,
                    workspace_key,
                    topic_id,
                    goal_spec_json,
                ),
            )
            assert cursor.lastrowid is not None
            task_id = int(cursor.lastrowid)

            if workspace_key is not None:
                pos_row = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM tasks
                    WHERE status='QUEUED' AND workspace_key=? AND id<=?
                    """,
                    (workspace_key, task_id),
                ).fetchone()
            else:
                pos_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE status='QUEUED' AND id<=?",
                    (task_id,),
                ).fetchone()
            assert pos_row is not None
            position = int(pos_row["n"])

            if batch_id is not None:
                conn.execute(
                    "UPDATE upload_batches SET task_id=?, state='SUBMITTED' WHERE id=?",
                    (task_id, batch_id),
                )

        return task_id, position, thread_number

    async def aenqueue(
        self,
        user_id: int,
        chat_id: int,
        thread_id: str,
        text: str,
        attachments: list[dict[str, str]],
        settings: ChatSettingsRecord | None = None,
        engine: str | None = None,
        session_id: str | None = None,
        endpoint_ref: str | None = None,
        codex_prompt_ref: str | None = None,
        cwd: str | None = None,
        kind: str = "task",
        status: str = "QUEUED",
        source_ref: str | None = None,
        batch_id: int | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
        goal_spec_json: str | None = None,
    ) -> tuple[int, int, int]:
        return await self.db.run(
            self.enqueue,
            user_id,
            chat_id,
            thread_id,
            text,
            attachments,
            settings,
            engine,
            session_id,
            endpoint_ref,
            codex_prompt_ref,
            cwd,
            kind,
            status,
            source_ref,
            batch_id,
            workspace_key=workspace_key,
            topic_id=topic_id,
            goal_spec_json=goal_spec_json,
        )

    def claim_next(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        """Atomically claim the next runnable task.

        - When ``workspace_key`` is given, at most one task may be active
          (``RUNNING``/``STOPPING``) in that workspace at a time.
        - When ``workspace_key`` is ``None``, selects the oldest ``QUEUED`` task
          whose lane (same ``workspace_key``, or ``NULL`` for legacy single-lane
          tasks) has neither an active task nor an earlier ``RECEIVING`` task.
        """
        with self.db.transaction() as conn:
            if workspace_key is not None:
                busy = conn.execute(
                    """
                    SELECT 1 FROM tasks
                    WHERE workspace_key=? AND status IN ('RUNNING', 'STOPPING')
                    LIMIT 1
                    """,
                    (workspace_key,),
                ).fetchone()
                if busy is not None:
                    return None
                row = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE workspace_key=? AND status IN ('QUEUED', 'RECEIVING')
                    ORDER BY id ASC LIMIT 1
                    """,
                    (workspace_key,),
                ).fetchone()
                if row is None or str(row["status"]) == "RECEIVING":
                    return None
            else:
                row = conn.execute(
                    """
                    SELECT * FROM tasks t
                    WHERE t.status = 'QUEUED'
                      AND NOT EXISTS (
                          SELECT 1 FROM tasks active
                          WHERE active.status IN ('RUNNING', 'STOPPING')
                            AND (
                                (t.workspace_key IS NULL AND active.workspace_key IS NULL)
                                OR (t.workspace_key IS NOT NULL AND active.workspace_key = t.workspace_key)
                            )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM tasks recv
                          WHERE recv.status = 'RECEIVING'
                            AND recv.id < t.id
                            AND (
                                (t.workspace_key IS NULL AND recv.workspace_key IS NULL)
                                OR (t.workspace_key IS NOT NULL AND recv.workspace_key = t.workspace_key)
                            )
                      )
                    ORDER BY t.id ASC LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    return None

            started_at = int(time.time())
            try:
                attachments = decode_task_attachments(row["attachments_json"])
            except ValueError as exc:
                # Rolling back this row would crash every later claim for the same workspace.
                conn.execute(
                    "UPDATE tasks SET status='ERROR', completed_at=?, error=?, reply_pending=1 WHERE id=?",
                    (started_at, str(exc), row["id"]),
                )
                return None
            conn.execute(
                "UPDATE tasks SET status='RUNNING', started_at=? WHERE id=?",
                (started_at, int(row["id"])),
            )
            result: dict[str, Any] = dict(row)
            result["status"] = "RUNNING"
            result["started_at"] = started_at
            del result["attachments_json"]
            result["attachments"] = attachments
            return result

    async def aclaim_next(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        return await self.db.run(self.claim_next, workspace_key)

    def active(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            if workspace_key is not None:
                row = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE workspace_key=? AND status IN ('RUNNING', 'STOPPING')
                    ORDER BY id DESC LIMIT 1
                    """,
                    (workspace_key,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE status IN ('RUNNING', 'STOPPING')
                    ORDER BY id DESC LIMIT 1
                    """
                ).fetchone()
        return dict(row) if row is not None else None

    async def aactive(self, workspace_key: str | None = None) -> dict[str, Any] | None:
        return await self.db.run(self.active, workspace_key)

    def list_active(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('RUNNING', 'STOPPING') ORDER BY id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_active(self) -> list[dict[str, Any]]:
        return await self.db.run(self.list_active)

    def set_stopping(self, task_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status='STOPPING' WHERE id=? AND status='RUNNING'",
                (task_id,),
            )

    async def aset_stopping(self, task_id: int) -> None:
        await self.db.run(self.set_stopping, task_id)

    def complete(self, task_id: int, response: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE tasks SET status='DONE', completed_at=?, final_response=?, reply_pending=1
                   WHERE id=? AND status NOT IN ('DONE','INTERRUPTED','ERROR','CANCELLED')""",
                (int(time.time()), response[-20000:], task_id),
            )

    async def acomplete(self, task_id: int, response: str) -> None:
        await self.db.run(self.complete, task_id, response)

    def fail(self, task_id: int, error: str, *, interrupted: bool = False) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE tasks SET status=?, completed_at=?, error=?, reply_pending=1
                   WHERE id=? AND status NOT IN ('DONE','INTERRUPTED','ERROR','CANCELLED')""",
                (
                    "INTERRUPTED" if interrupted else "ERROR",
                    int(time.time()),
                    error[:2000],
                    task_id,
                ),
            )

    async def afail(self, task_id: int, error: str, *, interrupted: bool = False) -> None:
        await self.db.run(self.fail, task_id, error, interrupted=interrupted)

    def recover_interrupted(self) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status='INTERRUPTED',
                    reply_pending=1,
                    completed_at=?,
                    error='Gateway or server restarted; task was not retried.'
                WHERE status IN ('RUNNING', 'STOPPING')
                """,
                (int(time.time()),),
            )
            return max(0, cursor.rowcount)

    async def arecover_interrupted(self) -> int:
        return await self.db.run(self.recover_interrupted)

    def pending_workspaces(self) -> list[str]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT workspace_key FROM tasks WHERE status='QUEUED' AND workspace_key IS NOT NULL"
            ).fetchall()
        return [str(row["workspace_key"]) for row in rows]

    def pending_replies(self, *, after_id: int = 0) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """SELECT id, user_id, chat_id, topic_id, workspace_key, status, final_response, error
                   FROM tasks WHERE reply_pending=1 AND id>? ORDER BY id LIMIT 20""",
                (after_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def acknowledge_reply(self, task_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE tasks SET reply_pending=0 WHERE id=?", (task_id,))

    async def aacknowledge_reply(self, task_id: int) -> None:
        await self.db.run(self.acknowledge_reply, task_id)

    def queue_count(self, workspace_key: str | None = None) -> int:
        with self.db.connect() as conn:
            if workspace_key is not None:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE status='QUEUED' AND workspace_key=?",
                    (workspace_key,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE status='QUEUED'").fetchone()
        return int(row["n"]) if row is not None else 0

    async def aqueue_count(self, workspace_key: str | None = None) -> int:
        return await self.db.run(self.queue_count, workspace_key)

    def queued_tasks(
        self,
        limit: int = 10,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if workspace_key is not None:
                rows = conn.execute(
                    """
                    SELECT id, thread_id, thread_task_number, text, created_at,
                           workspace_key, topic_id
                    FROM tasks
                    WHERE status='QUEUED' AND workspace_key=?
                    ORDER BY id ASC LIMIT ?
                    """,
                    (workspace_key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, thread_id, thread_task_number, text, created_at,
                           workspace_key, topic_id
                    FROM tasks
                    WHERE status='QUEUED'
                    ORDER BY id ASC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    async def aqueued_tasks(
        self,
        limit: int = 10,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self.db.run(self.queued_tasks, limit, workspace_key)

    def clear_queue(self, workspace_key: str | None = None) -> int:
        now = int(time.time())
        with self.db.transaction() as conn:
            if workspace_key is not None:
                cursor = conn.execute(
                    """
                    UPDATE tasks SET status='CANCELLED', completed_at=?
                    WHERE status='QUEUED' AND workspace_key=?
                    """,
                    (now, workspace_key),
                )
            else:
                cursor = conn.execute(
                    "UPDATE tasks SET status='CANCELLED', completed_at=? WHERE status='QUEUED'",
                    (now,),
                )
            return max(0, cursor.rowcount)

    async def aclear_queue(self, workspace_key: str | None = None) -> int:
        return await self.db.run(self.clear_queue, workspace_key)

    def task(self, task_id: int, chat_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND chat_id=?",
                (task_id, chat_id),
            ).fetchone()
        return dict(row) if row is not None else None

    async def atask(self, task_id: int, chat_id: int) -> dict[str, Any] | None:
        return await self.db.run(self.task, task_id, chat_id)

    def task_history(self, chat_id: int, limit: int = 8, workspace_key: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       (SELECT COUNT(*) FROM artifacts a WHERE a.task_id=t.id) AS files,
                       (SELECT COUNT(*) FROM artifacts a WHERE a.task_id=t.id AND a.status='DELIVERED') AS delivered
                FROM tasks t
                WHERE t.chat_id=? AND (? IS NULL OR t.workspace_key=?)
                ORDER BY id DESC LIMIT ?
                """,
                (chat_id, workspace_key, workspace_key, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    async def atask_history(self, chat_id: int, limit: int = 8, workspace_key: str | None = None) -> list[dict[str, Any]]:
        return await self.db.run(self.task_history, chat_id, limit, workspace_key)

    def add_event(self, kind: str, summary: str, task_id: int | None = None) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO events(task_id, kind, summary, created_at) VALUES(?, ?, ?, ?)",
                (task_id, kind[:40], summary[:1000], int(time.time())),
            )

    async def aadd_event(self, kind: str, summary: str, task_id: int | None = None) -> None:
        await self.db.run(self.add_event, kind, summary, task_id)

    def recent_events(self, limit: int = 12) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT task_id, kind, summary, created_at FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    async def arecent_events(self, limit: int = 12) -> list[dict[str, Any]]:
        return await self.db.run(self.recent_events, limit)

    def recent_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, thread_id, thread_task_number, text, status,
                       created_at, started_at, completed_at, error
                FROM tasks ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    async def arecent_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.run(self.recent_tasks, limit)

    def last_task(self) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, thread_id, thread_task_number, text, status,
                       created_at, started_at, completed_at, error
                FROM tasks ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        return dict(row) if row is not None else None

    async def alast_task(self) -> dict[str, Any] | None:
        return await self.db.run(self.last_task)

    def set_task_directory(self, task_id: int, path: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE tasks SET output_dir=? WHERE id=?", (path, task_id))

    async def aset_task_directory(self, task_id: int, path: str) -> None:
        await self.db.run(self.set_task_directory, task_id, path)

    def uncollected_outputs(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, chat_id, output_dir FROM tasks
                WHERE status='DONE' AND output_dir IS NOT NULL AND files_collected=0
                ORDER BY id ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    async def auncollected_outputs(self) -> list[dict[str, Any]]:
        return await self.db.run(self.uncollected_outputs)

    def mark_files_collected(self, task_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE tasks SET files_collected=1 WHERE id=?", (task_id,))

    async def amark_files_collected(self, task_id: int) -> None:
        await self.db.run(self.mark_files_collected, task_id)

    def codex_prompt_references(self) -> set[str]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT codex_prompt_ref FROM tasks
                WHERE status IN ('QUEUED', 'RUNNING', 'STOPPING')
                  AND codex_prompt_ref IS NOT NULL
                """
            ).fetchall()
        return {str(row[0]) for row in rows if row[0]}

    async def acodex_prompt_references(self) -> set[str]:
        return await self.db.run(self.codex_prompt_references)
