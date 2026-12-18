"""Comprehensive unit tests for updater install_helper, cli, runtime, claude_bin, io_ops, crypto, probe, and config_init."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codex_tg.credentials import Credentials
from codex_tg.updater import (
    ClaudeAssetSpec,
    ClaudeComponentManifest,
    CodexComponentManifest,
    UpdaterPaths,
    WheelSpec,
    claude_bin,
    cli,
    config_init,
    crypto,
    install_helper,
    io_ops,
    models,
    probe,
    runtime,
)
from codex_tg.updater import _workflow_helpers as wf_helpers


def _gen_ed25519_keypair(tmp_path: Path) -> tuple[Ed25519PrivateKey, Path]:
    priv = Ed25519PrivateKey.generate()
    pub = tmp_path / "release.pub"
    pub.write_bytes(
        priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return priv, pub


def _make_signed_gateway_manifest(
    tmp_path: Path, priv: Ed25519PrivateKey, version: str = "3.0.1"
) -> tuple[Path, Path]:
    payload = json.dumps(
        {
            "version": version,
            "archive": f"codex-tg-{version}.tar.gz",
            "sha256": "a" * 64,
            "size": 1234,
            "sdk": "openai-codex==0.173.0",
            "published_at": "2026-12-04T00:00:00Z",
        }
    ).encode("utf-8")
    manifest = tmp_path / "latest.json"
    sig = tmp_path / "latest.json.sig"
    manifest.write_bytes(payload)
    sig.write_bytes(priv.sign(payload))
    return manifest, sig


def _make_signed_components_manifest(
    tmp_path: Path,
    priv: Ed25519PrivateKey,
    *,
    codex_version: str = "0.173.0",
    claude_version: str = "2.1.332",
    sdk_bytes: bytes = b"sdk-wheel-bytes",
    cli_bytes: bytes = b"cli-wheel-bytes",
    claude_bytes: bytes = b"claude-bin-bytes",
) -> tuple[Path, Path]:
    payload = json.dumps(
        {
            "format": 1,
            "release_id": f"rel-{codex_version}-{claude_version}",
            "published_at": "2026-12-04T00:00:00Z",
            "codex": {
                "version": codex_version,
                "cli_version": codex_version,
                "sdk": {
                    "filename": f"openai_codex-{codex_version}-py3-none-any.whl",
                    "url": f"https://example.invalid/openai_codex-{codex_version}-py3-none-any.whl",
                    "sha256": hashlib.sha256(sdk_bytes).hexdigest(),
                    "size": len(sdk_bytes),
                    "arch": "any",
                },
                "cli_bin": {
                    "wheels": {
                        "x86_64": {
                            "filename": f"openai_codex_cli_bin-{codex_version}-x86_64.whl",
                            "url": f"https://example.invalid/openai_codex_cli_bin-{codex_version}-x86_64.whl",
                            "sha256": hashlib.sha256(cli_bytes).hexdigest(),
                            "size": len(cli_bytes),
                            "arch": "x86_64",
                        },
                        "aarch64": {
                            "filename": f"openai_codex_cli_bin-{codex_version}-aarch64.whl",
                            "url": f"https://example.invalid/openai_codex_cli_bin-{codex_version}-aarch64.whl",
                            "sha256": hashlib.sha256(cli_bytes).hexdigest(),
                            "size": len(cli_bytes),
                            "arch": "aarch64",
                        },
                    }
                },
            },
            "claude": {
                "version": claude_version,
                "base_url": f"https://downloads.claude.ai/claude-code-releases/{claude_version}",
                "platforms": {
                    "linux-x64": {
                        "arch": "x86_64",
                        "file": "linux-x64/claude",
                        "sha256": hashlib.sha256(claude_bytes).hexdigest(),
                        "size": len(claude_bytes),
                    },
                    "linux-arm64": {
                        "arch": "aarch64",
                        "file": "linux-arm64/claude",
                        "sha256": hashlib.sha256(claude_bytes).hexdigest(),
                        "size": len(claude_bytes),
                    },
                },
            },
        }
    ).encode("utf-8")
    manifest = tmp_path / "components.json"
    sig = tmp_path / "components.json.sig"
    manifest.write_bytes(payload)
    sig.write_bytes(priv.sign(payload))
    return manifest, sig


# ---------------------------------------------------------------------------
# install_helper.py CLI subcommands
# ---------------------------------------------------------------------------


def test_install_helper_verify_manifests_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    priv, pub = _gen_ed25519_keypair(tmp_path)
    gw_manifest, gw_sig = _make_signed_gateway_manifest(tmp_path, priv, "3.0.1")
    comp_manifest, comp_sig = _make_signed_components_manifest(tmp_path, priv)

    rc = install_helper.main(
        [
            "verify-manifests",
            "--public-key",
            str(pub),
            "--gateway-manifest",
            str(gw_manifest),
            "--gateway-sig",
            str(gw_sig),
            "--expected-version",
            "3.0.1",
            "--components-manifest",
            str(comp_manifest),
            "--components-sig",
            str(comp_sig),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["gateway_version"] == "3.0.1"
    assert out["codex_version"] == "0.173.0"
    assert out["claude_version"] == "2.1.332"
    assert out["components_release_id"] == "rel-0.173.0-2.1.332"

    # Version mismatch fails cleanly
    rc_mismatch = install_helper.main(
        [
            "verify-manifests",
            "--public-key",
            str(pub),
            "--gateway-manifest",
            str(gw_manifest),
            "--gateway-sig",
            str(gw_sig),
            "--expected-version",
            "9.9.9",
        ]
    )
    assert rc_mismatch == 1
    assert "release version mismatch" in capsys.readouterr().err

    # Missing --components-sig when --components-manifest is set
    rc_missing_sig = install_helper.main(
        [
            "verify-manifests",
            "--public-key",
            str(pub),
            "--gateway-manifest",
            str(gw_manifest),
            "--gateway-sig",
            str(gw_sig),
            "--components-manifest",
            str(comp_manifest),
        ]
    )
    assert rc_missing_sig == 1
    assert "--components-sig is required" in capsys.readouterr().err


def test_install_helper_filter_requirements_and_safe_extract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    req_in = tmp_path / "req.lock"
    req_out = tmp_path / "filtered.lock"
    req_in.write_text(
        "# comment\n\nhttpx==0.29.0\nopenai-codex==0.173.0\nopenai_codex_cli_bin==0.173.0\npydantic==2.14.4\n",
        encoding="utf-8",
    )
    assert install_helper.main(["filter-requirements", "--input", str(req_in), "--output", str(req_out)]) == 0
    filtered = req_out.read_text(encoding="utf-8")
    assert "httpx==0.29.0" in filtered
    assert "pydantic==2.14.4" in filtered
    assert "openai-codex" not in filtered
    assert "openai_codex_cli_bin" not in filtered

    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as bundle:
        info = tarfile.TarInfo("VERSION")
        data = b"3.0.0\n"
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    dest = tmp_path / "extracted"
    assert install_helper.main(["safe-extract", "--archive", str(good_tar), "--destination", str(dest)]) == 0
    assert (dest / "VERSION").read_text(encoding="utf-8") == "3.0.0\n"

    bad_tar = tmp_path / "bad.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as bundle:
        info = tarfile.TarInfo("../escape.txt")
        data = b"boom"
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    assert install_helper.main(["safe-extract", "--archive", str(bad_tar), "--destination", str(tmp_path / "out")]) == 1
    assert "INSTALL_HELPER_FAILED" in capsys.readouterr().err


def test_install_helper_install_codex_claude_activate_and_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    priv, pub = _gen_ed25519_keypair(tmp_path)
    comp_manifest, comp_sig = _make_signed_components_manifest(tmp_path, priv)
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    work_dir = tmp_path / "work"

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9999")
    captured_codex: list[dict[str, Any]] = []

    def fake_install_codex(
        python: Path,
        release: Path,
        codex_manifest: CodexComponentManifest,
        env: dict[str, str],
        wd: Path,
    ) -> dict[str, Any]:
        captured_codex.append(
            {
                "python": python,
                "release": release,
                "version": codex_manifest.version,
                "env": env,
                "work_dir": wd,
            }
        )
        return {"sdk": codex_manifest.version, "paired": True}

    monkeypatch.setattr(install_helper, "install_verified_codex_wheels", fake_install_codex)

    # With explicit --work-dir and --python
    fake_py = tmp_path / "custom-python"
    assert (
        install_helper.main(
            [
                "install-codex",
                "--release",
                str(release_dir),
                "--components-manifest",
                str(comp_manifest),
                "--components-sig",
                str(comp_sig),
                "--public-key",
                str(pub),
                "--python",
                str(fake_py),
                "--work-dir",
                str(work_dir),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["paired"] is True
    assert captured_codex[-1]["python"] == fake_py
    assert captured_codex[-1]["work_dir"] == work_dir
    assert "HTTP_PROXY" not in captured_codex[-1]["env"]
    assert "https_proxy" not in captured_codex[-1]["env"]

    # Without --work-dir and --python (uses TemporaryDirectory and venv_python_path)
    assert (
        install_helper.main(
            [
                "install-codex",
                "--release",
                str(release_dir),
                "--components-manifest",
                str(comp_manifest),
                "--components-sig",
                str(comp_sig),
                "--public-key",
                str(pub),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["sdk"] == "0.173.0"
    assert captured_codex[-1]["python"] == runtime.venv_python_path(release_dir / ".venv")

    # install-claude (with and without --no-activate) and activate-claude
    claude_root = tmp_path / "claude"
    prepared_path = claude_root / "versions" / "2.1.332"
    activated: list[tuple[Path, Path]] = []

    def fake_prepare(manifest: ClaudeComponentManifest, root: Path) -> Path:
        assert manifest.version == "2.1.332"
        assert root == claude_root
        prepared_path.parent.mkdir(parents=True, exist_ok=True)
        prepared_path.write_bytes(b"bin")
        return prepared_path

    def fake_activate(target: Path, root: Path) -> None:
        activated.append((target, root))

    monkeypatch.setattr(install_helper, "prepare_claude_binary", fake_prepare)
    monkeypatch.setattr(install_helper, "activate_claude_binary", fake_activate)

    assert (
        install_helper.main(
            [
                "install-claude",
                "--claude-root",
                str(claude_root),
                "--components-manifest",
                str(comp_manifest),
                "--components-sig",
                str(comp_sig),
                "--public-key",
                str(pub),
                "--no-activate",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == str(prepared_path)
    assert activated == []

    assert (
        install_helper.main(
            [
                "install-claude",
                "--claude-root",
                str(claude_root),
                "--components-manifest",
                str(comp_manifest),
                "--components-sig",
                str(comp_sig),
                "--public-key",
                str(pub),
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == str(prepared_path)
    assert activated == [(prepared_path, claude_root)]

    assert (
        install_helper.main(
            ["activate-claude", "--target", str(prepared_path), "--claude-root", str(claude_root)]
        )
        == 0
    )
    assert len(activated) == 2

    # check-health with --once and --skip-systemctl
    health_calls: list[dict[str, Any]] = []

    def fake_wait_healthy(expected_version: str, **kwargs: Any) -> dict[str, Any]:
        health_calls.append({"expected_version": expected_version, **kwargs})
        assert kwargs["check_service_active"]() is True
        return {"gateway": "ok", "version": expected_version}

    monkeypatch.setattr(install_helper, "wait_healthy", fake_wait_healthy)
    assert (
        install_helper.main(
            [
                "check-health",
                "--expected-version",
                "3.0.0",
                "--port",
                "19999",
                "--once",
                "--skip-systemctl",
                "--interval",
                "0.1",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["version"] == "3.0.0"
    assert health_calls[-1]["timeout_attempts"] == 1
    assert health_calls[-1]["health_port"] == 19999


def test_install_helper_sanitize_log_redacts_ansi_null_and_claim_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    claim = tmp_path / "claim.json"
    claim.write_text(
        json.dumps(
            {
                "api_key": "custom-relay-secret-9999",
                "claude_api_key": "claude-relay-secret-8888",
                "telegram_bot_token": "123456789:ABCDEFGH_IJKLMNOPQRSTUVWX",
                "installation_token": "install-token-7777",
            }
        ),
        encoding="utf-8",
    )
    raw = tmp_path / "raw.log"
    raw.write_text(
        "\x1b[31mERROR\x1b[0m\x00 leak1=custom-relay-secret-9999\n"
        "leak2=claude-relay-secret-8888\n"
        "leak3=123456789:ABCDEFGH_IJKLMNOPQRSTUVWX\n"
        "leak4=install-token-7777\n",
        encoding="utf-8",
    )
    out_log = tmp_path / "clean.log"
    assert (
        install_helper.main(
            [
                "sanitize-log",
                "--claim",
                str(claim),
                "--raw",
                str(raw),
                "--output",
                str(out_log),
                "--max-chars",
                "180",
            ]
        )
        == 0
    )
    summary = capsys.readouterr().out.strip()
    cleaned = out_log.read_text(encoding="utf-8")
    for secret in (
        "custom-relay-secret-9999",
        "claude-relay-secret-8888",
        "123456789:ABCDEFGH_IJKLMNOPQRSTUVWX",
        "install-token-7777",
        "\x1b[",
        "\x00",
    ):
        assert secret not in cleaned
        assert secret not in summary
    assert "[REDACTED]" in cleaned

    # Missing raw file & malformed claim JSON falls back cleanly
    bad_claim = tmp_path / "bad.json"
    bad_claim.write_text("{not-json", encoding="utf-8")
    out_fallback = tmp_path / "fallback.log"
    assert (
        install_helper.main(
            [
                "sanitize-log",
                "--claim",
                str(bad_claim),
                "--raw",
                str(tmp_path / "missing.log"),
                "--output",
                str(out_fallback),
                "--fallback",
                "custom fallback text",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.strip() == "custom fallback text"


# ---------------------------------------------------------------------------
# updater/cli.py
# ---------------------------------------------------------------------------


def test_updater_cli_env_defaults_and_main_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_file = tmp_path / "codex-tg.env"
    env_file.write_text(
        '# comment\n\nINVALID_LINE\n=emptykey\nA="hello world"\nB=\'unterminated\nEXISTING="ignored"\n',
        encoding="utf-8",
    )
    merged = cli._load_env_file_defaults(env_file, {"EXISTING": "keep"})
    assert merged["A"] == "hello world"
    assert merged["B"] == "unterminated"
    assert merged["EXISTING"] == "keep"

    # Missing file and directory (OSError) return base_env unchanged
    assert cli._load_env_file_defaults(tmp_path / "absent.env", {"K": "V"}) == {"K": "V"}
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: (_ for _ in ()).throw(OSError("perm")))
    assert cli._load_env_file_defaults(env_file, {"K": "V"}) == {"K": "V"}
    monkeypatch.undo()

    # main() SUCCESS, SKIPPED, FAILED, and exception sanitization
    monkeypatch.setenv("CODEX_TG_ENV_FILE", str(env_file))
    monkeypatch.setenv("CODEX_TG_RELEASE_BASE_URL", "https://example.invalid/releases/")
    monkeypatch.setenv("MY_API_KEY", "super-secret-value-1234")

    class _FakeService:
        outcome: Any = None
        should_raise: Exception | None = None

        def __init__(self, paths: UpdaterPaths, release_base: str, *, env: Any = None) -> None:
            self.paths = paths
            self.release_base = release_base
            self.env = env

        def run(self, mode: str) -> Any:
            if self.should_raise is not None:
                raise self.should_raise
            return self.outcome

    monkeypatch.setattr(cli, "UpdaterService", _FakeService)

    _FakeService.outcome = models.UpdateOutcome(mode="normal", state="SUCCESS", detail="ok")
    assert cli.main(["--mode", "normal"]) == 0

    _FakeService.outcome = models.UpdateOutcome(mode="codex", state="SKIPPED", detail="latest")
    assert cli.main(["--mode", "codex"]) == 0

    _FakeService.outcome = models.UpdateOutcome(mode="claude", state="FAILED", detail="err")
    assert cli.main(["--mode", "claude"]) == 1

    _FakeService.should_raise = RuntimeError("crash with super-secret-value-1234")
    assert cli.main(["--mode", "all"]) == 1
    err = capsys.readouterr().err
    assert "UPDATER_FAILED:" in err
    assert "super-secret-value-1234" not in err
    assert "[REDACTED]" in err


# ---------------------------------------------------------------------------
# updater/runtime.py
# ---------------------------------------------------------------------------


def test_runtime_arch_platform_python_and_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime.platform, "machine", lambda: "AMD64")
    assert runtime.host_arch() == "x86_64"
    assert runtime.claude_platform() == "linux-x64"

    monkeypatch.setattr(runtime.platform, "machine", lambda: "arm64")
    assert runtime.host_arch() == "aarch64"
    assert runtime.claude_platform() == "linux-arm64"

    monkeypatch.setattr(runtime.platform, "machine", lambda: "riscv64")
    with pytest.raises(RuntimeError, match="unsupported architecture"):
        runtime.host_arch()
    with pytest.raises(RuntimeError, match="unsupported Claude platform"):
        runtime.claude_platform("riscv64")

    explicit = tmp_path / "py"
    assert runtime.base_python_executable(explicit) == explicit
    assert runtime.base_python_executable().is_file()

    # _has_requirement_entries
    assert not runtime._has_requirement_entries(tmp_path / "missing.txt")
    comments_only = tmp_path / "comments.txt"
    comments_only.write_text("# header\n\n  # blank\n", encoding="utf-8")
    assert not runtime._has_requirement_entries(comments_only)
    non_empty = tmp_path / "deps.txt"
    non_empty.write_text("# header\nhttpx==0.29.0\n", encoding="utf-8")
    assert runtime._has_requirement_entries(non_empty)


def test_runtime_verify_codex_install_wheels_and_build_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv, _pub = _gen_ed25519_keypair(tmp_path)
    sdk_bytes = b"sdk-bytes-payload"
    cli_bytes = b"cli-bytes-payload"
    comp_path, _ = _make_signed_components_manifest(
        tmp_path, priv, sdk_bytes=sdk_bytes, cli_bytes=cli_bytes
    )
    comp = crypto.parse_components_manifest(comp_path.read_bytes())

    release = tmp_path / "release"
    (release / "codex_tg").mkdir(parents=True)
    (release / "requirements.lock").write_text(
        "httpx==0.29.0\nopenai-codex==0.173.0\nopenai-codex-cli-bin==0.173.0\n",
        encoding="utf-8",
    )

    # verify_codex_components error branches
    monkeypatch.setattr(runtime, "run_checked", lambda *_a, **_k: "not-json")
    with pytest.raises(RuntimeError, match="invalid JSON"):
        runtime.verify_codex_components(Path("python"), release, {})

    monkeypatch.setattr(runtime, "run_checked", lambda *_a, **_k: "[]")
    with pytest.raises(RuntimeError, match="must be an object"):
        runtime.verify_codex_components(Path("python"), release, {})

    monkeypatch.setattr(
        runtime,
        "run_checked",
        lambda *_a, **_k: json.dumps(
            {"sdk": "0.172.0", "runtime_package": "0.173.0", "runtime_version": "0.173.0", "paired": True}
        ),
    )
    with pytest.raises(RuntimeError, match="SDK version mismatch"):
        runtime.verify_codex_components(Path("python"), release, {}, expected_version="0.173.0")

    monkeypatch.setattr(
        runtime,
        "run_checked",
        lambda *_a, **_k: json.dumps(
            {"sdk": "0.173.0", "runtime_package": "0.172.0", "runtime_version": "0.172.0", "paired": True}
        ),
    )
    with pytest.raises(RuntimeError, match="CLI package mismatch"):
        runtime.verify_codex_components(
            Path("python"), release, {}, expected_version="0.173.0", expected_cli_version="0.173.0"
        )

    monkeypatch.setattr(
        runtime,
        "run_checked",
        lambda *_a, **_k: json.dumps(
            {"sdk": "0.173.0", "runtime_package": "0.173.0", "runtime_version": "不可执行", "paired": True}
        ),
    )
    with pytest.raises(RuntimeError, match="not executable"):
        runtime.verify_codex_components(Path("python"), release, {})

    # Full install_verified_codex_wheels + build_runtime_venv (with & without components)
    cmds: list[list[str]] = []

    def fake_run_checked(cmd: Any, **_kwargs: Any) -> str:
        argv = [str(x) for x in cmd]
        cmds.append(argv)
        if "-I" in argv and Path(argv[-1]).name == "components.py":
            assert "-B" in argv and _kwargs["env"]["PATH"] == os.devnull
            assert "PYTHONPATH" not in _kwargs["env"]
            binary = Path(argv[0]).parent.parent / "codex-cli"
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.touch()
            return json.dumps(
                {"sdk": "0.173.0", "runtime_package": "0.173.0", "runtime_version": "0.173.0", "paired": True,
                 "runtime_path": str(binary)}
            )
        return "ok"

    def fake_dl(url: str, target: Path, _max_bytes: int) -> int:
        data = sdk_bytes if "openai_codex-" in url else cli_bytes
        target.write_bytes(data)
        return len(data)

    monkeypatch.setattr(runtime, "run_checked", fake_run_checked)
    target_venv = release / ".venv-candidate"
    target_venv.mkdir()
    (target_venv / "stale").write_text("old", encoding="utf-8")

    versions = runtime.build_runtime_venv(
        release,
        target_venv,
        {"PATH": os.environ.get("PATH", "")},
        components=comp,
        arch="x86_64",
        downloader=fake_dl,
    )
    assert versions is not None and versions["paired"] is True
    assert any("pip" in c and "install" in c and "-r" in c for c in cmds)
    assert any("compileall" in c for c in cmds)

    # Without components manifest (installs requirements.lock directly)
    cmds.clear()
    res_none = runtime.build_runtime_venv(
        release,
        release / ".venv-plain",
        {"PATH": os.environ.get("PATH", "")},
        components=None,
    )
    assert res_none is None
    assert any("requirements.lock" in " ".join(c) for c in cmds)


def test_runtime_relocate_activate_rollback_and_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_dir = tmp_path / "staging-venv"
    new_dir = tmp_path / "final-venv"
    (new_dir / "bin").mkdir(parents=True)
    script = new_dir / "bin" / "tool"
    script.write_bytes(f"#!{old_dir}/bin/python\nprint(1)\n".encode())
    big_file = new_dir / "bin" / "big"
    big_file.write_bytes(b"x" * (1024 * 1024 + 5))

    # No-op when identical
    runtime.relocate_venv_scripts(new_dir, new_dir)
    # Rewrites shebang & skips >=1MB
    runtime.relocate_venv_scripts(old_dir, new_dir)
    assert f"#!{new_dir}/bin/python".encode() in script.read_bytes()

    # activate_runtime_venv rolls back when relocate fails
    rel = tmp_path / "rel"
    (rel / ".venv").mkdir(parents=True)
    (rel / ".venv" / "marker").write_text("orig", encoding="utf-8")
    cand = rel / ".venv.cand"
    cand.mkdir()
    (cand / "marker").write_text("cand", encoding="utf-8")
    monkeypatch.setattr(
        runtime, "relocate_venv_scripts", lambda *_a: (_ for _ in ()).throw(RuntimeError("relocate boom"))
    )
    with pytest.raises(RuntimeError, match="relocate boom"):
        runtime.activate_runtime_venv(rel, cand)
    assert (rel / ".venv" / "marker").read_text(encoding="utf-8") == "orig"

    # restore_runtime_venv with backup=None moves active aside cleanly
    runtime.restore_runtime_venv(rel, None)
    assert not (rel / ".venv").exists()

    # install_cli_wrapper
    wrapper = tmp_path / "bin" / "codex"
    runtime.install_cli_wrapper(wrapper, tmp_path / "current")
    text = wrapper.read_text(encoding="utf-8")
    assert "codex_tg.components --exec-codex" in text


# ---------------------------------------------------------------------------
# updater/claude_bin.py
# ---------------------------------------------------------------------------


def test_claude_bin_arch_verify_prepare_and_cache_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_bin.platform, "machine", lambda: "x86_64")
    assert claude_bin._host_arch() == "x86_64"
    monkeypatch.setattr(claude_bin.platform, "machine", lambda: "aarch64")
    assert claude_bin._host_arch() == "aarch64"
    monkeypatch.setattr(claude_bin.platform, "machine", lambda: "ppc64")
    with pytest.raises(RuntimeError, match="unsupported architecture"):
        claude_bin._host_arch()

    # verify_claude_binary error paths
    with pytest.raises(RuntimeError, match="does not exist"):
        claude_bin.verify_claude_binary(tmp_path / "missing", "2.1.332")

    fake_bin = tmp_path / "claude-fake"
    fake_bin.write_bytes(b"binary-content")
    good_sha = hashlib.sha256(b"binary-content").hexdigest()

    # --version TimeoutExpired
    monkeypatch.setattr(
        claude_bin.subprocess,
        "run",
        lambda *_a, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired("claude", 1.0)),
    )
    with pytest.raises(RuntimeError, match="--version execution failed"):
        claude_bin.verify_claude_binary(fake_bin, "2.1.332", expected_sha256=good_sha, expected_size=14)

    # --version ok, --help TimeoutExpired
    def fake_run_help_timeout(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="2.1.332 (Claude Code)\n", stderr="")
        raise subprocess.TimeoutExpired("claude", 1.0)

    monkeypatch.setattr(claude_bin.subprocess, "run", fake_run_help_timeout)
    with pytest.raises(RuntimeError, match="--help execution failed"):
        claude_bin.verify_claude_binary(fake_bin, "2.1.332")

    # --help nonzero with empty stdout
    def fake_run_help_err(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="2.1.332\n", stderr="")
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="broken")

    monkeypatch.setattr(claude_bin.subprocess, "run", fake_run_help_err)
    with pytest.raises(RuntimeError, match="--help failed with exit code 2"):
        claude_bin.verify_claude_binary(fake_bin, "2.1.332")

    # prepare_claude_binary: cache hit, corrupted cache redownload, verify_binary=True
    payload = b"valid-claude-binary-data"
    asset = ClaudeAssetSpec(
        platform="linux-x64",
        arch="x86_64",
        file="linux-x64/claude",
        url="https://downloads.claude.ai/claude-code-releases/2.1.332/linux-x64/claude",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )
    c_manifest = ClaudeComponentManifest(
        version="2.1.332",
        base_url="https://downloads.claude.ai/claude-code-releases/2.1.332",
        platforms={"linux-x64": asset},
        assets={"x86_64": asset},
    )
    claude_root = tmp_path / "claude-root"
    dl_count = 0

    def fake_dl(_url: str, dest: Path, _limit: int) -> int:
        nonlocal dl_count
        dl_count += 1
        dest.write_bytes(payload)
        return len(payload)

    verified_targets: list[Path] = []
    monkeypatch.setattr(
        claude_bin, "verify_claude_binary", lambda p, v, **_k: verified_targets.append(p)
    )

    # Corrupt existing file triggers re-download + verify
    stale = claude_root / "versions" / "2.1.332"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"corrupted")
    out1 = claude_bin.prepare_claude_binary(
        c_manifest, claude_root, arch="x86_64", downloader=fake_dl, verify_binary=True
    )
    assert out1 == stale
    assert dl_count == 1
    assert len(verified_targets) == 1

    # Valid cached file skips re-download
    out2 = claude_bin.prepare_claude_binary(
        c_manifest, claude_root, arch="x86_64", downloader=fake_dl, verify_binary=True
    )
    assert out2 == stale
    assert dl_count == 1
    assert len(verified_targets) == 2

    claude_bin.activate_claude_binary(out2, claude_root)
    assert (claude_root / "current").exists()


# ---------------------------------------------------------------------------
# updater/io_ops.py
# ---------------------------------------------------------------------------


def test_io_ops_download_notify_run_checked_backup_and_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # download_file with MockTransport: success, content-length exceeded, invalid content-length, stream exceeded, HTTP 500
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/ok":
            return httpx.Response(200, content=b"hello-world", headers={"content-length": "11"})
        if path == "/bad-cl":
            return httpx.Response(200, content=b"abc", headers={"content-length": "not-a-num"})
        if path == "/huge-header":
            return httpx.Response(200, content=b"x", headers={"content-length": "999999"})
        if path == "/huge-stream":
            return httpx.Response(200, content=b"x" * 64)
        return httpx.Response(500, text="server error")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dest = tmp_path / "dl" / "ok.bin"
        assert io_ops.download_file("https://example.invalid/ok", dest, max_bytes=100, client=client) == 11
        assert dest.read_bytes() == b"hello-world"

        dest2 = tmp_path / "dl" / "bad-cl.bin"
        assert io_ops.download_file("https://example.invalid/bad-cl", dest2, max_bytes=100, client=client) == 3

        with pytest.raises(RuntimeError, match="exceeds size limit"):
            io_ops.download_file("https://example.invalid/huge-header", tmp_path / "h.bin", max_bytes=10, client=client)

        with pytest.raises(RuntimeError, match="exceeds size limit"):
            io_ops.download_file("https://example.invalid/huge-stream", tmp_path / "s.bin", max_bytes=10, client=client)

        with pytest.raises(RuntimeError, match="download failed"):
            io_ops.download_file("https://example.invalid/fail", tmp_path / "f.bin", max_bytes=100, client=client)

    # backup_file & restore_file
    assert io_ops.backup_file(tmp_path / "missing.txt", tmp_path / "bkp") is None
    target_file = tmp_path / "target.txt"
    target_file.write_text("v1", encoding="utf-8")
    bkp = io_ops.backup_file(target_file, tmp_path / "bkp")
    assert bkp is not None
    target_file.write_text("v2", encoding="utf-8")
    io_ops.restore_file(bkp, target_file)
    assert target_file.read_text(encoding="utf-8") == "v1"
    io_ops.restore_file(None, target_file)
    assert not target_file.exists()

    # sanitize_detail with credentials_path + extra_secrets + URL creds
    creds_path = tmp_path / "credentials.json"
    Credentials(creds_path).save("codex", "https://relay.invalid/v1", "vault-secret-987654")
    redacted = io_ops.sanitize_detail(
        "Bearer mytok123 https://u:p@host.invalid vault-secret-987654 extra-secret-5555",
        credentials_path=creds_path,
        extra_secrets=["extra-secret-5555", "short"],
        env={"CUSTOM_TOKEN": "env-secret-4444"},
    )
    assert "vault-secret-987654" not in redacted
    assert "extra-secret-5555" not in redacted
    assert "u:p@" not in redacted
    assert "mytok123" not in redacted

    # notify_telegram: missing env -> False; retry then ok -> True; all fail -> False
    assert io_ops.notify_telegram("msg", env={}) is False
    monkeypatch.setattr(io_ops.time, "sleep", lambda _s: None)
    attempts = {"n": 0}

    def tg_handler(_req: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 2:
            return httpx.Response(500, text="temporary")
        return httpx.Response(200, json={"ok": True})

    env_tg = {
        "TELEGRAM_BOT_TOKEN": "123456:ABCDEFGH_IJKLMNOPQRSTUVWX",
        "ALLOWED_CHAT_ID": "2002",
        "CODEX_TG_TELEGRAM_API_BASE": "http://127.0.0.1:18080",
    }
    with httpx.Client(transport=httpx.MockTransport(tg_handler)) as tg_client:
        assert io_ops.notify_telegram("done", env=env_tg, client=tg_client) is True
        assert attempts["n"] == 2

    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))) as bad_client:
        assert io_ops.notify_telegram("done", env=env_tg, client=bad_client) is False

    # run_checked: success, sanitized failure, timeout
    assert io_ops.run_checked([sys.executable, "-c", "print('hello')"]) == "hello"
    with pytest.raises(RuntimeError) as exc_info:
        io_ops.run_checked(
            [sys.executable, "-c", "import sys; print('sk-secret-key-abcdef123456', file=sys.stderr); sys.exit(2)"],
            env={**os.environ, "TEST_SECRET_KEY": "my-env-secret-xyz"},
        )
    assert "sk-secret-key-abcdef123456" not in str(exc_info.value)
    assert "[REDACTED_API_KEY]" in str(exc_info.value)

    with pytest.raises(RuntimeError, match="操作超时"):
        io_ops.run_checked([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.05)

    # scoped_install_network with test pip overrides
    with io_ops.scoped_install_network(
        tmp_path / "net-data",
        base_env={
            "HTTP_PROXY": "http://proxy.invalid:8080",
            "CODEX_TG_ALLOW_INSECURE_TEST_URLS": "1",
            "CODEX_TG_TEST_PIP_INDEX_URL": "http://127.0.0.1:18080/simple",
            "CODEX_TG_TEST_PIP_FIND_LINKS": "/tmp/wheels",
            "CODEX_TG_TEST_NO_INDEX": "1",
        },
    ) as (env_out, _root):
        assert "HTTP_PROXY" not in env_out
        assert env_out["PIP_INDEX_URL"] == "http://127.0.0.1:18080/simple"
        assert env_out["PIP_TRUSTED_HOST"] == "127.0.0.1"
        assert env_out["PIP_FIND_LINKS"] == "/tmp/wheels"
        assert env_out["PIP_NO_INDEX"] == "1"


# ---------------------------------------------------------------------------
# updater/models.py, probe.py, crypto.py, config_init.py, _workflow_helpers.py
# ---------------------------------------------------------------------------


def test_updater_models_probe_and_crypto_edge_cases(tmp_path: Path) -> None:
    assert models.parse_semver("3.0.1") == (3, 0, 1)
    assert models.parse_semver("not-semver") is None

    env_paths = UpdaterPaths.from_env(
        {
            "CODEX_TG_ROOT": str(tmp_path / "root"),
            "CODEX_TG_CLAUDE_ROOT": str(tmp_path / "claude"),
            "CODEX_TG_UPDATE_STATUS": str(tmp_path / "status.json"),
            "CODEX_TG_UPDATER_LOCK": str(tmp_path / "u.lock"),
            "CODEX_HOME": str(tmp_path / "codex-home"),
        }
    )
    assert env_paths.claude_dir == tmp_path / "claude"
    assert env_paths.update_status_path == tmp_path / "status.json"
    assert env_paths.updater_lock_path == tmp_path / "u.lock"
    assert env_paths.codex_home == tmp_path / "codex-home"

    # Codex/Claude manifest arch/platform lookups & errors
    sdk_w = WheelSpec("a.whl", "https://example.invalid/a.whl", "a" * 64, 10)
    codex_m = CodexComponentManifest("0.173.0", "0.173.0", sdk_w, {"x86_64": sdk_w})
    with pytest.raises(RuntimeError, match="missing Codex CLI wheel"):
        codex_m.wheel_for_arch("aarch64")

    c_asset = ClaudeAssetSpec("linux-x64", "x86_64", "linux-x64/claude", "https://example.invalid/c", "b" * 64, 10)
    claude_m = ClaudeComponentManifest("2.1.332", "https://example.invalid", {"linux-x64": c_asset}, {})
    assert claude_m.asset_for_arch("x86_64") == c_asset
    with pytest.raises(RuntimeError, match="missing Claude asset for architecture"):
        claude_m.asset_for_arch("aarch64")
    claude_m2 = ClaudeComponentManifest("2.1.332", "https://example.invalid", {}, {"x86_64": c_asset})
    assert claude_m2.asset_for_platform("linux-x64") == c_asset
    with pytest.raises(RuntimeError, match="missing Claude asset for platform"):
        claude_m2.asset_for_platform("linux-arm64")

    # probe.py: is_health_payload_ready, wait_healthy, current_version, read_command_output
    assert probe.is_health_payload_ready("bad", "3.0.0") is False
    assert probe.is_health_payload_ready({"gateway": "ok", "db": True, "version": "3.0.0", "engines": "bad"}, "3.0.0") is False
    assert probe.is_health_payload_ready({"gateway": "ok", "db": True, "version": "3.0.0", "codex_runtime": True}, "3.0.0") is True
    assert probe.current_version(env_paths) == "none"
    assert probe.read_command_output([sys.executable, "-c", "print('ok-probe')"]) == "ok-probe"

    # wait_healthy retry paths: inactive -> bad json -> healthy
    states = iter([False, True, True])
    responses = iter(["not-json", json.dumps({"gateway": "ok", "db": True, "version": "3.0.0", "engines": {"codex": {"healthy": True}}})])
    health = probe.wait_healthy(
        "3.0.0",
        health_port=17654,
        timeout_attempts=3,
        poll_interval=0.0,
        check_service_active=lambda: next(states),
        fetch_health=lambda _u: next(responses),
        sleeper=lambda _s: None,
    )
    assert health["version"] == "3.0.0"

    with pytest.raises(RuntimeError, match="service inactive"):
        probe.wait_healthy(
            "3.0.0",
            health_port=17654,
            timeout_attempts=1,
            check_service_active=lambda: False,
            sleeper=lambda _s: None,
        )

    # crypto.py edge cases
    with pytest.raises(ValueError, match="string"):
        crypto.validate_download_url(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="missing host"):
        crypto.validate_download_url("https:///only-path")
    with pytest.raises(ValueError, match="credentials"):
        crypto.validate_download_url("https://user:pass@example.invalid/a")

    # Non-Ed25519 (RSA) key rejected
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pub = tmp_path / "rsa.pub"
    rsa_pub.write_bytes(
        rsa_key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    with pytest.raises(RuntimeError, match="not Ed25519"):
        crypto.load_ed25519_public_key(rsa_pub)
    with pytest.raises(RuntimeError, match="failed to load"):
        crypto.load_ed25519_public_key(tmp_path / "missing.pub")

    priv, pub = _gen_ed25519_keypair(tmp_path)
    with pytest.raises(RuntimeError, match="invalid signature length"):
        crypto.verify_ed25519_bytes(pub, b"abc", b"short")
    with pytest.raises(RuntimeError, match="signed payload not found"):
        crypto.verify_ed25519_file(pub, tmp_path / "nope", tmp_path / "nope.sig")
    payload_p = tmp_path / "p.json"
    payload_p.write_bytes(b"{}")
    with pytest.raises(RuntimeError, match="signature file not found"):
        crypto.verify_ed25519_file(pub, payload_p, tmp_path / "nope.sig")
    bad_sig = tmp_path / "bad.sig"
    bad_sig.write_bytes(b"tiny")
    with pytest.raises(RuntimeError, match="invalid signature size"):
        crypto.verify_ed25519_file(pub, payload_p, bad_sig)

    with pytest.raises(RuntimeError, match="invalid expected SHA-256"):
        crypto.verify_sha256_and_size(payload_p, "not-a-sha")
    with pytest.raises(RuntimeError, match="invalid release manifest JSON"):
        crypto.parse_gateway_manifest(b"{bad")
    with pytest.raises(RuntimeError, match="root must be a JSON object"):
        crypto.parse_gateway_manifest(b"[]")
    with pytest.raises(RuntimeError, match="invalid release manifest size"):
        crypto.parse_gateway_manifest(
            json.dumps({"version": "3.0.0", "archive": "a.tar.gz", "sha256": "a" * 64, "size": True}).encode()
        )
    with pytest.raises(RuntimeError, match="unsupported format"):
        crypto.parse_components_manifest(json.dumps({"format": 2}).encode())
    with pytest.raises(RuntimeError, match="codex.version"):
        crypto.parse_components_manifest(
            json.dumps({"format": 1, "codex": {"version": "0.173.0", "cli_version": "0.174.0"}}).encode()
        )


def test_config_init_cli_and_workflow_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # config_init validation error branches
    with pytest.raises(ValueError, match="control characters"):
        config_init._quote_env_value("bad\nline")
    with pytest.raises(ValueError, match="解析失败"):
        config_init.render_and_merge_codex_config({"codex_config_template": "invalid = [toml"})
    with pytest.raises(ValueError, match="model_providers 必须是表对象"):
        config_init.render_and_merge_codex_config({"codex_config_template": 'model_providers = "oops"\n'})
    with pytest.raises(ValueError, match="解析失败"):
        config_init.render_and_merge_claude_settings({"claude_config_template": "{bad"})
    with pytest.raises(ValueError, match="根节点必须是对象"):
        config_init.render_and_merge_claude_settings({"claude_config_template": "[]"})
    with pytest.raises(ValueError, match="modelSettings 必须是对象"):
        config_init.render_and_merge_claude_settings({"claude_config_template": '{"modelSettings": []}'})
    with pytest.raises(ValueError, match="permissions 必须是对象"):
        config_init.render_and_merge_claude_settings({"claude_config_template": '{"permissions": "bad"}'})

    # Legacy modelSettings.effortLevel migration (cleans empty modelSettings instead of keeping {})
    merged_claude = json.loads(
        config_init.render_and_merge_claude_settings(
            {"claude_config_template": '{"modelSettings": {"effortLevel": "max"}}'}
        )
    )
    assert merged_claude["effortLevel"] == "max"
    assert "modelSettings" not in merged_claude

    # CLI main(): valid claim with --skip-state, plus failure redacting secrets
    claim_path = tmp_path / "claim.json"
    claim_data = {
        "telegram_bot_token": "123456789:ABCDEFGH_IJKLMNOPQRSTUVWX",
        "allowed_user_id": 1001,
        "allowed_chat_id": 2002,
        "api_key": "claim-codex-secret-1111",
        "base_url": "https://relay.example.invalid/v1",
        "claude_base_url": "https://claude.example.invalid",
        "claude_api_key": "claim-claude-secret-2222",
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
        "release_base_url": "https://releases.example.invalid",
        "gateway_version": "3.0.0",
    }
    claim_path.write_text(json.dumps(claim_data), encoding="utf-8")
    env_dest = tmp_path / "out.env"
    monkeypatch.setenv("CODEX_TG_TELEGRAM_API_BASE", "http://127.0.0.1:18080")
    rc = config_init.main(
        [
            "--claim",
            str(claim_path),
            "--root",
            str(tmp_path / "opt"),
            "--codex-home",
            str(tmp_path / "codex"),
            "--env-file",
            str(env_dest),
            "--release-public-key",
            str(tmp_path / "pub.pem"),
            "--config-public-key",
            str(tmp_path / "cfg.pub"),
            "--skip-state",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["codex_config_written"] is True
    env_text = env_dest.read_text(encoding="utf-8")
    assert "CODEX_TG_TELEGRAM_API_BASE" in env_text
    assert f"CODEX_TG_RELEASE_PUBLIC_KEY={tmp_path / 'pub.pem'}" in env_text
    assert f"CODEX_TG_CONFIG_PUBLIC_KEY={tmp_path / 'cfg.pub'}" in env_text

    # UpdaterPaths.from_env whitespace fallback for release/config public key vars
    fallback_paths = UpdaterPaths.from_env(
        {
            "CODEX_TG_RELEASE_PUBLIC_KEY": "   ",
            "CODEX_TG_CONFIG_PUBLIC_KEY": "   ",
        }
    )
    assert fallback_paths.release_public_key == Path("/etc/codex-tg-release.pub")
    assert fallback_paths.config_public_key == Path("/etc/codex-tg-config.pub")

    # Non-dict claim fails cleanly
    bad_claim = tmp_path / "bad_claim.json"
    bad_claim.write_text("[]", encoding="utf-8")
    assert config_init.main(["--claim", str(bad_claim)]) == 1
    assert "CONFIG_INIT_FAILED" in capsys.readouterr().err

    # _workflow_helpers: default_backup_for no db, default_verify_cli_wrapper invalid, rollback errors
    paths = UpdaterPaths(
        root=tmp_path / "opt2",
        release_public_key=tmp_path / "opt2-release.pub",
        config_public_key=tmp_path / "opt2-config.pub",
        service_unit=tmp_path / "opt2-codex-tg.service",
        update_unit=tmp_path / "opt2-codex-tg-update@.service",
        updater_bin=tmp_path / "opt2-codex-tg-updater",
        cli_wrapper=tmp_path / "opt2-local-bin" / "codex",
        codex_home=tmp_path / "ch2",
        env_file=env_dest,
    )
    wf_helpers.default_backup_for(paths, "test")  # no gateway.db -> no-op

    bad_wrapper = tmp_path / "bad-wrapper"
    bad_wrapper.write_text("#!/bin/sh\necho nope\n", encoding="utf-8")
    if os.name == "nt":
        with pytest.raises(RuntimeError, match="wrapper content invalid"):
            wf_helpers.default_verify_cli_wrapper(bad_wrapper, {}, paths.credentials_path)

    # fetch_signed_components_manifest optional 404 returns None; non-404 re-raises
    assert (
        wf_helpers.fetch_signed_components_manifest(
            "https://example.invalid/components.json",
            tmp_path / "pub.pem",
            tmp_path,
            lambda *_a: (_ for _ in ()).throw(RuntimeError("HTTP 404 Not Found")),
            allow_insecure=False,
            optional=True,
        )
        is None
    )
    with pytest.raises(RuntimeError, match="HTTP 500"):
        wf_helpers.fetch_signed_components_manifest(
            "https://example.invalid/components.json",
            tmp_path / "pub.pem",
            tmp_path,
            lambda *_a: (_ for _ in ()).throw(RuntimeError("HTTP 500")),
            allow_insecure=False,
            optional=True,
        )

    # Rollback helpers when rollback health check fails
    rel_old = tmp_path / "rel-old"
    rel_old.mkdir()
    with pytest.raises(RuntimeError, match="rollback health check also failed"):
        wf_helpers.rollback_gateway_switch(
            paths,
            final=tmp_path / "rel-new",
            displaced=None,
            old_target=rel_old,
            old_version="3.0.0",
            backups=(None, None, None, None),
            systemctl=lambda _a: 0,
            health_checker=lambda _v: (_ for _ in ()).throw(RuntimeError("still down")),
            original_exc=RuntimeError("switch failed"),
        )

    with pytest.raises(RuntimeError, match="旧版本健康检查失败"):
        wf_helpers.rollback_codex_switch(
            paths,
            release=tmp_path / "rel-cur",
            venv_backup=None,
            wrapper_backup=None,
            systemctl=lambda _a: 0,
            health_checker=lambda _v: (_ for _ in ()).throw(RuntimeError("unhealthy")),
            original_exc=RuntimeError("codex failed"),
        )

    claude_dir = tmp_path / "claude-rb"
    claude_dir.mkdir()
    with pytest.raises(RuntimeError, match="健康检查失败"):
        wf_helpers.rollback_claude_switch(
            paths,
            claude_root=claude_dir,
            old_target=None,
            systemctl=lambda _a: 0,
            health_checker=lambda _v: (_ for _ in ()).throw(RuntimeError("unhealthy")),
            original_exc=RuntimeError("claude failed"),
        )


@pytest.mark.parametrize("change", ["missing", "outside", "wrong_path_type", "wrong_pair_type", "prefix_match", "empty"])
def test_build_probe_requires_matching_managed_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    release = tmp_path / "release"
    python = release / ".venv/bin/python"
    binary = release / ".venv/bin/codex-cli"
    binary.parent.mkdir(parents=True)
    binary.touch()
    output: dict[str, Any] = {"sdk": "0.173.0", "runtime_package": "0.173.0", "runtime_version": "codex-cli 0.173.0",
                              "runtime_path": str(binary), "paired": True}
    if change == "missing":
        output.pop("runtime_path")
    elif change == "outside":
        external = tmp_path / "codex-cli"
        external.touch()
        output["runtime_path"] = str(external)
    elif change == "wrong_path_type":
        output["runtime_path"] = None
    elif change == "wrong_pair_type":
        output["paired"] = "true"
    elif change == "prefix_match":
        output["runtime_version"] += "-test"
    else:
        output.update(sdk="", runtime_package="", runtime_version="")
    monkeypatch.setattr(runtime, "run_checked", lambda *_args, **_kwargs: json.dumps(output))
    with pytest.raises(RuntimeError, match="UNMANAGED_CODEX_RUNTIME|not executable"):
        runtime.verify_codex_components(python, release, {})
