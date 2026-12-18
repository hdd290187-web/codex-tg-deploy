"""Runtime venv management and verified Codex component installation."""
from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .claude_bin import activate_claude_binary, prepare_claude_binary, verify_claude_binary
from .crypto import verify_sha256_and_size
from .io_ops import (
    atomic_write_bytes,
    download_file,
    run_checked,
)
from .models import (
    ARCH_TO_CLAUDE_PLATFORM,
    CodexComponentManifest,
    ComponentsManifest,
)
from .probe import (
    current_version,
    is_health_payload_ready,
    isolated_selftest_env,
    read_command_output,
    run_candidate_selftest,
    wait_healthy,
)

Downloader = Callable[[str, Path, int], int]

_CODEX_PACKAGE_NAMES = frozenset({"openai-codex", "openai-codex-cli-bin"})
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def host_arch() -> str:
    """Normalize host CPU architecture to ``x86_64`` or ``aarch64``."""
    raw = platform.machine().lower()
    if raw in {"x86_64", "amd64"}:
        return "x86_64"
    if raw in {"aarch64", "arm64"}:
        return "aarch64"
    raise RuntimeError(f"unsupported architecture: {raw}")


def claude_platform(arch: str | None = None) -> str:
    """Map normalized architecture to Anthropic Linux release platform key."""
    resolved = arch or host_arch()
    plat = ARCH_TO_CLAUDE_PLATFORM.get(resolved)
    if plat is None:
        raise RuntimeError(f"unsupported Claude platform for architecture: {resolved}")
    return plat


def venv_python_path(venv_dir: Path) -> Path:
    """Return the Python interpreter inside ``venv_dir`` across POSIX and Windows."""
    posix_candidate = venv_dir / "bin" / "python"
    if os.name != "nt":
        return posix_candidate
    win_candidate = venv_dir / "Scripts" / "python.exe"
    return win_candidate if win_candidate.exists() or not posix_candidate.exists() else posix_candidate


def _select_base_python(*candidates: Path) -> Path:
    active = Path(sys.prefix).resolve() if sys.prefix != sys.base_prefix else None
    for candidate in candidates:
        try:
            # Python 3.10 can report current/.venv/bin/python as _base_executable.
            # Resolve the entire chain while current still points at the old release.
            python = candidate.resolve(strict=True)
            if not python.is_file() or not os.access(python, os.X_OK):
                continue
            if active is not None and python.is_relative_to(active):
                continue
            # A copied venv interpreter still uses the adjacent pyvenv.cfg.
            if (python.parent / "pyvenv.cfg").is_file() or (python.parent.parent / "pyvenv.cfg").is_file():
                continue
            return python
        except (OSError, RuntimeError):  # Missing, inaccessible or cyclic link.
            continue
    raise RuntimeError("no usable base Python interpreter outside a virtual environment")


def base_python_executable(current_python: Path | None = None) -> Path:
    """Find a non-venv Python or preserve an explicit override for the caller."""
    if current_python is not None:
        return current_python
    names = ("python.exe", "Scripts/python.exe") if os.name == "nt" else (
        f"bin/python{sys.version_info.major}.{sys.version_info.minor}", "bin/python3", "bin/python",
    )
    candidates = [Path(sys.base_prefix) / name for name in names]
    base_exec = getattr(sys, "_base_executable", "")
    if base_exec:
        candidates.insert(0, Path(base_exec))
    return _select_base_python(*candidates, Path(sys.executable))


def filter_requirements_without_codex(requirements_path: Path, target_path: Path) -> Path:
    """Write a copy of ``requirements_path`` excluding ``openai-codex`` / ``openai-codex-cli-bin``."""
    lines = requirements_path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            kept.append(line)
            continue
        match = _REQ_NAME_RE.match(stripped)
        if match:
            normalized = match.group(1).lower().replace("_", "-")
            if normalized in _CODEX_PACKAGE_NAMES:
                continue
        kept.append(line)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    return target_path


def _has_requirement_entries(requirements_path: Path) -> bool:
    if not requirements_path.is_file():
        return False
    for line in requirements_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def _default_downloader(allow_insecure: bool | None) -> Downloader:
    def _download(url: str, target: Path, max_bytes: int) -> int:
        return download_file(url, target, max_bytes=max_bytes, allow_insecure=allow_insecure)

    return _download


def download_and_verify_codex_wheels(
    codex_manifest: CodexComponentManifest,
    dest_dir: Path,
    *,
    arch: str | None = None,
    allow_insecure: bool | None = None,
    downloader: Downloader | None = None,
) -> tuple[Path, Path]:
    """Download and verify SHA-256 + size for both ``openai-codex`` and arch CLI wheel."""
    resolved_arch = arch or host_arch()
    cli_spec = codex_manifest.wheel_for_arch(resolved_arch)
    fetch = downloader or _default_downloader(allow_insecure)
    dest_dir.mkdir(parents=True, exist_ok=True)

    sdk_target = dest_dir / codex_manifest.sdk.filename
    cli_target = dest_dir / cli_spec.filename

    fetch(codex_manifest.sdk.url, sdk_target, 128 * 1024 * 1024)
    verify_sha256_and_size(sdk_target, codex_manifest.sdk.sha256, codex_manifest.sdk.size)

    fetch(cli_spec.url, cli_target, 256 * 1024 * 1024)
    verify_sha256_and_size(cli_target, cli_spec.sha256, cli_spec.size)
    return sdk_target, cli_target


def verify_codex_components(
    python: Path,
    release: Path,
    env: Mapping[str, str],
    *,
    expected_version: str | None = None,
    expected_cli_version: str | None = None,
    credentials_path: Path | None = None,
) -> dict[str, Any]:
    """Verify bundled ``codex_cli_bin`` executable and paired ``codex_tg.components`` metadata."""
    # Only the bundled binary is authoritative. The general diagnostics module
    # also reports a global CLI when one is discoverable, so hide the caller's PATH.
    probe_env = {key: env[key] for key in ("SYSTEMROOT", "WINDIR", "HOME", "LANG") if key in env}
    probe_env["PATH"] = os.devnull
    raw = run_checked(
        [python, "-I", "-B", release / "codex_tg/components.py"],
        env=probe_env,
        cwd=release,
        timeout=60.0,
        credentials_path=credentials_path,
    )
    try:
        versions = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"codex_tg.components returned invalid JSON: {exc}") from exc
    if not isinstance(versions, dict):
        raise RuntimeError("codex_tg.components output must be an object")

    sdk_ver = str(versions.get("sdk", ""))
    runtime_pkg = str(versions.get("runtime_package", ""))
    runtime_ver = str(versions.get("runtime_version", ""))
    paired = versions.get("paired") is True

    if expected_version and sdk_ver != expected_version:
        raise RuntimeError(f"Codex SDK version mismatch: expected {expected_version}, got {sdk_ver}")
    if expected_cli_version and runtime_pkg != expected_cli_version:
        raise RuntimeError(
            f"Codex CLI package mismatch: expected {expected_cli_version}, got {runtime_pkg}"
        )
    if (not paired or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", sdk_ver) or sdk_ver != runtime_pkg
            or runtime_ver.strip() not in {runtime_pkg, f"codex-cli {runtime_pkg}"}):
        raise RuntimeError(
            f"Codex SDK / bundled Runtime mismatch or not executable: sdk={sdk_ver}, "
            f"runtime_pkg={runtime_pkg}, runtime_version={runtime_ver}"
        )
    runtime_path = versions.get("runtime_path")
    if (not isinstance(runtime_path, str) or not Path(runtime_path).is_absolute() or not Path(runtime_path).is_file()
            or not Path(runtime_path).resolve().is_relative_to(python.parent.parent.resolve())):
        raise RuntimeError("UNMANAGED_CODEX_RUNTIME")
    return versions


def install_verified_codex_wheels(
    python: Path,
    release: Path,
    codex_manifest: CodexComponentManifest,
    env: Mapping[str, str],
    work_dir: Path,
    *,
    arch: str | None = None,
    allow_insecure: bool | None = None,
    downloader: Downloader | None = None,
    credentials_path: Path | None = None,
) -> dict[str, Any]:
    """Download, SHA-256-verify, install, and validate paired Codex SDK + CLI wheels."""
    wheels_dir = work_dir / "codex-wheels"
    sdk_wheel, cli_wheel = download_and_verify_codex_wheels(
        codex_manifest,
        wheels_dir,
        arch=arch,
        allow_insecure=allow_insecure,
        downloader=downloader,
    )
    run_checked(
        [str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--upgrade", str(sdk_wheel), str(cli_wheel)],
        env=env,
        timeout=300.0,
        credentials_path=credentials_path,
    )
    run_checked(
        [str(python), "-m", "pip", "check"],
        env=env,
        timeout=120.0,
        credentials_path=credentials_path,
    )
    return verify_codex_components(
        python,
        release,
        env,
        expected_version=codex_manifest.version,
        expected_cli_version=codex_manifest.cli_version,
        credentials_path=credentials_path,
    )


def build_runtime_venv(
    release: Path,
    target: Path,
    environment: Mapping[str, str],
    *,
    components: ComponentsManifest | None = None,
    work_dir: Path | None = None,
    base_python: Path | None = None,
    arch: str | None = None,
    allow_insecure: bool | None = None,
    downloader: Downloader | None = None,
    credentials_path: Path | None = None,
) -> dict[str, Any] | None:
    """Create a fresh runtime venv using ``python -m venv`` and ``python -m pip`` only."""
    creator = _select_base_python(base_python) if base_python is not None else base_python_executable()
    if target.exists():
        shutil.rmtree(target)
    run_checked(
        [str(creator), "-I", "-B", "-m", "venv", "--copies", str(target)],
        env=environment,
        timeout=180.0,
        credentials_path=credentials_path,
    )
    python = venv_python_path(target)
    req_lock = release / "requirements.lock"
    codex_versions: dict[str, Any] | None = None

    with contextlib.ExitStack() as stack:
        active_work = work_dir
        if active_work is None:
            active_work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="codex-tg-venv-")))
        if components is not None:
            if req_lock.is_file():
                filtered = filter_requirements_without_codex(req_lock, active_work / "requirements-base.lock")
                if _has_requirement_entries(filtered):
                    run_checked(
                        [str(python), "-m", "pip", "install", "--only-binary=:all:", "--no-deps", "-r", str(filtered)],
                        env=environment,
                        timeout=300.0,
                        credentials_path=credentials_path,
                    )
            codex_versions = install_verified_codex_wheels(
                python,
                release,
                components.codex,
                environment,
                active_work,
                arch=arch,
                allow_insecure=allow_insecure,
                downloader=downloader,
                credentials_path=credentials_path,
            )
        elif _has_requirement_entries(req_lock):
            run_checked(
                [str(python), "-m", "pip", "install", "--only-binary=:all:", "--no-deps", "-r", str(req_lock)],
                env=environment,
                timeout=300.0,
                credentials_path=credentials_path,
            )

    run_checked([str(python), "-m", "pip", "check"], env=environment, timeout=120.0, credentials_path=credentials_path)
    run_checked(
        [str(python), "-m", "compileall", "-q", str(release / "codex_tg")],
        env=environment,
        timeout=120.0,
        credentials_path=credentials_path,
    )
    check_env = dict(environment)
    check_env["PYTHONPATH"] = str(release)
    run_checked(
        [str(python), "-c", "import codex_tg.app"],
        env=check_env,
        cwd=release,
        timeout=60.0,
        credentials_path=credentials_path,
    )
    return codex_versions


def relocate_venv_scripts(old: Path, new: Path) -> None:
    """Rewrite venv script shebangs from staging directory ``old`` to final directory ``new``."""
    old_bytes = str(old).encode("utf-8")
    new_bytes = str(new).encode("utf-8")
    if old_bytes == new_bytes:
        return
    for bin_name in ("bin", "Scripts"):
        bin_dir = new / bin_name
        if not bin_dir.is_dir():
            continue
        for script in bin_dir.iterdir():
            if not script.is_file() or script.is_symlink():
                continue
            if script.stat().st_size >= 1024 * 1024:
                continue
            raw = script.read_bytes()
            if raw.startswith(b"#!") and old_bytes in raw:
                script.write_bytes(raw.replace(old_bytes, new_bytes))


def activate_runtime_venv(release: Path, candidate: Path) -> Path | None:
    """Atomically swap ``release/.venv`` with ``candidate`` and relocate shebangs."""
    active = release / ".venv"
    previous = release / f".venv.previous-{time.time_ns()}-{os.getpid()}"
    backup: Path | None = None
    if active.exists():
        active.replace(previous)
        backup = previous
    try:
        candidate.replace(active)
        relocate_venv_scripts(candidate, active)
    except Exception:
        if active.exists():
            active.replace(release / f".venv.failed-activation-{time.time_ns()}")
        if backup is not None and backup.exists():
            backup.replace(active)
        raise
    return backup


def restore_runtime_venv(release: Path, backup: Path | None) -> None:
    """Restore previous ``.venv`` backup while preserving any failed venv aside."""
    active = release / ".venv"
    if active.exists():
        active.replace(release / f".venv.failed-{int(time.time())}-{os.getpid()}")
    if backup is not None and backup.exists():
        backup.replace(active)


def install_cli_wrapper(cli_wrapper: Path, current: Path) -> None:
    """Atomically install the managed ``codex`` CLI wrapper bound to ``current/.venv``."""
    content = (
        "#!/bin/sh\n"
        "# Codex TG managed: uses exactly the Gateway SDK runtime.\n"
        "# Isolated equivalent of python -m codex_tg.components --exec-codex\n"
        f'exec "{current}/.venv/bin/python" -I -B "{current}/codex_tg/components.py" --exec-codex "$@"\n'
    )
    atomic_write_bytes(cli_wrapper, content.encode("utf-8"), mode=0o755)


__all__ = [
    "Downloader",
    "activate_claude_binary",
    "activate_runtime_venv",
    "base_python_executable",
    "build_runtime_venv",
    "claude_platform",
    "current_version",
    "download_and_verify_codex_wheels",
    "filter_requirements_without_codex",
    "host_arch",
    "install_cli_wrapper",
    "install_verified_codex_wheels",
    "is_health_payload_ready",
    "isolated_selftest_env",
    "prepare_claude_binary",
    "read_command_output",
    "relocate_venv_scripts",
    "restore_runtime_venv",
    "run_candidate_selftest",
    "venv_python_path",
    "verify_claude_binary",
    "verify_codex_components",
    "wait_healthy",
]
