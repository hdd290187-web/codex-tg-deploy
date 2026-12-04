"""Compositional update workflows with Ed25519 verification, selftest, and atomic rollback."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._workflow_helpers import (
    BackupRunner,
    ClaudePreparer,
    CliWrapperVerifier,
    HealthChecker,
    SelftestRunner,
    SystemctlRunner,
    VenvBuilder,
    VersionProber,
    default_backup_for,
    default_probe_codex_components,
    default_systemctl,
    default_verify_cli_wrapper,
    fetch_signed_components_manifest,
    fetch_signed_gateway_manifest,
    rollback_claude_switch,
    rollback_codex_switch,
    rollback_gateway_switch,
    stage_gateway_release,
)
from .claude_bin import activate_claude_binary, prepare_claude_binary
from .crypto import (
    allow_insecure_test_urls,
    verify_sha256_and_size,
)
from .io_ops import (
    acquire_activity,
    acquire_updater_lock,
    atomic_copy,
    backup_file,
    download_file,
    notify_telegram,
    resolve_link_target,
    sanitize_detail,
    scoped_install_network,
    switch_symlink,
    write_update_status,
)
from .models import (
    SUPPORTED_UPDATE_MODES,
    UpdateOutcome,
    UpdaterPaths,
    parse_semver,
)
from .probe import (
    current_version,
    isolated_selftest_env,
    read_command_output,
    run_candidate_selftest,
    wait_healthy,
)
from .runtime import (
    Downloader,
    activate_runtime_venv,
    build_runtime_venv,
    install_cli_wrapper,
    relocate_venv_scripts,
    venv_python_path,
)


class UpdaterService:
    """Orchestrates verified Gateway, Codex, Claude, and combined updates with rollback."""

    def __init__(
        self,
        paths: UpdaterPaths,
        release_base_url: str,
        *,
        env: Mapping[str, str] | None = None,
        systemctl: SystemctlRunner | None = None,
        downloader: Downloader | None = None,
        notifier: Callable[[str], bool] | None = None,
        health_checker: HealthChecker | None = None,
        selftest_runner: SelftestRunner | None = None,
        venv_builder: VenvBuilder | None = None,
        backup_runner: BackupRunner | None = None,
        claude_preparer: ClaudePreparer | None = None,
        cli_wrapper_verifier: CliWrapperVerifier | None = None,
        claude_version_prober: VersionProber | None = None,
        codex_components_prober: Callable[[Path, Path], dict[str, Any]] | None = None,
    ) -> None:
        self.paths = paths
        self.release_base_url = release_base_url.strip().rstrip("/")
        self.env: dict[str, str] = dict(env if env is not None else os.environ)
        self._allow_insecure = allow_insecure_test_urls(self.env)
        self._systemctl: SystemctlRunner = systemctl or default_systemctl
        self._downloader: Downloader = downloader or self._default_download
        self._notifier: Callable[[str], bool] = notifier or (
            lambda text: notify_telegram(text, env=self.env)
        )
        self._health_checker: HealthChecker = health_checker or self._default_wait_healthy
        self._selftest_runner: SelftestRunner = selftest_runner or run_candidate_selftest
        self._venv_builder: VenvBuilder = venv_builder or build_runtime_venv
        self._backup_runner: BackupRunner = backup_runner or (
            lambda _rel, reason: default_backup_for(self.paths, reason)
        )
        self._claude_preparer: ClaudePreparer = claude_preparer or prepare_claude_binary
        self._cli_wrapper_verifier: CliWrapperVerifier = cli_wrapper_verifier or (
            lambda wrapper, run_env: default_verify_cli_wrapper(wrapper, run_env, self.paths.credentials_path)
        )
        self._claude_version_prober: VersionProber = claude_version_prober or (
            lambda binary: read_command_output([binary, "--version"])
        )
        self._codex_components_prober = codex_components_prober or (
            lambda python, rel: default_probe_codex_components(python, rel, self.env, self.paths.credentials_path)
        )
        self._active_context: tuple[str, str] | None = None

    def _default_download(self, url: str, target: Path, max_bytes: int) -> int:
        return download_file(url, target, max_bytes=max_bytes, allow_insecure=self._allow_insecure)

    def _default_wait_healthy(self, expected_version: str) -> dict[str, Any]:
        port_raw = self.env.get("CODEX_TG_HEALTH_PORT", "17654")
        port = int(port_raw) if port_raw.strip().isdigit() else 17654
        return wait_healthy(
            expected_version,
            health_port=port,
            check_service_active=lambda: self._systemctl(["is-active", "--quiet", "codex-tg.service"]) == 0,
        )

    def _systemctl_checked(self, *args: str) -> None:
        code = self._systemctl(args)
        if code != 0:
            raise RuntimeError(f"systemctl {' '.join(args)} exited with {code}")

    def _sanitize(self, text: str) -> str:
        return sanitize_detail(text, credentials_path=self.paths.credentials_path, env=self.env)

    def _progress(self, detail: str, *, send_notification: bool = True) -> None:
        clean = self._sanitize(detail)
        print(clean, flush=True)
        if self._active_context is not None:
            uid, mode = self._active_context
            write_update_status(self.paths.update_status_path, uid, mode, "RUNNING", clean)
        if send_notification:
            self._notifier(clean)

    def _require_release_base(self) -> str:
        if not self.release_base_url:
            raise RuntimeError("CODEX_TG_RELEASE_BASE_URL is missing")
        return self.release_base_url

    def _components_url(self) -> str:
        base = self._require_release_base()
        return self.env.get("CODEX_TG_COMPONENTS_MANIFEST_URL", "").strip() or f"{base}/components.json"

    def update_gateway(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Verify, stage, selftest, and atomically switch Gateway release with full rollback."""
        base = self._require_release_base()
        old_version = current_version(self.paths)
        old_target = resolve_link_target(self.paths.current)
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.releases.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="codex-tg-update-", dir=self.paths.data_dir) as temp_name:
            temp = Path(temp_name)
            manifest = fetch_signed_gateway_manifest(
                base, self.paths.release_public_key, temp, self._downloader
            )
            if manifest.version == old_version and not force:
                message = f"当前已是最新版：{manifest.version}"
                notified = self._notifier(message) if notify_result else False
                return UpdateOutcome("force" if force else "gateway", "SUCCESS", message, notified, manifest.version)

            self._progress(f"正在更新 Codex TG Gateway：{old_version} → {manifest.version}", send_notification=notify_result)
            archive = temp / manifest.archive
            self._downloader(f"{base}/{manifest.archive}", archive, 128 * 1024 * 1024)
            verify_sha256_and_size(archive, manifest.sha256, manifest.size)

            components = fetch_signed_components_manifest(
                self._components_url(),
                self.paths.release_public_key,
                temp,
                self._downloader,
                allow_insecure=self._allow_insecure,
                optional=True,
            )

            staging = stage_gateway_release(
                self.paths,
                archive=archive,
                manifest=manifest,
                components=components,
                old_target=old_target,
                base_env=self.env,
                allow_insecure=self._allow_insecure,
                downloader=self._downloader,
                backup_runner=self._backup_runner,
                venv_builder=self._venv_builder,
                selftest_runner=self._selftest_runner,
                progress_cb=lambda msg: self._progress(msg, send_notification=False),
            )

            final = self.paths.releases / manifest.version
            displaced: Path | None = None
            if final.exists():
                displaced = self.paths.releases / f".{manifest.version}-previous-{time.time_ns()}"
                final.replace(displaced)
            staging.replace(final)

            backups = (
                backup_file(self.paths.service_unit, temp),
                backup_file(self.paths.update_unit, temp),
                backup_file(self.paths.updater_bin, temp),
                backup_file(self.paths.config_public_key, temp),
            )
            try:
                relocate_venv_scripts(staging / ".venv", final / ".venv")
                if (final / "config-template-public.pem").is_file():
                    atomic_copy(final / "config-template-public.pem", self.paths.config_public_key, 0o644)
                switch_symlink(self.paths.current, final)
                atomic_copy(final / "systemd" / "codex-tg.service", self.paths.service_unit, 0o644)
                atomic_copy(final / "systemd" / "codex-tg-update@.service", self.paths.update_unit, 0o644)
                atomic_copy(final / "bin" / "codex-tg-updater", self.paths.updater_bin, 0o755)
                self._systemctl_checked("daemon-reload")
                self._systemctl_checked("restart", "codex-tg.service")
                self._health_checker(manifest.version)
            except Exception as exc:
                rollback_gateway_switch(
                    self.paths,
                    final=final,
                    displaced=displaced,
                    old_target=old_target,
                    old_version=old_version,
                    backups=backups,
                    systemctl=self._systemctl,
                    health_checker=self._health_checker,
                    original_exc=exc,
                )

            message = f"Codex TG Gateway 更新完成\n{old_version} → {manifest.version}"
            notified = self._notifier(message) if notify_result else False
            return UpdateOutcome("force" if force else "gateway", "SUCCESS", message, notified, manifest.version)

    def update_codex(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Upgrade Codex SDK + arch-matched CLI wheel from signed ``components.json`` with rollback."""
        self._progress("正在检查签名组件清单与当前 Codex SDK / Runtime 版本", send_notification=notify_result)
        release = resolve_link_target(self.paths.current)
        if release is None or not release.is_dir():
            raise RuntimeError(f"active Gateway release not found at {self.paths.current}")

        old: dict[str, Any] = {"sdk": "missing", "runtime_version": "missing", "cli_version": "missing"}
        active_python = venv_python_path(release / ".venv")
        if active_python.is_file():
            try:
                old = self._codex_components_prober(active_python, release)
            except Exception as exc:
                self._progress(f"旧 Codex 环境检测失败，将旁路重建：{self._sanitize(str(exc))[-300:]}", send_notification=False)

        with scoped_install_network(self.paths.data_dir, base_env=self.env) as (update_env, net_root):
            components = fetch_signed_components_manifest(
                self._components_url(),
                self.paths.release_public_key,
                net_root,
                self._downloader,
                allow_insecure=self._allow_insecure,
                optional=False,
            )
            assert components is not None
            target_ver = components.codex.version
            old_semver = parse_semver(str(old.get("sdk", "")))
            target_semver = parse_semver(target_ver)
            if not force and old_semver is not None and target_semver is not None and old_semver > target_semver:
                detail = f"当前 Codex SDK {old['sdk']} 新于签名审核版本 {target_ver}，保留当前版本，不自动降级"
                notified = self._notifier(detail) if notify_result else False
                return UpdateOutcome("codex", "SUCCESS", detail, notified, str(old["sdk"]))

            self._backup_runner(release, "before-codex-update")

            candidate = release / f".venv.candidate-{os.getpid()}"
            try:
                self._progress("构建候选 Python 环境并校验 Codex 官方 SHA-256（当前 Gateway 继续运行）", send_notification=False)
                versions = self._venv_builder(
                    release,
                    candidate,
                    update_env,
                    components=components,
                    work_dir=net_root,
                    allow_insecure=self._allow_insecure,
                    downloader=self._downloader,
                    credentials_path=self.paths.credentials_path,
                ) or {"sdk": target_ver, "runtime_version": f"codex-cli {target_ver}"}

                selftest_script = release / "bin" / "codex-tg-selftest"
                if selftest_script.is_file():
                    self._progress("正在隔离验证候选 Codex CLI / SDK（不调用模型）", send_notification=False)
                    iso_env = isolated_selftest_env(update_env, self.paths, net_root)
                    self._selftest_runner(
                        venv_python_path(candidate),
                        selftest_script,
                        iso_env,
                        engine="codex",
                        credentials_path=self.paths.credentials_path,
                    )
            except Exception as exc:
                shutil.rmtree(candidate, ignore_errors=True)
                raise RuntimeError(f"候选验证失败；当前 CLI/SDK/Runtime 未切换：{self._sanitize(str(exc))}") from None

            wrapper_backup = backup_file(self.paths.cli_wrapper, net_root)
            self._progress("候选验证成功，正在原子切换 Codex SDK/Runtime 与 CLI 入口", send_notification=False)
            self._systemctl_checked("stop", "codex-tg.service")
            venv_backup: Path | None = None
            try:
                venv_backup = activate_runtime_venv(release, candidate)
                install_cli_wrapper(self.paths.cli_wrapper, self.paths.current)
                self._cli_wrapper_verifier(self.paths.cli_wrapper, update_env)
                self._systemctl_checked("restart", "codex-tg.service")
                self._health_checker(current_version(self.paths))
            except Exception as exc:
                rollback_codex_switch(
                    self.paths,
                    release=release,
                    venv_backup=venv_backup,
                    wrapper_backup=wrapper_backup,
                    systemctl=self._systemctl,
                    health_checker=self._health_checker,
                    original_exc=exc,
                )

        message = (
            f"Codex 更新完成\nSDK {old.get('sdk', 'missing')} → {versions.get('sdk', target_ver)}\n"
            f"Runtime {old.get('runtime_version', 'missing')} → {versions.get('runtime_version', target_ver)}\n"
            f"CLI 入口：{self.paths.cli_wrapper}\nEndpoint / Key / 模型 / 会话 / Instructions 保留"
        )
        notified = self._notifier(message) if notify_result else False
        return UpdateOutcome("codex", "SUCCESS", message, notified, str(versions.get("sdk", target_ver)))

    def update_claude(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Upgrade official Claude Code binary from signed ``components.json`` with rollback."""
        self._progress("正在检查签名组件清单与官方稳定 Claude Code CLI", send_notification=notify_result)
        release = resolve_link_target(self.paths.current)
        if release is None or not release.is_dir():
            raise RuntimeError(f"active Gateway release not found at {self.paths.current}")

        claude_root = self.paths.claude_dir
        old_target = resolve_link_target(claude_root / "current", versions_dir=claude_root / "versions")

        with scoped_install_network(self.paths.data_dir, base_env=self.env) as (net_env, net_root):
            components = fetch_signed_components_manifest(
                self._components_url(),
                self.paths.release_public_key,
                net_root,
                self._downloader,
                allow_insecure=self._allow_insecure,
                optional=False,
            )
            assert components is not None
            claude_manifest = components.claude
            target_semver = parse_semver(claude_manifest.version)

            if not force and old_target is not None and target_semver is not None:
                with contextlib.suppress(OSError, subprocess.SubprocessError, RuntimeError):
                    current_cli = self._claude_version_prober(old_target)
                    match = re.search(r"(\d+\.\d+\.\d+)", current_cli)
                    if match:
                        installed_semver = parse_semver(match.group(1))
                        if installed_semver is not None and installed_semver > target_semver:
                            detail = (
                                f"Claude 当前版本 {match.group(1)} 新于签名审核版本 "
                                f"{claude_manifest.version}，保留当前版本，不自动降级。"
                            )
                            notified = self._notifier(detail) if notify_result else False
                            return UpdateOutcome("claude", "SUCCESS", detail, notified, match.group(1))

            self._backup_runner(release, "before-claude-update")

            candidate = self._claude_preparer(
                claude_manifest,
                claude_root,
                allow_insecure=self._allow_insecure,
                downloader=self._downloader,
            )

            selftest_script = release / "bin" / "codex-tg-selftest"
            if selftest_script.is_file():
                self._progress("正在隔离验证候选 Claude Code CLI（当前 Gateway 继续运行）", send_notification=False)
                iso_env = isolated_selftest_env(
                    net_env, self.paths, net_root, extra={"CODEX_TG_CLAUDE_BIN": str(candidate)}
                )
                try:
                    self._selftest_runner(
                        venv_python_path(release / ".venv"),
                        selftest_script,
                        iso_env,
                        engine="claude",
                        credentials_path=self.paths.credentials_path,
                    )
                except Exception as exc:
                    raise RuntimeError(f"Claude 候选失败，旧版本未改变：{self._sanitize(str(exc))}") from None

        self._progress("Claude 候选验证通过，正在原子切换并检查 Gateway 健康状态", send_notification=False)
        self._systemctl_checked("stop", "codex-tg.service")
        try:
            activate_claude_binary(candidate, claude_root)
            self._systemctl_checked("restart", "codex-tg.service")
            self._health_checker(current_version(self.paths))
        except Exception as exc:
            rollback_claude_switch(
                self.paths,
                claude_root=claude_root,
                old_target=old_target,
                systemctl=self._systemctl,
                health_checker=self._health_checker,
                original_exc=exc,
            )

        detail = f"Claude Code CLI 更新完成：{claude_manifest.version}；Endpoint / Key / Session 保留"
        notified = self._notifier(detail) if notify_result else False
        return UpdateOutcome("claude", "SUCCESS", detail, notified, claude_manifest.version)

    def update_all(self, force: bool = False) -> UpdateOutcome:
        """Sequentially upgrade Gateway → Codex → Claude with per-step rollback protection."""
        self._progress("正在依次执行全量升级：Gateway → Codex → Claude", send_notification=True)
        gw_res = self.update_gateway(force=force, notify_result=False)
        codex_res = self.update_codex(force=force, notify_result=False)
        claude_res = self.update_claude(force=force, notify_result=False)
        summary = "\n\n".join(
            [
                "全量组件升级完成：",
                f"1) Gateway：{gw_res.detail}",
                f"2) Codex：{codex_res.detail}",
                f"3) Claude：{claude_res.detail}",
            ]
        )
        notified = self._notifier(summary)
        return UpdateOutcome("all", "SUCCESS", summary, notified, gw_res.version)

    def run(self, mode: str) -> UpdateOutcome:
        """Acquire cross-process locks, execute the requested update mode, and persist status."""
        normalized_mode = mode.strip().lower()
        if normalized_mode not in SUPPORTED_UPDATE_MODES:
            raise ValueError(f"unsupported update mode: {mode!r}")

        update_id = f"{int(time.time())}-{os.getpid()}"
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.releases.mkdir(parents=True, exist_ok=True)

        updater_lock = acquire_updater_lock(self.paths.updater_lock_path)
        if updater_lock is None:
            detail = "已有更新任务正在运行。"
            notified = self._notifier(detail)
            return UpdateOutcome(normalized_mode, "SKIPPED", detail, notified)

        self._active_context = (update_id, normalized_mode)
        try:
            with updater_lock:
                write_update_status(
                    self.paths.update_status_path, update_id, normalized_mode, "RUNNING", "更新任务正在执行"
                )
                activity_lock = acquire_activity(self.paths.data_dir, exclusive=True)
                if activity_lock is None:
                    detail = "当前 Agent 或文件交付仍在执行，更新未开始；请结束后重试。"
                    notified = self._notifier(detail)
                    write_update_status(
                        self.paths.update_status_path, update_id, normalized_mode, "FAILED", detail, notified=notified
                    )
                    return UpdateOutcome(normalized_mode, "FAILED", detail, notified)

                try:
                    with activity_lock:
                        if normalized_mode == "codex":
                            outcome = self.update_codex(force=False)
                        elif normalized_mode == "claude":
                            outcome = self.update_claude(force=False)
                        elif normalized_mode == "all":
                            outcome = self.update_all(force=False)
                        else:
                            outcome = self.update_gateway(force=(normalized_mode == "force"))
                    write_update_status(
                        self.paths.update_status_path,
                        update_id,
                        normalized_mode,
                        "SUCCESS",
                        outcome.detail,
                        notified=outcome.notified,
                    )
                    return outcome
                except Exception as exc:
                    safe_msg = self._sanitize(str(exc))
                    detail = f"Codex TG 更新失败\n{safe_msg[:1200]}\n详细日志：{self.paths.logs_dir / 'updater.log'}"
                    notified = self._notifier(detail)
                    write_update_status(
                        self.paths.update_status_path, update_id, normalized_mode, "FAILED", detail, notified=notified
                    )
                    raise
        finally:
            self._active_context = None


__all__ = [
    "BackupRunner",
    "ClaudePreparer",
    "CliWrapperVerifier",
    "HealthChecker",
    "SelftestRunner",
    "SystemctlRunner",
    "UpdaterService",
    "VenvBuilder",
    "VersionProber",
    "fetch_signed_components_manifest",
    "fetch_signed_gateway_manifest",
]
