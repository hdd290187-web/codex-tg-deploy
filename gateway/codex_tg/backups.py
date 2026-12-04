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

from .credentials import atomic_json
from .pre_instructions import PromptStore
from .storage import UnifiedStorage, sanitize_goal_detail, sanitize_metadata_json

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
        raise ValueError("配置恢复目标不能是符号链接")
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
    ) -> None:
        self.data = Path(data)
        self.environment = Path(environment)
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
            "prompt": self.data / "codex-pre-instructions.txt",
            "environment": self.environment,
        }

    def _key(self, create: bool = False) -> bytes:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        _chown_root(self.directory)
        if self.key_file.is_symlink():
            raise ValueError("备份密钥路径异常")
        if create and not self.key_file.exists():
            _write_exclusive_binary(self.key_file, os.urandom(KEY_SIZE))
            _fsync_dir(self.key_file.parent)
        if self.key_file.is_symlink():
            raise ValueError("备份密钥路径异常")
        if not self.key_file.exists() or not self.key_file.is_file():
            raise ValueError("备份密钥不存在")
        self.key_file.chmod(0o600)
        _chown_root(self.key_file)
        key = self.key_file.read_bytes()
        if len(key) != KEY_SIZE:
            raise ValueError("备份密钥长度无效")
        return key

    def create(self, reason: str = "manual") -> Path:
        key = self._key(create=True)
        with UnifiedStorage(self.data / "gateway.db") as storage, storage.db.connect() as conn:
            conn.execute("BEGIN")
            tables = {
                name: [dict(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in ALL_BACKUP_TABLES
            }
            meta = [
                dict(row)
                for row in conn.execute("SELECT * FROM meta WHERE key LIKE 'endpoint_state:%'")
            ]
            conn.commit()

        files: dict[str, str | None] = {}
        for name, path in self._config_paths().items():
            if path.is_file() and not path.is_symlink():
                raw = path.read_bytes()
                if len(raw) > MAX_CONFIG_FILE_BYTES:
                    raise ValueError("配置文件超过备份大小限制")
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
                "files": files,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        nonce = os.urandom(NONCE_SIZE)
        encrypted = MAGIC + nonce + AESGCM(key).encrypt(nonce, payload, MAGIC)
        filename = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}.ctgbackup"
        destination = self.directory / filename
        _write_exclusive_binary(destination, encrypted)
        _fsync_dir(self.directory)
        return destination

    def list(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob("*.ctgbackup"), reverse=True)[:10]

    def read(self, name: str) -> dict[str, Any]:
        if not isinstance(name, str) or not BACKUP_NAME_RE.fullmatch(name):
            raise ValueError("备份名称无效")
        path = self.directory / name
        if path.is_symlink():
            raise ValueError("备份文件异常")
        if not path.is_file():
            raise ValueError("备份文件不存在")
        if path.resolve().parent != self.directory.resolve():
            raise ValueError("备份名称无效")
        size = path.stat().st_size
        if size > MAX_BACKUP_BYTES or size < len(MAGIC) + NONCE_SIZE + TAG_SIZE:
            raise ValueError("备份文件异常")
        raw = path.read_bytes()
        if not raw.startswith(MAGIC):
            raise ValueError("不是支持的加密备份")
        nonce_start = len(MAGIC)
        nonce_end = nonce_start + NONCE_SIZE
        plaintext = AESGCM(self._key()).decrypt(raw[nonce_start:nonce_end], raw[nonce_end:], MAGIC)
        result = json.loads(plaintext.decode("utf-8"))
        if not isinstance(result, dict) or result.get("format") != 1:
            raise ValueError("不支持此备份格式")
        return result

    def restore(self, name: str, chat_id: int, user_id: int) -> Path:
        saved = self.read(name)
        tables = saved.get("tables")
        chats = tables.get("chats") if isinstance(tables, dict) else None
        if (
            not isinstance(chats, list)
            or not chats
            or not all(isinstance(row, dict) and row.get("user_id") == user_id for row in chats)
            or not any(row.get("chat_id") == chat_id and row.get("user_id") == user_id for row in chats)
        ):
            raise ValueError("只能恢复当前 Telegram 授权身份的配置")
        before = self.create("before-restore")
        try:
            self._restore(saved)
        except Exception:
            self._restore(self.read(before.name))
            raise
        return before

    def _restore(self, saved: dict[str, Any]) -> None:
        paths = self._config_paths()
        saved_files = saved.get("files")
        if not isinstance(saved_files, dict):
            raise ValueError("备份文件清单格式无效")
        for name, encoded in saved_files.items():
            if name not in paths:
                raise ValueError("备份包含未知配置项")
            path = paths[name]
            if encoded is None:
                if not path.is_symlink():
                    path.unlink(missing_ok=True)
                continue
            raw = base64.b64decode(encoded, validate=True)
            _atomic_replace_binary(path, raw)

        prompt = PromptStore(self.data / "codex-pre-instructions.txt")
        prompt.save(prompt.read())

        saved_tables = saved.get("tables")
        if not isinstance(saved_tables, dict):
            raise ValueError("备份数据表格式无效")

        with UnifiedStorage(self.data / "gateway.db") as storage, storage.db.transaction() as conn:
            for table, pk_cols in _CORE_UPSERT_TABLES:
                rows = saved_tables.get(table)
                if not isinstance(rows, list):
                    raise ValueError(f"备份缺少核心表：{table}")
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
                    raise ValueError(f"备份表格式无效：{table}")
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

            for row in saved.get("meta", []):
                key = str(row.get("key", ""))
                if key.startswith("endpoint_state:"):
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                        (key, str(row["value"])),
                    )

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
