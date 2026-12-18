"""Artifact vault and chunked Telegram file delivery persistence repository."""
from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from ..i18n import t
from .db import StorageDB


class ArtifactStore:
    """Repository for outgoing file artifacts and delivery parts."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    def add_artifact(
        self,
        task_id: int | None,
        chat_id: int,
        name: str,
        source_path: str,
        stored_path: str,
        size: int,
        sha256: str,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO artifacts(
                    task_id, chat_id, name, source_path, stored_path, size,
                    sha256, created_at, workspace_key, topic_id
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    chat_id,
                    name,
                    source_path,
                    stored_path,
                    size,
                    sha256,
                    int(time.time()),
                    workspace_key,
                    topic_id,
                ),
            )
            if cursor.rowcount == 0:
                existing = conn.execute(
                    """
                    SELECT id FROM artifacts
                    WHERE task_id IS ? AND source_path=? AND sha256=?
                    ORDER BY id ASC LIMIT 1
                    """,
                    (task_id, source_path, sha256),
                ).fetchone()
                assert existing is not None
                return int(existing[0])
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    async def aadd_artifact(
        self,
        task_id: int | None,
        chat_id: int,
        name: str,
        source_path: str,
        stored_path: str,
        size: int,
        sha256: str,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int:
        return await self.db.run(
            self.add_artifact,
            task_id,
            chat_id,
            name,
            source_path,
            stored_path,
            size,
            sha256,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )

    def get_artifact(self, artifact_id: int, chat_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id=? AND chat_id=?",
                (artifact_id, chat_id),
            ).fetchone()
        return dict(row) if row is not None else None

    async def aget_artifact(self, artifact_id: int, chat_id: int) -> dict[str, Any] | None:
        return await self.db.run(self.get_artifact, artifact_id, chat_id)

    def list_artifacts(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                (chat_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_artifacts(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.run(self.list_artifacts, chat_id, limit)

    def list_task_artifacts(self, task_id: int, chat_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE task_id=? AND chat_id=? ORDER BY id ASC",
                (task_id, chat_id),
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_task_artifacts(self, task_id: int, chat_id: int) -> list[dict[str, Any]]:
        return await self.db.run(self.list_task_artifacts, task_id, chat_id)

    def claim_artifact(self, chat_id: int | None = None) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            if chat_id is not None:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE status='READY' AND chat_id=? ORDER BY id ASC LIMIT 1",
                    (chat_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE status='READY' ORDER BY id ASC LIMIT 1"
                ).fetchone()
            if row is None:
                return None
            cursor = conn.execute(
                "UPDATE artifacts SET status='SENDING', error=NULL WHERE id=?",
                (int(row["id"]),),
            )
            if cursor.rowcount != 1:
                return None
            result: dict[str, Any] = dict(row)
            result["status"] = "SENDING"
            result["error"] = None
            return result

    async def aclaim_artifact(self, chat_id: int | None = None) -> dict[str, Any] | None:
        return await self.db.run(self.claim_artifact, chat_id)

    def set_state(
        self,
        artifact_id: int,
        status: str,
        error: str | None = None,
    ) -> None:
        delivered_at = int(time.time()) if status == "DELIVERED" else None
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE artifacts SET status=?, error=?, delivered_at=? WHERE id=?",
                (status, error, delivered_at, artifact_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Artifact state was not recorded")

    def record_delivery_issue(self, artifact_id: int, error: str, *, uncertain: bool) -> bool:
        """Do not downgrade a committed delivery if the caller saw a late write error."""
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE artifacts SET status=?, error=?, delivered_at=NULL
                WHERE id=? AND status='SENDING'
                """,
                ("UNKNOWN" if uncertain else "FAILED", error, artifact_id),
            )
            if cursor.rowcount == 1:
                return True
            if conn.execute("SELECT 1 FROM artifacts WHERE id=? AND status='SENDING'", (artifact_id,)).fetchone():
                raise RuntimeError("Artifact state was not recorded")
            return False

    async def aset_state(
        self,
        artifact_id: int,
        status: str,
        error: str | None = None,
    ) -> None:
        await self.db.run(self.set_state, artifact_id, status, error)

    def resend_artifact(self, artifact_id: int, chat_id: int) -> bool:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM artifacts WHERE id=? AND chat_id=?",
                (artifact_id, chat_id),
            ).fetchone()
            if row is None or str(row["status"]) in {"READY", "SENDING"}:
                return False
            if str(row["status"]) == "DELIVERED":
                conn.execute(
                    "UPDATE artifact_parts SET message_id=NULL, file_id=NULL WHERE artifact_id=?",
                    (artifact_id,),
                )
            conn.execute(
                "UPDATE artifacts SET status='READY', error=NULL, delivered_at=NULL WHERE id=?",
                (artifact_id,),
            )
        return True

    async def aresend_artifact(self, artifact_id: int, chat_id: int) -> bool:
        return await self.db.run(self.resend_artifact, artifact_id, chat_id)

    def recover_deliveries(self) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE artifacts
                SET status='UNKNOWN', error=?
                WHERE status='SENDING'
                """, (t("runtime.file_restart"),)
            )
            return max(0, cursor.rowcount)

    async def arecover_deliveries(self) -> int:
        return await self.db.run(self.recover_deliveries)

    def delivery_busy(self) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT 1 FROM artifacts WHERE status='SENDING' LIMIT 1").fetchone()
        return row is not None

    async def adelivery_busy(self) -> bool:
        return await self.db.run(self.delivery_busy)

    def list_parts(self, artifact_id: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifact_parts WHERE artifact_id=? ORDER BY number ASC",
                (artifact_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    async def alist_parts(self, artifact_id: int) -> list[dict[str, Any]]:
        return await self.db.run(self.list_parts, artifact_id)

    def save_part(
        self,
        artifact_id: int,
        number: int,
        path: str,
        sha256: str,
        size: int,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO artifact_parts(artifact_id, number, path, sha256, size)
                VALUES(?, ?, ?, ?, ?)
                """,
                (artifact_id, number, path, sha256, size),
            )

    async def asave_part(
        self,
        artifact_id: int,
        number: int,
        path: str,
        sha256: str,
        size: int,
    ) -> None:
        await self.db.run(self.save_part, artifact_id, number, path, sha256, size)

    def save_parts(
        self,
        artifact_id: int,
        parts: Sequence[tuple[int, str, str, int]],
    ) -> None:
        if not parts:
            return
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO artifact_parts(artifact_id, number, path, sha256, size)
                VALUES(?, ?, ?, ?, ?)
                """,
                [(artifact_id, number, path, sha256, size) for number, path, sha256, size in parts],
            )

    async def asave_parts(
        self,
        artifact_id: int,
        parts: Sequence[tuple[int, str, str, int]],
    ) -> None:
        await self.db.run(self.save_parts, artifact_id, parts)

    def begin_part_attempt(self, artifact_id: int, number: int) -> None:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE artifact_parts SET attempts=attempts+1
                WHERE artifact_id=? AND number=? AND message_id IS NULL AND file_id IS NULL
                """,
                (artifact_id, number),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(t("runtime.part_integrity"))

    async def abegin_part_attempt(self, artifact_id: int, number: int) -> None:
        await self.db.run(self.begin_part_attempt, artifact_id, number)

    def acknowledge_part(
        self,
        artifact_id: int,
        number: int,
        message_id: int,
        file_id: str,
    ) -> None:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE artifact_parts
                SET message_id=?, file_id=?
                WHERE artifact_id=? AND number=?
                """,
                (message_id, file_id, artifact_id, number),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Artifact receipt was not recorded")

    async def aacknowledge_part(
        self,
        artifact_id: int,
        number: int,
        message_id: int,
        file_id: str,
    ) -> None:
        await self.db.run(self.acknowledge_part, artifact_id, number, message_id, file_id)
