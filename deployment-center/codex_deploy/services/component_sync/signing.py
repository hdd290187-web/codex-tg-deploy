"""Ed25519 manifest signing, verification, atomic publishing, archiving, and rollback helpers."""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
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


def _read_and_verify_manifest(release_dir: Path, public_key_path: Path) -> dict[str, Any]:
    manifest_path = release_dir / "components.json"
    sig_path = release_dir / "components.json.sig"
    if not manifest_path.is_file():
        return {"present": False, "signature_valid": False, "manifest": None, "sha256": None}

    raw_bytes = manifest_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    verify_fn = resolve_package_attr("verify_ed25519_signature", verify_ed25519_signature)
    sig_valid = False
    if sig_path.is_file() and public_key_path.is_file():
        sig_valid = verify_fn(public_key_path, raw_bytes, sig_path.read_bytes())

    manifest: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict) and sig_valid:
            manifest = parsed
        else:
            sig_valid = False
    except (UnicodeDecodeError, ValueError):
        manifest = None
        sig_valid = False

    return {
        "present": True,
        "signature_valid": sig_valid,
        "manifest": manifest,
        "sha256": sha256,
    }


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name != "nt":
            fcntl = importlib.import_module("fcntl")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            msvcrt = importlib.import_module("msvcrt")
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _ensure_public_dir(path: Path) -> None:
    """Create ``path`` and force 0755 on POSIX so Nginx can serve static files under UMask=0007."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o755)


def sign_and_publish_manifest(
    *,
    release_id: str,
    candidate: ComponentCandidate,
    release_dir: Path,
    history_dir: Path,
    private_key_path: Path,
    public_key_path: Path,
) -> tuple[bytes, str, bytes, str]:
    """Serialize, Ed25519-sign, self-verify, archive, and atomically publish ``components.json``."""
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

    ensure_dir_fn(release_dir)
    ensure_dir_fn(history_dir)

    archive_rel = f"history/components-{release_id}.json"
    archive_json = release_dir / archive_rel
    archive_sig = archive_json.with_name(archive_json.name + ".sig")
    write_fn(archive_json, manifest_bytes, mode=0o644)
    write_fn(archive_sig, signature, mode=0o644)

    write_fn(release_dir / "components.json", manifest_bytes, mode=0o644)
    write_fn(release_dir / "components.json.sig", signature, mode=0o644)

    return manifest_bytes, manifest_sha256, signature, archive_rel


def verify_and_restore_archive(
    *,
    release_id: str,
    archive_path: str,
    expected_sha256: str,
    release_dir: Path,
    public_key_path: Path,
) -> tuple[bytes, bytes]:
    """Validate an archived component snapshot (path, SHA-256, Ed25519, release_id) and restore it."""
    rel_root = release_dir.resolve()
    archive_json = (release_dir / archive_path).resolve()
    if rel_root not in archive_json.parents:
        raise RuntimeError("归档快照路径越界，已拒绝回退")
    archive_sig = archive_json.with_name(archive_json.name + ".sig")
    if not archive_json.is_file() or not archive_sig.is_file():
        raise RuntimeError(f"历史归档快照文件缺失：{archive_path}")

    manifest_bytes = archive_json.read_bytes()
    sig_bytes = archive_sig.read_bytes()
    actual_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if actual_sha != expected_sha256:
        raise RuntimeError("历史归档快照 SHA-256 与数据库记录不匹配，已中止回退")

    verify_fn = resolve_package_attr("verify_ed25519_signature", verify_ed25519_signature)
    if not verify_fn(public_key_path, manifest_bytes, sig_bytes):
        raise RuntimeError("历史归档快照 Ed25519 签名校验失败，已中止回退")

    parsed = json.loads(manifest_bytes.decode("utf-8"))
    if not isinstance(parsed, dict) or str(parsed.get("release_id")) != release_id:
        raise RuntimeError("历史归档快照内容与目标 release_id 不一致")

    ensure_dir_fn = resolve_package_attr("_ensure_public_dir", _ensure_public_dir)
    write_fn = resolve_package_attr("atomic_write_bytes", atomic_write_bytes)
    ensure_dir_fn(release_dir)
    write_fn(release_dir / "components.json", manifest_bytes, mode=0o644)
    write_fn(release_dir / "components.json.sig", sig_bytes, mode=0o644)
    return manifest_bytes, sig_bytes
