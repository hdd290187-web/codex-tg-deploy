"""Focused unit tests covering edge paths in the split component_sync package."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from codex_deploy.config import Settings
from codex_deploy.services import component_sync as cs_mod
from codex_deploy.services.component_sync import (
    CLAUDE_BASELINE_VERSION,
    CODEX_BASELINE_VERSION,
    ClaudeBinaryAsset,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    ComponentSyncEngine,
    HttpUpstreamFetcher,
    IsolatedSandboxVerifier,
    WheelAsset,
    _exclusive_file_lock,
    _extract_wheel_asset,
    _host_arch,
    _isolated_subprocess_env,
    _read_and_verify_manifest,
    _select_cli_wheels,
    _select_sdk_wheel,
    check_claude_manifest,
    check_claude_v3_settings,
    check_codex_manifest,
    sign_and_publish_manifest,
    verify_and_restore_archive,
    verify_claude_cli_binary,
)
from codex_deploy.services.component_sync import (
    models as cs_models,
)
from codex_deploy.services.component_sync import (
    sandbox as cs_sandbox,
)
from codex_deploy.services.component_sync import (
    signing as cs_signing,
)
from codex_deploy.services.component_sync import (
    upstream as cs_upstream,
)

from .conftest import (
    KeyMaterial,
    OsProxy,
    StaticSandboxVerifier,
    StaticUpstreamFetcher,
    create_fake_claude_cli,
    login_and_get_csrf,
    make_component_candidate,
    write_ed25519_pair,
)


def _whl(filename: str, seed: str, **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "filename": filename,
        "packagetype": "bdist_wheel",
        "yanked": False,
        "url": f"https://files.pythonhosted.org/packages/{filename}",
        "digests": {"sha256": hashlib.sha256(seed.encode()).hexdigest()},
        "size": 1024,
    }
    data.update(extra)
    return data


def test_models_arch_env_and_package_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _host_arch branches, POSIX _isolated_subprocess_env, and resolve_package_attr."""
    monkeypatch.setattr(cs_models.platform, "machine", lambda: "AMD64")
    assert _host_arch() == "x86_64"
    monkeypatch.setattr(cs_models.platform, "machine", lambda: "arm64")
    assert _host_arch() == "aarch64"
    monkeypatch.setattr(cs_models.platform, "machine", lambda: "riscv64")
    assert _host_arch() == "riscv64"

    monkeypatch.setattr(cs_models, "os", OsProxy(name="posix"))
    posix_env = _isolated_subprocess_env(tmp_path / "sb-posix")
    assert posix_env["PYTHONNOUSERSITE"] == "1"
    assert "SYSTEMROOT" not in posix_env

    monkeypatch.setattr(cs_models, "os", OsProxy(name="nt"))
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    nt_env = _isolated_subprocess_env(tmp_path / "sb-nt")
    assert nt_env["SYSTEMROOT"] == r"C:\Windows"
    assert "WINDIR" not in nt_env

    # Fallback when parent package is absent from sys.modules.
    sentinel = object()
    monkeypatch.delitem(sys.modules, cs_models.__package__ or "", raising=False)
    assert cs_models.resolve_package_attr("nonexistent", sentinel) is sentinel


def test_upstream_wheel_selection_and_error_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover wheel filter edge cases, owned httpx client, and invalid upstream payloads."""
    assert _extract_wheel_asset(_whl("bad.tar.gz", "x", packagetype="sdist"), "any") is None
    assert _extract_wheel_asset(_whl("bad.whl", "x", url="http://insecure.invalid/a.whl"), "any") is None
    assert _extract_wheel_asset(_whl("bad.whl", "x", digests={"sha256": "short"}), "any") is None

    # _select_sdk_wheel ignores non-dicts and falls back to non-none-any wheel.
    fallback = _select_sdk_wheel(["not-a-dict", _whl("openai_codex-0.173.0-cp312-linux.whl", "fb")])
    assert fallback is not None and fallback.filename.endswith("cp312-linux.whl")

    # _select_cli_wheels ignores non-dicts and skips invalid sha/url entries until a valid match.
    cli = _select_cli_wheels(
        [
            "skip-me",
            _whl("openai_codex_cli_bin-0.173.0-manylinux_x86_64.whl", "bad", url="http://plain/a.whl"),
            _whl("openai_codex_cli_bin-0.173.0-manylinux_x86_64.whl", "good-x64"),
            _whl("openai_codex_cli_bin-0.173.0-manylinux_x86_64.whl", "dup-x64"),
            _whl("openai_codex_cli_bin-0.173.0-manylinux_aarch64.whl", "bad-arm", digests={}),
            _whl("openai_codex_cli_bin-0.173.0-manylinux_aarch64.whl", "good-arm"),
            _whl("openai_codex_cli_bin-0.173.0-manylinux_riscv64.whl", "ignored-arch"),
        ]
    )
    assert set(cli) == {"x86_64", "aarch64"}

    # Owned httpx.Client context manager path when client=None.
    created_clients: list[bool] = []
    real_client_cls = httpx.Client

    def fake_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        created_clients.append(True)
        return real_client_cls(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=["not-an-object"]))
        )

    monkeypatch.setattr(cs_upstream.httpx, "Client", fake_client_factory)
    with pytest.raises(RuntimeError, match="is not a JSON object"):
        HttpUpstreamFetcher().fetch_latest()
    assert created_clients == [True]
    monkeypatch.undo()

    # Error payloads for Codex pinned/unpinned and Claude manifest/non-HTTPS base.
    def make_client(handler: Any) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    # Pinned Codex with non-list urls.
    with (
        make_client(lambda _r: httpx.Response(200, json={"urls": "bad"})) as c,
        pytest.raises(RuntimeError, match="missing wheel metadata"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest(codex_version="0.173.0")

    # Pinned Codex where cli-bin returns non-dict or non-list urls -> incomplete pairing.
    def cli_bad_shape(req: httpx.Request) -> httpx.Response:
        if "openai-codex/" in str(req.url):
            return httpx.Response(200, json={"urls": [_whl("openai_codex-0.173.0-py3-none-any.whl", "s")]})
        return httpx.Response(200, json=["not-a-dict"])

    with (
        make_client(cli_bad_shape) as c,
        pytest.raises(RuntimeError, match="complete paired x86_64/aarch64"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest(codex_version="0.173.0")

    def cli_bad_urls(req: httpx.Request) -> httpx.Response:
        if "openai-codex/" in str(req.url):
            return httpx.Response(200, json={"urls": [_whl("openai_codex-0.173.0-py3-none-any.whl", "s")]})
        return httpx.Response(200, json={"urls": "not-a-list"})

    with (
        make_client(cli_bad_urls) as c,
        pytest.raises(RuntimeError, match="complete paired x86_64/aarch64"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest(codex_version="0.173.0")

    # _resolve_codex_version returns None when SDK wheel cannot be selected.
    with make_client(lambda _r: httpx.Response(404)) as c:
        assert HttpUpstreamFetcher(client=c)._resolve_codex_version(c, "0.173.0", []) is None

    # Unpinned PyPI missing releases map.
    with (
        make_client(lambda _r: httpx.Response(200, json={"releases": "bad"})) as c,
        pytest.raises(RuntimeError, match="missing releases map"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest()

    # Unpinned PyPI where all candidate versions fail cli-bin pairing.
    def all_skipped(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/openai-codex/json"):
            return httpx.Response(
                200,
                json={"releases": {"0.173.0": [_whl("openai_codex-0.173.0-py3-none-any.whl", "s")]}},
            )
        return httpx.Response(404)

    with (
        make_client(all_skipped) as c,
        pytest.raises(RuntimeError, match="checked: 0.173.0"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest()

    # Claude manifest missing platforms object and non-HTTPS claude_base.
    sha = hashlib.sha256(b"bin").hexdigest()

    def claude_missing_platforms(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "openai-codex/" in u:
            return httpx.Response(200, json={"urls": [_whl("openai_codex-0.173.0-py3-none-any.whl", "s")]})
        if "openai-codex-cli-bin/" in u:
            return httpx.Response(
                200,
                json={
                    "urls": [
                        _whl("openai_codex_cli_bin-0.173.0-manylinux_x86_64.whl", "x"),
                        _whl("openai_codex_cli_bin-0.173.0-manylinux_aarch64.whl", "a"),
                    ]
                },
            )
        return httpx.Response(200, json={"platforms": "not-a-dict"})

    with (
        make_client(claude_missing_platforms) as c,
        pytest.raises(RuntimeError, match="missing platforms object"),
    ):
        HttpUpstreamFetcher(client=c).fetch_latest(codex_version="0.173.0", claude_version="2.1.332")

    def claude_plain_http(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "openai-codex/" in u:
            return httpx.Response(200, json={"urls": [_whl("openai_codex-0.173.0-py3-none-any.whl", "s")]})
        if "openai-codex-cli-bin/" in u:
            return httpx.Response(
                200,
                json={
                    "urls": [
                        _whl("openai_codex_cli_bin-0.173.0-manylinux_x86_64.whl", "x"),
                        _whl("openai_codex_cli_bin-0.173.0-manylinux_aarch64.whl", "a"),
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "platforms": {
                    "linux-x64": {"checksum": sha, "size": 10},
                    "linux-arm64": {"checksum": sha, "size": 10},
                }
            },
        )

    with (
        make_client(claude_plain_http) as c,
        pytest.raises(RuntimeError, match="not HTTPS"),
    ):
        HttpUpstreamFetcher(
            claude_base="http://insecure.invalid/claude",
            client=c,
        ).fetch_latest(codex_version="0.173.0", claude_version="2.1.332")


def test_probes_claude_binary_and_manifest_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover every failure branch in verify_claude_cli_binary and manifest/settings checks."""
    # Missing binary file.
    missing = verify_claude_cli_binary(tmp_path / "does-not-exist", "2.1.332")
    assert not missing.passed and "不存在" in missing.detail

    good_bin = create_fake_claude_cli(tmp_path / "good", "2.1.332")
    good_bytes = good_bin.read_bytes()
    good_sha = hashlib.sha256(good_bytes).hexdigest()

    # Exact SHA-256 + size match succeeds.
    ok_check = verify_claude_cli_binary(
        good_bin,
        "2.1.332",
        expected_sha256=good_sha,
        expected_size=len(good_bytes),
    )
    assert ok_check.passed

    # Size mismatch fails before running subprocess.
    bad_size = verify_claude_cli_binary(good_bin, "2.1.332", expected_size=len(good_bytes) + 1)
    assert not bad_size.passed and "大小不匹配" in bad_size.detail

    # Version mismatch fails.
    wrong_ver = verify_claude_cli_binary(good_bin, "9.9.9")
    assert not wrong_ver.passed and "--version 不匹配" in wrong_ver.detail

    # --version timeout & --help OSError / non-zero exit code.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["claude"], 1)),
    )
    ver_timeout = verify_claude_cli_binary(good_bin, "2.1.332")
    assert not ver_timeout.passed and "--version 执行失败" in ver_timeout.detail

    calls = {"n": 0}

    def help_os_error(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="2.1.332 (Claude Code)\n", stderr="")
        raise OSError("exec error")

    monkeypatch.setattr(subprocess, "run", help_os_error)
    help_err = verify_claude_cli_binary(good_bin, "2.1.332")
    assert not help_err.passed and "--help 执行失败" in help_err.detail

    calls["n"] = 0

    def help_nonzero(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout="2.1.332 (Claude Code)\n", stderr="")
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="broken")

    monkeypatch.setattr(subprocess, "run", help_nonzero)
    help_rc = verify_claude_cli_binary(good_bin, "2.1.332")
    assert not help_rc.passed and "退出码异常" in help_rc.detail
    monkeypatch.undo()

    # check_codex_manifest error branches.
    bad_codex = CodexReleaseCandidate(
        version="bad-sdk",
        cli_version="bad-cli",
        sdk_wheel=WheelAsset("a.whl", "http://plain/a.whl", "short", 10),
        cli_wheels={
            "x86_64": WheelAsset("x.whl", "http://plain/x.whl", "short", 10, "x86_64"),
        },
    )
    codex_res = check_codex_manifest(bad_codex)
    assert not codex_res.passed
    for expected_substr in ("SDK 版本非法", "CLI 版本非法", "版本不一致", "SDK wheel", "x86_64", "缺少 aarch64"):
        assert expected_substr in codex_res.detail

    # check_claude_manifest error branches.
    bad_claude = ClaudeReleaseCandidate(
        version="invalid",
        base_url="http://plain",
        assets={
            "linux-x64": ClaudeBinaryAsset("linux-x64", "x86_64", "linux-x64/claude", "http://plain/c", "bad", 0),
        },
    )
    claude_res = check_claude_manifest(bad_claude)
    assert not claude_res.passed
    for expected_substr in ("Claude 版本非法", "URL 非 HTTPS", "SHA-256 无效", "size 无效", "缺少 linux-arm64"):
        assert expected_substr in claude_res.detail

    # check_claude_v3_settings failure branch via package-level monkeypatch.
    fake_defaults = types.SimpleNamespace(
        render_claude_settings=lambda: json.dumps({"permissions": {"defaultMode": "default"}}),
        validate_claude_settings=lambda sample: (
            ["max unsupported"] if sample.get("effortLevel") == "max" else []
        ),
    )
    monkeypatch.setattr(cs_mod, "_import_gateway_config_modules", lambda: (fake_defaults, None))
    cfg_res = check_claude_v3_settings()
    assert not cfg_res.passed
    assert "dontAsk" in cfg_res.detail
    assert "effort=max" in cfg_res.detail


def test_sandbox_isolated_venv_and_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover IsolatedSandboxVerifier download limits, venv setup, probe/CLI failures, and Claude download."""
    cand = make_component_candidate(CODEX_BASELINE_VERSION, CLAUDE_BASELINE_VERSION)

    # Download exceeding MAX_DOWNLOAD_BYTES + owned httpx.Client path.
    monkeypatch.setattr(cs_sandbox, "MAX_DOWNLOAD_BYTES", 8)
    real_client_cls = httpx.Client
    monkeypatch.setattr(
        cs_sandbox.httpx,
        "Client",
        lambda *_a, **_kw: real_client_cls(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"0123456789abcdef"))
        ),
    )
    verifier_owned = IsolatedSandboxVerifier()
    with pytest.raises(RuntimeError, match="exceeds 512 MiB limit"):
        verifier_owned._download_verified(
            "https://files.pythonhosted.org/packages/big", tmp_path / "big.bin", hashlib.sha256(b"x").hexdigest()
        )
    monkeypatch.undo()

    # _local_codex_matches False when shortcut disabled or subprocess fails.
    verifier_no_shortcut = IsolatedSandboxVerifier(allow_local_codex_shortcut=False)
    assert verifier_no_shortcut._local_codex_matches("0.173.0", {}) is False

    verifier_shortcut = IsolatedSandboxVerifier(allow_local_codex_shortcut=True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no python")),
    )
    assert verifier_shortcut._local_codex_matches("0.173.0", {}) is False
    monkeypatch.undo()

    # _prepare_codex_sandbox_python full isolated venv path (POSIX wheel + NT fallback + pip error).
    downloaded: list[str] = []

    def fake_download(url: str, target: Path, _sha: str, _size: int | None = None) -> None:
        downloaded.append(url)
        target.write_bytes(b"wheel")

    verifier_venv = IsolatedSandboxVerifier(allow_local_codex_shortcut=False)
    monkeypatch.setattr(verifier_venv, "_download_verified", fake_download)
    monkeypatch.setattr(cs_mod, "_host_arch", lambda: "x86_64")

    # POSIX path installs both downloaded sdk + cli wheel.
    pip_cmds: list[list[str]] = []

    def fake_run_ok(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        pip_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(cs_sandbox, "os", OsProxy(name="posix"))
    monkeypatch.setattr(subprocess, "run", fake_run_ok)
    py_posix = verifier_venv._prepare_codex_sandbox_python(cand.codex, tmp_path / "sb1", {})
    assert py_posix.as_posix().endswith("codex-venv/bin/python")
    assert len(downloaded) == 2

    # Windows path falls back to package spec for cli-bin and raises on pip failure.
    downloaded.clear()

    def fake_run_pip_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "pip" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pip boom sk-pip-secret-99999")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(cs_sandbox, "os", OsProxy(name="nt"))
    monkeypatch.setattr(subprocess, "run", fake_run_pip_fail)
    with pytest.raises(RuntimeError, match="隔离 venv 安装 Codex 失败") as exc_info:
        verifier_venv._prepare_codex_sandbox_python(cand.codex, tmp_path / "sb2", {})
    assert "sk-pip-secret-99999" not in str(exc_info.value)
    monkeypatch.undo()

    # _run_codex_sandbox_checks failure branches:
    # 1) _prepare_codex_sandbox_python raises.
    env = _isolated_subprocess_env(tmp_path / "sb-fail")
    monkeypatch.setattr(
        verifier_venv,
        "_prepare_codex_sandbox_python",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("venv broken")),
    )
    prep_fail = verifier_venv._run_codex_sandbox_checks(cand.codex, tmp_path / "sb-fail", env)
    assert len(prep_fail) == 2 and not prep_fail[0].passed and not prep_fail[1].passed
    monkeypatch.undo()

    # 2) probe fails non-zero + bundled_codex_path fails.
    monkeypatch.setattr(verifier_venv, "_prepare_codex_sandbox_python", lambda *_a: Path(sys.executable))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="probe fail"),
    )
    res_fail = verifier_venv._run_codex_sandbox_checks(cand.codex, tmp_path / "sb-fail2", env)
    assert not res_fail[0].passed and "协议符号校验失败" in res_fail[0].detail
    assert not res_fail[1].passed and "Codex CLI 冒烟失败" in res_fail[1].detail

    # 3) probe times out + codex --version mismatches + audit_codex returns non-normal state.
    seq = {"i": 0}

    def run_seq(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seq["i"] += 1
        if seq["i"] == 1:
            raise subprocess.TimeoutExpired(cmd, 1)
        if seq["i"] == 2:
            return subprocess.CompletedProcess(cmd, 0, stdout="/fake/codex\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 0.0.1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run_seq)
    res_ver_bad = verifier_venv._run_codex_sandbox_checks(cand.codex, tmp_path / "sb-fail3", env)
    assert not res_ver_bad[0].passed and "符号探测异常" in res_ver_bad[0].detail
    assert not res_ver_bad[1].passed and "--version 不匹配" in res_ver_bad[1].detail

    seq["i"] = 0

    def run_audit_bad(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seq["i"] += 1
        if seq["i"] == 1:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")
        if seq["i"] == 2:
            return subprocess.CompletedProcess(cmd, 0, stdout="/fake/codex\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"codex-cli {CODEX_BASELINE_VERSION}\n", stderr="")

    fake_defaults = types.SimpleNamespace(render_codex_config=lambda: 'model = "gpt-6.2-sol"\n')
    fake_audit = types.SimpleNamespace(
        audit_codex=lambda *_a, **_kw: types.SimpleNamespace(state="异常", detail="bad key")
    )
    monkeypatch.setattr(subprocess, "run", run_audit_bad)
    monkeypatch.setattr(cs_mod, "_import_gateway_config_modules", lambda: (fake_defaults, fake_audit))
    res_audit = verifier_venv._run_codex_sandbox_checks(cand.codex, tmp_path / "sb-fail4", env)
    assert res_audit[0].passed
    assert not res_audit[1].passed and "配置自检异常" in res_audit[1].detail
    monkeypatch.undo()

    # _run_claude_cli_smoke without override: missing platform, download error, and happy download.
    cand_no_arm = ClaudeReleaseCandidate(version="2.1.332", base_url="https://example.invalid", assets={})
    monkeypatch.setattr(cs_mod, "_host_arch", lambda: "aarch64")
    miss_plat = IsolatedSandboxVerifier()._run_claude_cli_smoke(cand_no_arm, tmp_path / "cl1")
    assert not miss_plat.passed and "缺少当前宿主机平台资产" in miss_plat.detail

    fake_claude_bytes = b"#!/bin/sh\necho fake\n"
    fake_claude_sha = hashlib.sha256(fake_claude_bytes).hexdigest()
    cand_dl = ClaudeReleaseCandidate(
        version="2.1.332",
        base_url="https://example.invalid",
        assets={
            "linux-arm64": ClaudeBinaryAsset(
                platform="linux-arm64",
                arch="aarch64",
                file="linux-arm64/claude",
                url="https://downloads.claude.ai/claude-code-releases/2.1.332/linux-x64/claude",
                sha256=fake_claude_sha,
                size=len(fake_claude_bytes),
            )
        },
    )

    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500))) as fail_c:
        dl_fail = IsolatedSandboxVerifier(claude_download_client=fail_c)._run_claude_cli_smoke(
            cand_dl, tmp_path / "cl2"
        )
        assert not dl_fail.passed and "下载或校验 Claude 二进制失败" in dl_fail.detail

    chmod_seen: list[int] = []
    monkeypatch.setattr(
        cs_sandbox,
        "os",
        OsProxy(name="posix", chmod=lambda _p, m: chmod_seen.append(m)),
    )
    monkeypatch.setattr(
        cs_mod,
        "verify_claude_cli_binary",
        lambda _p, ver, **_kw: cs_mod.VerificationCheck("claude_cli_smoke", True, f"ok {ver}", 1),
    )
    sb_cl3 = tmp_path / "cl3"
    sb_cl3.mkdir()
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=fake_claude_bytes))) as ok_c:
        dl_ok = IsolatedSandboxVerifier(claude_download_client=ok_c)._run_claude_cli_smoke(cand_dl, sb_cl3)
        assert dl_ok.passed and chmod_seen == [0o755]
    monkeypatch.undo()

    # verify() short-circuits downstream checks when both manifests fail.
    invalid_cand = ComponentCandidate(
        codex=CodexReleaseCandidate("bad", "bad", WheelAsset("a.whl", "http://x", "bad", 1), {}),
        claude=ClaudeReleaseCandidate("bad", "http://x", {}),
    )
    report = IsolatedSandboxVerifier().verify(invalid_cand)
    assert not report.passed
    assert any(c.name == "codex_sdk_protocol_symbols" and "跳过" in c.detail for c in report.checks)
    assert any(c.name == "claude_cli_smoke" and "跳过" in c.detail for c in report.checks)


def test_signing_lock_facade_and_engine_edge_paths(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover manifest parse/sig edges, POSIX flock, signing mismatch, rollback & queue edge paths."""
    rel_dir = tmp_path / "rel-edge"
    rel_dir.mkdir()
    # Missing sig file -> signature_valid=False; non-dict JSON -> manifest=None; invalid JSON -> manifest=None.
    (rel_dir / "components.json").write_text("[1, 2, 3]", encoding="utf-8")
    res_list = _read_and_verify_manifest(rel_dir, key_material.release_public)
    assert res_list["present"] is True and res_list["signature_valid"] is False and res_list["manifest"] is None

    (rel_dir / "components.json").write_bytes(b"\xff\xfe{not-json")
    res_bad = _read_and_verify_manifest(rel_dir, key_material.release_public)
    assert res_bad["present"] is True and res_bad["signature_valid"] is False and res_bad["manifest"] is None

    # POSIX fcntl.flock branch in _exclusive_file_lock.
    flock_ops: list[int] = []
    fake_fcntl = types.SimpleNamespace(
        LOCK_EX=2,
        LOCK_UN=8,
        flock=lambda _fd, op: flock_ops.append(op),
    )
    monkeypatch.setattr(cs_signing, "os", OsProxy(name="posix"))
    monkeypatch.setattr(cs_signing.importlib, "import_module", lambda name: fake_fcntl if name == "fcntl" else None)
    with _exclusive_file_lock(tmp_path / "posix.lock"):
        pass
    assert flock_ops == [2, 8]
    monkeypatch.undo()

    # Mismatched private/public key pair fails self-verification.
    other_priv, _other_pub = write_ed25519_pair(tmp_path / "other-keys", "other")
    cand = make_component_candidate(CODEX_BASELINE_VERSION, CLAUDE_BASELINE_VERSION)
    with pytest.raises(RuntimeError, match="self-verification failed"):
        sign_and_publish_manifest(
            release_id="r-mismatch",
            candidate=cand,
            release_dir=rel_dir,
            history_dir=rel_dir / "history",
            private_key_path=other_priv,
            public_key_path=key_material.release_public,
        )

    # verify_and_restore_archive: path traversal, missing archive, mismatched release_id.
    with pytest.raises(RuntimeError, match="路径越界"):
        verify_and_restore_archive(
            release_id="r1",
            archive_path="../escape.json",
            expected_sha256="0" * 64,
            release_dir=rel_dir,
            public_key_path=key_material.release_public,
        )
    with pytest.raises(RuntimeError, match="文件缺失"):
        verify_and_restore_archive(
            release_id="r1",
            archive_path="history/missing.json",
            expected_sha256="0" * 64,
            release_dir=rel_dir,
            public_key_path=key_material.release_public,
        )

    # Publish valid release, then try restoring it under a different release_id.
    _mb, msha, _sig, arch_rel = sign_and_publish_manifest(
        release_id="r-real",
        candidate=cand,
        release_dir=rel_dir,
        history_dir=rel_dir / "history",
        private_key_path=key_material.release_private,
        public_key_path=key_material.release_public,
    )
    with pytest.raises(RuntimeError, match="release_id 不一致"):
        verify_and_restore_archive(
            release_id="r-other",
            archive_path=arch_rel,
            expected_sha256=msha,
            release_dir=rel_dir,
            public_key_path=key_material.release_public,
        )

    # Facade rollback validation errors (blank release_id & record without archive_path) + HTTP 400.
    db = center_client.app.state.db
    facade = center_client.app.state.component_sync
    with pytest.raises(ValueError, match="release_id 不能为空"):
        facade.request_rollback("   ")

    db.upsert_component_release(
        release_id="no-archive-rel",
        codex_version="0.173.0",
        codex_cli_version="0.173.0",
        claude_version="2.1.332",
        manifest_json="{}",
        manifest_sha256="a" * 64,
        signature_b64="AAAA",
        archive_path="",
        status="ARCHIVED",
        source="test",
        verification_summary="test",
        created_at=1,
        activated_at=None,
    )
    csrf = login_and_get_csrf(center_client)
    resp_400 = center_client.post(
        "/codex-deploy/api/components/rollback",
        json={"release_id": "no-archive-rel"},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp_400.status_code == 400

    # Engine _is_already_live negative structural branches.
    engine = ComponentSyncEngine(
        db=db,
        release_dir=center_settings.release_dir,
        private_key_path=key_material.release_private,
        public_key_path=key_material.release_public,
        upstream_fetcher=StaticUpstreamFetcher(cand),
        sandbox_verifier=StaticSandboxVerifier(),
    )
    for fake_manifest in (
        None,
        {"codex": "bad", "claude": {}},
        {"codex": {"version": CODEX_BASELINE_VERSION, "cli_version": CODEX_BASELINE_VERSION, "sdk": {"sha256": "0" * 64}}, "claude": {"version": CLAUDE_BASELINE_VERSION}},
        {"codex": {"version": CODEX_BASELINE_VERSION, "cli_version": CODEX_BASELINE_VERSION, "sdk": {"sha256": cand.codex.sdk_wheel.sha256}, "cli_bin": {"wheels": "bad"}}, "claude": {"version": CLAUDE_BASELINE_VERSION}},
        {"codex": {"version": CODEX_BASELINE_VERSION, "cli_version": CODEX_BASELINE_VERSION, "sdk": {"sha256": cand.codex.sdk_wheel.sha256}, "cli_bin": {"wheels": {"x86_64": {"sha256": "0" * 64}}}}, "claude": {"version": CLAUDE_BASELINE_VERSION}},
        {"codex": cand.codex.to_manifest_dict(), "claude": {"version": CLAUDE_BASELINE_VERSION, "platforms": "bad"}},
        {"release_id": "mismatch-db-id", "codex": cand.codex.to_manifest_dict(), "claude": cand.claude.to_manifest_dict()},
    ):
        monkeypatch.setattr(
            cs_mod,
            "_read_and_verify_manifest",
            lambda _rd, _pk, m=fake_manifest: {
                "present": True,
                "signature_valid": True,
                "manifest": m,
                "sha256": "a" * 64,
            },
        )
        assert engine._is_already_live(cand) is None
    monkeypatch.undo()

    # Engine run_check_job signing failure path -> FAILED status.
    bad_key_engine = ComponentSyncEngine(
        db=db,
        release_dir=center_settings.release_dir,
        private_key_path=other_priv,
        public_key_path=key_material.release_public,
        upstream_fetcher=StaticUpstreamFetcher(cand),
        sandbox_verifier=StaticSandboxVerifier(),
    )
    sign_fail = bad_key_engine.run_check_job(requested_by="test")
    assert sign_fail.status == "FAILED" and "签名发布组件清单失败" in sign_fail.summary

    # Engine run_rollback_job for nonexistent release -> FAILED status.
    rb_missing = engine.run_rollback_job("missing-release-id", requested_by="test")
    assert rb_missing.status == "FAILED" and "未找到组件快照" in rb_missing.summary

    # process_pending_jobs draining queued check job (created via web API) and check_if_empty=True.
    check_resp = center_client.post(
        "/codex-deploy/api/components/check",
        headers={"X-CSRF-Token": csrf},
    )
    assert check_resp.status_code == 200
    drained = engine.process_pending_jobs()
    assert len(drained) == 1 and drained[0].status == "SUCCEEDED"

    empty_checked = engine.process_pending_jobs(check_if_empty=True, requested_by="timer")
    assert len(empty_checked) == 1 and empty_checked[0].status == "NO_UPDATE"
