"""Run only the matrix's interpreter selection with synthetic imports and no installs."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("has_tomli", [False, True])
def test_matrix_host_python_checks_the_required_toml_reader(tmp_path: Path, has_tomli: bool) -> None:
    script = Path(__file__).with_name("run_matrix.sh").read_text("utf-8")
    function = script.split("prepare_host_python() {", 1)[1].split("\n}", 1)[0]
    shell = shutil.which("bash") or "bash"
    if os.name == "nt" and (git := shutil.which("git")):
        for parent in Path(git).resolve().parents:
            if (candidate := parent / "bin/bash.exe").is_file():
                shell = str(candidate)
                break
    # -S excludes installed packages. A stub intercepts venv creation before any package install.
    driver = """
import sys, types
for name in ("cryptography", "httpx", "tomlkit"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["tomli"] = types.ModuleType("tomli") if sys.argv[1] == "1" else None
exec(sys.argv[2])
"""
    harness = r'''
set -eu
WORK_DIR=.
python3() {
    if [ "$1" = -c ]; then
        "$TEST_PYTHON" -IB -S -c "$DRIVER" "$HAS_TOMLI" "$2"
    elif [ "$1 $2" = "-m venv" ]; then
        exit 73
    else
        exit 74
    fi
}
prepare_host_python() {
''' + function + "\n}\nprepare_host_python\n"
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH", "COMSPEC") if k in os.environ}
    env.update(
        TEST_PYTHON=Path(sys.executable).as_posix(), DRIVER=driver, HAS_TOMLI=str(int(has_tomli)),
        HOME=tmp_path.as_posix(), TMP=tmp_path.as_posix(), TEMP=tmp_path.as_posix(),
    )
    result = subprocess.run(
        [shell, "--noprofile", "--norc", "-s"], input=harness.encode(), cwd=tmp_path,
        env=env, capture_output=True, timeout=15,
    )
    if sys.version_info < (3, 11) and not has_tomli:
        assert result.returncode == 73 and not result.stdout, result
    else:
        assert result.returncode == 0 and result.stdout == b"python3", result
    assert not (tmp_path / "host-venv").exists()
