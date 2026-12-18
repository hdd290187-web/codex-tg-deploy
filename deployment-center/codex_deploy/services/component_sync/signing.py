"""Ed25519 manifest signing, verification, atomic publishing, archiving, and rollback helpers."""
from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import importlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...security import (
    atomic_write_bytes,
    load_ed25519_private_key,
    verify_ed25519_signature,
)
from .models import ComponentCandidate, resolve_package_attr

_COMPONENT_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
PENDING_SWITCH = ".component-sync.pending"
LIVE_FILES = ("components.json", "components.json.sig")


def history_directory(release_dir: Path) -> Path:
    history = release_dir / "history"
    if history.exists() or history.is_symlink():
        info = history.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError("归档快照路径越界，已拒绝回退")
    return history


def archive_paths(release_dir: Path, release_id: str) -> tuple[Path, Path]:
    if not _COMPONENT_ID.fullmatch(release_id):
        raise RuntimeError("归档快照路径越界，已拒绝回退")
    manifest = history_directory(release_dir) / f"components-{release_id}.json"
    return manifest, manifest.with_suffix(".json.sig")


def _read_file(path: Path, limit: int = 2 * 1024 * 1024) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or info.st_size > limit
    ):
        raise OSError("组件清单或签名文件无效")
    with path.open("rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise OSError("组件清单或签名已变更")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise OSError("组件文件过大")
    return data


def _verify_pair(raw: bytes, signature: bytes, public_key_path: Path) -> dict[str, Any]:
    verify_fn = resolve_package_attr("verify_ed25519_signature", verify_ed25519_signature)
    if not verify_fn(public_key_path, raw, signature):
        raise RuntimeError("组件快照 Ed25519 签名校验失败")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise RuntimeError("组件快照格式无效") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError("组件快照格式无效")
    return {
        "present": True,
        "signature_valid": True,
        "manifest": manifest,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }


def _read_and_verify_manifest(release_dir: Path, public_key_path: Path) -> dict[str, Any]:
    manifest_path = release_dir / "components.json"
    invalid: dict[str, Any] = {"present": True, "signature_valid": False, "manifest": None, "sha256": None}
    try:
        raw = _read_file(manifest_path)
        invalid["sha256"] = hashlib.sha256(raw).hexdigest()
        signature = _read_file(release_dir / "components.json.sig", 64)
        return _verify_pair(raw, signature, public_key_path)
    except (OSError, RuntimeError):
        invalid["present"] = manifest_path.exists()
        return invalid


def matches_record(verified: dict[str, Any], record: dict[str, Any] | None) -> bool:
    """Only use version labels from a row that describes this exact signed snapshot."""
    manifest = verified.get("manifest")
    if not record or not verified.get("signature_valid") or not isinstance(manifest, dict):
        return False
    codex, claude = manifest.get("codex"), manifest.get("claude")
    return (
        isinstance(codex, dict)
        and isinstance(claude, dict)
        and manifest.get("release_id") == record["id"]
        and codex.get("version") == record["codex_version"]
        and codex.get("cli_version") == record["codex_cli_version"]
        and claude.get("version") == record["claude_version"]
        and verified["sha256"] == record["manifest_sha256"]
        and verified.get("signature_b64") == record["signature_b64"]
        and hashlib.sha256(str(record["manifest_json"]).encode("utf-8")).hexdigest() == verified["sha256"]
    )


def read_verified_archive(
    release_dir: Path, public_key_path: Path, record: dict[str, Any]
) -> tuple[bytes, bytes]:
    """Shared read-only eligibility check for the web facade, signer and recovery."""
    release_id = str(record["id"])
    manifest, signature = archive_paths(release_dir, release_id)
    if record["archive_path"] != f"history/{manifest.name}":
        raise RuntimeError("归档快照路径与目标 release_id 不一致")
    raw, sig, verified = _read_archive(manifest, signature, public_key_path, str(record["manifest_sha256"]))
    if not matches_record(verified, record):
        raise RuntimeError("归档快照与数据库记录不一致，已中止回退")
    return raw, sig


def _read_archive(
    manifest: Path, signature: Path, public_key_path: Path, expected_sha256: str
) -> tuple[bytes, bytes, dict[str, Any]]:
    try:
        raw = _read_file(manifest)
        sig = _read_file(signature, 64)
    except OSError as exc:
        raise RuntimeError("历史归档快照文件缺失或不可用") from exc
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise RuntimeError("历史归档快照 SHA-256 与数据库记录不匹配，已中止回退")
    return raw, sig, _verify_pair(raw, sig, public_key_path)


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def saved_pair(release_dir: Path) -> tuple[Path, Path]:
    return release_dir / ".components.previous.json", release_dir / ".components.previous.json.sig"


def save_live_pair(release_dir: Path, public_key_path: Path, active: dict[str, Any]) -> None:
    """Reserve rollback bytes before switching, even if retention lost this archive."""
    raw = _read_file(release_dir / LIVE_FILES[0])
    signature = _read_file(release_dir / LIVE_FILES[1], 64)
    if not matches_record(_verify_pair(raw, signature, public_key_path), active):
        raise RuntimeError("切换前组件清单与数据库不一致")
    for path, data in zip(saved_pair(release_dir), (raw, signature), strict=True):
        atomic_write_bytes(path, data, mode=0o644)
    sync_directory(release_dir)


def restore_saved_pair(release_dir: Path, public_key_path: Path, active: dict[str, Any]) -> None:
    """A rename needs no new file data. Resume even if one rename already completed."""
    saved = saved_pair(release_dir)
    live = (release_dir / LIVE_FILES[0], release_dir / LIVE_FILES[1])
    raw, signature = (backup if backup.exists() else path for backup, path in zip(saved, live, strict=True))
    verified = _verify_pair(_read_file(raw), _read_file(signature, 64), public_key_path)
    if not matches_record(verified, active):
        raise RuntimeError("组件切换前的备份与数据库不一致")
    for backup, path in zip(saved, live, strict=True):
        if backup.exists():
            os.replace(backup, path)
    sync_directory(release_dir)


def write_live_pair(release_dir: Path, raw: bytes, signature: bytes) -> None:
    """Each file is replaced atomically. Never rewrite an intact half during recovery."""
    write_fn = resolve_package_attr("atomic_write_bytes", atomic_write_bytes)
    for name, data in zip(LIVE_FILES, (raw, signature), strict=True):
        path = release_dir / name
        with contextlib.suppress(OSError):
            if _read_file(path) == data:
                continue
        write_fn(path, data, mode=0o644)
    sync_directory(release_dir)
    if (
        _read_file(release_dir / "components.json") != raw
        or _read_file(release_dir / "components.json.sig", 64) != signature
    ):
        raise RuntimeError("组件清单及签名写入后核对失败")


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Return False only on lock contention when a periodic run may safely be skipped."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name != "nt":
            fcntl = importlib.import_module("fcntl")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if blocking or exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            msvcrt = importlib.import_module("msvcrt")
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if blocking or exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                yield False
                return
            try:
                yield True
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _ensure_public_dir(path: Path) -> None:
    """Create ``path`` and force 0755 on POSIX so Nginx can serve static files under UMask=0007."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o755)


def sign_and_archive_manifest(
    *,
    release_id: str,
    candidate: ComponentCandidate,
    release_dir: Path,
    history_dir: Path,
    private_key_path: Path,
    public_key_path: Path,
) -> tuple[bytes, str, bytes, str]:
    """Sign and verify a new immutable archive without changing the live pair."""
    published_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    manifest_obj: dict[str, Any] = {
        "format": 1,
        "release_id": release_id,
        "published_at": published_at,
        "codex": candidate.codex.to_manifest_dict(),
        "claude": candidate.claude.to_manifest_dict(),
    }
    manifest_bytes = (
        json.dumps(manifest_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

    load_key_fn = resolve_package_attr("load_ed25519_private_key", load_ed25519_private_key)
    verify_fn = resolve_package_attr("verify_ed25519_signature", verify_ed25519_signature)
    ensure_dir_fn = resolve_package_attr("_ensure_public_dir", _ensure_public_dir)
    write_fn = resolve_package_attr("atomic_write_bytes", atomic_write_bytes)

    private_key = load_key_fn(private_key_path)
    signature = private_key.sign(manifest_bytes)
    if not verify_fn(public_key_path, manifest_bytes, signature):
        raise RuntimeError("Ed25519 self-verification failed: release private/public key mismatch")

    archive_json, archive_sig = archive_paths(release_dir, release_id)
    if archive_json.exists() or archive_sig.exists():
        raise RuntimeError("组件归档快照已存在")
    if history_dir != archive_json.parent:
        raise RuntimeError("组件快照归档目录不一致")
    ensure_dir_fn(release_dir)
    ensure_dir_fn(history_dir)
    archive_rel = f"history/{archive_json.name}"
    try:
        write_fn(archive_json, manifest_bytes, mode=0o644)
        write_fn(archive_sig, signature, mode=0o644)
        sync_directory(history_dir)
    except Exception:
        archive_json.unlink(missing_ok=True)
        archive_sig.unlink(missing_ok=True)
        raise
    return manifest_bytes, manifest_sha256, signature, archive_rel


def sign_and_publish_manifest(
    *,
    release_id: str,
    candidate: ComponentCandidate,
    release_dir: Path,
    history_dir: Path,
    private_key_path: Path,
    public_key_path: Path,
) -> tuple[bytes, str, bytes, str]:
    """Standalone file-only publisher. The managed signer coordinates SQLite separately."""
    result = sign_and_archive_manifest(
        release_id=release_id,
        candidate=candidate,
        release_dir=release_dir,
        history_dir=history_dir,
        private_key_path=private_key_path,
        public_key_path=public_key_path,
    )
    try:
        verify_and_restore_archive(
            release_id=release_id,
            archive_path=result[3],
            expected_sha256=result[1],
            release_dir=release_dir,
            public_key_path=public_key_path,
        )
    except Exception:
        for path in archive_paths(release_dir, release_id):
            path.unlink(missing_ok=True)
        raise
    return result


def verify_and_restore_archive(
    *,
    release_id: str,
    archive_path: str,
    expected_sha256: str,
    release_dir: Path,
    public_key_path: Path,
) -> tuple[bytes, bytes]:
    """Validate an archived component snapshot (path, SHA-256, Ed25519, release_id) and restore it."""
    if not re.fullmatch(r"history/[A-Za-z0-9_.-]+[.]json", archive_path):
        raise RuntimeError("归档快照路径越界，已拒绝回退")
    manifest, signature = archive_paths(release_dir, release_id)
    if archive_path != f"history/{manifest.name}":
        raise RuntimeError("历史归档快照文件缺失或路径与目标 release_id 不一致")
    raw, sig, verified = _read_archive(manifest, signature, public_key_path, expected_sha256)
    if verified["manifest"].get("release_id") != release_id:
        raise RuntimeError("历史归档快照内容与目标 release_id 不一致")
    # File-only callers have no SQLite transaction. Keep the original files
    # on the same filesystem so even ENOSPC on the second write is reversible.
    with tempfile.TemporaryDirectory(dir=release_dir, prefix=".components-") as tmp:
        for name in LIVE_FILES:
            path = release_dir / name
            if path.exists():
                atomic_write_bytes(Path(tmp) / name, _read_file(path), mode=0o644)
        try:
            write_live_pair(release_dir, raw, sig)
        except Exception:
            for name in LIVE_FILES:
                backup = Path(tmp) / name
                path = release_dir / name
                if backup.exists():
                    os.replace(backup, path)
                else:
                    path.unlink(missing_ok=True)
            sync_directory(release_dir)
            raise
    return raw, sig
