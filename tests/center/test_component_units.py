"""Exercise component timer upgrades and rollback without running systemd or a signer."""

from __future__ import annotations

from pathlib import Path

import center_host as host
import center_source as source
import pytest
from release_i18n import ToolError

from .conftest import ROOT
from .test_center_snapshots import make_center
from .test_release_upgrade import _source
from .test_release_upgrade import managed as managed

SCHEDULED = "codex-deploy-component-scheduled.service"
WATCH, TIMER = source.TRIGGERS
PREFIX = "deployment-center/systemd/"


def test_timer_target_is_staged_and_covered_by_the_source_digest(tmp_path: Path) -> None:
    listed = (ROOT / "release-tools/center-files.txt").read_text("ascii").splitlines()
    assert PREFIX + SCHEDULED in listed
    _, files = source.source_files(ROOT)
    assert SCHEDULED in source.UNITS and PREFIX + SCHEDULED in files
    assert files[PREFIX + SCHEDULED] == (ROOT / PREFIX / SCHEDULED).read_bytes().replace(b"\r\n", b"\n")
    assert source.source_digest(files) != source.source_digest({**files, PREFIX + SCHEDULED: b"modified"})
    assert source.source_files(ROOT, historical=True)[1] == files

    # Auto-discovery still catches the fixed timer companion if an older manifest omits it.
    synthetic = tmp_path / "split-without-list"
    staged = _source(synthetic, b"4.0.0", b"compat")
    (synthetic / PREFIX / TIMER).write_bytes(f"[Timer]\nUnit={SCHEDULED}\n".encode())
    trimmed = [name for name in sorted(staged) if name != PREFIX + SCHEDULED]
    (synthetic / "release-tools/center-files.txt").write_bytes(("\n".join(trimmed) + "\n").encode())
    _, discovered = source.source_files(synthetic)
    assert PREFIX + SCHEDULED in discovered and discovered[PREFIX + SCHEDULED] == staged[PREFIX + SCHEDULED]


@pytest.mark.parametrize("busy", [SCHEDULED, source.WORKER, source.BOOTSTRAP])
def test_all_signers_block_switch_before_web_stop_and_restore_active_triggers(tmp_path, monkeypatch, busy) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(host, "execute", calls.append)
    monkeypatch.setattr(host, "_active", lambda name: name in {TIMER, WATCH, busy})
    monkeypatch.setattr(host, "_switch", lambda *a: pytest.fail("must refuse a busy signer"))
    with pytest.raises(ToolError) as error:
        host.activate(layout, code, code, "en")
    assert error.value.key == "host.busy"
    assert calls == [["systemctl", verb, WATCH, TIMER] for verb in ("stop", "start")]


def test_partial_trigger_stop_restarts_only_previously_active_triggers(tmp_path, monkeypatch) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    calls = []

    def execute(args):
        calls.append(args)
        if args[1] == "stop":
            raise ToolError("host.busy")

    monkeypatch.setattr(host, "_active", lambda name: name in source.TRIGGERS)
    monkeypatch.setattr(host, "execute", execute)
    with pytest.raises(ToolError, match="worker"):
        host.activate(layout, code, code, "en")
    assert calls == [["systemctl", verb, WATCH, TIMER] for verb in ("stop", "start")]


def _legacy(code: Path, *, shared_worker: bool = False) -> None:
    """Model a sealed, pre-split version without the scheduled signer or isolated probe units."""
    files = _source(code, b"4.0.0", b"old")
    for unit in (SCHEDULED, *source.PROBES):
        files.pop(PREFIX + unit, None)
        (code / PREFIX / unit).unlink(missing_ok=True)
    files[PREFIX + TIMER] = f"[Timer]\nUnit={source.WORKER}\n".encode()
    if shared_worker:
        files[PREFIX + source.WORKER] = (
            b"[Unit]\nDescription=legacy\n[Service]\nUser=codex-deploy-sync\n"
            b"ExecStart=/opt/codex-deploy/current/.venv/bin/python -I -B "
            b"/opt/codex-deploy/current/release-tools/component_sync_cli.py sync\n"
        )
        files["release-tools/component_sync_cli.py"] = b"# legacy sync supports --no-empty-check\n"
    files["release-tools/center-files.txt"] = ("\n".join(sorted(files)) + "\n").encode()
    for name in files:
        (code / name).write_bytes(files[name])
    (code / "source.sha256").write_text(source.source_digest(files), encoding="ascii")


def test_preflight_distinguishes_legacy_absence_from_unmanaged_or_missing_service(managed, monkeypatch) -> None:
    layout, code, _, _ = managed
    monkeypatch.setattr(host, "_active", lambda name: False)
    installed = layout.units / SCHEDULED
    installed.unlink(missing_ok=True)
    with pytest.raises(ToolError):
        host.preflight(layout, None)
    legacy = code.with_name("4.0.0-old")
    _legacy(legacy)
    monkeypatch.setattr(host.Layout, "current", lambda self: legacy)
    for name in source.PROBES:
        (layout.units / name).unlink()
    (layout.units / TIMER).write_bytes((legacy / PREFIX / TIMER).read_bytes())
    assert host.preflight(layout, None) == legacy
    installed.write_bytes(b"stray unit")
    with pytest.raises(ToolError):
        host.preflight(layout, None)
    installed.unlink()
    (layout.units / (SCHEDULED + ".d")).mkdir()
    with pytest.raises(ToolError):
        host.preflight(layout, None)


@pytest.mark.parametrize("active", [(), (WATCH,), (TIMER,), (WATCH, TIMER)])
@pytest.mark.parametrize("failure", [False, True])
def test_split_upgrade_and_recovery_preserve_exact_trigger_set(tmp_path, monkeypatch, active, failure) -> None:
    layout, old = make_center(tmp_path, monkeypatch)
    _legacy(old)
    new = old.with_name("4.0.0-next")
    files = _source(new, b"4.0.0", b"split")
    (new / "source.sha256").write_text(source.source_digest(files), encoding="ascii")
    layout.units.mkdir()
    monkeypatch.setattr(Path, "symlink_to", lambda self, *a, **kw: self.write_bytes(b"pointer"))
    monkeypatch.setattr(host, "_active", lambda name: name in active)
    calls = []
    monkeypatch.setattr(host, "execute", calls.append)

    def health():
        if failure and (layout.units / SCHEDULED).exists():
            raise ToolError("host.health")
        return {}

    monkeypatch.setattr(host, "health", health)
    if failure:
        with pytest.raises(ToolError) as error:
            host.activate(layout, old, new, "en")
        assert error.value.key == "host.recovered"
    else:
        host.activate(layout, old, new, "en")
        assert (layout.units / SCHEDULED).read_bytes() == files[PREFIX + SCHEDULED]
        (backup,) = (layout.root / "backups").iterdir()
        host.activate(layout, new, old, "en", backup)
    assert not any((layout.units / unit).exists() for unit in (SCHEDULED, *source.PROBES))
    assert (layout.units / TIMER).read_bytes() == (old / PREFIX / TIMER).read_bytes()
    assert all(call[1] not in {"enable", "disable"} for call in calls)
    changes = [call for call in calls if any(name in call for name in source.TRIGGERS)]
    expected = [["systemctl", verb, *active] for verb in ("stop", "start")] if active else []
    assert changes == expected * (1 if failure else 2)
    assert calls.count(["systemctl", "daemon-reload"]) == 2


def test_legacy_shared_worker_is_split_on_restore_and_verified_as_a_complete_set(managed, monkeypatch) -> None:
    layout, code, _, _ = managed
    legacy = code.with_name("4.0.0-previous")
    _legacy(legacy, shared_worker=True)
    original = source.source_files(legacy, historical=True)
    monkeypatch.setattr(host.Layout, "current", lambda self: legacy)
    monkeypatch.setattr(host, "_active", lambda name: False)
    monkeypatch.setattr(host, "execute", lambda args: None)
    monkeypatch.setattr(host, "health", lambda: {})
    monkeypatch.setattr(Path, "symlink_to", lambda self, *a, **kw: self.write_bytes(b"pointer"))
    for unit in source.UNITS:
        prior = legacy / PREFIX / unit
        if prior.exists():
            (layout.units / unit).write_bytes(prior.read_bytes())
        else:
            (layout.units / unit).unlink(missing_ok=True)
    assert host.preflight(layout, None) == legacy
    host._switch(layout, legacy)
    worker = layout.units / source.WORKER
    assert b"component_sync_cli.py sync --no-empty-check\n" in worker.read_bytes()
    assert f"Unit={SCHEDULED}\n" in (layout.units / TIMER).read_text("utf8")
    scheduled = (layout.units / SCHEDULED).read_text("utf8")
    assert "component_sync_cli.py sync\n" in scheduled and "User=codex-deploy-sync" in scheduled
    assert "RefuseManualStart=yes" in scheduled
    assert all(f"--quiet {state} {TIMER}" in scheduled for state in ("is-active", "is-enabled"))
    assert source.source_files(legacy, historical=True) == original
    assert host.preflight(layout, None) == legacy
    worker.write_bytes((legacy / PREFIX / source.WORKER).read_bytes())
    with pytest.raises(ToolError):
        host.preflight(layout, None)


def test_extra_unit_outside_legacy_digest_cannot_be_installed(tmp_path, monkeypatch) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    _legacy(code)
    (code / PREFIX / SCHEDULED).write_bytes(b"unlisted")
    layout.units.mkdir()
    monkeypatch.setattr(Path, "symlink_to", lambda self, *a, **kw: self.write_bytes(b"pointer"))
    monkeypatch.setattr(host, "execute", lambda args: None)
    monkeypatch.setattr(host, "health", lambda: {})
    with pytest.raises(ToolError):
        host._switch(layout, code)
    assert not list(layout.units.iterdir())


@pytest.mark.parametrize("restart_fails", [False, True])
def test_failed_web_stop_must_recover_web_before_resuming_timer(tmp_path, monkeypatch, restart_fails) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    calls = []

    def execute(args):
        calls.append(args)
        if args[-1] == source.WEB and (args[1] == "stop" or restart_fails):
            raise ToolError("host.health")

    monkeypatch.setattr(host, "execute", execute)
    monkeypatch.setattr(host, "_active", lambda name: name in {TIMER, source.WEB})
    with pytest.raises(ToolError):
        host.activate(layout, code, code, "en")
    expected = [
        ["systemctl", "stop", TIMER],
        ["systemctl", "stop", source.WEB],
        ["systemctl", "start", source.WEB],
    ]
    if not restart_fails:
        expected.append(["systemctl", "start", TIMER])
    assert calls == expected
    assert not list((layout.root / "backups").iterdir())


def test_first_install_only_enables_web(tmp_path, monkeypatch) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    layout.units.mkdir()
    commands = []
    monkeypatch.setattr(host, "execute", commands.append)
    monkeypatch.setattr(host, "health", lambda: {})
    monkeypatch.setattr(Path, "symlink_to", lambda self, *a, **kw: self.write_bytes(b"pointer"))
    host.activate(layout, None, code, "en")
    assert commands == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "start", source.WEB],
        ["systemctl", "enable", source.WEB],
    ]
    assert {path.name for path in layout.units.iterdir()} == set(source.UNITS)


@pytest.mark.parametrize("unit", [WATCH, TIMER, SCHEDULED, source.WORKER, source.BOOTSTRAP])
def test_unavailable_systemd_status_prevents_maintenance(tmp_path, monkeypatch, unit) -> None:
    current_status = host._active
    layout, code = make_center(tmp_path, monkeypatch)
    commands = []

    def status(args, **kw):
        assert args[:2] == ["systemctl", "is-active"]
        if args[-1] == unit:
            return host.subprocess.CompletedProcess(args, 1, stdout="", stderr="synthetic bus failure")
        if args[-1] in source.TRIGGERS:
            return host.subprocess.CompletedProcess(args, 0, stdout="active\n")
        return host.subprocess.CompletedProcess(args, 3, stdout="inactive\n")

    monkeypatch.setattr(host, "_active", current_status)
    monkeypatch.setattr(host.subprocess, "run", status)
    monkeypatch.setattr(host, "execute", commands.append)
    monkeypatch.setattr(host, "_switch", lambda *a: pytest.fail("must not switch with unknown service state"))
    with pytest.raises(ToolError) as error:
        host.activate(layout, code, code, "en")
    assert error.value.key == "host.command"
    expected = [] if unit in source.TRIGGERS else [["systemctl", verb, WATCH, TIMER] for verb in ("stop", "start")]
    assert commands == expected


def test_rollback_rejects_an_unsealed_unit_before_stopping_triggers(tmp_path, monkeypatch) -> None:
    layout, code = make_center(tmp_path, monkeypatch)
    _legacy(code)
    backup = host.snapshot(layout, code)
    (code / PREFIX / SCHEDULED).write_bytes(b"not in the source digest")
    with pytest.raises(ToolError) as error:
        host.snapshot_target(layout, backup.name)
    assert error.value.key == "host.conflict"
