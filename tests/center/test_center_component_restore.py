"""Offline rollback and migration across the SQLite and signed component boundary."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import bootstrap_center
import center_host as host
import center_restore as restore
import prune_releases
import pytest
import release
from release_i18n import ToolError

from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.services.component_sync import ComponentSyncEngine, ComponentSyncFacade

from .conftest import ROOT, KeyMaterial, StaticSandboxVerifier, StaticUpstreamFetcher, make_component_candidate
from .test_center_snapshots import _state, make_center

PAIR = ("components.json", "components.json.sig")
MARKERS = (".component-sync.pending", ".components.previous.json", ".components.previous.json.sig")
URL = "https://center.example.invalid/codex-deploy"
Managed = tuple[host.Layout, Path, ComponentSyncEngine]


@pytest.fixture
def managed(tmp_path: Path, key_material: KeyMaterial, monkeypatch: pytest.MonkeyPatch) -> Managed:
    layout, code = make_center(tmp_path, monkeypatch)
    root = layout.root
    shutil.copytree(key_material.release_public.parent, root / "keys")
    (root / "releases").mkdir()
    worker = ComponentSyncEngine(
        Database(root / "data/deploy.db"),
        root / "releases",
        root / "keys/release-private.pem",
        root / "keys/release-public.pem",
        upstream_fetcher=StaticUpstreamFetcher(make_component_candidate()),
        sandbox_verifier=StaticSandboxVerifier(),
    )
    return layout, code, worker


def _publish(worker: ComponentSyncEngine, version: str) -> str:
    worker.upstream_fetcher = StaticUpstreamFetcher(make_component_candidate(version))
    result = worker.run_check_job(force=True)
    assert result.status == "SUCCEEDED" and result.release_id, result.summary
    return result.release_id


def _pair(directory: Path) -> tuple[bytes, bytes]:
    return (directory / PAIR[0]).read_bytes(), (directory / PAIR[1]).read_bytes()


def _archive(worker: ComponentSyncEngine, rid: str) -> tuple[Path, Path]:
    path = worker.history_dir / f"components-{rid}.json"
    return path, path.with_suffix(".json.sig")


def _reseal(backup: Path, name: str) -> None:
    receipt = backup / "snapshot.json"
    info = json.loads(receipt.read_bytes())
    del info["checksum"]
    data = (backup / name).read_bytes()
    info["files"][name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    info["checksum"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
    receipt.write_bytes(json.dumps(info, sort_keys=True).encode())


def test_rollback_recovers_wal_active_pair_after_retention_without_private_key(
    managed: Managed, center_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code, worker = managed
    with closing(worker.db.connect()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        first = _publish(worker, "0.173.0")
        original = _pair(worker.release_dir)
        snapshot = host.snapshot(layout, code)
    before = _state(snapshot)
    sealed = json.loads((snapshot / "snapshot.json").read_bytes())["files"]
    for name, content in zip(PAIR, original, strict=True):
        assert sealed[name] == {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
        if os.name != "nt":
            assert (snapshot / name).stat().st_mode & 0o777 == 0o600
    second = _publish(worker, "0.174.0")
    newer = _pair(worker.release_dir)
    for index, rid in enumerate((first, second)):
        os.utime(_archive(worker, rid)[0], (1700000000 + index,) * 2)
    assert prune_releases.main(["--release-dir", str(worker.release_dir), "--keep-components", "1", "--apply"]) == 0
    assert not any(p.exists() for p in _archive(worker, first))
    worker.private_key_path.unlink()
    permissions = {}
    monkeypatch.setattr(host, "_owner", lambda p, uid, gid, mode: permissions.update({p.name: (uid, gid, mode)}))
    assert host.snapshot_target(layout, snapshot.name) == (snapshot, code)
    host.restore_database(layout, snapshot)
    assert _pair(worker.release_dir) == original == _pair(snapshot)
    assert tuple(p.read_bytes() for p in _archive(worker, first)) == original
    assert tuple(p.read_bytes() for p in _archive(worker, second)) == newer
    owner = worker.release_dir.stat()
    for name in PAIR:
        assert permissions[name] == (owner.st_uid, owner.st_gid, 0o644)
    settings = replace(center_settings, release_dir=worker.release_dir, signing_public_key_path=worker.public_key_path)
    status = ComponentSyncFacade(worker.db, settings).get_status()
    assert status["current"]["signature_valid"] and status["current"]["release_id"] == first
    assert status["alert"] is None and [row["id"] for row in status["history"]] == [first]
    assert worker.process_pending_jobs() == [] and _state(snapshot) == before


def test_rollback_to_unpublished_state_removes_only_live_pair_and_allows_bootstrap(managed: Managed) -> None:
    layout, code, worker = managed
    snapshot = host.snapshot(layout, code)
    first = _publish(worker, "0.173.0")
    original = _pair(worker.release_dir)
    host.restore_database(layout, snapshot)
    assert worker.db.active_component_release() is None
    assert not any((worker.release_dir / name).exists() for name in PAIR)
    assert tuple(p.read_bytes() for p in _archive(worker, first)) == original
    assert worker.process_pending_jobs() == []
    assert _publish(worker, "0.174.0") != first


@pytest.mark.parametrize("damage", ["missing", "other-signed-pair", "wrong-key", "changed-label", "duplicate-active"])
def test_unrecoverable_snapshot_rejected_before_stop_or_restore(managed: Managed, damage: str) -> None:
    layout, code, worker = managed
    _publish(worker, "0.172.0")
    _publish(worker, "0.173.0")
    backup = host.snapshot(layout, code)
    _publish(worker, "0.174.0")
    if damage == "missing":
        (backup / PAIR[1]).unlink(missing_ok=True)
    elif damage == "other-signed-pair":
        for name in PAIR:
            shutil.copyfile(worker.release_dir / name, backup / name)
            _reseal(backup, name)
    elif damage == "wrong-key":
        shutil.copyfile(layout.root / "keys/config-template-public.pem", worker.public_key_path)
    else:
        with closing(sqlite3.connect(backup / "deploy.db")) as conn:
            if damage == "changed-label":
                conn.execute("UPDATE component_releases SET codex_version='0.1.1' WHERE status='ACTIVE'")
            else:
                conn.execute("UPDATE component_releases SET status='ACTIVE'")
            conn.commit()
        _reseal(backup, "deploy.db")
    before, live = _state(layout.root / "data"), _pair(worker.release_dir)
    with pytest.raises(ToolError):
        host.activate(layout, code, code, "en", backup)
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(layout.root / "data") == before and _pair(worker.release_dir) == live


@pytest.mark.parametrize("damage", [*MARKERS, "missing-half", "wrong-key", "mismatched-row", "no-active"])
def test_capture_rejects_incomplete_or_inconsistent_publication(managed: Managed, damage: str) -> None:
    layout, code, worker = managed
    _publish(worker, "0.173.0")
    if damage in MARKERS:
        (worker.release_dir / damage).write_bytes(b"interrupted")
    elif damage == "missing-half":
        (worker.release_dir / PAIR[1]).unlink()
    elif damage == "wrong-key":
        shutil.copyfile(layout.root / "keys/config-template-public.pem", worker.public_key_path)
    else:
        with closing(worker.db.connect()) as conn:
            if damage == "no-active":
                conn.execute("UPDATE component_releases SET status='ARCHIVED'")
            else:
                conn.execute("UPDATE component_releases SET signature_b64='other'")
    with pytest.raises(ToolError):
        host.snapshot(layout, code)
    assert not list((layout.root / "backups").iterdir())


@pytest.mark.parametrize("cut", PAIR)
def test_interruption_restores_original_pair_and_sqlite_before_retry(
    managed: Managed, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    layout, code, worker = managed
    first = _publish(worker, "0.173.0")
    snapshot = host.snapshot(layout, code)
    second = _publish(worker, "0.174.0")
    for rid in (first, second):
        for path in _archive(worker, rid):
            path.unlink()
    worker.history_dir.rmdir()
    data = layout.root / "data"
    before, live = _state(data), _pair(worker.release_dir)
    original = os.replace
    hit = False

    def interrupt(src: Path, dst: Path) -> None:
        nonlocal hit
        original(src, dst)
        if dst == worker.release_dir / cut and not hit:
            hit = True
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            host.restore_database(layout, snapshot)
    assert _state(data) == before and _pair(worker.release_dir) == live
    assert not (layout.root / ".restore-data").exists() and not worker.history_dir.exists()
    assert worker.verify_release_files()["manifest"]["release_id"] == second
    host.restore_database(layout, snapshot)
    assert worker.verify_release_files()["manifest"]["release_id"] == first
    assert tuple(p.read_bytes() for p in _archive(worker, first)) == _pair(snapshot)


def test_failed_activation_restores_pre_rollback_pair_and_database(
    managed: Managed, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code, worker = managed
    first = _publish(worker, "0.173.0")
    snapshot = host.snapshot(layout, code)
    second = _publish(worker, "0.174.0")
    transitions: list[tuple[str, str]] = []

    def switch(*_: object) -> None:
        active = worker.db.active_component_release()
        assert active
        transitions.append((active["id"], worker.verify_release_files()["manifest"]["release_id"]))
        if len(transitions) == 1:
            raise ToolError("host.health")

    monkeypatch.setattr(host, "execute", lambda *a: None)
    monkeypatch.setattr(host, "_switch", switch)
    with pytest.raises(ToolError) as error:
        host.activate(layout, code, code, "en", snapshot)
    assert error.value.key == "host.recovered"
    assert transitions == [(first, first), (second, second)]


def _export_input(layout: host.Layout, directory: Path) -> None:
    directory.mkdir(mode=0o700)
    for name in ("keys", "releases"):
        shutil.copytree(layout.root / name, directory / name)
    (directory / "codex-deploy.env").write_bytes(b"offline test")
    for name in ("latest.json", "latest.json.sig"):
        (directory / "releases" / name).write_bytes(b"offline test")


@pytest.mark.parametrize("marker", MARKERS)
def test_switch_evidence_blocks_both_export_and_import_even_with_matching_receipt(
    managed: Managed, tmp_path: Path, marker: str
) -> None:
    layout, _, worker = managed
    _publish(worker, "0.173.0")
    before = tmp_path / "before"
    _export_input(layout, before)
    (before / "releases" / marker).write_bytes(b"unfinished")
    with pytest.raises(ToolError):
        restore.export_snapshot(layout.root / "data", before)
    assert not (before / "deploy.db").exists() and not (before / "snapshot.json").exists()
    after = tmp_path / "after"
    _export_input(layout, after)
    restore.export_snapshot(layout.root / "data", after)
    (after / "releases" / marker).write_bytes(b"unfinished")
    _reseal(after, "releases/" + marker)
    destination = tmp_path / "new"
    destination.mkdir()
    with pytest.raises(ToolError):
        restore.verify_export(after)
    with pytest.raises(ToolError) as error:
        restore.restore_snapshot(after, destination, destination / "new.env", URL)
    assert error.value.key == "host.snapshot_invalid" and not list(destination.iterdir())


def test_migration_rejects_stale_signed_pair_and_active_row_without_files(managed: Managed, tmp_path: Path) -> None:
    layout, _, worker = managed
    _publish(worker, "0.173.0")
    stale = tmp_path / "stale"
    _export_input(layout, stale)
    _publish(worker, "0.174.0")
    for missing in (False, True):
        if missing:
            for name in PAIR:
                (stale / "releases" / name).unlink()
        with pytest.raises(ToolError):
            restore.export_snapshot(layout.root / "data", stale)
        assert not (stale / "snapshot.json").exists() and not (stale / "deploy.db").exists()


def _migration_input(
    layout: host.Layout, worker: ComponentSyncEngine, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release.publish("4.0.0", project_root=ROOT, release_dir=worker.release_dir, keys_dir=layout.root / "keys")
    source.mkdir(mode=0o700)
    for name in ("keys", "releases"):
        shutil.copytree(layout.root / name, source / name)
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "temporary-offline-password")
    bootstrap_center.main(["--output", str(source / "codex-deploy.env"), "--public-base-url", URL])


def test_migration_accepts_a_never_published_center_and_rechecks_db_against_signed_bytes(
    managed: Managed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, _, worker = managed
    source = tmp_path / "export"
    _migration_input(layout, worker, source, monkeypatch)
    restore.export_snapshot(layout.root / "data", source)
    restore.verify_export(source)
    target = tmp_path / "target"
    target.mkdir()
    restore.restore_snapshot(source, target, target / "new.env", URL)
    assert Database(target / "data/deploy.db").active_component_release() is None
    assert not any((target / "releases" / name).exists() for name in PAIR)
    _publish(worker, "0.173.0")
    for name in PAIR:
        shutil.copyfile(worker.release_dir / name, source / "releases" / name)
        _reseal(source, "releases/" + name)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ToolError):
        restore.verify_export(source)
    with pytest.raises(ToolError):
        restore.restore_snapshot(source, other, other / "new.env", URL)
    assert not list(other.iterdir())


@pytest.mark.parametrize("published", [False, True])
def test_legacy_receipt_is_usable_only_without_an_active_release(managed: Managed, published: bool) -> None:
    layout, code, worker = managed
    if published:
        _publish(worker, "0.173.0")
    backup = host.snapshot(layout, code)
    receipt = backup / "snapshot.json"
    info = json.loads(receipt.read_bytes())
    del info["checksum"]
    for name in PAIR:
        if not published:
            assert info["files"][name] is None
        del info["files"][name]
        (backup / name).unlink(missing_ok=True)
    info["checksum"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
    receipt.write_bytes(json.dumps(info, sort_keys=True).encode())
    if published:
        with pytest.raises(ToolError):
            host.snapshot_target(layout, backup.name)
        with pytest.raises(ToolError):
            host.restore_database(layout, backup)
    else:
        assert host.snapshot_target(layout, backup.name) == (backup, code)
        host.restore_database(layout, backup)
        assert worker.db.active_component_release() is None


def test_migration_rebuilds_missing_active_archive_only_from_authenticated_live_files(
    managed: Managed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, _, worker = managed
    rid = _publish(worker, "0.173.0")
    original = _pair(worker.release_dir)
    for path in _archive(worker, rid):
        path.unlink()
    worker.history_dir.rmdir()
    source = tmp_path / "export"
    _migration_input(layout, worker, source, monkeypatch)
    restore.export_snapshot(layout.root / "data", source)
    target = tmp_path / "target"
    target.mkdir()
    restore.restore_snapshot(source, target, target / "new.env", URL)
    assert not (source / "releases/history").exists()
    assert _pair(target / "releases") == original
    assert tuple((target / "releases/history" / path.name).read_bytes() for path in _archive(worker, rid)) == original


@pytest.mark.parametrize("wrong", ["release", "signature", "missing"])
def test_switch_rejects_generic_health_success_without_exact_signed_component_status(
    managed: Managed, monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    layout, code, worker = managed
    rid = _publish(worker, "0.173.0")
    layout.units.mkdir()
    # The unit copies and pointer are confined to tmp_path. No symlink privileges or services are needed.
    monkeypatch.setattr(Path, "symlink_to", lambda self, *a, **kw: self.write_bytes(b"test pointer"))
    monkeypatch.setattr(host, "execute", lambda *a: None)
    status: dict[str, object] = {"status": "ok", "database": True, "schema_version": 6}
    if wrong != "missing":
        status.update(
            components_release="other" if wrong == "release" else rid, components_signature_valid=wrong != "signature"
        )
    monkeypatch.setattr(host, "health", lambda: status)
    with pytest.raises(ToolError) as error:
        host._switch(layout, code)
    assert error.value.key == "host.health"
    status.update(components_release=rid, components_signature_valid=True)
    host._switch(layout, code)


def test_standard_library_host_uses_isolated_verifier_on_sealed_bytes(
    managed: Managed, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code, worker = managed
    _publish(worker, "0.173.0")
    worker.private_key_path.unlink()
    run = subprocess.run
    find_spec = importlib.util.find_spec

    home = layout.root / "blank-home"
    home.mkdir()

    def isolated(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert command[:3] == [str(code / ".venv/bin/python"), "-I", "-B"]
        # Give the child the test interpreter and the same blank home, never a system installation.
        kwargs["env"] = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        kwargs["env"].update(HOME=str(home), USERPROFILE=str(home))
        return run([sys.executable, *command[1:]], **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "cryptography" else find_spec(name))
    monkeypatch.setattr(subprocess, "run", isolated)
    snapshot = host.snapshot(layout, code)
    shutil.copyfile(layout.root / "keys/config-template-public.pem", worker.public_key_path)
    with pytest.raises(ToolError) as error:
        host.snapshot_target(layout, snapshot.name)
    assert error.value.key == "release.invalid"


def test_live_switch_or_pruning_cannot_interleave_with_restore(managed: Managed) -> None:
    layout, code, worker = managed
    _publish(worker, "0.173.0")
    snapshot = host.snapshot(layout, code)
    _publish(worker, "0.174.0")
    live, data = _pair(worker.release_dir), _state(layout.root / "data")
    with release.release_lock(worker.release_dir), pytest.raises(ToolError):
        host.restore_database(layout, snapshot)
    marker = worker.release_dir / ".component-sync.pending"
    marker.write_bytes(b"unfinished")
    with pytest.raises(ToolError):
        host.restore_database(layout, snapshot)
    assert _pair(worker.release_dir) == live and _state(layout.root / "data") == data
    assert marker.read_bytes() == b"unfinished"


@pytest.mark.parametrize("cut", ["components.json", "components.json.sig", "archive"])
def test_process_exit_during_pair_publication_leaves_db_parked_and_originals_recoverable(
    managed: Managed, cut: str
) -> None:
    layout, code, worker = managed
    first = _publish(worker, "0.173.0")
    snapshot = host.snapshot(layout, code)
    _publish(worker, "0.174.0")
    before = _pair(worker.release_dir)
    previous_db = worker.db.path.read_bytes()
    for path in _archive(worker, first):
        path.unlink()
    stop = _archive(worker, first)[1] if cut == "archive" else worker.release_dir / cut
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import center_host as host
root, backup, stop = map(Path, sys.argv[2:])
host._admin = lambda *a, **kw: None
host._owner = lambda *a: None
replace = os.replace
def stop_after_write(source, destination):
    replace(source, destination)
    if destination == stop:
        os._exit(73)
os.replace = stop_after_write
host.restore_database(host.Layout(root, root/'env', root/'units'), backup)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            script,
            str(Path(host.__file__).parent),
            str(layout.root),
            str(snapshot),
            str(stop),
        ],
        cwd=layout.root,
        timeout=30,
        check=False,
    )
    assert result.returncode == 73
    recovery = layout.root / ".restore-data"
    assert _pair(recovery) == before and (recovery / "deploy.db").read_bytes() == previous_db
    assert not (layout.root / "data").exists()
    with pytest.raises(ToolError) as error:
        host.restore_database(layout, snapshot)
    assert error.value.key == "host.restore_interrupted"


def test_staged_signature_damage_fails_before_database_or_live_changes(
    managed: Managed, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, code, worker = managed
    _publish(worker, "0.173.0")
    backup = host.snapshot(layout, code)
    _publish(worker, "0.174.0")
    before, live = _state(layout.root / "data"), _pair(worker.release_dir)

    def corrupt(path: Path, *_: object) -> None:
        if path.name == "components.json.sig":
            path.write_bytes(b"x" * 64)

    monkeypatch.setattr(host, "_owner", corrupt)
    with pytest.raises(ToolError):
        host.restore_database(layout, backup)
    assert _state(layout.root / "data") == before and _pair(worker.release_dir) == live
    assert not (layout.root / ".restore-data").exists()


def test_migration_rejects_mixed_signature_before_seal_and_verifies_import_even_with_matching_row(
    managed: Managed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, _, worker = managed
    _publish(worker, "0.173.0")
    stale_signature = _pair(worker.release_dir)[1]
    _publish(worker, "0.174.0")
    backup = tmp_path / "export"
    _migration_input(layout, worker, backup, monkeypatch)
    sig = backup / "releases/components.json.sig"
    actual = sig.read_bytes()
    sig.write_bytes(stale_signature)
    with pytest.raises(ToolError):
        restore.export_snapshot(layout.root / "data", backup)
    assert not (backup / "snapshot.json").exists() and not (backup / "deploy.db").exists()
    sig.write_bytes(actual)
    restore.export_snapshot(layout.root / "data", backup)
    sig.write_bytes(stale_signature)
    _reseal(backup, "releases/components.json.sig")
    with closing(sqlite3.connect(backup / "deploy.db")) as conn:
        conn.execute(
            "UPDATE component_releases SET signature_b64=? WHERE status='ACTIVE'",
            (base64.b64encode(stale_signature).decode("ascii"),),
        )
        conn.commit()
    _reseal(backup, "deploy.db")
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(ToolError) as error:
        restore.restore_snapshot(backup, target, target / "new.env", URL)
    assert error.value.key == "release.invalid" and not list(target.iterdir())
