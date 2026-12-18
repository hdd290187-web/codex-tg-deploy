"""Signed updater regressions using throwaway releases, an in-memory service and no host commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_updater import (
    _build_paths,
    _fake_metadata,
    _fake_venv_builder,
    _gen_keypair,
    _make_components_fixture,
    _make_gateway_release,
)

from codex_tg.updater import UpdaterPaths, UpdaterService, _workflow_helpers, deployment, host, recovery, workflows
from codex_tg.updater.io_ops import switch_symlink
from codex_tg.updater.runtime import install_cli_wrapper


def versions(sdk: str, cli: str | None = None) -> dict[str, Any]:
    runtime = cli or sdk
    return {"sdk": sdk, "runtime_package": runtime, "runtime_version": f"codex-cli {runtime}", "paired": sdk == runtime}


class Installation:
    def __init__(self, directory: Path, gateway: str = "4.0.0", *, legacy: bool = False) -> None:
        private, public = _gen_keypair(directory)
        self.paths = _build_paths(directory, public)
        self.release = self.paths.current.resolve()
        self.old_claude = self.paths.claude_dir / "versions" / "2.1.331"
        self.old_claude.parent.mkdir(parents=True)
        self.old_claude.write_bytes(b"old")
        switch_symlink(self.paths.claude_dir / "current", self.old_claude)
        archive, manifest, signature = _make_gateway_release(directory, gateway, private)
        self.files = {archive.name: archive, "latest.json": manifest, "latest.json.sig": signature}
        if not legacy:
            parts, sig, _ = _make_components_fixture(
                directory, private, codex_version="0.175.0", claude_version="2.1.335"
            )
            self.files.update({"components.json": parts, "components.json.sig": sig})
        self.installed = versions("0.173.0")
        self.candidate: dict[str, Any] | None = None
        self.claude = "2.1.331 (Claude Code)"
        self.active = False
        self.events: list[str] = []
        self.downloads: list[str] = []
        self.notifications: list[str] = []

    def download(self, url: str, target: Path, limit: int) -> int:
        name = url.rsplit("/", 1)[-1]
        self.downloads.append(name)
        if name not in self.files:
            raise FileNotFoundError(name)
        payload = self.files[name].read_bytes()
        assert len(payload) <= limit
        return target.write_bytes(payload)

    def systemctl(self, args: Sequence[str]) -> int:
        action = args[0]
        self.events.append(action)
        if action == "is-active":
            return 0 if self.active else 3
        if action in ("stop", "restart", "start"):
            self.active = action != "stop"
        return 0

    def build(self, release: Path, target: Path, env: Mapping[str, str], **kwargs: Any) -> dict[str, Any] | None:
        self.events.append("build")
        result = _fake_venv_builder(release, target, env, **kwargs)
        return self.candidate if self.candidate is not None else result

    def prepare_claude(self, manifest: Any, root: Path, **kwargs: Any) -> Path:
        self.events.append("prepare")
        binary = root / "versions" / manifest.version
        binary.write_bytes(b"new")
        return binary

    def probe(self, python: Path, release: Path) -> dict[str, Any]:
        assert python.is_file() and python.is_relative_to(self.paths.root)
        if release == self.release:
            return self.installed
        return versions("0.175.0" if "components.json" in self.files else "0.173.0")

    def service(self, *, language: str = "en", claude: bool = True, **overrides: Any) -> UpdaterService:
        options: dict[str, Any] = {
            "systemctl": self.systemctl,
            "downloader": self.download,
            "notifier": lambda msg: self.notifications.append(msg) or True,
            "backup_runner": lambda _release, reason: self.events.append(reason),
            "health_checker": lambda version: self.events.append(f"health:{version}") or {},
            "selftest_runner": lambda *_a, **_kw: self.events.append("selftest"),
            "venv_builder": self.build,
            "cli_wrapper_verifier": lambda *_: self.events.append("wrapper"),
            "claude_preparer": self.prepare_claude,
            "claude_version_prober": lambda path: self.claude if path == self.old_claude else "2.1.335 (Claude Code)",
            "codex_components_prober": self.probe,
        }
        return UpdaterService(
            self.paths,
            "https://release.invalid",
            env={"CODEX_TG_LANGUAGE": language, "CODEX_TG_ENABLE_CLAUDE": str(int(claude))},
            **(options | overrides),
        )

    def unchanged(self) -> None:
        assert self.paths.current.resolve() == self.release
        assert (self.release / ".venv/marker").read_bytes() == b"old-venv"
        assert (self.paths.claude_dir / "current").samefile(self.old_claude)
        assert self.paths.cli_wrapper.read_text("utf-8").startswith("#!/bin/sh\n# old wrapper")
        assert not (self.paths.root / "pending.json").exists()

    def stayed_stopped(self) -> None:
        assert not self.active
        assert not set(self.events).intersection({"start", "restart", "enable"})
        assert not any(event.startswith("health:") for event in self.events)


def failed_probe(*_args: object) -> Any:
    raise RuntimeError("untrusted probe output")


@pytest.mark.parametrize("mode", ["normal", "gateway", "force", "all"])
@pytest.mark.parametrize(("sdk", "cli"), [("0.180.0", "0.180.0"), ("0.173.0", "0.180.0")])
def test_gateway_rebuild_never_installs_older_sdk_or_cli(tmp_path: Path, mode: str, sdk: str, cli: str) -> None:
    rig = Installation(tmp_path, "3.0.0" if mode == "force" else "4.0.0")
    rig.installed = versions(sdk, cli)
    with pytest.raises(RuntimeError, match="DOWNGRADE_REFUSED"):
        rig.service().run(mode)
    assert not rig.events
    assert not any(name.endswith(".tar.gz") for name in rig.downloads)
    rig.unchanged()


@pytest.mark.parametrize("mode", ["normal", "force", "all"])
def test_older_gateway_refused_even_when_components_are_newer(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path, "2.9.9")
    with pytest.raises(RuntimeError, match="GATEWAY_DOWNGRADE_REFUSED"):
        rig.service().run(mode)
    assert not rig.events
    rig.unchanged()


def test_legacy_signed_lock_checked_without_component_manifest(tmp_path: Path) -> None:
    rig = Installation(tmp_path, "3.1.0", legacy=True)
    rig.installed = versions("0.174.0")
    with pytest.raises(RuntimeError, match="DOWNGRADE_REFUSED"):
        rig.service().update_gateway()
    assert not rig.events
    rig.unchanged()


@pytest.mark.parametrize("actual", ["0.173.0", "0.172.0", None])
def test_legacy_builder_without_metadata_must_probe_candidate(tmp_path: Path, actual: str | None) -> None:
    rig = Installation(tmp_path, "3.1.0", legacy=True)
    probes: list[Path] = []

    def build(*args: Any, **kwargs: Any) -> None:
        rig.build(*args, **kwargs)  # The lock-only builder returns no component output.

    def probe(python: Path, release: Path) -> dict[str, Any]:
        assert python == release / ".venv/bin/python" and python.is_file()
        probes.append(release)
        if release == rig.release:
            return rig.installed
        return versions(actual) if actual else {}

    service = rig.service(venv_builder=build, codex_components_prober=probe)
    if actual == "0.173.0":
        assert service.update_gateway().version == "3.1.0"
        assert "selftest" in rig.events
    else:
        with pytest.raises(RuntimeError, match="VERSION_UNKNOWN|VERSION_MISMATCH"):
            service.update_gateway()
        assert "is-active" not in rig.events
        rig.unchanged()
    assert len(probes) == 2 and probes[0] == rig.release and probes[1] != rig.release
    rig.stayed_stopped()


@pytest.mark.parametrize("broken", ["", "openai-codex-cli-bin==0.173.0\n", "openai-codex==0.173.0\n" * 2])
def test_incomplete_or_ambiguous_legacy_lock_is_not_a_version(tmp_path: Path, broken: str) -> None:
    (tmp_path / "requirements.lock").write_text(broken, encoding="utf-8")
    with pytest.raises(RuntimeError, match="VERSION_UNKNOWN"):
        _workflow_helpers._locked_codex(tmp_path)


@pytest.mark.parametrize("mode", ["normal", "force", "codex", "claude", "all"])
@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_probe_error_fails_closed_before_backup_or_stop(tmp_path: Path, mode: str, language: str) -> None:
    rig = Installation(tmp_path)
    prober = "claude_version_prober" if mode in {"claude", "all"} else "codex_components_prober"
    with pytest.raises(RuntimeError, match="VERSION_UNKNOWN") as exc:
        rig.service(language=language, **{prober: failed_probe}).run(mode)
    status = json.loads(rig.paths.update_status_path.read_text("utf-8"))
    assert status["state"] == "FAILED" and ("更新失败" if language == "zh-CN" else "Update failed") in status["detail"]
    assert "untrusted probe output" not in str(exc.value) + str(status) + str(rig.notifications)
    assert not rig.events
    rig.unchanged()


@pytest.mark.parametrize("field", ["sdk", "runtime_package", "runtime_version"])
@pytest.mark.parametrize("invalid", [None, "unknown", "0.173.0-beta", "0.173.0 or 0.180.0"])
def test_partial_or_ambiguous_installed_codex_is_not_a_version(tmp_path: Path, field: str, invalid: str | None) -> None:
    rig = Installation(tmp_path)
    if invalid is None:
        del rig.installed[field]
    else:
        rig.installed[field] = invalid
    with pytest.raises(RuntimeError, match="VERSION_UNKNOWN"):
        rig.service().update_codex()
    assert not rig.events
    rig.unchanged()


@pytest.mark.parametrize("mode", ["gateway", "codex"])
def test_installed_venv_missing_cannot_be_repaired_by_guessing(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path)
    (rig.release / ".venv/bin/python").unlink()
    with pytest.raises(RuntimeError, match="VERSION_UNKNOWN"):
        rig.service().run(mode)
    assert not rig.events


@pytest.mark.parametrize("value", ["", "not installed", "2.1.331-beta", "warning 1.0.0 then 2.9.0"])
def test_ambiguous_claude_output_stops_all_before_gateway(tmp_path: Path, value: str) -> None:
    rig = Installation(tmp_path)
    rig.claude = value
    with pytest.raises(RuntimeError, match="CLAUDE_VERSION_UNKNOWN"):
        rig.service().update_all()
    assert not rig.events
    rig.unchanged()


def test_all_preflights_affected_claude_only(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    rig.claude = "2.10.0 (Claude Code)"
    with pytest.raises(RuntimeError, match="CLAUDE_DOWNGRADE_REFUSED"):
        rig.service().update_all(force=True)
    assert not rig.events
    rig.unchanged()
    outcome = rig.service(claude=False, claude_version_prober=failed_probe).update_all()
    assert outcome.state == "SUCCESS" and "prepare" not in rig.events
    assert rig.downloads.count("components.json") == 2  # one signed manifest per invocation
    rig.stayed_stopped()


@pytest.mark.parametrize("component", ["sdk", "cli", "claude"])
@pytest.mark.parametrize("force", [False, True])
def test_single_component_keeps_newer_versions_even_when_forced(tmp_path: Path, component: str, force: bool) -> None:
    rig = Installation(tmp_path)
    rig.installed = versions("0.176.0" if component == "sdk" else "0.173.0", "0.176.0")
    rig.claude = "2.10.0 (Claude Code)"
    service = rig.service(language="zh-CN")
    result = service.update_claude(force) if component == "claude" else service.update_codex(force)
    assert "不自动降级" in result.detail
    assert not rig.events
    rig.unchanged()


@pytest.mark.parametrize("mode", ["normal", "force", "codex", "claude", "all"])
def test_success_preserves_inactive_service_and_still_selftests(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path, "3.0.0" if mode == "force" else "4.0.0")
    outcome = rig.service().run(mode)
    assert outcome.state == "SUCCESS"
    rig.stayed_stopped()
    assert rig.events.count("selftest") == (3 if mode == "all" else 1)
    assert rig.downloads.count("components.json") == 1
    if mode in ("normal", "force", "all"):
        receipt = next((rig.paths.root / "backups").glob("*/snapshot.json"))
        state = json.loads(receipt.read_text("utf-8"))
        assert state["active"] is False and state["enabled"] is True
        assert rig.paths.current.resolve() != rig.release and "daemon-reload" in rig.events
    if mode in ("codex", "all"):
        assert "wrapper" in rig.events
    if mode in ("claude", "all"):
        assert (rig.paths.claude_dir / "current").read_bytes() == b"new"


@pytest.mark.parametrize("mode", ["gateway", "codex", "claude"])
def test_rollback_restores_files_without_starting_inactive_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    rig = Installation(tmp_path)
    service = rig.service()
    if mode == "gateway":
        copy = workflows.atomic_copy

        def fail_unit(source: Path, target: Path, mode: int) -> None:
            if target == rig.paths.update_unit:
                raise OSError("unit copy failed")
            copy(source, target, mode)

        monkeypatch.setattr(workflows, "atomic_copy", fail_unit)
    elif mode == "codex":
        service = rig.service(cli_wrapper_verifier=failed_probe)
    else:
        activate = workflows.activate_claude_binary

        def fail_after_link(candidate: Path, root: Path) -> None:
            activate(candidate, root)
            raise OSError("link check failed")

        monkeypatch.setattr(workflows, "activate_claude_binary", fail_after_link)
    with pytest.raises(RuntimeError) as exc:
        getattr(service, "update_" + mode)()
    assert "health check succeeded" not in str(exc.value)
    assert "selftest" in rig.events
    rig.unchanged()
    rig.stayed_stopped()


@pytest.mark.parametrize("active", [True, False])
def test_failed_gateway_snapshot_preserves_original_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: bool,
) -> None:
    rig = Installation(tmp_path)
    rig.active = active
    monkeypatch.setattr(recovery, "capture", lambda *_a, **_kw: failed_probe())
    with pytest.raises(RuntimeError, match="untrusted probe output"):
        rig.service().update_gateway()
    assert rig.active is active
    assert rig.events.count("restart") == int(active)
    rig.unchanged()


@pytest.mark.parametrize("mode", ["gateway", "codex", "claude"])
def test_active_service_still_restarts_and_checks_after_rollback(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path)
    rig.active = True
    checks: list[str] = []

    def health(version: str) -> dict[str, Any]:
        assert rig.active
        checks.append(version)
        if len(checks) == 1:
            raise RuntimeError("candidate not healthy")
        return {}

    with pytest.raises(RuntimeError, match="rolled back|Rollback and health check succeeded"):
        getattr(rig.service(health_checker=health), "update_" + mode)()
    assert rig.active and rig.events.count("restart") == 2
    assert checks == ["4.0.0" if mode == "gateway" else "3.0.0", "3.0.0"]
    rig.unchanged()


@pytest.mark.parametrize("mode", ["codex", "gateway"])
@pytest.mark.parametrize("bad", [versions("0.170.0"), versions("0.175.0", "0.170.0"), {}])
def test_built_versions_must_match_signed_wheels_before_activation(
    tmp_path: Path, mode: str, bad: dict[str, Any]
) -> None:
    rig = Installation(tmp_path)
    rig.candidate = bad
    with pytest.raises(RuntimeError, match="VERSION_|DOWNGRADE_REFUSED"):
        rig.service().run(mode)
    assert "build" in rig.events and "stop" not in rig.events and "is-active" not in rig.events
    rig.unchanged()


@pytest.mark.parametrize("mode", ["all", "gateway", "codex", "claude"])
def test_unsigned_components_rejected_before_switch(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path)
    rig.files["components.json.sig"].write_bytes(b"!" * 64)
    with pytest.raises(RuntimeError, match="signature"):
        rig.service().run(mode)
    assert not rig.events
    rig.unchanged()


@pytest.mark.parametrize("mode", ["gateway", "force", "all"])
def test_unknown_installed_gateway_refuses_replacement(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path)
    (rig.release / "VERSION").write_text("unknown", encoding="ascii")
    with pytest.raises(RuntimeError, match="GATEWAY_VERSION_UNKNOWN"):
        rig.service().run(mode)
    assert not rig.events
    rig.unchanged()


def test_missing_enabled_claude_stops_before_touching_other_components(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    (rig.paths.claude_dir / "current").unlink()
    with pytest.raises(RuntimeError, match="CLAUDE_VERSION_UNKNOWN"):
        rig.service().update_all()
    assert not rig.events
    # Gateway-only releases do not change the separately installed Claude binary.
    assert rig.service(claude_version_prober=failed_probe).update_gateway().state == "SUCCESS"
    rig.stayed_stopped()


def test_same_gateway_all_still_checks_installed_codex(tmp_path: Path) -> None:
    rig = Installation(tmp_path, "3.0.0")
    rig.installed = versions("0.177.0")
    with pytest.raises(RuntimeError, match="CODEX_SDK_DOWNGRADE_REFUSED"):
        rig.service().update_all()
    assert not rig.events
    rig.unchanged()


def test_unmanaged_global_cli_has_no_effect_on_bundled_versions(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    rig.installed["cli_version"] = "codex-cli 9.0.0"
    outcome = rig.service().update_codex()
    assert outcome.version == "0.175.0" and "wrapper" in rig.events
    rig.stayed_stopped()


def test_claude_candidate_version_must_match_exactly(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    service = rig.service(
        claude_version_prober=lambda path: rig.claude if path == rig.old_claude else "2.1.3350 (Claude Code)"
    )
    with pytest.raises(RuntimeError, match="CLAUDE_CANDIDATE_VERSION_MISMATCH"):
        service.update_claude()
    assert "prepare" in rig.events and "is-active" not in rig.events
    rig.unchanged()


@pytest.mark.parametrize("mode", ["gateway", "codex", "claude"])
def test_unknown_service_state_never_attempts_start_or_switch(tmp_path: Path, mode: str) -> None:
    rig = Installation(tmp_path)
    calls: list[str] = []
    service = rig.service(systemctl=lambda args: calls.append(args[0]) or 4)
    with pytest.raises(RuntimeError, match="GATEWAY_SERVICE_STATE_UNKNOWN"):
        service.run(mode)
    assert calls == ["is-active"]
    rig.unchanged()


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("fail", [True, False])
def test_production_request_units_follow_gateway_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: bool,
    fail: bool,
) -> None:
    rig = Installation(tmp_path)
    rig.active = active
    paths = rig.paths
    stage = paths.releases / "candidate"
    (stage / "systemd").mkdir(parents=True)
    (stage / "bin").mkdir()
    (stage / "bin/codex-tg-updater").write_bytes(b"new updater")
    (stage / "systemd" / host.SERVICE).write_bytes(b"User=codex-tg\n")
    (stage / "systemd" / host.UPDATE).write_bytes(b"update service")
    monkeypatch.setattr(host, "ROOT", paths.root)
    monkeypatch.setattr(deployment, "systemctl", lambda *_a, **_kw: pytest.fail("unexpected host service call"))
    monkeypatch.setattr(recovery, "capture", lambda *_a, **_kw: tmp_path / "snapshot")

    def install(p: UpdaterPaths, release: Path, *, signed: bool) -> None:
        assert signed and p.updater_bin.read_bytes() == b"new updater" and p.current.resolve() == release
        rig.events.append("install-units")

    def sync(p: UpdaterPaths, *, enabled: bool | None) -> None:
        assert p is paths
        rig.events.append(f"socket:{enabled}")
        if enabled and fail:
            raise RuntimeError("could not enable socket")

    def restore(p: UpdaterPaths, snapshot: Path) -> None:
        assert snapshot.name == "snapshot"
        switch_symlink(p.current, rig.release)
        rig.events.append("restore")

    monkeypatch.setattr(deployment, "install_request_units", install)
    monkeypatch.setattr(deployment, "sync_request_socket", sync)
    monkeypatch.setattr(recovery, "restore", restore)
    service = rig.service()
    if fail:
        with pytest.raises(RuntimeError, match="could not enable socket"):
            service._switch_gateway(stage, "4.0.0", "3.0.0")
        expected = ["socket:False", "restore", "daemon-reload", "socket:None"]
        assert paths.current.resolve() == rig.release
    else:
        service._switch_gateway(stage, "4.0.0", "3.0.0")
        receipt = json.loads((paths.root / "installation.json").read_bytes())
        assert receipt["update_request"] is True
        expected = []
    actions = [event for event in rig.events if event not in ("stop", "is-active", "is-enabled")]
    if active:
        expected.extend(["restart", "health:3.0.0" if fail else "health:4.0.0"])
    assert actions == ["install-units", "daemon-reload", "socket:True", *expected]
    assert rig.active is active
    assert not (paths.root / "pending.json").exists()


def test_default_probes_drop_privileges_and_cannot_find_a_global_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Installation(tmp_path)
    service = rig.service(codex_components_prober=None, claude_version_prober=None)
    service.env.update(PATH="unmanaged", PYTHONPATH="unmanaged", HOME="unmanaged", SYNTHETIC_MARKER="unmanaged")
    monkeypatch.setattr(host, "ROOT", rig.paths.root)
    identity = {"user": 1234, "group": 5678, "extra_groups": [], "umask": 0o077}
    monkeypatch.setattr(host, "service_identity", lambda: identity)
    monkeypatch.setattr(_workflow_helpers, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(_workflow_helpers.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(_workflow_helpers.os, "chown", lambda *_: None, raising=False)
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        assert kwargs["check"] and kwargs["timeout"] > 0
        assert all(kwargs[key] == value for key, value in identity.items())
        env = kwargs["env"]
        assert env["PATH"] == "" and "unmanaged" not in env.values()
        assert "PYTHONPATH" not in env and Path(env["HOME"]).is_dir()
        output = rig.claude if command[0] == str(rig.old_claude) else json.dumps(rig.installed)
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    python = rig.release / ".venv/bin/python"
    assert service._codex_components_prober(python, rig.release) == rig.installed
    assert service._claude_version_prober(rig.old_claude) == rig.claude
    assert commands[0][:3] == [str(python), "-I", "-B"]
    assert commands[0][3:] == [str(rig.release / "codex_tg/components.py")]
    assert commands[1] == [str(rig.old_claude), "--version"]


@pytest.mark.parametrize(
    "output,code", [("codex-cli 0.173.0", 0), ("0.173.0", 0), ("", 0), ("codex-cli 0.173.01", 0), ("0.173.0", 1)],
)
def test_managed_wrapper_runs_version_as_service_in_private_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, code: int,
) -> None:
    monkeypatch.setattr(host, "ROOT", tmp_path / "opt")
    _fake_metadata(host.ROOT / "current")
    wrapper = tmp_path / "local-bin" / "codex-tg-codex"
    wrapper.parent.mkdir()
    wrapper.write_text(
        "# codex_tg.components --exec-codex\n"
        "import os, sys\n"
        "assert sys.argv[1:] == ['--version'] and os.path.samefile('.', os.environ['HOME'])\n"
        f"print({output!r})\nraise SystemExit({code})\n", encoding="ascii",
    )
    monkeypatch.setattr(host, "WRAPPER", wrapper)
    monkeypatch.setattr(host, "account_ids", lambda: (1234, 5678))
    monkeypatch.setattr(_workflow_helpers, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(_workflow_helpers.os, "geteuid", lambda: 0, raising=False)
    ownership: list[tuple[str, int, int]] = []
    monkeypatch.setattr(_workflow_helpers.os, "chown", lambda *args: ownership.append(args), raising=False)
    run = subprocess.run
    homes: list[Path] = []
    observed: list[tuple[int, str, str]] = []

    def run_fixture(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command == [str(wrapper), "--version"]
        assert kwargs["check"] and kwargs["capture_output"] and kwargs["timeout"] > 0
        env = kwargs["env"]
        home = Path(env["HOME"])
        homes.append(home)
        assert home.is_dir() and not list(home.iterdir()) and (str(home), 1234, 5678) in ownership
        assert env["PATH"] == "" and "unmanaged" not in env.values()
        assert env["CODEX_HOME"] == env["USERPROFILE"] == str(home)
        assert env["OTEL_SDK_DISABLED"] == "true" and env["DO_NOT_TRACK"] == "1"
        # Check the POSIX launch arguments, then run only the portable fixture on this host.
        for key, value in host.service_identity().items():
            assert kwargs.pop(key) == value
        # CPython 3.10 on Windows needs SYSTEMROOT even for an isolated script.
        if os.name == "nt":
            kwargs["env"] = {**env, "SYSTEMROOT": os.environ["SYSTEMROOT"]}
        try:
            result = run([sys.executable, "-IB", *command], **kwargs)
        except subprocess.CalledProcessError as exc:
            observed.append((exc.returncode, exc.stdout, exc.stderr))
            raise
        observed.append((result.returncode, result.stdout, result.stderr))
        return result

    monkeypatch.setattr(subprocess, "run", run_fixture)
    env = dict.fromkeys(("HOME", "CODEX_HOME", "PATH", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "PYTHONPATH"), "unmanaged")
    if code == 0 and output in {"0.173.0", "codex-cli 0.173.0"}:
        _workflow_helpers.default_verify_cli_wrapper(wrapper, env, tmp_path / "credentials.json")
    else:
        error = "CODEX_CLI_VERSION_UNKNOWN" if code else "CODEX_CLI_VERSION_MISMATCH"
        with pytest.raises(RuntimeError, match=f"^{error}$"):
            _workflow_helpers.default_verify_cli_wrapper(wrapper, env, tmp_path / "credentials.json")
    assert observed == [(code, output + "\n", "")]
    assert len(homes) == 1 and not homes[0].exists()


def test_managed_wrapper_never_falls_back_to_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host, "ROOT", tmp_path / "opt")
    _fake_metadata(host.ROOT / "current")
    monkeypatch.setattr(host, "WRAPPER", tmp_path / "codex-tg-codex")
    monkeypatch.setattr(host, "account_ids", lambda: None)
    monkeypatch.setattr(_workflow_helpers, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(_workflow_helpers.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("unexpected root launch"))
    with pytest.raises(RuntimeError, match="^ACCOUNT_MISSING$"):
        _workflow_helpers.default_verify_cli_wrapper(host.WRAPPER, {}, tmp_path / "credentials.json")


def test_windows_wrapper_requires_generated_exec_not_a_comment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_workflow_helpers, "sys", SimpleNamespace(platform="win32"))
    wrapper = tmp_path / "codex"
    install_cli_wrapper(wrapper, tmp_path / "current")
    _workflow_helpers.default_verify_cli_wrapper(wrapper, {}, tmp_path / "credentials.json")
    wrapper.write_text("#!/bin/sh\n# codex_tg.components --exec-codex\nexit 0\n", encoding="ascii")
    with pytest.raises(RuntimeError, match="wrapper content invalid"):
        _workflow_helpers.default_verify_cli_wrapper(wrapper, {}, tmp_path / "credentials.json")


def test_mismatched_installed_runtime_stops_gateway_before_download(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    rig.installed["runtime_version"] = "codex-cli 0.173.01"
    with pytest.raises(RuntimeError, match="CODEX_CLI_VERSION_UNKNOWN"):
        rig.service().update_gateway()
    assert not any(name.endswith(".tar.gz") for name in rig.downloads)
    assert not rig.events
    rig.unchanged()


def test_invalid_claude_probe_type_has_a_stable_error(tmp_path: Path) -> None:
    rig = Installation(tmp_path)
    with pytest.raises(RuntimeError, match="CLAUDE_VERSION_UNKNOWN"):
        rig.service(claude_version_prober=lambda _: b"2.1.331").update_claude()
    assert not rig.events
    rig.unchanged()


def test_failed_offline_recovery_retains_pending_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Installation(tmp_path)
    monkeypatch.setattr(workflows, "atomic_copy", failed_probe)
    monkeypatch.setattr(recovery, "restore", failed_probe)
    with pytest.raises(RuntimeError, match="Automatic recovery failed") as exc:
        rig.service().update_gateway()
    assert "health check" not in str(exc.value)
    assert (rig.paths.root / "pending.json").is_file()
    rig.stayed_stopped()


@pytest.mark.parametrize("fault", ["unmanaged", "duplicate", "missing"])
def test_default_prober_rejects_ambiguous_or_unmanaged_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    rig = Installation(tmp_path)
    monkeypatch.setattr(host, "ROOT", rig.paths.root)
    monkeypatch.setattr(_workflow_helpers, "sys", SimpleNamespace(platform="linux"))
    if fault == "unmanaged":
        rig.installed["runtime_path"] = str(tmp_path / "external/bin/codex")
    else:
        packages = rig.release / ".venv/lib/python3.10/site-packages"
        if fault == "duplicate":
            extra = packages / "openai_codex-0.200.0.dist-info"
            extra.mkdir()
            (extra / "METADATA").write_bytes(b"Name: openai-codex\nVersion: 0.200.0\n")
        else:
            next(packages.glob("openai_codex-*.dist-info/METADATA")).unlink()
    monkeypatch.setattr(_workflow_helpers, "_probe_output", lambda *_: json.dumps(rig.installed))
    service = rig.service(codex_components_prober=None)
    with pytest.raises(RuntimeError, match="CODEX_VERSION_UNKNOWN"):
        _workflow_helpers.probe_codex(rig.release, rig.release / ".venv", service._codex_components_prober)
    assert not rig.events
    rig.unchanged()
