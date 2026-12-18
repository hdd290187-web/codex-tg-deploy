"""Durable Telegram inbound update queue repository.

Admission of ordinary messages may be replayed on crash recovery, while
side-effect commands (``replayable=False``) are strictly quarantined as
``UNCERTAIN`` so they are never silently executed twice.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .db import StorageDB

InboxBatchItem = tuple[int, bytes | None, bool]


@dataclass(frozen=True, slots=True)
class InboundUpdateRecord:
    """Persisted encrypted Telegram update entry in ``inbound_updates``."""

    update_id: int
    payload: bytes | None
    state: str
    replayable: bool
    created_at: int
    error: str | None = None


def _row_to_record(row: sqlite3.Row) -> InboundUpdateRecord:
    raw_payload = row["payload"]
    payload: bytes | None = bytes(raw_payload) if raw_payload is not None else None
    raw_error = row["error"]
    error: str | None = str(raw_error) if raw_error is not None else None
    return InboundUpdateRecord(
        update_id=int(row["update_id"]),
        payload=payload,
        state=str(row["state"]),
        replayable=bool(row["replayable"]),
        created_at=int(row["created_at"]),
        error=error,
    )


class InboxStore:
    """Repository for durable Telegram update ingestion and crash recovery."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    def recover_processing(self) -> int:
        """Recover updates left in ``PROCESSING`` after an unclean restart.

        Only ``replayable=1`` rows return to ``RECEIVED``; non-replayable
        side-effect commands transition to ``UNCERTAIN`` and require manual review.
        """
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_updates
                SET state = CASE WHEN replayable = 1 THEN 'RECEIVED' ELSE 'UNCERTAIN' END
                WHERE state = 'PROCESSING'
                """
            )
            return max(0, cursor.rowcount)

    async def arecover_processing(self) -> int:
        return await self.db.run(self.recover_processing)

    def enqueue_batch(
        self,
        items: Sequence[InboxBatchItem],
        next_offset: int | None,
    ) -> int:
        """Atomically persist a poll batch and monotonically advance ``telegram_offset``.

        Each tuple in ``items`` is ``(update_id, encrypted_payload, allowed)``.
        Unauthorized updates (``allowed=False``) are recorded immediately as
        ``DONE`` with ``payload=NULL`` so they are never dispatched.
        """
        now = int(time.time())
        inserted = 0
        with self.db.transaction() as conn:
            for update_id, payload, allowed in items:
                state = "RECEIVED" if allowed else "DONE"
                stored_payload = payload if allowed else None
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO inbound_updates(
                        update_id, payload, state, replayable, created_at, error
                    ) VALUES(?, ?, ?, 0, ?, NULL)
                    """,
                    (int(update_id), stored_payload, state, now),
                )
                if cursor.rowcount > 0:
                    inserted += cursor.rowcount
            if next_offset is not None:
                conn.execute(
                    """
                    INSERT INTO meta(key, value) VALUES('telegram_offset', ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = CAST(
                            MAX(CAST(meta.value AS INTEGER), CAST(excluded.value AS INTEGER))
                            AS TEXT
                        )
                    """,
                    (str(int(next_offset)),),
                )
        return inserted

    async def aenqueue_batch(
        self,
        items: Sequence[InboxBatchItem],
        next_offset: int | None,
    ) -> int:
        return await self.db.run(self.enqueue_batch, items, next_offset)

    def get_update(self, update_id: int) -> InboundUpdateRecord | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT update_id, payload, state, replayable, created_at, error
                FROM inbound_updates WHERE update_id=?
                """,
                (update_id,),
            ).fetchone()
        return _row_to_record(row) if row is not None else None

    async def aget_update(self, update_id: int) -> InboundUpdateRecord | None:
        return await self.db.run(self.get_update, update_id)

    def next_received(self) -> InboundUpdateRecord | None:
        with self.db.connect() as conn:
            row = conn.execute(
                """
                SELECT update_id, payload, state, replayable, created_at, error
                FROM inbound_updates
                WHERE state = 'RECEIVED'
                ORDER BY update_id ASC LIMIT 1
                """
            ).fetchone()
        return _row_to_record(row) if row is not None else None

    async def anext_received(self) -> InboundUpdateRecord | None:
        return await self.db.run(self.next_received)

    def mark_processing(self, update_id: int, *, replayable: bool) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_updates
                SET state='PROCESSING', replayable=?
                WHERE update_id=? AND state='RECEIVED'
                """,
                (int(replayable), update_id),
            )
            return cursor.rowcount > 0

    async def amark_processing(self, update_id: int, *, replayable: bool) -> bool:
        return await self.db.run(self.mark_processing, update_id, replayable=replayable)

    def mark_done(self, update_id: int) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_updates
                SET state='DONE', payload=NULL, error=NULL
                WHERE update_id=?
                """,
                (update_id,),
            )
            return cursor.rowcount > 0

    async def amark_done(self, update_id: int) -> bool:
        return await self.db.run(self.mark_done, update_id)

    def mark_uncertain(self, update_id: int, error: str) -> bool:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_updates
                SET state='UNCERTAIN', error=?
                WHERE update_id=?
                """,
                (error[:500], update_id),
            )
            return cursor.rowcount > 0

    async def amark_uncertain(self, update_id: int, error: str) -> bool:
        return await self.db.run(self.mark_uncertain, update_id, error)

    def summary(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT update_id, state, error, replayable
                FROM inbound_updates
                WHERE state != 'DONE'
                ORDER BY update_id ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    async def asummary(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self.db.run(self.summary, limit)

    def retry_replayable(self, update_id: int) -> int:
        """Re-queue an ``UNCERTAIN`` update only when marked ``replayable=1``."""
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_updates
                SET state='RECEIVED', error=NULL
                WHERE update_id=? AND state='UNCERTAIN' AND replayable=1
                """,
                (update_id,),
            )
            return max(0, cursor.rowcount)

    async def aretry_replayable(self, update_id: int) -> int:
        return await self.db.run(self.retry_replayable, update_id)

    def get_offset(self) -> int:
        raw = self.db.get_meta("telegram_offset", "0")
        try:
            return int(raw)
        except ValueError:
            return 0

    async def aget_offset(self) -> int:
        return await self.db.run(self.get_offset)
