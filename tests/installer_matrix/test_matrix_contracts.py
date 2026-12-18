"""Offline checks for the matrix entry point and interactive binding prompt."""
from __future__ import annotations

import json
import os
import shutil
import string
import subprocess
from pathlib import Path

import check_source_binding as binding
import prepare_matrix
import pytest

from codex_tg.updater.config_init import validate_bot_identity
from codex_tg.updater.migrate_helper import parse_env_file
from codex_tg.updater.models import UpdaterPaths

MATRIX = Path(__file__).resolve().parent


def test_legacy_overwrite_rotates_the_same_bot_without_assuming_an_unknown_identity(tmp_path: Path) -> None:
    paths = UpdaterPaths(root=tmp_path / "app", codex_home=tmp_path / "home", env_file=tmp_path / "gateway.env")
    paths.current.mkdir(parents=True)
    (paths.current / "VERSION").write_text("2.4.1\n", encoding="ascii")
    claim = {"telegram_bot_token": "123456789:rotated", "allowed_user_id": 101, "allowed_chat_id": 101}
    # The legacy installation exists, but an empty environment cannot establish ownership.
    with pytest.raises(RuntimeError, match="BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION"):
        validate_bot_identity(claim, {}, paths)
    prepare_matrix.write_claim_fixtures(tmp_path, claim)
    previous = parse_env_file(tmp_path / "overwrite.env")
    replacement = json.loads((tmp_path / "claim-template.json").read_bytes())
    assert replacement == claim
    assert previous["TELEGRAM_BOT_TOKEN"] != replacement["telegram_bot_token"]
    assert previous["ALLOWED_USER_ID"] == previous["ALLOWED_CHAT_ID"] == "101"
    validate_bot_identity(replacement, previous, paths)
    with pytest.raises(RuntimeError, match="BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION"):
        validate_bot_identity({**claim, "telegram_bot_token": "987654321:different"}, previous, paths)


@pytest.mark.parametrize("language", ["en", "zh-CN"])
def test_binding_reads_every_urlsafe_suffix_without_truncating(language: str) -> None:
    catalog = MATRIX.parents[1] / "gateway/codex_tg/updater/locales" / f"{language}.json"
    message = json.loads(catalog.read_bytes())["source.owner"]
    for suffix in string.ascii_letters + string.digits + "-_":
        challenge = "A" * 23 + suffix
        prompt = message.format(command="/start " + challenge, bot="fixture_bot").encode()
        assert binding.read_challenge(prompt) == challenge.encode()
        assert binding.read_challenge(prompt.replace(challenge.encode(), (challenge + "-").encode())) is None
    assert binding.read_challenge(b"/start " + b"A" * 23 + b" ") is None
    assert binding.read_challenge(b"/start " + b"A" * 24) is None  # PTY split before the delimiter


def run_matrix(tmp_path: Path, *args: str, fail_case: str = "") -> subprocess.CompletedProcess[str]:
    shell = shutil.which("bash") or "bash"
    if os.name == "nt" and (git := shutil.which("git")):
        for parent in Path(git).resolve().parents:
            if (candidate := parent / "bin/bash.exe").is_file():
                shell = str(candidate)
                break
    # Shadow both external entry points, including the import probe. FD 3 survives
    # the script's per-case log redirection. No preparer or container is run.
    harness = r'''
exec 3>&1
python3() {
    printf 'python=%s\n' "$1" >&3
    case "$1" in
        -c) return 0 ;;
        */prepare_matrix.py) printf 'arg=%s\n' "$@" >&3 ;;
        *) exit 91 ;;
    esac
}
docker() {
    printf 'docker=%s\n' "$1" >&3
    if [[ $1 == run ]]; then
        printf 'run=%s\n' "$*" >&3
        [[ ${!#} != "$FAIL_CASE" ]]
    fi
}
# Git Bash can split Windows command-line arguments on embedded newlines.
while IFS= read -r -d '' arg; do set -- "$@" "$arg"; done
source "$0" --work-dir . --keep-work-dir "$@"
'''
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH") if key in os.environ}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR"), tmp_path.as_posix()))
    env["FAIL_CASE"] = fail_case
    return subprocess.run(
        [shell, "--noprofile", "--norc", "-c", harness, (MATRIX / "run_matrix.sh").as_posix()],
        input="".join(arg + "\0" for arg in args),
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )


@pytest.mark.parametrize("args", [
    ("--os",), ("--os", ""), ("--os", " , "), ("--os", "ubuntu:22.04,"), ("--os", "debian:12\nfixture-private"),
    ("--os", "debian:12,fixture-private"), ("--scenarios",),
    ("--scenarios", ""), ("--scenarios", ",,"), ("--scenarios", "A, ,H"), ("--scenarios", ",H"),
    ("--scenarios", "H,"), ("--scenarios", "A,I"), ("--scenarios", "H\nA"), ("--scenarios", "fixture-private"),
    ("--claude-version",), ("--claude-version", ""), ("--claude-version", "stable"), ("--claude-version", "2.1"),
    ("--claude-version", "02.1.332"), ("--claude-version", "2.1.332-rc.1"), ("--claude-version", "2.1.332\n"),
    ("--claude-version", "2.1.332;fixture-private"), ("--claude-version", "fixture-private", "--claude-version", "2.1.2"),
    ("--work-dir",), ("--work-dir", ""), ("--work-dir", "--fixture-private"), ("--fixture-private",),
])
def test_invalid_arguments_fail_before_setup_without_echo(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = run_matrix(tmp_path, *args)
    assert result.returncode == 2, result
    assert result.stderr and "fixture-private" not in result.stdout + result.stderr
    assert "python=" not in result.stdout and "docker=" not in result.stdout
    assert not list(tmp_path.glob("codex-tg-matrix-*"))


@pytest.mark.parametrize(("options", "version", "images", "cases"), [
    ([], "2.1.332", ["ubuntu:22.04", "ubuntu:24.04", "debian:12"], "ABCDEFGH"),
    (["--os", "debian:12", "--scenarios", "A, H", "--direct-upstream", "--claude-version", "3.0.7"],
     "3.0.7", ["debian:12"], "AH"),
])
def test_matrix_prepares_one_pinned_version_and_runs_the_cartesian_product(
    tmp_path: Path, options: list[str], version: str, images: list[str], cases: str,
) -> None:
    result = run_matrix(tmp_path, *options)
    assert result.returncode == 0, result
    lines = result.stdout.splitlines()
    args = [line.removeprefix("arg=") for line in lines if line.startswith("arg=")]
    assert args.count("--claude-version") == 1
    assert args[args.index("--claude-version") + 1] == version
    assert ("--direct-upstream" in args) == ("--direct-upstream" in options)
    runs = [line for line in lines if line.startswith("run=")]
    assert len(runs) == len(images) * len(cases)
    for image in images:
        for case in cases:
            assert sum(f"MATRIX_OS={image} " in line and line.endswith(f"run_scenario.sh {case}") for line in runs) == 1
    assert f"Total: {len(runs)} | Passed: {len(runs)} | Failed: 0" in lines


def test_matrix_does_not_hide_a_failed_case(tmp_path: Path) -> None:
    result = run_matrix(tmp_path, "--os", "debian:12", "--scenarios", "A,H", fail_case="A")
    assert result.returncode == 1, result
    assert "Total: 2 | Passed: 1 | Failed: 1" in result.stdout
