"""Compositional update workflows with Ed25519 verification, selftest, and atomic rollback."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import host, recovery
from ._workflow_helpers import (
    BackupRunner,
    ClaudePreparer,
    CliWrapperVerifier,
    CodexProber,
    DowngradeRefused,
    HealthChecker,
    SelftestRunner,
    SystemctlRunner,
    VenvBuilder,
    VersionProber,
    check_candidate,
    check_codex_target,
    default_backup_for,
    default_probe_claude_version,
    default_probe_codex_components,
    default_systemctl,
    default_verify_cli_wrapper,
    fetch_signed_components_manifest,
    fetch_signed_gateway_manifest,
    prevent_downgrade,
    probe_claude,
    probe_codex,
    require_version,
    rollback_claude_switch,
    rollback_codex_switch,
    stage_gateway_release,
)
from .claude_bin import activate_claude_binary, prepare_claude_binary
from .crypto import (
    allow_insecure_test_urls,
    verify_sha256_and_size,
)
from .io_ops import (
    _fsync_dir,
    acquire_activity,
    acquire_updater_lock,
    atomic_copy,
    atomic_write_bytes,
    backup_file,
    download_file,
    notify_telegram,
    resolve_link_target,
    sanitize_detail,
    scoped_install_network,
    switch_symlink,
    write_update_status,
)
from .messages import text
from .models import (
    SUPPORTED_UPDATE_MODES,
    ComponentsManifest,
    UpdateOutcome,
    UpdaterPaths,
)
from .probe import (
    current_version,
    isolated_selftest_env,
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
        codex_components_prober: CodexProber | None = None,
    ) -> None:
        self.paths = paths
        self.release_base_url = release_base_url.strip().rstrip("/")
        self.env: dict[str, str] = dict(env if env is not None else os.environ)
        self.locale = self.env.get("CODEX_TG_LANGUAGE") or self.env.get("CODEX_TG_BOT_LANGUAGE") or (
            "en" if "CODEX_TG_AUTH" in self.env else "zh-CN"
        )
        self.env["CODEX_TG_LANGUAGE"] = self.locale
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
            lambda binary: default_probe_claude_version(binary, self.env)
        )
        self._codex_components_prober = codex_components_prober or (
            lambda python, rel: default_probe_codex_components(python, rel, self.env, self.paths.credentials_path)
        )
        self._active_context: tuple[str, str] | None = None

    def _t(self, key: str, **params: object) -> str:
        return text(f"update.{key}", self.locale, **params)

    @property
    def _claude_enabled(self) -> bool:
        return self.env.get("CODEX_TG_ENABLE_CLAUDE", "1").lower() not in {"0", "false", "off", "no"}

    def _default_download(self, url: str, target: Path, max_bytes: int) -> int:
        return download_file(url, target, max_bytes=max_bytes, allow_insecure=self._allow_insecure)

    def _default_wait_healthy(self, expected_version: str) -> dict[str, Any]:
        port_raw = self.env.get("CODEX_TG_HEALTH_PORT", "17654")
        port = int(port_raw) if port_raw.strip().isdigit() else 17654
        expected = {"codex", "claude"} if self._claude_enabled else {"codex"}
        payload = wait_healthy(
            expected_version,
            health_port=port,
            expected_engines=expected if self.paths.root == host.ROOT else None,
            check_service_active=lambda: self._systemctl(["is-active", "--quiet", "codex-tg.service"]) == 0,
        )
        if self.paths.root == host.ROOT:
            host.verify_running_service()
            if set(payload.get("engines", {})) != expected:
                raise RuntimeError("ENABLED_ENGINES_MISMATCH")
        return payload

    def _systemctl_checked(self, *args: str) -> None:
        code = self._systemctl(args)
        if code != 0:
            raise RuntimeError(f"systemctl {' '.join(args)} exited with {code}")

    def _pause_service(self) -> bool:
        """Sample immediately before the switch. Enablement is independent of activity."""
        status = self._systemctl(["is-active", "--quiet", host.SERVICE])
        if status == 3:
            return False
        if status != 0:
            raise RuntimeError("GATEWAY_SERVICE_STATE_UNKNOWN")
        self._systemctl_checked("stop", host.SERVICE)
        return True

    def _resume_service(self, was_active: bool, version: str) -> None:
        if was_active:
            self._systemctl_checked("restart", host.SERVICE)
            self._health_checker(version)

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
            raise RuntimeError(self._t("no_source"))
        return self.release_base_url

    def _components_url(self) -> str:
        base = self._require_release_base()
        return self.env.get("CODEX_TG_COMPONENTS_MANIFEST_URL", "").strip() or f"{base}/components.json"

    def _release(self) -> tuple[Path, str]:
        try:
            release = resolve_link_target(self.paths.current)
            if release is None or release.parent != self.paths.releases.resolve() or not release.is_dir():
                raise RuntimeError("GATEWAY_VERSION_UNKNOWN")
            return release, require_version(current_version(self.paths), "GATEWAY")
        except (OSError, RuntimeError, UnicodeError):
            raise RuntimeError("GATEWAY_VERSION_UNKNOWN") from None

    def _signed_components(self) -> ComponentsManifest:
        with tempfile.TemporaryDirectory(prefix="codex-tg-components-", dir=self.paths.root) as tmp:
            components = fetch_signed_components_manifest(
                self._components_url(), self.paths.release_public_key, Path(tmp), self._downloader,
                allow_insecure=self._allow_insecure,
            )
        if components is None:
            raise RuntimeError("MISSING_COMPONENTS_MANIFEST")
        return components

    def _check_claude(self, components: ComponentsManifest) -> Path:
        root = self.paths.claude_dir
        versions = root / "versions"
        try:
            target = resolve_link_target(root / "current", versions_dir=versions)
            if target is None or target.parent != versions.resolve():
                raise RuntimeError("CLAUDE_VERSION_UNKNOWN")
        except (OSError, RuntimeError):
            raise RuntimeError("CLAUDE_VERSION_UNKNOWN") from None
        installed = probe_claude(target, self._claude_version_prober)
        prevent_downgrade("Claude", installed, components.claude.version, self.locale)
        return target

    def update_gateway(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Verify, stage, selftest, and atomically switch Gateway release with full rollback."""
        return self._update_gateway(force, notify_result, None)

    def _update_gateway(
        self, force: bool, notify_result: bool, components: ComponentsManifest | None,
    ) -> UpdateOutcome:
        base = self._require_release_base()
        old_target, old_version = self._release()
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.paths.releases.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="codex-tg-update-", dir=self.paths.root) as temp_name:
            temp = Path(temp_name)
            manifest = fetch_signed_gateway_manifest(
                base, self.paths.release_public_key, temp, self._downloader
            )
            prevent_downgrade("Gateway", old_version, manifest.version, self.locale)
            if manifest.version == old_version and not force:
                message = self._t("current", version=manifest.version)
                notified = self._notifier(message) if notify_result else False
                return UpdateOutcome("force" if force else "gateway", "SUCCESS", message, notified, manifest.version)

            if components is None:
                components = fetch_signed_components_manifest(
                    self._components_url(), self.paths.release_public_key, temp, self._downloader,
                    allow_insecure=self._allow_insecure, optional=int(manifest.version.split(".")[0]) < 4,
                )
            installed = probe_codex(old_target, old_target / ".venv", self._codex_components_prober)
            if components is not None:
                check_codex_target(installed, components.codex.version, components.codex.cli_version, self.locale)

            self._progress(self._t("gateway", old=old_version, version=manifest.version), send_notification=notify_result)
            archive = temp / manifest.archive
            self._downloader(f"{base}/{manifest.archive}", archive, 128 * 1024 * 1024)
            verify_sha256_and_size(archive, manifest.sha256, manifest.size)
            staging = stage_gateway_release(
                self.paths,
                archive=archive,
                manifest=manifest,
                components=components,
                old_target=old_target,
                installed=installed,
                prober=self._codex_components_prober,
                base_env=self.env,
                allow_insecure=self._allow_insecure,
                downloader=self._downloader,
                backup_runner=self._backup_runner,
                venv_builder=self._venv_builder,
                selftest_runner=self._selftest_runner,
                progress_cb=lambda msg: self._progress(msg, send_notification=False),
            )

            self._switch_gateway(staging, manifest.version, old_version)
            message = self._t("complete", old=old_version, version=manifest.version)
            notified = self._notifier(message) if notify_result else False
            return UpdateOutcome("force" if force else "gateway", "SUCCESS", message, notified, manifest.version)

    def _switch_gateway(self, staging: Path, version: str, old_version: str) -> None:
        # Keep an immutable previous target even for a forced same-version rebuild.
        final = self.paths.releases / version
        if final.exists():
            final = self.paths.releases / f"{version}-{time.time_ns()}"
        staging.replace(final)
        relocate_venv_scripts(staging / ".venv", final / ".venv")
        paths = self.paths
        production = paths.root == host.ROOT
        if production:
            from .deployment import install_request_units, sync_request_socket, write_env
            from .migrate_helper import parse_env_file

            unit = (final / "systemd" / host.SERVICE).read_text("utf-8").splitlines()
            if [line for line in unit if line.startswith("User=")] != ["User=codex-tg"]:
                raise RuntimeError("UNSAFE_GATEWAY_UNIT")
        pending = paths.root / "pending.json"
        was_active = self._pause_service()
        try:
            snapshot = recovery.capture(
                paths, active=was_active, enabled=self._systemctl(["is-enabled", "--quiet", host.SERVICE]) == 0,
                reason="signed-update",
            )
            atomic_write_bytes(pending, json.dumps({"previous": snapshot.name, "manager": final.name}).encode())
        except BaseException:
            if was_active:
                self._systemctl_checked("restart", host.SERVICE)
            raise
        try:
            if (final / "config-template-public.pem").is_file():
                if production:
                    from .crypto import load_ed25519_public_key

                    load_ed25519_public_key(final / "config-template-public.pem")
                atomic_copy(final / "config-template-public.pem", paths.config_public_key, 0o644)
            if production:
                config = parse_env_file(paths.env_file)
                config["CODEX_TG_VERSION"] = version
                write_env(paths.env_file, config)
            switch_symlink(paths.current, final)
            atomic_copy(final / "systemd" / host.SERVICE, paths.service_unit, 0o644)
            atomic_copy(final / "systemd" / host.UPDATE, paths.update_unit, 0o644)
            atomic_copy(final / "bin/codex-tg-updater", paths.updater_bin, 0o755)
            if production:
                install_request_units(paths, final, signed=True)
            self._systemctl_checked("daemon-reload")
            if production:
                sync_request_socket(paths, enabled=True)
            self._resume_service(was_active, version)
            receipt = {"version": version, "previous": snapshot.name, "source": False}
            if production:
                receipt["update_request"] = True
            atomic_write_bytes(paths.root / "installation.json", json.dumps(receipt).encode())
            pending.unlink()
        except BaseException as exc:
            if not pending.exists():
                raise
            try:
                if was_active:
                    self._systemctl_checked("stop", host.SERVICE)
                if production:
                    sync_request_socket(paths, enabled=False)
                recovery.restore(paths, snapshot)
                self._systemctl_checked("daemon-reload")
                if production:
                    sync_request_socket(paths, enabled=None)
                self._resume_service(was_active, old_version)
                pending.unlink(missing_ok=True)
                _fsync_dir(paths.root)
            except BaseException as rollback_exc:
                if not was_active:
                    raise RuntimeError(text("source.recover_failed", self.locale, path=snapshot)) from rollback_exc
                raise RuntimeError(self._t("rollback_error", engine="Gateway", reason=exc, error=rollback_exc)) from exc
            raise RuntimeError(self._t("gateway_rollback", reason=exc, old=old_version)) from exc
        # Workers may already have confirmed new updates once pending.json
        # vanishes. Report durability failures outside the rollback boundary.
        _fsync_dir(paths.root)

    def _keep_newer(self, mode: str, exc: DowngradeRefused, notify: bool) -> UpdateOutcome:
        detail = str(exc)
        return UpdateOutcome(mode, "SUCCESS", detail, self._notifier(detail) if notify else False, exc.installed)

    def update_codex(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Keep the force argument for callers. It never authorizes a component downgrade."""
        self._progress(self._t("codex"), send_notification=notify_result)
        try:
            return self._update_codex(self._signed_components(), notify_result)
        except DowngradeRefused as exc:
            return self._keep_newer("codex", exc, notify_result)

    def _update_codex(self, components: ComponentsManifest, notify_result: bool) -> UpdateOutcome:
        release, gateway_version = self._release()
        old = probe_codex(release, release / ".venv", self._codex_components_prober)
        target = components.codex
        check_codex_target(old, target.version, target.cli_version, self.locale)
        with scoped_install_network(self.paths.root, base_env=self.env) as (update_env, net_root):
            self._backup_runner(release, "before-codex-update")

            candidate = release / f".venv.candidate-{os.getpid()}"
            try:
                self._progress(self._t("build"), send_notification=False)
                built = self._venv_builder(
                    release,
                    candidate,
                    update_env,
                    components=components,
                    work_dir=net_root,
                    allow_insecure=self._allow_insecure,
                    downloader=self._downloader,
                    credentials_path=self.paths.credentials_path,
                )
                host.make_code_readable(candidate)
                versions = check_candidate(
                    release, candidate, built, self._codex_components_prober, target.version, target.cli_version,
                )

                selftest_script = release / "bin" / "codex-tg-selftest"
                if not selftest_script.is_file():
                    raise RuntimeError("MISSING_CANDIDATE_SELFTEST")
                self._progress(self._t("test", engine="Codex CLI / SDK"), send_notification=False)
                iso_env = isolated_selftest_env(self.env, self.paths, net_root)
                self._selftest_runner(
                    venv_python_path(candidate),
                    selftest_script,
                    iso_env,
                    engine="codex",
                    credentials_path=self.paths.credentials_path,
                )
            except Exception as exc:
                shutil.rmtree(candidate, ignore_errors=True)
                raise RuntimeError(self._t("rejected", reason=self._sanitize(str(exc)))) from None

            wrapper_backup = backup_file(self.paths.cli_wrapper, net_root)
            was_active = self._pause_service()
            venv_backup: Path | None = None
            activated = False
            try:
                if was_active:
                    self._progress(self._t("switch", engine="Codex"), send_notification=False)
                venv_backup = activate_runtime_venv(release, candidate)
                activated = True
                install_cli_wrapper(self.paths.cli_wrapper, self.paths.current)
                self._cli_wrapper_verifier(self.paths.cli_wrapper, update_env)
                self._resume_service(was_active, gateway_version)
            except Exception as exc:
                rollback_codex_switch(
                    self.paths,
                    release=release,
                    venv_backup=venv_backup,
                    activated=activated,
                    was_active=was_active,
                    wrapper_backup=wrapper_backup,
                    systemctl=self._systemctl,
                    health_checker=self._health_checker,
                    original_exc=exc,
                    locale=self.locale,
                )

        message = self._t("codex_ok", old=old.sdk, version=versions.sdk, previous=old.runtime,
                          runtime=versions.runtime, wrapper=self.paths.cli_wrapper)
        notified = self._notifier(message) if notify_result else False
        return UpdateOutcome("codex", "SUCCESS", message, notified, versions.sdk)

    def update_claude(self, force: bool = False, *, notify_result: bool = True) -> UpdateOutcome:
        """Upgrade the managed Claude binary without downgrading, including forced calls."""
        if not self._claude_enabled:
            raise RuntimeError(self._t("disabled"))
        self._progress(self._t("claude"), send_notification=notify_result)
        try:
            return self._update_claude(self._signed_components(), notify_result)
        except DowngradeRefused as exc:
            return self._keep_newer("claude", exc, notify_result)

    def _update_claude(self, components: ComponentsManifest, notify_result: bool) -> UpdateOutcome:
        release, gateway_version = self._release()
        claude_root = self.paths.claude_dir
        old_target = self._check_claude(components)
        claude_manifest = components.claude
        with scoped_install_network(self.paths.root, base_env=self.env) as (_net_env, net_root):
            self._backup_runner(release, "before-claude-update")

            candidate = self._claude_preparer(
                claude_manifest,
                claude_root,
                allow_insecure=self._allow_insecure,
                downloader=self._downloader,
            )

            if probe_claude(candidate, self._claude_version_prober) != claude_manifest.version:
                raise RuntimeError("CLAUDE_CANDIDATE_VERSION_MISMATCH")
            selftest_script = release / "bin" / "codex-tg-selftest"
            if not selftest_script.is_file():
                raise RuntimeError("MISSING_CANDIDATE_SELFTEST")
            self._progress(self._t("test", engine="Claude Code CLI"), send_notification=False)
            iso_env = isolated_selftest_env(
                self.env, self.paths, net_root, extra={"CODEX_TG_CLAUDE_BIN": str(candidate)}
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
                raise RuntimeError(self._t("claude_error", reason=self._sanitize(str(exc)))) from None

        was_active = self._pause_service()
        try:
            if was_active:
                self._progress(self._t("switch", engine="Claude"), send_notification=False)
            activate_claude_binary(candidate, claude_root)
            self._resume_service(was_active, gateway_version)
        except Exception as exc:
            rollback_claude_switch(
                self.paths,
                claude_root=claude_root,
                old_target=old_target,
                was_active=was_active,
                systemctl=self._systemctl,
                health_checker=self._health_checker,
                original_exc=exc,
                locale=self.locale,
            )

        detail = self._t("claude_ok", version=claude_manifest.version)
        notified = self._notifier(detail) if notify_result else False
        return UpdateOutcome("claude", "SUCCESS", detail, notified, claude_manifest.version)

    def update_all(self, force: bool = False) -> UpdateOutcome:
        """Sequentially upgrade Gateway → Codex → Claude with per-step rollback protection."""
        self._progress(self._t("all"), send_notification=True)
        # All steps consume one verified manifest. Check Claude before the first Gateway swap.
        # Gateway staging checks Codex, and the component step re-probes the now active venv.
        components = self._signed_components()
        if self._claude_enabled:
            self._check_claude(components)
        gw_res = self._update_gateway(force, False, components)
        self._progress(self._t("codex"), send_notification=False)
        codex_res = self._update_codex(components, False)
        results = [("Gateway", gw_res), ("Codex", codex_res)]
        if self._claude_enabled:
            self._progress(self._t("claude"), send_notification=False)
            results.append(("Claude", self._update_claude(components, False)))
        summary = "\n\n".join([self._t("summary"), *(
            self._t("entry", index=i, engine=name, detail=result.detail)
            for i, (name, result) in enumerate(results, start=1)
        )])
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
            detail = self._t("busy")
            notified = self._notifier(detail)
            return UpdateOutcome(normalized_mode, "SKIPPED", detail, notified)

        self._active_context = (update_id, normalized_mode)
        try:
            with updater_lock:
                write_update_status(
                    self.paths.update_status_path, update_id, normalized_mode, "RUNNING", self._t("running")
                )
                activity_lock = (acquire_updater_lock(self.paths.data_dir / "activity.lock")
                                 if self.paths.root == host.ROOT else acquire_activity(self.paths.data_dir, exclusive=True))
                if activity_lock is None:
                    detail = self._t("active")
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
                    detail = self._t("failure", reason=safe_msg[:900], mode=normalized_mode)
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
