"""Offline recovery tests. Every managed path and every database is disposable."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from codex_tg.updater import UpdaterPaths, deployment, recovery, resolve_link_target, switch_symlink


@pytest.fixture
def layout(tmp_path: Path) -> UpdaterPaths:
    paths = UpdaterPaths(
        root=tmp_path / "app", codex_home=tmp_path / "home", env_file=tmp_path / "etc/env",
        service_unit=tmp_path / "units/gateway.service", update_unit=tmp_path / "units/update.service",
        updater_bin=tmp_path / "bin/updater", cli_wrapper=tmp_path / "bin/wrapper",
        release_public_key=tmp_path / "etc/release.pub", config_public_key=tmp_path / "etc/config.pub",
    )
    paths.root.mkdir()
    return paths


def _release(paths: UpdaterPaths, version: str) -> None:
    release = paths.releases / version
    release.mkdir(parents=True)
    (release / "VERSION").write_text(version, encoding="ascii")
    switch_symlink(paths.current, release)


def _database(paths: UpdaterPaths) -> None:
    paths.data_dir.mkdir(exist_ok=True)
    with closing(sqlite3.connect(paths.database_path)) as db:
        db.execute("CREATE TABLE retained (value TEXT)")
        db.commit()


@pytest.fixture
def installed(layout: UpdaterPaths) -> UpdaterPaths:
    p = layout
    _release(p, "4.0.0")
    _database(p)
    for path in (p.env_file, p.service_unit, p.update_unit, p.updater_bin, p.cli_wrapper, p.release_public_key,
                 p.config_public_key, p.codex_home / "config.toml", p.codex_home / ".env", p.credentials_path,
                 p.uploads_dir / "nested/item", p.request_socket_unit, p.request_handler_unit, p.request_helper):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"old")
    (p.root / "installation.json").write_bytes(b'{"version":"4.0.0","update_request":true}')
    return p


def _upgraded(paths: UpdaterPaths) -> Path:
    snapshot = recovery.capture(paths, active=True, enabled=True, reason="upgrade")
    _release(paths, "4.0.1")
    for path in (paths.env_file, paths.service_unit, paths.credentials_path, paths.codex_home / "config.toml",
                 paths.codex_home / ".env", paths.request_socket_unit, paths.request_handler_unit, paths.request_helper):
        path.write_bytes(b"new")
    (paths.uploads_dir / "later").write_bytes(b"later")
    with closing(sqlite3.connect(paths.database_path)) as db:
        db.execute("CREATE TABLE later (value TEXT)")
        db.commit()
    return snapshot


def _live(paths: UpdaterPaths) -> dict[Path, object]:
    # Inodes also catch a failed check which replaces a file with identical bytes.
    result: dict[Path, object] = {paths.current: resolve_link_target(paths.current)}
    for root in (paths.data_dir, paths.env_file.parent, paths.service_unit.parent, paths.updater_bin.parent, paths.codex_home):
        for path in (root, *root.rglob("*")):
            if path.exists():
                result[path] = (path.stat().st_ino, path.stat().st_mode, path.read_bytes() if path.is_file() else None)
    marker = paths.root / "installation.json"
    result[marker] = marker.read_bytes() if marker.exists() else None
    return result


def _reject(paths: UpdaterPaths, snapshot: Path) -> None:
    before = _live(paths)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT|SNAPSHOT_RELEASE_MISSING"):
        recovery.restore(paths, snapshot)
    assert _live(paths) == before
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT|SNAPSHOT_RELEASE_MISSING"):
        recovery.validate_snapshot(paths, snapshot)
    assert _live(paths) == before


@pytest.mark.parametrize("missing", [
    "data", "data/gateway.db", "data/credentials.json", "data/uploads/nested/item", "environment", "installation",
    "service", "updater", "wrapper", "updater-unit", "release-key", "config-key", "config.toml", ".env",
    "update-request-socket", "update-request-handler", "update-request-helper", "snapshot.json",
])
def test_missing_file_is_never_an_instruction_to_delete_current_state(installed: UpdaterPaths, missing: str) -> None:
    snapshot = _upgraded(installed)
    path = snapshot / missing
    path.rename(snapshot.parent / "misplaced")
    _reject(installed, snapshot)


@pytest.mark.parametrize("changed", ["data/credentials.json", "data/uploads/nested/item", "environment", "config.toml",
                                    "service", "update-request-helper", "data/unrecorded", "proxy-dropin"])
def test_same_size_corruption_or_unrecorded_file_blocks_restore(installed: UpdaterPaths, changed: str) -> None:
    snapshot = _upgraded(installed)
    (snapshot / changed).write_bytes(b"bad")
    _reject(installed, snapshot)


@pytest.mark.parametrize("damage", ["old-receipt", "missing-absence", "changed-flag", "malformed"])
def test_receipt_must_prove_even_absent_files(installed: UpdaterPaths, damage: str) -> None:
    snapshot = _upgraded(installed)
    receipt = snapshot / "snapshot.json"
    info = json.loads(receipt.read_bytes())
    if damage == "old-receipt":
        info = {key: info[key] for key in ("reason", "active", "enabled", "release", "claude", "proxy_active")}
    elif damage == "missing-absence":
        del info["files"]["proxy-dropin"]
    elif damage == "changed-flag":
        info["active"] = False
    receipt.write_bytes(b"{" if damage == "malformed" else json.dumps(info).encode())
    _reject(installed, snapshot)


def test_preflight_checks_retained_release_before_displacing_data(installed: UpdaterPaths) -> None:
    snapshot = _upgraded(installed)
    (installed.releases / "4.0.0/VERSION").unlink()
    _reject(installed, snapshot)


@pytest.mark.parametrize("bad", [b"", b"not sqlite", b"SQLite format 3\0" + bytes(4096)])
def test_unreadable_sqlite_cannot_be_sealed_even_with_matching_file_digest(installed: UpdaterPaths, bad: bytes) -> None:
    installed.database_path.write_bytes(bad)
    before = _live(installed)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.capture(installed, active=True, enabled=True, reason="upgrade")
    assert _live(installed) == before
    assert not list((installed.root / "backups").glob("*/snapshot.json"))


def test_preflight_reads_wal_on_disposable_copy_and_never_changes_backup(installed: UpdaterPaths) -> None:
    p = installed
    with closing(sqlite3.connect(p.database_path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("INSERT INTO retained VALUES ('via wal')")
        db.commit()
        snapshot = recovery.capture(p, active=False, enabled=True, reason="upgrade")
    data = snapshot / "data"
    before = {f.name: f.read_bytes() for f in data.iterdir() if f.is_file()}
    assert before["gateway.db-wal"]
    assert recovery.validate_snapshot(p, snapshot)["enabled"] is True
    p.database_path.write_bytes(b"failed migration")
    recovery.restore(p, snapshot)
    with closing(sqlite3.connect(p.database_path)) as db:
        assert db.execute("SELECT value FROM retained").fetchall() == [("via wal",)]
    assert {f.name: f.read_bytes() for f in data.iterdir() if f.is_file()} == before
    (data / "gateway.db-wal").unlink()
    _reject(p, snapshot)


def test_preflight_and_restore_acceptable_after_old_root_files_are_archived(installed: UpdaterPaths) -> None:
    p = installed
    snapshot = _upgraded(p)
    (snapshot / "legacy-config.toml").write_bytes(b"offline archive")
    before = _live(p)
    assert recovery.validate_snapshot(p, snapshot)["release"] == str((p.releases / "4.0.0").resolve())
    assert _live(p) == before
    recovery.restore(p, snapshot)
    assert resolve_link_target(p.current) == (p.releases / "4.0.0").resolve()
    assert all(f.read_bytes() == b"old" for f in (p.request_socket_unit, p.request_handler_unit, p.request_helper,
                                                 p.credentials_path, p.codex_home / "config.toml", p.env_file))
    assert not (p.uploads_dir / "later").exists()


@pytest.mark.parametrize("reason", ["install", "deploy"])
def test_fresh_failure_can_restore_explicitly_absent_state(layout: UpdaterPaths, reason: str) -> None:
    p = layout
    snapshot = recovery.capture(p, active=False, enabled=False, reason=reason)
    assert recovery.validate_snapshot(p, snapshot)["release"] == ""
    _release(p, "4.0.0")
    _database(p)
    p.credentials_path.write_bytes(b"new")
    p.env_file.parent.mkdir()
    p.env_file.write_bytes(b"new")
    recovery.restore(p, snapshot)
    assert not p.data_dir.exists() and not p.env_file.exists() and not p.current.exists()


@pytest.mark.parametrize("version", ["2.4.1", "3.2.0"])
def test_historical_layout_may_lack_specific_modern_files(layout: UpdaterPaths, version: str) -> None:
    p = layout
    _release(p, version)
    p.data_dir.mkdir()
    if version == "2.4.1":
        p.service_unit.parent.mkdir()
        p.service_unit.write_bytes(b"legacy")
    else:
        _database(p)
        p.env_file.parent.mkdir()
        p.env_file.write_bytes(b"legacy")
    snapshot = recovery.capture(p, active=version == "2.4.1", enabled=False, reason="migrate")
    (snapshot / "legacy-config.toml").write_bytes(b"offline")
    p.credentials_path.write_bytes(b"later")
    p.request_helper.parent.mkdir()
    p.request_helper.write_bytes(b"later")
    recovery.restore(p, snapshot)
    assert not p.credentials_path.exists() and not p.request_helper.exists()
    assert p.database_path.exists() == (version == "3.2.0")
    assert p.service_unit.exists() == (version == "2.4.1")


def test_incomplete_staged_copy_never_replaces_service_data(installed: UpdaterPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    p = installed
    snapshot = _upgraded(p)
    before = _live(p)
    copy = recovery.copy_state

    def lose_file(source: Path, target: Path) -> None:
        copy(source, target)
        (target / "credentials.json").unlink()

    monkeypatch.setattr(recovery, "copy_state", lose_file)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.restore(p, snapshot)
    assert _live(p) == before


def test_retired_proxy_is_checked_before_live_data_changes(installed: UpdaterPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    p = installed
    proxy = p.root.parent / "proxy"
    proxy.mkdir()
    (proxy / "configuration").write_bytes(b"old")
    monkeypatch.setattr(recovery, "legacy_proxy_files", lambda _paths: (proxy,))
    snapshot = _upgraded(p)
    (snapshot / "legacy").mkdir()
    shutil.copytree(proxy, snapshot / "legacy/proxy")
    recovery.seal_legacy_proxy(p, snapshot)
    assert recovery.validate_snapshot(p, snapshot)["active"] is True
    (snapshot / "legacy/proxy/configuration").write_bytes(b"bad")
    _reject(p, snapshot)


@pytest.mark.parametrize("missing", ["database_path", "env_file", "credentials_path", "service_unit", "request_helper"])
def test_managed_installation_cannot_be_sealed_with_missing_requirements(installed: UpdaterPaths, missing: str) -> None:
    getattr(installed, missing).unlink()
    before = _live(installed)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.capture(installed, active=False, enabled=False, reason="upgrade")
    assert _live(installed) == before
    assert not list((installed.root / "backups").glob("*/snapshot.json"))


def test_failed_resume_restores_uninstalled_state_without_recreating_units(installed: UpdaterPaths) -> None:
    p = installed
    marker = p.root / "installation.json"
    marker.write_bytes(b'{"version":"4.0.0","uninstalled":true,"update_request":true}')
    removed = (p.service_unit, p.update_unit, p.updater_bin, p.cli_wrapper,
               p.request_socket_unit, p.request_handler_unit, p.request_helper)
    for path in removed:
        path.unlink()
    snapshot = recovery.capture(p, active=False, enabled=False, reason="resume")
    for path in removed:
        path.write_bytes(b"new")
    marker.write_bytes(b"{}")
    recovery.restore(p, snapshot)
    assert not any(path.exists() for path in removed)
    assert json.loads(marker.read_bytes())["uninstalled"] is True
    assert p.credentials_path.read_bytes() == b"old"


def test_bad_sqlite_is_rejected_even_when_inventory_and_checksum_match(installed: UpdaterPaths) -> None:
    snapshot = _upgraded(installed)
    db = snapshot / "data/gateway.db"
    damaged = bytes(db.stat().st_size)
    db.write_bytes(damaged)
    # Model a snapshot writer that calculated correct digests of an unreadable DB.
    receipt = snapshot / "snapshot.json"
    info = json.loads(receipt.read_bytes())
    del info["checksum"]
    info["files"]["data/gateway.db"]["sha256"] = hashlib.sha256(damaged).hexdigest()
    payload = json.dumps(info, sort_keys=True, separators=(",", ":")).encode()
    info["checksum"] = hashlib.sha256(payload).hexdigest()
    receipt.write_bytes(json.dumps(info).encode())
    _reject(installed, snapshot)


def test_partial_proxy_copy_cannot_be_sealed_or_used(installed: UpdaterPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    p = installed
    proxy = p.root.parent / "proxy"
    proxy.write_bytes(b"original")
    monkeypatch.setattr(recovery, "legacy_proxy_files", lambda _paths: (proxy,))
    snapshot = _upgraded(p)
    receipt = (snapshot / "snapshot.json").read_bytes()
    (snapshot / "legacy").mkdir()
    (snapshot / "legacy/proxy").write_bytes(b"partial")
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.seal_legacy_proxy(p, snapshot)
    assert (snapshot / "snapshot.json").read_bytes() == receipt
    assert proxy.read_bytes() == b"original"
    _reject(p, snapshot)


@pytest.mark.parametrize("interrupted", [False, True])
def test_rollback_preflight_preserves_live_state_and_pointer_before_service_control(
    installed: UpdaterPaths, monkeypatch: pytest.MonkeyPatch, interrupted: bool,
) -> None:
    p = installed
    snapshot = _upgraded(p)
    (snapshot / "data/gateway.db").unlink()
    pointer = p.root / ("pending.json" if interrupted else "installation.json")
    receipt = json.dumps({"previous": snapshot.name, "version": "4.0.1"}).encode()
    pointer.write_bytes(receipt)
    p.env_file.write_bytes(b'CODEX_TG_VERSION="4.0.1"\n')
    before = _live(p)
    monkeypatch.setattr(deployment, "systemctl", lambda *_a, **_kw: pytest.fail("premature service control"))
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        deployment.perform(argparse.Namespace(action="rollback", accept_rollback=True), p)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        deployment.recover(p, snapshot)
    assert _live(p) == before and pointer.read_bytes() == receipt
    assert list(snapshot.parent.iterdir()) == [snapshot]


def test_lost_gateway_entry_point_blocks_preflight_even_when_version_survives(installed: UpdaterPaths) -> None:
    binary = installed.releases / "4.0.0/bin/codex-tg-gateway"
    binary.parent.mkdir()
    binary.write_bytes(b"original")
    snapshot = _upgraded(installed)
    binary.unlink()
    _reject(installed, snapshot)


def test_stale_installation_marker_is_not_a_usable_recovery_point(installed: UpdaterPaths) -> None:
    (installed.root / "installation.json").write_bytes(b'{"version":"4.1.0"}')
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.capture(installed, active=True, enabled=False, reason="upgrade")


def test_broken_destination_is_detected_before_data_swap(installed: UpdaterPaths) -> None:
    p = installed
    snapshot = _upgraded(p)
    # An interrupted deployment left an ordinary directory in place of a link.
    (p.claude_dir / "current").mkdir(parents=True)
    _reject(p, snapshot)
    assert (p.claude_dir / "current").is_dir()


def test_changed_retained_claude_binary_blocks_restore(installed: UpdaterPaths) -> None:
    p = installed
    binary = p.claude_dir / "versions/old"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"old")
    switch_symlink(p.claude_dir / "current", binary)
    snapshot = _upgraded(p)
    binary.write_bytes(b"bad")
    _reject(p, snapshot)


def test_permission_change_is_detected_before_copy(installed: UpdaterPaths) -> None:
    snapshot = _upgraded(installed)
    saved = snapshot / "environment"
    saved.chmod(0o400)
    try:
        _reject(installed, snapshot)
    finally:
        saved.chmod(0o600)


@pytest.mark.parametrize("reason", ["upgrade", "signed-update", "migrate", "resume", "rollback"])
def test_missing_previous_release_cannot_be_recorded_as_fresh_install(layout: UpdaterPaths, reason: str) -> None:
    _database(layout)
    before = _live(layout)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.capture(layout, active=False, enabled=False, reason=reason)
    assert _live(layout) == before


def test_incomplete_capture_cannot_publish_a_receipt(installed: UpdaterPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    copy = recovery.copy_state

    def skip_upload(source: Path, target: Path) -> None:
        copy(source, target)
        (target / "uploads/nested/item").unlink()

    before = _live(installed)
    monkeypatch.setattr(recovery, "copy_state", skip_upload)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.capture(installed, active=False, enabled=False, reason="upgrade")
    assert _live(installed) == before
    assert not list((installed.root / "backups").glob("*/snapshot.json"))
