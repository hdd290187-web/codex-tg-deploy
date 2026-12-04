"""Unified SQLite storage package with explicit migrations and domain repositories."""
from __future__ import annotations

from pathlib import Path
from types import TracebackType

from .artifacts import ArtifactStore
from .batches import BatchStore
from .db import StorageDB
from .goals import (
    TERMINAL_GOAL_STATUSES,
    VALID_GOAL_STATUSES,
    GoalRecord,
    GoalStore,
)
from .inbox import InboundUpdateRecord, InboxBatchItem, InboxStore
from .migrations import (
    LATEST_SCHEMA_VERSION,
    MIGRATIONS,
    Migration,
    MigrationRecord,
    SchemaMigrationError,
    apply_migrations,
    compute_migration_checksum,
    get_applied_migrations,
    get_schema_version,
)
from .sanitize import (
    SAFE_ENGINE_GOAL_METADATA_KEYS,
    is_sensitive_metadata_key,
    redact_secret_patterns,
    sanitize_engine_goal_metadata,
    sanitize_goal_detail,
    sanitize_metadata,
    sanitize_metadata_json,
)
from .sessions import (
    AuthorizedGroupRecord,
    ChatSettingsRecord,
    DmCwdSessionRecord,
    SessionStore,
    WorkspaceRecord,
    make_dm_workspace_key,
    make_topic_workspace_key,
)
from .tasks import TaskStore


class UnifiedStorage:
    """Aggregate facade holding ``StorageDB`` and all domain repositories."""

    def __init__(
        self,
        path: Path | str,
        *,
        busy_timeout_ms: int = 10_000,
        auto_migrate: bool = True,
    ) -> None:
        self.db = StorageDB(
            path,
            busy_timeout_ms=busy_timeout_ms,
            auto_migrate=auto_migrate,
        )
        self.sessions = SessionStore(self.db)
        self.tasks = TaskStore(self.db)
        self.inbox = InboxStore(self.db)
        self.batches = BatchStore(self.db)
        self.artifacts = ArtifactStore(self.db)
        self.goals = GoalStore(self.db)

    @property
    def path(self) -> Path:
        return self.db.path

    def close(self) -> None:
        self.db.close()

    async def aclose(self) -> None:
        await self.db.aclose()

    def healthy(self) -> bool:
        return self.db.healthy()

    async def ahealthy(self) -> bool:
        return await self.db.ahealthy()

    def schema_version(self) -> int:
        return self.db.schema_version()

    async def aschema_version(self) -> int:
        return await self.db.aschema_version()

    def applied_migrations(self) -> list[MigrationRecord]:
        return self.db.applied_migrations()

    async def aapplied_migrations(self) -> list[MigrationRecord]:
        return await self.db.aapplied_migrations()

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
        return self.db.prune_old_records(
            event_days=event_days,
            task_days=task_days,
            keep_tasks=keep_tasks,
            goal_days=goal_days,
            inbound_days=inbound_days,
            batch_days=batch_days,
        )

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
        return await self.db.aprune_old_records(
            event_days=event_days,
            task_days=task_days,
            keep_tasks=keep_tasks,
            goal_days=goal_days,
            inbound_days=inbound_days,
            batch_days=batch_days,
        )

    def __enter__(self) -> UnifiedStorage:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> UnifiedStorage:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()


__all__ = [
    "ArtifactStore",
    "AuthorizedGroupRecord",
    "BatchStore",
    "ChatSettingsRecord",
    "DmCwdSessionRecord",
    "GoalRecord",
    "GoalStore",
    "InboundUpdateRecord",
    "InboxBatchItem",
    "InboxStore",
    "LATEST_SCHEMA_VERSION",
    "MIGRATIONS",
    "Migration",
    "MigrationRecord",
    "SAFE_ENGINE_GOAL_METADATA_KEYS",
    "SchemaMigrationError",
    "SessionStore",
    "StorageDB",
    "TERMINAL_GOAL_STATUSES",
    "TaskStore",
    "UnifiedStorage",
    "VALID_GOAL_STATUSES",
    "WorkspaceRecord",
    "apply_migrations",
    "compute_migration_checksum",
    "get_applied_migrations",
    "get_schema_version",
    "is_sensitive_metadata_key",
    "make_dm_workspace_key",
    "make_topic_workspace_key",
    "redact_secret_patterns",
    "sanitize_engine_goal_metadata",
    "sanitize_goal_detail",
    "sanitize_metadata",
    "sanitize_metadata_json",
]
