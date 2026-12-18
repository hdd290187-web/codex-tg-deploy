"""Isolated zero-API-key temporary-environment compatibility verifier."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from ...security import redact
from .models import (
    MAX_DOWNLOAD_BYTES,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    VerificationCheck,
    VerificationReport,
    _host_arch,
    _import_gateway_config_modules,
    _is_valid_https_url,
    _isolated_subprocess_env,
    resolve_package_attr,
)
from .probes import (
    build_codex_probe_script,
    check_claude_manifest,
    check_claude_v3_settings,
    check_codex_manifest,
    verify_claude_cli_binary,
)


class IsolatedSandboxVerifier:
    """Zero-API-key isolated temporary-environment compatibility verifier."""

    def __init__(
        self,
        *,
        python_executable: Path | None = None,
        allow_local_codex_shortcut: bool = True,
        claude_download_client: httpx.Client | None = None,
        claude_binary_override: Path | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        self.python_executable = python_executable or Path(sys.executable)
        self.allow_local_codex_shortcut = allow_local_codex_shortcut
        self._claude_client = claude_download_client
        self.claude_binary_override = claude_binary_override
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _check_codex_manifest(candidate: CodexReleaseCandidate) -> VerificationCheck:
        return check_codex_manifest(candidate)

    @staticmethod
    def _check_claude_manifest(candidate: ClaudeReleaseCandidate) -> VerificationCheck:
        return check_claude_manifest(candidate)

    @staticmethod
    def _check_claude_v3_settings() -> VerificationCheck:
        return check_claude_v3_settings()

    def _download_verified(
        self,
        url: str,
        target: Path,
        expected_sha256: str,
        expected_size: int | None = None,
    ) -> None:
        if not _is_valid_https_url(url):
            raise RuntimeError("Untrusted component download origin")
        client = self._claude_client
        own_client = client is None
        if client is None:
            client = httpx.Client(
                timeout=httpx.Timeout(120.0, connect=15.0),
                follow_redirects=False,
                trust_env=False,
                headers={"User-Agent": "codex-tg-deploy/3.0"},
            )
        try:
            hasher = hashlib.sha256()
            total = 0
            with client.stream("GET", url, follow_redirects=False) as resp:
                resp.raise_for_status()
                with target.open("wb") as output:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError("downloaded artifact exceeds 512 MiB limit")
                        hasher.update(chunk)
                        output.write(chunk)
            if hasher.hexdigest() != expected_sha256.lower():
                raise RuntimeError(f"SHA-256 mismatch downloading {target.name}")
            if expected_size is not None and expected_size > 0 and total != expected_size:
                raise RuntimeError(f"size mismatch downloading {target.name}: {total} != {expected_size}")
        finally:
            if own_client:
                client.close()

    def _local_codex_matches(self, expected_version: str, env: dict[str, str]) -> bool:
        if not self.allow_local_codex_shortcut:
            return False
        code = (
            "import importlib.metadata as md, sys; "
            "raise SystemExit(0 if md.version('openai-codex') == sys.argv[1] "
            "and md.version('openai-codex-cli-bin') == sys.argv[1] else 1)"
        )
        try:
            proc = subprocess.run(
                [str(self.python_executable), "-c", code, expected_version],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _prepare_codex_sandbox_python(
        self,
        candidate: CodexReleaseCandidate,
        sandbox_dir: Path,
        env: dict[str, str],
    ) -> Path:
        if self._local_codex_matches(candidate.version, env):
            return self.python_executable

        venv_dir = sandbox_dir / "codex-venv"
        subprocess.run(
            [str(self.python_executable), "-m", "venv", str(venv_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            check=True,
        )
        venv_python = (
            venv_dir / "Scripts" / "python.exe"
            if os.name == "nt"
            else venv_dir / "bin" / "python"
        )
        wheels_dir = sandbox_dir / "wheels"
        wheels_dir.mkdir(parents=True, exist_ok=True)

        sdk_path = wheels_dir / Path(candidate.sdk_wheel.filename).name
        self._download_verified(
            candidate.sdk_wheel.url,
            sdk_path,
            candidate.sdk_wheel.sha256,
            candidate.sdk_wheel.size or None,
        )
        host_arch_fn = resolve_package_attr("_host_arch", _host_arch)
        host_arch = host_arch_fn()
        cli_wheel = candidate.cli_wheels.get(host_arch)
        install_targets: list[str] = [str(sdk_path)]
        if cli_wheel is not None and os.name != "nt":
            cli_path = wheels_dir / Path(cli_wheel.filename).name
            self._download_verified(cli_wheel.url, cli_path, cli_wheel.sha256, cli_wheel.size or None)
            install_targets.append(str(cli_path))
        else:
            install_targets.append(f"openai-codex-cli-bin=={candidate.cli_version}")

        proc = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", *install_targets],
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            env=env,
        )
        if proc.returncode != 0:
            detail = redact((proc.stderr or proc.stdout).strip()[-600:])
            raise RuntimeError(f"隔离 venv 安装 Codex 失败：{detail}")
        return venv_python

    def _run_codex_sandbox_checks(
        self,
        candidate: CodexReleaseCandidate,
        sandbox_dir: Path,
        env: dict[str, str],
    ) -> list[VerificationCheck]:
        start_sym = time.monotonic()
        try:
            sandbox_python = self._prepare_codex_sandbox_python(candidate, sandbox_dir, env)
        except Exception as exc:
            elapsed = int((time.monotonic() - start_sym) * 1000)
            msg = redact(f"准备隔离 Codex 沙箱失败：{exc}")
            return [
                VerificationCheck("codex_sdk_protocol_symbols", False, msg, elapsed),
                VerificationCheck("codex_cli_and_config_smoke", False, "跳过：Codex 沙箱未就绪", 0),
            ]

        probe_script_fn = resolve_package_attr("build_codex_probe_script", build_codex_probe_script)
        probe_script = probe_script_fn(candidate.version)
        try:
            probe_proc = subprocess.run(
                [str(sandbox_python), "-c", probe_script],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            elapsed_sym = int((time.monotonic() - start_sym) * 1000)
            if probe_proc.returncode == 0:
                sym_check = VerificationCheck(
                    "codex_sdk_protocol_symbols",
                    True,
                    f"openai-codex {candidate.version} 核心 SDK/Goal/Steer/Plan/SubAgent/Compact 符号齐全",
                    elapsed_sym,
                )
            else:
                detail = redact((probe_proc.stdout or probe_proc.stderr).strip()[-600:])
                sym_check = VerificationCheck(
                    "codex_sdk_protocol_symbols",
                    False,
                    f"Codex SDK 协议符号校验失败：{detail}",
                    elapsed_sym,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            elapsed_sym = int((time.monotonic() - start_sym) * 1000)
            sym_check = VerificationCheck(
                "codex_sdk_protocol_symbols",
                False,
                redact(f"Codex SDK 符号探测异常：{exc}"),
                elapsed_sym,
            )

        start_cli = time.monotonic()
        import_fn = resolve_package_attr("_import_gateway_config_modules", _import_gateway_config_modules)
        config_defaults, config_audit = import_fn()
        try:
            path_proc = subprocess.run(
                [str(sandbox_python), "-c", "from codex_cli_bin import bundled_codex_path; print(bundled_codex_path())"],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            if path_proc.returncode != 0 or not path_proc.stdout.strip():
                raise RuntimeError(redact((path_proc.stderr or "bundled_codex_path() failed").strip()[-300:]))
            codex_bin = path_proc.stdout.strip().splitlines()[-1].strip()
            ver_proc = subprocess.run(
                [codex_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            ver_text = (ver_proc.stdout or ver_proc.stderr).strip()
            if ver_proc.returncode != 0 or candidate.cli_version not in ver_text:
                raise RuntimeError(f"codex --version 不匹配（期望 {candidate.cli_version}，输出 {ver_text!r}）")

            config_path = Path(env["CODEX_HOME"]) / "config.toml"
            config_path.write_text(str(config_defaults.render_codex_config()), encoding="utf-8")
            audit_result = config_audit.audit_codex(config_path, runtime=codex_bin)
            elapsed_cli = int((time.monotonic() - start_cli) * 1000)
            if str(audit_result.state) == "正常":
                cli_check = VerificationCheck(
                    "codex_cli_and_config_smoke",
                    True,
                    f"{ver_text} app-server 加载 v3.0 config.toml 冒烟通过",
                    elapsed_cli,
                )
            else:
                cli_check = VerificationCheck(
                    "codex_cli_and_config_smoke",
                    False,
                    redact(f"codex app-server 配置自检异常（{audit_result.state}）：{audit_result.detail}"),
                    elapsed_cli,
                )
        except Exception as exc:
            elapsed_cli = int((time.monotonic() - start_cli) * 1000)
            cli_check = VerificationCheck(
                "codex_cli_and_config_smoke",
                False,
                redact(f"Codex CLI 冒烟失败：{exc}"),
                elapsed_cli,
            )
        return [sym_check, cli_check]

    def _run_claude_cli_smoke(
        self,
        candidate: ClaudeReleaseCandidate,
        sandbox_dir: Path,
    ) -> VerificationCheck:
        verify_claude_fn = resolve_package_attr("verify_claude_cli_binary", verify_claude_cli_binary)
        if self.claude_binary_override is not None:
            return verify_claude_fn(self.claude_binary_override, candidate.version)

        host_arch_fn = resolve_package_attr("_host_arch", _host_arch)
        host_arch = host_arch_fn()
        plat_key = "linux-arm64" if host_arch == "aarch64" else "linux-x64"
        asset = candidate.assets.get(plat_key)
        if asset is None:
            return VerificationCheck(
                "claude_cli_smoke",
                False,
                f"Claude 候选缺少当前宿主机平台资产：{plat_key}",
                0,
            )
        start = time.monotonic()
        target = sandbox_dir / "claude"
        try:
            self._download_verified(asset.url, target, asset.sha256, asset.size)
            if os.name != "nt":
                os.chmod(target, 0o755)
        except Exception as exc:
            return VerificationCheck(
                "claude_cli_smoke",
                False,
                redact(f"下载或校验 Claude 二进制失败：{exc}"),
                int((time.monotonic() - start) * 1000),
            )
        return verify_claude_fn(
            target,
            candidate.version,
            expected_sha256=asset.sha256,
            expected_size=asset.size,
        )

    def verify(self, candidate: ComponentCandidate) -> VerificationReport:
        with tempfile.TemporaryDirectory(prefix="codex-component-sandbox-") as tmp_str:
            sandbox_dir = Path(tmp_str)
            env = _isolated_subprocess_env(sandbox_dir)
            checks: list[VerificationCheck] = []

            codex_manifest_check = self._check_codex_manifest(candidate.codex)
            checks.append(codex_manifest_check)
            if codex_manifest_check.passed:
                checks.extend(self._run_codex_sandbox_checks(candidate.codex, sandbox_dir, env))
            else:
                checks.append(VerificationCheck("codex_sdk_protocol_symbols", False, "跳过：Codex 清单校验未通过"))
                checks.append(VerificationCheck("codex_cli_and_config_smoke", False, "跳过：Codex 清单校验未通过"))

            claude_manifest_check = self._check_claude_manifest(candidate.claude)
            checks.append(claude_manifest_check)
            if claude_manifest_check.passed:
                checks.append(self._run_claude_cli_smoke(candidate.claude, sandbox_dir))
            else:
                checks.append(VerificationCheck("claude_cli_smoke", False, "跳过：Claude 清单校验未通过"))

            checks.append(self._check_claude_v3_settings())

        passed = all(c.passed for c in checks)
        if passed:
            summary = (
                f"全部 {len(checks)} 项沙箱自检通过"
                f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
            )
        else:
            failed = [f"{c.name}: {c.detail}" for c in checks if not c.passed]
            summary = redact("沙箱自检未通过：" + "；".join(failed))[:900]
        return VerificationReport(passed=passed, checks=tuple(checks), summary=summary)
