"""Read a stopped center's private export. Never execute its environment or archived code."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from argon2 import extract_parameters
from bootstrap_center import build_env_lines
from bootstrap_keys import KEY_PAIRS
from center_source import center_url
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from gateway_archive import pem, public_key
from release import load_signing_keys, verify_release
from release_fs import check_path, read_file, write_exclusive
from release_i18n import ToolError


def _settings(source: Path, url: str) -> dict[str, str]:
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


def _copy_releases(source: Path, dest: Path, public: Ed25519PublicKey) -> None:
    """Allow only complete, authenticated release triples and component pairs."""
    verify_release(source, public)
    for path in source.glob("codex-tg-*.json"):
        version = path.stem.removeprefix("codex-tg-")
        item = verify_release(source, public, version)
        for name in (path.name, path.name + ".sig", item["archive"]):
            write_exclusive(dest / name, read_file(source / name), 0o644)
        verify_release(dest, public, version)
    for name in ("latest.json", "latest.json.sig"):
        write_exclusive(dest / name, read_file(source / name), 0o644)
    verify_release(dest, public)
    history = source / "history"
    paths = [source / "components.json"]
    if check_path(history, directory=True):
        (dest / "history").mkdir(mode=0o755)
        paths.extend(history.glob("components-*.json"))
    for path in paths:
        raw = read_file(path)
        sig = read_file(path.with_suffix(".json.sig"), 64)
        try:
            public.verify(sig, raw)
            rid = json.loads(raw)["release_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", rid) or (
                path.parent == history and path.name != f"components-{rid}.json"
            ):
                raise ValueError
        except (InvalidSignature, KeyError, TypeError, ValueError):
            raise ToolError("release.invalid", path=path) from None
        target = dest / path.relative_to(source)
        write_exclusive(target, raw, 0o644)
        write_exclusive(target.with_suffix(".json.sig"), sig, 0o644)


def restore_snapshot(backup: Path, root: Path, target: Path, url: str) -> None:
    """Import into an empty managed installation only. Retain old secrets, rebuild all paths."""
    if not check_path(backup, directory=True) or (os.name != "nt" and backup.stat().st_mode & 0o077):
        raise ToolError("host.conflict", path=backup)
    if check_path(target) or any(check_path(root / path, directory=True) for path in ("keys", "data", "releases")):
        raise ToolError("host.conflict", path=root)
    if not check_path(root, directory=True):
        raise ToolError("file.missing", path=root)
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
    source_db = backup / "deploy.db"
    if not check_path(source_db) or any(
        check_path(backup / ("deploy.db" + side)) for side in ("-wal", "-shm", "-journal")
    ):
        raise ToolError("file.invalid", path=source_db)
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
        for pair in KEY_PAIRS.values():
            for name in pair:
                write_exclusive(stage / "keys" / name, read_file(source_keys / name, 4096), 0o600)
        db = stage / "data/deploy.db"
        shutil.copyfile(source_db, db)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ToolError("file.invalid", path=source_db)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"deployments", "sessions", "config_templates", "schema_migrations"} <= tables:
                raise ToolError("file.invalid", path=source_db)
        _copy_releases(backup / "releases", stage / "releases", public)
        moved: list[str] = []
        try:
            for name in ("data", "keys", "releases"):
                (stage / name).rename(root / name)
                moved.append(name)
            write_exclusive(target, ("\n".join(lines) + "\n").encode(), 0o600)
        except BaseException:
            for name in reversed(moved):
                (root / name).rename(stage / name)
            raise
