"""Offline delivery contracts across the MCP, SQLite, and Telegram receipt boundaries."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import zipfile
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, create_autospec

import pytest
from openai_codex.generated import v2_all as v2
from openai_codex.models import Notification

from codex_tg.activity import acquire_activity
from codex_tg.artifacts import ArtifactError, Artifacts
from codex_tg.delivery import call_tool, serve
from codex_tg.engine.codex_events import map_codex_notification
from codex_tg.engine.protocol import ToolActivityEvent, ToolActivityKind, ToolActivityStatus
from codex_tg.operations import DeliveryService
from codex_tg.router.context import RouterContext
from codex_tg.router.ops_menu import OpsMenuService
from codex_tg.storage import ArtifactStore, UnifiedStorage
from codex_tg.telegram import Telegram, TelegramDeliveryUncertain, TelegramError
from codex_tg.ui.formatters import Sanitizer

_MARKER = "synthetic-private-marker"


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CODEX_TG_ENV_FILE", str(tmp_path / "empty.env"))
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.delenv("CODEX_TG_DELIVERY_TASK_ID", raising=False)


def _service(storage: UnifiedStorage) -> DeliveryService:
    telegram = create_autospec(Telegram, instance=True, spec_set=True)
    telegram.send.return_value = [1]
    return DeliveryService(
        data_dir=storage.path.parent,
        database_path=storage.path,
        storage=storage,
        telegram=telegram,
        allowed_chat_id=9,
        allowed_user_id=7,
        secrets_provider=lambda: [_MARKER],
        sanitizer=Sanitizer(static_secrets=[_MARKER], include_env_secrets=False),
        chunk_size=4,
    )


@pytest.fixture
def delivery(tmp_path: Path) -> Iterator[DeliveryService]:
    with UnifiedStorage(tmp_path / "data" / "gateway.db") as storage:
        yield _service(storage)


def _start(service: DeliveryService, cwd: Path, *, topic: bool = False) -> int:
    cwd.mkdir(parents=True, exist_ok=True)
    chat, key, thread = (-42, "topic:-42:3", 3) if topic else (9, "dm:9", None)
    storage = service.storage
    if topic:
        storage.sessions.bind_group(chat, bound_by_user_id=7)
    storage.sessions.ensure_chat(7, chat)
    task_id, _, _ = storage.tasks.enqueue(
        7, chat, f"session-{chat}", "send report", [], engine="codex", cwd=str(cwd), workspace_key=key, topic_id=thread
    )
    claimed = storage.tasks.claim_next(key)
    assert claimed and claimed["id"] == task_id
    service.register_active_task(
        task_id, engine="codex", chat_id=chat, workspace_key=key, topic_id=thread, cwd=str(cwd)
    )
    return task_id


def _files(service: DeliveryService, *paths: Path) -> list[dict[str, Any]]:
    result = call_tool(
        service.data_dir,
        service.database_path,
        service.delivery_token,
        "codex",
        9,
        7,
        "telegram_send_file" if paths else "telegram_file_status",
        {"paths": [str(p) for p in paths]} if paths else {},
    )
    files = result["files"]
    assert isinstance(files, list)
    return files


def _artifact(store: ArtifactStore, aid: int, chat_id: int = 9) -> dict[str, Any]:
    row = store.get_artifact(aid, chat_id)
    assert row is not None
    return row


@pytest.fixture
def topic_csv(delivery: DeliveryService, tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    cwd = tmp_path / "workspaces" / "topics" / "-42" / "3"
    _start(delivery, cwd, topic=True)
    source = cwd / "data.csv"
    source.write_bytes(b"a,b\n1,2\n")
    (queued,) = _files(delivery, source)
    return source, queued


def _receipt(number: int) -> dict[str, Any]:
    return {"message_id": number, "document": {"file_id": f"file-{number}"}}


async def _work_once(service: DeliveryService, *replies: dict[str, Any] | BaseException) -> None:
    outcomes = deque(replies)

    async def upload(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reply = outcomes.popleft()
        if not outcomes:
            service.stop_event.set()  # Finish the current claim, then leave the worker loop.
        if isinstance(reply, BaseException):
            raise reply
        return reply

    service.telegram.send_document.side_effect = upload
    await asyncio.wait_for(service.delivery_worker(), timeout=5)


@pytest.mark.parametrize("error, expected", [(TelegramError, "FAILED"), (TelegramDeliveryUncertain, "UNKNOWN")])
async def test_worker_retries_only_unconfirmed_topic_files(
    delivery: DeliveryService, topic_csv: tuple[Path, dict[str, Any]], error: type[TelegramError], expected: str
) -> None:
    source, queued = topic_csv
    aid = queued["id"]
    store = delivery.storage.artifacts
    await _work_once(delivery, _receipt(11), _receipt(12), error(f"upload interrupted {_MARKER}"))

    (failed,) = _files(delivery)
    assert failed["status"] == expected
    assert "upload interrupted" in failed["error"] and _MARKER not in failed["error"]
    notice = delivery.telegram.send.await_args
    assert notice.args[0] == -42 and notice.kwargs["message_thread_id"] == 3
    assert f"F{aid}" in notice.args[1] and _MARKER not in notice.args[1]
    assert store.claim_artifact() is None
    assert [p["message_id"] for p in store.list_parts(aid)] == [11, 12, None, None]

    source.unlink()
    assert store.resend_artifact(aid, -42)
    retry = store.claim_artifact()
    assert retry and retry["id"] == aid and retry["error"] is None
    delivery.telegram.send_document.side_effect = [_receipt(13), _receipt(14)]
    await delivery.deliver_artifact(retry)
    calls = delivery.telegram.send_document.await_args_list
    assert [call.args[1].name for call in calls] == [
        "data.csv.part001",
        "data.csv.part002",
        "data.csv.merge.json",
        "data.csv.merge.json",
        "data.csv.merge.py",
    ]
    assert all(call.args[0] == -42 and call.kwargs["message_thread_id"] == 3 for call in calls)
    assert [p["attempts"] for p in store.list_parts(aid)] == [1, 1, 2, 1]
    assert [p["file_id"] for p in store.list_parts(aid)] == ["file-11", "file-12", "file-13", "file-14"]
    assert _files(delivery) == [{**queued, "status": "DELIVERED", "error": None}]


@pytest.mark.parametrize("change", ["unbound", "missing", "corrupt"])
async def test_worker_rechecks_recipient_and_next_part_between_uploads(
    delivery: DeliveryService, topic_csv: tuple[Path, dict[str, Any]], change: str
) -> None:
    _, queued = topic_csv
    store = delivery.storage.artifacts
    aid = queued["id"]

    async def first_receipt(*args: Any, **kwargs: Any) -> dict[str, Any]:
        delivery.stop_event.set()
        second = Path(store.list_parts(aid)[1]["path"])
        if change == "unbound":
            delivery.storage.sessions.unbind_group(-42)
        elif change == "missing":
            second.unlink()
        else:
            second.write_bytes(b"3,4\n")  # Same size, different checksum.
        return _receipt(41)

    delivery.telegram.send_document.side_effect = first_receipt
    await asyncio.wait_for(delivery.delivery_worker(), timeout=5)
    delivery.telegram.send_document.assert_awaited_once()
    assert _artifact(store, aid, -42)["status"] == "FAILED"
    assert [(p["attempts"], p["message_id"]) for p in store.list_parts(aid)] == [
        (1, 41),
        (0, None),
        (0, None),
        (0, None),
    ]
    # Only the initial split notice is permitted if the recipient was unbound.
    assert delivery.telegram.send.await_count == (1 if change == "unbound" else 2)


async def test_restart_after_last_receipt_distinguishes_resume_from_new_resend(tmp_path: Path) -> None:
    db = tmp_path / "data" / "gateway.db"
    source = tmp_path / "note.txt"
    source.write_bytes(b"done")
    with UnifiedStorage(db) as before:
        service = _service(before)
        aid = await service.register_manual_file(source, 9)
        claimed = before.artifacts.claim_artifact()
        assert claimed is not None
        (part,) = service.artifacts.parts(claimed)
        before.artifacts.begin_part_attempt(aid, part["number"])
        before.artifacts.acknowledge_part(aid, part["number"], 21, "file-21")
        # Simulate shutdown between the last durable receipt and the DELIVERED transition.

    with UnifiedStorage(db) as after:
        restarted = _service(after)
        store = after.artifacts
        assert await store.arecover_deliveries() == 1
        assert await store.arecover_deliveries() == 0
        assert _artifact(store, aid)["status"] == "UNKNOWN"
        assert store.claim_artifact() is None
        assert store.resend_artifact(aid, 9)
        resume = store.claim_artifact()
        assert resume is not None
        await restarted.deliver_artifact(resume)
        restarted.telegram.send_document.assert_not_awaited()
        assert _artifact(store, aid)["status"] == "DELIVERED"
        assert store.list_parts(aid)[0]["message_id"] == 21

        assert store.resend_artifact(aid, 9)
        await _work_once(restarted, _receipt(22))
        restarted.telegram.send_document.assert_awaited_once()
        (resent,) = store.list_parts(aid)
        assert (resent["message_id"], resent["file_id"], resent["attempts"]) == (22, "file-22", 2)


async def test_worker_cancellation_preserves_uncertainty_and_releases_activity_lock(
    delivery: DeliveryService, tmp_path: Path
) -> None:
    source = tmp_path / "note.txt"
    source.write_bytes(b"note")
    aid = await delivery.register_manual_file(source, 9)
    with pytest.raises(asyncio.CancelledError):
        await _work_once(delivery, asyncio.CancelledError())
    store = delivery.storage.artifacts
    assert _artifact(store, aid)["status"] == "UNKNOWN"
    (part,) = store.list_parts(aid)
    assert part["attempts"] == 1 and part["message_id"] is None
    assert store.claim_artifact() is None
    lock = acquire_activity(delivery.data_dir, exclusive=True)
    assert lock is not None
    lock.close()


async def test_receipt_write_error_requires_confirmation_before_resend(
    delivery: DeliveryService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "note.txt"
    source.write_bytes(b"sent")
    aid = await delivery.register_manual_file(source, 9)
    store = delivery.storage.artifacts

    receipts = []

    def write_error(artifact_id: int, number: int, message_id: int, file_id: str) -> None:
        receipts.append((artifact_id, number, message_id, file_id))
        raise sqlite3.OperationalError("receipt write interrupted")

    monkeypatch.setattr(store, "acknowledge_part", write_error)
    await _work_once(delivery, _receipt(31))
    assert receipts == [(aid, 0, 31, "file-31")]
    assert store.list_parts(aid)[0]["message_id"] is None
    # Telegram accepted the document. FAILED would let /files resend without confirmation.
    assert _artifact(store, aid)["status"] == "UNKNOWN"


def test_stdio_batch_rejects_damaged_zip_and_replays_only_one_valid_copy(
    delivery: DeliveryService, tmp_path: Path
) -> None:
    cwd = tmp_path / "workspaces"
    _start(delivery, cwd)
    report = cwd / "report.txt"
    report.write_bytes(b"ok")
    archive = cwd / "bundle.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        bundle.writestr("docs/", b"")
        bundle.writestr("docs/body.txt", b"original body")
    # Preserve the directory and entry lengths, but invalidate the payload checksum.
    archive.write_bytes(archive.read_bytes().replace(b"original body", b"modified body"))
    requests = [
        {"name": "telegram_send_file", "arguments": []},
        {"name": "telegram_send_file", "arguments": {"paths": []}},
        {"name": "telegram_send_file", "arguments": {"paths": [str(archive), str(report)]}},
        {"name": "telegram_file_status"},
    ]
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params})
        for i, params in enumerate(requests)
    ]
    output = io.StringIO()
    serve(
        delivery.data_dir,
        delivery.database_path,
        "codex",
        9,
        7,
        token=delivery.delivery_token,
        stdin=io.StringIO("\n".join(lines)),
        stdout=output,
    )
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [r["id"] for r in responses] == [0, 1, 2, 3]
    invalid, bad_paths, sent, status = responses
    assert invalid["error"]["code"] == -32602
    assert bad_paths["result"]["isError"] is True
    assert sent["result"]["isError"] is False
    rejected, queued = json.loads(sent["result"]["content"][0]["text"])["files"]
    assert rejected["status"] == "REJECTED" and rejected["path"] == str(archive)
    assert queued["status"] == "READY" and queued["name"] == report.name
    assert json.loads(status["result"]["content"][0]["text"])["files"] == [{**queued, "error": None}]
    assert _files(delivery, report) == [queued]
    assert len(list(delivery.artifacts.vault.iterdir())) == 1


@pytest.mark.parametrize("inactive", ["expired", "unbound"])
def test_inactive_topic_binding_never_falls_back_to_parent_dm(
    delivery: DeliveryService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inactive: str
) -> None:
    root = tmp_path / "workspaces"
    nested = root / "topics" / "-42" / "3"
    dm = _start(delivery, root)
    topic = _start(delivery, nested, topic=True)
    report = nested / "report.txt"
    report.write_bytes(b"topic only")
    (queued,) = _files(delivery, report)
    store = delivery.storage.artifacts
    assert _artifact(store, queued["id"], -42)["task_id"] == topic
    if inactive == "expired":
        context = json.loads(delivery.delivery_context.read_text(encoding="utf-8"))
        context["tasks"][str(topic)]["expires_at"] = 0
        delivery.delivery_context.write_text(json.dumps(context), encoding="utf-8")
    else:
        assert delivery.storage.sessions.unbind_group(-42)

    monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", str(topic))
    with pytest.raises(ValueError, match="not authorized"):
        _files(delivery)
    with pytest.raises(ValueError, match="not authorized"):
        _files(delivery, report)
    monkeypatch.setenv("CODEX_TG_DELIVERY_TASK_ID", str(dm))
    assert _files(delivery) == []
    assert store.list_artifacts(9) == []


def test_restart_collects_only_pending_task_outputs_without_copying_an_existing_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "data" / "gateway.db"
    with UnifiedStorage(db) as before:
        delivery = _service(before)
        task = _start(delivery, tmp_path / "workspaces")
        folder = delivery.artifacts.begin(task)
        report = folder / "report.txt"
        report.write_bytes(b"first snapshot")
        for relative in [".cache/notes.txt", "a/b/c/d/result.txt", "a/b/c/d/e/too-deep.txt", "hidden.key"]:
            path = folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        before.tasks.complete(task, "ready")
        first = delivery.artifacts.register(report, 9, task, outbox=folder)
        # Shutdown before the other files or the collection marker were committed.

    with UnifiedStorage(db) as after:
        artifacts = Artifacts(db.parent, after, lambda: [])
        (pending,) = after.tasks.uncollected_outputs()
        recovered = Path(pending["output_dir"])
        assert recovered == folder
        adjacent = artifacts.outboxes / "other-task.txt"
        adjacent.write_bytes(b"other")
        with pytest.raises(ArtifactError):
            artifacts.register(adjacent, 9, task, outbox=recovered)
        records, errors = artifacts.collect(recovered, pending["chat_id"], pending["id"])
        assert len(errors) == 1 and "hidden.key" in errors[0]
        rows = after.artifacts.list_task_artifacts(task, 9)
        assert [row["name"] for row in rows] == ["report.txt", "result.txt"]
        assert sorted(records) == [first, rows[1]["id"]]
        assert {Path(row["stored_path"]).parent for row in rows} == set(artifacts.vault.iterdir())
        after.tasks.mark_files_collected(task)
        assert after.tasks.uncollected_outputs() == []


def test_growing_source_leaves_no_partial_copy_and_can_be_retried(delivery: DeliveryService, tmp_path: Path) -> None:
    source = tmp_path / "progress.log"
    source.write_bytes(b"first")

    def during_scan() -> list[str]:
        # Append once while the first block is being checked, without timing a second thread.
        if source.stat().st_size == 5:
            with source.open("ab") as writer:
                writer.write(b" second")
        return []

    artifacts = Artifacts(delivery.data_dir, delivery.storage, during_scan)
    with pytest.raises(ArtifactError):
        artifacts.register(source, 9)
    assert delivery.storage.artifacts.list_artifacts(9) == []
    assert list(artifacts.vault.iterdir()) == []
    aid = artifacts.register(source, 9)
    row = _artifact(delivery.storage.artifacts, aid)
    assert Path(row["stored_path"]).read_bytes() == b"first second"


def test_codex_failed_file_tool_completes_the_same_activity_without_claiming_delivery(tmp_path: Path) -> None:
    item = {
        "type": "mcpToolCall",
        "id": "upload",
        "server": "telegram",
        "tool": "telegram_send_file",
        "arguments": {"paths": [str(tmp_path / "report.txt")]},
    }
    ids = {"threadId": "session", "turnId": "turn"}
    started = v2.ItemStartedNotification.model_validate(
        {**ids, "startedAtMs": 100, "item": {**item, "status": "inProgress"}}
    )
    message = "File tool context expired"
    failed = v2.ItemCompletedNotification.model_validate(
        {**ids, "completedAtMs": 103, "item": {**item, "status": "failed", "error": {"message": message}}}
    )
    events = []
    for notification in [Notification("item/started", started), Notification("item/completed", failed)]:
        mapped = map_codex_notification(notification, default_session_id="other", default_turn_id=None)
        (event,) = mapped.events
        assert isinstance(event, ToolActivityEvent) and event.kind == ToolActivityKind.MCP
        assert (event.session_id, event.turn_id, event.activity_id) == ("session", "turn", "upload")
        assert event.name == "telegram/telegram_send_file"
        assert mapped.final_text is None
        events.append(event)
    assert events[0].status == ToolActivityStatus.STARTED and events[0].detail is None
    assert events[1].status == ToolActivityStatus.FAILED
    assert events[1].summary == events[1].detail == message


def _resend_menu(service: DeliveryService) -> OpsMenuService:
    # Exercise the real callback tokens and authorization checks with an offline Telegram transport.
    service.telegram.send_keyboard.return_value = 51
    return OpsMenuService(
        RouterContext(
            config=Mock(allowed_user_id=7, allowed_chat_id=9),
            storage=service.storage,
            delivery=service,
            telegram=service.telegram,
            sanitizer=service.sanitizer,
            registry=Mock(),
            workspace_manager=Mock(),
            scheduler=Mock(),
            credentials=Mock(),
            model_catalog=Mock(),
            prompt_store=Mock(),
            config_sync=Mock(),
            backups=Mock(),
            pending_inputs=Mock(),
            spawn_background=Mock(),
        )
    )


async def test_lost_second_receipt_requires_one_confirmation_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "data" / "gateway.db"
    source = tmp_path / "report.txt"
    source.write_bytes(b"abcdefgh")
    with UnifiedStorage(db) as before:
        service = _service(before)
        aid = await service.register_manual_file(source, 9, workspace_key="dm:9")
        # SQLite can finish an UPDATE without writing the expected receipt row.
        with before.db.transaction() as conn:
            conn.execute("""
                CREATE TRIGGER skip_second_receipt BEFORE UPDATE OF message_id ON artifact_parts
                WHEN NEW.number = 2 AND NEW.attempts = 1 BEGIN SELECT RAISE(IGNORE); END
            """)
        await _work_once(service, _receipt(61), _receipt(62))
        assert service.telegram.send_document.await_count == 2
        assert _artifact(before.artifacts, aid)["status"] == "UNKNOWN"
        assert [p["message_id"] for p in before.artifacts.list_parts(aid)] == [61, None, None, None]

    with UnifiedStorage(db) as after:
        restarted = _service(after)
        store = after.artifacts
        assert await store.arecover_deliveries() == 0
        assert store.claim_artifact() is None
        workspace = after.sessions.upsert_workspace("dm:9", chat_id=9, cwd=str(tmp_path))
        menu = _resend_menu(restarted)
        await menu.handle_callback("select", f"ops:file:{aid}", workspace, 9, 50)
        assert _artifact(store, aid)["status"] == "UNKNOWN"
        assert store.claim_artifact() is None
        restarted.telegram.send_keyboard.assert_awaited_once()
        keyboard = restarted.telegram.send_keyboard.await_args.args[2]
        confirm = keyboard[0][0]["callback_data"]
        assert confirm.startswith("ops:confirm:")
        await menu.handle_callback("confirm", confirm, workspace, 9, 51)
        assert _artifact(store, aid)["status"] == "READY"
        await _work_once(restarted, _receipt(63), _receipt(64), _receipt(65))
        assert [call.args[1].name for call in restarted.telegram.send_document.await_args_list] == [
            "report.txt.part002",
            "report.txt.merge.json",
            "report.txt.merge.py",
        ]
        await menu.handle_callback("repeat", confirm, workspace, 9, 51)
        assert _artifact(store, aid)["status"] == "DELIVERED"
        assert [p["message_id"] for p in store.list_parts(aid)] == [61, 63, 64, 65]
        assert store.claim_artifact() is None


@pytest.mark.parametrize("committed", [False, True])
async def test_final_state_write_error_never_discards_receipts_or_downgrades_a_commit(
    delivery: DeliveryService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "report.txt"
    source.write_bytes(b"sent")
    aid = await delivery.register_manual_file(source, 9)
    store = delivery.storage.artifacts
    save = store.set_state
    private = "synthetic-sqlite-detail"

    def fail_final(artifact_id: int, status: str, error: str | None = None) -> None:
        if status != "DELIVERED" or committed:
            save(artifact_id, status, error)
        if status == "DELIVERED":
            raise sqlite3.OperationalError(private)

    with monkeypatch.context() as patch:
        patch.setattr(store, "set_state", fail_final)
        await _work_once(delivery, _receipt(71))
    row = _artifact(store, aid)
    assert row["status"] == ("DELIVERED" if committed else "UNKNOWN")
    assert (row["delivered_at"] is not None) == committed
    assert store.claim_artifact() is None
    assert private not in str(row["error"]) + str(delivery.telegram.send.await_args_list) + caplog.text
    if committed:
        delivery.telegram.send.assert_not_awaited()
    else:
        assert store.resend_artifact(aid, 9)
        resume = store.claim_artifact()
        assert resume is not None
        await delivery.deliver_artifact(resume)
    delivery.telegram.send_document.assert_awaited_once()
    assert _artifact(store, aid)["status"] == "DELIVERED"
    assert store.list_parts(aid)[0]["message_id"] == 71


async def test_missing_attempt_write_is_definite_failure_before_upload(
    delivery: DeliveryService, tmp_path: Path
) -> None:
    source = tmp_path / "note.txt"
    source.write_bytes(b"data")
    aid = await delivery.register_manual_file(source, 9)
    with delivery.storage.db.transaction() as conn:
        conn.execute("""
            CREATE TRIGGER skip_attempt BEFORE UPDATE OF attempts ON artifact_parts
            BEGIN SELECT RAISE(IGNORE); END
        """)
    delivery.telegram.send.side_effect = lambda *args: delivery.stop_event.set()
    await _work_once(delivery, _receipt(81))
    delivery.telegram.send_document.assert_not_awaited()
    assert _artifact(delivery.storage.artifacts, aid)["status"] == "FAILED"
    assert delivery.storage.artifacts.list_parts(aid)[0]["attempts"] == 0


@pytest.mark.parametrize("message_id, file_id", [("not-an-id", "file"), (True, "file"), (92, " "), (93, ["file"])])
async def test_malformed_telegram_receipt_never_counts_as_success_or_a_definite_failure(
    delivery: DeliveryService, tmp_path: Path, message_id: object, file_id: object
) -> None:
    source = tmp_path / "note.txt"
    source.write_bytes(b"data")
    aid = await delivery.register_manual_file(source, 9)
    await _work_once(delivery, {"message_id": message_id, "document": {"file_id": file_id}})
    assert _artifact(delivery.storage.artifacts, aid)["status"] == "UNKNOWN"
    (part,) = delivery.storage.artifacts.list_parts(aid)
    assert part["message_id"] is None and part["file_id"] is None
    assert delivery.storage.artifacts.claim_artifact() is None


@pytest.mark.parametrize("cancelled", [False, True])
async def test_unwritable_failure_state_leaves_recoverable_claim_and_no_private_error(
    tmp_path: Path, cancelled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "data" / "gateway.db"
    source = tmp_path / "note.txt"
    source.write_bytes(b"data")
    with UnifiedStorage(db) as before:
        service = _service(before)
        aid = await service.register_manual_file(source, 9)
        with before.db.transaction() as conn:
            conn.executescript("""
                CREATE TRIGGER block_receipt BEFORE UPDATE OF message_id ON artifact_parts
                BEGIN SELECT RAISE(ABORT, 'synthetic-private-receipt'); END;
                CREATE TRIGGER block_recovery BEFORE UPDATE OF status ON artifacts WHEN NEW.status='UNKNOWN'
                BEGIN SELECT RAISE(ABORT, 'synthetic-private-state'); END;
            """)
        # The supervisor must see cancellation or a safe worker error and recover SENDING on restart.
        with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError) as caught:
            await _work_once(service, asyncio.CancelledError() if cancelled else _receipt(101))
        assert "synthetic-private" not in str(caught.value) + caplog.text
        assert _artifact(before.artifacts, aid)["status"] == "SENDING"
        assert before.artifacts.claim_artifact() is None
        service.telegram.send_document.assert_awaited_once()
        with before.db.transaction() as conn:
            conn.execute("DROP TRIGGER block_recovery")

    with UnifiedStorage(db) as after:
        assert await after.artifacts.arecover_deliveries() == 1
        assert _artifact(after.artifacts, aid)["status"] == "UNKNOWN"
        assert after.artifacts.claim_artifact() is None
