"""Offline recovery points for a service-account transition or schema change."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

from . import host
from .io_ops import atomic_copy, atomic_write_bytes, resolve_link_target, switch_symlink
from .models import UpdaterPaths, parse_semver

_HOME_FILES = ("config.toml", ".env")
_LOCKS = {"activity.lock", "updater.lock"}
_DATABASE_FILES = ("gateway.db", "gateway.db-wal", "gateway.db-journal", "gateway.db-shm")


def _reparse_point(meta: os.stat_result) -> bool:
    return os.name == "nt" and bool(getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _stat(path: Path) -> os.stat_result | None:
    """Only ENOENT denotes absence. Never follow links, junctions or special files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _reparse_point(info):
        raise RuntimeError("INVALID_SNAPSHOT")
    if not stat.S_ISDIR(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise RuntimeError("INVALID_SNAPSHOT")
    return info


def _walk(path: Path, *, skip_locks: bool = False) -> Iterator[tuple[Path, os.stat_result]]:
    # iterdir propagates enumeration errors, so an unreadable directory cannot look empty.
    for child in path.iterdir():
        if skip_locks and child.name in _LOCKS:
            continue
        meta = _stat(child)
        if meta is None:
            raise RuntimeError("INVALID_SNAPSHOT")
        yield child, meta
        if stat.S_ISDIR(meta.st_mode):
            yield from _walk(child)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record(path: Path, meta: os.stat_result, *, owner: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"mode": stat.S_IMODE(meta.st_mode)}
    if owner:
        result.update(uid=meta.st_uid, gid=meta.st_gid)
    if stat.S_ISDIR(meta.st_mode):
        result["directory"] = True
    else:
        result.update(size=meta.st_size, sha256=_digest(path))
    return result


def _file(path: Path) -> dict[str, Any] | None:
    meta = _stat(path)
    if meta is None:
        return None
    if not stat.S_ISREG(meta.st_mode):
        raise RuntimeError("INVALID_SNAPSHOT")
    return _record(path, meta)


def _tree(path: Path, *, data: bool = False, source: bool = False) -> dict[str, Any]:
    meta = _stat(path)
    files: dict[str, Any] = {path.name: None}
    if data:
        files.update({f"data/{name}": None for name in (*_DATABASE_FILES, "credentials.json")})
    if meta is None:
        return files
    files[path.name] = _record(path, meta, owner=data)
    if stat.S_ISDIR(meta.st_mode):
        for child, attrs in _walk(path, skip_locks=source and sys.platform != "linux"):
            name = child.relative_to(path.parent).as_posix()
            files[name] = _record(child, attrs, owner=data)
    elif data:
        raise RuntimeError("INVALID_SNAPSHOT")
    return files


def _inventory(paths: UpdaterPaths, directory: Path) -> dict[str, Any]:
    files = _tree(directory / "data", data=True)
    for name in (*_managed_files(paths), *_HOME_FILES):
        files[name] = _file(directory / name)
    return files


def copy_state(source: Path, target: Path) -> None:
    """Copy a stopped SQLite database together with WAL, keys, history and uploads."""
    meta = _stat(source)
    if meta is None:
        return
    if not stat.S_ISDIR(meta.st_mode) or _stat(target) is not None:
        raise RuntimeError("UNSAFE_STATE_DIRECTORY")
    if sys.platform == "linux":
        subprocess.run(["cp", "-a", "--reflink=auto", "--", source, target], check=True)
    else:
        # Windows LockFileEx denies reading the byte range of the two live lock
        # files. They contain no persisted state and are recreated by the service.
        def ephemeral_locks(directory: str, names: list[str]) -> set[str]:
            return set(names) & _LOCKS if Path(directory) == source else set()

        shutil.copytree(source, target, symlinks=True, ignore=ephemeral_locks)
    for _ in _walk(target):
        pass


@contextmanager
def _directory(fd: int) -> Iterator[None]:
    try:
        yield
    finally:
        os.close(fd)


def _home_file(path: Path, *, write: bool = False, content: bytes | None = None) -> bytes | None:
    """Open a managed file under the service home without following user-owned links."""
    if sys.platform != "linux" or path.parent != host.HOME / ".codex":
        meta = _stat(path)
        if meta is not None and not stat.S_ISREG(meta.st_mode):
            raise RuntimeError("UNSAFE_HOME_FILE")
        if write:
            if content is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, content)
            return None
        return path.read_bytes() if meta is not None else None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if _stat(host.HOME) is None and (not write or content is None):
        return None
    home_fd = os.open(host.HOME, flags)
    try:
        try:
            cfg_fd = os.open(".codex", flags, dir_fd=home_fd)
        except FileNotFoundError:
            if write and content is not None:
                raise
            return None
    finally:
        os.close(home_fd)
    with _directory(cfg_fd):
        if not write:
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cfg_fd)
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as handle:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened.st_size > 8 * 1024 * 1024:
                    raise RuntimeError("UNSAFE_HOME_FILE")
                return handle.read()
        if content is None:
            with suppress(FileNotFoundError):
                os.unlink(path.name, dir_fd=cfg_fd)
            return None
        ids = host.account_ids()
        if ids is None:
            raise RuntimeError("ACCOUNT_MISSING")
        temp = f".install-{secrets.token_hex(12)}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=cfg_fd)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fchown(fd, *ids)
                os.fsync(fd)
            os.replace(temp, path.name, src_dir_fd=cfg_fd, dst_dir_fd=cfg_fd)
            os.fsync(cfg_fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=cfg_fd)
    return None


def _managed_files(paths: UpdaterPaths) -> dict[str, Path]:
    return {
        "environment": paths.env_file,
        "service": paths.service_unit,
        "updater-unit": paths.update_unit,
        "updater": paths.updater_bin,
        "update-request-socket": paths.request_socket_unit,
        "update-request-handler": paths.request_handler_unit,
        "update-request-helper": paths.request_helper,
        "wrapper": paths.cli_wrapper,
        "release-key": paths.release_public_key,
        "config-key": paths.config_public_key,
        "proxy-dropin": paths.service_unit.parent / "codex-tg.service.d/telegram-proxy.conf",
        "installation": paths.root / "installation.json",
    }


def legacy_proxy_files(paths: UpdaterPaths) -> tuple[Path, ...]:
    if paths.root != host.ROOT:
        return ()
    return (
        paths.service_unit.parent / "codex-tg-proxy.service",
        paths.service_unit.parent / "codex-tg-proxy-refresh.timer",
        paths.service_unit.parent / "codex-tg-proxy-refresh.service",
        Path("/usr/local/bin/codex-tg-proxy-setup"),
        Path("/etc/codex-tg-proxy.env"),
        Path("/opt/codex-tg-proxy"),
    )


@contextmanager
def _validating() -> Iterator[None]:
    """Keep parser, SQLite and filesystem diagnostics out of administrator output."""
    try:
        yield
    except (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error):
        raise RuntimeError("INVALID_SNAPSHOT") from None


def _check_database(directory: Path, files: Mapping[str, Any]) -> None:
    # Never open the live database or the backup with SQLite. Even a read-only
    # connection may create or update a WAL index alongside the database.
    db = files["data/gateway.db"]
    if db is None:
        if any(files[f"data/{name}"] is not None for name in _DATABASE_FILES[1:]):
            raise RuntimeError("INVALID_SNAPSHOT")
        return
    if db["size"] < 100:  # SQLite would accept a zero-byte file as a new database.
        raise RuntimeError("INVALID_SNAPSHOT")
    with tempfile.TemporaryDirectory(prefix=".sqlite-", dir=directory.parent) as tmp:
        scratch = Path(tmp)
        for name in ("gateway.db", "gateway.db-wal", "gateway.db-journal"):
            if files[f"data/{name}"] is not None:
                shutil.copyfile(directory / "data" / name, scratch / name)
        uri = (scratch / "gateway.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            if conn.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise RuntimeError("INVALID_SNAPSHOT")


def _targets(paths: UpdaterPaths, info: Mapping[str, Any]) -> dict[str, Any]:
    """Bind retained targets separately from files that will be copied back."""
    result: dict[str, Any] = {}
    for key, parent in (("release", paths.releases), ("claude", paths.claude_dir / "versions")):
        if not isinstance(info[key], str):
            raise RuntimeError("INVALID_SNAPSHOT")
        if not info[key]:
            continue
        target = Path(info[key])
        if not target.is_absolute() or target.parent != parent.resolve() or target.resolve() != target:
            raise RuntimeError("INVALID_SNAPSHOT")
        if key == "release":
            if not target.is_dir():
                raise RuntimeError("SNAPSHOT_RELEASE_MISSING")
            # Keep the original entry-point set. 2.x/3.x layouts differ, and a
            # component-only update may replace the venv without changing the app.
            entries = ("VERSION", "bin/codex-tg-gateway", "bin/codex-tg-manage", "bin/codex-tg-updater",
                       "bin/codex-tg-selftest", "codex_tg/app.py", "codex_tg/components.py")
            result["entrypoints"] = {name: _file(target / name) for name in entries}
            result["interpreter"] = (target / ".venv/bin/python").is_file()
            if not result["entrypoints"]["VERSION"]:
                raise RuntimeError("SNAPSHOT_RELEASE_MISSING")
            version = (target / "VERSION").read_text("ascii").strip()
            if not parse_semver(version):
                raise RuntimeError("INVALID_SNAPSHOT")
            result[key] = version
        else:
            # On Windows current may be a hard link to this retained binary.
            if not target.is_file() or target.stat().st_size == 0:
                raise RuntimeError("SNAPSHOT_RELEASE_MISSING")
            result[key] = _digest(target)
    return result


def _check_state(directory: Path, info: Mapping[str, Any]) -> None:
    files = info["files"]
    if type(info["active"]) is not bool or type(info["enabled"]) is not bool or not isinstance(info["reason"], str):
        raise RuntimeError("INVALID_SNAPSHOT")
    if (info["active"] or info["enabled"]) and (not info["release"] or not files["service"]):
        raise RuntimeError("INVALID_SNAPSHOT")
    # 2.x can predate the unified database and environment. A 3.x offline
    # migration can legitimately have no installed unit or service-account home.
    version = info["targets"].get("release")
    if not version and info["reason"] in {"migrate", "upgrade", "signed-update", "resume", "rollback"}:
        raise RuntimeError("INVALID_SNAPSHOT")
    if version and (not files["data"] or (int(version.split(".")[0]) >= 3 and not files["data/gateway.db"])):
        raise RuntimeError("INVALID_SNAPSHOT")
    if files["installation"]:
        marker = json.loads((directory / "installation").read_bytes())
        if not isinstance(marker, dict) or not version or marker.get("version") != version:
            raise RuntimeError("INVALID_SNAPSHOT")
        required = ["environment", "data/gateway.db", "data/credentials.json", "config.toml"]
        if marker.get("uninstalled") is not True:
            required.extend(("service", "updater-unit", "updater", "wrapper"))
            if marker.get("update_request") is True:
                required.extend(("update-request-socket", "update-request-handler", "update-request-helper"))
        if not all(files[name] for name in required):
            raise RuntimeError("INVALID_SNAPSHOT")
    for name in (*_DATABASE_FILES, "credentials.json"):
        entry = files[f"data/{name}"]
        if entry is not None and "size" not in entry:
            raise RuntimeError("INVALID_SNAPSHOT")
    _check_database(directory, files)


def _encode(info: Mapping[str, Any]) -> bytes:
    return json.dumps(info, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _write_receipt(directory: Path, info: dict[str, Any]) -> None:
    # The checksum detects damage to presence flags, pointers and the inventory.
    # Authenticity continues to rely on the private, root-controlled directory.
    checksum = hashlib.sha256(_encode(info)).hexdigest()
    atomic_write_bytes(directory / "snapshot.json", _encode({**info, "checksum": checksum}))


def _read_receipt(paths: UpdaterPaths, directory: Path) -> dict[str, Any]:
    parent = paths.root / "backups"
    if directory.parent != parent or not directory.name.startswith("recovery-"):
        raise RuntimeError("INVALID_SNAPSHOT")
    for folder in (parent, directory):
        meta = _stat(folder)
        if meta is None or not stat.S_ISDIR(meta.st_mode):
            raise RuntimeError("INVALID_SNAPSHOT")
    receipt = directory / "snapshot.json"
    if sys.platform == "linux" and paths.root == host.ROOT:
        host.check_directory(directory, private=True)
        host.check_file(receipt, private=True, must_exist=True)
    meta = _stat(receipt)
    if meta is None or not stat.S_ISREG(meta.st_mode):
        raise RuntimeError("INVALID_SNAPSHOT")
    info = json.loads(receipt.read_bytes())
    # A pre-manifest receipt cannot distinguish a lost file from an intentional absence.
    if not isinstance(info, dict) or info.get("format") != 1:
        raise RuntimeError("INVALID_SNAPSHOT")
    if info.pop("checksum") != hashlib.sha256(_encode(info)).hexdigest():
        raise RuntimeError("INVALID_SNAPSHOT")
    if info["files"] != _inventory(paths, directory) or info["targets"] != _targets(paths, info):
        raise RuntimeError("INVALID_SNAPSHOT")
    allowed = {item.name for item in legacy_proxy_files(paths) if item.suffix in {".service", ".timer"}}
    if not isinstance(info["proxy_active"], list) or not set(info["proxy_active"]) <= allowed:
        raise RuntimeError("INVALID_SNAPSHOT")
    _check_state(directory, info)
    return info


def validate_snapshot(paths: UpdaterPaths, directory: Path) -> Mapping[str, Any]:
    """Preflight before stopping the service. Never modify the snapshot or live state."""
    with _validating():
        info = _read_receipt(paths, directory)
        if info["legacy"] != _tree(directory / "legacy"):
            raise RuntimeError("INVALID_SNAPSHOT")
        _check_destinations(paths, info["files"])
        return info


def seal_legacy_proxy(paths: UpdaterPaths, directory: Path) -> None:
    """After copying the stopped proxy and before removing any originals, bind its archive."""
    with _validating():
        info = _read_receipt(paths, directory)
        archive = directory / "legacy"
        if info["legacy"] != {"legacy": None} or not archive.is_dir() or _stat(archive) is None:
            raise RuntimeError("INVALID_SNAPSHOT")
        sources = [item for item in legacy_proxy_files(paths) if _stat(item) is not None]
        if {item.name for item in archive.iterdir()} != {item.name for item in sources}:
            raise RuntimeError("INVALID_SNAPSHOT")
        for item in sources:
            if _tree(item) != _tree(archive / item.name):
                raise RuntimeError("INVALID_SNAPSHOT")
        info["legacy"] = _tree(archive)
        _write_receipt(directory, info)


def capture(paths: UpdaterPaths, *, active: bool, enabled: bool, reason: str) -> Path:
    """Call only while the Gateway is stopped. Finalize the receipt last."""
    parent = paths.root / "backups"
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _stat(parent) is None:
        raise RuntimeError("INVALID_SNAPSHOT")
    parent.chmod(0o700)
    directory = Path(tempfile.mkdtemp(prefix="recovery-", dir=parent))
    with _validating():
        files = _tree(paths.data_dir, data=True, source=True)
        copy_state(paths.data_dir, directory / "data")
        for name, path in _managed_files(paths).items():
            files[name] = _file(path)
            if files[name] is not None:
                shutil.copy2(path, directory / name)
        for name in _HOME_FILES:
            content = _home_file(paths.codex_home / name)
            files[name] = None
            if content is not None:
                atomic_write_bytes(directory / name, content)
                saved = _file(directory / name)
                if not saved or saved["sha256"] != hashlib.sha256(content).hexdigest():
                    raise RuntimeError("INVALID_SNAPSHOT")
                files[name] = saved
        if files != _inventory(paths, directory):
            raise RuntimeError("INVALID_SNAPSHOT")
        proxy_active = [path.name for path in legacy_proxy_files(paths)
                        if path.suffix in {".service", ".timer"} and path.exists() and
                        subprocess.run(["systemctl", "is-active", "--quiet", path.name], check=False).returncode == 0]
        claude = resolve_link_target(paths.claude_dir / "current", versions_dir=paths.claude_dir / "versions")
        info = {"format": 1, "files": files, "legacy": {"legacy": None}, "proxy_active": proxy_active,
                "active": active, "enabled": enabled, "reason": reason,
                "release": str(resolve_link_target(paths.current) or ""), "claude": str(claude or "")}
        info["targets"] = _targets(paths, info)
        _check_state(directory, info)
        _write_receipt(directory, info)
    return directory


def _check_destinations(paths: UpdaterPaths, files: Mapping[str, Any]) -> bool:
    """Reject invalid destinations and return whether the old data needs displacing."""
    current = _stat(paths.data_dir)
    if current is not None and not stat.S_ISDIR(current.st_mode):
        raise RuntimeError("INVALID_SNAPSHOT")
    managed = _managed_files(paths)
    for folder in {paths.codex_home, paths.claude_dir, *(target.parent for target in managed.values())}:
        meta = _stat(folder)
        if meta is not None and not stat.S_ISDIR(meta.st_mode):
            raise RuntimeError("INVALID_SNAPSHOT")
    if sys.platform == "linux" and paths.codex_home == host.HOME / ".codex":
        _stat(host.HOME)
        if any(files[name] is not None for name in _HOME_FILES) and (not paths.codex_home.is_dir() or host.account_ids() is None):
            raise RuntimeError("INVALID_SNAPSHOT")
    for target in (*managed.values(), *(paths.codex_home / name for name in _HOME_FILES)):
        meta = _stat(target)
        if meta is not None and not stat.S_ISREG(meta.st_mode):
            raise RuntimeError("INVALID_SNAPSHOT")
    for link in (paths.current, paths.claude_dir / "current"):
        if link.is_symlink() or not link.exists():
            continue
        if os.name == "nt":
            if link == paths.current and _reparse_point(link.lstat()):
                continue  # Unprivileged Windows installations can use a directory junction.
            versions = paths.claude_dir / "versions"
            resolved = resolve_link_target(link, versions_dir=versions)
            if link != paths.current and resolved and resolved.is_file() and resolved.parent == versions.resolve():
                continue  # Windows hard-link fallback.
        raise RuntimeError("INVALID_SNAPSHOT")
    return current is not None


def restore(paths: UpdaterPaths, directory: Path) -> Mapping[str, Any]:
    """Validate again after stopping, then apply only the fully verified private copy."""
    info = validate_snapshot(paths, directory)
    files = info["files"]
    managed = _managed_files(paths)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=paths.root) as tmp:
        stage = Path(tmp)
        with _validating():
            if files["data"] is not None:
                copy_state(directory / "data", stage / "data")
            for name in (*managed, *_HOME_FILES):
                if files[name] is not None:
                    shutil.copy2(directory / name, stage / name)
            if files != _inventory(paths, stage):
                raise RuntimeError("INVALID_SNAPSHOT")
            home = {name: (stage / name).read_bytes() if files[name] is not None else None for name in _HOME_FILES}
            displace = _check_destinations(paths, files)
        if displace:
            paths.data_dir.replace(stage / "displaced")
        try:
            if files["data"] is not None:
                (stage / "data").replace(paths.data_dir)
        except BaseException:
            if displace:
                (stage / "displaced").replace(paths.data_dir)
            raise
        for name, target in managed.items():
            if files[name] is not None:
                atomic_copy(stage / name, target, files[name]["mode"])
            else:
                target.unlink(missing_ok=True)
        for name, content in home.items():
            _home_file(paths.codex_home / name, write=True, content=content)
        for key, link in (("release", paths.current), ("claude", paths.claude_dir / "current")):
            if os.name == "nt" and link.is_dir() and not link.is_symlink():
                link.rmdir()  # A validated junction, including on Python 3.10.
            if info[key]:
                switch_symlink(link, Path(info[key]))
            else:
                link.unlink(missing_ok=True)
    return info


def save_home_files(paths: UpdaterPaths, staged: Path) -> None:
    for name in _HOME_FILES:
        candidate = staged / name
        if candidate.is_file():
            _home_file(paths.codex_home / name, write=True, content=candidate.read_bytes())
