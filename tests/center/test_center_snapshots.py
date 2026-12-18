"""Offline center snapshots. All writers, identities and service commands are synthetic."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import center_host as host
import center_restore
import center_source
import pytest
from release_fs import check_path, write_exclusive
from release_i18n import ToolError

from codex_deploy.db import Database

from .test_release_upgrade import _args, _source


@pytest.fixture
def center(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[host.Layout, Path]:
    monkeypatch.setattr(host, "_switch", lambda *a: pytest.fail("Unexpected switch"))
    return make_center(tmp_path, monkeypatch)


def make_center(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[host.Layout, Path]:
    layout = host.Layout(tmp_path / "center", tmp_path / "env", tmp_path / "units")
    code = layout.root / "versions/4.0.0-first"
    files = _source(code, b"4.0.0", b"first")
    (code / "source.sha256").write_text(center_source.source_digest(files), encoding="ascii")
    (layout.root / "backups").mkdir(mode=0o700)
    Database(layout.root / "data/deploy.db")
    monkeypatch.setattr(host, "_admin", lambda path, *, directory=False, **kw: check_path(path, directory=directory))
    monkeypatch.setattr(host, "_owner", lambda *a: None)
    monkeypatch.setattr(host, "_active", lambda unit: False)
    monkeypatch.setattr(host, "execute", lambda *a, **kw: pytest.fail("Unexpected service operation"))
    return layout, code


def _capture_wal(layout: host.Layout, code: Path) -> Path:
    db = Database(layout.root / "data/deploy.db")
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.create_component_sync_job("check", requested_by="test", job_id="committed")
        snapshot = host.snapshot(layout, code)
        assert (snapshot / "deploy.db-wal").stat().st_size > 0
    return snapshot


def _state(directory: Path) -> dict[str, tuple[int, bytes]]:
    return {item.name: (item.stat().st_ino, item.read_bytes()) for item in directory.iterdir()}


def test_missing_wal_still_has_schema_six_but_must_never_restore(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    data = layout.root / "data"
    assert Database(data / "deploy.db").get_component_sync_job("committed")
    main_only = layout.root / "detached.db"
    shutil.copyfile(backup / "deploy.db", main_only)
    with closing(sqlite3.connect(main_only)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone() == (6,)
        assert conn.execute("SELECT count(*) FROM component_sync_jobs").fetchone() == (0,)
    (backup / "deploy.db-wal").unlink()
    before = _state(data)
    args = _args("rollback")
    args.snapshot = backup.name
    monkeypatch.setattr(host, "preflight", lambda *a: code)
    monkeypatch.setattr(host, "_identity", lambda **kw: (1, 2, 3, 4))
    monkeypatch.setattr(host, "_permissions", lambda *a, **kw: None)
    with pytest.raises(ToolError) as error:
        host.maintain(layout, args, None)
    assert "WAL" in error.value.render("zh-CN") and "WAL" in error.value.render("en")
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(data) == before


def test_complete_wal_survives_restore_and_reopen_without_touching_snapshot(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    data = layout.root / "data"
    before = _state(backup)
    files = json.loads((backup / "snapshot.json").read_bytes())["files"]
    for name in ("version", "deploy.db", "deploy.db-wal"):
        assert files[name]["sha256"] == hashlib.sha256(before[name][1]).hexdigest()
        assert files[name]["size"] == len(before[name][1])
    assert files["deploy.db-journal"] is None and files["deploy.db-shm"] is None
    assert host.snapshot_target(layout, backup.name) == (backup, code)
    (data / "deploy.db").write_bytes(b"failed migration")
    (data / "deploy.db-shm").write_bytes(b"stale")
    (data / "deploy.db-journal").write_bytes(b"stale")
    (data / "component-sync.trigger").write_bytes(b"keep")
    host.restore_database(layout, backup)
    assert not (data / "deploy.db-shm").exists() and not (data / "deploy.db-journal").exists()
    assert (data / "deploy.db-wal").read_bytes() == before["deploy.db-wal"][1]
    assert (data / "component-sync.trigger").read_bytes() == b"keep"
    for _ in range(2):
        db = Database(data / "deploy.db")
        assert db.schema_version() == 6
        assert [job["id"] for job in db.list_component_sync_jobs()] == ["committed"]
    assert _state(backup) == before


@pytest.mark.parametrize("name", ["deploy.db", "deploy.db-wal", "version", "snapshot.json"])
@pytest.mark.parametrize("damage", ["remove", "same-size"])
def test_damaged_backup_never_displaces_live_files(center: tuple[host.Layout, Path], name: str, damage: str) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    path = backup / name
    if damage == "remove":
        path.unlink()
    else:
        raw = path.read_bytes()
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    data = layout.root / "data"
    before = _state(data)
    with pytest.raises(ToolError):
        host.snapshot_target(layout, backup.name)
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(data) == before


@pytest.mark.parametrize("name", ["deploy.db-wal", "deploy.db-shm", "deploy.db-journal", "unknown"])
def test_absent_is_explicit_and_new_files_are_rejected(center: tuple[host.Layout, Path], name: str) -> None:
    layout, code = center
    backup = host.snapshot(layout, code)
    assert host.snapshot_target(layout, backup.name) == (backup, code)
    (backup / name).write_bytes(b"")
    with pytest.raises(ToolError):
        host.snapshot_target(layout, backup.name)


@pytest.mark.parametrize("raw", [b"", b"not a database", b"SQLite format 3\0" + bytes(4096)])
def test_invalid_database_cannot_be_sealed(center: tuple[host.Layout, Path], raw: bytes) -> None:
    layout, code = center
    data = layout.root / "data"
    (data / "deploy.db").write_bytes(raw)
    before = _state(data)
    with pytest.raises(ToolError) as error:
        host.snapshot(layout, code)
    assert "SQLite" in error.value.render("en") and "SQLite" in error.value.render("zh-CN")
    assert not list((layout.root / "backups").iterdir())
    assert _state(data) == before


def _export_tree(directory: Path) -> None:
    directory.mkdir(mode=0o700)
    for name in (
        "codex-deploy.env",
        "keys/config-template-public.pem",
        "keys/config-template-private.pem",
        "keys/release-private.pem",
        "keys/release-public.pem",
        "releases/latest.json",
        "releases/latest.json.sig",
        "releases/history/components-synthetic.json",
        "releases/history/components-synthetic.json.sig",
    ):
        path = directory / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"synthetic offline input")


def _fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> host.Layout:
    fresh = host.Layout(tmp_path / "fresh", tmp_path / "fresh.env", tmp_path / "units")
    monkeypatch.setattr(host, "preflight", lambda *a: None)
    monkeypatch.setattr(host, "_identity", lambda **kw: pytest.fail("Unexpected account operation"))
    monkeypatch.setattr(host, "stage_source", lambda *a: pytest.fail("Unexpected staging"))
    return fresh


def test_old_main_only_export_fails_before_staging_or_creating_identities(
    center: tuple[host.Layout, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code = center
    backup = tmp_path / "export"
    _export_tree(backup)
    shutil.copyfile(_capture_wal(layout, code) / "deploy.db", backup / "deploy.db")
    fresh = _fresh(tmp_path, monkeypatch)
    for action in ("preflight", "install"):
        args = _args(action)
        args.public_base_url = "https://center.example.invalid/codex-deploy"
        args.from_backup = backup
        with pytest.raises(ToolError) as error:
            host.maintain(fresh, args, None)
        assert error.value.key == "host.snapshot_invalid"
    assert not fresh.root.exists() and not fresh.env.exists()


@pytest.mark.parametrize(
    "path",
    [
        "deploy.db",
        "deploy.db-wal",
        "codex-deploy.env",
        "keys/release-private.pem",
        "releases/history/components-synthetic.json",
        "snapshot.json",
    ],
)
def test_sealed_export_checked_again_before_import(
    center: tuple[host.Layout, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    layout, _ = center
    backup = tmp_path / "export"
    _export_tree(backup)
    center_restore.export_snapshot(layout.root / "data", backup)
    fresh = _fresh(tmp_path, monkeypatch)
    args = _args("preflight")
    args.public_base_url = "https://center.example.invalid/codex-deploy"
    args.from_backup = backup
    host.maintain(fresh, args, None)
    assert not fresh.root.exists() and not fresh.env.exists()
    if path == "deploy.db-wal":
        (backup / path).write_bytes(b"")
    elif path == "deploy.db":
        Database(backup / path).create_component_sync_job("check", requested_by="other")
    else:
        (backup / path).unlink()
    args.action = "install"
    with pytest.raises(ToolError):
        host.maintain(fresh, args, None)
    assert not fresh.root.exists() and not fresh.env.exists()
    fresh.root.mkdir()
    with pytest.raises(ToolError) as error:
        center_restore.restore_snapshot(backup, fresh.root, fresh.env, args.public_base_url)
    assert error.value.key == "host.snapshot_invalid"
    assert not list(fresh.root.iterdir()) and not fresh.env.exists()


def test_wal_only_schema_damage_is_detected_on_a_disposable_copy(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    data = layout.root / "data"
    db = Database(data / "deploy.db")
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("DROP TABLE sessions")
        before = {name: (data / name).read_bytes() for name in ("deploy.db", "deploy.db-wal")}
        with pytest.raises(ToolError) as error:
            host.snapshot(layout, code)
        assert error.value.key == "host.sqlite_invalid"
        assert all((data / name).read_bytes() == raw for name, raw in before.items())
    assert not list((layout.root / "backups").iterdir())


def test_same_version_replaced_source_is_not_the_sealed_identity(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    backup = host.snapshot(layout, code)
    changed = _source(code, b"4.0.0", b"other verified source")
    (code / "source.sha256").write_text(center_source.source_digest(changed), encoding="ascii")
    with pytest.raises(ToolError) as error:
        host.snapshot_target(layout, backup.name)
    assert error.value.key == "host.snapshot_invalid"


def test_version_and_main_only_legacy_copy_and_renamed_snapshot_are_rejected(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    clone = backup.with_name("20261218T001122Z-11223344")
    clone.mkdir(mode=0o700)
    for name in ("version", "deploy.db"):
        shutil.copyfile(backup / name, clone / name)
    with pytest.raises(ToolError):
        host.snapshot_target(layout, clone.name)
    for name in ("deploy.db-wal", "snapshot.json"):
        shutil.copyfile(backup / name, clone / name)
    with pytest.raises(ToolError):
        host.restore_database(layout, clone)


def test_capture_interrupted_before_publication_restarts_original_web_only(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code = center
    calls: list[list[str]] = []

    def interrupted(path: Path, data: bytes, mode: int) -> None:
        write_exclusive(path, data, mode)
        if path.name == "snapshot.json":
            raise KeyboardInterrupt

    monkeypatch.setattr(host, "write_exclusive", interrupted)
    monkeypatch.setattr(host, "execute", calls.append)
    monkeypatch.setattr(host, "_active", lambda unit: unit == center_source.TRIGGERS[1])
    with pytest.raises(KeyboardInterrupt):
        host.activate(layout, code, layout.root / "versions/4.0.1-next", "en")
    assert not list((layout.root / "backups").iterdir())
    assert calls == [
        ["systemctl", "stop", center_source.TRIGGERS[1]],
        ["systemctl", "stop", center_source.WEB],
        ["systemctl", "start", center_source.WEB],
        ["systemctl", "start", center_source.TRIGGERS[1]],
    ]


def test_interrupted_restore_puts_every_original_back_before_retry(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    layout, code = center
    backup = _capture_wal(layout, code)
    data = layout.root / "data"
    for name in ("deploy.db", "deploy.db-journal", "deploy.db-shm", "component-sync.trigger"):
        (data / name).write_bytes(b"previous")
    before = _state(data)
    replace = os.replace

    def interrupt_after_wal(source: Path, destination: Path) -> None:
        replace(source, destination)
        if destination.name == "deploy.db-wal":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_after_wal)
        with pytest.raises(KeyboardInterrupt):
            host.restore_database(layout, backup)
    assert _state(data) == before
    assert not list(layout.root.glob(".restore-*"))
    host.restore_database(layout, backup)
    assert Database(data / "deploy.db").get_component_sync_job("committed")


@pytest.mark.parametrize("failure", ["stop", "corrupt-previous", "restart"])
def test_failed_recovery_keeps_triggers_offline(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    layout, code = center
    calls = []
    stop = ["systemctl", "stop", center_source.WEB]
    switched = []

    def execute(args: list[str]) -> None:
        calls.append(args)
        if failure == "stop" and args == stop and calls.count(stop) == 2:
            raise ToolError("host.busy")

    def fail_switch(layout: host.Layout, target: Path) -> None:
        switched.append(target)
        if failure == "corrupt-previous":
            next((layout.root / "backups").iterdir()).joinpath("deploy.db").unlink()
        raise ToolError("host.health")

    monkeypatch.setattr(host, "_active", lambda unit: unit in center_source.TRIGGERS)
    monkeypatch.setattr(host, "execute", execute)
    monkeypatch.setattr(host, "_switch", fail_switch)
    with pytest.raises(ToolError) as error:
        host.activate(layout, code, layout.root / "versions/4.0.1-next", "en")
    assert error.value.key == "host.rollback_failed"
    assert all(call[1] != "start" for call in calls)
    assert (code in switched) == (failure == "restart")
    if failure == "restart":
        assert calls.count(stop) == 3


def test_wrong_restore_identity_and_missing_wal_cannot_even_stop_a_trigger(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    with pytest.raises(ToolError):
        host.activate(layout, code, layout.root / "versions/4.0.1-other", "en", backup)
    (backup / "deploy.db-wal").unlink()
    with pytest.raises(ToolError):
        host.activate(layout, code, code, "en", backup)


def test_process_exit_mid_restore_is_detected_after_restart(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys

    layout, code = center
    backup = _capture_wal(layout, code)
    before = _state(backup)
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import center_host as host
root = Path(sys.argv[2])
layout = host.Layout(root, root/'env', root/'units')
host._admin = lambda *a, **kw: None
host._owner = lambda *a: None
replace = os.replace
def cut_power(source, destination):
    replace(source, destination)
    if destination == root / '.restore-data/data/deploy.db':
        os._exit(73)
os.replace = cut_power
host.restore_database(layout, Path(sys.argv[3]))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            "-c",
            script,
            str(Path(host.__file__).parent),
            str(layout.root),
            str(backup),
        ],
        cwd=layout.root,
        timeout=30,
        check=False,
    )
    assert result.returncode == 73
    assert (layout.root / ".restore-data/deploy.db").is_file()
    assert not (layout.root / "data").exists()
    assert _state(backup) == before
    monkeypatch.setattr(host, "_check_platform", lambda: None)
    monkeypatch.setattr(host, "_identity", lambda **kw: pytest.fail("Unexpected account operation"))
    with pytest.raises(ToolError) as error:
        host.preflight(layout, None)
    assert error.value.key == "host.restore_interrupted"
    with pytest.raises(ToolError) as error:
        host.restore_database(layout, backup)
    assert error.value.key == "host.restore_interrupted"


def test_export_cli_in_isolated_interpreter_never_seals_a_preexisting_database(
    center: tuple[host.Layout, Path], tmp_path: Path
) -> None:
    import subprocess
    import sys

    layout, _ = center
    backup = tmp_path / "export"
    _export_tree(backup)
    data = layout.root / "data"
    command = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(Path(center_restore.__file__)),
        "--data-dir",
        str(data),
        "--output",
        str(backup),
    ]
    before = _state(data)
    result = subprocess.run([*command, "--locale", "en"], cwd=tmp_path, capture_output=True, timeout=30)
    assert result.returncode == 0 and b"snapshot.json" in result.stdout and not result.stderr
    center_restore.verify_export(backup)
    (backup / "snapshot.json").unlink()
    previous = (backup / "deploy.db").read_bytes()
    result = subprocess.run([*command, "--locale", "zh-CN"], cwd=tmp_path, capture_output=True, timeout=30)
    assert result.returncode == 1 and "快照" in result.stderr.decode("utf8") and not result.stdout
    assert not (backup / "snapshot.json").exists() and (backup / "deploy.db").read_bytes() == previous
    assert _state(data) == before


def test_bad_sqlite_with_matching_manifest_is_still_rejected_before_stop_or_write(
    center: tuple[host.Layout, Path],
) -> None:
    layout, code = center
    backup = host.snapshot(layout, code)
    data = layout.root / "data"
    original = _state(data)
    damaged = b"SQLite format 3\0" + bytes(4096)
    (backup / "deploy.db").write_bytes(damaged)
    receipt = backup / "snapshot.json"
    manifest = json.loads(receipt.read_bytes())
    del manifest["checksum"]
    manifest["files"]["deploy.db"] = {"size": len(damaged), "sha256": hashlib.sha256(damaged).hexdigest()}
    manifest["checksum"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    receipt.write_bytes(json.dumps(manifest, sort_keys=True).encode())
    before = _state(backup)
    with pytest.raises(ToolError, match="SQLite"):
        host.activate(layout, code, code, "en", backup)
    with pytest.raises(ToolError, match="SQLite"):
        host.restore_database(layout, backup)
    assert _state(data) == original and _state(backup) == before


@pytest.mark.parametrize("change", ["no-absence", "wrong-kind", "version", "invalid", "duplicate"])
def test_receipt_shape_and_absence_are_mandatory(center: tuple[host.Layout, Path], change: str) -> None:
    layout, code = center
    backup = host.snapshot(layout, code)
    path = backup / "snapshot.json"
    info = json.loads(path.read_bytes())
    if change == "no-absence":
        del info["files"]["deploy.db-wal"]
    if change == "wrong-kind":
        info["kind"] = "migration"
    if change == "version":
        info["format"] = True
    raw = json.dumps(info, sort_keys=True).encode()
    if change == "invalid":
        raw = b"\xff\x00not-json"
    if change == "duplicate":
        raw = b'{"format": 1, ' + raw[1:]
    path.write_bytes(raw)
    with pytest.raises(ToolError):
        host.snapshot_target(layout, backup.name)


def test_late_staging_damage_cannot_reach_live_directory(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    data = layout.root / "data"
    before = _state(data)

    def corrupt(path: Path, *args: object) -> None:
        if path.name == "deploy.db-wal":
            path.write_bytes(b"corrupted after copy")

    monkeypatch.setattr(host, "_owner", corrupt)
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(data) == before


def test_private_hardlink_or_unsafe_destination_never_displaces_live_files(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    backup = host.snapshot(layout, code)
    data = layout.root / "data"
    linked = layout.root / "linked"
    linked.hardlink_to(backup / "snapshot.json")
    with pytest.raises(ToolError, match="Unsafe"):
        host.snapshot_target(layout, backup.name)
    linked.unlink()
    linked.write_bytes(b"independent")
    (data / "deploy.db-shm").hardlink_to(linked)
    before = _state(data)
    with pytest.raises(ToolError, match="Unsafe"):
        host.restore_database(layout, backup)
    assert _state(data) == before


def test_successful_explicit_rollback_restores_exact_job_code_permissions_and_trigger(
    center: tuple[host.Layout, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code = center
    backup = _capture_wal(layout, code)
    current = layout.root / "versions/4.1.0-later"
    source = _source(current, b"4.1.0", b"later")
    (current / "source.sha256").write_text(center_source.source_digest(source), encoding="ascii")
    data = layout.root / "data"
    Database(data / "deploy.db").create_component_sync_job("check", requested_by="later", job_id="later")
    before = _state(backup)
    owners = {}
    calls: list[object] = []
    monkeypatch.setattr(host, "preflight", lambda *a: current)
    monkeypatch.setattr(host, "_identity", lambda **kw: (1, 2, 3, 4))
    monkeypatch.setattr(host, "_permissions", lambda *a, **kw: None)
    monkeypatch.setattr(host, "_owner", lambda path, uid, gid, mode: owners.update({path.name: (uid, gid, mode)}))
    monkeypatch.setattr(host, "_active", lambda unit: unit == center_source.TRIGGERS[0])
    monkeypatch.setattr(host, "execute", calls.append)
    monkeypatch.setattr(host, "_switch", lambda layout, target: calls.append(target))
    args = _args("rollback")
    args.snapshot = backup.name
    host.maintain(layout, args, None)
    assert calls == [
        ["systemctl", "stop", center_source.TRIGGERS[0]],
        ["systemctl", "stop", center_source.WEB],
        code,
        ["systemctl", "start", center_source.TRIGGERS[0]],
    ]
    assert owners == {name: (0, data.stat().st_gid, 0o660) for name in ("deploy.db", "deploy.db-wal")}
    assert [row["id"] for row in Database(data / "deploy.db").list_component_sync_jobs()] == ["committed"]
    assert _state(backup) == before
    previous = next(item for item in backup.parent.iterdir() if item != backup)
    assert host.snapshot_target(layout, previous.name) == (previous, current)
    host.restore_database(layout, previous)
    assert {row["id"] for row in Database(data / "deploy.db").list_component_sync_jobs()} == {"later", "committed"}


def test_existing_rollback_journal_is_required_even_if_it_holds_no_pending_transaction(
    center: tuple[host.Layout, Path],
) -> None:
    layout, code = center
    data = layout.root / "data"
    with closing(sqlite3.connect(data / "deploy.db")) as conn:
        assert conn.execute("PRAGMA journal_mode=PERSIST").fetchone() == ("persist",)
        conn.execute("CREATE TABLE retained(value TEXT)")
        conn.execute("INSERT INTO retained VALUES ('committed')")
        conn.commit()
    journal = data / "deploy.db-journal"
    original = journal.read_bytes()
    assert original
    backup = host.snapshot(layout, code)
    journal.unlink()
    host.restore_database(layout, backup)
    assert journal.read_bytes() == original
    (backup / "deploy.db-journal").unlink()
    before = _state(data)
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(data) == before


@pytest.mark.parametrize("action", ["capture", "export", "preflight", "restore"])
def test_wal_damage_before_sealing_or_with_matching_receipt_is_rejected(
    center: tuple[host.Layout, Path], tmp_path: Path, action: str
) -> None:
    layout, code = center
    data = layout.root / "data"
    backup = _capture_wal(layout, code)
    wal = backup / "deploy.db-wal"
    raw = wal.read_bytes()
    wal.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    if action in {"capture", "export"}:
        for name in ("deploy.db", "deploy.db-wal"):
            shutil.copyfile(backup / name, data / name)
    else:
        receipt = backup / "snapshot.json"
        info = json.loads(receipt.read_bytes())
        del info["checksum"]
        info["files"][wal.name]["sha256"] = hashlib.sha256(wal.read_bytes()).hexdigest()
        info["checksum"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
        receipt.write_bytes(json.dumps(info, sort_keys=True).encode())
    export = tmp_path / "export"
    _export_tree(export)
    before = _state(data)
    with pytest.raises(ToolError) as error:
        if action == "capture":
            host.snapshot(layout, code)
        elif action == "export":
            center_restore.export_snapshot(data, export)
        elif action == "preflight":
            host.snapshot_target(layout, backup.name)
        else:
            host.restore_database(layout, backup)
    assert error.value.key == "host.sqlite_invalid"
    assert _state(data) == before and list(backup.parent.iterdir()) == [backup]
    assert not (export / "snapshot.json").exists() and not (export / "deploy.db").exists()


def test_empty_wal_stays_empty_and_does_not_require_a_header(center: tuple[host.Layout, Path]) -> None:
    layout, code = center
    wal = layout.root / "data/deploy.db-wal"
    wal.write_bytes(b"")
    backup = host.snapshot(layout, code)
    host.restore_database(layout, backup)
    assert wal.read_bytes() == b""
