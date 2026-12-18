"""One offline transaction for source installation, signed installation and migration."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..credentials import Credentials, endpoint_ready, official_base_url, unique_json_object, validate_key, validate_url
from . import host, io_ops, mode_guard, recovery, update_request
from .config_init import initialize_configurations, validate_bot_identity
from .crypto import load_ed25519_public_key, verify_sha256_and_size
from .io_ops import _fsync_dir, atomic_copy, atomic_write_bytes, switch_symlink
from .messages import CommandParser, text
from .migrate_helper import migrate_configurations, parse_env_file
from .models import UpdaterPaths, parse_semver
from .probe import current_version, wait_healthy
from .runtime import install_cli_wrapper, relocate_venv_scripts


def systemctl(*args: str, check: bool = True) -> bool:
    return subprocess.run(["systemctl", *args], check=check, capture_output=True, timeout=100).returncode == 0


def request_files(paths: UpdaterPaths) -> tuple[Path, ...]:
    return paths.request_socket_unit, paths.request_handler_unit, paths.request_helper


def install_request_units(paths: UpdaterPaths, release: Path, *, signed: bool) -> None:
    """Install the one-shot broker only for a deployment with a pinned update source."""
    if not signed:
        sync_request_socket(paths, enabled=False)
        for path in request_files(paths):
            path.unlink(missing_ok=True)
        return
    load_ed25519_public_key(paths.release_public_key)
    atomic_copy(release / "codex_tg/updater/update_request.py", paths.request_helper, 0o700)
    for unit in (paths.request_handler_unit, paths.request_socket_unit):
        atomic_copy(release / "systemd" / unit.name, unit, 0o644)


def sync_request_socket(paths: UpdaterPaths, *, enabled: bool | None) -> None:
    """Only a Gateway start pulls in the listener. Never bring up an inactive service."""
    if enabled is None:
        marker = paths.root / "installation.json"
        receipt = json.loads(marker.read_bytes()) if marker.is_file() else {}
        enabled = (receipt.get("source") is False and receipt.get("update_request") is True
                   and not receipt.get("uninstalled"))
    if enabled:
        if any(not entry.is_file() for entry in request_files(paths)):
            raise RuntimeError("INCOMPLETE_UPDATE_REQUEST")
        systemctl("enable", update_request.SOCKET_UNIT)
    elif paths.request_socket_unit.is_file():
        systemctl("disable", "--now", update_request.SOCKET_UNIT)


def write_env(path: Path, settings: Mapping[str, str]) -> None:
    lines = []
    for name, value in settings.items():
        if not name.isidentifier() or not name.isascii() or any(ch in value for ch in "\r\n\0"):
            raise ValueError("INVALID_ENVIRONMENT")
        lines.append(f"{name}=" + json.dumps(value, ensure_ascii=False))
    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode(), mode=0o600)


def apply_policy(values: Mapping[str, str], *, previous: Mapping[str, str], version: str,
                 auth: str, claude: bool, legacy: bool, bot_language: str | None = None, paths: UpdaterPaths | None = None) -> dict[str, str]:
    """Only a previous owner-managed environment can preserve a full-access opt-in."""
    result = dict(values)
    paths = paths or UpdaterPaths(codex_home=host.HOME / ".codex")
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH",
                 "CODEX_TG_ROOT", "CODEX_TG_ENV_FILE", "CODEX_TG_UPDATER_BIN", "CODEX_TG_SERVICE_UNIT",
                 "CODEX_TG_UPDATE_UNIT", "CODEX_TG_CLI_WRAPPER", "CODEX_TG_VERSION_FILE"):
        result.pop(name, None)
    mode = "workspace"
    if not legacy and previous.get("CODEX_TG_EXECUTION_MODE") == "full":
        mode = "full"
    result.update({
        "HOME": str(host.HOME), "CODEX_HOME": str(host.HOME / ".codex"),
        "CODEX_TG_WORKSPACE_ROOT": str(host.HOME / "workspaces"),
        "CODEX_TG_EXECUTION_MODE": mode, "CODEX_TG_VERSION": version,
        "CODEX_TG_DATABASE": str(paths.database_path),
        "CODEX_TG_UPLOAD_DIR": str(paths.uploads_dir),
        "CODEX_TG_CONFIG_PUBLIC_KEY": str(paths.config_public_key),
        "CODEX_TG_RELEASE_PUBLIC_KEY": str(paths.release_public_key),
        "CODEX_TG_LOG_DIR": str(paths.logs_dir),
        "CODEX_TG_ENABLE_CLAUDE": "1" if claude else "0",
        "CODEX_TG_AUTH": "login" if auth == "login" else "api_key",
        "CODEX_TG_TIMEZONE": previous.get("CODEX_TG_TIMEZONE") or ("Asia/Shanghai" if legacy else "UTC"),
    })
    # CLI and system locales never select the Telegram desktop/mobile language.
    result.pop("CODEX_TG_LANGUAGE", None)
    result.pop("CODEX_TG_BOT_LANGUAGE", None)
    preference = bot_language or previous.get("CODEX_TG_BOT_LANGUAGE")
    if legacy and not preference:
        preference = previous.get("CODEX_TG_LANGUAGE") or "zh-CN"
    if preference:
        result["CODEX_TG_BOT_LANGUAGE"] = preference if preference in {"en", "zh-CN"} else "en"
    unbound_key = result.pop("CODEX_TG_UNBOUND_API_KEY", None)
    if auth == "unconfigured" or unbound_key:
        # Never send an unbound legacy key to a guessed (even official) endpoint.
        result.pop("CODEX_TG_API_KEY", None)
        result.pop("CODEX_TG_BASE_URL", None)
        print(text("source.rebind"), file=sys.stderr)
    unbound_claude = result.pop("CODEX_TG_UNBOUND_CLAUDE_KEY", None)
    if unbound_claude or (legacy and not result.get("ANTHROPIC_BASE_URL")
                          and any(result.get(key) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))):
        result.pop("ANTHROPIC_API_KEY", None)
        result.pop("ANTHROPIC_AUTH_TOKEN", None)
        result.pop("ANTHROPIC_BASE_URL", None)
        if not (unbound_key or auth == "unconfigured"):
            print(text("source.rebind"), file=sys.stderr)
    if claude:
        result["CODEX_TG_CLAUDE_BIN"] = str(paths.claude_dir / "current")
    else:
        result.pop("CODEX_TG_CLAUDE_BIN", None)
    return result


def prepare_home(paths: UpdaterPaths, ids: tuple[int, int]) -> None:
    if sys.platform != "linux":
        raise RuntimeError("LINUX_REQUIRED")
    # Publish a new service home only after its ownership is correct. An
    # interruption before chown must not leave a root-owned HOME that blocks rollback.
    if not host.HOME.exists():
        with tempfile.TemporaryDirectory(prefix=".codex-tg-home-", dir=host.HOME.parent) as temporary:
            candidate = Path(temporary) / "home"
            candidate.mkdir(mode=0o700)
            os.chown(candidate, *ids, follow_symlinks=False)
            candidate.rename(host.HOME)
            _fsync_dir(host.HOME.parent)
    paths.logs_dir.mkdir(mode=0o700, exist_ok=True)
    for directory in (host.HOME, paths.logs_dir):
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if directory == host.HOME:
                for name in (".codex", "workspaces"):
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                    child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        os.fchmod(child, 0o700)
                        os.fchown(child, *ids)
                    finally:
                        os.close(child)
            os.fchmod(fd, 0o700)
            os.fchown(fd, *ids)
        finally:
            os.close(fd)


def retain_legacy_state(work: UpdaterPaths) -> None:
    """Filter only the private staging copy. Unknown administrator files stay offline."""
    live = {"gateway.db", "gateway.db-wal", "gateway.db-shm", "gateway.db-journal", "inbox.key",
            "credentials.json", "codex-pre-instructions.txt", "codex-pre-instructions.versions",
            "uploads", "task-output", "delivered-files", "claude"}
    for folder, allowed in ((work.data_dir, live), (work.claude_settings_path.parent, {"settings.json", "projects"})):
        if folder.is_dir():
            for item in folder.iterdir():
                if item.name in allowed:
                    continue
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()


def save_legacy_home(snapshot: Path, home: Path) -> None:
    """Only ENOENT is optional. Keep root's private originals out of the new home."""
    host.check_directory(home)
    for name in ("config.toml", ".env", "auth.json"):
        old = home / name
        host.check_file(old)
        try:
            info = old.lstat()
        except FileNotFoundError:
            continue
        if info.st_size > 8 * 1024 * 1024:
            raise RuntimeError("UNSAFE_LEGACY_CONFIG")
        content = old.read_bytes()
        saved = snapshot / ("legacy-" + name)
        atomic_write_bytes(saved, content)
        if old.read_bytes() != content or saved.read_bytes() != content:
            raise RuntimeError("LEGACY_CONFIG_CHANGED")


def verify_legacy_config(snapshot: Path, home: Path) -> None:
    host.check_directory(home)
    old = home / "config.toml"
    saved = snapshot / "legacy-config.toml"
    host.check_file(old)
    host.check_file(saved, private=True)
    if old.exists() != saved.exists() or (old.is_file() and old.read_bytes() != saved.read_bytes()):
        raise RuntimeError("LEGACY_CONFIG_CHANGED")


def validate_data_paths(values: Mapping[str, str], paths: UpdaterPaths) -> None:
    """Never reset an external data path or strand absolute attachment references."""
    if values.get("CODEX_TG_DATABASE", str(paths.database_path)) != str(paths.database_path):
        raise RuntimeError("CUSTOM_DATABASE_REQUIRES_MANUAL_MIGRATION")
    if values.get("CODEX_TG_UPLOAD_DIR", str(paths.uploads_dir)) != str(paths.uploads_dir):
        raise RuntimeError("CUSTOM_UPLOAD_DIR_REQUIRES_MANUAL_MIGRATION")


def prepare_config(args: argparse.Namespace, paths: UpdaterPaths, snapshot: Path, stage: Path,
                   version: str, *, legacy: bool, claude: bool) -> dict[str, str]:
    recovery.validate_snapshot(paths, snapshot)
    # Use the sealed environment paired with the copied inbox for both owner
    # and credential choices. Only the candidate env is writable here.
    work = UpdaterPaths(root=stage, codex_home=stage / "home", env_file=snapshot / "environment")
    previous = parse_env_file(work.env_file) if work.env_file.is_file() else {}
    validate_data_paths(previous, paths)
    recovery.copy_state(snapshot / "data", work.data_dir)
    work.data_dir.mkdir(mode=0o700, exist_ok=True)
    if sys.platform == "linux" and os.geteuid() == 0:
        host.private_tree(work.data_dir, (0, 0))
    work.codex_home.mkdir(mode=0o700)
    for name in (("config.toml",) if legacy else ("config.toml", ".env")):
        saved = snapshot / name
        if saved.is_file():
            shutil.copyfile(saved, work.codex_home / name)
    if legacy:
        from .migrate_helper import stage_legacy_restrictions

        # Only live application state crosses from the old root account. Keep all
        # legacy archives, decryption keys and cached templates in the private snapshot.
        retain_legacy_state(work)
        if paths.root == host.ROOT:
            verify_legacy_config(snapshot, Path("/root/.codex"))
        stage_legacy_restrictions(paths=work, root_codex=snapshot / "legacy-config.toml")
    if args.claim is not None:
        claim = json.loads(args.claim.read_bytes(), object_pairs_hook=unique_json_object)
        if int(claim["allowed_user_id"]) <= 0 or int(claim["allowed_user_id"]) != int(claim["allowed_chat_id"]):
            raise ValueError("INVALID_PRIVATE_OWNER")
        if previous and int(previous["ALLOWED_USER_ID"]) != int(claim["allowed_user_id"]):
            raise RuntimeError("OWNER_CONFLICT")
        claimed = claim.get("codex_auth") or claim.get("codex_auth_mode")
        if args.auth:
            use_login = args.auth == "login"
            # A fresh host can explicitly opt in to CLI login. Never reinterpret a
            # disconnect on a retained installation as consent to reuse its login.
            if (not previous and use_login and claimed == "unconfigured"
                    and not claim.get("api_key") and not claim.get("base_url")):
                claim["codex_auth_mode"] = claimed = "login"
            if (claimed and (claimed == "login") != use_login) or use_login == bool(claim.get("api_key")):
                raise RuntimeError("AUTH_CLAIM_CONFLICT")
            claim["codex_auth"] = "login" if use_login else "api_key"
        for prefix in ("", "claude_"):
            base, key = claim.get(prefix + "base_url"), claim.get(prefix + "api_key")
            if base and not key:
                raise ValueError("ENDPOINT_PAIR_REQUIRED")
            if key:
                claim[prefix + "base_url"] = validate_url(base or official_base_url("claude" if prefix else "codex"))
                claim[prefix + "api_key"] = validate_key(key)
        initialize_configurations(claim, paths=work, target_env=args.env_file, legacy=legacy)
    elif legacy:
        migrate_configurations(root=stage, codex_home=work.codex_home, env_file=work.env_file,
                               env_output=args.env_file, target_version=version, config_public_key=paths.config_public_key,
                               release_base_url=args.release_base, release_public_key=paths.release_public_key,
                               extra_env={key: os.environ[key] for key in (
                                   "CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS"
                               ) if key in os.environ})
    else:
        write_env(args.env_file, previous)
    if legacy and (work.data_dir / "permission-backups").exists():
        shutil.rmtree(work.data_dir / "permission-backups")
    config = parse_env_file(args.env_file)
    auth = args.auth or config.get("CODEX_TG_AUTH") or previous.get("CODEX_TG_AUTH") or "api_key"
    result = apply_policy(config, previous=previous, version=version, auth=auth, claude=claude, legacy=legacy, bot_language=args.bot_language, paths=paths)
    for name in ("activity.lock", "updater.lock"):
        (work.data_dir / name).touch(mode=0o600)
    write_env(args.env_file, result)
    return result


def run_selftest(release: Path, config: Mapping[str, str]) -> None:
    env = {**config, "PATH": host.SYSTEM_PATH, "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1"}
    if os.environ.get("CODEX_TG_LANGUAGE"):
        env["CODEX_TG_LANGUAGE"] = os.environ["CODEX_TG_LANGUAGE"]
    if os.environ.get("CODEX_TG_FORCE_SELFTEST_FAIL") == "1":
        env["CODEX_TG_FORCE_SELFTEST_FAIL"] = "1"
    cmd = [str(release / ".venv/bin/python"), "-I", "-B", str(release / "bin/codex-tg-selftest")]
    if config.get("CODEX_TG_ENABLE_CLAUDE") == "0":
        cmd.extend(["--only-engine", "codex"])
    subprocess.run(cmd, env=env, cwd=host.HOME / "workspaces", timeout=240, check=True, **host.service_identity())


def _codex_auth_hint(paths: UpdaterPaths) -> str:
    """Use only the active vault revision. Host rebinding leaves the bootstrap env unchanged."""
    unknown = "source.auth_unknown"
    path = paths.credentials_path
    try:
        # The service can replace this file while the administrator runs check.
        # Bound the read and validate the open descriptor, as in io_ops.sanitize_detail.
        if path.parent.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            return unknown
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            limit = 8 * 1024 * 1024
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                return unknown
            if not (info.st_mode & stat.S_IRUSR):
                return unknown
            if paths.root == host.ROOT and info.st_uid != host.service_identity()["user"]:
                return unknown
            raw = handle.read(limit + 1)
            if len(raw) != info.st_size:
                return unknown
        vault = Credentials._decode(raw)
        ref = vault["active"].get("codex")
        entry = vault["versions"].get(ref) if ref else None
        if not entry or entry.get("engine") != "codex":
            return unknown
        if entry.get("auth") == "unconfigured" and not entry.get("base_url") and not entry.get("api_key"):
            return "source.auth_unconfigured"
        if not endpoint_ready(entry):
            return unknown
        return "source.login_status" if entry.get("auth") == "login" else "source.api_status"
    except (OSError, ValueError, TypeError, RecursionError):
        return unknown


def check(paths: UpdaterPaths, *, version: str | None = None, attempts: int = 45) -> None:
    values = parse_env_file(paths.env_file)
    port = int(values.get("CODEX_TG_HEALTH_PORT", host.DEFAULT_PORT))
    expected = version or current_version(paths)
    expected_engines = {"codex"} if values.get("CODEX_TG_ENABLE_CLAUDE") == "0" else {"codex", "claude"}
    payload = wait_healthy(expected, health_port=port, timeout_attempts=attempts, expected_engines=expected_engines)
    if set(payload.get("engines", {})) != expected_engines:
        raise RuntimeError("ENABLED_ENGINES_MISMATCH")
    if paths.root == host.ROOT:
        host.verify_running_service()
        if values.get("CODEX_TG_RELEASE_BASE_URL") and not systemctl(
            "is-active", "--quiet", update_request.SOCKET_UNIT, check=False
        ):
            print(text("source.request_unavailable"), file=sys.stderr)
    print(text("source.ok", version=expected, port=port))
    print(text(_codex_auth_hint(paths)))
    print(text("source.mode", mode=values.get("CODEX_TG_EXECUTION_MODE", "workspace"), workspace=host.HOME / "workspaces"))


def recover(paths: UpdaterPaths, snapshot: Path, *, keep_workspace: bool = False) -> None:
    recovery.validate_snapshot(paths, snapshot)
    sync_request_socket(paths, enabled=False)
    if paths.service_unit.exists():
        if not systemctl("stop", host.SERVICE, check=False) and systemctl("is-active", "--quiet", host.SERVICE, check=False):
            raise RuntimeError("ROLLBACK_STOP_FAILED")
        systemctl("disable", host.SERVICE, check=False)
    receipt = recovery.restore(paths, snapshot)
    # A local revocation takes precedence over an older managed snapshot's full-access grant.
    # Preserve pre-4.x files byte for byte under the separate legacy rollback confirmation.
    if keep_workspace and (paths.root / "installation.json").is_file():
        restored = parse_env_file(paths.env_file)
        if restored.get("CODEX_TG_EXECUTION_MODE") == "full":
            restored["CODEX_TG_EXECUTION_MODE"] = "workspace"
            write_env(paths.env_file, restored)
            print(text("source.revoked"))
    systemctl("daemon-reload")
    sync_request_socket(paths, enabled=None)
    if receipt["enabled"]:
        systemctl("enable", host.SERVICE)
    if (snapshot / "legacy").is_dir():
        for item in recovery.legacy_proxy_files(paths):
            saved = snapshot / "legacy" / item.name
            if saved.is_dir() and not item.exists():
                with tempfile.TemporaryDirectory(dir=item.parent) as tmp:
                    copy = Path(tmp) / "proxy"
                    shutil.copytree(saved, copy)
                    copy.replace(item)
            elif saved.is_file():
                atomic_copy(saved, item, saved.stat().st_mode & 0o777)
        systemctl("daemon-reload")
    # A failure during archival can stop the proxy before a sealed copy exists.
    for unit in receipt.get("proxy_active", []):
        systemctl("enable", "--now", unit)
    if receipt["active"]:
        try:
            systemctl("restart", host.SERVICE)
            if (paths.root / "installation.json").is_file():
                check(paths)
            elif paths.root == host.ROOT:
                values = parse_env_file(paths.env_file) if paths.env_file.exists() else {}
                previous = current_version(paths)
                wait_healthy(previous, health_port=int(values.get("CODEX_TG_HEALTH_PORT", host.DEFAULT_PORT)),
                             expected_engines={"codex", "claude"} if previous.startswith("3.") else None,
                             legacy_recovery=True)
        except BaseException:
            systemctl("stop", host.SERVICE, check=False)
            raise


def install_code(stage: Path, release: Path, paths: UpdaterPaths) -> None:
    paths.releases.mkdir(mode=0o755, exist_ok=True)
    paths.releases.chmod(0o755)
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=paths.releases) as name:
        candidate = Path(name) / "release"
        shutil.copytree(stage, candidate, symlinks=True)
        host.make_code_readable(candidate)
        candidate.replace(release)
        try:
            relocate_venv_scripts(stage / ".venv", release / ".venv")
        except BaseException:
            release.replace(candidate)
            raise


def install_claude(args: argparse.Namespace, paths: UpdaterPaths) -> None:
    if not args.claude_bin:
        return
    versions = paths.claude_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    paths.claude_dir.chmod(0o755)
    versions.chmod(0o755)
    target = args.claude_bin
    if args.claude_sha256:
        target = versions / ("local-" + secrets.token_hex(8))
        atomic_copy(args.claude_bin, target, 0o700)
        verify_sha256_and_size(target, args.claude_sha256)
        target.chmod(0o755)
    elif target.resolve().parent != versions or target.is_symlink() or not args.public_key:
        raise RuntimeError("UNVERIFIED_CLAUDE_BINARY")
    host.check_file(target, must_exist=True)
    current = paths.claude_dir / "current"
    if current.exists():
        from ._workflow_helpers import default_probe_claude_version, probe_claude

        def version(binary: Path) -> str:
            return default_probe_claude_version(binary, {})

        old = parse_semver(probe_claude(current.resolve(strict=True), version))
        candidate = parse_semver(probe_claude(target, version))
        if old is None or candidate is None or candidate < old:
            raise RuntimeError("CLAUDE_DOWNGRADE_REFUSED")
    switch_symlink(current, target)


def retire_legacy_proxy(paths: UpdaterPaths, snapshot: Path) -> None:
    if paths.root != host.ROOT:
        return
    dropin_dir = paths.service_unit.parent / "codex-tg.service.d"
    with contextlib.suppress(OSError):
        dropin_dir.rmdir()
    for name in ("codex-tg-proxy-refresh.timer", "codex-tg-proxy-refresh.service", "codex-tg-proxy.service"):
        if (paths.service_unit.parent / name).is_file():
            systemctl("disable", "--now", name, check=False)
    originals = [item for item in recovery.legacy_proxy_files(paths) if item.exists()]
    if not originals:
        return
    archive = snapshot / "legacy"
    with tempfile.TemporaryDirectory(dir=snapshot.parent) as tmp:
        candidate = Path(tmp) / "legacy"
        candidate.mkdir(mode=0o700)
        for item in originals:
            if item.is_symlink():
                raise RuntimeError("UNSAFE_PROXY_FILE")
            if item.is_dir():
                shutil.copytree(item, candidate / item.name, symlinks=True)
            else:
                shutil.copy2(item, candidate / item.name)
        candidate.replace(archive)
        try:
            recovery.seal_legacy_proxy(paths, snapshot)
        except BaseException:
            archive.replace(candidate)
            raise
        for item in originals:
            if item.is_dir():
                with tempfile.TemporaryDirectory(dir=item.parent) as retired:
                    item.replace(Path(retired) / item.name)
            else:
                item.unlink()
    systemctl("daemon-reload")


def activate(args: argparse.Namespace, paths: UpdaterPaths, snapshot: Path, release: Path,
             version: str, *, legacy: bool) -> None:
    ids = host.account_ids(create=True)
    assert ids is not None
    prepare_home(paths, ids)
    install_claude(args, paths)
    with tempfile.TemporaryDirectory(prefix=".configure-", dir=paths.root) as name:
        stage = Path(name)
        values = prepare_config(args, paths, snapshot, stage, version, legacy=legacy,
                                claude=not args.codex_only and (paths.claude_dir / "current").is_file())
        host.private_tree(stage / "data", ids)
        if paths.data_dir.exists():
            paths.data_dir.replace(stage / "previous")
        (stage / "data").replace(paths.data_dir)
        recovery.save_home_files(paths, stage / "home")
        atomic_copy(args.env_file, paths.env_file, 0o600)
    for source, target in ((args.public_key, paths.release_public_key),
                           (args.config_key or release / "config-template-public.pem", paths.config_public_key)):
        if source and source.is_file():
            load_ed25519_public_key(source)
            atomic_copy(source, target, 0o644)
    (paths.service_unit.parent / "codex-tg.service.d/telegram-proxy.conf").unlink(missing_ok=True)
    switch_symlink(paths.current, release)
    start_service(paths, release, version, values)
    retire_legacy_proxy(paths, snapshot)
    atomic_write_bytes(paths.root / "installation.json", json.dumps({
        "version": version, "previous": snapshot.name, "source": not values.get("CODEX_TG_RELEASE_BASE_URL"),
        "update_request": bool(values.get("CODEX_TG_RELEASE_BASE_URL")),
    }).encode())


def start_service(paths: UpdaterPaths, release: Path, version: str, values: Mapping[str, str]) -> None:
    unit = (release / "systemd" / host.SERVICE).read_text("utf-8").splitlines()
    if [line for line in unit if line.startswith("User=")] != ["User=codex-tg"]:
        raise RuntimeError("UNSAFE_GATEWAY_UNIT")
    atomic_copy(release / "systemd" / host.SERVICE, paths.service_unit, 0o644)
    atomic_copy(release / "systemd" / host.UPDATE, paths.update_unit, 0o644)
    atomic_copy(release / "bin/codex-tg-updater", paths.updater_bin, 0o755)
    install_cli_wrapper(paths.cli_wrapper, paths.current)
    signed = bool(values.get("CODEX_TG_RELEASE_BASE_URL"))
    install_request_units(paths, release, signed=signed)
    systemctl("daemon-reload")
    sync_request_socket(paths, enabled=signed)
    run_selftest(release, values)
    systemctl("enable", host.SERVICE)
    systemctl("restart", host.SERVICE)
    check(paths, version=version)


def managed_commands(paths: UpdaterPaths) -> tuple[Path, ...]:
    return paths.service_unit, paths.update_unit, paths.updater_bin, paths.cli_wrapper


def retained_release(paths: UpdaterPaths, version: str, settings: Mapping[str, str]) -> Path:
    release = paths.current.resolve(strict=True)
    if (release.parent != paths.releases.resolve() or not parse_semver(version)
            or settings.get("CODEX_TG_VERSION") != version or not paths.database_path.is_file()
            or not paths.credentials_path.is_file() or not (paths.codex_home / "config.toml").is_file()):
        raise RuntimeError("INCOMPLETE_INSTALLATION")
    for name in (".venv/bin/python", "codex_tg/app.py", "codex_tg/components.py", "bin/codex-tg-manage",
                 "bin/codex-tg-gateway", "bin/codex-tg-selftest", "bin/codex-tg-updater",
                 "systemd/" + host.SERVICE, "systemd/" + host.UPDATE):
        if not (release / name).is_file():
            raise RuntimeError("INCOMPLETE_INSTALLATION")
    if any(path.exists() or path.is_symlink() for path in (*managed_commands(paths), *request_files(paths))):
        raise RuntimeError("INSTALL_CONFLICT")
    if paths.root == host.ROOT:
        host.assert_port_free(int(settings.get("CODEX_TG_HEALTH_PORT", host.DEFAULT_PORT)))
    return release


def require_idle_for_grant(paths: UpdaterPaths) -> None:
    # Never open a service-controlled SQLite database as the root maintenance user.
    env = {"PATH": host.SYSTEM_PATH, "LANG": "C.UTF-8"}
    if sys.platform == "win32" and "SYSTEMROOT" in os.environ:
        # CPython 3.10 on Windows needs SystemRoot to initialize its random source.
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    try:
        result = subprocess.run(
            [sys.executable, "-IBS", str(Path(__file__).with_name("mode_guard.py")), str(paths.database_path)],
            env=env, cwd=paths.data_dir, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=15, **host.service_identity(),
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("QUEUE_CHECK_FAILED") from None
    if result.returncode == mode_guard.BUSY_EXIT:
        raise RuntimeError("PENDING_GATEWAY_WORK")
    if result.returncode:
        raise RuntimeError("QUEUE_CHECK_FAILED")


def change_mode(paths: UpdaterPaths, args: argparse.Namespace) -> None:
    config = parse_env_file(paths.env_file)
    current = config.get("CODEX_TG_EXECUTION_MODE", "workspace")
    if args.mode == "full" and not args.accept_full_access:
        raise RuntimeError("FULL_ACCESS_REQUIRES_LOCAL_CONFIRMATION")
    if not args.mode or args.mode == current:
        print(text("source.mode", mode=current, workspace=host.HOME / "workspaces"))
        return
    config["CODEX_TG_EXECUTION_MODE"] = args.mode
    if args.mode != "full":
        # Revocation must still work with an active task or an unreadable queue.
        try:
            write_env(paths.env_file, config)
            systemctl("restart", host.SERVICE)
            check(paths)
        except BaseException:
            systemctl("stop", host.SERVICE)
            raise
        return
    with io_ops.shared_state_lock(paths.data_dir / "activity.lock"):
        original = paths.env_file.read_bytes()
        active = systemctl("is-active", "--quiet", host.SERVICE, check=False)
        if active:
            systemctl("stop", host.SERVICE)
        try:
            # Read only after stop. A final inbox write can arrive during shutdown.
            require_idle_for_grant(paths)
        except BaseException:
            if active:
                systemctl("start", host.SERVICE)
            raise
        try:
            write_env(paths.env_file, config)
            systemctl("restart", host.SERVICE)
            check(paths)
        except BaseException:
            try:
                atomic_write_bytes(paths.env_file, original)
                systemctl("restart", host.SERVICE)
            except BaseException:
                systemctl("stop", host.SERVICE)
                raise
            raise


def rollback_target(args: argparse.Namespace, paths: UpdaterPaths, receipt: Mapping[str, object],
                    *, interrupted: bool) -> Path:
    if not args.accept_rollback:
        raise RuntimeError("ROLLBACK_CONFIRMATION_REQUIRED")
    pointer = receipt.get("previous")
    if not isinstance(pointer, str) or not pointer.startswith("recovery-") or Path(pointer).name != pointer:
        raise RuntimeError("INVALID_SNAPSHOT")
    target = paths.root / "backups" / pointer
    saved = recovery.validate_snapshot(paths, target)
    if not interrupted and not saved["release"]:
        raise RuntimeError("NO_EARLIER_RELEASE")
    return target


def complete_transaction(paths: UpdaterPaths, *, empty: bool) -> None:
    retry = paths.root / "failed-install.json"
    if empty:
        if not retry.is_file():
            atomic_write_bytes(retry, b"{}")
    else:
        retry.unlink(missing_ok=True)
    (paths.root / "pending.json").unlink()
    _fsync_dir(paths.root)


def initialize_root(root: Path) -> None:
    """Publish the root with a retry marker, even if the first lock or snapshot fails."""
    with tempfile.TemporaryDirectory(prefix=".codex-tg-bootstrap-", dir=root.parent) as tmp:
        candidate = Path(tmp) / "root"
        candidate.mkdir()
        candidate.chmod(0o755)
        atomic_write_bytes(candidate / "failed-install.json", b"{}")
        if root.exists() or root.is_symlink():
            raise RuntimeError("INSTALL_CONFLICT")
        candidate.rename(root)
        _fsync_dir(root.parent)


def perform(args: argparse.Namespace, paths: UpdaterPaths) -> None:
    marker = paths.root / "installation.json"
    pending = paths.root / "pending.json"
    if pending.exists():
        if args.action != "rollback":
            raise RuntimeError("PENDING_RECOVERY")
        # The partially restored installation is not a new rollback point. Its
        # manager, env and symlinks may already belong to a different generation.
        transaction = json.loads(pending.read_bytes())
        target = rollback_target(args, paths, transaction, interrupted=True)
        try:
            recover(paths, target, keep_workspace=transaction.get("keep_workspace") is not False)
            complete_transaction(paths, empty=not paths.current.exists())
        except BaseException:
            print(text("source.recover_failed", path=target), file=sys.stderr)
            raise
        print(text("source.recovered"))
        return
    if args.action in {"check", "mode", "uninstall", "resume"} and not marker.is_file():
        raise RuntimeError("NO_INSTALLATION")
    receipt = json.loads(marker.read_bytes()) if marker.is_file() else {}
    removed = receipt.get("uninstalled") is True
    if removed and args.action not in {"resume", "uninstall", "rollback"}:
        raise RuntimeError("RESUME_INSTALLATION_FIRST")
    if args.action == "check":
        check(paths)
        return
    if args.action == "mode":
        change_mode(paths, args)
        return
    if args.action == "uninstall":
        if not removed:
            with io_ops.shared_state_lock(paths.data_dir / "activity.lock"):
                sync_request_socket(paths, enabled=False)
                if paths.service_unit.is_file():
                    systemctl("disable", "--now", host.SERVICE)
                for path in (*managed_commands(paths), *request_files(paths)):
                    path.unlink(missing_ok=True)
                systemctl("daemon-reload")
                receipt["uninstalled"] = True
                atomic_write_bytes(marker, json.dumps(receipt).encode())
        print(text("source.uninstall"))
        return
    legacy = not marker.is_file() and paths.current.exists()
    previous = current_version(paths)
    old_settings: dict[str, str] = {}
    if paths.env_file.is_file():
        old_settings = parse_env_file(paths.env_file)
        validate_data_paths(old_settings, paths)
    if args.action == "rollback":
        target = rollback_target(args, paths, receipt, interrupted=False)
    elif args.action == "resume":
        if not removed or receipt.get("version") != previous:
            raise RuntimeError("INSTALL_CONFLICT")
        version = previous
        release = retained_release(paths, version, old_settings)
    else:
        if args.action == "upgrade" and not args.claude_bin and old_settings.get("CODEX_TG_ENABLE_CLAUDE") == "0":
            args.codex_only = True
        version = (args.stage / "VERSION").read_text("ascii").strip()
        old = parse_semver(previous)
        candidate = parse_semver(version)
        if not candidate or (old and candidate < old) or (paths.current.exists() and not old):
            raise RuntimeError("DOWNGRADE_REFUSED")
        if args.action == "install" and paths.current.exists():
            raise RuntimeError("INSTALL_CONFLICT")
        if args.claim is not None:
            # Refuse an identity change under the maintenance lock, before installing code or stopping the Gateway.
            claim = json.loads(args.claim.read_bytes(), object_pairs_hook=unique_json_object)
            validate_bot_identity(claim, old_settings, paths)
            # A retained binary can outlive a deliberate Codex-only installation.
            # Keep that choice on an update that omits Claude credentials.
            if (args.action == "deploy" and not args.claude_bin
                    and (claim.get("claude_auth_mode") == "unconfigured"
                         or (not claim.get("claude_api_key") and old_settings.get("CODEX_TG_ENABLE_CLAUDE") == "0"))):
                args.codex_only = True
        if old and (old[0] >= 3 or args.action == "upgrade" or (paths.current / ".venv").exists()):
            host.require_codex_upgrade(paths.current, host.installed_codex_version(args.stage))
        if args.public_key and paths.release_public_key.exists() and (
            load_ed25519_public_key(args.public_key).public_bytes_raw()
            != load_ed25519_public_key(paths.release_public_key).public_bytes_raw()
        ):
            raise RuntimeError("RELEASE_KEY_CHANGED")
        release = paths.releases / version
        if release.exists():
            release = paths.releases / (version + "-" + secrets.token_hex(6))
        install_code(args.stage, release, paths)
    active = systemctl("is-active", "--quiet", host.SERVICE, check=False)
    enabled = systemctl("is-enabled", "--quiet", host.SERVICE, check=False)
    if args.action == "resume" and (active or enabled):
        raise RuntimeError("INSTALL_CONFLICT")
    if active:
        if paths.data_dir.is_dir():
            with io_ops.shared_state_lock(paths.data_dir / "activity.lock"):
                systemctl("stop", host.SERVICE)
        else:
            systemctl("stop", host.SERVICE)
    try:
        snapshot = recovery.capture(paths, active=active, enabled=enabled, reason=args.action)
        if legacy and paths.root == host.ROOT:
            save_legacy_home(snapshot, Path("/root/.codex"))
        print(text("source.backup", path=snapshot), flush=True)
        transaction = {
            "previous": snapshot.name,
            "manager": paths.current.resolve(strict=True).name if args.action == "rollback" else release.name,
            "keep_workspace": removed or old_settings.get("CODEX_TG_EXECUTION_MODE") != "full",
        }
        atomic_write_bytes(pending, json.dumps(transaction).encode())
    except BaseException:
        if active:
            systemctl("restart", host.SERVICE)
        raise
    try:
        if args.action == "rollback":
            recover(paths, target, keep_workspace=removed or old_settings.get("CODEX_TG_EXECUTION_MODE") != "full")
            print(text("source.rollback"))
        elif args.action == "resume":
            # Reuse the exact root-managed release and its original rollback pointer.
            # A previous full-access grant must be confirmed again after uninstall.
            if old_settings.get("CODEX_TG_EXECUTION_MODE") != "workspace":
                old_settings["CODEX_TG_EXECUTION_MODE"] = "workspace"
                write_env(paths.env_file, old_settings)
            start_service(paths, release, version, old_settings)
            receipt.pop("uninstalled")
            receipt["update_request"] = bool(old_settings.get("CODEX_TG_RELEASE_BASE_URL"))
            atomic_write_bytes(marker, json.dumps(receipt).encode())
        else:
            if legacy:
                print(text("source.old"))
            activate(args, paths, snapshot, release, version, legacy=legacy)
        complete_transaction(paths, empty=False)
    except BaseException:
        # Removing the marker admits new inbox writes. A later directory fsync
        # error must be reported without rolling back an already live database.
        if not pending.exists():
            raise
        try:
            recover(paths, snapshot)
            complete_transaction(paths, empty=previous == "none")
            if args.action not in {"rollback", "resume"} and release.exists() and release != paths.current.resolve():
                # Keep the transaction's manager runnable until the pointer is gone.
                with contextlib.suppress(OSError):
                    release.replace(paths.releases / (".failed-" + release.name + "-" + secrets.token_hex(4)))
            print(text("source.recovered"), file=sys.stderr)
        except BaseException:
            print(text("source.recover_failed", path=snapshot), file=sys.stderr)
            raise
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = CommandParser(description=text("source.manage"), allow_abbrev=False)
    parser.add_argument("action", choices=("install", "deploy", "migrate", "check", "mode", "rollback", "upgrade", "uninstall", "resume"))
    for key in ("stage", "claim", "env-file", "public-key", "config-key", "claude-bin"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--release-base")
    parser.add_argument("--claude-sha256")
    parser.add_argument("--auth", choices=("api", "api_key", "login"))
    parser.add_argument("--bot-language", choices=("en", "zh-CN"))
    parser.add_argument("--codex-only", action="store_true")
    parser.add_argument("--mode", choices=("workspace", "full"))
    parser.add_argument("--accept-full-access", action="store_true")
    parser.add_argument("--accept-rollback", action="store_true")
    args = parser.parse_args(argv)
    try:
        host.require_root()
        os.umask(0o077)
        os.environ["PATH"] = host.SYSTEM_PATH
        fresh = args.action in {"install", "deploy"} and not (host.ROOT / "current").exists()
        host.check_layout(fresh=fresh and not host.retryable_install())
        paths = UpdaterPaths(codex_home=host.HOME / ".codex")
        if not paths.root.is_dir():
            if not fresh:
                raise RuntimeError("NO_INSTALLATION")
            initialize_root(paths.root)
        with host.maintenance_lock(paths.root):
            host.check_layout()
            if args.action in {"install", "migrate", "deploy", "upgrade"}:
                paths.root.chmod(0o755)
            perform(args, paths)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) and str(exc).replace("_", "").isupper() else type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            reason = f"{Path(exc.cmd[0]).name} ({exc.returncode})"
        guidance = {
            "GATEWAY_BUSY": "source.busy",
            "PENDING_GATEWAY_WORK": "source.pending_work",
            "QUEUE_CHECK_FAILED": "source.queue_failed",
            "BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION": "source.bot_conflict",
            "CUSTOM_UPLOAD_DIR_REQUIRES_MANUAL_MIGRATION": "source.custom_uploads",
            "CREDENTIAL_CHOICE_REQUIRED": "source.choose_credentials",
        }.get(reason)
        if guidance:
            print(text(guidance), file=sys.stderr)
        print(text("source.failure", reason=reason), file=sys.stderr)
        return 1
