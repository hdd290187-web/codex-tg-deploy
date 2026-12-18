#!/usr/bin/env python3
"""Install and switch reviewed Deployment Center code. No real host path is touched on import."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from center_restore import (  # noqa: E402
    COMPONENT_FILES,
    DATABASE_FILES,
    RECEIPT,
    SHM,
    ComponentPair,
    FileSet,
    check_database,
    check_recovery,
    check_switch,
    copy_database,
    database_files,
    file_record,
    missing_archive,
    read_components,
    receipt,
    verify_export,
)
from center_source import (  # noqa: E402
    LATER_UNITS,
    SCHEDULED,
    SIGNERS,
    SOURCE,
    SYSTEM_PATH,
    TRIGGERS,
    UNITS,
    WEB,
    WORKER,
    center_url,
    execute,
    source_digest,
    source_files,
    stage_source,
    version_number,
)
from release_fs import atomic_write, check_path, read_file, sync_directory, write_exclusive  # noqa: E402
from release_i18n import Parser, ToolError, arguments, run, text  # noqa: E402

WEB_USER = "codex-deploy"
SIGNER = "codex-deploy-sync"
DATA_GROUP = "codex-deploy-data"


@dataclass(frozen=True)
class Layout:
    root: Path
    env: Path
    units: Path

    def current(self) -> Path | None:
        link = self.root / "current"
        if not link.is_symlink() and not link.exists():
            return None
        if not link.is_symlink():
            raise ToolError("host.conflict", path=link)
        target = self.root / link.readlink()
        if target.parent != self.root / "versions" or not check_path(target, directory=True):
            raise ToolError("host.conflict", path=link)
        return target


def _admin(path: Path, *, directory: bool = False, private: bool = False) -> None:
    if check_path(path, directory=directory):
        info = path.lstat()
        if info.st_uid or info.st_mode & (0o077 if private else 0o022):
            raise ToolError("host.conflict", path=path)


def _identity(*, create: bool, managed: bool) -> tuple[int, int, int, int]:
    if sys.platform != "linux":
        raise ToolError("host.platform")
    import grp
    import pwd

    identities: dict[str, tuple[int, int]] = {}
    # A pre-existing static account would defeat DynamicUser isolation.
    if any(u.pw_name == "codex-deploy-probe" for u in pwd.getpwall()):
        raise ToolError("host.account", name="codex-deploy-probe")
    for name in (WEB_USER, SIGNER, DATA_GROUP):
        try:
            group = grp.getgrnam(name)
        except KeyError:
            group = None
        try:
            user = pwd.getpwnam(name)
        except KeyError:
            user = None
        if group is None and user is None:
            if not create:
                identities[name] = (-1, -1)
                continue
            if name == DATA_GROUP:
                execute(["groupadd", "--system", name])
            else:
                execute(
                    [
                        "useradd",
                        "--system",
                        "--user-group",
                        "--no-create-home",
                        "--home-dir",
                        "/nonexistent",
                        "--shell",
                        "/usr/sbin/nologin",
                        name,
                    ]
                )
                user = pwd.getpwnam(name)
            group = grp.getgrnam(name)
        elif not managed:
            raise ToolError("host.account", name=name)
        if (
            group is None
            or not group.gr_gid
            or group.gr_mem
            or any(u.pw_name != name and u.pw_gid == group.gr_gid for u in pwd.getpwall())
        ):
            raise ToolError("host.account", name=name)
        if name == DATA_GROUP:
            if user is not None:
                raise ToolError("host.account", name=name)
            identities[name] = (-1, group.gr_gid)
        elif (
            user is None
            or not user.pw_uid
            or user.pw_gid != group.gr_gid
            or user.pw_dir != "/nonexistent"
            or user.pw_shell != "/usr/sbin/nologin"
            or set(os.getgrouplist(name, user.pw_gid)) != {user.pw_gid}
        ):
            raise ToolError("host.account", name=name)
        else:
            identities[name] = (user.pw_uid, user.pw_gid)
    return identities[WEB_USER][1], *identities[SIGNER], identities[DATA_GROUP][1]


def _port_free() -> None:
    import socket

    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 8787))
    except OSError:
        raise ToolError("host.port") from None


def _active(unit: str) -> bool:
    result = subprocess.run(
        ["systemctl", "is-active", unit],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": SYSTEM_PATH, "LANG": "C.UTF-8"},
    )
    state = result.stdout.strip()
    if state in {"active", "activating", "reloading", "deactivating", "refreshing", "maintenance"}:
        return True
    # A missing unit on first install or an older version is normal. A bus
    # error must not be interpreted as permission to switch under a signer.
    if unit in (*TRIGGERS, *SIGNERS) and not (
        result.returncode in {3, 4} and state in {"inactive", "failed", "unknown"}
    ):
        raise ToolError("host.command", step="systemctl is-active " + unit, code=result.returncode)
    return False


def _check_platform() -> None:
    if (
        sys.platform != "linux"
        or os.geteuid()
        or sys.version_info < (3, 10)
        or platform.machine().lower() not in {"x86_64", "aarch64", "arm64", "amd64"}
        or not Path("/run/systemd/system").is_dir()
        or importlib.util.find_spec("ensurepip") is None
        or any(shutil.which(tool, path=SYSTEM_PATH) is None for tool in ("systemctl", "useradd", "groupadd", "nginx"))
    ):
        raise ToolError("host.platform")


def _verify_managed_source(path: Path, *, original_units: bool = False) -> tuple[str, dict[str, bytes]]:
    """Verify the retained source and return its digest and matching installable units."""
    _admin(path, directory=True)
    _admin(path / "source.sha256")
    version, files = source_files(path, historical=True)
    digest = source_digest(files)
    if (
        not re.fullmatch(rf"{re.escape(version)}-[a-z0-9_-]+", path.name)
        or not (path / "source.sha256").is_file()
        or read_file(path / "source.sha256", 64) != digest.encode("ascii")
    ):
        raise ToolError("host.conflict", path=path)
    return digest, _version_units(path, files, original=original_units)


def _version_units(target: Path, files: dict[str, bytes], *, original: bool) -> dict[str, bytes]:
    """Use only sealed units. Never revive the old shared service's empty-queue fallback."""
    units: dict[str, bytes] = {}
    for unit in UNITS:
        name = f"deployment-center/systemd/{unit}"
        if name in files:
            units[unit] = files[name]
        elif unit not in LATER_UNITS or check_path(target / name):
            raise ToolError("host.conflict", path=target / name)
    if original or SCHEDULED in units:
        return units

    # The pre-split CLI accepts --no-empty-check but has no scheduled command.
    # Keep its permissions, calendar and code intact. Only the gated timer job
    # may use that CLI's old bare sync. Nothing in versions/ is rewritten.
    worker = units[WORKER]
    timer = TRIGGERS[1]
    old_target = f"Unit={WORKER}".encode()
    command = b"component_sync_cli.py sync\n"
    if command in worker:
        if (
            b"--no-empty-check" not in files.get("release-tools/component_sync_cli.py", b"")
            or old_target not in units[timer].splitlines()
            or worker.count(b"ExecStart=") != 1
            or worker.count(b"[Unit]\n") != 1
        ):
            raise ToolError("host.conflict", path=target / "deployment-center/systemd")
        units[WORKER] = worker.replace(command, b"component_sync_cli.py sync --no-empty-check\n")
        units[timer] = units[timer].replace(old_target, f"Unit={SCHEDULED}".encode())
        conditions = b"".join(
            f"ExecCondition=/usr/bin/systemctl --quiet {verb} {timer}\n".encode()
            for verb in ("is-enabled", "is-active")
        )
        units[SCHEDULED] = worker.replace(b"[Unit]\n", b"[Unit]\nRefuseManualStart=yes\n").replace(
            b"ExecStart=", conditions + b"ExecStart="
        )
    return units


def preflight(layout: Layout, url: str | None) -> Path | None:
    _check_platform()
    base = layout.root
    for directory in (base.parent, base, base / "versions", base / "keys", layout.env.parent, layout.units):
        _admin(directory, directory=True)
    _admin(base / "backups", directory=True, private=True)
    check_recovery(base)
    _admin(layout.env, private=True)
    marker = base / ".managed"
    _admin(marker, private=True)
    managed = marker.is_file() and read_file(marker, 32) == b"codex-deploy-v1\n"
    if not managed and (base.exists() or layout.env.exists()):
        raise ToolError("host.conflict", path=base if base.exists() else layout.env)
    current = layout.current()
    if current:
        if not layout.env.exists():
            raise ToolError("host.conflict", path=layout.env)
        # Accept the intact pre-upgrade set or the complete compatibility set,
        # never a mixture with a permissive queue worker and a new timer.
        _, expected = _verify_managed_source(current, original_units=not (layout.units / SCHEDULED).exists())
    for unit in UNITS:
        path = layout.units / unit
        _admin(path)
        if (not managed and (path.exists() or _active(unit))) or (layout.units / f"{unit}.d").exists():
            raise ToolError("host.conflict", path=path)
        if current:
            if unit not in expected:
                if path.exists() or _active(unit):
                    raise ToolError("host.conflict", path=path)
                continue
            if read_file(path) != expected[unit]:
                raise ToolError("host.conflict", path=path)
    for folder in (base / "data", base / "releases"):
        check_path(folder, directory=True)
    ids = _identity(create=False, managed=managed)
    if current and min(ids) <= 0:
        raise ToolError("host.account", name=WEB_USER)
    if current is None:
        _port_free()
    if url is not None:
        canonical = center_url(url)
        if layout.env.is_file() and f'PUBLIC_BASE_URL="{canonical}"' not in read_file(layout.env).decode().splitlines():
            raise ToolError("host.conflict", path=layout.env)
    return current


def _owner(path: Path, uid: int, gid: int, mode: int) -> None:
    if sys.platform != "linux":
        raise ToolError("host.platform")
    os.chown(path, uid, gid, follow_symlinks=False)
    path.chmod(mode)


def _permissions(layout: Layout, ids: tuple[int, int, int, int], *, initialize: bool) -> None:
    web_gid, sync_uid, sync_gid, shared_gid = ids
    base = layout.root
    keys = base / "keys"
    entries = (
        (base / "data", 0, shared_gid, 0o2770, True),
        (base / "data/deploy.db", 0, shared_gid, 0o660, False),
        (base / "releases", sync_uid, sync_gid, 0o755, True),
        (keys, 0, 0, 0o711, True),
        (keys / "config-template-private.pem", 0, web_gid, 0o640, False),
        (keys / "release-private.pem", 0, sync_gid, 0o640, False),
        (keys / "release-public.pem", 0, 0, 0o644, False),
        (keys / "config-template-public.pem", 0, 0, 0o644, False),
        (layout.env, 0, 0, 0o600, False),
    )
    if initialize and check_path(base / "releases/history", directory=True):
        _owner(base / "releases/history", sync_uid, sync_gid, 0o755)
    for path, uid, gid, mode, directory in entries:
        exists = check_path(path, directory=directory)
        if initialize:
            if directory:
                path.mkdir(exist_ok=True)
            elif not exists and path.name == "deploy.db":
                # SQLite otherwise creates 0644 & umask: the second service cannot write.
                write_exclusive(path, b"", mode)
            _owner(path, uid, gid, mode)
        else:
            if not exists:
                raise ToolError("file.missing", path=path)
            info = path.lstat()
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, mode):
                raise ToolError("host.conflict", path=path)


def initialize(
    layout: Layout, stage: Path, url: str, locale: str, password: str | None, backup: Path | None = None
) -> None:
    ids = _identity(create=True, managed=True)
    keys = layout.root / "keys"
    python = [str(stage / ".venv/bin/python"), "-I", "-B"]
    if backup:
        execute(
            [
                *python,
                str(stage / "release-tools/bootstrap_center.py"),
                "--locale",
                locale,
                "--public-base-url",
                url,
                "--output",
                str(layout.env),
                "--from-backup",
                str(backup.absolute()),
            ]
        )
        _permissions(layout, ids, initialize=True)
        return
    keys.mkdir(mode=0o700, exist_ok=True)
    for kind, prefix in (("release", "release"), ("config", "config-template")):
        pair = [check_path(keys / f"{prefix}-{part}.pem") for part in ("private", "public")]
        if any(pair) and not all(pair):
            raise ToolError("key.invalid", path=keys)
        if not any(pair):
            execute(
                [
                    *python,
                    str(stage / "release-tools/bootstrap_keys.py"),
                    "--keys-dir",
                    str(keys),
                    "--only",
                    kind,
                    "--locale",
                    locale,
                ]
            )
    if not check_path(layout.env):
        execute(
            [
                *python,
                str(stage / "release-tools/bootstrap_center.py"),
                "--locale",
                locale,
                "--public-base-url",
                url,
                "--output",
                str(layout.env),
                "--data-dir",
                str(layout.root / "data"),
                "--keys-dir",
                str(keys),
                "--releases-dir",
                str(layout.root / "releases"),
                "--installer",
                str(layout.root / "current/installer/install.sh"),
            ],
            password=password,
        )
    _permissions(layout, ids, initialize=True)


def health(attempts: int = 30) -> dict[str, Any]:
    for attempt in range(attempts):
        client = http.client.HTTPConnection("127.0.0.1", 8787, timeout=3)
        try:
            client.request("GET", "/codex-deploy/health")
            response = client.getresponse()
            body = json.loads(response.read(65536))
            if (
                response.status == 200
                and isinstance(body, dict)
                and body.get("status") == "ok"
                and body.get("database") is True
                and body.get("schema_version")
            ):
                return body
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            client.close()
        if attempt + 1 < attempts:
            time.sleep(1)
    raise ToolError("host.health")


def check_install(layout: Layout, current: Path, locale: str) -> None:
    if not _active(WEB):
        raise ToolError("host.health")
    status = health(1)
    if not (
        status.get("release") and status.get("components_release") and status.get("components_signature_valid") is True
    ):
        raise ToolError("host.incomplete")
    execute(
        [
            str(current / ".venv/bin/python"),
            "-I",
            "-B",
            str(current / "release-tools/release.py"),
            "verify",
            "--require-runtime",
            "--locale",
            locale,
            "--keys-dir",
            str(layout.root / "keys"),
            "--release-dir",
            str(layout.root / "releases"),
        ]
    )
    print(text("host.checked", locale, version=status["release"], components=status["components_release"]))


def _switch(layout: Layout, target: Path) -> None:
    if target.parent != layout.root / "versions" or not check_path(target, directory=True):
        raise ToolError("host.conflict", path=target)
    _, units = _verify_managed_source(target)
    components = read_components(layout.root / "releases")
    for name in UNITS:
        if name not in units:
            # Remove units absent from this verified version before reloading systemd.
            (layout.units / name).unlink(missing_ok=True)
        else:
            atomic_write(layout.units / name, units[name])
    temp = layout.root / (".next-" + uuid.uuid4().hex)
    temp.symlink_to(target.relative_to(layout.root), target_is_directory=True)
    try:
        os.replace(temp, layout.root / "current")
        sync_directory(layout.root)
    finally:
        temp.unlink(missing_ok=True)
    execute(["systemctl", "daemon-reload"])
    execute(["systemctl", "start", WEB])
    status = health()
    if status.get("components_release") != (components.release_id if components else None) or (
        components is not None and status.get("components_signature_valid") is not True
    ):
        raise ToolError("host.health")


def _verify_signature(layout: Layout, target: Path, pair: ComponentPair) -> None:
    """Host Python may only have the standard library. Use the verified installation's venv in that case."""
    key = layout.root / "keys/release-public.pem"
    if importlib.util.find_spec("cryptography") is not None:
        from cryptography.exceptions import InvalidSignature
        from gateway_archive import public_key

        try:
            public_key(key).verify(pair.signature, pair.raw)
        except InvalidSignature:
            raise ToolError("release.invalid", path=key) from None
        return
    # Run only reviewed verification code. The snapshot supplies bytes, never a module or file name.
    try:
        result = subprocess.run(
            [
                str(target / ".venv/bin/python"),
                "-I",
                "-B",
                "-c",
                "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                "from gateway_archive import public_key; data = sys.stdin.buffer.read(); "
                "public_key(Path(sys.argv[2])).verify(data[:64], data[64:])",
                str(Path(__file__).resolve().parent),
                str(key),
            ],
            input=pair.signature + pair.raw,
            capture_output=True,
            check=False,
            timeout=30,
            env={"PATH": SYSTEM_PATH, "LANG": "C.UTF-8", "HOME": "/nonexistent"},
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ToolError("release.invalid", path=key) from None
    if result.returncode:
        raise ToolError("release.invalid", path=key)


def _snapshot_receipt(layout: Layout, backup: Path, target: Path, files: FileSet, *, legacy: bool = False) -> bytes:
    if target.parent != layout.root / "versions" or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+-[a-z0-9_-]+", target.name
    ):
        raise ToolError("host.conflict", path=target)
    digest, _ = _verify_managed_source(target)
    if read_file(backup / "version", 128) != target.name.encode("ascii"):
        raise ToolError("host.snapshot_invalid", path=backup)
    pair = {} if legacy else {name: file_record(backup / name) for name in COMPONENT_FILES}
    return receipt(
        {**files, **pair, "version": file_record(backup / "version")},
        kind="rollback",
        snapshot=backup.name,
        version=target.name,
        source_sha256=digest,
    )


def snapshot(layout: Layout, current: Path) -> Path:
    """Capture both stopped writers. Publish only after checking the source, copy and SQLite view."""
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
    parent = layout.root / "backups"
    _admin(parent, directory=True, private=True)
    source = layout.root / "data"
    check_path(source / SHM)
    files = database_files(source)
    releases = layout.root / "releases"
    components = read_components(releases)
    destination = parent / name
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=parent) as tmp:
        pending = Path(tmp) / name
        pending.mkdir(mode=0o700)
        copy_database(source, pending, files)
        write_exclusive(pending / "version", current.name.encode("ascii"), 0o600)
        if components:
            for filename, payload in components.files().items():
                write_exclusive(pending / filename, payload, 0o600)
        check_database(pending, files, scratch=parent, components=components)
        sealed = _snapshot_receipt(layout, pending, current, files)
        if components:
            _verify_signature(layout, current, components)
        if (
            database_files(source) != files
            or read_components(releases) != components
            or read_components(pending) != components
        ):
            raise ToolError("host.snapshot_invalid", path=source)
        write_exclusive(pending / RECEIPT, sealed, 0o600)
        sync_directory(pending)
        pending.rename(destination)
        sync_directory(parent)
    return destination


def _verified_snapshot(layout: Layout, backup: Path) -> tuple[Path, FileSet, ComponentPair | None]:
    if backup.parent != layout.root / "backups" or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}", backup.name):
        raise ToolError("host.conflict", path="--snapshot")
    _admin(backup.parent, directory=True, private=True)
    _admin(backup, directory=True, private=True)
    if not check_path(backup, directory=True):
        raise ToolError("host.snapshot_invalid", path=backup)
    names = {item.name for item in backup.iterdir()}
    if not {RECEIPT, "version", "deploy.db"} <= names <= {RECEIPT, "version", *DATABASE_FILES, *COMPONENT_FILES}:
        raise ToolError("host.snapshot_invalid", path=backup)
    for name in names:
        _admin(backup / name, private=True)
    raw = read_file(backup / "version", 128)
    if not re.fullmatch(rb"[0-9]+\.[0-9]+\.[0-9]+-[a-z0-9_-]+", raw):
        raise ToolError("host.snapshot_invalid", path=backup)
    target = layout.root / "versions" / raw.decode("ascii")
    files = database_files(backup)
    components = read_components(backup)
    sealed = read_file(backup / RECEIPT, 4096)
    # Older receipts had no component entries. Only a genuinely unpublished DB may use one.
    if sealed != _snapshot_receipt(layout, backup, target, files) and (
        components or sealed != _snapshot_receipt(layout, backup, target, files, legacy=True)
    ):
        raise ToolError("host.snapshot_invalid", path=backup)
    if components:
        _verify_signature(layout, target, components)
    return target, files, components


def snapshot_target(layout: Layout, name: str) -> tuple[Path, Path]:
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}", name):
        raise ToolError("host.conflict", path="--snapshot")
    backup = layout.root / "backups" / name
    target, files, components = _verified_snapshot(layout, backup)
    check_database(backup, files, scratch=backup.parent, components=components)
    check_recovery(layout.root)
    lock = layout.root / "releases/.gateway-release.lock"
    if check_path(lock, directory=True):
        raise ToolError("release.busy", path=lock)
    _component_changes(layout, components)
    _live_database_files(layout)
    return backup, target


def _live_database_files(layout: Layout) -> set[str]:
    return {name for name in (*DATABASE_FILES, SHM) if check_path(layout.root / "data" / name)}


def _component_changes(layout: Layout, pair: ComponentPair | None) -> dict[Path, bytes | None]:
    """Plan live replacement and replenish only missing archive files. Never rewrite other history."""
    releases = layout.root / "releases"
    check_switch(releases)
    if not check_path(releases, directory=True):
        if pair:
            raise ToolError("file.missing", path=releases)
        return {}
    changes: dict[Path, bytes | None] = {}
    wanted = pair.files() if pair else {}
    for name in COMPONENT_FILES:
        path = releases / name
        previous = read_file(path) if check_path(path) else None
        if previous != wanted.get(name):
            changes[path] = wanted.get(name)
    if pair:
        changes.update(missing_archive(releases, pair))
    return changes


@contextmanager
def _release_guard(releases: Path) -> Iterator[None]:
    """Use the publisher's lock protocol without importing its non-stdlib signing dependencies."""
    if not check_path(releases, directory=True):
        yield  # No publication directory on an unpublished legacy installation.
        return
    lock = releases / ".gateway-release.lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ToolError("release.busy", path=lock) from None
    try:
        # The signer writes its intent before checking our lock. Check the intent while holding it.
        check_switch(releases)
        yield
    finally:
        lock.rmdir()


def _install_database(layout: Layout, stage: Path, files: FileSet, components: ComponentPair | None) -> None:
    """Keep data parked until SQLite, the live pair and the retained archive are all durable."""
    data = layout.root / "data"
    releases = layout.root / "releases"
    history = releases / "history"
    changes = _component_changes(layout, components)
    present = _live_database_files(layout)
    for path, payload in changes.items():
        if check_path(path):
            present.add(path.name)
        if payload is not None:
            owner = releases.lstat()
            write_exclusive(stage / path.name, payload, 0o644)
            _owner(stage / path.name, owner.st_uid, owner.st_gid, 0o644)
            if read_file(stage / path.name) != payload:
                raise ToolError("host.snapshot_invalid", path=stage)
    recovery = check_recovery(layout.root)
    recovery.mkdir(mode=0o700)
    parked = recovery / "data"
    # Database, live and archive names are distinct. The originals all stay on this filesystem.
    targets = {name: parked / name for name in (*DATABASE_FILES, SHM)}
    targets.update({path.name: path for path in changes})
    publish = [name for name in DATABASE_FILES if files[name] is not None]
    publish.extend(path.name for path, payload in changes.items() if payload is not None)
    folders = {path.parent for path in changes}
    created_history = False
    published = False
    try:
        data.rename(parked)
        sync_directory(layout.root)
        sync_directory(recovery)
        if history in folders and not check_path(history, directory=True):
            history.mkdir(mode=0o755)
            created_history = True
            owner = releases.lstat()
            _owner(history, owner.st_uid, owner.st_gid, 0o755)
            sync_directory(releases)
        for name in present:
            os.replace(targets[name], recovery / name)
        sync_directory(recovery)
        for name in publish:
            os.replace(stage / name, targets[name])
        for folder in folders:
            sync_directory(folder)
        if _component_changes(layout, components):
            raise ToolError("host.snapshot_invalid", path=releases)
        sync_directory(parked)
        parked.rename(data)
        sync_directory(layout.root)
        published = True
    except BaseException:
        if check_path(parked, directory=True):
            for name, target in targets.items():
                if check_path(recovery / name):
                    os.replace(recovery / name, target)
                elif name not in present:
                    target.unlink(missing_ok=True)
            for folder in folders:
                if check_path(folder, directory=True):
                    sync_directory(folder)
            if created_history:
                history.rmdir()
                sync_directory(releases)
            sync_directory(parked)
            parked.rename(data)
            sync_directory(layout.root)
            published = True
        elif not any(recovery.iterdir()):
            # A failed initial rename (for example, a mount point) changed nothing.
            recovery.rmdir()
            sync_directory(layout.root)
        raise
    finally:
        # A second failure during recovery must leave the originals for the operator.
        if published:
            for name in present:
                (recovery / name).unlink(missing_ok=True)
            recovery.rmdir()
            sync_directory(layout.root)


def restore_database(layout: Layout, backup: Path, *, expected: Path | None = None) -> None:
    check_recovery(layout.root)
    target, files, components = _verified_snapshot(layout, backup)
    if expected is not None and expected != target:
        raise ToolError("host.snapshot_invalid", path=backup)
    if not check_path(layout.root / "data", directory=True):
        raise ToolError("file.missing", path=layout.root / "data")
    shared_gid = (layout.root / "data").lstat().st_gid
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=layout.root) as tmp:
        stage = Path(tmp)
        copy_database(backup, stage, files)
        for name in DATABASE_FILES:
            if files[name] is not None:
                _owner(stage / name, 0, shared_gid, 0o660)
        check_database(stage, files, scratch=layout.root, components=components)
        with _release_guard(layout.root / "releases"):
            _install_database(layout, stage, files, components)


def activate(layout: Layout, current: Path | None, target: Path, locale: str, restore: Path | None = None) -> None:
    """Rollback a failed activation before resuming any previously active triggers."""
    if restore is not None and (current is None or snapshot_target(layout, restore.name) != (restore, target)):
        raise ToolError("host.snapshot_invalid", path=restore)
    triggers = [unit for unit in TRIGGERS if current and _active(unit)]
    resume = True
    try:
        if triggers:
            # A multi-unit stop may fail after stopping only some triggers.
            execute(["systemctl", "stop", *triggers])
        if any(_active(unit) for unit in SIGNERS):
            raise ToolError("host.busy")
        previous = None
        if current:
            resume = False
            try:
                execute(["systemctl", "stop", WEB])
                previous = snapshot(layout, current)
                print(text("host.backup", locale, path=previous))
            except BaseException:
                execute(["systemctl", "start", WEB])
                resume = True
                raise
        try:
            if restore is not None:
                restore_database(layout, restore, expected=target)
            _switch(layout, target)
            if not current:
                execute(["systemctl", "enable", WEB])
        except BaseException:
            if current is None or previous is None:
                execute(["systemctl", "stop", WEB])
                (layout.root / "current").unlink(missing_ok=True)
                raise
            try:
                execute(["systemctl", "stop", WEB])
                restore_database(layout, previous, expected=current)
                _switch(layout, current)
            except BaseException:
                # _switch can fail its health check after Web has already started.
                with suppress(Exception):
                    execute(["systemctl", "stop", WEB])
                raise ToolError("host.rollback_failed", path=previous) from None
            resume = True
            raise ToolError("host.recovered") from None
        resume = True
    finally:
        if triggers and resume:
            execute(["systemctl", "start", *triggers])


def maintain(layout: Layout, args: Any, password: str | None) -> None:
    current = preflight(layout, args.public_base_url)
    if current:
        _permissions(layout, _identity(create=False, managed=True), initialize=False)
    if args.from_backup is not None:
        backup = args.from_backup.absolute()
        _admin(backup, directory=True, private=True)
        if (
            current
            or args.action not in {"install", "preflight"}
            or not backup.is_dir()
            or layout.env.exists()
            or any((layout.root / name).exists() for name in ("data", "keys", "releases"))
        ):
            raise ToolError("host.conflict", path=backup)
        _admin(backup / RECEIPT, private=True)
        verify_export(backup)
    if args.action == "check":
        if current is None:
            raise ToolError("host.missing")
        check_install(layout, current, args.locale)
        return
    if args.action == "rollback":
        if current is None:
            raise ToolError("host.missing")
        backup, target = snapshot_target(layout, args.snapshot)
        activate(layout, current, target, args.locale, backup)
    else:
        version, data = source_files(SOURCE)
        if current and args.action in {"preflight", "upgrade"}:
            installed = version_number(read_file(current / "VERSION", 128))
            if version_number(data["VERSION"]) < installed:
                raise ToolError("host.downgrade", installed=".".join(map(str, installed)), requested=version)
        if args.wheelhouse is not None and not check_path(args.wheelhouse, directory=True):
            raise ToolError("file.missing", path=args.wheelhouse)
        if current is None and not args.public_base_url:
            raise ToolError("host.require_url")
        if args.action == "preflight":
            print(text("host.preflight", args.locale, version=version))
            return
        if args.action == "upgrade" and current is None:
            raise ToolError("host.missing")
        if current and (
            args.action == "install" or read_file(current / "source.sha256") == source_digest(data).encode()
        ):
            health(1)
            print(text("host.installed", args.locale))
            return
        base = layout.root
        if not base.exists():
            base.mkdir(mode=0o755)
            write_exclusive(base / ".managed", b"codex-deploy-v1\n", 0o600)
        (base / "versions").mkdir(mode=0o755, exist_ok=True)
        (base / "backups").mkdir(mode=0o700, exist_ok=True)
        print(text("host.stage", args.locale, version=version), flush=True)
        stage = stage_source(base / "versions", version, data, args.wheelhouse)
        if current is None:
            initialize(layout, stage, center_url(args.public_base_url), args.locale, password, args.from_backup)
        activate(layout, current, stage, args.locale)
    print(text("host.ready", args.locale))


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("host.help", locale))
    parser.add_argument(
        "action", choices=("preflight", "install", "upgrade", "check", "rollback"), help=parser.t("host.action")
    )
    parser.add_argument("--public-base-url", help=parser.t("env.url"), default=os.getenv("PUBLIC_BASE_URL"))
    parser.add_argument("--wheelhouse", type=Path, help=parser.t("host.wheels"))
    parser.add_argument("--from-backup", type=Path, help=parser.t("host.import"))
    parser.add_argument("--snapshot", help=parser.t("host.snapshot"))
    parser.add_argument("--accept-data-loss", action="store_true", help=parser.t("host.accept"))
    args = parser.parse_args(raw)
    if args.action == "rollback":
        if not args.snapshot or not args.accept_data_loss:
            parser.error("--snapshot --accept-data-loss")
    elif args.snapshot is not None or args.accept_data_loss:
        parser.error("--snapshot")
    if sys.platform != "linux" or os.geteuid():
        raise ToolError("host.platform")
    import fcntl

    layout = Layout(Path("/opt/codex-deploy"), Path("/etc/codex-deploy.env"), Path("/etc/systemd/system"))
    password = os.environ.pop("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", None)
    os.environ["PATH"] = SYSTEM_PATH
    os.umask(0o022)
    # Lock an existing directory throughout maintenance without creating a file during preflight.
    fd = os.open(layout.root.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        maintain(layout, args, password)
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    run(main)
