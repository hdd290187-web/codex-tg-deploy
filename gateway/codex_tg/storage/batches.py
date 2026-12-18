"""Upload batch and multi-attachment member persistence repository."""
from __future__ import annotations

import time
from typing import Any

from .db import StorageDB


class BatchStore:
    """Repository for Telegram upload batches (``upload_batches`` & ``upload_members``)."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    def recover_submitting(self) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE upload_batches SET state='SUBMIT' WHERE state='SUBMITTING'"
            )
            return max(0, cursor.rowcount)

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
            cursor = conn.execute(
                """
                INSERT INTO upload_batches(
                    task_id, chat_id, mode, group_id, updated_at, workspace_key, topic_id
                ) VALUES(NULL, ?, ?, ?, ?, ?, ?)
                """,
                (chat_id, mode, group_id, time.time(), workspace_key, topic_id),
            )
            assert cursor.lastrowid is not None
            row = conn.execute(
                "SELECT * FROM upload_batches WHERE id=?",
                (int(cursor.lastrowid),),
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
                  AND state NOT IN ('OPEN', 'ERROR', 'SUBMIT', 'SUBMITTING')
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

    def add_member(
        self,
        chat_id: int,
        message_id: int,
        batch_id: int,
        message_json: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO upload_members(chat_id, message_id, batch_id, message_json)
                VALUES(?, ?, ?, ?)
                """,
                (chat_id, message_id, batch_id, message_json),
            )
            conn.execute(
                "UPDATE upload_batches SET updated_at=? WHERE id=?",
                (time.time(), batch_id),
            )

    async def aadd_member(
        self,
        chat_id: int,
        message_id: int,
        batch_id: int,
        message_json: str,
    ) -> None:
        await self.db.run(self.add_member, chat_id, message_id, batch_id, message_json)

    def list_members(self, batch_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM upload_members WHERE batch_id=? ORDER BY message_id ASC",
                (batch_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_members(self, batch_id: int) -> list[dict[str, Any]]:
        return await self.db.run(self.list_members, batch_id)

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
                WHERE chat_id=? AND message_id=?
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
                "UPDATE upload_batches SET state=?, updated_at=? WHERE id=?",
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
                "SELECT task_id FROM upload_batches WHERE id=?",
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
                "UPDATE upload_batches SET state='SUBMIT', updated_at=? WHERE id=?",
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
