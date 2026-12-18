"""Upload batch and multi-attachment member persistence repository."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

from .db import StorageDB
from .sessions import make_dm_workspace_key


class BatchStore:
    """Repository for Telegram upload batches (``upload_batches`` & ``upload_members``)."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db
        self._processing: set[int] = set()

    @contextmanager
    def processing(self, batch_id: int) -> Iterator[bool]:
        """Coordinate workers on the gateway loop without holding SQLite across network I/O."""
        if batch_id in self._processing:
            yield False
            return
        self._processing.add(batch_id)
        try:
            yield True
        finally:
            self._processing.remove(batch_id)

    def recover_submitting(self) -> int:
        """Resume only uncommitted submissions. Never replay the contents of a task."""
        with self.db.transaction() as conn:
            # Older workers could overwrite the state after enqueue, or lose the link.
            # A v3.2 general-group batch could carry Telegram's missing thread id
            # while the committed task already used its workspace's topic zero.
            committed = conn.execute(
                """
                SELECT t.id, b.id FROM upload_batches b JOIN tasks t
                   ON t.chat_id=b.chat_id AND t.workspace_key IS b.workspace_key
                  AND (t.topic_id IS b.topic_id OR (
                      b.topic_id IS NULL AND t.topic_id=0 AND b.chat_id<0
                      AND b.workspace_key='topic:' || b.chat_id || ':0'
                  ))
                  AND (t.id=b.task_id OR (b.task_id IS NULL AND t.source_ref='batch:' || b.id))
                WHERE b.state IN ('SUBMITTING', 'SUBMIT', 'ERROR') AND t.status<>'RECEIVING'
                """
            ).fetchall()
            recovered = conn.executemany(
                "UPDATE upload_batches SET state='SUBMITTED', task_id=? WHERE id=?", committed
            ).rowcount
            # A pre-fix writer could append after the all-READY snapshot. Move those
            # messages before resuming an interrupted enqueue, even if no task exists yet.
            stranded = conn.execute(
                """
                SELECT * FROM upload_batches b
                WHERE b.state IN ('SUBMITTING', 'SUBMITTED')
                  AND EXISTS (SELECT 1 FROM upload_members WHERE batch_id=b.id AND state='PENDING')
                  AND (b.state='SUBMITTED' OR EXISTS (
                      SELECT 1 FROM upload_members WHERE batch_id=b.id AND state='READY'
                  ))
                """
            ).fetchall()
            for batch in stranded:
                new_id = self._insert_batch(
                    conn, batch["chat_id"], "manual", batch["group_id"], batch["workspace_key"], batch["topic_id"]
                )
                conn.execute(
                    "UPDATE upload_members SET batch_id=? WHERE batch_id=? AND state='PENDING'",
                    (new_id, batch["id"]),
                )
            interrupted = conn.execute(
                "SELECT id FROM upload_batches WHERE state='SUBMITTING' AND task_id IS NULL"
            ).fetchall()
            recovered += conn.executemany(
                "UPDATE upload_batches SET state='SUBMIT' WHERE id=?",
                [(b["id"],) for b in interrupted if b["id"] not in self._processing],
            ).rowcount
            # Repair only unfinished work, including any late members moved above.
            conn.execute(
                """
                UPDATE upload_batches SET topic_id=0
                WHERE chat_id<0 AND topic_id IS NULL AND workspace_key='topic:' || chat_id || ':0'
                  AND state IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING')
                """
            )
            return recovered

    async def arecover_submitting(self) -> int:
        return await self.db.run(self.recover_submitting)

    def pending_batches(self) -> list[dict[str, Any]]:
        """One read for all chats. The worker rechecks authorization before work."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM upload_batches WHERE state IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING') ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def open_batches(
        self,
        chat_id: int,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """List unfinished batches for commands, including submissions that are sealed for writes."""
        with self.db.connect() as conn:
            if workspace_key is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM upload_batches
                    WHERE chat_id=? AND workspace_key=?
                      AND state IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING')
                    ORDER BY id ASC
                    """,
                    (chat_id, workspace_key),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM upload_batches
                    WHERE chat_id=? AND state IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING')
                    ORDER BY id ASC
                    """,
                    (chat_id,),
                ).fetchall()
        return [dict(row) for row in rows]

    async def aopen_batches(
        self,
        chat_id: int,
        workspace_key: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self.db.run(self.open_batches, chat_id, workspace_key)

    @staticmethod
    def _insert_batch(
        conn: sqlite3.Connection, chat_id: int, mode: str, group_id: str | None,
        workspace_key: str | None, topic_id: int | None,
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO upload_batches(chat_id, mode, group_id, updated_at, workspace_key, topic_id)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (chat_id, mode, group_id, time.time(), workspace_key, topic_id),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def create_batch(
        self,
        chat_id: int,
        mode: str,
        group_id: str | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> dict[str, Any]:
        with self.db.transaction() as conn:
            batch_id = self._insert_batch(conn, chat_id, mode, group_id, workspace_key, topic_id)
            row = conn.execute(
                "SELECT * FROM upload_batches WHERE id=?",
                (batch_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    async def acreate_batch(
        self,
        chat_id: int,
        mode: str,
        group_id: str | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> dict[str, Any]:
        return await self.db.run(
            self.create_batch,
            chat_id,
            mode,
            group_id,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )

    def get_batch(self, batch_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM upload_batches WHERE id=?",
                (batch_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    async def aget_batch(self, batch_id: int) -> dict[str, Any] | None:
        return await self.db.run(self.get_batch, batch_id)

    def has_member(self, chat_id: int, message_id: int) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM upload_members WHERE chat_id=? AND message_id=? LIMIT 1",
                (chat_id, message_id),
            ).fetchone()
        return row is not None

    async def ahas_member(self, chat_id: int, message_id: int) -> bool:
        return await self.db.run(self.has_member, chat_id, message_id)

    def has_closed_group(self, chat_id: int, group_id: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM upload_batches
                WHERE chat_id=? AND group_id=?
                  AND state NOT IN ('OPEN', 'ERROR')
                LIMIT 1
                """,
                (chat_id, group_id),
            ).fetchone()
        return row is not None

    async def ahas_closed_group(self, chat_id: int, group_id: str) -> bool:
        return await self.db.run(self.has_closed_group, chat_id, group_id)

    def member_count(self, batch_id: int) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM upload_members WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
        return int(row["n"]) if row is not None else 0

    async def amember_count(self, batch_id: int) -> int:
        return await self.db.run(self.member_count, batch_id)

    @staticmethod
    def _insert_member(
        conn: sqlite3.Connection, chat_id: int, message_id: int, batch_id: int, message_json: str,
    ) -> bool:
        inserted = conn.execute(
            """
            INSERT INTO upload_members(chat_id, message_id, batch_id, message_json)
            SELECT chat_id, ?, id, ? FROM upload_batches
            WHERE id=? AND chat_id=? AND state IN ('OPEN', 'ERROR')
            ON CONFLICT(chat_id, message_id) DO NOTHING
            """,
            (message_id, message_json, batch_id, chat_id),
        )
        if inserted.rowcount != 1:
            return False
        conn.execute("UPDATE upload_batches SET updated_at=? WHERE id=?", (time.time(), batch_id))
        return True

    def stage_member(
        self, chat_id: int, message_id: int, message_json: str, *, batch_id: int | None,
        manual: bool, group_id: str | None, workspace_key: str, topic_id: int | None, limit: int,
    ) -> Literal["added", "duplicate", "full", "deferred"]:
        """Admit once, even if another worker sealed the selected batch in the meantime."""
        with self.db.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM upload_members WHERE chat_id=? AND message_id=?", (chat_id, message_id)
            ).fetchone():
                return "duplicate"
            deferred = False
            if batch_id is not None:
                current = conn.execute(
                    """
                    SELECT (SELECT COUNT(*) FROM upload_members WHERE batch_id=b.id) AS members
                    FROM upload_batches b WHERE id=? AND chat_id=? AND state IN ('OPEN','ERROR')
                      AND (workspace_key=? OR (workspace_key IS NULL AND topic_id IS NULL)) AND topic_id IS ?
                    """,
                    (batch_id, chat_id, workspace_key, topic_id),
                ).fetchone()
                if current is None:
                    deferred = True
                    batch_id = None
                elif current["members"] >= limit:
                    conn.execute("UPDATE upload_batches SET state='ERROR' WHERE id=?", (batch_id,))
                    return "full"
            if batch_id is None:
                mode = "manual" if manual or deferred else "auto"
                batch_id = self._insert_batch(conn, chat_id, mode, group_id, workspace_key, topic_id)
            if not self._insert_member(conn, chat_id, message_id, batch_id, message_json):
                raise RuntimeError("Could not persist upload batch member")
            return "deferred" if deferred else "added"

    def add_member(self, chat_id: int, message_id: int, batch_id: int, message_json: str) -> bool:
        with self.db.transaction() as conn:
            return self._insert_member(conn, chat_id, message_id, batch_id, message_json)

    async def aadd_member(
        self,
        chat_id: int,
        message_id: int,
        batch_id: int,
        message_json: str,
    ) -> bool:
        return await self.db.run(self.add_member, chat_id, message_id, batch_id, message_json)

    def list_members(self, batch_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM upload_members WHERE batch_id=? ORDER BY message_id ASC",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_members(self, batch_id: int) -> list[dict[str, Any]]:
        return await self.db.run(self.list_members, batch_id)

    def claim_submission(
        self, batch_id: int, quiet_seconds: float,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """Seal a ready snapshot in the same write transaction that checks membership."""
        with self.db.transaction() as conn:
            batch = conn.execute(
                "SELECT * FROM upload_batches WHERE id=? AND state IN ('OPEN','SUBMIT') AND task_id IS NULL",
                (batch_id,),
            ).fetchone()
            if batch is None:
                return None
            members = conn.execute(
                "SELECT * FROM upload_members WHERE batch_id=? ORDER BY message_id", (batch_id,)
            ).fetchall()
            if not members or any(m["state"] == "PENDING" for m in members):
                return None
            now = time.time()
            if any(m["state"] != "READY" for m in members):
                conn.execute("UPDATE upload_batches SET state='ERROR', updated_at=? WHERE id=?", (now, batch_id))
                return None
            if batch["state"] != "SUBMIT" and (batch["mode"] != "auto" or now - batch["updated_at"] < quiet_seconds):
                return None
            current = dict(batch)
            # The gateway accepts legacy DMs with a NULL key. TaskStore verifies the
            # canonical key against the batch in its own enqueue transaction.
            if current["workspace_key"] is None and current["topic_id"] is None:
                current["workspace_key"] = make_dm_workspace_key(current["chat_id"])
            conn.execute(
                "UPDATE upload_batches SET state='SUBMITTING', updated_at=?, workspace_key=? WHERE id=?",
                (now, current["workspace_key"], batch_id),
            )
            return current, [dict(m) for m in members]

    def finish_submission(
        self, batch_id: int, task_id: int | None, invalid: dict[int, str] | None = None,
    ) -> int | None:
        """A committed enqueue wins over a missing or failed callback response."""
        with self.db.transaction() as conn:
            batch = conn.execute("SELECT * FROM upload_batches WHERE id=?", (batch_id,)).fetchone()
            if batch is None:
                return None
            if batch["state"] == "SUBMITTED" and batch["task_id"] is not None:
                return int(batch["task_id"])
            if batch["state"] != "SUBMITTING":
                return None
            # TaskStore normally commits the link and SUBMITTED atomically. An adapter
            # may instead acknowledge a task without writing the link itself.
            linked = conn.execute(
                """
                SELECT id FROM tasks WHERE chat_id=? AND workspace_key IS ? AND topic_id IS ?
                  AND (source_ref=? OR id=?)
                """,
                (batch["chat_id"], batch["workspace_key"], batch["topic_id"], f"batch:{batch_id}", task_id),
            ).fetchone()
            if linked is not None:
                task_id = int(linked["id"])
            if task_id is None and invalid:
                conn.executemany(
                    "UPDATE upload_members SET state='FAILED', error=? WHERE batch_id=? AND message_id=?",
                    [(error, batch_id, mid) for mid, error in invalid.items()],
                )
            conn.execute(
                "UPDATE upload_batches SET state=?, task_id=?, updated_at=? WHERE id=?",
                ("SUBMITTED" if task_id is not None else "ERROR", linked["id"] if linked else None, time.time(), batch_id),
            )
            return task_id

    def update_member(
        self,
        chat_id: int,
        message_id: int,
        state: str,
        error: str | None,
        attachments_json: str | None,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE upload_members
                SET state=?, error=?, attachments_json=?
                WHERE chat_id=? AND message_id=? AND state='PENDING'
                  AND EXISTS (SELECT 1 FROM upload_batches WHERE id=upload_members.batch_id
                              AND state IN ('OPEN', 'ERROR', 'SUBMIT'))
                """,
                (state, error, attachments_json, chat_id, message_id),
            )

    async def aupdate_member(
        self,
        chat_id: int,
        message_id: int,
        state: str,
        error: str | None,
        attachments_json: str | None,
    ) -> None:
        await self.db.run(
            self.update_member,
            chat_id,
            message_id,
            state,
            error,
            attachments_json,
        )

    def set_batch_state(self, batch_id: int, state: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE upload_batches SET state=?, updated_at=? WHERE id=? AND state NOT IN ('SUBMITTED','CANCELLED')",
                (state, time.time(), batch_id),
            )

    async def aset_batch_state(self, batch_id: int, state: str) -> None:
        await self.db.run(self.set_batch_state, batch_id, state)

    def set_progress_id(self, batch_id: int, progress_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE upload_batches SET progress_id=? WHERE id=?",
                (progress_id, batch_id),
            )

    async def aset_progress_id(self, batch_id: int, progress_id: int) -> None:
        await self.db.run(self.set_progress_id, batch_id, progress_id)

    def set_batch_task(self, batch_id: int, task_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE upload_batches SET task_id=? WHERE id=?",
                (task_id, batch_id),
            )

    async def aset_batch_task(self, batch_id: int, task_id: int) -> None:
        await self.db.run(self.set_batch_task, batch_id, task_id)

    def cancel_batch(self, batch_id: int) -> bool:
        now = time.time()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT task_id FROM upload_batches WHERE id=? AND state IN ('OPEN', 'ERROR', 'SUBMIT')",
                (batch_id,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE upload_batches SET state='CANCELLED', updated_at=? WHERE id=?",
                (now, batch_id),
            )
            if row["task_id"] is not None:
                conn.execute(
                    """
                    UPDATE tasks SET status='CANCELLED', completed_at=?
                    WHERE id=? AND status IN ('RECEIVING', 'QUEUED')
                    """,
                    (int(now), int(row["task_id"])),
                )
        return True

    async def acancel_batch(self, batch_id: int) -> bool:
        return await self.db.run(self.cancel_batch, batch_id)

    def mark_submit_and_retry_failed(self, batch_id: int) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE upload_batches SET state='SUBMIT', updated_at=?
                WHERE id=? AND state IN ('OPEN','ERROR') AND task_id IS NULL
                  AND EXISTS (SELECT 1 FROM upload_members WHERE batch_id=upload_batches.id)
                """,
                (time.time(), batch_id),
            )
            if cursor.rowcount == 0:
                return False
            conn.execute(
                """
                UPDATE upload_members SET state='PENDING', error=NULL
                WHERE batch_id=? AND state='FAILED'
                """,
                (batch_id,),
            )
        return True

    async def amark_submit_and_retry_failed(self, batch_id: int) -> bool:
        return await self.db.run(self.mark_submit_and_retry_failed, batch_id)
