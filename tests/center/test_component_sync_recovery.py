"""Offline regression cases for signing, crash recovery and component retention."""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import prune_releases
import pytest
from fastapi.testclient import TestClient
from release import release_lock
from release_i18n import ToolError

from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.services import component_sync as cs
from codex_deploy.services.component_sync import ComponentSyncEngine, ComponentSyncFacade

from .conftest import (
    KeyMaterial,
    StaticSandboxVerifier,
    StaticUpstreamFetcher,
    login_and_get_csrf,
    make_component_candidate,
)


@pytest.fixture
def worker(center_settings: Settings, key_material: KeyMaterial) -> ComponentSyncEngine:
    return ComponentSyncEngine(
        Database(center_settings.database_path),
        center_settings.release_dir,
        key_material.release_private,
        key_material.release_public,
        upstream_fetcher=StaticUpstreamFetcher(make_component_candidate()),
        sandbox_verifier=StaticSandboxVerifier(),
    )


def _restart(worker: ComponentSyncEngine) -> ComponentSyncEngine:
    return ComponentSyncEngine(
        Database(worker.db.path),
        worker.release_dir,
        worker.private_key_path,
        worker.public_key_path,
        upstream_fetcher=worker.upstream_fetcher,
        sandbox_verifier=worker.sandbox_verifier,
    )


def _publish(worker: ComponentSyncEngine, version: str) -> str:
    worker.upstream_fetcher = StaticUpstreamFetcher(make_component_candidate(version))
    result = worker.run_check_job(force=True)
    assert result.status == "SUCCEEDED" and result.release_id, result.summary
    return result.release_id


@pytest.mark.parametrize("action", ["check", "rollback"])
def test_trigger_io_failure_never_leaves_an_executable_request(
    worker: ComponentSyncEngine, center_client: TestClient, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    original = _pair(worker)
    earlier = worker.db.list_component_sync_jobs()
    headers = {"X-CSRF-Token": login_and_get_csrf(center_client)}

    def failed(_self: ComponentSyncFacade, job_id: str, requested: str) -> None:
        assert requested == action
        # A signer woken by a late write failure cannot see the uncommitted request.
        assert worker.db.get_component_sync_job(job_id) is None
        raise OSError("synthetic trigger failure not for display")

    monkeypatch.setattr(ComponentSyncFacade, "_touch_trigger", failed)
    reply = center_client.post(f"/codex-deploy/api/components/{action}", headers=headers,
                               json={"release_id": target} if action == "rollback" else {})
    assert reply.status_code == 503 and "synthetic" not in reply.text
    assert reply.json()["detail"]["code"] == "component.triggerFailed"
    assert worker.db.list_component_sync_jobs() == earlier
    assert _restart(worker).process_pending_jobs() == []
    _assert_active(worker, current, original)


def test_acknowledgement_lost_after_trigger_commit_reports_the_actual_job(
    worker: ComponentSyncEngine, center_settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    web = ComponentSyncFacade(worker.db, center_settings)
    original = worker.db.component_transaction

    @contextmanager
    def lost_response(connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        with original(connection) as conn:
            yield conn
        if connection is None:
            raise sqlite3.OperationalError("synthetic commit acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(worker.db, "component_transaction", lost_response)
        job = web.request_check()
    assert job["status"] == "PENDING" and job == worker.db.get_component_sync_job(job["id"])
    results = _restart(worker).process_pending_jobs()
    assert len(results) == 1 and results[0].job_id == job["id"]
    assert _restart(worker).process_pending_jobs() == []


@pytest.mark.parametrize("action", ["check", "rollback"])
def test_signer_marks_orphaned_claim_before_intent_failed_without_replaying(
    worker: ComponentSyncEngine, center_settings: Settings, action: str,
) -> None:
    previous = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    original = _pair(worker)
    facade = ComponentSyncFacade(worker.db, center_settings)
    job = facade.request_rollback(previous) if action == "rollback" else facade.request_check()
    claimed = worker.db.claim_next_pending_sync_job()
    assert claimed is not None and claimed["id"] == job["id"] and claimed["status"] == "RUNNING"
    assert _restart(worker).process_pending_jobs() == []
    failed = worker.db.get_component_sync_job(job["id"])
    assert failed and failed["status"] == "FAILED" and failed["completed_at"]
    assert failed["error_summary"] == "COMPONENT_SYNC_INTERRUPTED"
    assert facade.get_status()["pending_jobs"] == 0
    assert _restart(worker).process_pending_jobs() == []
    assert worker.db.get_component_sync_job(job["id"]) == failed
    _assert_active(worker, current, original)


def _pair(worker: ComponentSyncEngine) -> tuple[bytes, bytes]:
    root = worker.release_dir
    return (root / "components.json").read_bytes(), (root / "components.json.sig").read_bytes()


def _assert_active(worker: ComponentSyncEngine, rid: str, original: tuple[bytes, bytes]) -> None:
    assert _pair(worker) == original
    live = worker.verify_release_files()
    assert live["signature_valid"] and live["manifest"]["release_id"] == rid
    active = worker.db.active_component_release()
    assert active and active["id"] == rid and active["manifest_sha256"] == live["sha256"]
    assert [row["id"] for row in worker.db.list_component_releases() if row["status"] == "ACTIVE"] == [rid]


@pytest.mark.parametrize("action", ["check", "rollback"])
@pytest.mark.parametrize("point", ["live_signature", "activate", "finish"])
def test_failed_switch_keeps_last_good_pair_and_database(
    worker: ComponentSyncEngine, monkeypatch: pytest.MonkeyPatch, action: str, point: str
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    history = set(worker.history_dir.iterdir())
    write = cs.atomic_write_bytes
    finish = worker.db.finish_component_sync_job
    observed: list[tuple[bytes, bytes]] = []

    def fail_signature(path: Path, data: bytes, mode: int) -> None:
        if path.name == "components.json.sig":
            raise OSError("synthetic write failure")
        write(path, data, mode)

    def fail_database(*args: Any, **kwargs: Any) -> None:
        observed.append(_pair(worker))
        raise sqlite3.OperationalError("synthetic busy")

    def fail_finish(job_id: str, status: str, **kwargs: Any) -> None:
        if status == "SUCCEEDED":
            observed.append(_pair(worker))
            raise sqlite3.OperationalError("synthetic finish error")
        finish(job_id, status, **kwargs)

    with monkeypatch.context() as patch:
        if point == "live_signature":
            patch.setattr(cs, "atomic_write_bytes", fail_signature)
        elif point == "activate":
            method = "activate_component_release" if action == "rollback" else "upsert_component_release"
            patch.setattr(worker.db, method, fail_database)
        else:
            patch.setattr(worker.db, "finish_component_sync_job", fail_finish)
        result = worker.run_check_job(force=True) if action == "check" else worker.run_rollback_job(target)
    assert result.status == "FAILED"
    job = worker.db.get_component_sync_job(result.job_id)
    assert job and job["status"] == "FAILED" and job["published_release_id"] is None
    _assert_active(worker, current, before)
    assert set(worker.history_dir.iterdir()) == history
    if point != "live_signature":
        assert observed == [before]  # a rejected DB write never exposes the proposed release
    assert len(worker.db.list_component_releases()) == 2
    assert worker.run_rollback_job(target).status == "SUCCEEDED"


class _Interrupted(BaseException):
    """Simulate the process going away without executing ordinary error handling."""


@pytest.mark.parametrize("cut", ["components.json", "components.json.sig"])
@pytest.mark.parametrize("action", ["bootstrap", "check", "rollback"])
def test_restart_reconciles_interrupted_switch_even_with_empty_queue(
    worker: ComponentSyncEngine, center_settings: Settings, monkeypatch: pytest.MonkeyPatch, cut: str, action: str
) -> None:
    target = current = None
    if action != "bootstrap":
        target = _publish(worker, "0.173.0")
        current = _publish(worker, "0.174.0")
    before = _pair(worker) if current else None
    write = cs.atomic_write_bytes

    def interrupt(path: Path, data: bytes, mode: int) -> None:
        write(path, data, mode)
        if path.name == cut:
            raise _Interrupted

    with monkeypatch.context() as patch, pytest.raises(_Interrupted):
        patch.setattr(cs, "atomic_write_bytes", interrupt)
        if action == "rollback":
            assert target
            worker.run_rollback_job(target)
        else:
            worker.run_check_job(force=True)
    interrupted = worker.db.latest_component_sync_job()
    assert interrupted
    web = ComponentSyncFacade(worker.db, center_settings)
    assert web.get_status()["alert"]["level"] == "error"
    with pytest.raises(ToolError):
        prune_releases.main(["--release-dir", str(worker.release_dir), "--keep-components", "1", "--apply"])
    # An idle signer needs only the public key to recover the last committed state.
    worker.private_key_path.unlink()
    restarted = _restart(worker)
    assert restarted.process_pending_jobs() == []
    assert restarted.process_pending_jobs() == []
    job = restarted.db.get_component_sync_job(interrupted["id"])
    assert job and job["status"] == "FAILED" and job["completed_at"]
    if current:
        assert before
        _assert_active(restarted, current, before)
        assert len(list(worker.history_dir.iterdir())) == 4
    else:
        assert restarted.db.active_component_release() is None
        assert not (worker.release_dir / "components.json").exists()
        assert not (worker.release_dir / "components.json.sig").exists()
        assert not list(worker.history_dir.iterdir())


def test_web_detects_signed_pointer_disagreement_and_only_signer_repairs(
    worker: ComponentSyncEngine, center_settings: Settings
) -> None:
    _publish(worker, "0.173.0")
    old = _pair(worker)
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    for name, data in zip(("components.json", "components.json.sig"), old, strict=True):
        (worker.release_dir / name).write_bytes(data)
    web = ComponentSyncFacade(worker.db, center_settings)
    status = web.get_status()
    assert status["alert"]["level"] == "error" and not status["current"]["release_id"]
    assert _pair(worker) == old
    worker.private_key_path.unlink()
    restarted = _restart(worker)
    assert restarted.process_pending_jobs() == []
    _assert_active(restarted, current, before)
    assert web.get_status()["alert"] is None


def test_prune_hides_missing_candidates_rejects_queue_and_rechecks_claimed_job(
    worker: ComponentSyncEngine, center_settings: Settings
) -> None:
    web = ComponentSyncFacade(worker.db, center_settings)
    ids = [_publish(worker, f"0.{version}.0") for version in range(170, 174)]
    for n, rid in enumerate(ids):
        os.utime(worker.history_dir / f"components-{rid}.json", (1700000000 + n,) * 2)
    assert worker.run_rollback_job(ids[0]).status == "SUCCEEDED"
    before = _pair(worker)
    queued = web.request_rollback(ids[1])
    trigger = center_settings.trigger_path.read_bytes()
    assert prune_releases.main(["--release-dir", str(worker.release_dir), "--keep-components", "1", "--apply"]) == 0
    assert [row["id"] for row in web.list_history(limit=2)] == [ids[3], ids[0]]
    assert [row["id"] for row in web.get_status()["history"]] == [ids[3], ids[0]]
    assert len(worker.db.list_component_releases()) == 4  # audit rows survive pruning
    with pytest.raises(ValueError, match="归档"):
        web.request_rollback(ids[2])
    assert center_settings.trigger_path.read_bytes() == trigger
    outcomes = worker.process_pending_jobs()
    assert len(outcomes) == 1 and outcomes[0].job_id == queued["id"] and outcomes[0].status == "FAILED"
    _assert_active(worker, ids[0], before)
    assert worker.run_rollback_job(ids[3]).status == "SUCCEEDED"


@pytest.mark.parametrize("problem", ["missing_json", "missing_signature", "incomplete_json", "wrong_signature", "metadata"])
def test_archive_must_match_signed_database_row_before_display_or_use(
    worker: ComponentSyncEngine, center_settings: Settings, problem: str
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    archive = worker.history_dir / f"components-{target}.json"
    signature = archive.with_suffix(".json.sig")
    worker.private_key_path.unlink()
    if problem == "missing_json":
        archive.unlink()
    elif problem == "missing_signature":
        signature.unlink()
    elif problem == "incomplete_json":
        archive.write_bytes(archive.read_bytes()[:32])
    elif problem == "wrong_signature":
        signature.write_bytes(before[1])
    else:
        conn = worker.db.connect()
        try:
            conn.execute("UPDATE component_releases SET codex_version='0.111.0' WHERE id=?", (target,))
        finally:
            conn.close()
    web = ComponentSyncFacade(worker.db, center_settings)
    assert [row["id"] for row in web.list_history()] == [current]
    with pytest.raises(ValueError, match="归档"):
        web.request_rollback(target)
    assert not center_settings.trigger_path.exists()
    assert worker.run_rollback_job(target).status == "FAILED"
    _assert_active(worker, current, before)


@pytest.mark.parametrize("action", ["check", "rollback"])
def test_switch_recovers_even_if_active_archive_is_missing_and_new_writes_fail(
    worker: ComponentSyncEngine, center_settings: Settings, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    archive = worker.history_dir / f"components-{current}.json"
    archive.unlink()
    write = cs.atomic_write_bytes
    full = False

    def no_space(path: Path, data: bytes, mode: int) -> None:
        nonlocal full
        if path.name == "components.json.sig":
            full = True
        if full:
            raise OSError("synthetic disk full")
        write(path, data, mode)

    with monkeypatch.context() as patch:
        patch.setattr(cs, "atomic_write_bytes", no_space)
        result = worker.run_check_job(force=True) if action == "check" else worker.run_rollback_job(target)
    assert full and result.status == "FAILED"
    _assert_active(worker, current, before)
    assert not archive.exists()
    web = ComponentSyncFacade(worker.db, center_settings)
    assert [row["id"] for row in web.list_history()] == [target]
    assert worker.run_rollback_job(target).status == "SUCCEEDED"


@pytest.mark.parametrize("failure", ["crash", "unlink", "after_commit"])
def test_committed_job_survives_late_failure_and_restart(
    worker: ComponentSyncEngine, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    previous = _publish(worker, "0.173.0")
    worker.upstream_fetcher = StaticUpstreamFetcher(make_component_candidate("0.174.0"))
    transaction = worker.db.component_transaction

    lost_publish_ack = False

    @contextmanager
    def lost_ack(connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        nonlocal lost_publish_ack
        with transaction(connection) as conn:
            yield conn
            # The job creation and stale-job cleanup transactions also run before
            # activation. Inject a lost acknowledgement only for the actual switch.
            switched = conn.execute(
                "SELECT 1 FROM component_releases WHERE status='ACTIVE' AND id<>?", (previous,),
            ).fetchone() is not None
        if connection is None and switched:
            lost_publish_ack = True
            raise sqlite3.OperationalError("synthetic failure after commit")

    def cleanup_error() -> None:
        if failure == "crash":
            raise _Interrupted
        raise OSError("synthetic cleanup failure")

    with monkeypatch.context() as patch:
        if failure == "after_commit":
            patch.setattr(worker.db, "component_transaction", lost_ack)
        else:
            patch.setattr(worker, "_clear_intent", cleanup_error)
        if failure == "crash":
            with pytest.raises(_Interrupted):
                worker.run_check_job()
        else:
            assert worker.run_check_job().status == "SUCCEEDED"
    job = worker.db.latest_component_sync_job()
    assert job and job["status"] == "SUCCEEDED" and job["published_release_id"] != previous
    assert lost_publish_ack == (failure == "after_commit")
    before = _pair(worker)
    restarted = _restart(worker)
    assert restarted.process_pending_jobs() == []
    _assert_active(restarted, job["published_release_id"], before)
    assert restarted.db.get_component_sync_job(job["id"]) == job
    assert prune_releases.main(["--release-dir", str(worker.release_dir), "--apply"]) == 0


def test_recovery_waits_for_valid_signed_archive_and_never_uses_db_as_a_substitute(
    worker: ComponentSyncEngine, center_settings: Settings
) -> None:
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    live_sig = worker.release_dir / "components.json.sig"
    archive_sig = worker.history_dir / f"components-{current}.json.sig"
    live_sig.unlink()
    archive_sig.unlink()
    worker.private_key_path.unlink()
    web = ComponentSyncFacade(worker.db, center_settings)
    assert not web.get_status()["current"]["signature_valid"]
    with pytest.raises(RuntimeError, match="归档"):
        _restart(worker).process_pending_jobs()
    assert not live_sig.exists() and not archive_sig.exists()
    archive_sig.write_bytes(before[1])
    assert _restart(worker).process_pending_jobs() == []
    _assert_active(worker, current, before)


def test_prune_holding_lock_prevents_switch_without_touching_live_or_archives(worker: ComponentSyncEngine) -> None:
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    history = set(worker.history_dir.iterdir())
    with release_lock(worker.release_dir):
        assert worker.run_check_job(force=True).status == "FAILED"
    _assert_active(worker, current, before)
    assert set(worker.history_dir.iterdir()) == history
    assert worker.run_check_job(force=True).status == "SUCCEEDED"


def test_pruned_rollback_http_rejected_without_job_or_trigger(
    worker: ComponentSyncEngine, center_settings: Settings, center_client: TestClient
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    (worker.history_dir / f"components-{target}.json.sig").unlink()
    worker.private_key_path.unlink()
    last = worker.db.latest_component_sync_job()
    csrf = login_and_get_csrf(center_client)
    for route in ("status", "history"):
        response = center_client.get(f"/codex-deploy/api/components/{route}")
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["history"]] == [current]
    response = center_client.post(
        "/codex-deploy/api/components/rollback", json={"release_id": target}, headers={"X-CSRF-Token": csrf}
    )
    assert response.status_code == 400
    assert worker.db.latest_component_sync_job() == last
    assert not center_settings.trigger_path.exists()


def test_history_limit_applies_to_files_that_still_exist(worker: ComponentSyncEngine, center_settings: Settings) -> None:
    current = _publish(worker, "0.173.0")
    with worker.db.component_transaction() as conn:
        for n in range(70):
            worker.db.upsert_component_release(
                release_id=f"pruned-{n}", codex_version="0.174.0", codex_cli_version="0.174.0",
                claude_version="2.1.332", manifest_json="{}", manifest_sha256="a" * 64, signature_b64="unused",
                archive_path=f"history/components-pruned-{n}.json", status="ARCHIVED", source="test", connection=conn,
            )
    web = ComponentSyncFacade(worker.db, center_settings)
    assert [row["id"] for row in web.list_history(limit=1)] == [current]


@pytest.mark.parametrize("action", ["publish", "restore"])
def test_standalone_file_helpers_revert_partial_write(
    worker: ComponentSyncEngine, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    target = _publish(worker, "0.173.0")
    current = _publish(worker, "0.174.0")
    before = _pair(worker)
    history = set(worker.history_dir.iterdir())
    write = cs.atomic_write_bytes

    def failure(path: Path, data: bytes, mode: int) -> None:
        if path.name == "components.json.sig":
            raise OSError("synthetic signature failure")
        write(path, data, mode)

    monkeypatch.setattr(cs, "atomic_write_bytes", failure)
    with pytest.raises(OSError, match="synthetic signature failure"):
        if action == "publish":
            cs.sign_and_publish_manifest(
                release_id="standalone", candidate=make_component_candidate("0.175.0"),
                release_dir=worker.release_dir, history_dir=worker.history_dir,
                private_key_path=worker.private_key_path, public_key_path=worker.public_key_path,
            )
        else:
            record = worker.db.get_component_release(target)
            assert record
            cs.verify_and_restore_archive(
                release_id=target, archive_path=record["archive_path"], expected_sha256=record["manifest_sha256"],
                release_dir=worker.release_dir, public_key_path=worker.public_key_path,
            )
    _assert_active(worker, current, before)
    assert set(worker.history_dir.iterdir()) == history
