"""Stateless workflow helpers: default probes, signed manifest fetching, and rollback steps."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..backups import Backups
from .claude_bin import activate_claude_binary
from .crypto import (
    parse_components_manifest,
    parse_gateway_manifest,
    safe_extract,
    verify_ed25519_file,
)
from .io_ops import (
    restore_file,
    run_checked,
    scoped_install_network,
    switch_symlink,
)
from .models import (
    ComponentsManifest,
    GatewayManifest,
    UpdaterPaths,
)
from .probe import current_version, isolated_selftest_env
from .runtime import Downloader, restore_runtime_venv, venv_python_path

SystemctlRunner = Callable[[Sequence[str]], int]
HealthChecker = Callable[[str], dict[str, Any]]
SelftestRunner = Callable[..., None]
VenvBuilder = Callable[..., dict[str, Any] | None]
BackupRunner = Callable[[Path, str], None]
ClaudePreparer = Callable[..., Path]
CliWrapperVerifier = Callable[[Path, Mapping[str, str]], None]
VersionProber = Callable[[Path], str]


def default_systemctl(args: Sequence[str]) -> int:
    """Invoke ``systemctl`` and return its process exit code."""
    proc = subprocess.run(["systemctl", *[str(a) for a in args]], check=False)
    return int(proc.returncode)


def default_backup_for(paths: UpdaterPaths, reason: str) -> None:
    """Create an encrypted pre-update backup snapshot if ``gateway.db`` exists."""
    if not paths.database_path.is_file():
        return
    Backups(paths.data_dir, paths.env_file, codex_home=paths.codex_home).create(reason)


def default_verify_cli_wrapper(
    wrapper: Path,
    env: Mapping[str, str],
    credentials_path: Path,
) -> None:
    """Verify the managed ``codex`` wrapper script executes cleanly."""
    if os.name == "nt":
        text = wrapper.read_text(encoding="utf-8")
        if "codex_tg.components --exec-codex" not in text:
            raise RuntimeError("managed codex CLI wrapper content invalid")
        return
    run_checked([wrapper, "--version"], env=env, timeout=20.0, credentials_path=credentials_path)


def default_probe_codex_components(
    python: Path,
    release: Path,
    env: Mapping[str, str],
    credentials_path: Path,
) -> dict[str, Any]:
    """Query active Codex SDK & bundled runtime metadata via ``codex_tg.components``."""
    probe_env = dict(env)
    probe_env["PYTHONPATH"] = str(release)
    raw = run_checked(
        [python, "-m", "codex_tg.components"],
        env=probe_env,
        cwd=release,
        timeout=30.0,
        credentials_path=credentials_path,
    )
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("codex_tg.components output must be a JSON object")
    return parsed


def fetch_signed_gateway_manifest(
    release_base_url: str,
    public_key_path: Path,
    temp_dir: Path,
    downloader: Downloader,
) -> GatewayManifest:
    """Download, Ed25519-verify, and parse ``latest.json`` from ``release_base_url``."""
    manifest_path = temp_dir / "latest.json"
    sig_path = temp_dir / "latest.json.sig"
    downloader(f"{release_base_url}/latest.json", manifest_path, 1024 * 1024)
    downloader(f"{release_base_url}/latest.json.sig", sig_path, 1024)
    verify_ed25519_file(public_key_path, manifest_path, sig_path)
    return parse_gateway_manifest(manifest_path.read_bytes())


def fetch_signed_components_manifest(
    manifest_url: str,
    public_key_path: Path,
    temp_dir: Path,
    downloader: Downloader,
    *,
    allow_insecure: bool,
    optional: bool = False,
) -> ComponentsManifest | None:
    """Download, Ed25519-verify, and parse ``components.json`` (format 1)."""
    manifest_path = temp_dir / "components.json"
    sig_path = temp_dir / "components.json.sig"
    try:
        downloader(manifest_url, manifest_path, 2 * 1024 * 1024)
    except Exception as exc:
        if optional and ("404" in str(exc) or isinstance(exc, FileNotFoundError)):
            return None
        raise
    downloader(f"{manifest_url}.sig", sig_path, 1024)
    verify_ed25519_file(public_key_path, manifest_path, sig_path)
    return parse_components_manifest(manifest_path.read_bytes(), allow_insecure=allow_insecure)


def stage_gateway_release(
    paths: UpdaterPaths,
    *,
    archive: Path,
    manifest: GatewayManifest,
    components: ComponentsManifest | None,
    old_target: Path | None,
    base_env: Mapping[str, str],
    allow_insecure: bool,
    downloader: Downloader,
    backup_runner: BackupRunner,
    venv_builder: VenvBuilder,
    selftest_runner: SelftestRunner,
    progress_cb: Callable[[str], None],
) -> Path:
    """Safely extract, backup, build venv, and selftest a candidate Gateway release."""
    staging = paths.releases / f".{manifest.version}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        safe_extract(archive, staging)
        extracted_version = (staging / "VERSION").read_text(encoding="utf-8").strip()
        if extracted_version != manifest.version:
            raise RuntimeError(
                f"release version mismatch: manifest={manifest.version}, archive={extracted_version}"
            )
        backup_runner(old_target or staging, "before-gateway-update")

        with scoped_install_network(paths.data_dir, base_env=base_env) as (update_env, net_root):
            venv_builder(
                staging,
                staging / ".venv",
                update_env,
                components=components,
                work_dir=net_root,
                allow_insecure=allow_insecure,
                downloader=downloader,
                credentials_path=paths.credentials_path,
            )
            selftest_script = staging / "bin" / "codex-tg-selftest"
            if selftest_script.is_file():
                progress_cb("正在对候选 Gateway 执行隔离自检（运行中服务不中断）")
                iso_env = isolated_selftest_env(update_env, paths, net_root)
                selftest_runner(
                    venv_python_path(staging / ".venv"),
                    selftest_script,
                    iso_env,
                    skip_telegram=True,
                    model_call=False,
                    credentials_path=paths.credentials_path,
                )
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging


def rollback_gateway_switch(
    paths: UpdaterPaths,
    *,
    final: Path,
    displaced: Path | None,
    old_target: Path | None,
    old_version: str,
    backups: tuple[Path | None, Path | None, Path | None, Path | None],
    systemctl: SystemctlRunner,
    health_checker: HealthChecker,
    original_exc: Exception,
) -> None:
    """Restore previous release, systemd units, updater binary, and verify old version health."""
    service_bkp, update_bkp, updater_bkp, config_pub_bkp = backups
    if displaced is not None and displaced.exists() and final.exists():
        final.replace(paths.releases / f".{final.name}-failed-{time.time_ns()}")
        displaced.replace(final)
    if old_target is not None:
        switch_symlink(paths.current, old_target)
    restore_file(service_bkp, paths.service_unit)
    restore_file(update_bkp, paths.update_unit)
    restore_file(updater_bkp, paths.updater_bin)
    restore_file(config_pub_bkp, paths.config_public_key)
    systemctl(["daemon-reload"])
    if old_target is not None:
        systemctl(["restart", "codex-tg.service"])
        try:
            health_checker(old_version)
        except Exception as rollback_exc:
            raise RuntimeError(
                f"update failed ({original_exc}); rollback health check also failed ({rollback_exc})"
            ) from original_exc
        raise RuntimeError(f"update failed ({original_exc}); rolled back to {old_version}") from original_exc
    raise original_exc


def rollback_codex_switch(
    paths: UpdaterPaths,
    *,
    release: Path,
    venv_backup: Path | None,
    wrapper_backup: Path | None,
    systemctl: SystemctlRunner,
    health_checker: HealthChecker,
    original_exc: Exception,
) -> None:
    """Restore previous ``.venv`` and CLI wrapper after a failed Codex switch."""
    restore_runtime_venv(release, venv_backup)
    restore_file(wrapper_backup, paths.cli_wrapper)
    systemctl(["restart", "codex-tg.service"])
    try:
        health_checker(current_version(paths))
    except Exception as rollback_exc:
        raise RuntimeError(
            f"Codex 切换失败：{original_exc}；已恢复旧文件，但旧版本健康检查失败：{rollback_exc}"
        ) from None
    raise RuntimeError(f"Codex 切换失败：{original_exc}；CLI / SDK / Runtime 已回滚且健康检查通过") from None


def rollback_claude_switch(
    paths: UpdaterPaths,
    *,
    claude_root: Path,
    old_target: Path | None,
    systemctl: SystemctlRunner,
    health_checker: HealthChecker,
    original_exc: Exception,
) -> None:
    """Restore previous ``claude/current`` binary link after a failed Claude switch."""
    if old_target is not None and old_target.exists():
        activate_claude_binary(old_target, claude_root)
    else:
        (claude_root / "current").unlink(missing_ok=True)
    systemctl(["restart", "codex-tg.service"])
    try:
        health_checker(current_version(paths))
    except Exception as rollback_exc:
        raise RuntimeError(
            f"Claude 更新失败：{original_exc}；已恢复旧文件，但健康检查失败：{rollback_exc}"
        ) from None
    raise RuntimeError(f"Claude 更新失败：{original_exc}；已回滚且健康检查通过") from None


__all__ = [
    "BackupRunner",
    "ClaudePreparer",
    "CliWrapperVerifier",
    "HealthChecker",
    "SelftestRunner",
    "SystemctlRunner",
    "VenvBuilder",
    "VersionProber",
    "default_backup_for",
    "default_probe_codex_components",
    "default_systemctl",
    "default_verify_cli_wrapper",
    "fetch_signed_components_manifest",
    "fetch_signed_gateway_manifest",
    "rollback_claude_switch",
    "rollback_codex_switch",
    "rollback_gateway_switch",
    "stage_gateway_release",
]
