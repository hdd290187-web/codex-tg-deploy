"""Thread-safe and non-blocking SQLite database foundation for CodexTG.

This module uses stdlib ``sqlite3`` with short-lived, explicitly closed
``sqlite3.Connection`` objects (WAL + foreign keys + busy_timeout) paired with
a dedicated single-thread ``ThreadPoolExecutor`` for non-blocking asyncio
execution without cross-thread connection sharing.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import ParamSpec, TypeVar

from .migrations import (
    MIGRATIONS,
    Migration,
    MigrationRecord,
    apply_migrations,
    get_applied_migrations,
    get_schema_version,
)

P = ParamSpec("P")
T = TypeVar("T")

_SQLITE_CHUNK_SIZE = 500


class StorageDB:
    """Authoritative SQLite access layer with explicit migrations and async worker."""

    def __init__(
        self,
        path: Path | str,
        busy_timeout_ms: int = 10_000,
        auto_migrate: bool = True,
    ) -> None:
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be non-negative")
        self.path: Path = Path(path)
        self.busy_timeout_ms: int = int(busy_timeout_ms)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False
        if auto_migrate:
            self.migrate()

    @property
    def lock(self) -> threading.RLock:
        """Reentrant lock used to serialize write transactions in-process."""
        return self._lock

    def _open_connection(self) -> sqlite3.Connection:
        timeout_seconds = max(1.0, self.busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(
            self.path,
            isolation_level=None,
            timeout=timeout_seconds,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            # A committed task claim must survive power loss before tools start.
            conn.execute("PRAGMA synchronous=FULL")
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived WAL SQLite connection and always close it on exit."""
        conn = self._open_connection()
        try:
            yield conn
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute an atomic ``BEGIN IMMEDIATE`` write transaction under ``self._lock``."""
        with self._lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                if conn.in_transaction:
                    conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                conn.close()

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._closed:
                raise RuntimeError("StorageDB has been closed")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="codex-tg-db",
                )
            return self._executor

    async def run(
        self,
        fn: Callable[P, T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run a synchronous database operation off the asyncio event loop."""
        loop = asyncio.get_running_loop()
        executor = self._get_executor()
        call: Callable[[], T] = functools.partial(fn, *args, **kwargs)
        # Preserve the task-local language and time zone in the dedicated SQLite thread.
        ctx = contextvars.copy_context()
        return await loop.run_in_executor(executor, ctx.run, call)

    def close(self) -> None:
        """Shut down the dedicated async DB executor synchronously."""
        with self._executor_lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=True)

    async def aclose(self) -> None:
        """Shut down the dedicated async DB executor without blocking the event loop."""
        with self._executor_lock:
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            await asyncio.to_thread(executor.shutdown, wait=True)

    def __enter__(self) -> StorageDB:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> StorageDB:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # ------------------------------------------------------------------
    # Migrations & health
    # ------------------------------------------------------------------

    def migrate(
        self,
        migrations: Sequence[Migration] = MIGRATIONS,
        target_version: int | None = None,
    ) -> list[MigrationRecord]:
        """Run all pending schema migrations atomically under ``self._lock``."""
        with self._lock, self.connect() as conn:
            return apply_migrations(conn, migrations=migrations, target_version=target_version)

    async def amigrate(
        self,
        migrations: Sequence[Migration] = MIGRATIONS,
        target_version: int | None = None,
    ) -> list[MigrationRecord]:
        return await self.run(self.migrate, migrations, target_version)

    def healthy(self) -> bool:
        """Return ``True`` when SQLite passes ``PRAGMA quick_check``."""
        try:
            with self.connect() as conn:
                row = conn.execute("PRAGMA quick_check").fetchone()
                return row is not None and str(row[0]) == "ok"
        except sqlite3.Error:
            return False

    async def ahealthy(self) -> bool:
        return await self.run(self.healthy)

    def schema_version(self) -> int:
        """Return the highest applied migration version."""
        with self.connect() as conn:
            return get_schema_version(conn)

    async def aschema_version(self) -> int:
        return await self.run(self.schema_version)

    def applied_migrations(self) -> list[MigrationRecord]:
        """Return all migration records applied to this database."""
        with self.connect() as conn:
            return get_applied_migrations(conn)

    async def aapplied_migrations(self) -> list[MigrationRecord]:
        return await self.run(self.applied_migrations)

    # ------------------------------------------------------------------
    # Key/value metadata store
    # ------------------------------------------------------------------

    def get_meta(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    async def aget_meta(self, key: str, default: str = "") -> str:
        return await self.run(self.get_meta, key, default)

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, value),
            )

    async def aset_meta(self, key: str, value: str) -> None:
        await self.run(self.set_meta, key, value)

    def set_meta_batch(self, values: Mapping[str, str]) -> None:
        if not values:
            return
        items = [(str(key), str(val)) for key, val in values.items()]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO meta(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                items,
            )

    async def aset_meta_batch(self, values: Mapping[str, str]) -> None:
        await self.run(self.set_meta_batch, values)

    # ------------------------------------------------------------------
    # Periodic historical retention & pruning
    # ------------------------------------------------------------------

    def prune_old_records(
        self,
        *,
        event_days: int = 90,
        task_days: int = 180,
        keep_tasks: int = 2000,
        goal_days: int = 90,
        inbound_days: int = 30,
        batch_days: int = 30,
    ) -> dict[str, int]:
        """Atomically prune expired historical records while respecting FK references."""
        now = int(time.time())
        cutoff_events = now - max(0, int(event_days)) * 86400
        cutoff_tasks = now - max(0, int(task_days)) * 86400
        cutoff_goals = now - max(0, int(goal_days)) * 86400
        cutoff_inbound = now - max(0, int(inbound_days)) * 86400
        cutoff_batches = float(now - max(0, int(batch_days)) * 86400)
        keep_limit = max(0, int(keep_tasks))

        with self.transaction() as conn:
            events_deleted = conn.execute(
                "DELETE FROM events WHERE created_at < ?",
                (cutoff_events,),
            ).rowcount

            inbound_deleted = conn.execute(
                "DELETE FROM inbound_updates WHERE state = 'DONE' AND created_at < ?",
                (cutoff_inbound,),
            ).rowcount

            goals_deleted = conn.execute(
                """
                DELETE FROM goals
                WHERE status IN ('completed', 'cleared', 'failed')
                  AND COALESCE(completed_at, updated_at) < ?
                """,
                (cutoff_goals,),
            ).rowcount

            stale_batch_rows = conn.execute(
                """
                SELECT id FROM upload_batches
                WHERE state IN ('SUBMITTED', 'CANCELLED')
                  AND updated_at < ?
                  AND (
                      task_id IS NULL
                      OR NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.id = upload_batches.task_id)
                  )
                """,
                (cutoff_batches,),
            ).fetchall()
            stale_batch_ids = [int(row["id"]) for row in stale_batch_rows]
            batches_deleted = 0
            for start in range(0, len(stale_batch_ids), _SQLITE_CHUNK_SIZE):
                chunk = stale_batch_ids[start : start + _SQLITE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM upload_members WHERE batch_id IN ({placeholders})",
                    chunk,
                )
                batches_deleted += conn.execute(
                    f"DELETE FROM upload_batches WHERE id IN ({placeholders})",
                    chunk,
                ).rowcount

            tasks_deleted = conn.execute(
                """
                DELETE FROM tasks
                WHERE id NOT IN (SELECT id FROM tasks ORDER BY id DESC LIMIT ?)
                  AND status IN ('DONE', 'ERROR', 'INTERRUPTED', 'CANCELLED')
                  AND reply_pending=0
                  AND completed_at IS NOT NULL
                  AND completed_at < ?
                  AND NOT EXISTS (SELECT 1 FROM artifacts WHERE artifacts.task_id = tasks.id)
                  AND NOT EXISTS (SELECT 1 FROM upload_batches WHERE upload_batches.task_id = tasks.id)
                """,
                (keep_limit, cutoff_tasks),
            ).rowcount

        return {
            "events": max(0, events_deleted),
            "inbound": max(0, inbound_deleted),
            "goals": max(0, goals_deleted),
            "batches": max(0, batches_deleted),
            "tasks": max(0, tasks_deleted),
        }

    async def aprune_old_records(
        self,
        *,
        event_days: int = 90,
        task_days: int = 180,
        keep_tasks: int = 2000,
        goal_days: int = 90,
        inbound_days: int = 30,
        batch_days: int = 30,
    ) -> dict[str, int]:
        return await self.run(
            self.prune_old_records,
            event_days=event_days,
            task_days=task_days,
            keep_tasks=keep_tasks,
            goal_days=goal_days,
            inbound_days=inbound_days,
            batch_days=batch_days,
        )
