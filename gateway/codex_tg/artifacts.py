"""Secure immutable artifact vault, content/ZIP inspection, and >48 MB splitting."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO

from .config_files import atomic_write
from .i18n import t
from .storage import ArtifactStore, StorageDB, TaskStore, UnifiedStorage

CHUNK_SIZE = 48_000_000  # Below both decimal and binary interpretations of 50 MB.
MAX_FILE = 2 * 1024 * 1024 * 1024
MAX_FILES = 40
MAX_ZIP_ENTRIES = 10_000
READ_BLOCK_SIZE = 1024 * 1024
SLIDING_WINDOW_BYTES = 8192

EXTENSIONS: set[str] = {
    "doc", "docx", "odt", "xls", "xlsx", "ods", "ppt", "pptx", "odp", "pdf",
    "txt", "csv", "tsv", "json", "jsonl", "xml", "yaml", "yml",
    "zip", "gz", "tar", "tgz", "7z", "rar",
    "png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico",
    "mp4", "mov", "mkv", "webm", "avi",
    "mp3", "wav", "ogg", "flac",
    "py", "js", "jsx", "ts", "tsx", "html", "css", "scss", "sh", "bash", "sql",
    "md", "rst", "c", "cpp", "h", "hpp", "go", "rs", "java", "kt", "swift",
    "rb", "php", "lua", "toml", "ini", "log", "ipynb",
}

PRIVATE_NAMES: set[str] = {
    ".env",
    "credentials.json",
    "auth.json",
    "gateway.db",
    "shadow",
    "passwd",
    "id_rsa",
    "id_ed25519",
    "config.json",
    "backup.key",
    "inbox.key",
    "release-private.pem",
}

PRIVATE_SUFFIXES: tuple[str, ...] = (".key", ".pem", ".p12", ".pfx", ".ctgbackup")

SECRET_RE = re.compile(
    rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
    rb"|(?<![0-9])[0-9]{6,15}:[A-Za-z0-9_-]{20,}"
    rb"|\b(?:sk-ant-|sk-proj-|sk-|tvly-)[A-Za-z0-9_-]{20,}"
    rb"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b"
    rb"|\bAKIA[A-Z0-9]{16}\b"
)

_STATIC_DENIED_DIRS: tuple[Path, ...] = (
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/etc"),
    Path("/root/.ssh"),
    Path("/root/.codex"),
    Path("/root/.claude"),
    Path("/opt/codex-deploy/keys"),
)

_MERGE_SCRIPT_TEMPLATE = """# Put all parts, merge.json and this script in the same folder; run with Python 3.
import hashlib
import json
import pathlib

root = pathlib.Path(__file__).resolve().parent
meta_path = pathlib.Path(__file__).resolve().with_suffix(".json")
meta = json.loads(meta_path.read_text(encoding="utf-8"))
destination = root / meta["file"]
digest = hashlib.sha256()
total = 0
with destination.open("xb") as output:
    for part in meta["parts"]:
        part_path = root / part["file"]
        part_digest = hashlib.sha256()
        part_size = 0
        with part_path.open("rb") as src:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                part_digest.update(chunk)
                digest.update(chunk)
                part_size += len(chunk)
        assert part_size == part["size"], f"Part size mismatch: {part['file']}"
        assert part_digest.hexdigest() == part["sha256"], f"Part checksum mismatch: {part['file']}"
        total += part_size
assert total == meta["size"], "File size mismatch"
assert digest.hexdigest() == meta["sha256"], "File checksum mismatch"
print("Restored:", destination.name)
"""


class ArtifactError(ValueError):
    """Raised when an artifact violates path, safety, integrity, or size rules."""


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction()) if callable(is_junction) else False


def _safe_open_readonly(path: Path) -> int:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if os.name != "posix" or os.open not in os.supports_dir_fd:
        return os.open(path, flags)
    # Resolve each directory through a pinned descriptor, never follow a parent
    # that is swapped for a symlink between the validation and copy steps.
    dirs = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path.anchor, dirs)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, dirs, dir_fd=fd)
            os.close(fd)
            fd = child
        return os.open(path.name, flags, dir_fd=fd)
    finally:
        os.close(fd)


def _atomic_write_artifact_file(path: Path, data: bytes) -> None:
    if _is_link(path):
        raise ArtifactError(t("runtime.manifest_invalid"))
    atomic_write(path, data)


def validate_directory(value: str, current: str = "/") -> str:
    if not value or any(ord(c) < 32 for c in value):
        raise ValueError(t("runtime.dir_input"))
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(current) / path
    path = path.resolve(strict=True)
    if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
        raise ValueError(t("runtime.dir_missing"))
    return str(path)


class Artifacts:
    """Immutable artifact vault with strict security screening and chunked splitting."""

    def __init__(
        self,
        data: Path,
        store: Any,
        secrets: Callable[[], Iterable[str]],
        *,
        chunk_size: int | None = None,
    ) -> None:
        if chunk_size is not None and chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.data = Path(data)
        self.store = store
        self.secrets = secrets
        self._chunk_size = chunk_size
        self._artifact_store, self._task_store = self._adapt_store(store)
        self.outboxes = self.data / "task-output"
        self.vault = self.data / "delivered-files"
        for folder in (self.outboxes, self.vault):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            folder.chmod(0o700)

    @staticmethod
    def _adapt_store(store: Any) -> tuple[ArtifactStore | None, TaskStore | None]:
        if isinstance(store, ArtifactStore):
            return store, TaskStore(store.db)
        if isinstance(store, UnifiedStorage):
            return store.artifacts, store.tasks
        storage = getattr(store, "storage", None)
        if isinstance(storage, UnifiedStorage):
            return storage.artifacts, storage.tasks
        if isinstance(store, StorageDB):
            return ArtifactStore(store), TaskStore(store)
        return None, None

    @property
    def chunk_size(self) -> int:
        return self._chunk_size if self._chunk_size is not None else CHUNK_SIZE

    def _set_task_directory(self, task_id: int, folder: str) -> None:
        if self._task_store is not None:
            self._task_store.set_task_directory(task_id, folder)
        else:
            self.store.set_task_directory(task_id, folder)

    def _add_artifact(
        self,
        task_id: int | None,
        chat_id: int,
        name: str,
        source_path: str,
        stored_path: str,
        size: int,
        sha256: str,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int:
        if self._artifact_store is not None:
            return self._artifact_store.add_artifact(
                task_id,
                chat_id,
                name,
                source_path,
                stored_path,
                size,
                sha256,
                workspace_key=workspace_key,
                topic_id=topic_id,
            )
        return int(self.store.add_artifact(task_id, chat_id, name, source_path, stored_path, size, sha256))

    def _get_artifact(self, artifact_id: int, chat_id: int) -> dict[str, Any] | None:
        if self._artifact_store is not None:
            return self._artifact_store.get_artifact(artifact_id, chat_id)
        result = self.store.artifact(artifact_id, chat_id)
        return dict(result) if isinstance(result, Mapping) else None

    def _list_parts(self, artifact_id: int) -> list[dict[str, Any]]:
        if self._artifact_store is not None:
            return self._artifact_store.list_parts(artifact_id)
        return list(self.store.artifact_parts(artifact_id))

    def _save_parts(self, artifact_id: int, parts: Sequence[tuple[int, str, str, int]]) -> None:
        if self._artifact_store is not None:
            self._artifact_store.save_parts(artifact_id, parts)
        else:
            self.store.save_artifact_parts(artifact_id, parts)

    def begin(self, task_id: int) -> Path:
        folder = self.outboxes / f"{task_id}-{uuid.uuid4().hex}"
        folder.mkdir(mode=0o700)
        self._set_task_directory(task_id, str(folder))
        return folder

    @staticmethod
    def private_name(name: str) -> bool:
        lower = name.lower()
        return name.startswith(".") or lower in PRIVATE_NAMES or lower.endswith(PRIVATE_SUFFIXES)

    @staticmethod
    def _denied_dirs() -> list[Path]:
        denied: list[Path] = list(_STATIC_DENIED_DIRS)
        with contextlib.suppress(RuntimeError, OSError):
            home = Path.home()
            for sub in (".ssh", ".codex", ".claude"):
                candidate = home / sub
                denied.append(candidate)
                if candidate.exists():
                    with contextlib.suppress(OSError):
                        denied.append(candidate.resolve())
        return denied

    def _is_denied_path(self, candidate: Path, denied: Sequence[Path]) -> bool:
        return any(candidate.is_relative_to(base) for base in denied)

    def checked_path(self, path: Path, *, outbox: Path | None = None) -> Path:
        path = Path(path)
        raw_str = str(path)
        if (
            not raw_str
            or not path.is_absolute()
            or not path.name
            or any(ord(c) < 32 or ord(c) == 127 for c in raw_str)
            or ".." in path.parts
        ):
            raise ArtifactError(t("runtime.file_absolute"))
        if any(_is_link(p) for p in (path, *path.parents)):
            raise ArtifactError(t("runtime.symlink"))
        if self.private_name(path.name):
            raise ArtifactError(t("runtime.private_file"))
        denied = self._denied_dirs()
        if self._is_denied_path(path, denied):
            raise ArtifactError(t("runtime.private_folder"))

        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise ArtifactError(t("runtime.file_missing")) from exc

        if _is_link(resolved):
            raise ArtifactError(t("runtime.symlink"))
        if outbox is not None and not resolved.is_relative_to(outbox.resolve()):
            raise ArtifactError(t("runtime.outbox"))
        if self.private_name(resolved.name):
            raise ArtifactError(t("runtime.private_file"))
        if self._is_denied_path(resolved, denied):
            raise ArtifactError(t("runtime.private_folder"))
        if (
            resolved.is_relative_to(self.data.resolve())
            and outbox is None
            and not any(resolved.is_relative_to(folder.resolve()) for folder in (self.outboxes, self.vault))
        ):
            raise ArtifactError(t("runtime.internal_file"))
        if (
            path.suffix.lower().lstrip(".") not in EXTENSIONS
            or resolved.suffix.lower().lstrip(".") not in EXTENSIONS
        ):
            raise ArtifactError(t("runtime.file_type"))
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArtifactError(t("runtime.regular_file"))
        if info.st_size > MAX_FILE:
            raise ArtifactError(t("runtime.file_large"))
        return resolved

    def _check_bytes(self, data: bytes) -> None:
        if SECRET_RE.search(data):
            raise ArtifactError(t("runtime.file_secrets"))
        for value in self.secrets():
            if isinstance(value, str) and len(value) >= 6 and value.encode("utf-8") in data:
                raise ArtifactError(t("runtime.file_secrets"))

    @staticmethod
    def _zip_entry_parts(filename: str) -> tuple[str, ...]:
        normalized = filename.replace("\\", "/")
        return tuple(p for p in normalized.split("/") if p not in ("", "."))

    def _check_zip(self, path: Path) -> None:
        if not zipfile.is_zipfile(path):
            return
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES or sum(i.file_size for i in entries) > MAX_FILE:
                raise ArtifactError(t("runtime.zip_size"))
            total_extracted = 0
            for item in entries:
                raw_name = item.filename
                parts = self._zip_entry_parts(raw_name)
                is_abs = (
                    raw_name.startswith(("/", "\\"))
                    or PurePosixPath(raw_name).is_absolute()
                    or PureWindowsPath(raw_name).is_absolute()
                    or (bool(parts) and ":" in parts[0])
                )
                if (
                    is_abs
                    or ".." in parts
                    or any(self.private_name(n) and n != ".rels" for n in parts)
                ):
                    raise ArtifactError(t("runtime.zip_paths"))
                if stat.S_ISLNK(item.external_attr >> 16) or bool(item.flag_bits & 0x1):
                    raise ArtifactError(t("runtime.zip_links"))
                if item.is_dir():
                    continue
                with archive.open(item) as source:
                    tail = b""
                    while chunk := source.read(READ_BLOCK_SIZE):
                        total_extracted += len(chunk)
                        if total_extracted > MAX_FILE:
                            raise ArtifactError(t("runtime.zip_expanded"))
                        window = tail + chunk
                        self._check_bytes(window)
                        tail = window[-SLIDING_WINDOW_BYTES:]

    def register(
        self,
        path: Path,
        chat_id: int,
        task_id: int | None = None,
        outbox: Path | None = None,
        *,
        workspace_key: str | None = None,
        topic_id: int | None = None,
    ) -> int:
        source = self.checked_path(path, outbox=outbox)
        folder = self.vault / uuid.uuid4().hex
        folder.mkdir(mode=0o700)
        target = folder / source.name
        try:
            fd = _safe_open_readonly(source)
            try:
                incoming = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with incoming, target.open("xb") as outgoing:
                before = os.fstat(incoming.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ArtifactError(t("runtime.file_changed"))
                digest, total, tail = hashlib.sha256(), 0, b""
                while chunk := incoming.read(READ_BLOCK_SIZE):
                    total += len(chunk)
                    if total > MAX_FILE:
                        raise ArtifactError(t("runtime.file_limit"))
                    window = tail + chunk
                    self._check_bytes(window)
                    tail = window[-SLIDING_WINDOW_BYTES:]
                    digest.update(chunk)
                    outgoing.write(chunk)
                after = os.fstat(incoming.fileno())
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                ):
                    raise ArtifactError(t("runtime.file_busy"))
                outgoing.flush()
                os.fsync(outgoing.fileno())
            target.chmod(0o600)
            self._check_zip(target)
            record = self._add_artifact(
                task_id,
                chat_id,
                source.name,
                str(source),
                str(target),
                total,
                digest.hexdigest(),
                workspace_key=workspace_key,
                topic_id=topic_id,
            )
            existing = self._get_artifact(record, chat_id)
            if existing is not None and existing["stored_path"] != str(target):
                shutil.rmtree(folder)
            return record
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def collect(self, folder: Path, chat_id: int, task_id: int) -> tuple[list[int], list[str]]:
        records: list[int] = []
        errors: list[str] = []
        candidates: list[Path] = []
        # Traverse only the newly allocated task directory, never the VPS tree.
        for root, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = [
                n for n in dirs if not n.startswith(".") and not _is_link(Path(root) / n)
            ]
            if len(Path(root).relative_to(folder).parts) >= 4:
                dirs.clear()
            candidates.extend(Path(root) / n for n in files)
            if len(candidates) > MAX_FILES:
                errors.append(t("runtime.max_outputs", limit=MAX_FILES))
                candidates = candidates[:MAX_FILES]
                break
        for path in sorted(candidates):
            try:
                records.append(self.register(path, chat_id, task_id, folder))
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                errors.append(f"{path.name[:100]}：{exc}")
        return records, errors

    def parts(self, artifact: Mapping[str, Any]) -> list[dict[str, Any]]:
        source = Path(artifact["stored_path"])
        if _is_link(source) or not source.resolve().is_relative_to(self.vault.resolve()):
            raise ArtifactError(t("runtime.vault_path"))
        with source.open("rb") as incoming:
            digest = self._digest(incoming)
        if source.stat().st_size != artifact["size"] or digest != artifact["sha256"]:
            raise ArtifactError(t("runtime.vault_checksum"))

        existing = self._list_parts(int(artifact["id"]))
        if existing:
            return existing

        limit = self.chunk_size
        pending: list[tuple[int, str, str, int]] = []
        if int(artifact["size"]) <= limit:
            pending.append((0, str(source), digest, int(artifact["size"])))
        else:
            pieces: list[dict[str, Any]] = []
            number = 1
            with source.open("rb") as incoming:
                while True:
                    part_path = source.with_name(f"{source.name}.part{number:03d}")
                    part_digest = hashlib.sha256()
                    part_size = 0
                    first_block = incoming.read(min(READ_BLOCK_SIZE, limit))
                    if not first_block:
                        break
                    if _is_link(part_path):
                        raise ArtifactError(t("runtime.part_path"))
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
                    fd = os.open(part_path, flags, 0o600)
                    try:
                        out = os.fdopen(fd, "wb")
                    except BaseException:
                        os.close(fd)
                        raise
                    with out:
                        out.write(first_block)
                        part_digest.update(first_block)
                        part_size += len(first_block)
                        remaining = limit - part_size
                        while remaining > 0:
                            block = incoming.read(min(READ_BLOCK_SIZE, remaining))
                            if not block:
                                break
                            out.write(block)
                            part_digest.update(block)
                            part_size += len(block)
                            remaining -= len(block)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(part_path, 0o600)
                    sha = part_digest.hexdigest()
                    pieces.append({"file": part_path.name, "sha256": sha, "size": part_size})
                    pending.append((number, str(part_path), sha, part_size))
                    number += 1

            manifest = source.with_name(source.name + ".merge.json")
            manifest_bytes = json.dumps(
                {
                    "file": source.name,
                    "sha256": digest,
                    "size": int(artifact["size"]),
                    "parts": pieces,
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            _atomic_write_artifact_file(manifest, manifest_bytes)

            merge = source.with_name(source.name + ".merge.py")
            merge_bytes = _MERGE_SCRIPT_TEMPLATE.encode("utf-8")
            _atomic_write_artifact_file(merge, merge_bytes)

            for aux_path, raw in ((manifest, manifest_bytes), (merge, merge_bytes)):
                pending.append((number, str(aux_path), hashlib.sha256(raw).hexdigest(), len(raw)))
                number += 1

        self._save_parts(int(artifact["id"]), pending)
        return self._list_parts(int(artifact["id"]))

    @staticmethod
    def _digest(source: BinaryIO) -> str:
        digest = hashlib.sha256()
        while chunk := source.read(READ_BLOCK_SIZE):
            digest.update(chunk)
        return digest.hexdigest()
