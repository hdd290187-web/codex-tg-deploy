"""Official Claude Code native binary download, SHA-256 + v3.0 CLI flag check, and activation."""
from __future__ import annotations

import os
import platform
import secrets
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .crypto import verify_sha256_and_size
from .io_ops import download_file, switch_symlink
from .models import CLAUDE_REQUIRED_HELP_FLAGS, ClaudeComponentManifest

Downloader = Callable[[str, Path, int], int]
_WINDOWS_ENV_ALLOWLIST = ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP")


def _host_arch() -> str:
    raw = platform.machine().lower()
    if raw in {"x86_64", "amd64"}:
        return "x86_64"
    if raw in {"aarch64", "arm64"}:
        return "aarch64"
    raise RuntimeError(f"unsupported architecture: {raw}")


def _default_downloader(allow_insecure: bool | None) -> Downloader:
    def _download(url: str, target: Path, max_bytes: int) -> int:
        return download_file(url, target, max_bytes=max_bytes, allow_insecure=allow_insecure)

    return _download


def _isolated_probe_env(sandbox_dir: Path) -> dict[str, str]:
    home = sandbox_dir / "home"
    tmp_dir = sandbox_dir / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "TMP": str(tmp_dir),
    }
    if os.name == "nt":
        for key in _WINDOWS_ENV_ALLOWLIST:
            val = os.environ.get(key)
            if val:
                env[key] = val
    return env


def verify_claude_binary(
    binary_path: Path,
    expected_version: str,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    timeout: float = 20.0,
) -> None:
    """Verify Claude Code binary SHA-256/size, ``--version``, and all required v3.0 CLI flags."""
    if not binary_path.is_file():
        raise RuntimeError(f"Claude binary does not exist: {binary_path}")
    if expected_sha256 is not None:
        verify_sha256_and_size(binary_path, expected_sha256, expected_size)

    with tempfile.TemporaryDirectory(prefix="codex-tg-claude-verify-") as tmp_dir:
        env = _isolated_probe_env(Path(tmp_dir))
        try:
            ver_proc = subprocess.run(
                [str(binary_path), "--version"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Claude --version execution failed: {type(exc).__name__}: {exc}") from exc
        version_out = ver_proc.stdout.strip()
        if ver_proc.returncode != 0 or version_out not in {expected_version, f"{expected_version} (Claude Code)"}:
            raise RuntimeError(f"Claude --version mismatch (expected {expected_version})")

        try:
            help_proc = subprocess.run(
                [str(binary_path), "--help"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Claude --help execution failed: {type(exc).__name__}: {exc}") from exc
        help_out = f"{help_proc.stdout}\n{help_proc.stderr}"
        if help_proc.returncode != 0 and not help_proc.stdout.strip():
            raise RuntimeError(f"Claude --help failed with exit code {help_proc.returncode}")
        missing = [flag for flag in CLAUDE_REQUIRED_HELP_FLAGS if flag not in help_out]
        if missing:
            raise RuntimeError("Claude CLI missing required v3.0 flags: " + ", ".join(missing))


def prepare_claude_binary(
    claude_manifest: ClaudeComponentManifest,
    claude_root: Path,
    *,
    arch: str | None = None,
    allow_insecure: bool | None = None,
    downloader: Downloader | None = None,
    verify_binary: bool = True,
) -> Path:
    """Download, verify SHA-256 + CLI contract, and stage a verified Claude binary under ``versions/``."""
    resolved_arch = arch or _host_arch()
    asset = claude_manifest.asset_for_arch(resolved_arch)
    target = claude_root / "versions" / claude_manifest.version
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.is_file():
        try:
            verify_sha256_and_size(target, asset.sha256, asset.size)
            target.chmod(0o755)
            if verify_binary:
                verify_claude_binary(target, claude_manifest.version)
            return target
        except RuntimeError:
            # A changed asset for the same version must never replace a live or rollback target.
            current = claude_root / "current"
            if current.exists() and os.path.samefile(current, target):
                target = target.with_name(target.name + "-" + secrets.token_hex(6))

    temporary = target.with_name(f".{claude_manifest.version}.{os.getpid()}.tmp")
    fetch = downloader or _default_downloader(allow_insecure)
    try:
        temporary.unlink(missing_ok=True)
        fetch(asset.url, temporary, 512 * 1024 * 1024)
        verify_sha256_and_size(temporary, asset.sha256, asset.size)
        temporary.chmod(0o755)
        if verify_binary:
            verify_claude_binary(temporary, claude_manifest.version)
        temporary.replace(target)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def activate_claude_binary(target: Path, claude_root: Path) -> None:
    """Atomically switch ``claude_root/current`` to ``target``."""
    switch_symlink(claude_root / "current", target.resolve())


__all__ = [
    "Downloader",
    "activate_claude_binary",
    "prepare_claude_binary",
    "verify_claude_binary",
]
