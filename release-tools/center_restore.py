"""Seal and verify offline center data without running archived code or environment files."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from center_source import center_url
from center_wal import verify_wal
from release_fs import check_path, read_file, sync_directory, write_exclusive
from release_i18n import Parser, ToolError, arguments, run, text

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# These helpers also run under the host's isolated interpreter, before the venv exists.
DATABASE_FILES = ("deploy.db", "deploy.db-wal", "deploy.db-journal")
SHM = "deploy.db-shm"
COMPONENT_FILES = ("components.json", "components.json.sig")
_SWITCH_FILES = (".component-sync.pending", ".components.previous.json", ".components.previous.json.sig")
_COMPONENT_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
RECEIPT = "snapshot.json"
FileSet = dict[str, dict[str, int | str] | None]


@contextmanager
def _regular_file(path: Path) -> Iterator[BinaryIO]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
            raise ToolError("file.unsafe", path=path)
        yield stream
        end = path.lstat()
        if not os.path.samestat(info, end) or stream.tell() != info.st_size or end.st_mtime_ns != info.st_mtime_ns:
            raise ToolError("host.snapshot_invalid", path=path.parent)


def file_record(path: Path) -> dict[str, int | str] | None:
    """Only a missing regular file counts as absent. Hash large databases in bounded chunks."""
    if not check_path(path):
        return None
    digest = hashlib.sha256()
    with _regular_file(path) as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return {"size": stream.tell(), "sha256": digest.hexdigest()}


def database_files(directory: Path) -> FileSet:
    # The shared-memory index is transient. Never trust, archive or restore it.
    files = {name: file_record(directory / name) for name in DATABASE_FILES}
    if files["deploy.db"] is None:
        raise ToolError("host.snapshot_invalid", path=directory)
    return files


def receipt(files: FileSet, *, kind: str, **identity: str) -> bytes:
    """Recompute the canonical receipt from trusted names. Never use a manifest as a path list."""
    info = {"format": 1, "kind": kind, "files": {**files, SHM: None}, **identity}
    checksum = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
    return json.dumps({**info, "checksum": checksum}, sort_keys=True).encode()


def copy_database(source: Path, dest: Path, files: FileSet) -> None:
    for name in DATABASE_FILES:
        if files[name] is None:
            continue
        path = dest / name
        if not check_path(source / name):
            raise ToolError("host.snapshot_invalid", path=source)
        with _regular_file(source / name) as original, path.open("xb") as output:
            shutil.copyfileobj(original, output)
            output.flush()
            if os.name != "nt":
                path.chmod(0o600)
            os.fsync(output.fileno())
    if database_files(dest) != files or check_path(dest / SHM):
        raise ToolError("host.snapshot_invalid", path=source)


@dataclass(frozen=True)
class ComponentPair:
    raw: bytes
    signature: bytes
    release_id: str
    codex: str
    cli: str
    claude: str

    @property
    def archive_name(self) -> str:
        return f"components-{self.release_id}.json"

    def files(self) -> dict[str, bytes]:
        return {COMPONENT_FILES[0]: self.raw, COMPONENT_FILES[1]: self.signature}


def check_switch(directory: Path) -> None:
    # Never discard recovery state by copying only the public files of an interrupted switch.
    if any(check_path(directory / name) for name in _SWITCH_FILES):
        raise ToolError("host.snapshot_invalid", path=directory)


def read_components(directory: Path) -> ComponentPair | None:
    check_switch(directory)
    manifest, signature = (directory / name for name in COMPONENT_FILES)
    present = check_path(manifest), check_path(signature)
    if not any(present):
        return None
    if not all(present):
        raise ToolError("host.snapshot_invalid", path=directory)
    raw, sig = read_file(manifest), read_file(signature, 64)
    try:
        item = json.loads(raw.decode("utf-8"))
        rid = item["release_id"]
        versions = item["codex"]["version"], item["codex"]["cli_version"], item["claude"]["version"]
        if len(sig) != 64 or not _COMPONENT_ID.fullmatch(rid) or not all(isinstance(v, str) and v for v in versions):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ToolError("release.invalid", path=manifest) from None
    return ComponentPair(raw, sig, rid, *versions)


def missing_archive(releases: Path, pair: ComponentPair) -> dict[Path, bytes]:
    """A verified live pair can replenish its own pruned archive, never replace a conflicting one."""
    archive = releases / "history" / pair.archive_name
    missing = {}
    for path, content in ((archive, pair.raw), (archive.with_suffix(".json.sig"), pair.signature)):
        if not check_path(path):
            missing[path] = content
        elif read_file(path) != content:
            raise ToolError("host.conflict", path=path)
    return missing


def _check_active(conn: sqlite3.Connection, tables: set[str], pair: ComponentPair | None, directory: Path) -> None:
    """Match the signer's exact row on the recovered SQLite view, including WAL-only commits."""
    rows = []
    if "component_releases" in tables:
        rows = conn.execute(
            """SELECT id, codex_version, codex_cli_version, claude_version, manifest_json,
                      manifest_sha256, signature_b64, archive_path
               FROM component_releases WHERE status='ACTIVE' LIMIT 2"""
        ).fetchall()
    if pair is None:
        if rows:
            raise ToolError("host.snapshot_invalid", path=directory)
        return
    expected = (
        pair.release_id,
        pair.codex,
        pair.cli,
        pair.claude,
        pair.raw.decode("utf-8"),
        hashlib.sha256(pair.raw).hexdigest(),
        base64.b64encode(pair.signature).decode("ascii"),
        "history/" + pair.archive_name,
    )
    if rows != [expected]:
        raise ToolError("host.snapshot_invalid", path=directory)


def check_database(
    directory: Path,
    files: FileSet,
    *,
    scratch: Path | None = None,
    export: Path | None = None,
    components: ComponentPair | None = None,
) -> None:
    """Allow SQLite to rebuild SHM and recover journals only in a disposable, byte-checked copy."""
    try:
        with tempfile.TemporaryDirectory(prefix=".sqlite-", dir=scratch) as tmp:
            work = Path(tmp)
            copy_database(directory, work, files)
            # SQLite may silently stop at a damaged frame and report an intact older database.
            wal = files["deploy.db-wal"]
            if wal is not None and wal["size"]:
                try:
                    verify_wal(work / "deploy.db-wal")
                except (ValueError, OSError):
                    raise ToolError("host.sqlite_invalid", path=directory) from None
            # immutable=1 would silently ignore committed frames that only exist in the WAL.
            uri = (work / "deploy.db").absolute().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("PRAGMA temp_store=MEMORY")
                if conn.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
                    raise ToolError("host.sqlite_invalid", path=directory)
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"deployments", "sessions", "config_templates", "schema_migrations"} <= tables:
                    raise ToolError("host.sqlite_invalid", path=directory)
                version = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
                if not isinstance(version, int) or version < 1:
                    raise ToolError("host.sqlite_invalid", path=directory)
                _check_active(conn, tables, components, directory)
                if export is not None:
                    write_exclusive(export, b"", 0o600)
                    with closing(sqlite3.connect(export)) as dest:
                        conn.backup(dest)
    except sqlite3.Error:
        raise ToolError("host.sqlite_invalid", path=directory) from None


def check_recovery(root: Path) -> Path:
    recovery = root / ".restore-data"
    if check_path(recovery, directory=True):
        raise ToolError("host.restore_interrupted", path=recovery)
    return recovery


def _private_export(backup: Path) -> None:
    if not check_path(backup, directory=True):
        raise ToolError("host.conflict", path=backup)
    info = backup.lstat()
    if sys.platform != "win32" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ToolError("host.conflict", path=backup)


def _asset_files(directory: Path) -> FileSet:
    files: FileSet = {}
    for name in ("keys", "releases", "releases/history"):
        folder = directory / name
        if not check_path(folder, directory=True):
            continue
        for item in folder.iterdir():
            relative = item.relative_to(directory).as_posix()
            if relative != "releases/history":
                files[relative] = file_record(item)
    return files


def _export_files(backup: Path, *, sealed: bool) -> FileSet:
    """Inventory the entire private transfer, including detached signatures and historical releases."""
    _private_export(backup)
    names = {"codex-deploy.env", "keys", "releases"}
    if sealed:
        names.update((RECEIPT, "deploy.db"))
    if {item.name for item in backup.iterdir()} != names:
        raise ToolError("host.snapshot_invalid", path=backup)
    check_switch(backup / "releases")
    files = _asset_files(backup)
    files["codex-deploy.env"] = file_record(backup / "codex-deploy.env")
    required = {
        "codex-deploy.env",
        "keys/config-template-public.pem",
        "keys/config-template-private.pem",
        "keys/release-public.pem",
        "keys/release-private.pem",
        "releases/latest.json",
        "releases/latest.json.sig",
    }
    if not required <= files.keys() or None in files.values():
        raise ToolError("host.snapshot_invalid", path=backup)
    return files


def export_snapshot(data: Path, backup: Path) -> None:
    """Produce a fresh standalone SQLite backup on the stopped source. Never seal a supplied DB."""
    assets = _export_files(backup, sealed=False)
    components = read_components(backup / "releases")
    source = database_files(data)
    check_path(data / SHM)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=backup.parent) as tmp:
        stage = Path(tmp)
        check_database(data, source, scratch=stage, export=stage / "deploy.db", components=components)
        files = database_files(stage)
        if any(files[name] is not None for name in DATABASE_FILES[1:]) or check_path(stage / SHM):
            raise ToolError("host.snapshot_invalid", path=data)
        check_database(stage, files, scratch=stage, components=components)
        if database_files(data) != source or _export_files(backup, sealed=False) != assets:
            raise ToolError("host.snapshot_invalid", path=data)
        copy_database(stage, backup, files)
        sync_directory(backup)
        write_exclusive(backup / RECEIPT, receipt({**files, **assets}, kind="migration"), 0o600)
        sync_directory(backup)


def _verified_export(backup: Path) -> tuple[FileSet, FileSet]:
    assets = _export_files(backup, sealed=True)
    files = database_files(backup)
    if read_file(backup / RECEIPT) != receipt({**files, **assets}, kind="migration"):
        raise ToolError("host.snapshot_invalid", path=backup)
    return files, assets


def verify_export(backup: Path) -> None:
    files, _ = _verified_export(backup)
    check_database(backup, files, components=read_components(backup / "releases"))


def _settings(source: Path, url: str) -> dict[str, str]:
    from argon2 import extract_parameters

    values: dict[str, str] = {}
    for line in read_file(source, 16384).decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r'([A-Z_]+)="([^"\\]*)"', line)
        if not item or item[1] in values:
            raise ToolError("file.invalid", path=source)
        values[item[1]] = item[2]
    try:
        if center_url(values["PUBLIC_BASE_URL"]) != center_url(url):
            raise ToolError("env.invalid")
        extract_parameters(values["CODEX_DEPLOY_PASSWORD_HASH"])
        for name in ("CODEX_DEPLOY_MASTER_KEY", "CODEX_DEPLOY_TOKEN_PEPPER"):
            if len(base64.b64decode(values[name], altchars=b"-_", validate=True)) != 32:
                raise ValueError
    except (KeyError, ValueError):
        raise ToolError("file.invalid", path=source) from None
    return values


def _copy_releases(source: Path, dest: Path, public: Ed25519PublicKey) -> set[str]:
    """Allow only complete, authenticated release triples and component pairs."""
    from cryptography.exceptions import InvalidSignature
    from release import verify_release

    expected: set[str] = set()

    def copy(relative: str, content: bytes) -> None:
        expected.add("releases/" + relative)
        write_exclusive(dest / relative, content, 0o644)

    verify_release(source, public)
    for path in source.glob("codex-tg-*.json"):
        version = path.stem.removeprefix("codex-tg-")
        item = verify_release(source, public, version)
        for name in (path.name, path.name + ".sig", item["archive"]):
            copy(name, read_file(source / name))
        verify_release(dest, public, version)
    for name in ("latest.json", "latest.json.sig"):
        copy(name, read_file(source / name))
    verify_release(dest, public)
    history = source / "history"
    paths = [source / "components.json"] if read_components(source) else []
    if check_path(history, directory=True):
        (dest / "history").mkdir(mode=0o755)
        paths.extend(history.glob("components-*.json"))
    for path in paths:
        raw = read_file(path)
        sig = read_file(path.with_suffix(".json.sig"), 64)
        try:
            public.verify(sig, raw)
            rid = json.loads(raw)["release_id"]
            if not _COMPONENT_ID.fullmatch(rid) or (path.parent == history and path.name != f"components-{rid}.json"):
                raise ValueError
        except (InvalidSignature, KeyError, TypeError, ValueError):
            raise ToolError("release.invalid", path=path) from None
        relative = path.relative_to(source).as_posix()
        copy(relative, raw)
        copy(relative + ".sig", sig)
    return expected


def restore_snapshot(backup: Path, root: Path, target: Path, url: str) -> None:
    """Import into an empty managed installation only. Retain old secrets, rebuild all paths."""
    from bootstrap_center import build_env_lines
    from bootstrap_keys import KEY_PAIRS
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from gateway_archive import pem, public_key
    from release import load_signing_keys

    if check_path(target) or any(check_path(root / path, directory=True) for path in ("keys", "data", "releases")):
        raise ToolError("host.conflict", path=root)
    if not check_path(root, directory=True):
        raise ToolError("file.missing", path=root)
    recovery = check_recovery(root)
    files, assets = _verified_export(backup)
    settings = _settings(backup / "codex-deploy.env", url)
    lines = build_env_lines(
        password_hash=settings["CODEX_DEPLOY_PASSWORD_HASH"],
        public_base_url=url,
        data_dir="/opt/codex-deploy/data",
        keys_dir="/opt/codex-deploy/keys",
        releases_dir="/opt/codex-deploy/releases",
        installer_path="/opt/codex-deploy/current/installer/install.sh",
    )
    for idx, line in enumerate(lines):
        key = line.partition("=")[0]
        if key in {"CODEX_DEPLOY_MASTER_KEY", "CODEX_DEPLOY_TOKEN_PEPPER"}:
            lines[idx] = f'{key}="{settings[key]}"'
    source_keys = backup / "keys"
    _, public = load_signing_keys(source_keys)
    cfg_public = public_key(source_keys / "config-template-public.pem")
    private = serialization.load_pem_private_key(
        read_file(source_keys / "config-template-private.pem", 4096), password=None
    )
    if (
        not isinstance(private, Ed25519PrivateKey)
        or pem(private.public_key()) != pem(cfg_public)
        or pem(public) == pem(cfg_public)
    ):
        raise ToolError("key.invalid", path=source_keys)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=root) as tmp:
        stage = Path(tmp)
        for name in ("data", "keys", "releases"):
            (stage / name).mkdir(mode=0o700)
        expected = {"keys/" + name for pair in KEY_PAIRS.values() for name in pair}
        for relative in expected:
            write_exclusive(stage / relative, read_file(backup / relative, 4096), 0o600)
        copy_database(backup, stage / "data", files)
        expected.update(_copy_releases(backup / "releases", stage / "releases", public))
        if _verified_export(backup) != (files, assets) or _asset_files(stage) != {
            name: assets.get(name) for name in expected
        }:
            raise ToolError("host.snapshot_invalid", path=backup)
        components = read_components(stage / "releases")
        check_database(stage / "data", files, scratch=stage, components=components)
        if components:
            # Only duplicate bytes authenticated by _copy_releases and matched to the recovered ACTIVE row.
            for path, content in missing_archive(stage / "releases", components).items():
                path.parent.mkdir(mode=0o755, exist_ok=True)
                write_exclusive(path, content, 0o644)
                if read_file(path) != content:
                    raise ToolError("host.snapshot_invalid", path=backup)
        for folder in ("data", "keys", "releases/history", "releases"):
            if check_path(stage / folder, directory=True):
                sync_directory(stage / folder)
        # A hard stop must block a fresh install from generating a second identity
        # over a partially imported database. An ordinary interruption is reversible.
        recovery.mkdir(mode=0o700)
        sync_directory(root)
        names = ("data", "keys", "releases")
        try:
            for name in names:
                (stage / name).rename(root / name)
            sync_directory(root)
            write_exclusive(target, ("\n".join(lines) + "\n").encode(), 0o600)
            sync_directory(target.parent)
        except BaseException:
            if not check_path(target):
                for name in reversed(names):
                    if not check_path(stage / name, directory=True):
                        (root / name).rename(stage / name)
                sync_directory(root)
                recovery.rmdir()
            raise
        recovery.rmdir()
        sync_directory(root)


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("host.export_help", locale))
    parser.add_argument("--data-dir", type=Path, required=True, help=parser.t("host.export_data"))
    parser.add_argument("--output", type=Path, required=True, help=parser.t("host.export_output"))
    args = parser.parse_args(raw)
    export_snapshot(args.data_dir.absolute(), args.output.absolute())
    print(parser.t("host.exported", path=args.output))
    return 0


if __name__ == "__main__":
    run(main)
