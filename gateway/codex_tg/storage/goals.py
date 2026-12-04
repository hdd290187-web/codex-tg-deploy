"""Dual-engine /goal persistence and restart-recovery repository."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..engine.protocol import GoalStatus
from .db import StorageDB
from .sanitize import (
    redact_secret_patterns,
    sanitize_goal_detail,
    sanitize_metadata,
)

_VALID_ENGINES: frozenset[str] = frozenset({"codex", "claude"})
VALID_GOAL_STATUSES: frozenset[str] = frozenset(status.value for status in GoalStatus)
TERMINAL_GOAL_STATUSES: frozenset[str] = frozenset(
    {
        GoalStatus.COMPLETED.value,
        GoalStatus.CLEARED.value,
        GoalStatus.FAILED.value,
    }
)


def _normalize_status(status: str | GoalStatus) -> str:
    value = status.value if isinstance(status, GoalStatus) else str(status)
    if value not in VALID_GOAL_STATUSES:
        raise ValueError(f"unsupported goal status: {value!r}")
    return value


def _validate_engine(engine: str) -> str:
    if engine not in _VALID_ENGINES:
        raise ValueError(f"unsupported engine: {engine!r}")
    return engine


def _decode_metadata(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _opt_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _opt_float(value: Any) -> float | None:
    return float(value) if value is not None else None


@dataclass(frozen=True, slots=True)
class GoalRecord:
    """Persisted Codex ``ThreadGoal`` or Claude ``/goal`` execution record."""

    goal_id: str
    workspace_key: str
    chat_id: int
    topic_id: int | None
    engine: str
    session_id: str
    objective: str
    status: str
    tokens_used: int = 0
    token_budget: int | None = None
    max_turns: int | None = None
    turns_completed: int = 0
    max_budget_usd: float | None = None
    cost_usd: float = 0.0
    time_used_seconds: int = 0
    max_runtime_seconds: int | None = None
    last_turn_id: str | None = None
    detail: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: int = 0
    updated_at: int = 0
    completed_at: int | None = None


def _row_to_goal(row: sqlite3.Row) -> GoalRecord:
    return GoalRecord(
        goal_id=str(row["goal_id"]),
        workspace_key=str(row["workspace_key"]),
        chat_id=int(row["chat_id"]),
        topic_id=_opt_int(row["topic_id"]),
        engine=str(row["engine"]),
        session_id=str(row["session_id"]),
        objective=str(row["objective"]),
        status=str(row["status"]),
        tokens_used=int(row["tokens_used"]),
        token_budget=_opt_int(row["token_budget"]),
        max_turns=_opt_int(row["max_turns"]),
        turns_completed=int(row["turns_completed"]),
        max_budget_usd=_opt_float(row["max_budget_usd"]),
        cost_usd=float(row["cost_usd"]),
        time_used_seconds=int(row["time_used_seconds"]),
        max_runtime_seconds=_opt_int(row["max_runtime_seconds"]),
        last_turn_id=_opt_str(row["last_turn_id"]),
        detail=_opt_str(row["detail"]),
        metadata=_decode_metadata(row["metadata_json"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        completed_at=_opt_int(row["completed_at"]),
    )


class GoalStore:
    """Repository for persisting and recovering dual-engine ``/goal`` state."""

    def __init__(self, db: StorageDB) -> None:
        self.db = db

    def upsert_goal(
        self,
        goal_id: str,
        workspace_key: str,
        chat_id: int,
        engine: str,
        session_id: str,
        objective: str,
        *,
        status: str | GoalStatus = GoalStatus.ACTIVE,
        topic_id: int | None = None,
        tokens_used: int = 0,
        token_budget: int | None = None,
        max_turns: int | None = None,
        turns_completed: int = 0,
        max_budget_usd: float | None = None,
        cost_usd: float = 0.0,
        time_used_seconds: int = 0,
        max_runtime_seconds: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        completed_at: int | None = None,
    ) -> GoalRecord:
        if not goal_id.strip():
            raise ValueError("goal_id must be non-empty")
        resolved_engine = _validate_engine(engine)
        resolved_status = _normalize_status(status)
        now = int(time.time())
        resolved_completed_at: int | None
        if resolved_status in TERMINAL_GOAL_STATUSES:
            resolved_completed_at = completed_at if completed_at is not None else now
        else:
            resolved_completed_at = None

        encoded_meta = (
            json.dumps(sanitize_metadata(metadata), ensure_ascii=False)
            if metadata is not None
            else None
        )
        insert_meta = encoded_meta if encoded_meta is not None else "{}"
        safe_detail = sanitize_goal_detail(detail)

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO goals(
                    goal_id, workspace_key, chat_id, topic_id, engine, session_id,
                    objective, status, tokens_used, token_budget, max_turns,
                    turns_completed, max_budget_usd, cost_usd, time_used_seconds,
                    max_runtime_seconds, last_turn_id, detail, metadata_json,
                    created_at, updated_at, completed_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(goal_id) DO UPDATE SET
                    workspace_key = excluded.workspace_key,
                    chat_id = excluded.chat_id,
                    topic_id = excluded.topic_id,
                    engine = excluded.engine,
                    session_id = excluded.session_id,
                    objective = excluded.objective,
                    status = excluded.status,
                    tokens_used = excluded.tokens_used,
                    token_budget = excluded.token_budget,
                    max_turns = excluded.max_turns,
                    turns_completed = excluded.turns_completed,
                    max_budget_usd = excluded.max_budget_usd,
                    cost_usd = excluded.cost_usd,
                    time_used_seconds = excluded.time_used_seconds,
                    max_runtime_seconds = excluded.max_runtime_seconds,
                    last_turn_id = excluded.last_turn_id,
                    detail = excluded.detail,
                    metadata_json = CASE
                        WHEN ? IS NOT NULL THEN excluded.metadata_json
                        ELSE goals.metadata_json
                    END,
                    updated_at = excluded.updated_at,
                    completed_at = excluded.completed_at
                """,
                (
                    goal_id,
                    workspace_key,
                    chat_id,
                    topic_id,
                    resolved_engine,
                    session_id,
                    objective,
                    resolved_status,
                    int(tokens_used),
                    token_budget,
                    max_turns,
                    int(turns_completed),
                    max_budget_usd,
                    float(cost_usd),
                    int(time_used_seconds),
                    max_runtime_seconds,
                    last_turn_id,
                    safe_detail,
                    insert_meta,
                    now,
                    now,
                    resolved_completed_at,
                    encoded_meta,
                ),
            )
            row = conn.execute(
                "SELECT * FROM goals WHERE goal_id=?",
                (goal_id,),
            ).fetchone()
        assert row is not None
        return _row_to_goal(row)

    async def aupsert_goal(
        self,
        goal_id: str,
        workspace_key: str,
        chat_id: int,
        engine: str,
        session_id: str,
        objective: str,
        *,
        status: str | GoalStatus = GoalStatus.ACTIVE,
        topic_id: int | None = None,
        tokens_used: int = 0,
        token_budget: int | None = None,
        max_turns: int | None = None,
        turns_completed: int = 0,
        max_budget_usd: float | None = None,
        cost_usd: float = 0.0,
        time_used_seconds: int = 0,
        max_runtime_seconds: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        completed_at: int | None = None,
    ) -> GoalRecord:
        return await self.db.run(
            self.upsert_goal,
            goal_id,
            workspace_key,
            chat_id,
            engine,
            session_id,
            objective,
            status=status,
            topic_id=topic_id,
            tokens_used=tokens_used,
            token_budget=token_budget,
            max_turns=max_turns,
            turns_completed=turns_completed,
            max_budget_usd=max_budget_usd,
            cost_usd=cost_usd,
            time_used_seconds=time_used_seconds,
            max_runtime_seconds=max_runtime_seconds,
            last_turn_id=last_turn_id,
            detail=detail,
            metadata=metadata,
            completed_at=completed_at,
        )

    def get_goal(self, goal_id: str) -> GoalRecord | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM goals WHERE goal_id=?",
                (goal_id,),
            ).fetchone()
        return _row_to_goal(row) if row is not None else None

    async def aget_goal(self, goal_id: str) -> GoalRecord | None:
        return await self.db.run(self.get_goal, goal_id)

    def get_active_goal_for_session(
        self,
        session_id: str,
        *,
        include_paused: bool = False,
    ) -> GoalRecord | None:
        statuses = ("active", "paused") if include_paused else ("active",)
        placeholders = ",".join("?" for _ in statuses)
        with self.db.connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM goals
                WHERE session_id=? AND status IN ({placeholders})
                ORDER BY updated_at DESC, created_at DESC LIMIT 1
                """,
                (session_id, *statuses),
            ).fetchone()
        return _row_to_goal(row) if row is not None else None

    async def aget_active_goal_for_session(
        self,
        session_id: str,
        *,
        include_paused: bool = False,
    ) -> GoalRecord | None:
        return await self.db.run(
            self.get_active_goal_for_session,
            session_id,
            include_paused=include_paused,
        )

    def get_active_goal_for_workspace(
        self,
        workspace_key: str,
        *,
        include_paused: bool = False,
    ) -> GoalRecord | None:
        statuses = ("active", "paused") if include_paused else ("active",)
        placeholders = ",".join("?" for _ in statuses)
        with self.db.connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM goals
                WHERE workspace_key=? AND status IN ({placeholders})
                ORDER BY updated_at DESC, created_at DESC LIMIT 1
                """,
                (workspace_key, *statuses),
            ).fetchone()
        return _row_to_goal(row) if row is not None else None

    async def aget_active_goal_for_workspace(
        self,
        workspace_key: str,
        *,
        include_paused: bool = False,
    ) -> GoalRecord | None:
        return await self.db.run(
            self.get_active_goal_for_workspace,
            workspace_key,
            include_paused=include_paused,
        )

    def list_goals(
        self,
        *,
        workspace_key: str | None = None,
        session_id: str | None = None,
        status: str | GoalStatus | None = None,
        limit: int = 20,
    ) -> list[GoalRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_key is not None:
            clauses.append("workspace_key=?")
            params.append(workspace_key)
        if session_id is not None:
            clauses.append("session_id=?")
            params.append(session_id)
        if status is not None:
            clauses.append("status=?")
            params.append(_normalize_status(status))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        sql = f"SELECT * FROM goals{where} ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_goal(row) for row in rows]

    async def alist_goals(
        self,
        *,
        workspace_key: str | None = None,
        session_id: str | None = None,
        status: str | GoalStatus | None = None,
        limit: int = 20,
    ) -> list[GoalRecord]:
        return await self.db.run(
            self.list_goals,
            workspace_key=workspace_key,
            session_id=session_id,
            status=status,
            limit=limit,
        )

    def update_progress(
        self,
        goal_id: str,
        *,
        status: str | GoalStatus | None = None,
        tokens_used: int | None = None,
        token_budget: int | None = None,
        turns_completed: int | None = None,
        cost_usd: float | None = None,
        time_used_seconds: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GoalRecord | None:
        now = int(time.time())
        assignments: list[str] = []
        params: list[Any] = []

        if status is not None:
            resolved_status = _normalize_status(status)
            assignments.append("status=?")
            params.append(resolved_status)
            if resolved_status in TERMINAL_GOAL_STATUSES:
                assignments.append("completed_at=?")
                params.append(now)
            else:
                assignments.append("completed_at=NULL")
        if tokens_used is not None:
            assignments.append("tokens_used=?")
            params.append(int(tokens_used))
        if token_budget is not None:
            assignments.append("token_budget=?")
            params.append(int(token_budget))
        if turns_completed is not None:
            assignments.append("turns_completed=?")
            params.append(int(turns_completed))
        if cost_usd is not None:
            assignments.append("cost_usd=?")
            params.append(float(cost_usd))
        if time_used_seconds is not None:
            assignments.append("time_used_seconds=?")
            params.append(int(time_used_seconds))
        if last_turn_id is not None:
            assignments.append("last_turn_id=?")
            params.append(last_turn_id)
        if detail is not None:
            assignments.append("detail=?")
            params.append(sanitize_goal_detail(detail))
        if metadata is not None:
            assignments.append("metadata_json=?")
            params.append(json.dumps(sanitize_metadata(metadata), ensure_ascii=False))

        with self.db.transaction() as conn:
            if assignments:
                assignments.append("updated_at=?")
                params.append(now)
                params.append(goal_id)
                cursor = conn.execute(
                    f"UPDATE goals SET {','.join(assignments)} WHERE goal_id=?",
                    params,
                )
                if cursor.rowcount == 0:
                    return None
            row = conn.execute(
                "SELECT * FROM goals WHERE goal_id=?",
                (goal_id,),
            ).fetchone()
        return _row_to_goal(row) if row is not None else None

    async def aupdate_progress(
        self,
        goal_id: str,
        *,
        status: str | GoalStatus | None = None,
        tokens_used: int | None = None,
        token_budget: int | None = None,
        turns_completed: int | None = None,
        cost_usd: float | None = None,
        time_used_seconds: int | None = None,
        last_turn_id: str | None = None,
        detail: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GoalRecord | None:
        return await self.db.run(
            self.update_progress,
            goal_id,
            status=status,
            tokens_used=tokens_used,
            token_budget=token_budget,
            turns_completed=turns_completed,
            cost_usd=cost_usd,
            time_used_seconds=time_used_seconds,
            last_turn_id=last_turn_id,
            detail=detail,
            metadata=metadata,
        )

    def set_status(
        self,
        goal_id: str,
        status: str | GoalStatus,
        *,
        detail: str | None = None,
    ) -> GoalRecord | None:
        return self.update_progress(goal_id, status=status, detail=detail)

    async def aset_status(
        self,
        goal_id: str,
        status: str | GoalStatus,
        *,
        detail: str | None = None,
    ) -> GoalRecord | None:
        return await self.db.run(self.set_status, goal_id, status, detail=detail)

    def clear_goal(
        self,
        session_id: str,
        *,
        detail: str | None = None,
    ) -> int:
        now = int(time.time())
        safe_detail = sanitize_goal_detail(detail)
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE goals
                SET status='cleared',
                    detail=COALESCE(?, detail),
                    updated_at=?,
                    completed_at=?
                WHERE session_id=?
                  AND status NOT IN ('completed', 'cleared', 'failed')
                """,
                (safe_detail, now, now, session_id),
            )
            return max(0, cursor.rowcount)

    async def aclear_goal(
        self,
        session_id: str,
        *,
        detail: str | None = None,
    ) -> int:
        return await self.db.run(self.clear_goal, session_id, detail=detail)

    def recover_interrupted_goals(
        self,
        reason: str = "Gateway restarted while goal was active; paused for recovery.",
    ) -> int:
        """Transition any in-flight ``active`` goals to ``paused`` upon restart."""
        now = int(time.time())
        safe_reason = redact_secret_patterns(reason)
        with self.db.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE goals
                SET status='paused',
                    detail=?,
                    updated_at=?
                WHERE status='active'
                """,
                (safe_reason, now),
            )
            return max(0, cursor.rowcount)

    async def arecover_interrupted_goals(
        self,
        reason: str = "Gateway restarted while goal was active; paused for recovery.",
    ) -> int:
        return await self.db.run(self.recover_interrupted_goals, reason)
