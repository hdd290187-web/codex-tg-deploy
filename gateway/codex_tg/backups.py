"""Small AES-256-GCM encrypted configuration snapshots backed by ``UnifiedStorage``.

Task histories, artifact vaults, and CLI session payloads remain in place while
all gateway configuration files and unified state tables are captured atomically.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .boundaries import topic_root
from .credentials import Credentials, atomic_json
from .i18n import t
from .pre_instructions import PromptStore
from .storage import (
    UnifiedStorage,
    make_dm_workspace_key,
    make_topic_workspace_key,
    sanitize_goal_detail,
    sanitize_metadata_json,
)
from .storage.sessions import _decode_metadata

MAGIC = b"CTGCFG1\0"
KEY_SIZE = 32
NONCE_SIZE = 12
TAG_SIZE = 16
MAX_CONFIG_FILE_BYTES = 8 * 1024 * 1024
MAX_BACKUP_BYTES = 48 * 1024 * 1024
BACKUP_NAME_RE = re.compile(r"\d{8}-\d{6}-[a-f0-9]{8}\.ctgbackup")

_CORE_UPSERT_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("chats", ("chat_id",)),
    ("thread_counters", ("thread_id",)),
    ("codex_prompt_state", ("id",)),
)

_SNAPSHOT_REPLACE_TABLES: tuple[str, ...] = (
    "authorized_groups",
    "workspaces",
    "dm_cwd_sessions",
    "goals",
)

ALL_BACKUP_TABLES: tuple[str, ...] = (
    *(name for name, _ in _CORE_UPSERT_TABLES),
    *_SNAPSHOT_REPLACE_TABLES,
)


def _preserve_workspace_binding(record: dict[str, Any], current: dict[str, Any]) -> None:
    """Restore preferences without changing the live (cwd, engine, session) binding."""
    meta = _decode_metadata(current["metadata_json"])
    saved = _decode_metadata(record.get("metadata_json"))
    meta.update({k: v for k, v in saved.items() if k not in ("sessions", "cwd_sessions", "engine_settings")})

    settings = meta.get("engine_settings")
    if not isinstance(settings, dict):
        settings = {}
    saved_settings = saved.get("engine_settings")
    for engine in ("codex", "claude"):
        slot = saved_settings.get(engine) if isinstance(saved_settings, dict) else None
        preferences = slot if isinstance(slot, dict) else {}
        # The snapshot's columns describe only its active engine. Older snapshots
        # may have those columns without a corresponding engine_settings entry.
        changes = {}
        for field in ("model", "effort", "plan_effort"):
            source = record if engine == record.get("engine") and field in record else preferences
            if field in source and (source[field] is None or isinstance(source[field], str)):
                changes[field] = source[field]
        if not changes:
            continue
        if not isinstance(settings.get(engine), dict):
            settings[engine] = {}
        settings[engine].update(changes)
        if engine == current["engine"]:
            current.update(changes)
    if settings:
        meta["engine_settings"] = settings
    current["metadata_json"] = json.dumps(meta, ensure_ascii=False)
    record.update(current)


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def _chown_root(path: Path) -> None:
    chown = getattr(os, "chown", None)
    if _is_root() and chown is not None:
        chown(path, 0, 0)


def _fsync_dir(directory: Path) -> None:
    if hasattr(os, "O_DIRECTORY"):
        dir_fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _write_exclusive_binary(path: Path, raw: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        out = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    with out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(path, 0o600)
    _chown_root(path)


def _atomic_replace_binary(path: Path, raw: bytes) -> None:
    if path.is_symlink():
        raise ValueError(t("runtime.restore_link"))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name("." + path.name + ".restore-" + uuid.uuid4().hex)
    try:
        _write_exclusive_binary(temporary, raw)
        temporary.replace(path)
        _fsync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


class Backups:
    """Create, authenticate, list, and atomically restore encrypted config backups."""

    def __init__(
        self,
        data: Path,
        environment: Path = Path("/etc/codex-tg.env"),
        *_legacy_args: Any,
        codex_home: Path | None = None,
        workspace_root: Path | None = None,
        managed_environment: bool = False,
        database_path: Path | None = None,
    ) -> None:
        self.data = Path(data)
        self.environment = Path(environment)
        self.database_path = database_path or self.data / "gateway.db"
        self.workspace_root = workspace_root
        self.managed_environment = managed_environment
        self.preserved_locations = 0
        self._codex_home = Path(codex_home) if codex_home is not None else None
        self.directory = self.data / "backups"
        self.key_file = self.data / "backup.key"

    def _config_paths(self) -> dict[str, Path]:
        codex_home = (
            self._codex_home
            if self._codex_home is not None
            else Path(os.getenv("CODEX_HOME", "/root/.codex"))
        )
        return {
            "credentials": self.data / "credentials.json",
            "inbox-key": self.data / "inbox.key",
            "codex-config": codex_home / "config.toml",
            "claude-settings": self.data / "claude" / "settings.json",
            "config-state": self.data / "config-template-state" / "state.json",
            "codex-template-base": self.data / "config-template-state" / "codex.toml",
            "claude-template-base": self.data / "config-template-state" / "claude.json",
            "prompt": self.data / "codex-pre-instructions.txt",
            "environment": self.environment,
        }

    def _key(self, create: bool = False) -> bytes:
        if self.directory.is_symlink() or self.data.is_symlink():
            raise ValueError(t("runtime.backup_file"))
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        _chown_root(self.directory)
        if self.key_file.is_symlink():
            raise ValueError(t("runtime.key_path"))
        if create and not self.key_file.exists():
            _write_exclusive_binary(self.key_file, os.urandom(KEY_SIZE))
            _fsync_dir(self.key_file.parent)
        if self.key_file.is_symlink():
            raise ValueError(t("runtime.key_path"))
        if not self.key_file.exists() or not self.key_file.is_file():
            raise ValueError(t("runtime.key_missing"))
        if self.key_file.stat().st_nlink != 1:
            raise ValueError(t("runtime.key_path"))
        self.key_file.chmod(0o600)
        _chown_root(self.key_file)
        key = self.key_file.read_bytes()
        if len(key) != KEY_SIZE:
            raise ValueError(t("runtime.key_size"))
        return key

    def create(self, reason: str = "manual") -> Path:
        key = self._key(create=True)
        with UnifiedStorage(self.database_path) as storage, storage.db.connect() as conn:
            conn.execute("BEGIN")
            tables = {
                name: [dict(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in ALL_BACKUP_TABLES
            }
            meta = [
                dict(row)
                for row in conn.execute("SELECT * FROM meta WHERE key LIKE 'endpoint_state:%' "
                                        "OR key LIKE 'locale:%' OR key LIKE 'timezone:%'")
            ]
            conn.commit()

        files: dict[str, str | None] = {}
        for name, path in self._config_paths().items():
            if self.managed_environment and name in ("environment", "inbox-key"):
                # Neither the root environment nor the live inbox encryption key is a chat setting.
                continue
            if path.is_file() and not path.is_symlink():
                if path.parent.is_symlink() or path.stat().st_nlink != 1:
                    raise ValueError(t("runtime.restore_link"))
                if path.stat().st_size > MAX_CONFIG_FILE_BYTES:
                    raise ValueError(t("runtime.config_size"))
                raw = path.read_bytes()
                if len(raw) > MAX_CONFIG_FILE_BYTES:
                    raise ValueError(t("runtime.config_size"))
                files[name] = base64.b64encode(raw).decode("ascii")
            else:
                files[name] = None

        payload = json.dumps(
            {
                "format": 1,
                "created_at": int(time.time()),
                "reason": reason,
                "tables": tables,
                "meta": meta,
                "complete_preferences": True,
                "files": files,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        nonce = os.urandom(NONCE_SIZE)
        encrypted = MAGIC + nonce + AESGCM(key).encrypt(nonce, payload, MAGIC)
        if len(encrypted) > MAX_BACKUP_BYTES:
            raise ValueError(t("runtime.backup_file"))
        filename = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}.ctgbackup"
        destination = self.directory / filename
        _write_exclusive_binary(destination, encrypted)
        _fsync_dir(self.directory)
        return destination

    def list(self) -> list[Path]:
        if not self.directory.is_dir() or self.directory.is_symlink():
            return []
        return sorted(self.directory.glob("*.ctgbackup"), reverse=True)[:10]

    def read(self, name: str) -> dict[str, Any]:
        if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name):
            raise ValueError(t("runtime.backup_name"))
        path = self.directory / name
        if path.is_symlink():
            raise ValueError(t("runtime.backup_file"))
        if not path.is_file():
            raise ValueError(t("runtime.backup_missing"))
        if path.resolve().parent != self.directory.resolve():
            raise ValueError(t("runtime.backup_name"))
        size = path.stat().st_size
        if size > MAX_BACKUP_BYTES or size < len(MAGIC) + NONCE_SIZE + TAG_SIZE:
            raise ValueError(t("runtime.backup_file"))
        raw = path.read_bytes()
        if not raw.startswith(MAGIC):
            raise ValueError(t("runtime.backup_magic"))
        nonce_start = len(MAGIC)
        nonce_end = nonce_start + NONCE_SIZE
        plaintext = AESGCM(self._key()).decrypt(raw[nonce_start:nonce_end], raw[nonce_end:], MAGIC)
        result = json.loads(plaintext.decode("utf-8"))
        if not isinstance(result, dict) or result.get("format") != 1:
            raise ValueError(t("runtime.backup_format"))
        return result

    def restore(self, name: str, chat_id: int, user_id: int) -> Path:
        saved = self.read(name)
        self.preserved_locations = 0
        tables = saved.get("tables")
        chats = tables.get("chats") if isinstance(tables, dict) else None
        if (
            not isinstance(tables, dict)
            or not isinstance(chats, list)
            or not chats
            or not all(isinstance(row, dict) and row.get("user_id") == user_id for row in chats)
            or not any(row.get("chat_id") == chat_id and row.get("user_id") == user_id for row in chats)
        ):
            raise ValueError(t("runtime.backup_owner"))
        if any(group.get("bound_by_user_id") != user_id for group in tables.get("authorized_groups", [])):
            raise ValueError(t("runtime.backup_owner"))
        if self.workspace_root is not None:
            self._check_directories(tables, chat_id)
        before = self.create("before-restore")
        try:
            self._restore(saved)
        except Exception:
            self._restore(self.read(before.name), undo=True)
            raise
        return before

    def _check_directories(self, tables: dict[str, Any], owner_chat: int) -> None:
        # A historical project may have been removed. Accept a missing directory
        # only under its original boundary. Dispatch also checks that it exists.
        root = self.workspace_root
        if root is None or not root.is_dir() or root.is_symlink():
            raise ValueError(t("runtime.backup_boundary"))
        preserve_dm = False
        for table in ("workspaces", "dm_cwd_sessions"):
            for record in tables.get(table, []):
                chat = int(record["chat_id"])
                topic = record.get("topic_id")
                if chat == owner_chat and topic is None:
                    boundary = root
                    expected = make_dm_workspace_key(chat)
                elif table == "workspaces" and chat < 0 and isinstance(topic, int):
                    boundary = topic_root(root, chat, topic)
                    expected = make_topic_workspace_key(chat, topic)
                else:
                    raise ValueError(t("runtime.backup_boundary"))
                candidate = Path(record.get("cwd") or "")
                if (table == "workspaces" and record.get("workspace_key") != expected) or not candidate.is_absolute():
                    raise ValueError(t("runtime.backup_boundary"))
                if candidate.resolve().is_relative_to(boundary):
                    continue
                if (candidate.is_relative_to(root) or candidate.resolve().is_relative_to(root)
                        or ".." in candidate.parts or candidate.is_symlink()):
                    # Reject a sibling Topic, traversal or a changed link, even when
                    # the current host contains the same project.
                    raise ValueError(t("runtime.backup_boundary"))
                if table == "dm_cwd_sessions":
                    # An absolute v3 location outside this root is inert history.
                    # /cd validates the target before looking up a session.
                    continue
                # The host may have moved a v3 project since this snapshot. Retain
                # its current binding. Never turn a blocked legacy path into a
                # runnable workspace, or attach its old session to another path.
                with UnifiedStorage(self.database_path) as storage, storage.db.connect() as conn:
                    current = conn.execute(
                        "SELECT * FROM workspaces WHERE workspace_key=? AND chat_id=?", (expected, chat)
                    ).fetchone()
                if (current is None or current["topic_id"] != topic
                        or (current["cwd"] != str(candidate)
                            and not Path(current["cwd"]).resolve().is_relative_to(boundary))):
                    raise ValueError(t("runtime.backup_boundary"))
                _preserve_workspace_binding(record, dict(current))
                self.preserved_locations += 1
                if chat == owner_chat:
                    preserve_dm = True

        if preserve_dm and "dm_cwd_sessions" in tables:
            # A v3 snapshot outside the new root cannot describe sessions created
            # after relocation. Keep the new DM mappings with their workspace.
            # Old locations remain history and must still pass /cd before use.
            historic = [row for row in tables["dm_cwd_sessions"]
                        if not Path(row["cwd"]).resolve().is_relative_to(root)]
            with UnifiedStorage(self.database_path) as storage, storage.db.connect() as conn:
                mappings = conn.execute("SELECT * FROM dm_cwd_sessions WHERE chat_id=?", (owner_chat,))
                for row in mappings:
                    cwd = Path(row["cwd"])
                    if cwd.is_absolute() and cwd.is_relative_to(root) and cwd.resolve().is_relative_to(root):
                        historic.append(dict(row))
            tables["dm_cwd_sessions"] = historic

    def _restore(self, saved: dict[str, Any], *, undo: bool = False) -> None:
        paths = self._config_paths()
        saved_files = saved.get("files")
        if not isinstance(saved_files, dict):
            raise ValueError(t("runtime.backup_manifest"))
        if "config-state" in saved_files:
            # A legacy snapshot may predate saved merge bases. The currently
            # installed bases may be newer than the restored state and could
            # silently hide edits. Treat missing bases as first-sync inputs.
            saved_files = {"codex-template-base": None, "claude-template-base": None, **saved_files}
        for name, encoded in saved_files.items():
            if name not in paths:
                raise ValueError(t("runtime.backup_unknown"))
            if self.managed_environment and name in ("environment", "inbox-key"):
                continue
            path = paths[name]
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError(t("runtime.restore_link"))
            raw = None if encoded is None else base64.b64decode(encoded, validate=True)
            if raw is not None and len(raw) > MAX_CONFIG_FILE_BYTES:
                raise ValueError(t("runtime.config_size"))
            if self.managed_environment and name == "credentials" and not undo:
                if saved.get("complete_preferences") is True:
                    raw = Credentials.managed_restore_bytes(raw)
                    if len(raw) > MAX_CONFIG_FILE_BYTES:
                        raise ValueError(t("runtime.config_size"))
                elif raw is None:
                    # An old export may have kept credentials only in the admin
                    # environment. It cannot tell us to remove a live binding.
                    continue
            if raw is None:
                path.unlink(missing_ok=True)
                continue
            _atomic_replace_binary(path, raw)

        prompt = PromptStore(self.data / "codex-pre-instructions.txt")
        prompt.save(prompt.read())

        saved_tables = saved.get("tables")
        if not isinstance(saved_tables, dict):
            raise ValueError(t("runtime.backup_tables"))

        with UnifiedStorage(self.database_path) as storage, storage.db.transaction() as conn:
            for table, pk_cols in _CORE_UPSERT_TABLES:
                rows = saved_tables.get(table)
                if not isinstance(rows, list):
                    raise ValueError(t("runtime.table_missing", table=table))
                allowed = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")}
                for row in rows:
                    columns = [key for key in row if key in allowed]
                    if not columns:
                        continue
                    non_pk = [c for c in columns if c not in pk_cols]
                    conflict_cols = ",".join(pk_cols)
                    if non_pk:
                        updates = ",".join(f"{c}=excluded.{c}" for c in non_pk)
                        conflict_clause = f"ON CONFLICT({conflict_cols}) DO UPDATE SET {updates}"
                    else:
                        conflict_clause = f"ON CONFLICT({conflict_cols}) DO NOTHING"
                    conn.execute(
                        f"INSERT INTO {table}({','.join(columns)}) "
                        f"VALUES({','.join('?' for _ in columns)}) {conflict_clause}",
                        [row[c] for c in columns],
                    )

            # Extended unified tables: skip safely for legacy format-1 snapshots,
            # replace atomically when present.
            for table in _SNAPSHOT_REPLACE_TABLES:
                if table not in saved_tables:
                    continue
                rows = saved_tables[table]
                if not isinstance(rows, list):
                    raise ValueError(t("runtime.table_invalid", table=table))
                allowed = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})")}
                conn.execute(f"DELETE FROM {table}")
                for row in rows:
                    columns = [key for key in row if key in allowed]
                    if not columns:
                        continue
                    values: list[Any] = []
                    for col in columns:
                        val = row[col]
                        if table == "goals" and col == "metadata_json":
                            val = sanitize_metadata_json(val)
                        elif table == "goals" and col == "detail" and val is not None:
                            val = sanitize_goal_detail(str(val))
                        values.append(val)
                    conn.execute(
                        f"INSERT INTO {table}({','.join(columns)}) "
                        f"VALUES({','.join('?' for _ in columns)})",
                        values,
                    )

            if saved.get("complete_preferences") is True:
                # Legacy format-1 snapshots did not capture all three namespaces.
                # Never clear unrelated inbox offsets, migration flags or job state.
                conn.execute("DELETE FROM meta WHERE key GLOB 'endpoint_state:*' "
                             "OR key GLOB 'locale:*' OR key GLOB 'timezone:*'")
            for row in saved.get("meta", []):
                key = str(row.get("key", ""))
                if key.startswith(("endpoint_state:", "locale:", "timezone:")):
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                        (key, str(row["value"])),
                    )

            if saved.get("complete_preferences") is not True and "workspaces" in saved_tables:
                # The first-start migration may already have run before these
                # v3 workspaces returned. Respect live and saved preferences.
                for prefix, value in (("locale:", "zh-CN"), ("timezone:", "Asia/Shanghai")):
                    conn.execute("INSERT OR IGNORE INTO meta(key,value) SELECT ? || workspace_key, ? FROM workspaces",
                                 (prefix, value))

            conn.execute(
                """
                UPDATE thread_counters
                SET last_task_number = MAX(
                    last_task_number,
                    COALESCE(
                        (SELECT MAX(thread_task_number) FROM tasks WHERE tasks.thread_id = thread_counters.thread_id),
                        0
                    )
                )
                """
            )

        atomic_json(
            self.data / "restore-status.json",
            {"restored_at": int(time.time()), "state": "RESTORED"},
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path("/opt/codex-tg/data"))
    parser.add_argument("--reason", default="update")
    args = parser.parse_args()
    print(Backups(args.data).create(args.reason).name)


if __name__ == "__main__":
    main()
