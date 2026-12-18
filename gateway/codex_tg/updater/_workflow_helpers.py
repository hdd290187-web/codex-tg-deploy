"""Stateless workflow helpers: default probes, signed manifest fetching, and rollback steps."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from ..backups import Backups
from . import host
from .claude_bin import activate_claude_binary
from .crypto import (
    parse_components_manifest,
    parse_gateway_manifest,
    safe_extract,
    verify_ed25519_file,
)
from .io_ops import (
    restore_file,
    scoped_install_network,
    switch_symlink,
)
from .messages import text
from .models import (
    ComponentsManifest,
    GatewayManifest,
    UpdaterPaths,
    parse_semver,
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
CodexProber = Callable[[Path, Path], dict[str, Any]]


class CodexVersions(NamedTuple):
    sdk: str
    cli: str
    runtime: str


class DowngradeRefused(RuntimeError):
    """A single-component request may keep a newer version. A combined switch must abort."""

    def __init__(self, engine: str, installed: str, target: str, locale: str) -> None:
        self.installed = installed
        code = engine.upper().replace(" ", "_") + "_DOWNGRADE_REFUSED"
        detail = text("update.older", locale, engine=engine, old=installed, version=target)
        super().__init__(f"{code}: {detail}")


def require_version(value: object, component: str) -> str:
    if not isinstance(value, str) or len(value) > 64 or not host.VERSION_RE.fullmatch(value.strip()):
        raise RuntimeError(f"{component}_VERSION_UNKNOWN")
    return value.strip()


def prevent_downgrade(engine: str, installed: str, target: str, locale: str) -> None:
    old, new = parse_semver(installed), parse_semver(target)
    if old is None or new is None:
        raise RuntimeError(f"{engine.upper().replace(' ', '_')}_VERSION_UNKNOWN")
    if old > new:
        raise DowngradeRefused(engine, installed, target, locale)


def codex_versions(data: object) -> CodexVersions:
    # cli_version is an unrelated global PATH lookup. The updater replaces the bundled runtime.
    if not isinstance(data, dict):
        raise RuntimeError("CODEX_VERSION_UNKNOWN")
    sdk = require_version(data.get("sdk"), "CODEX_SDK")
    cli = require_version(data.get("runtime_package"), "CODEX_CLI")
    runtime = data.get("runtime_version")
    if not isinstance(runtime, str) or runtime.strip() not in (cli, f"codex-cli {cli}"):
        raise RuntimeError("CODEX_CLI_VERSION_UNKNOWN")
    if "paired" in data and data["paired"] is not (sdk == cli):
        raise RuntimeError("CODEX_VERSION_UNKNOWN")
    return CodexVersions(sdk, cli, runtime.strip())


def probe_codex(release: Path, venv: Path, prober: CodexProber) -> CodexVersions:
    python = venv_python_path(venv)
    try:
        if not python.is_file():
            raise FileNotFoundError
        data = prober(python, release)
    except Exception:
        # Never pass through untrusted tool output, paths or environment details.
        raise RuntimeError("CODEX_VERSION_UNKNOWN") from None
    return codex_versions(data)


def check_codex_target(old: CodexVersions, sdk: str, cli: str, locale: str) -> None:
    prevent_downgrade("Codex SDK", old.sdk, sdk, locale)
    prevent_downgrade("Codex CLI", old.cli, cli, locale)
    if sdk != cli:
        raise RuntimeError("CODEX_CLI_VERSION_MISMATCH")


def check_candidate(
    release: Path, venv: Path, built: dict[str, Any] | None, prober: CodexProber, sdk: str, cli: str,
) -> CodexVersions:
    # Legacy lock-only builders return None. Probe the actual candidate, never fill in wanted versions.
    actual = probe_codex(release, venv, prober) if built is None else codex_versions(built)
    if (actual.sdk, actual.cli) != (sdk, cli):
        raise RuntimeError("CODEX_CANDIDATE_VERSION_MISMATCH")
    return actual


def _locked_codex(release: Path) -> tuple[str, str]:
    """Pre-v4 releases can use the authenticated archive's lock instead of signed wheels."""
    pins: dict[str, str] = {}
    try:
        lines = (release / "requirements.lock").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise RuntimeError("CODEX_LOCK_VERSION_UNKNOWN") from None
    for line in lines:
        name, _, version = line.partition("#")[0].partition("==")
        name = name.strip().lower().replace("_", "-")
        if name in ("openai-codex", "openai-codex-cli-bin"):
            if name in pins:
                raise RuntimeError("CODEX_LOCK_VERSION_UNKNOWN")
            pins[name] = require_version(version, "CODEX_LOCK")
    return (require_version(pins.get("openai-codex"), "CODEX_SDK"),
            require_version(pins.get("openai-codex-cli-bin"), "CODEX_CLI"))


def probe_claude(target: Path | None, prober: VersionProber) -> str:
    try:
        if target is None or not target.is_file():
            raise FileNotFoundError
        output = prober(target).strip().removesuffix(" (Claude Code)")
    except Exception:
        raise RuntimeError("CLAUDE_VERSION_UNKNOWN") from None
    return require_version(output, "CLAUDE")


def default_systemctl(args: Sequence[str]) -> int:
    """Invoke ``systemctl`` and return its process exit code."""
    proc = subprocess.run(["systemctl", *[str(a) for a in args]], check=False)
    return int(proc.returncode)


def default_backup_for(paths: UpdaterPaths, reason: str) -> None:
    """Create an encrypted pre-update backup snapshot if ``gateway.db`` exists."""
    if not paths.database_path.is_file():
        return
    if paths.root == host.ROOT and sys.platform == "linux" and os.geteuid() == 0:
        # Never open writable agent state, or create a service backup key, as root.
        subprocess.run([
            sys.executable, "-I", "-B", "-c",
            "import sys;sys.path.insert(0,sys.argv[1]);from pathlib import Path;"
            "from codex_tg.backups import Backups;"
            "Backups(Path(sys.argv[2]),codex_home=Path(sys.argv[3]),managed_environment=True).create(sys.argv[4])",
            str(paths.current), str(paths.data_dir), str(paths.codex_home), reason,
        ], check=True, timeout=120, cwd="/", env={"PATH": host.SYSTEM_PATH, "HOME": str(host.HOME)}, **host.service_identity())
        return
    Backups(paths.data_dir, paths.env_file, codex_home=paths.codex_home).create(reason)


def default_verify_cli_wrapper(
    wrapper: Path,
    env: Mapping[str, str],
    credentials_path: Path,
) -> None:
    """Check the activated wrapper against the installed SDK and CLI pair."""
    if sys.platform == "win32":
        # Development hosts cannot execute the generated POSIX shell script.
        lines = wrapper.read_text(encoding="utf-8").splitlines()
        commands = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
        if (len(commands) != 1 or not commands[0].startswith('exec "')
                or '/.venv/bin/python" -I -B "' not in commands[0]
                or not commands[0].endswith('/codex_tg/components.py" --exec-codex "$@"')):
            raise RuntimeError("managed codex CLI wrapper content invalid")
        return
    managed = sys.platform == "linux" and wrapper == host.WRAPPER
    expected = host.installed_codex_version(host.ROOT / "current") if managed else None
    try:
        output = _probe_output(wrapper, ["--version"], env)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("CODEX_CLI_VERSION_UNKNOWN") from None
    if expected is not None and output not in (expected, f"codex-cli {expected}"):
        raise RuntimeError("CODEX_CLI_VERSION_MISMATCH")


def _probe_output(executable: Path, args: list[str], env: Mapping[str, str]) -> str:
    """Run a managed version probe without operator credentials, global tools or a real home."""
    identity: dict[str, Any] = {}
    is_wrapper = executable == host.WRAPPER
    with tempfile.TemporaryDirectory(prefix="codex-tg-version-") as home:
        if sys.platform == "linux" and (is_wrapper or (os.geteuid() == 0 and executable.is_relative_to(host.ROOT))):
            identity = host.service_identity()
            os.chown(home, identity["user"], identity["group"])
        probe_env = {"PATH": "", "LANG": "C.UTF-8", "HOME": home, "USERPROFILE": home}
        if is_wrapper:
            probe_env.update(CODEX_HOME=home, OTEL_SDK_DISABLED="true", DO_NOT_TRACK="1")
        if sys.platform == "win32":
            probe_env.update({k: env[k] for k in ("SYSTEMROOT", "WINDIR") if k in env})
        result: subprocess.CompletedProcess[str] = subprocess.run(
            [str(executable), *args], check=True, capture_output=True, text=True,
            timeout=20 if is_wrapper else 30, cwd=home, env=probe_env, **identity,
        )
        return result.stdout.strip()


def default_probe_claude_version(binary: Path, env: Mapping[str, str]) -> str:
    return _probe_output(binary, ["--version"], env)


def default_probe_codex_components(
    python: Path,
    release: Path,
    env: Mapping[str, str],
    credentials_path: Path,
) -> dict[str, Any]:
    """Use the managed script directly. An empty PATH disables its optional global CLI lookup."""
    # importlib.metadata.version alone can select the first of several installed distributions.
    venv = python.parent.parent
    managed = sys.platform == "linux" and release.is_relative_to(host.ROOT) and venv == release / ".venv"
    expected = host.installed_codex_version(release) if managed else None
    script = release / "codex_tg" / "components.py"
    parsed = json.loads(_probe_output(python, ["-I", "-B", str(script)], env))
    if not isinstance(parsed, dict):
        raise RuntimeError("CODEX_VERSION_UNKNOWN")
    if expected is not None and (parsed.get("sdk"), parsed.get("runtime_package")) != (expected, expected):
        raise RuntimeError("CODEX_VERSION_UNKNOWN")
    if "runtime_path" in parsed and not Path(parsed["runtime_path"]).resolve().is_relative_to(venv.resolve()):
        raise RuntimeError("CODEX_VERSION_UNKNOWN")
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
    old_target: Path,
    installed: CodexVersions,
    prober: CodexProber,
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
        if components is None:
            sdk, cli = _locked_codex(staging)
            check_codex_target(installed, sdk, cli, base_env["CODEX_TG_LANGUAGE"])
        else:
            sdk, cli = components.codex.version, components.codex.cli_version
        backup_runner(old_target, "before-gateway-update")

        with scoped_install_network(paths.root, base_env=base_env) as (update_env, net_root):
            built = venv_builder(
                staging,
                staging / ".venv",
                update_env,
                components=components,
                work_dir=net_root,
                allow_insecure=allow_insecure,
                downloader=downloader,
                credentials_path=paths.credentials_path,
            )
            host.make_code_readable(staging)
            check_candidate(staging, staging / ".venv", built, prober, sdk, cli)
            selftest_script = staging / "bin" / "codex-tg-selftest"
            if not selftest_script.is_file():
                raise RuntimeError("MISSING_CANDIDATE_SELFTEST")
            progress_cb(text("update.test", base_env["CODEX_TG_LANGUAGE"], engine="Gateway"))
            iso_env = isolated_selftest_env(base_env, paths, net_root)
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
    was_active: bool = True,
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
    if old_target is not None and was_active:
        systemctl(["restart", host.SERVICE])
        try:
            health_checker(old_version)
        except Exception as rollback_exc:
            raise RuntimeError(
                f"update failed ({original_exc}); rollback health check also failed ({rollback_exc})"
            ) from original_exc
        raise RuntimeError(f"update failed ({original_exc}); rolled back to {old_version}") from original_exc
    raise original_exc


def _finish_component_rollback(
    paths: UpdaterPaths, engine: str, original_exc: Exception, locale: str, was_active: bool,
    systemctl: SystemctlRunner, health_checker: HealthChecker,
) -> NoReturn:
    if not was_active:
        raise RuntimeError(f"{engine}: {text('source.recovered', locale)} {original_exc}") from None
    try:
        if systemctl(["restart", host.SERVICE]) != 0:
            raise RuntimeError("ROLLBACK_RESTART_FAILED")
        health_checker(current_version(paths))
    except Exception as rollback_exc:
        raise RuntimeError(
            text("update.rollback_error", locale, engine=engine, reason=original_exc, error=rollback_exc)
        ) from None
    raise RuntimeError(text("update.rollback", locale, engine=engine, reason=original_exc)) from None


def rollback_codex_switch(
    paths: UpdaterPaths,
    *,
    release: Path,
    venv_backup: Path | None,
    wrapper_backup: Path | None,
    systemctl: SystemctlRunner,
    health_checker: HealthChecker,
    original_exc: Exception,
    locale: str = "zh-CN",
    activated: bool = True,
    was_active: bool = True,
) -> NoReturn:
    """Restore previous ``.venv`` and CLI wrapper after a failed Codex switch."""
    if activated:
        if was_active and systemctl(["stop", host.SERVICE]) != 0:
            raise RuntimeError("ROLLBACK_STOP_FAILED") from original_exc
        restore_runtime_venv(release, venv_backup)
    restore_file(wrapper_backup, paths.cli_wrapper)
    _finish_component_rollback(paths, "Codex", original_exc, locale, was_active, systemctl, health_checker)


def rollback_claude_switch(
    paths: UpdaterPaths,
    *,
    claude_root: Path,
    old_target: Path | None,
    systemctl: SystemctlRunner,
    health_checker: HealthChecker,
    original_exc: Exception,
    locale: str = "zh-CN",
    was_active: bool = True,
) -> NoReturn:
    """Restore previous ``claude/current`` binary link after a failed Claude switch."""
    if was_active and systemctl(["stop", host.SERVICE]) != 0:
        raise RuntimeError("ROLLBACK_STOP_FAILED") from original_exc
    if old_target is not None and old_target.exists():
        activate_claude_binary(old_target, claude_root)
    else:
        (claude_root / "current").unlink(missing_ok=True)
    _finish_component_rollback(paths, "Claude", original_exc, locale, was_active, systemctl, health_checker)


__all__ = [
    "BackupRunner",
    "ClaudePreparer",
    "CliWrapperVerifier",
    "CodexProber",
    "CodexVersions",
    "DowngradeRefused",
    "HealthChecker",
    "SelftestRunner",
    "SystemctlRunner",
    "VenvBuilder",
    "VersionProber",
    "check_candidate",
    "check_codex_target",
    "default_backup_for",
    "default_probe_claude_version",
    "default_probe_codex_components",
    "default_systemctl",
    "default_verify_cli_wrapper",
    "fetch_signed_components_manifest",
    "fetch_signed_gateway_manifest",
    "prevent_downgrade",
    "probe_claude",
    "probe_codex",
    "require_version",
    "rollback_claude_switch",
    "rollback_codex_switch",
    "rollback_gateway_switch",
    "stage_gateway_release",
]
