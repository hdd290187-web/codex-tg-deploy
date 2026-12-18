"""A healthy replacement must not consume work that rollback would discard."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_runtime_boundaries import _gateway
from test_updater_deployment import fake_host, isolated_paths, signed_unconfigured

from codex_tg.updater import deployment


@pytest.mark.parametrize("commit", [False, True])
async def test_provisional_gateway_reports_health_without_receiving_or_delivering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: bool,
) -> None:
    pending = tmp_path / "pending.json"
    pending.write_text('{"previous":"recovery-example"}', encoding="ascii")
    gateway, engine, telegram = _gateway(tmp_path)
    observed = asyncio.Event()
    offsets: list[int | None] = []
    active: list[str] = []

    async def receive(offset: int | None) -> list[dict[str, Any]]:
        offsets.append(offset)
        observed.set()
        await gateway.stop_event.wait()
        return []

    async def worker() -> None:
        active.append("running")
        await gateway.stop_event.wait()

    monkeypatch.setattr(telegram, "get_updates", receive, raising=False)
    monkeypatch.setattr(gateway.delivery, "delivery_worker", worker)
    monkeypatch.setattr(gateway.batches, "run", worker)
    monkeypatch.setattr(gateway.inbox, "dispatch", worker)
    gateway.storage.inbox.enqueue_batch([], 711)
    run = asyncio.create_task(gateway.run())
    try:
        async def ready() -> None:
            while not gateway.health.bound_port:
                if run.done():
                    await run
                    pytest.fail("gateway stopped before the health probe")
                await asyncio.sleep(.01)

        await asyncio.wait_for(ready(), 15)
        reader, writer = await asyncio.open_connection("127.0.0.1", gateway.health.bound_port)
        try:
            writer.write(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            payload = json.loads((await asyncio.wait_for(reader.read(), 10)).split(b"\r\n\r\n", 1)[1])
        finally:
            writer.close()
            await writer.wait_closed()
        assert payload["gateway"] == "ok" and payload["db"] and payload["engines"]["codex"]["healthy"]
        assert not active and not offsets and not telegram.sent and not engine.run_requests
        assert payload["activation_pending"] is True
        if commit:
            pending.unlink()
            await asyncio.wait_for(observed.wait(), 10)
            assert offsets == [711] and len(active) == 3
            assert (await gateway.health.snapshot())["activation_pending"] is False
    finally:
        gateway.stop_event.set()
        await asyncio.wait_for(run, 10)
    assert engine.closed and telegram.closed
    if not commit:
        assert pending.is_file() and not active and not offsets and not telegram.sent


@pytest.mark.parametrize("location", ["attachments", "../outside", ""])
def test_custom_upload_directory_stops_before_touching_installed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str,
) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    config = deployment.parse_env_file(paths.env_file)
    config["CODEX_TG_UPLOAD_DIR"] = str(paths.data_dir / location) if location else ""
    deployment.write_env(paths.env_file, config)
    before = {path: path.read_bytes() for path in (paths.env_file, paths.credentials_path, paths.database_path)}
    releases = set(paths.releases.iterdir())
    events.clear()
    with pytest.raises(RuntimeError, match="CUSTOM_UPLOAD_DIR_REQUIRES_MANUAL_MIGRATION"):
        deployment.perform(args, paths)
    assert not events and set(paths.releases.iterdir()) == releases and not (paths.root / "pending.json").exists()
    assert all(path.read_bytes() == data for path, data in before.items())



def test_failed_directory_sync_after_commit_must_not_erase_fresh_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_tg.storage import UnifiedStorage

    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    pending = paths.root / "pending.json"
    previous_release = paths.current.resolve()
    written = False

    def lose_sync(directory: Path) -> None:
        nonlocal written
        if directory != paths.root or pending.exists() or written:
            return
        # The marker is already gone. A worker is now allowed to confirm a new update.
        with UnifiedStorage(paths.database_path) as store:
            store.inbox.enqueue_batch([(711, b"accepted", True)], 712)
        written = True
        raise OSError("directory sync failed")

    monkeypatch.setattr(deployment, "_fsync_dir", lose_sync)
    with pytest.raises(OSError, match="directory sync failed"):
        deployment.perform(args, paths)
    assert written and not pending.exists()
    with UnifiedStorage(paths.database_path) as store:
        assert store.inbox.get_offset() == 712
        assert store.inbox.get_update(711).payload == b"accepted"
    assert paths.current.resolve() != previous_release
