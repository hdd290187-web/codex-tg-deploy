"""Exercise the installed dispatch boundary with disposable SQLite and a rejecting offline probe."""

from __future__ import annotations

import errno
import json
import shlex
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import center_source
import component_sync_cli as cli
import pytest

from codex_deploy.db import Database
from codex_deploy.services import component_sync
from codex_deploy.services.component_sync import (
    ComponentSyncEngine,
    ComponentSyncFacade,
    VerificationReport,
    _exclusive_file_lock,
    service,
    signing,
)

from .conftest import ROOT, OsProxy, StaticSandboxVerifier, StaticUpstreamFetcher, make_component_candidate


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ComponentSyncEngine, StaticUpstreamFetcher]:
    fetcher = StaticUpstreamFetcher(make_component_candidate())
    engine = ComponentSyncEngine(
        Database(tmp_path / "data/deploy.db"),
        tmp_path / "releases",
        tmp_path / "unused-private",
        tmp_path / "unused-public",
        upstream_fetcher=fetcher,
        sandbox_verifier=StaticSandboxVerifier(VerificationReport(passed=False, checks=(), summary="offline")),
    )
    monkeypatch.setattr(cli, "_build_engine", lambda args: engine)
    monkeypatch.setattr(service, "sign_and_archive_manifest", lambda **kw: pytest.fail("Unexpected publication"))
    return engine, fetcher


def _queue_command() -> list[str]:
    unit = (ROOT / "deployment-center/systemd" / center_source.WORKER).read_text("utf8")
    (line,) = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    return shlex.split(line.split("component_sync_cli.py ", 1)[1])


@pytest.mark.parametrize("command", [["sync"], ["sync", "--no-empty-check"], _queue_command()])
def test_idle_cli_and_path_recover_without_upstream(worker, command, capsys) -> None:
    engine, fetcher = worker
    engine.db.create_component_sync_job("rollback", requested_by="web", status="RUNNING", job_id="interrupted")
    for _ in range(2):
        assert cli.main(["--json", *command]) == 0
        assert json.loads(capsys.readouterr().out) == []
    jobs = engine.db.list_component_sync_jobs()
    assert [(job["id"], job["status"]) for job in jobs] == [("interrupted", "FAILED")]
    assert fetcher.calls == []


def test_trigger_survives_aborted_enqueue_without_becoming_a_check(worker, monkeypatch, capsys) -> None:
    engine, fetcher = worker
    trigger = engine.db.path.with_name("component-sync.trigger")
    facade = ComponentSyncFacade(engine.db, SimpleNamespace(trigger_path=trigger))
    original = engine.db.component_transaction

    @contextmanager
    def aborted(connection: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
        with original(connection) as conn:
            yield conn
            if connection is None:
                raise sqlite3.OperationalError("simulated commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(engine.db, "component_transaction", aborted)
        with pytest.raises(sqlite3.OperationalError, match="commit failure"):
            facade._enqueue("rollback", "web", "previous")
    assert json.loads(trigger.read_bytes())["action"] == "rollback"
    assert engine.db.list_component_sync_jobs() == []
    assert cli.main(["--json", *_queue_command()]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert fetcher.calls == [] and engine.db.list_component_sync_jobs() == []


@pytest.mark.parametrize("command", ["sync", "scheduled"])
@pytest.mark.parametrize("action", ["rollback", "check"])
def test_only_requested_job_runs_and_a_late_path_wakeup_is_idle(worker, command, action, capsys) -> None:
    engine, fetcher = worker
    job = engine.db.create_component_sync_job(
        action, requested_by="web", target_release_id="missing" if action == "rollback" else None
    )
    assert cli.main([command, "--json"]) == (1 if action == "rollback" else 0)
    (result,) = json.loads(capsys.readouterr().out)
    assert result["job_id"] == job["id"] and result["action"] == action
    assert result["status"] == ("FAILED" if action == "rollback" else "BLOCKED")
    assert cli.main(["--json", *_queue_command()]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert fetcher.calls == ([] if action == "rollback" else [(None, None)])
    (stored,) = engine.db.list_component_sync_jobs()
    assert stored["id"] == job["id"] and stored["requested_by"] == "web"


def test_scheduled_idle_check_is_explicit_and_attributed(worker, capsys) -> None:
    engine, fetcher = worker
    assert cli.main(["--json", "scheduled"]) == 0
    (outcome,) = json.loads(capsys.readouterr().out)
    assert outcome["status"] == "BLOCKED" and outcome["action"] == "check"
    assert fetcher.calls == [(None, None)]
    (job,) = engine.db.list_component_sync_jobs()
    assert job["requested_by"] == "timer" and job["id"] == outcome["job_id"]


def test_timer_skips_a_busy_publisher_without_failing_its_job(worker, capsys) -> None:
    engine, fetcher = worker
    with _exclusive_file_lock(engine.lock_path):
        job = engine.db.create_component_sync_job("rollback", requested_by="cli", status="RUNNING")
        assert cli.main(["scheduled", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == []
        assert engine.db.get_component_sync_job(job["id"])["status"] == "RUNNING"
    assert fetcher.calls == [] and len(engine.db.list_component_sync_jobs()) == 1


@pytest.mark.parametrize("command", [["sync"], ["check"], ["bootstrap"], ["rollback", "--release-id", "missing"]])
def test_all_publishers_hold_the_same_lock_during_the_job(worker, monkeypatch, command) -> None:
    engine, fetcher = worker
    if command[0] == "sync":
        engine.db.create_component_sync_job("check", requested_by="web")
    name = "run_rollback_job" if command[0] == "rollback" else "run_check_job"
    run = getattr(engine, name)
    observed = []

    def inspect(*args, **kwargs):
        with _exclusive_file_lock(engine.lock_path, blocking=False) as acquired:
            observed.append(acquired)
        return run(*args, **kwargs)

    monkeypatch.setattr(engine, name, inspect)
    assert cli.main([*command, "--json"]) == (0 if command[0] == "sync" else 1)
    assert observed == [False]
    assert len(fetcher.calls) == (0 if command[0] == "rollback" else 1)


def test_path_waiting_for_a_timer_claim_never_replays_it(worker, monkeypatch) -> None:
    engine, fetcher = worker
    job = engine.db.create_component_sync_job("check", requested_by="web")
    entered, waiting, finish = Event(), Event(), Event()
    run = engine.run_check_job

    def pause(*args, **kwargs):
        entered.set()
        assert finish.wait(5)
        return run(*args, **kwargs)

    @contextmanager
    def observe(path, *, blocking=True):
        if blocking:
            waiting.set()
        with _exclusive_file_lock(path, blocking=blocking) as acquired:
            yield acquired

    monkeypatch.setattr(engine, "run_check_job", pause)
    monkeypatch.setattr(component_sync, "_exclusive_file_lock", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        timer = pool.submit(engine.process_pending_jobs, check_if_empty=True)
        try:
            assert entered.wait(5)
            path = pool.submit(engine.process_pending_jobs)
            assert waiting.wait(5) and not path.done()
            assert engine.db.get_component_sync_job(job["id"])["status"] == "RUNNING"
        finally:
            finish.set()
        assert path.result(timeout=5) == []
        (result,) = timer.result(timeout=5)
    assert result.job_id == job["id"] and result.status == "BLOCKED"
    assert fetcher.calls == [(None, None)] and len(engine.db.list_component_sync_jobs()) == 1


@pytest.mark.parametrize("error", [None, errno.EAGAIN, errno.EIO])
def test_posix_timer_lock_only_skips_contention(tmp_path, monkeypatch, error) -> None:
    calls = []

    def flock(fd, op):
        calls.append(op)
        if error is not None:
            raise OSError(error, "synthetic flock result")

    module = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock)
    monkeypatch.setattr(signing, "os", OsProxy(name="posix"))
    monkeypatch.setattr(signing, "importlib", SimpleNamespace(import_module=lambda name: module))
    if error == errno.EIO:
        with (
            pytest.raises(OSError, match="synthetic flock result"),
            _exclusive_file_lock(tmp_path / "lock", blocking=False),
        ):
            pytest.fail("I/O error must not be interpreted as contention")
    else:
        with _exclusive_file_lock(tmp_path / "lock", blocking=False) as acquired:
            assert acquired is (error is None)
    assert calls == ([6, 8] if error is None else [6])
