"""Exercise the public offline benchmark in clean processes, without timing thresholds."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark.py"


def test_benchmark_measures_real_services_and_restart(tmp_path: Path) -> None:
    # Host-like settings must not be consulted, echoed, created or used for the child processes.
    tmp_path = tmp_path / "clean"
    tmp_path.mkdir()
    marker = "synthetic-benchmark-marker"
    trap = tmp_path / marker
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        TMPDIR=str(tmp_path),
        TEMP=str(tmp_path),
        TMP=str(tmp_path),
        CODEX_TG_DATABASE=str(trap),
        CODEX_DEPLOY_DATABASE=str(trap),
        CODEX_TG_WORKSPACE_ROOT=str(trap),
        CODEX_HOME=str(trap),
        TELEGRAM_BOT_TOKEN=marker,
        CODEX_TG_API_KEY=marker,
        HTTPS_PROXY="invalid://" + marker,
    )
    run = subprocess.run(
        [sys.executable, "-IB", str(SCRIPT), "--runs", "1", "--idle-seconds", "0.1", "--topics", "2"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        timeout=90,
        text=True,
    )
    assert run.returncode == 0, run.stderr
    assert marker not in run.stdout + run.stderr
    assert not list(tmp_path.iterdir())
    report = json.loads(run.stdout)
    assert report["environment"]["python"] == sys.version.split()[0]
    assert report["environment"]["logical_cpus"] >= 1
    assert report["environment"]["ram_mib"] > 0
    assert report["parameters"] == {"runs": 1, "idle_seconds": 0.1, "topics": 2}
    (sample,) = report["samples"]
    assert report["summary"]["gateway.single.elapsed_ms"]["median"] == sample["gateway"]["single"]["elapsed_ms"]
    for name in ("deployment_center", "gateway"):
        service = sample[name]
        assert service["startup_ms"] > 0
        idle = service["idle"]
        assert idle["elapsed_ms"] > 0
        assert idle["rss_start_mib"] > 0 and idle["rss_end_mib"] > 0
        assert idle["cpu_ms"] >= 0
        assert idle["cpu_pct_one_core"] == pytest.approx(100 * idle["cpu_ms"] / idle["elapsed_ms"], abs=0.002)
    for name, count in (("single", 1), ("topics", 2)):
        batch = sample["gateway"][name]
        assert batch["done"] == batch["engine_calls"] == batch["peak_in_flight"] == count
        assert batch["elapsed_ms"] >= batch["all_started_ms"] > 0
        assert batch["cpu_ms"] >= 0 and batch["rss_at_barrier_mib"] > 0
    recovery = sample["recovery"]
    assert recovery["duplicate_updates"] == 5
    assert recovery["duplicates_inserted"] == recovery["claimed_replays"] == 0
    assert recovery["claimed_status"] == "INTERRUPTED"
    assert recovery["queued_status"] == "DONE"
    assert recovery["queued_calls"] == 1 and recovery["remaining"] == 0


@pytest.mark.parametrize(("option", "value"), [("--runs", "0"), ("--topics", "1"), ("--idle-seconds", "nan")])
def test_invalid_sample_shape_fails_before_startup(tmp_path: Path, option: str, value: str) -> None:
    run = subprocess.run(
        [sys.executable, "-IB", str(SCRIPT), option, value],
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
        env={key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ},
    )
    assert run.returncode == 2 and option.encode() in run.stderr
    assert not run.stdout


def test_worker_blocks_other_services_and_child_programs() -> None:
    # Feed audit events directly. No process, DNS query or actual connection is attempted.
    policy = runpy.run_path(str(SCRIPT))["OfflineGuard"]()
    policy("socket.bind", (None, ("127.0.0.1", 0)))
    policy.port = 45123
    policy("socket.connect", (None, ("127.0.0.1", 45123)))
    for event, args in [
        ("socket.connect", (None, ("127.0.0.1", 45124))),
        ("socket.connect", (None, ("192.0.2.1", 45123))),
        ("socket.getaddrinfo", ("example.invalid", 443)),
        ("socket.bind", (None, ("0.0.0.0", 0))),
        ("subprocess.Popen", ()),
        ("os.system", ()),
    ]:
        with pytest.raises(PermissionError):
            policy(event, args)
    assert policy.blocked


def test_summary_uses_all_rounds_and_keeps_units() -> None:
    summarize = runpy.run_path(str(SCRIPT))["summarize"]
    samples = [{"gateway": {"startup_ms": ms, "idle": {"rss_end_mib": 50}}} for ms in (200, 50, 700, 20)]
    summary = summarize(samples)
    assert summary["gateway.startup_ms"] == {"min": 20, "median": 125, "max": 700}
    assert summary["gateway.idle.rss_end_mib"] == {"min": 50, "median": 50, "max": 50}


def test_failed_recovery_must_not_publish_a_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A suppressed network error or an unexpected replay must invalidate every sample in this run.
    main = runpy.run_path(str(SCRIPT))["main"]
    roots = []

    def fail_recovery(root: Path, role: str, seconds: float, topics: int) -> dict[str, object]:
        roots.append(root)
        assert root.is_dir() and root.is_relative_to(tmp_path)
        if role == "recovery":
            raise RuntimeError("unexpected replay")
        return {}

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setitem(main.__globals__, "run_worker", fail_recovery)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--runs", "1"])
    with pytest.raises(RuntimeError, match="unexpected replay"):
        main()
    assert roots[0] != roots[1] == roots[2]
    assert all(not root.exists() for root in roots)
    assert capsys.readouterr().out == ""


def test_redirected_help_is_utf8(tmp_path: Path) -> None:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    help_text = subprocess.check_output(
        [sys.executable, "-IB", str(SCRIPT), "--help"],
        env=env,
        cwd=tmp_path,
        timeout=10,
    ).decode("utf-8")
    assert "--idle-seconds" in help_text and "离线" in help_text
