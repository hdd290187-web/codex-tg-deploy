"""The updater must not build a runtime that follows the mutable current link."""
from __future__ import annotations

import os
import sys
import venv
from pathlib import Path

import pytest

from codex_tg.updater import run_checked, runtime, switch_symlink


def _running_from(monkeypatch: pytest.MonkeyPatch, prefix: Path) -> None:
    executable = str(runtime.venv_python_path(prefix))
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", executable)
    monkeypatch.setattr(sys, "_base_executable", executable)


def test_venv_alias_is_resolved_before_current_moves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = tmp_path / "4.0.0"
    current = tmp_path / "current"
    env = old / ".venv"
    env.mkdir(parents=True)
    (env / "pyvenv.cfg").touch()
    base = tmp_path / "base"
    binary = base / ("python.exe" if os.name == "nt" else f"bin/python3.{sys.version_info.minor}")
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    if os.name == "nt":
        switch_symlink(env / "Scripts", binary.parent)
    else:
        (env / "bin").mkdir()
        (env / "bin/python3").symlink_to(binary)
        (env / "bin/python").symlink_to("python3")
    switch_symlink(current, old)
    monkeypatch.setattr(sys, "base_prefix", str(base))
    _running_from(monkeypatch, current / ".venv")
    creator = runtime.base_python_executable()
    new = tmp_path / "4.0.1"
    new.mkdir()
    switch_symlink(current, new)
    assert creator == binary.resolve(strict=True)
    assert creator.is_file()


def test_no_base_never_falls_back_to_a_venv_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / "old" / ".venv"
    python = runtime.venv_python_path(env)
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    # Even an incomplete active venv must not become its own fallback.
    _running_from(monkeypatch, env)
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="[Pp]ython"):
        runtime.base_python_executable()


def test_explicit_venv_copy_is_rejected_before_rebuilding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = tmp_path / "old"
    python = runtime.venv_python_path(old)
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    (old / "pyvenv.cfg").touch()
    target = tmp_path / "candidate"
    target.mkdir()
    monkeypatch.setattr(runtime, "run_checked", lambda *a, **kw: pytest.fail("ran an unsafe interpreter"))
    with pytest.raises(RuntimeError, match="[Pp]ython"):
        runtime.build_runtime_venv(tmp_path, target, {}, base_python=python)
    assert target.is_dir()


def test_built_python_survives_switch_rollback_and_old_venv_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, stage, new = (tmp_path / name for name in ("4.0.0", ".stage", "4.0.1"))
    current = tmp_path / "current"
    venv.EnvBuilder(symlinks=False).create(old / ".venv")
    switch_symlink(current, old)
    (stage / "codex_tg").mkdir(parents=True)
    (stage / "codex_tg/app.py").touch()
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    env.update(
        HOME=str(tmp_path), USERPROFILE=str(tmp_path), PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull,
        PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONDONTWRITEBYTECODE="1",
    )
    with monkeypatch.context() as patch:
        _running_from(patch, current / ".venv")
        creator = runtime.base_python_executable()
        assert not creator.resolve(strict=True).is_relative_to(old.resolve())
        runtime.build_runtime_venv(stage, stage / ".venv", env)
    stage.replace(new)
    runtime.relocate_venv_scripts(stage / ".venv", new / ".venv")
    assert not runtime.venv_python_path(new / ".venv").is_symlink()
    config = (new / ".venv/pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    assert f"home = {creator.parent}" in config

    def check_active(release: Path) -> None:
        python = runtime.venv_python_path(current / ".venv")
        output = run_checked(
            [python, "-I", "-B", "-c", "import sys; print(sys.prefix); print(sys.base_prefix)"], env=env,
        )
        prefix, base = output.splitlines()
        assert Path(prefix).resolve(strict=True) == (release / ".venv").resolve(strict=True)
        assert Path(base).resolve(strict=True) == Path(sys.base_prefix).resolve(strict=True)

    switch_symlink(current, new)
    check_active(new)
    switch_symlink(current, old)
    check_active(old)
    switch_symlink(current, new)
    (old / ".venv").rename(old / "retired")
    check_active(new)
