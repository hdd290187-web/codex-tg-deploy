"""Comprehensive test suite for unified SQLite storage and explicit migrations."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from codex_tg.engine.protocol import GoalStatus
from codex_tg.storage import (
    LATEST_SCHEMA_VERSION,
    MIGRATIONS,
    Migration,
    SchemaMigrationError,
    StorageDB,
    UnifiedStorage,
    apply_migrations,
    compute_migration_checksum,
    make_dm_workspace_key,
    make_topic_workspace_key,
)
from codex_tg.store import ChatSettings, Store

# ---------------------------------------------------------------------------
# 1. Fresh initialization, PRAGMAs, idempotency & migration runner guarantees
# ---------------------------------------------------------------------------


def test_fresh_database_pragmas_schema_and_idempotent_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    with UnifiedStorage(db_path, busy_timeout_ms=7500) as storage:
        assert storage.healthy() is True
        assert storage.schema_version() == LATEST_SCHEMA_VERSION == 6

        applied = storage.applied_migrations()
        assert [m.version for m in applied] == [1, 2, 3, 4, 5, 6]
        assert [m.name for m in applied] == [
            "v1_unified_core_schema",
            "v2_workspaces_groups_dm_cwd",
            "v3_goals_and_runtime_indexes",
            "v4_sanitize_goal_metadata",
            "v5_backfill_legacy_chat_workspaces",
            "v6_task_recovery",
        ]
        for record, definition in zip(applied, MIGRATIONS, strict=True):
            assert record.checksum == compute_migration_checksum(definition)
            assert len(record.checksum) == 64

        with storage.db.connect() as conn:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 7500
            assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 2  # FULL

            tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            expected_tables = {
                "schema_migrations",
                "chats",
                "tasks",
                "thread_counters",
                "events",
                "meta",
                "codex_prompt_state",
                "artifacts",
                "artifact_parts",
                "upload_batches",
                "upload_members",
                "inbound_updates",
                "authorized_groups",
                "workspaces",
                "dm_cwd_sessions",
                "goals",
            }
            assert expected_tables <= tables

            indexes = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
            expected_indexes = {
                "idx_tasks_status_id",
                "idx_tasks_thread_number",
                "idx_tasks_source",
                "idx_tasks_chat",
                "idx_tasks_workspace",
                "idx_events_created",
                "idx_artifact_task",
                "idx_batch_state",
                "idx_members_batch",
                "idx_inbound_state",
                "idx_workspaces_chat_topic",
                "idx_workspaces_chat_mode",
                "idx_goals_session",
                "idx_goals_workspace",
                "idx_goals_status_updated",
            }
            assert expected_indexes <= indexes

            prompt_seed = conn.execute("SELECT id, enabled FROM codex_prompt_state").fetchall()
            assert len(prompt_seed) == 1
            assert int(prompt_seed[0]["id"]) == 1

        # Re-running migrate is strictly idempotent.
        assert storage.db.migrate() == []
        assert storage.applied_migrations() == applied

    # Re-opening the same DB is also strictly idempotent and releases handles cleanly.
    with UnifiedStorage(db_path) as reopened:
        assert reopened.schema_version() == LATEST_SCHEMA_VERSION
        assert reopened.applied_migrations() == applied


def test_incremental_target_version_and_atomic_rollback_on_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "stepwise.db"
    with StorageDB(db_path, auto_migrate=False) as db:
        assert db.schema_version() == 0
        applied_v1 = db.migrate(target_version=1)
        assert [m.version for m in applied_v1] == [1]
        assert db.schema_version() == 1

        applied_v2 = db.migrate(target_version=2)
        assert [m.version for m in applied_v2] == [2]
        assert db.schema_version() == 2

        # Refuses silent downgrade when target_version < applied version.
        with pytest.raises(SchemaMigrationError, match="downgrade"):
            db.migrate(target_version=1)

        applied_v3 = db.migrate(target_version=3)
        assert [m.version for m in applied_v3] == [3]
        assert db.schema_version() == 3

        applied_v4 = db.migrate(target_version=4)
        assert [m.version for m in applied_v4] == [4]
        assert db.schema_version() == 4

        applied_v5 = db.migrate(target_version=5)
        assert [m.version for m in applied_v5] == [5]
        assert db.schema_version() == 5

        assert [m.version for m in db.migrate()] == [6]
        # A failing custom migration must roll back all DDL atomically.
        def broken_v7(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE temp_broken_table (id INTEGER PRIMARY KEY)")
            raise RuntimeError("boom during v7")

        custom_catalog = (
            *MIGRATIONS,
            Migration(
                version=7,
                name="v7_broken",
                description="Intentionally fails mid-transaction",
                apply=broken_v7,
            ),
        )
        with pytest.raises(RuntimeError, match="boom during v7"):
            db.migrate(migrations=custom_catalog)

        assert db.schema_version() == 6
        with db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='temp_broken_table'"
            ).fetchone()
            assert row is None


# ---------------------------------------------------------------------------
# 2. Legacy v2.4.1 lossless upgrade, future version & checksum tamper guards
# ---------------------------------------------------------------------------


def test_legacy_v241_database_upgrades_losslessly_and_guards_integrity(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v241.db"
    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(
            """
            CREATE TABLE chats (
                chat_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                thread_id TEXT,
                created_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL
            );
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                attachments_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                started_at INTEGER,
                completed_at INTEGER,
                error TEXT,
                final_response TEXT
            );
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                kind TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE inbound_updates (
                update_id INTEGER PRIMARY KEY,
                payload BLOB,
                state TEXT NOT NULL,
                replayable INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                error TEXT
            );
            INSERT INTO chats(chat_id, user_id, thread_id, created_at, last_active_at)
                VALUES(9, 7, 'thr_legacy', 1700000000, 1700000010);
            INSERT INTO tasks(chat_id, user_id, text, status, created_at, completed_at, final_response)
                VALUES(9, 7, 'legacy v241 task', 'DONE', 1700000001, 1700000009, 'legacy output');
            INSERT INTO events(task_id, kind, summary, created_at)
                VALUES(1, 'START', 'legacy boot', 1700000000);
            INSERT INTO meta(key, value) VALUES('telegram_offset', '420');
            INSERT INTO inbound_updates(update_id, payload, state, replayable, created_at, error)
                VALUES(419, NULL, 'DONE', 0, 1700000005, NULL);
            """
        )
        raw.commit()
    finally:
        raw.close()

    with UnifiedStorage(db_path) as storage:
        assert storage.schema_version() == 6

        # Legacy chat & task rows are preserved with default values for newly added columns.
        assert storage.sessions.thread_id(9) == "thr_legacy"
        assert storage.sessions.workdir(9, "codex") == "/"
        assert storage.sessions.workdir(9, "claude") == "/"
        backfilled = storage.sessions.get_workspace(make_dm_workspace_key(9))
        assert backfilled is not None
        assert backfilled.session_id == "thr_legacy"
        assert backfilled.cwd == "/"
        assert backfilled.engine == "codex"
        legacy_task = storage.tasks.task(1, 9)
        assert legacy_task is not None
        assert legacy_task["text"] == "legacy v241 task"
        assert legacy_task["final_response"] == "legacy output"
        assert legacy_task["engine"] == "codex"
        assert legacy_task["cwd"] == "/"
        assert legacy_task["workspace_key"] is None
        assert legacy_task["topic_id"] is None
        assert storage.inbox.get_offset() == 420
        assert len(storage.tasks.recent_events()) == 1

        # New v2 & v3 tables work immediately after upgrade.
        ws = storage.sessions.upsert_workspace(
            make_dm_workspace_key(9),
            chat_id=9,
            cwd="/srv/app",
            engine="claude",
        )
        assert ws.cwd == "/srv/app"
        goal = storage.goals.upsert_goal(
            "goal-after-upgrade",
            ws.workspace_key,
            9,
            "claude",
            "sess-1",
            "Finish migration smoke check",
        )
        assert goal.status == GoalStatus.ACTIVE.value

    # Future schema version must be rejected cleanly.
    future_db = tmp_path / "future.db"
    with UnifiedStorage(future_db) as storage, storage.db.transaction() as conn:
        conn.execute(
            "INSERT INTO schema_migrations(version, name, applied_at, checksum) VALUES(99, 'v99_future', 1, 'abc')"
        )
    with pytest.raises(SchemaMigrationError, match="exceeds maximum supported version"):
        UnifiedStorage(future_db)

    # Tampered checksum must be rejected cleanly.
    tampered_db = tmp_path / "tampered.db"
    with UnifiedStorage(tampered_db) as storage, storage.db.transaction() as conn:
        conn.execute("UPDATE schema_migrations SET checksum='deadbeef' WHERE version=1")
    with pytest.raises(SchemaMigrationError, match="Integrity check failed"):
        UnifiedStorage(tampered_db)

    # Applying migrations inside an open transaction must be refused.
    raw2 = sqlite3.connect(tmp_path / "open_tx.db", isolation_level=None)
    try:
        raw2.execute("BEGIN IMMEDIATE")
        with pytest.raises(SchemaMigrationError, match="open transaction"):
            apply_migrations(raw2)
        raw2.rollback()
    finally:
        raw2.close()


# ---------------------------------------------------------------------------
# 3. DM per-cwd sessions, authorized groups & Topic workspace CRUD/uniqueness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_groups_workspaces_and_dm_cwd_sessions(tmp_path: Path) -> None:
    async with UnifiedStorage(tmp_path / "sessions.db") as storage:
        sessions = storage.sessions

        # Authorized private groups: bind, authorize, re-bind, list, unbind.
        assert sessions.is_group_authorized(-100123) is False
        bound = await sessions.abind_group(-100123, bound_by_user_id=7, title="Ops War Room")
        assert bound.chat_id == -100123
        assert bound.title == "Ops War Room"
        assert bound.bound_by_user_id == 7
        assert bound.active is True
        assert await sessions.ais_group_authorized(-100123) is True

        updated_group = sessions.bind_group(-100123, bound_by_user_id=7, title="Ops Topics")
        assert updated_group.title == "Ops Topics"
        assert len(sessions.list_authorized_groups(active_only=True)) == 1

        assert await sessions.aunbind_group(-100123) is True
        assert sessions.unbind_group(-100123) is False
        assert sessions.is_group_authorized(-100123) is False
        assert sessions.list_authorized_groups(active_only=True) == []
        all_groups = await sessions.alist_authorized_groups(active_only=False)
        assert len(all_groups) == 1 and all_groups[0].active is False

        # DM per-cwd sessions: switching directories/engines never mixes contexts.
        s1 = await sessions.aset_dm_cwd_session(
            9, "codex", "/srv/backend", "thr_backend", model="gpt-5.4", effort="high"
        )
        s2 = sessions.set_dm_cwd_session(
            9, "codex", "/srv/frontend", "thr_frontend", model="gpt-5.4", effort="medium"
        )
        s3 = sessions.set_dm_cwd_session(
            9, "claude", "/srv/backend", "cld_backend", model="opus", effort="max"
        )
        assert s1.session_id == "thr_backend"
        assert s2.session_id == "thr_frontend"
        assert s3.session_id == "cld_backend"
        assert (await sessions.aget_dm_cwd_session(9, "codex", "/srv/backend")) == s1
        assert sessions.get_dm_cwd_session(9, "codex", "/srv/frontend") == s2
        assert sessions.get_dm_cwd_session(9, "claude", "/srv/backend") == s3
        assert len(await sessions.alist_dm_cwd_sessions(9, engine="codex")) == 2
        assert len(sessions.list_dm_cwd_sessions(9)) == 3

        # Updating session_id preserves model/effort when omitted.
        refreshed = sessions.set_dm_cwd_session(9, "codex", "/srv/backend", "thr_backend_v2")
        assert refreshed.session_id == "thr_backend_v2"
        assert refreshed.model == "gpt-5.4"
        assert refreshed.effort == "high"

        assert await sessions.aclear_dm_cwd_session(9, "codex", "/srv/frontend") is True
        assert sessions.clear_dm_cwd_session(9, "codex", "/srv/frontend") is False
        assert sessions.get_dm_cwd_session(9, "codex", "/srv/frontend") is None

        # Workspaces CRUD for DM and forum Topics.
        dm_key = make_dm_workspace_key(9)
        t1_key = make_topic_workspace_key(-100123, 101)
        t2_key = make_topic_workspace_key(-100123, 102)

        dm_ws = await sessions.aupsert_workspace(
            dm_key,
            chat_id=9,
            cwd="/srv/home",
            engine="codex",
            model="gpt-5.4",
            effort="high",
            plan_effort="xhigh",
            session_id="thr_dm",
            metadata={"label": "main-dm"},
        )
        t1_ws = sessions.upsert_workspace(
            t1_key,
            chat_id=-100123,
            topic_id=101,
            cwd="/srv/api",
            engine="codex",
            session_id="thr_t1",
            metadata={"topic_name": "API"},
        )
        t2_ws = sessions.upsert_workspace(
            t2_key,
            chat_id=-100123,
            topic_id=102,
            cwd="/srv/web",
            engine="claude",
            session_id="cld_t2",
        )
        assert dm_ws.mode == "dm" and dm_ws.topic_id is None
        assert t1_ws.mode == "topic" and t1_ws.topic_id == 101
        assert t2_ws.mode == "topic" and t2_ws.engine == "claude"
        assert await sessions.aget_workspace(dm_key) == dm_ws
        assert await sessions.aget_topic_workspace(-100123, 101) == t1_ws
        assert len(await sessions.alist_workspaces(chat_id=-100123, mode="topic")) == 2
        assert len(sessions.list_workspaces(mode="dm")) == 1

        # Updating workspace preserves existing metadata when metadata=None.
        t1_updated = sessions.upsert_workspace(
            t1_key,
            chat_id=-100123,
            topic_id=101,
            cwd="/srv/api-v2",
            engine="codex",
            session_id="thr_t1",
        )
        assert t1_updated.cwd == "/srv/api-v2"
        assert t1_updated.metadata == {"topic_name": "API"}
        assert t1_updated.created_at == t1_ws.created_at

        # Session pointer update works cleanly.
        assert await sessions.aupdate_workspace_session(t1_key, "thr_t1_new") is True
        fetched_t1 = sessions.get_workspace(t1_key)
        assert fetched_t1 is not None and fetched_t1.session_id == "thr_t1_new"

        # Partial unique index prevents two different keys claiming the same (chat_id, topic_id).
        with pytest.raises(sqlite3.IntegrityError):
            sessions.upsert_workspace(
                "topic:duplicate-key",
                chat_id=-100123,
                topic_id=101,
                cwd="/srv/other",
            )

        # Validation guards.
        with pytest.raises(ValueError, match="topic_id"):
            sessions.upsert_workspace("bad-topic", chat_id=-100123, mode="topic")
        with pytest.raises(ValueError, match="dm workspace"):
            sessions.upsert_workspace("bad-dm", chat_id=9, topic_id=5, mode="dm")

        assert await sessions.adelete_workspace(t2_key) is True
        assert sessions.get_workspace(t2_key) is None


# ---------------------------------------------------------------------------
# 4. Dual-engine /goal persistence, progress updates & restart recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_persistence_dual_engine_and_recovery(tmp_path: Path) -> None:
    async with UnifiedStorage(tmp_path / "goals.db") as storage:
        goals = storage.goals
        codex_ws = make_topic_workspace_key(-100123, 10)
        claude_ws = make_dm_workspace_key(9)

        codex_goal = await goals.aupsert_goal(
            "goal-codex-1",
            codex_ws,
            -100123,
            "codex",
            "thr_goal_1",
            "Ship zero-downtime migration",
            topic_id=10,
            token_budget=500_000,
            max_runtime_seconds=7200,
            metadata={"mode": "thread_goal"},
        )
        claude_goal = goals.upsert_goal(
            "goal-claude-1",
            claude_ws,
            9,
            "claude",
            "cld_goal_1",
            "Refactor telemetry pipeline",
            max_turns=25,
            max_budget_usd=12.5,
            metadata={"auto_compact": True},
        )
        assert codex_goal.status == GoalStatus.ACTIVE.value
        assert codex_goal.completed_at is None
        assert claude_goal.max_budget_usd == 12.5
        assert await goals.aget_active_goal_for_session("thr_goal_1") == codex_goal
        assert await goals.aget_active_goal_for_workspace(claude_ws) == claude_goal

        # Incremental progress update on both engines.
        progressed = await goals.aupdate_progress(
            "goal-claude-1",
            tokens_used=42_000,
            turns_completed=3,
            cost_usd=1.85,
            time_used_seconds=140,
            last_turn_id="turn-003",
            detail="3/25 turns completed",
            metadata={"auto_compact": True, "phase": "tests"},
        )
        assert progressed is not None
        assert progressed.tokens_used == 42_000
        assert progressed.turns_completed == 3
        assert progressed.cost_usd == pytest.approx(1.85)
        assert progressed.last_turn_id == "turn-003"
        assert progressed.metadata["phase"] == "tests"

        # Status transition to terminal sets completed_at; invalid status raises ValueError.
        with pytest.raises(ValueError, match="unsupported goal status"):
            goals.set_status("goal-claude-1", "invalid_status")

        done = await goals.aset_status("goal-codex-1", GoalStatus.COMPLETED, detail="All checks green")
        assert done is not None
        assert done.status == GoalStatus.COMPLETED.value
        assert done.completed_at is not None
        assert goals.get_active_goal_for_session("thr_goal_1") is None

        # Simulate another active goal interrupted by a gateway restart.
        active_codex = goals.upsert_goal(
            "goal-codex-2",
            codex_ws,
            -100123,
            "codex",
            "thr_goal_2",
            "Long overnight soak test",
            topic_id=10,
        )
        assert active_codex.status == "active"

        recovered_count = await goals.arecover_interrupted_goals(
            reason="Gateway restarted; resume with /goal resume"
        )
        # Both goal-claude-1 and goal-codex-2 were active; goal-codex-1 was already completed.
        assert recovered_count == 2
        paused_claude = await goals.aget_goal("goal-claude-1")
        assert paused_claude is not None
        assert paused_claude.status == GoalStatus.PAUSED.value
        assert paused_claude.detail == "Gateway restarted; resume with /goal resume"
        assert goals.get_active_goal_for_session("cld_goal_1") is None
        assert goals.get_active_goal_for_session("cld_goal_1", include_paused=True) == paused_claude

        # Clearing a session transitions its non-terminal goals to cleared without touching others.
        cleared = await goals.aclear_goal("cld_goal_1", detail="User ran /goal clear")
        assert cleared == 1
        cleared_row = goals.get_goal("goal-claude-1")
        assert cleared_row is not None
        assert cleared_row.status == GoalStatus.CLEARED.value
        assert cleared_row.completed_at is not None
        assert len(await goals.alist_goals(workspace_key=codex_ws)) == 2
        assert len(goals.list_goals(status=GoalStatus.PAUSED)) == 1


# ---------------------------------------------------------------------------
# 5. Non-blocking async concurrency & multi-thread / workspace claim_next
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_operations_do_not_block_event_loop_and_serialize_safely(tmp_path: Path) -> None:
    async with UnifiedStorage(tmp_path / "async_concurrent.db") as storage:
        storage.sessions.ensure_chat(7, 9)

        ticks = 0
        stop_heartbeat = asyncio.Event()

        async def heartbeat() -> None:
            nonlocal ticks
            while not stop_heartbeat.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        def slow_db_op() -> str:
            time.sleep(0.12)
            storage.db.set_meta("slow_op", "completed")
            return "ok"

        hb_task = asyncio.create_task(heartbeat())
        try:
            coros = [
                storage.db.run(slow_db_op),
                *(
                    storage.tasks.aadd_event("ASYNC", f"event-{i}")
                    for i in range(25)
                ),
                *(
                    storage.sessions.aset_dm_cwd_session(9, "codex", f"/srv/proj-{i}", f"thr-{i}")
                    for i in range(15)
                ),
                *(
                    storage.db.aset_meta(f"k-{i}", f"v-{i}")
                    for i in range(15)
                ),
            ]
            results = await asyncio.gather(*coros)
        finally:
            stop_heartbeat.set()
            await hb_task

        assert results[0] == "ok"
        # Event loop kept ticking freely during the 120ms off-thread DB operation.
        assert ticks >= 5
        assert await storage.db.aget_meta("slow_op") == "completed"
        assert len(await storage.tasks.arecent_events(limit=50)) == 25
        assert len(await storage.sessions.alist_dm_cwd_sessions(9, engine="codex")) == 15


def test_multithreaded_claim_next_parallel_across_workspaces_serial_within(tmp_path: Path) -> None:
    with UnifiedStorage(tmp_path / "claim_threads.db") as storage:
        storage.sessions.ensure_chat(7, 9)
        workspaces = ["topic:-100:1", "topic:-100:2", "topic:-100:3"]
        first_wave_ids: dict[str, int] = {}
        second_wave_ids: dict[str, int] = {}

        for ws in workspaces:
            t1, pos1, _ = storage.tasks.enqueue(
                7, 9, f"thr-{ws}", f"{ws}-first", [], workspace_key=ws, topic_id=int(ws.split(":")[-1])
            )
            t2, pos2, _ = storage.tasks.enqueue(
                7, 9, f"thr-{ws}", f"{ws}-second", [], workspace_key=ws, topic_id=int(ws.split(":")[-1])
            )
            assert (pos1, pos2) == (1, 2)
            first_wave_ids[ws] = t1
            second_wave_ids[ws] = t2

        # 4 contending threads per workspace (12 total) racing simultaneously.
        contenders = [ws for ws in workspaces for _ in range(4)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            claimed = list(pool.map(lambda ws: storage.tasks.claim_next(workspace_key=ws), contenders))

        non_null = [item for item in claimed if item is not None]
        # Exactly 1 task per workspace claimed in wave 1 — no double-claim, full cross-ws parallelism.
        assert len(non_null) == 3
        claimed_by_ws = {str(item["workspace_key"]): int(item["id"]) for item in non_null}
        assert claimed_by_ws == first_wave_ids
        assert len(storage.tasks.list_active()) == 3

        # Another claim attempt on busy workspaces returns None.
        for ws in workspaces:
            assert storage.tasks.claim_next(workspace_key=ws) is None
        assert storage.tasks.claim_next() is None

        # Complete wave 1 and let global claim_next claim wave 2 concurrently across threads.
        for task_id in first_wave_ids.values():
            storage.tasks.complete(task_id, "done-1")

        with ThreadPoolExecutor(max_workers=8) as pool:
            wave2 = list(pool.map(lambda _: storage.tasks.claim_next(), range(8)))
        wave2_claimed = [item for item in wave2 if item is not None]
        assert len(wave2_claimed) == 3
        assert {str(item["workspace_key"]): int(item["id"]) for item in wave2_claimed} == second_wave_ids


@pytest.mark.asyncio
async def test_async_claim_next_and_receiving_isolation(tmp_path: Path) -> None:
    async with UnifiedStorage(tmp_path / "claim_async.db") as storage:
        storage.sessions.ensure_chat(7, 9)
        # ws:a has a RECEIVING task ahead of a QUEUED task; ws:b has a QUEUED task.
        recv_id, _, _ = storage.tasks.enqueue(
            7, 9, "thr-a", "receiving-a", [], status="RECEIVING", workspace_key="ws:a"
        )
        queued_a, _, _ = storage.tasks.enqueue(
            7, 9, "thr-a", "queued-a", [], status="QUEUED", workspace_key="ws:a"
        )
        queued_b, _, _ = storage.tasks.enqueue(
            7, 9, "thr-b", "queued-b", [], status="QUEUED", workspace_key="ws:b"
        )

        # Concurrent global claims must skip ws:a (blocked by RECEIVING) and claim ws:b exactly once.
        results = await asyncio.gather(*(storage.tasks.aclaim_next() for _ in range(5)))
        claimed = [r for r in results if r is not None]
        assert len(claimed) == 1
        assert int(claimed[0]["id"]) == queued_b
        assert await storage.tasks.aclaim_next(workspace_key="ws:a") is None
        assert recv_id < queued_a


# ---------------------------------------------------------------------------
# 6. Crash recovery & historical data pruning
# ---------------------------------------------------------------------------


def test_crash_recovery_tasks_deliveries_batches_and_inbox(tmp_path: Path) -> None:
    with UnifiedStorage(tmp_path / "recovery.db") as storage:
        storage.sessions.ensure_chat(7, 9)

        # Task recovery: RUNNING & STOPPING -> INTERRUPTED; QUEUED untouched.
        t_run, _, _ = storage.tasks.enqueue(7, 9, "thr-1", "running task", [], workspace_key="ws:1")
        t_stop, _, _ = storage.tasks.enqueue(7, 9, "thr-2", "stopping task", [], workspace_key="ws:2")
        t_queued, _, _ = storage.tasks.enqueue(7, 9, "thr-3", "queued task", [], workspace_key="ws:3")
        storage.tasks.claim_next(workspace_key="ws:1")
        storage.tasks.claim_next(workspace_key="ws:2")
        storage.tasks.set_stopping(t_stop)

        assert storage.tasks.recover_interrupted() == 2
        assert storage.tasks.active() is None
        assert storage.tasks.queue_count() == 1
        run_row = storage.tasks.task(t_run, 9)
        stop_row = storage.tasks.task(t_stop, 9)
        queued_row = storage.tasks.task(t_queued, 9)
        assert run_row is not None and run_row["status"] == "INTERRUPTED"
        assert stop_row is not None and stop_row["status"] == "INTERRUPTED"
        assert queued_row is not None and queued_row["status"] == "QUEUED"

        # Artifact delivery recovery: SENDING -> UNKNOWN, parts/resend lifecycle.
        a1 = storage.artifacts.add_artifact(
            t_run, 9, "report.pdf", "/tmp/report.pdf", "/vault/report.pdf", 128, "sha-1",
            workspace_key="ws:1", topic_id=10,
        )
        # Idempotent duplicate insert returns same artifact id.
        assert (
            storage.artifacts.add_artifact(
                t_run, 9, "report.pdf", "/tmp/report.pdf", "/vault/report.pdf", 128, "sha-1"
            )
            == a1
        )
        claimed_art = storage.artifacts.claim_artifact(9)
        assert claimed_art is not None and claimed_art["id"] == a1
        assert storage.artifacts.delivery_busy() is True
        assert storage.artifacts.recover_deliveries() == 1
        assert storage.artifacts.delivery_busy() is False
        recovered_art = storage.artifacts.get_artifact(a1, 9)
        assert recovered_art is not None and recovered_art["status"] == "UNKNOWN"
        assert storage.artifacts.resend_artifact(a1, 9) is True
        # Already READY cannot be resent again.
        assert storage.artifacts.resend_artifact(a1, 9) is False

        # Batch recovery & cancellation.
        batch = storage.batches.create_batch(9, "manual", group_id="alb-1", workspace_key="ws:1", topic_id=10)
        storage.batches.add_member(9, 501, batch["id"], json.dumps({"text": "hi"}))
        storage.batches.update_member(9, 501, "FAILED", "network", "[]")
        assert storage.batches.mark_submit_and_retry_failed(batch["id"]) is True
        assert storage.batches.list_members(batch["id"])[0]["state"] == "PENDING"
        storage.batches.set_batch_state(batch["id"], "SUBMITTING")
        assert storage.batches.recover_submitting() == 1
        reloaded_batch = storage.batches.get_batch(batch["id"])
        assert reloaded_batch is not None and reloaded_batch["state"] == "SUBMIT"
        storage.batches.set_batch_task(batch["id"], t_queued)
        assert storage.batches.cancel_batch(batch["id"]) is True
        assert storage.batches.has_closed_group(9, "alb-1") is True
        cancelled_task = storage.tasks.task(t_queued, 9)
        assert cancelled_task is not None and cancelled_task["status"] == "CANCELLED"

        # Inbox recovery: replayable=0 side-effect command is NEVER replayed!
        inserted = storage.inbox.enqueue_batch(
            [
                (100, b"encrypted-prompt", True),
                (101, b"encrypted-side-effect-cmd", True),
                (102, None, False),
            ],
            next_offset=103,
        )
        assert inserted == 3
        assert storage.inbox.get_offset() == 103
        # Offset never regresses on out-of-order batch.
        storage.inbox.enqueue_batch([], next_offset=50)
        assert storage.inbox.get_offset() == 103

        first_u = storage.inbox.next_received()
        assert first_u is not None and first_u.update_id == 100
        storage.inbox.mark_processing(100, replayable=True)
        storage.inbox.mark_processing(101, replayable=False)

        assert storage.inbox.recover_processing() == 2
        u100 = storage.inbox.get_update(100)
        u101 = storage.inbox.get_update(101)
        u102 = storage.inbox.get_update(102)
        assert u100 is not None and u100.state == "RECEIVED"
        assert u101 is not None and u101.state == "UNCERTAIN"
        assert u102 is not None and u102.state == "DONE" and u102.payload is None

        # Non-replayable update MUST NOT be retried.
        assert storage.inbox.retry_replayable(101) == 0
        u101_after = storage.inbox.get_update(101)
        assert u101_after is not None and u101_after.state == "UNCERTAIN"

        # Replayable update CAN be manually retried if UNCERTAIN, and mark_done wipes payload.
        storage.inbox.mark_uncertain(100, "TransientError")
        assert storage.inbox.retry_replayable(100) == 1
        assert storage.inbox.mark_done(100) is True
        u100_done = storage.inbox.get_update(100)
        assert u100_done is not None and u100_done.state == "DONE" and u100_done.payload is None


def test_pending_reply_survives_pruning_until_acknowledged(tmp_path: Path) -> None:
    with UnifiedStorage(tmp_path / "pending.db") as storage:
        storage.sessions.ensure_chat(7, 9)
        tid, _, _ = storage.tasks.enqueue(7, 9, "thr", "work", [])
        assert storage.tasks.claim_next()
        storage.tasks.complete(tid, "result")
        with storage.db.transaction() as conn:
            conn.execute("UPDATE tasks SET completed_at=1 WHERE id=?", (tid,))
        assert storage.prune_old_records(keep_tasks=0)["tasks"] == 0
        assert storage.tasks.pending_replies()[0]["final_response"] == "result"
        storage.tasks.acknowledge_reply(tid)
        storage.tasks.complete(tid, "late duplicate")
        assert not storage.tasks.pending_replies()
        assert storage.prune_old_records(keep_tasks=0)["tasks"] == 1


def test_prune_old_records_respects_fk_references_and_retention(tmp_path: Path) -> None:
    with UnifiedStorage(tmp_path / "prune.db") as storage:
        storage.sessions.ensure_chat(7, 9)
        now = int(time.time())
        old_ts = now - 200 * 86400
        fresh_ts = now - 2 * 86400

        # Create 4 old completed tasks + 1 fresh completed task + 1 old queued task.
        t_prunable, _, _ = storage.tasks.enqueue(7, 9, "thr", "old prunable", [])
        t_with_art, _, _ = storage.tasks.enqueue(7, 9, "thr", "old with artifact", [])
        t_with_batch, _, _ = storage.tasks.enqueue(7, 9, "thr", "old with batch", [])
        t_kept_tail, _, _ = storage.tasks.enqueue(7, 9, "thr", "old within keep_tasks", [])
        t_fresh, _, _ = storage.tasks.enqueue(7, 9, "thr", "fresh done", [])
        t_old_queued, _, _ = storage.tasks.enqueue(7, 9, "thr", "old queued", [])

        # Attach artifact to t_with_art.
        storage.artifacts.add_artifact(
            t_with_art, 9, "keep.txt", "/tmp/keep.txt", "/vault/keep.txt", 10, "sha-keep"
        )
        # Attach submitted batch to t_with_batch.
        linked_batch = storage.batches.create_batch(9, "manual")
        storage.batches.set_batch_task(linked_batch["id"], t_with_batch)
        storage.batches.set_batch_state(linked_batch["id"], "SUBMITTED")
        storage.batches.add_member(9, 10, linked_batch["id"], "{}")

        # Create an old unlinked cancelled batch (should be pruned along with its member).
        stale_batch = storage.batches.create_batch(9, "manual")
        storage.batches.add_member(9, 11, stale_batch["id"], "{}")
        storage.batches.set_batch_state(stale_batch["id"], "CANCELLED")

        # Create an old OPEN batch (must NOT be pruned).
        open_batch = storage.batches.create_batch(9, "manual")
        storage.batches.add_member(9, 12, open_batch["id"], "{}")

        # Backdate rows directly to test retention boundaries cleanly.
        with storage.db.transaction() as conn:
            for tid in (t_prunable, t_with_art, t_with_batch, t_kept_tail):
                conn.execute(
                    "UPDATE tasks SET status='DONE', created_at=?, completed_at=? WHERE id=?",
                    (old_ts, old_ts, tid),
                )
            conn.execute(
                "UPDATE tasks SET status='DONE', created_at=?, completed_at=? WHERE id=?",
                (fresh_ts, fresh_ts, t_fresh),
            )
            conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (old_ts, t_old_queued))
            conn.execute("UPDATE upload_batches SET updated_at=? WHERE id IN (?, ?, ?)", (float(old_ts), linked_batch["id"], stale_batch["id"], open_batch["id"]))

            # Events: 1 old, 1 fresh.
            conn.execute("INSERT INTO events(task_id, kind, summary, created_at) VALUES(NULL, 'OLD', 'old', ?)", (old_ts,))
            conn.execute("INSERT INTO events(task_id, kind, summary, created_at) VALUES(NULL, 'NEW', 'new', ?)", (fresh_ts,))

            # Inbound updates: 1 old DONE (prune), 1 old UNCERTAIN (keep), 1 fresh DONE (keep).
            conn.execute("INSERT INTO inbound_updates VALUES(1, NULL, 'DONE', 0, ?, NULL)", (old_ts,))
            conn.execute("INSERT INTO inbound_updates VALUES(2, NULL, 'UNCERTAIN', 0, ?, 'err')", (old_ts,))
            conn.execute("INSERT INTO inbound_updates VALUES(3, NULL, 'DONE', 0, ?, NULL)", (fresh_ts,))

            # Goals: 1 old completed (prune), 1 old active (keep), 1 fresh completed (keep).
            conn.execute(
                """
                INSERT INTO goals(goal_id, workspace_key, chat_id, engine, session_id, objective, status, created_at, updated_at, completed_at)
                VALUES('g-old-done', 'dm:9', 9, 'codex', 's1', 'old done', 'completed', ?, ?, ?),
                      ('g-old-active', 'dm:9', 9, 'codex', 's2', 'old active', 'active', ?, ?, NULL),
                      ('g-fresh-done', 'dm:9', 9, 'codex', 's3', 'fresh done', 'completed', ?, ?, ?)
                """,
                (old_ts, old_ts, old_ts, old_ts, old_ts, fresh_ts, fresh_ts, fresh_ts),
            )

        # keep_tasks=3 protects t_kept_tail, t_fresh, t_old_queued; among the older 3,
        # only t_prunable has neither artifact nor upload_batch references.
        result = storage.prune_old_records(
            event_days=90,
            task_days=180,
            keep_tasks=3,
            goal_days=90,
            inbound_days=30,
            batch_days=30,
        )
        assert result == {
            "events": 1,
            "inbound": 1,
            "goals": 1,
            "batches": 1,
            "tasks": 1,
        }

        # Verify preserved vs pruned rows.
        assert storage.tasks.task(t_prunable, 9) is None
        assert storage.tasks.task(t_with_art, 9) is not None
        assert storage.tasks.task(t_with_batch, 9) is not None
        assert storage.tasks.task(t_kept_tail, 9) is not None
        assert storage.tasks.task(t_fresh, 9) is not None
        assert storage.tasks.task(t_old_queued, 9) is not None

        assert storage.batches.get_batch(stale_batch["id"]) is None
        assert storage.batches.has_member(9, 11) is False
        assert storage.batches.get_batch(linked_batch["id"]) is not None
        assert storage.batches.get_batch(open_batch["id"]) is not None

        assert storage.inbox.get_update(1) is None
        assert storage.inbox.get_update(2) is not None
        assert storage.inbox.get_update(3) is not None

        assert storage.goals.get_goal("g-old-done") is None
        assert storage.goals.get_goal("g-old-active") is not None
        assert storage.goals.get_goal("g-fresh-done") is not None


# ---------------------------------------------------------------------------
# 7. Store compatibility facade regression & interoperability
# ---------------------------------------------------------------------------


def test_store_facade_full_compatibility_and_interop_with_unified_storage(tmp_path: Path) -> None:
    db_path = tmp_path / "compat.db"
    store = Store(db_path)
    try:
        assert store.healthy() is True
        assert store.db.schema_version() == LATEST_SCHEMA_VERSION

        defaults = ChatSettings("gpt-5.4", "high", "xhigh", True, "codex", "sonnet", "high", True)
        store.ensure_chat(7, 9, defaults)
        assert store.chat_settings(9) == defaults
        assert store.active_engine(9) == "codex"
        store.set_active_engine(9, "claude")
        assert store.active_engine(9) == "claude"
        store.select_claude_session(9, "cld-sess-1", baseline=4)
        assert store.engine_session(9, "claude") == "cld-sess-1"
        assert store.claude_conversation_key(9) == "cld-sess-1"
        assert store.thread_task_number("cld-sess-1") == 4

        store.set_workdir(9, "claude", "/srv/claude")
        assert store.workdir(9, "claude") == "/srv/claude"

        # Enqueue with source_ref deduplication.
        t1, pos1, num1 = store.enqueue(
            7, 9, "cld-sess-1", "compat task", [{"path": "/tmp/a.txt"}],
            engine="claude", session_id="cld-sess-1", source_ref="msg:9:1001",
            codex_prompt_ref="rev-1",
        )
        t1_dup, pos_dup, num_dup = store.enqueue(
            7, 9, "cld-sess-1", "compat task", [],
            engine="claude", session_id="cld-sess-1", source_ref="msg:9:1001",
        )
        assert (t1_dup, pos_dup, num_dup) == (t1, 0, num1)
        assert pos1 == 1 and num1 == 5
        assert store.codex_prompt_references() == {"rev-1"}

        claimed = store.claim_next()
        assert claimed is not None and claimed["id"] == t1
        assert claimed["attachments"] == [{"path": "/tmp/a.txt"}]
        store.set_task_directory(t1, "/tmp/out")
        store.complete(t1, "done via facade")
        assert len(store.uncollected_outputs()) == 1
        store.mark_files_collected(t1)
        assert store.uncollected_outputs() == []

        # Artifact parts via facade.
        art_id = store.add_artifact(t1, 9, "out.bin", "/tmp/out.bin", "/vault/out.bin", 2048, "digest-1")
        store.save_artifact_parts(art_id, [(1, "/vault/p1", "d1", 1024), (2, "/vault/p2", "d2", 1024)])
        store.begin_part_attempt(art_id, 1)
        store.acknowledge_part(art_id, 1, 777, "file-id-1")
        parts = store.artifact_parts(art_id)
        assert len(parts) == 2
        assert parts[0]["attempts"] == 1 and parts[0]["message_id"] == 777

        # Meta batch & prompt state via facade.
        store.set_meta_batch({"k1": "v1", "k2": "v2"})
        assert store.get_meta("k1") == "v1"
        assert store.get_meta("k2") == "v2"
        store.set_codex_prompt_state(enabled=True, updated_at=123456, length=12, sha256="abc")
        assert store.codex_prompt_state()["enabled"] == 1

        # Interop: UnifiedStorage sees everything written via Store immediately.
        with UnifiedStorage(db_path) as unified:
            assert unified.tasks.last_task() is not None
            assert unified.tasks.last_task()["id"] == t1  # type: ignore[index]
            assert unified.sessions.engine_session(9, "claude") == "cld-sess-1"
            assert unified.db.get_meta("k1") == "v1"

        # Legacy connect() context manager closes SQLite connection cleanly on exit.
        with store.connect() as conn:
            assert int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_async_repositories_delivered_resend_and_closed_db_guard(tmp_path: Path) -> None:
    storage = UnifiedStorage(tmp_path / "async_repos.db")
    try:
        assert await storage.ahealthy() is True
        assert await storage.aschema_version() == LATEST_SCHEMA_VERSION
        assert len(await storage.aapplied_migrations()) == 6

        await storage.db.aset_meta_batch({"alpha": "1", "beta": "2"})
        assert await storage.db.aget_meta("alpha") == "1"
        assert await storage.db.aget_meta("missing", "fallback") == "fallback"

        await storage.sessions.aensure_chat(7, 9)
        await storage.sessions.aupdate_chat_settings(9, model="gpt-5.4", reasoning_effort="high")
        settings = await storage.sessions.achat_settings(9)
        assert settings.for_engine("codex")[0] == "gpt-5.4"
        assert settings.for_engine("claude")[0] == "sonnet"

        # Workspace-scoped queued_tasks & clear_queue, plus batch_id enqueue commit/rejection.
        b_ok = await storage.batches.acreate_batch(9, "manual", workspace_key="ws:ok", topic_id=1)
        await storage.batches.aadd_member(9, 701, b_ok["id"], "{}")
        await storage.batches.aset_progress_id(b_ok["id"], 999)
        assert await storage.batches.amember_count(b_ok["id"]) == 1
        assert len(await storage.batches.aopen_batches(9, workspace_key="ws:ok")) == 1
        t_batch, _, _ = await storage.tasks.aenqueue(
            7, 9, "thr-ok", "from batch", [], batch_id=b_ok["id"], workspace_key="ws:ok", topic_id=1
        )
        b_after = await storage.batches.aget_batch(b_ok["id"])
        assert b_after is not None and b_after["state"] == "SUBMITTED" and b_after["task_id"] == t_batch

        b_cancel = await storage.batches.acreate_batch(9, "manual", workspace_key="ws:ok", topic_id=1)
        assert await storage.batches.acancel_batch(b_cancel["id"]) is True
        with pytest.raises(ValueError, match="批次已取消"):
            await storage.tasks.aenqueue(
                7, 9, "thr-ok", "should fail", [], batch_id=b_cancel["id"], workspace_key="ws:ok"
            )

        await storage.tasks.aenqueue(7, 9, "thr-other", "other ws", [], workspace_key="ws:other")
        assert len(await storage.tasks.aqueued_tasks(workspace_key="ws:ok")) == 1
        assert await storage.tasks.aclear_queue(workspace_key="ws:ok") == 1
        assert await storage.tasks.aqueue_count(workspace_key="ws:ok") == 0
        assert await storage.tasks.aqueue_count(workspace_key="ws:other") == 1

        # Artifact resend after DELIVERED clears message_id/file_id on parts.
        art_id = await storage.artifacts.aadd_artifact(
            t_batch, 9, "bundle.tar", "/tmp/bundle.tar", "/vault/bundle.tar", 512, "sha-bundle"
        )
        await storage.artifacts.asave_part(art_id, 1, "/vault/bundle.part1", "sha-p1", 512)
        await storage.artifacts.abegin_part_attempt(art_id, 1)
        await storage.artifacts.aacknowledge_part(art_id, 1, 888, "fid-888")
        await storage.artifacts.aset_state(art_id, "DELIVERED")
        assert len(await storage.artifacts.alist_task_artifacts(t_batch, 9)) == 1
        assert len(await storage.artifacts.alist_artifacts(9)) == 1
        assert await storage.artifacts.aresend_artifact(art_id, 9) is True
        parts = await storage.artifacts.alist_parts(art_id)
        assert parts[0]["message_id"] is None and parts[0]["file_id"] is None

        # Inbox async summary & pruning.
        await storage.inbox.aenqueue_batch([(900, b"enc", True)], next_offset=901)
        await storage.inbox.amark_processing(900, replayable=False)
        await storage.inbox.amark_uncertain(900, "RuntimeError")
        summary = await storage.inbox.asummary()
        assert len(summary) == 1 and summary[0]["update_id"] == 900
        assert await storage.inbox.aget_offset() == 901

        pruned = await storage.aprune_old_records()
        assert set(pruned.keys()) == {"events", "inbound", "goals", "batches", "tasks"}
    finally:
        await storage.aclose()

    with pytest.raises(RuntimeError, match="closed"):
        await storage.db.aget_meta("alpha")


# ---------------------------------------------------------------------------
# 8. SEC-P8-01 GoalStore write-boundary sanitization & migration v4 tests
# ---------------------------------------------------------------------------


def test_goal_store_write_boundary_strips_nested_sensitive_keys_and_redacts_patterns(
    tmp_path: Path,
) -> None:
    from codex_tg.storage import (
        is_sensitive_metadata_key,
        redact_secret_patterns,
        sanitize_engine_goal_metadata,
        sanitize_metadata,
        sanitize_metadata_json,
    )

    sentinel_sk = "sk-test-sentinel-key01"
    sentinel_proj = "sk-proj-" + "sentinel" + "_" + "0123456789" * 3
    sentinel_ant = "sk-ant-" + "sentinel" + "_" + "abcdefghij" * 3
    sentinel_bearer = "bearer-sentinel-9876543210"
    sentinel_bot = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    sentinel_url_pass = "superSecretPass99"
    sentinel_pem = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC\n"
        "-----END " + "PRIVATE KEY-----"
    )
    sentinel_gh = "ghp_" + "Z" * 32
    sentinel_aws = "AKIA" + "IOSFODNN7EXAMPLE"

    # Key classification edge cases: sensitive keys blocked, token metrics & structural keys kept.
    for sensitive_key in (
        "endpoint",
        "EndPoint",
        "ENDPOINT_CFG",
        "api_key",
        "apikey",
        "APIKey",
        "X-API-Key",
        "auth_token",
        "AuthToken",
        "bot_token",
        "access_token",
        "refresh_token",
        "token",
        "Token",
        "custom_token",
        "max_auth_token",
        "secret",
        "clientSecret",
        "password",
        "passwd",
        "passphrase",
        "authorization",
        "auth",
        "headers",
        "request_header",
        "credentials",
        "credential",
        "private_key",
        "privateKey",
        "signing_key",
        "key",
        "bearer",
        "cookie",
        "Set-Cookie",
    ):
        assert is_sensitive_metadata_key(sensitive_key) is True, sensitive_key

    for safe_key in (
        "",
        "___",
        "token_budget",
        "tokenBudget",
        "tokens_used",
        "tokensUsed",
        "max_tokens",
        "maxTokens",
        "maxtokens",
        "context_tokens",
        "token_count",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "auto_compact_token_limit",
        "workspace_key",
        "cwd",
        "model",
        "effort",
        "task_id",
        "thread_id",
        "session_id",
        "author",
        "authorized_groups",
        "public_key",
    ):
        assert is_sensitive_metadata_key(safe_key) is False, safe_key

    # Engine fail-closed helper preserves allowlisted keys only and handles empty input.
    assert sanitize_engine_goal_metadata(None) is None
    assert sanitize_engine_goal_metadata({}) is None
    assert sanitize_engine_goal_metadata({"endpoint": {"api_key": sentinel_sk}}) == {}
    assert sanitize_metadata(None) == {}
    assert sanitize_metadata_json(None) == "{}"
    assert sanitize_metadata_json("   ") == "{}"
    assert redact_secret_patterns("") == ""
    assert redact_secret_patterns("basic configuration https://relay.example.invalid/v1") == (
        "basic configuration https://relay.example.invalid/v1"
    )

    # Deep nesting guard prevents runaway recursion.
    deep: dict[str, object] = {"leaf": "ok"}
    for _ in range(40):
        deep = {"nested": deep}
    sanitized_deep = sanitize_metadata(deep)
    assert "[TRUNCATED]" in json.dumps(sanitized_deep)

    with UnifiedStorage(tmp_path / "goal_boundary.db") as storage:
        dirty_metadata = {
            "chat_id": 42,
            "topic_id": 7,
            "task_id": 1001,
            "workspace_key": "topic:-10042:7",
            "cwd": "/srv/repo",
            "model": "gpt-5.4",
            "effort": "high",
            "token_budget": 500_000,
            "tokens_used": 12_345,
            "max_tokens": 128_000,
            "context_tokens": 64_000,
            "token_count": 999,
            "endpoint": {
                "base_url": "https://relay.example.invalid/v1",
                "api_key": sentinel_sk,
                "auth_token": sentinel_bearer,
            },
            "EndPoint": {"APIKey": sentinel_proj},
            "Authorization": f"Bearer {sentinel_bearer}",
            "headers": {"X-API-Key": sentinel_ant, "Cookie": "sid=opaque-cookie-1"},
            "Credentials": {"Password": "opaque-password-1", "Passwd": "opaque-passwd-2"},
            "PrivateKey": sentinel_pem,
            "Token": "opaque-bare-token-1",
            "nested_steps": [
                {
                    "step": "verify",
                    "api_key": "opaque-nested-list-key",
                    "note": f"relay {sentinel_sk} / {sentinel_proj} / {sentinel_ant}",
                },
                (
                    {
                        "BotToken": sentinel_bot,
                        "url": f"https://admin:{sentinel_url_pass}@relay.example.invalid/v1",
                        "pem": sentinel_pem,
                        "bearer_line": f"Bearer {sentinel_bearer}",
                        "bot_line": f"bot={sentinel_bot}",
                        "gh_aws": f"{sentinel_gh} {sentinel_aws}",
                    },
                ),
            ],
        }

        rec = storage.goals.upsert_goal(
            "goal-boundary-1",
            "topic:-10042:7",
            -10042,
            "codex",
            "sess-boundary-1",
            "Verify write boundary sanitization",
            topic_id=7,
            detail=(
                f"Failed with {sentinel_sk}, Authorization: Bearer {sentinel_bearer}, "
                f"bot {sentinel_bot}, https://u:{sentinel_url_pass}@relay.example.invalid/v1"
            ),
            metadata=dirty_metadata,
        )

        # Safe keys and token-accounting metrics are preserved.
        assert rec.metadata["chat_id"] == 42
        assert rec.metadata["task_id"] == 1001
        assert rec.metadata["workspace_key"] == "topic:-10042:7"
        assert rec.metadata["cwd"] == "/srv/repo"
        assert rec.metadata["model"] == "gpt-5.4"
        assert rec.metadata["effort"] == "high"
        assert rec.metadata["token_budget"] == 500_000
        assert rec.metadata["tokens_used"] == 12_345
        assert rec.metadata["max_tokens"] == 128_000
        assert rec.metadata["context_tokens"] == 64_000
        assert rec.metadata["token_count"] == 999

        # Sensitive keys are completely absent at every depth.
        for dropped in (
            "endpoint",
            "EndPoint",
            "Authorization",
            "headers",
            "Credentials",
            "PrivateKey",
            "Token",
        ):
            assert dropped not in rec.metadata

        # Inspect raw SQLite row directly to verify zero plaintext leakage on disk.
        with storage.db.connect() as conn:
            raw_row = conn.execute(
                "SELECT metadata_json, detail FROM goals WHERE goal_id=?",
                ("goal-boundary-1",),
            ).fetchone()
        assert raw_row is not None
        raw_blob = f"{raw_row['metadata_json']}\n{raw_row['detail']}"
        for secret_fragment in (
            sentinel_sk,
            sentinel_proj,
            sentinel_ant,
            sentinel_bearer,
            sentinel_bot,
            sentinel_url_pass,
            "MIIEvgIBADANBgkqhkiG9w0",
            sentinel_gh,
            sentinel_aws,
            "opaque-cookie-1",
            "opaque-password-1",
            "opaque-passwd-2",
            "opaque-bare-token-1",
            "opaque-nested-list-key",
        ):
            assert secret_fragment not in raw_blob

        assert "[REDACTED_API_KEY]" in str(raw_row["metadata_json"])
        assert "[REDACTED_PRIVATE_KEY]" in str(raw_row["metadata_json"])
        assert "[REDACTED_BOT_TOKEN]" in str(raw_row["metadata_json"])
        assert "https://[REDACTED]@relay.example.invalid/v1" in str(raw_row["metadata_json"])

        # update_progress, recover_interrupted_goals, and clear_goal also scrub metadata & detail.
        progressed = storage.goals.update_progress(
            "goal-boundary-1",
            detail=f"Retry failed with X-API-Key: {sentinel_sk} and basic configuration",
            metadata={"phase": "retry", "endpoint": {"api_key": "opaque-retry-key"}, "max_tokens": 64000},
        )
        assert progressed is not None
        assert progressed.metadata == {"phase": "retry", "max_tokens": 64000}
        assert progressed.detail is not None
        assert sentinel_sk not in progressed.detail
        assert "basic configuration" in progressed.detail

        storage.goals.recover_interrupted_goals(reason=f"Restarted near {sentinel_sk}")
        recovered = storage.goals.get_goal("goal-boundary-1")
        assert recovered is not None and recovered.detail is not None
        assert sentinel_sk not in recovered.detail
        assert "[REDACTED_API_KEY]" in recovered.detail

        storage.goals.clear_goal("sess-boundary-1", detail=f"Cleared after Bearer {sentinel_bearer}")
        cleared = storage.goals.get_goal("goal-boundary-1")
        assert cleared is not None and cleared.detail is not None
        assert sentinel_bearer not in cleared.detail


def test_migration_v4_sanitizes_legacy_goal_metadata_and_is_idempotent(tmp_path: Path) -> None:
    from codex_tg.storage.migrations import _apply_v4_sanitize_goal_metadata

    sentinel_codex_key = "sk-proj-" + "legacycodex" + "_" + "1234567890" * 3
    sentinel_opaque_key = "opaque-legacy-relay-secret-998877"
    sentinel_bearer = "legacy-bearer-token-abcdef123456"
    sentinel_bot = "987654321:" + "ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210"
    sentinel_url_pass = "legacyUrlPass42"

    # Gracefully handles a DB that does not have a goals table yet.
    no_goals_conn = sqlite3.connect(tmp_path / "no_goals.db")
    try:
        _apply_v4_sanitize_goal_metadata(no_goals_conn)
    finally:
        no_goals_conn.close()

    # Initialize a simulated v3.0.0-v3.0.3 database at schema version 3.
    db_path = tmp_path / "upgrade_v3_to_v4.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        applied_v3 = apply_migrations(conn, target_version=3)
        assert [m.version for m in applied_v3] == [1, 2, 3]
        assert int(conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]) == 3

        now = int(time.time())
        dirty_codex_meta = json.dumps(
            {
                "chat_id": 100,
                "topic_id": 5,
                "task_id": 77,
                "cwd": "/srv/project",
                "model": "gpt-5.4",
                "effort": "high",
                "token_budget": 300_000,
                "tokens_used": 10_000,
                "max_tokens": 128_000,
                "endpoint": {
                    "engine": "codex",
                    "base_url": "https://relay.example.invalid/v1",
                    "api_key": sentinel_codex_key,
                    "auth": "api_key",
                },
                "auth_token": sentinel_bearer,
            },
            ensure_ascii=False,
        )
        dirty_nested_meta = json.dumps(
            {
                "phase": "verify",
                "items": [
                    {"APIKey": sentinel_opaque_key, "label": "step-1"},
                    {"note": f"bot={sentinel_bot} https://user:{sentinel_url_pass}@relay.example.invalid/v1"},
                ],
            },
            ensure_ascii=False,
        )
        clean_meta = json.dumps(
            {"chat_id": 100, "cwd": "/srv/clean", "model": "sonnet", "effort": "medium"},
            ensure_ascii=False,
        )
        non_dict_meta = json.dumps([sentinel_codex_key, {"api_key": sentinel_opaque_key}])
        corrupt_meta = f'not-valid-json {{"endpoint": {{"api_key": "{sentinel_opaque_key}"'

        conn.execute(
            """
            INSERT INTO goals(
                goal_id, workspace_key, chat_id, topic_id, engine, session_id,
                objective, status, detail, metadata_json, created_at, updated_at
            ) VALUES
                ('g-dirty-codex', 'dm:100', 100, 5, 'codex', 's-1', 'Fix leak', 'completed', ?, ?, ?, ?),
                ('g-dirty-nested', 'dm:100', 100, NULL, 'claude', 's-2', 'Audit', 'paused', 'normal detail', ?, ?, ?),
                ('g-clean', 'dm:100', 100, NULL, 'claude', 's-3', 'Clean', 'completed', 'All checks green', ?, ?, ?),
                ('g-non-dict', 'dm:100', 100, NULL, 'codex', 's-4', 'NonDict', 'failed', NULL, ?, ?, ?),
                ('g-corrupt', 'dm:100', 100, NULL, 'codex', 's-5', 'Corrupt', 'failed', NULL, ?, ?, ?)
            """,
            (
                f"RPC failed: {sentinel_codex_key}",
                dirty_codex_meta,
                now,
                now,
                dirty_nested_meta,
                now,
                now,
                clean_meta,
                now,
                now,
                non_dict_meta,
                now,
                now,
                corrupt_meta,
                now,
                now,
            ),
        )

        # Upgrade smoothly from v3 -> v4.
        applied_v4 = apply_migrations(conn, target_version=4)
        assert [m.version for m in applied_v4] == [4]
        assert applied_v4[0].name == "v4_sanitize_goal_metadata"
        assert int(conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]) == 4

        rows = {
            str(r[0]): (str(r[1]), r[2])
            for r in conn.execute("SELECT goal_id, metadata_json, detail FROM goals").fetchall()
        }

        # Zero sentinel fragments or 'endpoint' key anywhere across all rows.
        all_text = "\n".join(f"{meta}\n{detail or ''}" for meta, detail in rows.values())
        for leaked in (
            sentinel_codex_key,
            sentinel_opaque_key,
            sentinel_bearer,
            sentinel_bot,
            sentinel_url_pass,
            '"endpoint"',
        ):
            assert leaked not in all_text

        # Legitimate fields preserved on dirty and clean rows alike.
        codex_meta_after = json.loads(rows["g-dirty-codex"][0])
        assert codex_meta_after == {
            "chat_id": 100,
            "topic_id": 5,
            "task_id": 77,
            "cwd": "/srv/project",
            "model": "gpt-5.4",
            "effort": "high",
            "token_budget": 300_000,
            "tokens_used": 10_000,
            "max_tokens": 128_000,
        }
        assert rows["g-dirty-codex"][1] == "RPC failed: [REDACTED_API_KEY]"

        nested_meta_after = json.loads(rows["g-dirty-nested"][0])
        assert nested_meta_after["phase"] == "verify"
        assert nested_meta_after["items"][0] == {"label": "step-1"}
        assert "[REDACTED_BOT_TOKEN]" in nested_meta_after["items"][1]["note"]
        assert "https://[REDACTED]@relay.example.invalid/v1" in nested_meta_after["items"][1]["note"]
        assert rows["g-dirty-nested"][1] == "normal detail"

        assert json.loads(rows["g-clean"][0]) == {
            "chat_id": 100,
            "cwd": "/srv/clean",
            "model": "sonnet",
            "effort": "medium",
        }
        assert rows["g-clean"][1] == "All checks green"

        # Non-dict JSON and malformed non-JSON normalized cleanly to '{}'.
        assert rows["g-non-dict"][0] == "{}"
        assert rows["g-corrupt"][0] == "{}"

        # Re-running apply_migrations up to v4 is strictly idempotent.
        assert apply_migrations(conn, target_version=4) == []
        rows_again = {
            str(r[0]): (str(r[1]), r[2])
            for r in conn.execute("SELECT goal_id, metadata_json, detail FROM goals").fetchall()
        }
        assert rows_again == rows
    finally:
        conn.close()


def test_redact_secret_patterns_adversarial_urls_headers_pem_and_basic_auth() -> None:
    """Adversarial redaction checks for Telegram URLs, quoted headers, truncated/repeated PEM, Basic =/==, and URL ?/#."""
    from codex_tg.storage import redact_secret_patterns

    # 1) Telegram Bot API URL embedded /bot<digits>:<token> (case-insensitive) + trailing hyphen bare token.
    bot_tok = "123456789:" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    tg_url = f"https://api.telegram.org/bot{bot_tok}/sendMessage"
    assert redact_secret_patterns(tg_url) == "https://api.telegram.org/bot[REDACTED_BOT_TOKEN]/sendMessage"
    tg_url_upper = f"https://api.telegram.org/BOT{bot_tok}/getUpdates"
    assert redact_secret_patterns(tg_url_upper) == "https://api.telegram.org/BOT[REDACTED_BOT_TOKEN]/getUpdates"
    bare_hyphen_tok = bot_tok + "-"
    assert redact_secret_patterns(f"tok={bare_hyphen_tok}") == "tok=[REDACTED_BOT_TOKEN]"

    # 2) Quoted JSON/dict X-API-Key & Authorization headers + ApiKey scheme, plus strict idempotency.
    header_cases = (
        ('{"X-API-Key": "opaque-secret-01"}', '{"X-API-Key": "[REDACTED]"}'),
        ("{'x-api-key': 'opaque-secret-02'}", "{'x-api-key': '[REDACTED]'}"),
        ('x-api-key="opaque-secret-03"', 'x-api-key="[REDACTED]"'),
        ("{'Authorization': 'Basic dXNlcjpwYXNz'}", "{'Authorization': 'Basic [REDACTED]'}"),
        ("Authorization: ApiKey opaque-apikey-04", "Authorization: ApiKey [REDACTED]"),
        ('{"authorization": "ApiKey opaque-apikey-05"}', '{"authorization": "ApiKey [REDACTED]"}'),
    )
    for raw_hdr, expected_hdr in header_cases:
        once = redact_secret_patterns(raw_hdr)
        assert once == expected_hdr, f"{raw_hdr!r} -> {once!r}"
        assert redact_secret_patterns(once) == expected_hdr

    # 3) Truncated multi-line PEM private key body scrubbed + O(N) anti-backtracking on 1500 repeated headers.
    pem_line_1 = "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC"
    pem_line_2 = "9k3j4h5g6f7d8s9a0p1o2i3u4y5t6r7e8w9q0z1x2c3v4b5n6m"
    truncated_pem = (
        "key dump:\n"
        "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        f"{pem_line_1}\n"
        f"{pem_line_2}\n"
        "trailing summary line"
    )
    scrubbed_pem = redact_secret_patterns(truncated_pem)
    assert pem_line_1 not in scrubbed_pem
    assert pem_line_2 not in scrubbed_pem
    assert "[REDACTED_PRIVATE_KEY]" in scrubbed_pem
    assert "trailing summary line" in scrubbed_pem

    repeated_headers = ("-----BEGIN " + "PRIVATE KEY-----\n") * 1500
    t0 = time.perf_counter()
    scrubbed_repeated = redact_secret_patterns(repeated_headers)
    elapsed_headers = time.perf_counter() - t0
    assert elapsed_headers < 0.2, f"PEM redaction took too long ({elapsed_headers:.3f}s)"
    assert "PRIVATE KEY" not in scrubbed_repeated
    assert scrubbed_repeated.count("[REDACTED_PRIVATE_KEY]") == 1500

    repeated_truncated = ("-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 48 + "\n") * 1500
    t1 = time.perf_counter()
    scrubbed_repeated_body = redact_secret_patterns(repeated_truncated)
    elapsed_body = time.perf_counter() - t1
    assert elapsed_body < 0.5, f"Truncated PEM redaction took too long ({elapsed_body:.3f}s)"
    assert "A" * 16 not in scrubbed_repeated_body
    assert scrubbed_repeated_body.count("[REDACTED_PRIVATE_KEY]") == 1500

    # 4) Basic Auth '=' and '==' padding completely redacted without leftover '=',
    #    and URL query/fragment '@' emails are not falsely redacted.
    for basic_sample in (
        "Basic dXNlcjE6cGFzczE=",
        "Basic YWJjMTIzNDU=",
        "Basic dXNlcjE6cA==",
    ):
        redacted = redact_secret_patterns(basic_sample)
        assert redacted == "Basic [REDACTED]", f"{basic_sample!r} -> {redacted!r}"
        assert redact_secret_patterns(redacted) == "Basic [REDACTED]"

    assert redact_secret_patterns("basic configuration") == "basic configuration"
    assert redact_secret_patterns("Basic configuration") == "Basic configuration"

    query_email_url = "https://relay.example.com?email=alice@example.com"
    fragment_at_url = "https://relay.example.com#section@top"
    assert redact_secret_patterns(query_email_url) == query_email_url
    assert redact_secret_patterns(fragment_at_url) == fragment_at_url

    creds_and_query_url = "https://admin:pass99@relay.example.com/v1?email=alice@example.com"
    assert (
        redact_secret_patterns(creds_and_query_url)
        == "https://[REDACTED]@relay.example.com/v1?email=alice@example.com"
    )


# ---------------------------------------------------------------------------
# 9. Migration v5: Legacy v2.4.1 (1883594) backfill, idempotency & v1-v4 checksum lock
# ---------------------------------------------------------------------------


def test_historical_v1_to_v4_migration_checksums_remain_immutable() -> None:
    expected = {
        1: ("v1_unified_core_schema", "91c7fcecce82fa704c2a069a4cac6f2f2b4e962ca86c1b2bb6f86cb82e4f64bb"),
        2: ("v2_workspaces_groups_dm_cwd", "17c2f5e643998b7ae3b89eb0ac14c9734e275d31f28950219e74243eddfa944d"),
        3: ("v3_goals_and_runtime_indexes", "a1ee812fdcea76ad846c9def33a79429c539f6a844ef343f04dc4232f8f8d8b0"),
        4: ("v4_sanitize_goal_metadata", "d2fd8fa9466b2b07a2eb6b5b3a88f7167b2a23ba3e6229124aa98ed0d28930c2"),
    }
    by_version = {m.version: m for m in MIGRATIONS}
    for version, (name, checksum) in expected.items():
        migration = by_version[version]
        assert migration.name == name
        assert compute_migration_checksum(migration) == checksum


def test_migration_v5_backfills_authentic_v241_schema_and_protects_groups(tmp_path: Path) -> None:
    from codex_tg.storage.migrations import _apply_v5_backfill_legacy_chat_workspaces
    from codex_tg.workspace.manager import _copy_meta_dict

    # Missing tables must be handled cleanly without error.
    empty_conn = sqlite3.connect(tmp_path / "empty.db")
    try:
        _apply_v5_backfill_legacy_chat_workspaces(empty_conn)
    finally:
        empty_conn.close()

    # Construct authentic v2.4.1 (commit 1883594) 10 tables + inbound_updates.
    db_path = tmp_path / "authentic_v241.db"
    raw = sqlite3.connect(db_path)
    try:
        raw.executescript(
            """
            CREATE TABLE chats (
                chat_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                thread_id TEXT,
                model TEXT,
                reasoning_effort TEXT,
                plan_reasoning_effort TEXT,
                model_verified INTEGER NOT NULL DEFAULT 0,
                active_engine TEXT NOT NULL DEFAULT 'codex',
                claude_session_id TEXT,
                claude_conversation_key TEXT,
                claude_model TEXT,
                claude_effort TEXT,
                claude_verified INTEGER NOT NULL DEFAULT 0,
                tavily_enabled INTEGER NOT NULL DEFAULT 0,
                codex_cwd TEXT NOT NULL DEFAULT '/',
                claude_cwd TEXT NOT NULL DEFAULT '/',
                created_at INTEGER NOT NULL,
                last_active_at INTEGER NOT NULL
            );
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                thread_id TEXT,
                thread_task_number INTEGER,
                model TEXT,
                reasoning_effort TEXT,
                plan_reasoning_effort TEXT,
                engine TEXT NOT NULL DEFAULT 'codex',
                session_id TEXT,
                effort TEXT,
                text TEXT NOT NULL,
                attachments_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                started_at INTEGER,
                completed_at INTEGER,
                error TEXT,
                final_response TEXT,
                codex_prompt_ref TEXT,
                endpoint_ref TEXT,
                search_ref TEXT,
                cwd TEXT NOT NULL DEFAULT '/',
                output_dir TEXT,
                files_collected INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT 'task',
                source_ref TEXT,
                FOREIGN KEY(chat_id) REFERENCES chats(chat_id)
            );
            CREATE TABLE thread_counters (
                thread_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                last_task_number INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                last_selected_at INTEGER NOT NULL
            );
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                kind TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE codex_prompt_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER,
                length INTEGER NOT NULL DEFAULT 0,
                sha256 TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER REFERENCES tasks(id),
                chat_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                source_path TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'READY',
                error TEXT,
                created_at INTEGER NOT NULL,
                delivered_at INTEGER,
                UNIQUE(task_id, source_path, sha256)
            );
            CREATE TABLE artifact_parts (
                artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
                number INTEGER NOT NULL,
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                message_id INTEGER,
                file_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(artifact_id, number)
            );
            CREATE TABLE upload_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER UNIQUE REFERENCES tasks(id),
                chat_id INTEGER NOT NULL,
                mode TEXT NOT NULL,
                group_id TEXT,
                state TEXT NOT NULL DEFAULT 'OPEN',
                updated_at REAL NOT NULL,
                progress_id INTEGER
            );
            CREATE TABLE upload_members (
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                batch_id INTEGER NOT NULL REFERENCES upload_batches(id),
                message_json TEXT NOT NULL,
                attachments_json TEXT,
                error TEXT,
                state TEXT NOT NULL DEFAULT 'PENDING',
                PRIMARY KEY(chat_id, message_id)
            );
            CREATE TABLE inbound_updates (
                update_id INTEGER PRIMARY KEY,
                payload BLOB,
                state TEXT NOT NULL,
                replayable INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                error TEXT
            );
            INSERT INTO chats(
                chat_id, user_id, thread_id, model, reasoning_effort, plan_reasoning_effort,
                model_verified, active_engine, claude_session_id, claude_conversation_key,
                claude_model, claude_effort, claude_verified, tavily_enabled,
                codex_cwd, claude_cwd, created_at, last_active_at
            ) VALUES
                (101, 1001, 'thr_v241_codex', 'gpt-5.4', 'high', 'xhigh', 1, 'codex',
                 'cld_v241_sess', 'cld_v241_sess', 'opus[1m]', 'max', 1, 1,
                 '/srv/legacy-demo', '/srv/legacy-claude', 1700001000, 1700002000),
                (202, 1002, 'thr_dirty', 'default', 'turbo-invalid', 'ultra', 0, 'claude',
                 'cld_202_sess', 'cld_202_sess', 'bad model!!', 'godmode', 0, 1,
                 'relative/unsafe', '/srv/newline\ninject', 1700003000, 1700004000),
                (-100999888, 1001, 'thr_group_legacy', 'gpt-5.4', 'high', 'high', 0, 'codex',
                 NULL, NULL, NULL, NULL, 0, 0,
                 '/srv/group', '/srv/group', 1700005000, 1700006000);
            INSERT INTO meta(key, value) VALUES('telegram_offset', '888');
            """
        )
        raw.commit()
    finally:
        raw.close()

    with UnifiedStorage(db_path) as storage:
        assert storage.schema_version() == 6
        assert storage.inbox.get_offset() == 888

        # Normal DM chat 101: both Codex and Claude settings/sessions backfilled accurately.
        ws101 = storage.sessions.get_workspace("dm:101")
        assert ws101 is not None
        assert ws101.mode == "dm"
        assert ws101.topic_id is None
        assert ws101.engine == "codex"
        assert ws101.cwd == "/srv/legacy-demo"
        assert ws101.model == "gpt-5.4"
        assert ws101.effort == "high"
        assert ws101.plan_effort == "xhigh"
        assert ws101.session_id == "thr_v241_codex"
        assert ws101.created_at == 1700001000
        assert ws101.updated_at == 1700002000
        assert ws101.metadata["migrated_from_legacy_chats"] is True
        assert ws101.metadata["sessions"] == {"codex": "thr_v241_codex", "claude": "cld_v241_sess"}
        assert ws101.metadata["engine_settings"] == {
            "codex": {"model": "gpt-5.4", "effort": "high", "plan_effort": "xhigh"},
            "claude": {"model": "opus[1m]", "effort": "max", "plan_effort": None},
        }
        assert ws101.metadata["cwd_sessions"] == {
            "codex": {"/srv/legacy-demo": "thr_v241_codex"},
            "claude": {"/srv/legacy-claude": "cld_v241_sess"},
        }
        copied_meta = _copy_meta_dict(ws101.metadata)
        assert copied_meta["engine_settings"] == ws101.metadata["engine_settings"]
        assert copied_meta["sessions"] == ws101.metadata["sessions"]

        dm_codex = storage.sessions.get_dm_cwd_session(101, "codex", "/srv/legacy-demo")
        assert dm_codex is not None
        assert dm_codex.session_id == "thr_v241_codex"
        assert dm_codex.model == "gpt-5.4"
        assert dm_codex.effort == "high"

        dm_claude = storage.sessions.get_dm_cwd_session(101, "claude", "/srv/legacy-claude")
        assert dm_claude is not None
        assert dm_claude.session_id == "cld_v241_sess"
        assert dm_claude.model == "opus[1m]"
        assert dm_claude.effort == "max"

        # Chat 202: invalid/"default" models, invalid efforts, and unsafe cwds safely sanitized.
        ws202 = storage.sessions.get_workspace("dm:202")
        assert ws202 is not None
        assert ws202.engine == "claude"
        assert ws202.cwd == "/"
        assert ws202.model is None
        assert ws202.effort is None
        assert ws202.plan_effort is None
        assert ws202.session_id == "cld_202_sess"
        assert ws202.metadata["legacy_raw_model"] == "default"
        assert ws202.metadata["legacy_raw_claude_model"] == "bad model!!"
        assert ws202.metadata["engine_settings"]["codex"] == {
            "model": None,
            "effort": None,
            "plan_effort": "ultra",
        }
        assert storage.sessions.get_dm_cwd_session(202, "codex", "/") is not None
        assert storage.sessions.get_dm_cwd_session(202, "claude", "/") is not None

        # Negative group chat_id must NEVER produce a fake dm: workspace.
        assert storage.sessions.get_workspace("dm:-100999888") is None

        # Strictly idempotent on re-run.
        assert storage.db.migrate() == []
        assert storage.sessions.get_workspace("dm:101") == ws101


def test_migration_v5_preserves_existing_v3_workspaces_and_skips_authorized_groups(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "v4_to_v5_upgrade.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        apply_migrations(conn, target_version=4)
        now = int(time.time())
        # Pre-existing v3 chat + workspace dm:303 with newer v3 settings.
        conn.execute(
            """
            INSERT INTO chats(chat_id, user_id, thread_id, model, active_engine, codex_cwd, claude_cwd, created_at, last_active_at)
            VALUES(303, 7, 'thr_old_should_not_overwrite', 'gpt-5.4', 'codex', '/old/path', '/', ?, ?),
                  (404, 7, 'thr_bound_group_positive', 'gpt-5.4', 'codex', '/group/path', '/', ?, ?)
            """,
            (now, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO workspaces(
                workspace_key, chat_id, topic_id, mode, cwd, engine,
                model, effort, plan_effort, session_id, metadata_json, created_at, updated_at
            ) VALUES('dm:303', 303, NULL, 'dm', '/srv/v3-current', 'claude',
                     'sonnet', 'high', NULL, 'cld_v3_active', '{"v3":true}', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            "INSERT INTO authorized_groups(chat_id, title, bound_by_user_id, bound_at, active) VALUES(404, 'Bound', 7, ?, 1)",
            (now,),
        )

        applied = apply_migrations(conn)
        assert [m.version for m in applied] == [5, 6]
        assert applied[0].name == "v5_backfill_legacy_chat_workspaces"

        # Existing v3 workspace dm:303 must stay untouched.
        row303 = conn.execute(
            "SELECT cwd, engine, session_id, metadata_json FROM workspaces WHERE workspace_key='dm:303'"
        ).fetchone()
        assert row303 == ("/srv/v3-current", "claude", "cld_v3_active", '{"v3":true}')

        # Chat 404 registered in authorized_groups must NOT be backfilled into dm:404.
        assert conn.execute("SELECT 1 FROM workspaces WHERE workspace_key='dm:404'").fetchone() is None
    finally:
        conn.close()




