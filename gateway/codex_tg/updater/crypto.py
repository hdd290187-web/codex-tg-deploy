"""Cryptographic verification, safe archive extraction, and manifest parsing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .models import (
    ARCH_TO_CLAUDE_PLATFORM,
    CLAUDE_PLATFORM_TO_ARCH,
    SEMVER_RE,
    SHA256_RE,
    ClaudeAssetSpec,
    ClaudeComponentManifest,
    CodexComponentManifest,
    ComponentsManifest,
    GatewayManifest,
    WheelSpec,
)

_ED25519_SIG_LEN = 64
_SAFE_REL_ASSET_RE = re.compile(r"^[A-Za-z0-9./_-]+$")
_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def allow_insecure_test_urls(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when explicit isolated test env opts into loopback HTTP."""
    source = env if env is not None else os.environ
    return source.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "").strip() == "1"


def validate_download_url(url: str, *, allow_insecure: bool | None = None) -> str:
    """Validate artifact download URLs (HTTPS required; never credentials or control chars)."""
    if not isinstance(url, str):
        raise ValueError("download URL must be a string")
    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in "\r\n\x00"):
        raise ValueError("invalid download URL")
    parsed = urlsplit(cleaned)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("download URL missing host")
    if parsed.username or parsed.password:
        raise ValueError("download URL must not contain credentials")
    if parsed.scheme == "https":
        return cleaned
    allow_loopback = allow_insecure if allow_insecure is not None else allow_insecure_test_urls()
    if parsed.scheme == "http" and allow_loopback and parsed.hostname in _LOCALHOST_HOSTS:
        return cleaned
    raise ValueError(f"download URL must use HTTPS: {cleaned}")


def load_ed25519_public_key(public_key_path: Path) -> Ed25519PublicKey:
    """Load and validate a PEM-encoded Ed25519 public key."""
    try:
        raw = public_key_path.read_bytes()
        key = serialization.load_pem_public_key(raw)
    except Exception as exc:
        raise RuntimeError(f"failed to load Ed25519 public key {public_key_path}: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise RuntimeError(f"public key {public_key_path} is not Ed25519")
    return key


def verify_ed25519_bytes(public_key_path: Path, payload: bytes, signature: bytes) -> None:
    """Verify a raw Ed25519 signature; raises RuntimeError on any failure."""
    if len(signature) != _ED25519_SIG_LEN:
        raise RuntimeError("release manifest signature verification failed: invalid signature length")
    public_key = load_ed25519_public_key(public_key_path)
    try:
        public_key.verify(signature, payload)
    except InvalidSignature as exc:
        raise RuntimeError("release manifest signature verification failed") from exc
    except Exception as exc:
        raise RuntimeError(f"release manifest signature verification failed: {exc}") from exc


def verify_ed25519_file(public_key_path: Path, payload_path: Path, signature_path: Path) -> None:
    """Verify an Ed25519 detached signature file against a payload file."""
    if not payload_path.is_file():
        raise RuntimeError(f"signed payload not found: {payload_path}")
    if not signature_path.is_file():
        raise RuntimeError(f"signature file not found: {signature_path}")
    sig_size = signature_path.stat().st_size
    if sig_size != _ED25519_SIG_LEN:
        raise RuntimeError("release manifest signature verification failed: invalid signature size")
    verify_ed25519_bytes(public_key_path, payload_path.read_bytes(), signature_path.read_bytes())


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> tuple[str, int]:
    """Stream-compute ``(hex_sha256, byte_size)`` for ``path``."""
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def verify_sha256_and_size(
    path: Path,
    expected_sha256: str,
    expected_size: int | None = None,
) -> tuple[str, int]:
    """Verify exact SHA-256 digest and optional byte size of a file on disk."""
    expected_lower = expected_sha256.strip().lower()
    if not SHA256_RE.fullmatch(expected_lower):
        raise RuntimeError("invalid expected SHA-256 digest")
    actual_sha, actual_size = sha256_file(path)
    if expected_size is not None and expected_size > 0 and actual_size != expected_size:
        raise RuntimeError(
            f"{path.name} size mismatch: expected {expected_size} bytes, got {actual_size} bytes"
        )
    if actual_sha != expected_lower:
        raise RuntimeError(f"{path.name} SHA-256 mismatch")
    return actual_sha, actual_size


def safe_extract(archive: Path, destination: Path) -> None:
    """Extract a ``.tar.gz`` archive while strictly rejecting traversal and special entries."""
    destination.mkdir(parents=True, exist_ok=True)
    destination_resolved = destination.resolve()
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        for member in members:
            raw_name = member.name
            if not raw_name or raw_name.startswith("/") or raw_name.startswith("\\"):
                raise RuntimeError("unsafe archive path")
            pure_parts = Path(raw_name).parts
            if ".." in pure_parts:
                raise RuntimeError("unsafe archive path")
            target = (destination / raw_name).resolve()
            if target != destination_resolved and destination_resolved not in target.parents:
                raise RuntimeError("unsafe archive path")
            if not (member.isfile() or member.isdir()):
                raise RuntimeError("release archive contains unsupported special entry")
        if sys.version_info >= (3, 12):
            bundle.extractall(destination, members=members, filter="tar")
        else:  # pragma: no cover - Python 3.10/3.11
            bundle.extractall(destination, members=members)


def _decode_json_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"invalid {label} JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{label} root must be a JSON object")
    return parsed


def parse_gateway_manifest(raw: bytes) -> GatewayManifest:
    """Parse and validate a signed Gateway ``latest.json`` manifest."""
    data = _decode_json_object(raw, "release manifest")
    version = str(data.get("version", "")).strip()
    archive = str(data.get("archive", "")).strip()
    sha256 = str(data.get("sha256", "")).strip().lower()
    if (
        not SEMVER_RE.fullmatch(version)
        or not archive
        or "/" in archive
        or "\\" in archive
        or Path(archive).name != archive
        or not archive.endswith(".tar.gz")
        or not SHA256_RE.fullmatch(sha256)
    ):
        raise RuntimeError("invalid release manifest")

    raw_size = data.get("size")
    size: int | None = None
    if raw_size is not None:
        if not _is_strict_int(raw_size) or int(raw_size) <= 0:
            raise RuntimeError("invalid release manifest size")
        size = int(raw_size)

    raw_sdk = data.get("sdk")
    sdk = str(raw_sdk).strip() if isinstance(raw_sdk, str) and raw_sdk.strip() else None

    raw_published = data.get("published_at")
    published_at = (
        str(raw_published).strip() if isinstance(raw_published, str) and raw_published.strip() else None
    )
    return GatewayManifest(
        version=version,
        archive=archive,
        sha256=sha256,
        size=size,
        sdk=sdk,
        published_at=published_at,
        notes=str(data["notes"])[:800] if isinstance(data.get("notes"), str) else "",
    )


def _parse_wheel_spec(
    node: object,
    *,
    label: str,
    default_arch: str,
    allow_insecure: bool | None,
) -> WheelSpec:
    if not isinstance(node, dict):
        raise RuntimeError(f"components manifest {label} must be an object")
    filename = str(node.get("filename", "")).strip()
    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or Path(filename).name != filename
        or not filename.endswith(".whl")
    ):
        raise RuntimeError(f"components manifest {label} has invalid wheel filename")
    try:
        url = validate_download_url(str(node.get("url", "")), allow_insecure=allow_insecure)
    except ValueError as exc:
        raise RuntimeError(f"components manifest {label} URL invalid: {exc}") from exc
    sha256 = str(node.get("sha256", "")).strip().lower()
    if not SHA256_RE.fullmatch(sha256):
        raise RuntimeError(f"components manifest {label} has invalid sha256")
    raw_size = node.get("size", 0)
    if not _is_strict_int(raw_size) or int(raw_size) < 0:
        raise RuntimeError(f"components manifest {label} has invalid size")
    arch = str(node.get("arch", default_arch)).strip() or default_arch
    return WheelSpec(
        filename=filename,
        url=url,
        sha256=sha256,
        size=int(raw_size),
        arch=arch,
    )


def _validate_rel_asset_file(file_path: str, label: str) -> str:
    cleaned = file_path.strip()
    if (
        not cleaned
        or Path(cleaned).is_absolute()
        or ".." in Path(cleaned).parts
        or not _SAFE_REL_ASSET_RE.fullmatch(cleaned)
    ):
        raise RuntimeError(f"components manifest {label} has unsafe asset path")
    return cleaned


def _parse_claude_manifest(
    claude_node: object,
    *,
    allow_insecure: bool | None,
) -> ClaudeComponentManifest:
    if not isinstance(claude_node, dict):
        raise RuntimeError("components manifest missing claude section")
    version = str(claude_node.get("version", "")).strip()
    if not SEMVER_RE.fullmatch(version):
        raise RuntimeError("components manifest has invalid claude.version")

    raw_base = str(claude_node.get("base_url", "")).strip().rstrip("/")
    base_url = ""
    if raw_base:
        try:
            base_url = validate_download_url(raw_base, allow_insecure=allow_insecure)
        except ValueError as exc:
            raise RuntimeError(f"components manifest claude.base_url invalid: {exc}") from exc

    platforms_raw = claude_node.get("platforms")
    assets_raw = claude_node.get("assets")
    platforms: dict[str, ClaudeAssetSpec] = {}
    assets: dict[str, ClaudeAssetSpec] = {}

    if isinstance(platforms_raw, dict):
        for plat_name, raw_item in platforms_raw.items():
            if not isinstance(raw_item, dict):
                raise RuntimeError(f"components manifest claude.platforms.{plat_name} must be an object")
            plat_str = str(plat_name).strip()
            arch = str(raw_item.get("arch") or CLAUDE_PLATFORM_TO_ARCH.get(plat_str, "")).strip()
            if not arch:
                raise RuntimeError(f"components manifest claude.platforms.{plat_str} missing arch")
            rel_file = _validate_rel_asset_file(
                str(raw_item.get("file", f"{plat_str}/claude")),
                f"claude.platforms.{plat_str}",
            )
            raw_url = str(raw_item.get("url", "")).strip() or (f"{base_url}/{rel_file}" if base_url else "")
            try:
                url = validate_download_url(raw_url, allow_insecure=allow_insecure)
            except ValueError as exc:
                raise RuntimeError(
                    f"components manifest claude.platforms.{plat_str} URL invalid: {exc}"
                ) from exc
            sha256 = str(raw_item.get("sha256", "")).strip().lower()
            if not SHA256_RE.fullmatch(sha256):
                raise RuntimeError(f"components manifest claude.platforms.{plat_str} has invalid sha256")
            raw_size = raw_item.get("size", 0)
            if not _is_strict_int(raw_size) or int(raw_size) <= 0:
                raise RuntimeError(f"components manifest claude.platforms.{plat_str} has invalid size")
            spec = ClaudeAssetSpec(
                platform=plat_str,
                arch=arch,
                file=rel_file,
                url=url,
                sha256=sha256,
                size=int(raw_size),
            )
            platforms[plat_str] = spec
            assets[arch] = spec

    if isinstance(assets_raw, dict):
        for arch_name, raw_item in assets_raw.items():
            if not isinstance(raw_item, dict):
                raise RuntimeError(f"components manifest claude.assets.{arch_name} must be an object")
            arch_str = str(arch_name).strip()
            plat_str = str(raw_item.get("platform") or ARCH_TO_CLAUDE_PLATFORM.get(arch_str, "")).strip()
            rel_file = _validate_rel_asset_file(
                str(raw_item.get("file", f"{plat_str}/claude" if plat_str else "")),
                f"claude.assets.{arch_str}",
            )
            raw_url = str(raw_item.get("url", "")).strip() or (f"{base_url}/{rel_file}" if base_url else "")
            try:
                url = validate_download_url(raw_url, allow_insecure=allow_insecure)
            except ValueError as exc:
                raise RuntimeError(f"components manifest claude.assets.{arch_str} URL invalid: {exc}") from exc
            sha256 = str(raw_item.get("sha256", "")).strip().lower()
            if not SHA256_RE.fullmatch(sha256):
                raise RuntimeError(f"components manifest claude.assets.{arch_str} has invalid sha256")
            raw_size = raw_item.get("size", 0)
            if not _is_strict_int(raw_size) or int(raw_size) <= 0:
                raise RuntimeError(f"components manifest claude.assets.{arch_str} has invalid size")
            spec = ClaudeAssetSpec(
                platform=plat_str or arch_str,
                arch=arch_str,
                file=rel_file,
                url=url,
                sha256=sha256,
                size=int(raw_size),
            )
            if arch_str in assets and assets[arch_str].sha256 != spec.sha256:
                raise RuntimeError(f"components manifest claude.assets.{arch_str} conflicts with platforms")
            assets.setdefault(arch_str, spec)
            if plat_str:
                platforms.setdefault(plat_str, spec)

    if not platforms or not assets:
        raise RuntimeError("components manifest claude section missing platform/asset entries")
    return ClaudeComponentManifest(
        version=version,
        base_url=base_url,
        platforms=platforms,
        assets=assets,
    )


def parse_components_manifest(
    raw: bytes,
    *,
    allow_insecure: bool | None = None,
) -> ComponentsManifest:
    """Parse and validate a signed ``components.json`` (format 1) manifest."""
    data = _decode_json_object(raw, "components manifest")
    fmt = data.get("format")
    if not _is_strict_int(fmt) or int(fmt) != 1:
        raise RuntimeError("components manifest unsupported format (expected format=1)")

    release_id = str(data.get("release_id", "")).strip()
    published_at = str(data.get("published_at", "")).strip()

    codex_node = data.get("codex")
    if not isinstance(codex_node, dict):
        raise RuntimeError("components manifest missing codex section")
    codex_version = str(codex_node.get("version", "")).strip()
    cli_version = str(codex_node.get("cli_version", "")).strip()
    if not SEMVER_RE.fullmatch(codex_version) or not SEMVER_RE.fullmatch(cli_version):
        raise RuntimeError("components manifest has invalid codex version")
    if codex_version != cli_version:
        raise RuntimeError(
            f"components manifest codex.version ({codex_version}) != codex.cli_version ({cli_version})"
        )

    sdk_spec = _parse_wheel_spec(
        codex_node.get("sdk"),
        label="codex.sdk",
        default_arch="any",
        allow_insecure=allow_insecure,
    )
    cli_bin_node = codex_node.get("cli_bin")
    if not isinstance(cli_bin_node, dict):
        raise RuntimeError("components manifest missing codex.cli_bin")
    wheels_node = cli_bin_node.get("wheels")
    if not isinstance(wheels_node, dict) or not wheels_node:
        raise RuntimeError("components manifest missing codex.cli_bin.wheels")

    cli_wheels: dict[str, WheelSpec] = {}
    for arch_name, wheel_entry in wheels_node.items():
        arch_str = str(arch_name).strip()
        cli_wheels[arch_str] = _parse_wheel_spec(
            wheel_entry,
            label=f"codex.cli_bin.wheels.{arch_str}",
            default_arch=arch_str,
            allow_insecure=allow_insecure,
        )
    if "x86_64" not in cli_wheels and "aarch64" not in cli_wheels:
        raise RuntimeError("components manifest codex.cli_bin.wheels must contain x86_64 or aarch64")

    codex_manifest = CodexComponentManifest(
        version=codex_version,
        cli_version=cli_version,
        sdk=sdk_spec,
        cli_wheels=cli_wheels,
    )
    claude_manifest = _parse_claude_manifest(data.get("claude"), allow_insecure=allow_insecure)
    return ComponentsManifest(
        format_version=1,
        release_id=release_id,
        published_at=published_at,
        codex=codex_manifest,
        claude=claude_manifest,
    )
