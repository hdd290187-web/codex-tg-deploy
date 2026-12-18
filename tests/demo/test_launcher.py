"""Run the documented local entry points without a Bot, user account, or installed Git configuration."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from codex_deploy.demo.engine import SAMPLE

ROOT = SAMPLE.parents[1]


def _env(folder: Path) -> dict[str, str]:
    variables = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if name in os.environ}
    return {
        **variables,
        "HOME": str(folder),
        "USERPROFILE": str(folder),
        "TMP": str(folder),
        "TEMP": str(folder),
        "TMPDIR": str(folder),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def test_maintenance_checks_and_exact_published_patch(tmp_path: Path) -> None:
    repo = tmp_path / "sample"
    repo.mkdir()
    for name in ("labels.py", "checks.py", "fix.patch"):
        shutil.copyfile(SAMPLE / name, repo / name)
    env = _env(tmp_path)

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env, timeout=15)

    def checks(code: int) -> str:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(repo / "checks.py")],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == code
        output = result.stderr.decode("utf-8", "replace")
        assert "Ran 3 tests" in output
        return output

    git("init", "-q", "--template=")
    git("add", "labels.py", "checks.py")
    before = checks(1)
    assert "test_blank_fields" in before and "FAILED (failures=1)" in before
    git("apply", "--check", "fix.patch")
    git("apply", "fix.patch")
    assert git("diff", "--name-only").splitlines() == [b"labels.py"]
    assert b"if part.strip()" in git("diff", "--", "labels.py")
    assert checks(0).strip().endswith("OK")


@pytest.mark.parametrize("language", ["en", "zh-CN"])
def test_launcher_times_out_with_a_clean_private_home(tmp_path: Path, language: str) -> None:
    script = ROOT / "scripts" / "demo.py"
    env = {
        **_env(tmp_path),
        "CODEX_TG_API_KEY": "synthetic-only",
        "CODEX_HOME": str(tmp_path / "unused-profile"),
        "CODEX_TG_EXECUTION_MODE": "full",
        "CODEX_TG_DATABASE": str(tmp_path / "untouched.db"),
    }
    proc = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", str(script), "--lang", language, "--timeout", "2"],
        env=env,
        cwd=tmp_path,
        timeout=50,
        capture_output=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    assert "synthetic-only" not in proc.stdout + proc.stderr
    assert ("自动退出" if language == "zh-CN" else "Exits after") in proc.stdout
    bound = re.search(r"http://127\.0\.0\.1:(\d+)/\?lang=" + language, proc.stdout)
    assert bound
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
        check.settimeout(1)
        assert check.connect_ex(("127.0.0.1", int(bound[1]))) != 0
    assert not list(tmp_path.glob("codex-tg-demo-*")) and not (tmp_path / "untouched.db").exists()
    assert not (tmp_path / "unused-profile").exists()


def test_launcher_rejects_bad_options_and_port_conflict(tmp_path: Path) -> None:
    def run(*options: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-IB", "-X", "utf8", str(ROOT / "scripts/demo.py"), *options],
            cwd=tmp_path,
            env=_env(tmp_path),
            timeout=40,
            capture_output=True,
            encoding="utf-8",
        )

    for args in [("--timeout", "0"), ("--timeout", "3601"), ("--port", "65536"), ("--port", "-1")]:
        assert run(*args).returncode == 2
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        failed = run("--port", str(occupied.getsockname()[1]), "--timeout", "2")
        assert failed.returncode == 1 and "Demo unavailable" in failed.stderr
    assert not list(tmp_path.glob("codex-tg-demo-*"))
