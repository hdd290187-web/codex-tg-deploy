"""Comprehensive tests for AES-GCM Inbox, unified Batches, and UnifiedStorage Backups."""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from codex_tg._bootstrap import cleanup_expired_uploads
from codex_tg.backups import MAGIC, Backups
from codex_tg.batches import MAX_MEMBERS, Batches
from codex_tg.credentials import Credentials
from codex_tg.inbox import Inbox
from codex_tg.pre_instructions import PromptStore
from codex_tg.storage import UnifiedStorage
from codex_tg.store import ChatSettings, Store

# ---------------------------------------------------------------------------
# Helpers / lightweight gateway fakes
# ---------------------------------------------------------------------------


class _InboxFakeGateway:
    def __init__(self, data_dir: Path, *, allowed_user: int = 7, allowed_chat: int = 9) -> None:
        self.config = SimpleNamespace(
            database_path=data_dir / "gateway.db",
            allowed_user_id=allowed_user,
            allowed_chat_id=allowed_chat,
        )
        self.store = Store(self.config.database_path)
        self.stop_event = asyncio.Event()
        self.pending_input: dict[str, str] | None = None
        self.handled_messages: list[dict[str, Any]] = []
        self.handled_callbacks: list[dict[str, Any]] = []
        self.telegram = SimpleNamespace(get_updates=self._default_get_updates)

    async def _default_get_updates(self, offset: int) -> list[dict[str, Any]]:
        self.stop_event.set()
        return []

    def authorized(self, message: dict[str, Any]) -> bool:
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        return (
            int(sender.get("id", 0)) == self.config.allowed_user_id
            and int(chat.get("id", 0)) == self.config.allowed_chat_id
            and chat.get("type") == "private"
        )

    def authorized_callback(self, query: dict[str, Any]) -> bool:
        sender = query.get("from") or {}
        msg = query.get("message") or {}
        chat = msg.get("chat") or {}
        return (
            int(sender.get("id", 0)) == self.config.allowed_user_id
            and int(chat.get("id", 0)) == self.config.allowed_chat_id
            and chat.get("type") == "private"
        )

    async def handle_message(self, msg: dict[str, Any]) -> None:
        self.handled_messages.append(dict(msg))

    async def handle_callback(self, query: dict[str, Any]) -> None:
        self.handled_callbacks.append(dict(query))

    def sanitize(self, text: str) -> str:
        return text


def _msg_update(update_id: int, text: str, *, user_id: int = 7, chat_id: int = 9) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id},
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        },
    }


def _callback_update(update_id: int, data: str, *, user_id: int = 7, chat_id: int = 9) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": update_id, "chat": {"id": chat_id, "type": "private"}},
        },
    }


# ---------------------------------------------------------------------------
# 1. AES-GCM Inbox tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inbox_aes_gcm_roundtrip_offset_and_unauthorized_drop(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _InboxFakeGateway(data_dir)
    try:
        inbox = Inbox(gw)
        assert inbox.key_path.is_file()
        assert len(inbox.key_path.read_bytes()) == 32

        secret_body = "confidential user prompt text 12345"
        allowed_upd = _msg_update(10, secret_body)
        unauth_upd = _msg_update(11, "intruder message", user_id=999)

        inserted = await inbox.areceive([allowed_upd, unauth_upd])
        assert inserted == 2
        assert await inbox.store.aget_offset() == 12

        # Duplicate / older batch never rolls back offset
        assert inbox.receive([_msg_update(5, "older")]) == 1
        assert inbox.store.get_offset() == 12

        # Authorized row holds ciphertext (never plaintext); unauthorized row is DONE with payload=NULL
        rec10 = inbox.store.get_update(10)
        assert rec10 is not None
        assert rec10.state == "RECEIVED"
        assert rec10.payload is not None
        assert secret_body.encode("utf-8") not in rec10.payload

        rec11 = inbox.store.get_update(11)
        assert rec11 is not None
        assert rec11.state == "DONE"
        assert rec11.payload is None

        # Dispatch older + allowed updates; payload is wiped after DONE
        while await inbox.adispatch_one():
            pass
        assert [m["text"] for m in gw.handled_messages] == ["older", secret_body]
        assert gw.handled_messages[-1]["_inbox_update_id"] == 10
        done10 = inbox.store.get_update(10)
        assert done10 is not None and done10.state == "DONE" and done10.payload is None

        # Non-blocking poll() advances offset via InboxStore async methods
        polled_offsets: list[int] = []

        async def fake_get_updates(offset: int) -> list[dict[str, Any]]:
            polled_offsets.append(offset)
            if offset < 15:
                return [_msg_update(14, "from poll")]
            gw.stop_event.set()
            return []

        gw.telegram.get_updates = fake_get_updates
        await inbox.poll()
        assert polled_offsets == [12, 15]
        assert await inbox.store.aget_offset() == 15
        assert await inbox.adispatch_one() is True
        assert gw.handled_messages[-1]["text"] == "from poll"
    finally:
        gw.store.close()


@pytest.mark.asyncio
async def test_inbox_tampered_ciphertext_aad_mismatch_and_key_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _InboxFakeGateway(data_dir)
    try:
        inbox = Inbox(gw)

        # Direct AAD mismatch check
        enc_100 = inbox.encrypt_update(100, _msg_update(100, "bound to 100"))
        with pytest.raises(InvalidTag):
            inbox.decrypt_update(101, enc_100)

        # Direct ciphertext tampering check
        tampered = bytearray(enc_100)
        tampered[-1] ^= 0xFF
        with pytest.raises(InvalidTag):
            inbox.decrypt_update(100, bytes(tampered))

        # Enqueue tampered payload & transplanted AAD payload -> both quarantined as UNCERTAIN & non-replayable
        inbox.store.enqueue_batch(
            [
                (200, bytes(tampered), True),
                (201, enc_100, True),  # encrypted with AAD=100, stored under update_id=201
            ],
            next_offset=202,
        )
        assert await inbox.adispatch_one() is True
        assert await inbox.adispatch_one() is True
        assert await inbox.adispatch_one() is False
        assert gw.handled_messages == []

        for uid in (200, 201):
            rec = inbox.store.get_update(uid)
            assert rec is not None
            assert rec.state == "UNCERTAIN"
            assert rec.replayable is False
            assert rec.error == "InvalidTag"
            assert inbox.retry(uid) == 0

        # Invalid key length rejected
        bad_key_path = tmp_path / "short.key"
        bad_key_path.write_bytes(b"too-short")
        with pytest.raises(ValueError, match="长度"):
            Inbox(gw, key_path=bad_key_path)

        # Symlink key rejected
        sym_key = tmp_path / "sym.key"
        sym_key.write_bytes(os.urandom(32))
        orig_is_symlink = Path.is_symlink

        def fake_symlink(self_path: Path) -> bool:
            if self_path == sym_key:
                return True
            return orig_is_symlink(self_path)

        monkeypatch.setattr(Path, "is_symlink", fake_symlink)
        with pytest.raises(ValueError, match="符号链接"):
            Inbox(gw, key_path=sym_key)
    finally:
        gw.store.close()


@pytest.mark.asyncio
async def test_inbox_crash_recovery_replayable_vs_side_effects_and_retry(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _InboxFakeGateway(data_dir)
    try:
        inbox = Inbox(gw)

        # 1) Simulate crash during PROCESSING for 4 update kinds:
        #    - 301: ordinary message (replayable=True) -> recovers to RECEIVED
        #    - 302: /command (replayable=False) -> recovers to UNCERTAIN, retry() MUST refuse
        #    - 303: callback_query (replayable=False) -> recovers to UNCERTAIN, retry() MUST refuse
        #    - 304: pending_input message (replayable=False) -> recovers to UNCERTAIN, retry() MUST refuse
        inbox.receive(
            [
                _msg_update(301, "ordinary task"),
                _msg_update(302, "/clearqueue"),
                _callback_update(303, "ops:confirm:abc"),
                _msg_update(304, "wizard reply"),
            ]
        )

        # Verify _is_replayable classification directly
        assert inbox._is_replayable(_msg_update(301, "ordinary task")) is True
        assert inbox._is_replayable(_msg_update(302, "/clearqueue")) is False
        assert inbox._is_replayable(_callback_update(303, "ops:confirm:abc")) is False
        gw.pending_input = {"kind": "endpoint_key"}
        assert inbox._is_replayable(_msg_update(304, "wizard reply")) is False
        gw.pending_input = None

        # Put all 4 into PROCESSING with their respective replayable flags (simulating crash mid-handler)
        inbox.store.mark_processing(301, replayable=True)
        inbox.store.mark_processing(302, replayable=False)
        inbox.store.mark_processing(303, replayable=False)
        inbox.store.mark_processing(304, replayable=False)

        # Simulate restart by instantiating a fresh Inbox (runs recover_processing())
        restarted_inbox = Inbox(gw)

        r301 = restarted_inbox.store.get_update(301)
        r302 = restarted_inbox.store.get_update(302)
        r303 = restarted_inbox.store.get_update(303)
        r304 = restarted_inbox.store.get_update(304)
        assert r301 is not None and r301.state == "RECEIVED" and r301.replayable is True
        assert r302 is not None and r302.state == "UNCERTAIN" and r302.replayable is False
        assert r303 is not None and r303.state == "UNCERTAIN" and r303.replayable is False
        assert r304 is not None and r304.state == "UNCERTAIN" and r304.replayable is False

        # Side-effect updates MUST NEVER be replayed via retry()
        assert restarted_inbox.retry(302) == 0
        assert restarted_inbox.retry(303) == 0
        assert restarted_inbox.retry(304) == 0
        assert len(restarted_inbox.summary()) == 4

        # Dispatching after restart processes ONLY 301
        while await restarted_inbox.adispatch_one():
            pass
        assert [m["text"] for m in gw.handled_messages] == ["ordinary task"]
        assert gw.handled_callbacks == []

        # 2) Ordinary message failing mid-dispatch becomes UNCERTAIN (replayable=True) and CAN be retried
        restarted_inbox.receive([_msg_update(305, "transient fail task")])
        fail_once = True

        async def flaky_handler(msg: dict[str, Any]) -> None:
            nonlocal fail_once
            if msg["text"] == "transient fail task" and fail_once:
                fail_once = False
                raise RuntimeError("transient telegram reply error")
            gw.handled_messages.append(dict(msg))

        gw.handle_message = flaky_handler  # type: ignore[method-assign]
        assert await restarted_inbox.adispatch_one() is True
        r305 = restarted_inbox.store.get_update(305)
        assert r305 is not None and r305.state == "UNCERTAIN" and r305.replayable is True
        assert await restarted_inbox.aretry(305) == 1
        assert await restarted_inbox.adispatch_one() is True
        r305_done = restarted_inbox.store.get_update(305)
        assert r305_done is not None and r305_done.state == "DONE" and r305_done.payload is None
        assert gw.handled_messages[-1]["text"] == "transient fail task"
    finally:
        gw.store.close()


# ---------------------------------------------------------------------------
# 2. Batches tests
# ---------------------------------------------------------------------------


class _BatchesFakeGateway:
    def __init__(self, data_dir: Path) -> None:
        self.config = SimpleNamespace(
            database_path=data_dir / "gateway.db",
            upload_dir=data_dir / "uploads",
            upload_retention_days=7,
            allowed_user_id=7,
            allowed_chat_id=9,
        )
        self.store = Store(self.config.database_path)
        self.store.ensure_chat(7, 9)
        self.stop_event = asyncio.Event()
        self.worker_event = asyncio.Event()
        self.sent: list[tuple[int, str, int | None]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.downloaded: list[int] = []
        self.failing_message_ids: set[int] = set()
        self.submitted_calls: list[dict[str, Any]] = []
        self.telegram = SimpleNamespace(send=self._send, edit=self._edit)

    async def _send(self, chat_id: int, text: str, *, message_thread_id: int | None = None) -> list[int]:
        self.sent.append((chat_id, text, message_thread_id))
        return [len(self.sent)]

    async def _edit(self, chat_id: int, message_id: int, text: str) -> None:
        self.edits.append((chat_id, message_id, text))

    async def save_attachment(self, message: dict[str, Any]) -> list[dict[str, str]]:
        mid = int(message.get("message_id") or 0)
        doc = message.get("document")
        if not doc:
            return []
        self.downloaded.append(mid)
        if mid in self.failing_message_ids:
            raise RuntimeError(f"download failed for msg {mid}")
        path = self.config.upload_dir / str(message["chat"]["id"]) / f"{mid}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic upload")
        return [{"path": str(path), "kind": "document", "name": doc["file_name"]}]

    async def submit_batch_task(
        self,
        text: str,
        attachments: list[dict[str, str]],
        *,
        batch_id: int | None = None,
        chat_id: int | None = None,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int | None:
        target_chat = chat_id if chat_id is not None else self.config.allowed_chat_id
        self.store.ensure_chat(7, target_chat)
        task_id, _, _ = self.store.enqueue(
            7,
            target_chat,
            f"thread-{workspace_key or 'dm'}",
            text,
            attachments,
            kind="batch",
            batch_id=batch_id,
            source_ref=f"batch:{batch_id}" if batch_id else None,
            workspace_key=workspace_key,
            topic_id=topic_id,
        )
        self.submitted_calls.append(
            {
                "task_id": task_id,
                "batch_id": batch_id,
                "chat_id": target_chat,
                "workspace_key": workspace_key,
                "topic_id": topic_id,
                "text": text,
                "attachments": attachments,
            }
        )
        return task_id

    def sanitize(self, text: str) -> str:
        return text


def _batch_msg(
    mid: int,
    *,
    text: str = "",
    file_name: str | None = None,
    group_id: str | None = None,
    chat_id: int = 9,
    topic_id: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": 7},
        "chat": {"id": chat_id, "type": "supergroup" if topic_id is not None else "private"},
    }
    if text:
        payload["caption" if file_name else "text"] = text
    if file_name:
        payload["document"] = {"file_id": f"fid-{mid}", "file_name": file_name, "file_size": 100}
    if group_id:
        payload["media_group_id"] = group_id
    if topic_id is not None:
        payload["message_thread_id"] = topic_id
    return payload


@pytest.fixture
def batch_gateway(tmp_path: Path) -> Iterator[_BatchesFakeGateway]:
    gw = _BatchesFakeGateway(tmp_path)
    try:
        yield gw
    finally:
        gw.store.close()


@pytest.mark.asyncio
async def test_batches_manual_run_cancel_and_linked_task_cancellation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _BatchesFakeGateway(data_dir)
    try:
        batches = Batches(gw)

        # Manual /batch -> files & notes staged -> /run submits 1 task
        assert await batches.handle(_batch_msg(1, text="/batch")) is True
        assert await batches.handle(_batch_msg(2, file_name="a.pdf", text="part A")) is True
        assert await batches.handle(_batch_msg(3, text="extra instructions")) is True
        assert await batches.handle(_batch_msg(4, file_name="b.csv")) is True
        await batches.process()
        assert gw.store.queue_count() == 0  # manual mode does NOT auto-submit

        assert await batches.handle(_batch_msg(5, text="/run")) is True
        await batches.process()
        assert gw.store.queue_count() == 1
        assert len(gw.submitted_calls) == 1
        assert {a["name"] for a in gw.submitted_calls[0]["attachments"]} == {"a.pdf", "b.csv"}
        assert "part A" in gw.submitted_calls[0]["text"]
        assert "extra instructions" in gw.submitted_calls[0]["text"]

        # Manual /batch + /cancel cancels batch AND cancels linked RECEIVING/QUEUED task
        assert await batches.handle(_batch_msg(10, text="/batch")) is True
        open_list = batches.open_batches()
        assert len(open_list) == 1
        linked_tid, _, _ = gw.store.enqueue(7, 9, "t-link", "receiving placeholder", [], status="RECEIVING")
        gw.store.set_batch_task(open_list[0]["id"], linked_tid)
        assert await batches.handle(_batch_msg(11, file_name="drop.txt")) is True
        assert await batches.handle(_batch_msg(12, text="/cancel")) is True
        assert gw.store.task(linked_tid, 9)["status"] == "CANCELLED"
        assert batches.open_batches() == []
    finally:
        gw.store.close()


@pytest.mark.asyncio
async def test_batches_album_late_member_isolation_and_burst_quiet_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("codex_tg.batches.QUIET_SECONDS", 0.25)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _BatchesFakeGateway(data_dir)
    try:
        batches = Batches(gw)

        # 1) Album auto-merge
        assert await batches.handle(_batch_msg(20, file_name="img1.png", group_id="alb-99", text="album note")) is True
        assert await batches.handle(_batch_msg(21, file_name="img2.png", group_id="alb-99")) is True
        await asyncio.sleep(0.30)
        await batches.process()
        assert len(gw.submitted_calls) == 1
        assert {a["name"] for a in gw.submitted_calls[0]["attachments"]} == {"img1.png", "img2.png"}

        # 2) Late member for already-closed album -> isolated manual batch, NEVER auto-submitted
        assert await batches.handle(_batch_msg(22, file_name="late.png", group_id="alb-99")) is True
        assert any("迟到附件" in text for _, text, _ in gw.sent)
        await asyncio.sleep(0.30)
        await batches.process()
        assert len(gw.submitted_calls) == 1  # still 1! not auto-executed
        open_after_late = batches.open_batches()
        assert len(open_after_late) == 1 and open_after_late[0]["mode"] == "manual"
        # Explicit /cancel cleans it up without creating a duplicate Agent task
        assert await batches.handle(_batch_msg(23, text="/cancel")) is True
        assert len(gw.submitted_calls) == 1

        # 3) Burst multi-file without media_group_id merges inside QUIET_SECONDS window
        assert await batches.handle(_batch_msg(30, file_name="burst1.txt")) is True
        assert await batches.handle(_batch_msg(31, file_name="burst2.txt")) is True
        assert await batches.handle(_batch_msg(32, text="merge these two")) is True
        await asyncio.sleep(0.30)
        await batches.process()
        assert len(gw.submitted_calls) == 2
        assert {a["name"] for a in gw.submitted_calls[1]["attachments"]} == {"burst1.txt", "burst2.txt"}
        assert gw.submitted_calls[1]["text"] == "merge these two"
    finally:
        gw.store.close()


@pytest.mark.asyncio
async def test_batches_max_members_failure_retry_topic_isolation_and_restart_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("codex_tg.batches.QUIET_SECONDS", 0.05)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gw = _BatchesFakeGateway(data_dir)
    try:
        batches = Batches(gw)

        # 1) MAX_MEMBERS = 40 hard guardrail
        assert await batches.handle(_batch_msg(100, text="/batch")) is True
        for idx in range(MAX_MEMBERS):
            assert await batches.handle(_batch_msg(101 + idx, file_name=f"f{idx}.txt")) is True
        # 41st member rejected & batch enters ERROR
        assert await batches.handle(_batch_msg(200, file_name="overflow.txt")) is True
        assert any("超过 40 条" in text for _, text, _ in gw.sent)
        b_err = batches.open_batches()[0]
        assert b_err["state"] == "ERROR"
        assert await batches.batch_store.amember_count(b_err["id"]) == MAX_MEMBERS
        assert await batches.handle(_batch_msg(201, text="/cancel")) is True

        # 2) Attachment download failure -> ERROR + visible report -> /run retries ONLY failed member
        gw.failing_message_ids.add(302)
        assert await batches.handle(_batch_msg(300, text="/batch")) is True
        assert await batches.handle(_batch_msg(301, file_name="ok.txt", text="two files")) is True
        assert await batches.handle(_batch_msg(302, file_name="flaky.txt")) is True
        await batches.process()
        open_err = batches.open_batches()
        assert len(open_err) == 1 and open_err[0]["state"] == "ERROR"
        assert len(gw.submitted_calls) == 0
        all_notices = [t for _, t, _ in gw.sent] + [t for _, _, t in gw.edits]
        assert any("download failed for msg 302" in t for t in all_notices)

        # Fix transient download error and send /run
        gw.failing_message_ids.clear()
        assert await batches.handle(_batch_msg(303, text="/run")) is True
        await batches.process()
        assert len(gw.submitted_calls) == 1
        assert {a["name"] for a in gw.submitted_calls[0]["attachments"]} == {"ok.txt", "flaky.txt"}
        # ok.txt (msg 301) downloaded once; flaky.txt (msg 302) downloaded twice (fail + retry)
        assert gw.downloaded.count(301) == 1
        assert gw.downloaded.count(302) == 2

        # 3) Topic workspace isolation within the same authorized group chat
        group_chat = -100500
        gw.store.storage.sessions.bind_group(group_chat, 7, "Team Group")
        assert await batches.handle(_batch_msg(401, text="/batch", chat_id=group_chat, topic_id=10)) is True
        assert await batches.handle(_batch_msg(402, file_name="t10.txt", chat_id=group_chat, topic_id=10)) is True
        assert await batches.handle(_batch_msg(403, text="/batch", chat_id=group_chat, topic_id=20)) is True
        assert await batches.handle(_batch_msg(404, file_name="t20.txt", chat_id=group_chat, topic_id=20)) is True

        # Cancel topic 20; topic 10 remains open and submits independently
        assert await batches.handle(_batch_msg(405, text="/cancel", chat_id=group_chat, topic_id=20)) is True
        assert await batches.handle(_batch_msg(406, text="/run", chat_id=group_chat, topic_id=10)) is True
        await batches.process()
        assert gw.submitted_calls[-1]["workspace_key"] == f"topic:{group_chat}:10"
        assert gw.submitted_calls[-1]["topic_id"] == 10
        assert [a["name"] for a in gw.submitted_calls[-1]["attachments"]] == ["t10.txt"]

        # 4) Restart recovery: SUBMITTING -> SUBMIT
        assert await batches.handle(_batch_msg(500, text="/batch")) is True
        assert await batches.handle(_batch_msg(501, file_name="recover.txt")) is True
        await batches.process()  # downloads member -> READY
        stuck_batch = batches.open_batches()[0]
        await batches.batch_store.aset_batch_state(stuck_batch["id"], "SUBMITTING")

        # Simulate restart by creating a new Batches instance
        restarted_batches = Batches(gw)
        recovered = await restarted_batches.batch_store.aget_batch(stuck_batch["id"])
        assert recovered is not None and recovered["state"] == "SUBMIT"
        await restarted_batches.process()
        assert gw.submitted_calls[-1]["batch_id"] == stuck_batch["id"]
        assert [a["name"] for a in gw.submitted_calls[-1]["attachments"]] == ["recover.txt"]
    finally:
        gw.store.close()


@pytest.mark.parametrize("album", [False, True])
async def test_batches_freeze_members_during_enqueue(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch, album: bool,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    store = batches.batch_store
    if album:
        monkeypatch.setattr("codex_tg.batches.QUIET_SECONDS", 0)
        await batches.handle(_batch_msg(2, file_name="first.jpg", group_id="album", text="first"))
        late = _batch_msg(4, file_name="late.jpg", group_id="album", text="second")
    else:
        await batches.handle(_batch_msg(1, text="/batch"))
        await batches.handle(_batch_msg(2, text="first"))
        late = _batch_msg(4, text="second")
    original = batches.open_batches()[0]["id"]
    if not album:
        await batches.handle(_batch_msg(3, text="/run"))

    entered, release = asyncio.Event(), asyncio.Event()
    submit = gw.submit_batch_task

    async def blocked(*args: Any, **kwargs: Any) -> int | None:
        entered.set()
        await release.wait()
        return await submit(*args, **kwargs)

    monkeypatch.setattr(gw, "submit_batch_task", blocked)
    worker = asyncio.create_task(batches.process())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await asyncio.wait_for(batches.handle(late), 5)
        assert await batches.handle(late)  # Duplicate Telegram delivery during the same claim.
    finally:
        release.set()
        await worker

    assert store.get_batch(original)["state"] == "SUBMITTED"
    assert [(m["message_id"], m["state"]) for m in store.list_members(original)] == [(2, "READY")]
    assert any("/run" in text and "/cancel" in text for _, text, _ in gw.sent[1:])
    restarted = Batches(gw)
    assert await restarted.handle(late)
    await restarted.process()
    assert [c["text"] for c in gw.submitted_calls] == ["first"]
    follow_up, = restarted.open_batches()
    assert follow_up["mode"] == "manual" and follow_up["state"] == "OPEN"
    assert [m["message_id"] for m in store.list_members(follow_up["id"])] == [4]
    await restarted.handle(_batch_msg(5, text="/run"))
    await restarted.process()
    assert [c["text"] for c in gw.submitted_calls] == ["first", "second"]
    assert gw.downloaded == ([2, 4] if album else [])
    assert gw.store.queue_count() == 2


async def test_batches_run_seals_even_before_download_and_empty_run_does_not_arm_future_messages(
    batch_gateway: _BatchesFakeGateway,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, text="/run"))
    await batches.handle(_batch_msg(3, text="first", file_name="first.txt"))
    await batches.process()
    assert gw.store.queue_count() == 0
    await batches.handle(_batch_msg(4, file_name="pending.txt"))
    await batches.handle(_batch_msg(5, text="/run"))
    assert await batches.handle(_batch_msg(6, text="follow up"))
    await asyncio.gather(batches.process(), batches.process())
    assert [c["text"] for c in gw.submitted_calls] == ["first"]
    assert gw.downloaded == [3, 4]
    assert [b["mode"] for b in batches.open_batches()] == ["manual"]
    await batches.handle(_batch_msg(7, text="/cancel"))
    assert not batches.open_batches() and gw.store.queue_count() == 1


@pytest.mark.parametrize("state", ["SUBMIT", "SUBMITTING", "SUBMITTED", "CANCELLED"])
def test_batches_store_rejects_stale_writers(batch_gateway: _BatchesFakeGateway, state: str) -> None:
    store = batch_gateway.store.storage.batches
    batch_id = store.create_batch(9, "auto", "album")["id"]
    store.add_member(9, 1, batch_id, "{}")
    store.update_member(9, 1, "READY", None, "[]")
    store.set_batch_state(batch_id, state)
    before = store.get_batch(batch_id)
    store.add_member(9, 2, batch_id, "{}")
    assert not store.has_member(9, 2)
    assert not store.mark_submit_and_retry_failed(batch_id)
    if state != "SUBMIT":
        assert not store.cancel_batch(batch_id)
    assert store.has_closed_group(9, "album")
    assert store.get_batch(batch_id) == before
    # A handler that already selected the now sealed row must still persist the late message.
    for expected in ("deferred", "duplicate"):
        assert store.stage_member(
            9, 2, json.dumps(_batch_msg(2, text="late")), batch_id=batch_id, manual=False,
            group_id="album", workspace_key="dm:9", topic_id=None, limit=MAX_MEMBERS,
        ) == expected
    follow_up, = store.open_batches(9, workspace_key="dm:9")
    assert follow_up["mode"] == "manual" and store.member_count(follow_up["id"]) == 1


async def test_batches_restart_before_enqueue_restores_legacy_dm_to_its_canonical_workspace(
    batch_gateway: _BatchesFakeGateway,
) -> None:
    gw = batch_gateway
    store = gw.store.storage.batches
    batch_id = store.create_batch(9, "manual")["id"]
    store.add_member(9, 1, batch_id, json.dumps(_batch_msg(1, text="legacy DM note")))
    store.update_member(9, 1, "READY", None, "[]")
    # Legacy snapshot taken, a new note appended, then the process died before enqueue.
    store.add_member(9, 2, batch_id, json.dumps(_batch_msg(2, text="outside the snapshot")))
    store.set_batch_state(batch_id, "SUBMITTING")
    await Batches(gw).process()
    await Batches(gw).process()
    task, = gw.store.queued_tasks(workspace_key="dm:9")
    assert task["text"] == "legacy DM note" and gw.store.queue_count() == 1
    assert store.get_batch(batch_id)["task_id"] == task["id"]
    follow_up, = store.open_batches(9)
    assert follow_up["mode"] == "manual" and [m["message_id"] for m in store.list_members(follow_up["id"])] == [2]


@pytest.mark.parametrize("lost_link", [False, True])
async def test_batches_restart_reconciles_committed_task_and_rescues_only_stranded_members(
    batch_gateway: _BatchesFakeGateway, lost_link: bool,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, text="already run"))
    await batches.handle(_batch_msg(3, text="/run"))
    await batches.process()
    task = gw.submitted_calls[0]
    gw.store.complete(task["task_id"], "done")
    # Reproduce the legacy post-snapshot insert, including a lost acknowledgement/link.
    with gw.store.storage.db.transaction() as conn:
        conn.execute(
            "INSERT INTO upload_members(chat_id, message_id, batch_id, message_json) VALUES(9, 4, ?, ?)",
            (task["batch_id"], json.dumps(_batch_msg(4, text="not run"))),
        )
        if lost_link:
            conn.execute("UPDATE upload_batches SET state='SUBMITTING', task_id=NULL WHERE id=?", (task["batch_id"],))
    restarted = Batches(gw)
    await restarted.process()
    restarted = Batches(gw)
    await restarted.process()
    original = restarted.batch_store.get_batch(task["batch_id"])
    assert original["state"] == "SUBMITTED" and original["task_id"] == task["task_id"]
    assert [m["message_id"] for m in restarted.batch_store.list_members(original["id"])] == [2]
    assert gw.store.queue_count() == 0 and len(gw.submitted_calls) == 1
    follow_up, = restarted.open_batches()
    assert follow_up["mode"] == "manual"
    await restarted.handle(_batch_msg(5, text="/run"))
    await restarted.process()
    assert [c["text"] for c in gw.submitted_calls] == ["already run", "not run"]
    assert gw.store.task(task["task_id"], 9)["status"] == "DONE"


async def test_batches_lost_enqueue_reply_cannot_reopen_committed_task(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, text="once"))
    await batches.handle(_batch_msg(3, text="/run"))
    submit = gw.submit_batch_task

    async def lost_reply(*args: Any, **kwargs: Any) -> None:
        await submit(*args, **kwargs)

    monkeypatch.setattr(gw, "submit_batch_task", lost_reply)
    await batches.process()
    assert not batches.open_batches()
    await batches.handle(_batch_msg(4, text="/run"))
    await Batches(gw).process()
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1


@pytest.mark.parametrize("committed", [False, True])
async def test_batches_enqueue_exception_retries_only_uncommitted_work_on_explicit_run(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch, committed: bool,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, file_name="one.txt"))
    batch_id = batches.open_batches()[0]["id"]
    await batches.handle(_batch_msg(3, text="/run"))
    submit = gw.submit_batch_task

    async def failure(*args: Any, **kwargs: Any) -> None:
        if committed:
            await submit(*args, **kwargs)
        raise RuntimeError("simulated enqueue exception")

    monkeypatch.setattr(gw, "submit_batch_task", failure)
    await batches.process()
    assert batches.batch_store.get_batch(batch_id)["state"] == ("SUBMITTED" if committed else "ERROR")
    if not committed:
        assert "/run" in gw.sent[-1][1]
    monkeypatch.setattr(gw, "submit_batch_task", submit)
    restarted = Batches(gw)
    await restarted.process()
    assert gw.store.queue_count() == int(committed)
    await restarted.handle(_batch_msg(4, text="/run"))
    await restarted.process()
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1
    assert gw.downloaded == [2]


async def test_batches_independent_processors_claim_one_snapshot(batch_gateway: _BatchesFakeGateway) -> None:
    gw = batch_gateway
    first = Batches(gw)
    await first.handle(_batch_msg(1, text="/batch"))
    await first.handle(_batch_msg(2, text="one snapshot"))
    await first.process()
    await first.handle(_batch_msg(3, text="/run"))
    async with UnifiedStorage(gw.config.database_path) as other:
        second = Batches(gw, batch_store=other.batches)
        await asyncio.gather(first.process(), second.process())
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1


async def test_batches_recovery_cannot_steal_a_live_submission(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, text="once"))
    await batches.handle(_batch_msg(3, text="/run"))
    submit = gw.submit_batch_task

    async def recover_during_enqueue(*args: Any, **kwargs: Any) -> int | None:
        monkeypatch.setattr(gw, "submit_batch_task", submit)
        other = Batches(gw)
        await other.process()
        return await submit(*args, **kwargs)

    monkeypatch.setattr(gw, "submit_batch_task", recover_during_enqueue)
    await batches.process()
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1


async def test_batches_competing_workers_and_commands_cannot_reopen_inflight_submission(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, text="once", file_name="one.txt"))
    batch_id = batches.open_batches()[0]["id"]
    await batches.handle(_batch_msg(3, text="/run"))
    submit = gw.submit_batch_task

    async def during_enqueue(*args: Any, **kwargs: Any) -> int | None:
        assert await batches.handle(_batch_msg(4, text="/run"))
        assert await batches.handle(_batch_msg(5, text="/cancel"))
        assert batches.batch_store.get_batch(batch_id)["state"] == "SUBMITTING"
        return await submit(*args, **kwargs)

    monkeypatch.setattr(gw, "submit_batch_task", during_enqueue)
    await asyncio.gather(batches.process(), batches.process())
    assert gw.downloaded == [2]
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1


async def test_batches_retry_only_the_missing_upload_without_enqueuing_broken_task(
    batch_gateway: _BatchesFakeGateway,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, file_name="keep.pdf"))
    await batches.handle(_batch_msg(3, file_name="lost.pdf"))
    await batches.process()
    batch_id = batches.open_batches()[0]["id"]
    lost = batches.batch_store.list_members(batch_id)[1]
    Path(json.loads(lost["attachments_json"])[0]["path"]).unlink()
    await batches.handle(_batch_msg(4, text="/run"))
    await batches.process()
    assert not gw.submitted_calls and gw.store.queue_count() == 0
    assert [m["state"] for m in batches.batch_store.list_members(batch_id)] == ["READY", "FAILED"]
    assert "/run" in gw.edits[-1][-1] and "/cancel" in gw.edits[-1][-1]
    restarted = Batches(gw)
    await restarted.handle(_batch_msg(5, text="/run"))
    await restarted.process()
    assert gw.downloaded == [2, 3, 3]
    assert len(gw.submitted_calls) == gw.store.queue_count() == 1
    assert all(Path(a["path"]).is_file() for a in gw.submitted_calls[0]["attachments"])


def test_batches_cleanup_defers_deletion_when_active_references_are_unreadable(
    batch_gateway: _BatchesFakeGateway,
) -> None:
    gw = batch_gateway
    storage = gw.store.storage
    gw.config.upload_dir.mkdir()
    upload = gw.config.upload_dir / "old.bin"
    upload.write_bytes(b"still needed")
    batch_id = storage.batches.create_batch(9, "manual")["id"]
    storage.batches.add_member(9, 2, batch_id, "{}")
    storage.batches.update_member(9, 2, "READY", None, '[{"path":')
    future = time.time() + 8 * 86400
    assert cleanup_expired_uploads(gw.config, storage, now=future) == 0 and upload.is_file()
    assert storage.tasks.recent_events()[-1]["kind"] == "CLEANUP"
    assert storage.batches.cancel_batch(batch_id)
    assert cleanup_expired_uploads(gw.config, storage, now=future) == 1


async def test_batches_cleanup_protects_unfinished_references_then_releases_them(
    batch_gateway: _BatchesFakeGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = batch_gateway
    batches = Batches(gw)
    storage = gw.store.storage
    await batches.handle(_batch_msg(1, text="/batch"))
    await batches.handle(_batch_msg(2, file_name="keep.pdf"))
    await batches.process()
    batch_id = batches.open_batches()[0]["id"]
    member = storage.batches.list_members(batch_id)[0]
    upload = Path(json.loads(member["attachments_json"])[0]["path"])
    orphan = upload.with_name("unreferenced.bin")
    orphan.write_bytes(b"orphan")
    future = time.time() + 8 * 86400

    def cleanup() -> int:
        return cleanup_expired_uploads(gw.config, storage, now=future)

    assert cleanup() == 1 and not orphan.exists() and upload.is_file()
    await batches.handle(_batch_msg(3, text="/run"))
    assert cleanup() == 0 and upload.is_file()  # SUBMIT
    submit = gw.submit_batch_task

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        assert cleanup() == 0 and upload.is_file()  # SUBMITTING

    monkeypatch.setattr(gw, "submit_batch_task", unavailable)
    await batches.process()
    assert storage.batches.get_batch(batch_id)["state"] == "ERROR"
    assert cleanup() == 0 and upload.is_file()
    monkeypatch.setattr(gw, "submit_batch_task", submit)
    restarted = Batches(gw)
    await restarted.handle(_batch_msg(4, text="/run"))
    await restarted.process()
    assert gw.downloaded == [2] and gw.store.queue_count() == 1
    assert cleanup() == 0 and upload.read_bytes() == b"synthetic upload"
    task = gw.store.claim_next()
    assert task["attachments"][0]["path"] == str(upload)
    assert cleanup() == 0 and upload.is_file()
    gw.store.complete(task["id"], "done")
    assert cleanup() == 1 and not upload.exists()

    await restarted.handle(_batch_msg(5, text="/batch"))
    await restarted.handle(_batch_msg(6, file_name="cancelled.pdf"))
    await restarted.process()
    await restarted.handle(_batch_msg(7, text="/cancel"))
    assert cleanup() == 1


# ---------------------------------------------------------------------------
# 3. Backups tests (UnifiedStorage 7 tables + config files + security + rollback)
# ---------------------------------------------------------------------------


def _seed_full_state(data_dir: Path, codex_home: Path, env_file: Path) -> None:
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n', encoding="utf-8")
    (data_dir / "claude").mkdir(parents=True, exist_ok=True)
    (data_dir / "claude" / "settings.json").write_text('{"model":"sonnet"}', encoding="utf-8")
    (data_dir / "config-template-state").mkdir(parents=True, exist_ok=True)
    (data_dir / "config-template-state" / "state.json").write_text('{"v":1}', encoding="utf-8")
    (data_dir / "inbox.key").write_bytes(b"\x11" * 32)
    env_file.write_text("TELEGRAM_BOT_TOKEN=env-secret-v1\n", encoding="utf-8")

    creds = Credentials(data_dir / "credentials.json")
    creds.save("codex", "https://relay-v1.invalid", "cred-secret-v1")

    prompt = PromptStore(data_dir / "codex-pre-instructions.txt")
    rev = prompt.save("Always run tests.\n")

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        storage.sessions.ensure_chat(
            7,
            9,
            ChatSettings("gpt-5.4", "high", "high", True, "codex", "sonnet", "medium", True),
        )
        storage.sessions.set_workdir(9, "codex", str(data_dir))
        storage.sessions.set_thread(9, "thread-main")
        storage.sessions.register_thread(9, "thread-main", baseline=2)
        storage.sessions.set_codex_prompt_state(
            enabled=True,
            updated_at=1000,
            length=len("Always run tests.\n"),
            sha256=rev,
        )
        storage.sessions.bind_group(-100777, 7, "Dev Group")
        storage.sessions.upsert_workspace(
            "topic:-100777:42",
            chat_id=-100777,
            topic_id=42,
            cwd=str(data_dir),
            engine="claude",
            model="opus",
            effort="high",
            session_id="claude-s42",
            metadata={"label": "backend"},
        )
        storage.sessions.set_dm_cwd_session(
            9,
            "codex",
            str(data_dir),
            "dm-sess-1",
            model="gpt-5.4",
            effort="high",
        )
        storage.goals.upsert_goal(
            "goal-1",
            "dm:9",
            9,
            "codex",
            "thread-main",
            "Ship v3.0 cleanly",
            status="paused",
            tokens_used=1200,
            token_budget=50000,
            turns_completed=3,
            detail="paused before backup",
        )
        storage.db.set_meta("endpoint_state:codex", "OK")
        storage.tasks.enqueue(7, 9, "thread-main", "task before backup", [])


def test_backups_full_unified_storage_roundtrip_and_legacy_compat(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    env_file = tmp_path / "codex-tg.env"
    _seed_full_state(data_dir, codex_home, env_file)

    backups = Backups(data_dir, env_file, codex_home=codex_home)
    snap = backups.create("full-snapshot")
    assert snap in backups.list()

    raw_backup = snap.read_bytes()
    assert raw_backup.startswith(MAGIC)
    assert b"cred-secret-v1" not in raw_backup
    assert b"Always run tests." not in raw_backup
    assert b"Ship v3.0 cleanly" not in raw_backup

    # Mutate all files & all 7 tables + enqueue a post-backup task that must survive restore
    (codex_home / "config.toml").write_text('model = "mutated"\n', encoding="utf-8")
    (data_dir / "claude" / "settings.json").write_text('{"model":"mutated"}', encoding="utf-8")
    PromptStore(data_dir / "codex-pre-instructions.txt").save("Changed prompt")
    Credentials(data_dir / "credentials.json").save("codex", "https://relay-v2.invalid", "cred-secret-v2")
    env_file.write_text("TELEGRAM_BOT_TOKEN=env-secret-v2\n", encoding="utf-8")

    with UnifiedStorage(data_dir / "gateway.db") as storage:
        storage.sessions.update_chat_settings(9, active_engine="claude", model="changed")
        storage.sessions.unbind_group(-100777)
        storage.sessions.bind_group(-100888, 7, "Extra Group")
        storage.sessions.delete_workspace("topic:-100777:42")
        storage.sessions.clear_dm_cwd_session(9, "codex", str(data_dir))
        storage.goals.clear_goal("thread-main", detail="cleared after backup")
        storage.db.set_meta("endpoint_state:codex", "ERROR")
        storage.tasks.enqueue(7, 9, "thread-main", "task after backup must stay", [])

    before = backups.restore(snap.name, 9, 7)
    assert before.is_file()
    assert backups.read(before.name)["reason"] == "before-restore"

    # Verify all config files restored
    assert (codex_home / "config.toml").read_text(encoding="utf-8") == 'model = "gpt-5.4"\n'
    assert json.loads((data_dir / "claude" / "settings.json").read_text(encoding="utf-8")) == {"model": "sonnet"}
    assert PromptStore(data_dir / "codex-pre-instructions.txt").read() == "Always run tests.\n"
    assert Credentials(data_dir / "credentials.json").get("codex")["api_key"] == "cred-secret-v1"
    assert env_file.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=env-secret-v1\n"

    # Verify all 7 tables + meta restored AND tasks preserved with monotonic thread_counters
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        settings = storage.sessions.chat_settings(9)
        assert settings.active_engine == "codex" and settings.model == "gpt-5.4"
        assert storage.sessions.is_group_authorized(-100777) is True
        assert storage.sessions.is_group_authorized(-100888) is False
        ws = storage.sessions.get_workspace("topic:-100777:42")
        assert ws is not None and ws.engine == "claude" and ws.session_id == "claude-s42"
        dm = storage.sessions.get_dm_cwd_session(9, "codex", str(data_dir))
        assert dm is not None and dm.session_id == "dm-sess-1"
        goal = storage.goals.get_goal("goal-1")
        assert goal is not None and goal.status == "paused" and goal.objective == "Ship v3.0 cleanly"
        assert storage.db.get_meta("endpoint_state:codex") == "OK"
        assert storage.tasks.queue_count() == 2
        # Enqueue another task -> thread_task_number must be > max existing (4 -> 5)
        _, _, next_num = storage.tasks.enqueue(7, 9, "thread-main", "post restore task", [])
        assert next_num == 5

    # Verify legacy format-1 backup (lacking the 4 new tables) restores safely without erasing new tables
    saved = backups.read(snap.name)
    for newer_table in ("authorized_groups", "workspaces", "dm_cwd_sessions", "goals"):
        saved["tables"].pop(newer_table, None)
    legacy_name = "20260101-000000-abcdef01.ctgbackup"
    nonce = os.urandom(12)
    key = backups.key_file.read_bytes()
    (backups.directory / legacy_name).write_bytes(
        MAGIC + nonce + AESGCM(key).encrypt(nonce, json.dumps(saved).encode("utf-8"), MAGIC)
    )
    backups.restore(legacy_name, 9, 7)
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        # New tables were safely skipped rather than crashing or wiping
        assert storage.sessions.get_workspace("topic:-100777:42") is not None
        assert storage.goals.get_goal("goal-1") is not None


def test_backups_security_rejections_and_automatic_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    env_file = tmp_path / "codex-tg.env"
    _seed_full_state(data_dir, codex_home, env_file)

    backups = Backups(data_dir, env_file, codex_home=codex_home)
    snap = backups.create("sec-test")

    # 1) Invalid backup filenames (path traversal / bad format)
    for bad_name in ("../escape.ctgbackup", "/etc/passwd", "bad.ctgbackup", "20260101-000000-ZZZZZZZZ.ctgbackup"):
        with pytest.raises(ValueError, match="名称无效"):
            backups.read(bad_name)

    # 2) Identity mismatch (wrong chat_id or wrong user_id)
    with pytest.raises(ValueError, match="授权身份"):
        backups.restore(snap.name, 999, 7)
    with pytest.raises(ValueError, match="授权身份"):
        backups.restore(snap.name, 9, 999)

    # 3) Tampered ciphertext & corrupt MAGIC
    tampered_copy = backups.directory / "20260101-010101-11111111.ctgbackup"
    raw = bytearray(snap.read_bytes())
    raw[-1] ^= 0x01
    tampered_copy.write_bytes(bytes(raw))
    with pytest.raises(InvalidTag):
        backups.read(tampered_copy.name)

    bad_magic = backups.directory / "20260101-010102-22222222.ctgbackup"
    bad_magic.write_bytes(b"BADMAGIC" + b"\x00" * 64)
    with pytest.raises(ValueError, match="加密备份"):
        backups.read(bad_magic.name)

    # 4) Wrong key, wrong key length, symlink key
    original_key = backups.key_file.read_bytes()
    try:
        backups.key_file.write_bytes(os.urandom(32))
        with pytest.raises(InvalidTag):
            backups.read(snap.name)

        backups.key_file.write_bytes(b"short")
        with pytest.raises(ValueError, match="长度无效"):
            backups.read(snap.name)
    finally:
        backups.key_file.write_bytes(original_key)

    orig_is_symlink = Path.is_symlink

    def fake_key_symlink(self_path: Path) -> bool:
        if self_path == backups.key_file:
            return True
        return orig_is_symlink(self_path)

    monkeypatch.setattr(Path, "is_symlink", fake_key_symlink)
    with pytest.raises(ValueError, match="密钥路径异常"):
        backups.read(snap.name)
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # 5) Automatic rollback to before-restore when restore fails mid-way
    # Mutate live state to "live-v2" before attempting a corrupted restore
    (codex_home / "config.toml").write_text('model = "live-v2"\n', encoding="utf-8")
    PromptStore(data_dir / "codex-pre-instructions.txt").save("live-v2 prompt\n")
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        storage.sessions.update_chat_settings(9, model="live-v2")

    # Craft a valid-identity encrypted backup that will fail AFTER writing files (unknown config item at end)
    broken_saved = backups.read(snap.name)
    broken_saved["files"]["unknown-injected-item"] = "aGVsbG8="
    broken_name = "20260101-020202-33333333.ctgbackup"
    nonce = os.urandom(12)
    (backups.directory / broken_name).write_bytes(
        MAGIC + nonce + AESGCM(original_key).encrypt(nonce, json.dumps(broken_saved).encode("utf-8"), MAGIC)
    )

    with pytest.raises(ValueError, match="未知配置项"):
        backups.restore(broken_name, 9, 7)

    # Confirm rollback restored live-v2 files AND database intact!
    assert (codex_home / "config.toml").read_text(encoding="utf-8") == 'model = "live-v2"\n'
    assert PromptStore(data_dir / "codex-pre-instructions.txt").read() == "live-v2 prompt\n"
    with UnifiedStorage(data_dir / "gateway.db") as storage:
        assert storage.sessions.chat_settings(9).model == "live-v2"
    # Confirm a before-restore snapshot was created
    assert any(backups.read(p.name).get("reason") == "before-restore" for p in backups.list() if p.name not in {tampered_copy.name, bad_magic.name, broken_name})


def test_backup_restore_sanitizes_legacy_dirty_goal_metadata(tmp_path: Path) -> None:
    """SEC-P8-01: Restoring a pre-v3.0.4 encrypted backup must never re-introduce plaintext keys into goals."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex_home"
    env_file = tmp_path / "codex-tg.env"
    _seed_full_state(data_dir, codex_home, env_file)

    backups = Backups(data_dir, env_file, codex_home=codex_home)
    snap = backups.create("clean-base")
    saved = backups.read(snap.name)
    key = backups.key_file.read_bytes()

    sentinel_key = "sk-proj-" + "backupgoal" + "_" + "0123456789" * 3
    sentinel_opaque = "opaque-backup-relay-secret-42"

    # Inject a simulated pre-v3.0.4 dirty goals row into the encrypted snapshot payload.
    assert isinstance(saved["tables"]["goals"], list) and saved["tables"]["goals"]
    saved["tables"]["goals"][0]["metadata_json"] = json.dumps(
        {
            "chat_id": 9,
            "cwd": "/srv/app",
            "model": "gpt-5.4",
            "endpoint": {
                "base_url": "https://relay.example.invalid/v1",
                "api_key": sentinel_key,
                "auth_token": sentinel_opaque,
            },
        },
        ensure_ascii=False,
    )
    saved["tables"]["goals"][0]["detail"] = f"Legacy failure with {sentinel_key}"

    legacy_name = "20260101-030303-44444444.ctgbackup"
    nonce = os.urandom(12)
    (backups.directory / legacy_name).write_bytes(
        MAGIC + nonce + AESGCM(key).encrypt(nonce, json.dumps(saved).encode("utf-8"), MAGIC)
    )

    backups.restore(legacy_name, 9, 7)

    with UnifiedStorage(data_dir / "gateway.db") as storage, storage.db.connect() as conn:
        row = conn.execute(
            "SELECT metadata_json, detail FROM goals WHERE goal_id=?",
            (saved["tables"]["goals"][0]["goal_id"],),
        ).fetchone()
    assert row is not None
    assert sentinel_key not in str(row["metadata_json"])
    assert sentinel_opaque not in str(row["metadata_json"])
    assert '"endpoint"' not in str(row["metadata_json"])
    assert json.loads(str(row["metadata_json"])) == {
        "chat_id": 9,
        "cwd": "/srv/app",
        "model": "gpt-5.4",
    }
    assert row["detail"] == "Legacy failure with [REDACTED_API_KEY]"

