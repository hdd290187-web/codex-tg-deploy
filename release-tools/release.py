#!/usr/bin/env python3
"""Build, Ed25519-sign, self-verify, and publish lightweight Codex TG Gateway releases."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PROJECT: Final[Path] = Path(__file__).resolve().parents[1]
VERSION_FILE: Final[Path] = PROJECT / "VERSION"
RELEASE_DIR: Final[Path] = PROJECT / "releases"
KEYS_DIR: Final[Path] = PROJECT / "keys"
SEMVER: Final[re.Pattern[str]] = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
MAX_ARCHIVE_BYTES: Final[int] = 500 * 1024


def bump(version: str, part: str) -> str:
    match = SEMVER.fullmatch(version)
    if not match:
        raise ValueError(f"invalid current version: {version}")
    major, minor, patch = map(int, match.groups())
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def load_signing_keys(keys_dir: Path) -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    private_file = keys_dir / "release-private.pem"
    public_file = keys_dir / "release-public.pem"
    if not private_file.exists() or not public_file.exists():
        raise RuntimeError(f"release signing keys are missing in {keys_dir}; run bootstrap_keys.py first")
    private = serialization.load_pem_private_key(private_file.read_bytes(), password=None)
    public = serialization.load_pem_public_key(public_file.read_bytes())
    if not isinstance(private, Ed25519PrivateKey):
        raise RuntimeError("release private key is not Ed25519")
    if not isinstance(public, Ed25519PublicKey):
        raise RuntimeError("release public key is not Ed25519")
    return private, public


def ensure_public_dir(path: Path) -> None:
    """Create ``path`` and enforce 0755 on POSIX so Nginx can statically serve assets."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o755)


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            tmp_path = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def deterministic_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    info.mtime = 0
    if info.isfile() and info.name.startswith("bin/"):
        info.mode = 0o755
    elif info.isfile():
        info.mode = 0o644
    elif info.isdir():
        info.mode = 0o755
    return info


def build_archive(
    version: str,
    target: Path,
    *,
    project_root: Path | None = None,
    keys_dir: Path | None = None,
) -> None:
    root = (project_root or PROJECT).resolve()
    resolved_keys = (keys_dir or (root / "keys")).resolve()
    ignore_bytecode = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")

    with tempfile.TemporaryDirectory(prefix="codex-tg-release-") as name:
        staging = Path(name)
        shutil.copytree(root / "gateway/codex_tg", staging / "codex_tg", ignore=ignore_bytecode)
        init_file = staging / "codex_tg/__init__.py"
        init_text = re.sub(
            r'^__version__\s*=\s*"[^"]+"$',
            f'__version__ = "{version}"',
            init_file.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        init_file.write_text(init_text, encoding="utf-8")

        shutil.copytree(root / "gateway/bin", staging / "bin", ignore=ignore_bytecode)
        shutil.copytree(root / "gateway/systemd", staging / "systemd", ignore=ignore_bytecode)
        config_pub = resolved_keys / "config-template-public.pem"
        if config_pub.is_file():
            shutil.copy2(config_pub, staging / "config-template-public.pem")
        shutil.copy2(root / "gateway/requirements.lock", staging / "requirements.lock")
        (staging / "VERSION").write_text(version + "\n", encoding="ascii")
        if os.name != "nt":
            for executable in (staging / "bin").iterdir():
                if executable.is_file():
                    executable.chmod(0o755)

        buffer = io.BytesIO()
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as bundle,
        ):
            for path in sorted(staging.rglob("*")):
                bundle.add(
                    path,
                    arcname=path.relative_to(staging).as_posix(),
                    recursive=False,
                    filter=deterministic_filter,
                )
        archive_bytes = buffer.getvalue()
        if len(archive_bytes) > MAX_ARCHIVE_BYTES:
            raise RuntimeError(
                f"gateway release archive exceeds {MAX_ARCHIVE_BYTES} bytes limit ({len(archive_bytes)} bytes)"
            )
        ensure_public_dir(target.parent)
        atomic_write(target, archive_bytes)


def _resolve_venv_tool(project_root: Path, tool_name: str) -> Path:
    if os.name == "nt":
        return project_root / ".venv/Scripts" / f"{tool_name}.exe"
    return project_root / ".venv/bin" / tool_name


def run_quality_checks(project_root: Path | None = None) -> None:
    root = (project_root or PROJECT).resolve()
    python = _resolve_venv_tool(root, "python")
    if not python.is_file():
        python = Path(sys.executable)
    ruff = _resolve_venv_tool(root, "ruff")
    subprocess.run([str(python), "-m", "compileall", "-q", str(root / "gateway")], check=True)
    if ruff.is_file():
        subprocess.run(
            [str(ruff), "check", str(root / "gateway"), str(root / "deployment-center"), str(root / "release-tools")],
            check=True,
        )
    subprocess.run([str(python), "-m", "pytest", "-q", str(root / "tests")], check=True)


def publish(
    version: str,
    *,
    project_root: Path | None = None,
    release_dir: Path | None = None,
    keys_dir: Path | None = None,
) -> dict[str, Any]:
    if not SEMVER.fullmatch(version):
        raise ValueError("version must use semantic versioning")
    root = (project_root or PROJECT).resolve()
    resolved_releases = (release_dir or (root / "releases")).resolve()
    resolved_keys = (keys_dir or (root / "keys")).resolve()

    private_key, public_key = load_signing_keys(resolved_keys)
    ensure_public_dir(resolved_releases)
    archive_name = f"codex-tg-{version}.tar.gz"
    archive_path = resolved_releases / archive_name
    if archive_path.exists():
        raise RuntimeError(f"release {version} already exists")

    build_archive(version, archive_path, project_root=root, keys_dir=resolved_keys)
    archive_bytes = archive_path.read_bytes()
    sdk_pin = next(
        (
            line.strip()
            for line in (root / "gateway/requirements.lock").read_text(encoding="utf-8").splitlines()
            if line.startswith("openai-codex==")
        ),
        None,
    )
    if sdk_pin is None:
        raise RuntimeError("gateway/requirements.lock does not pin openai-codex")

    manifest: dict[str, Any] = {
        "version": version,
        "archive": archive_name,
        "sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "size": len(archive_bytes),
        "sdk": sdk_pin,
        "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    changelog = root / "CHANGELOG.md"
    if changelog.is_file():
        for section in changelog.read_text(encoding="utf-8").split("\n## [")[1:]:
            heading, _, body = section.partition("\n")
            if heading.split("]", 1)[0] == version:
                manifest["notes"] = body.strip()[:800]
                break
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    signature = private_key.sign(manifest_bytes)
    public_key.verify(signature, manifest_bytes)

    version_manifest = resolved_releases / f"codex-tg-{version}.json"
    version_sig = version_manifest.with_suffix(".json.sig")
    latest_manifest = resolved_releases / "latest.json"
    latest_sig = resolved_releases / "latest.json.sig"

    atomic_write(version_manifest, manifest_bytes)
    atomic_write(version_sig, signature)
    atomic_write(latest_manifest, manifest_bytes)
    atomic_write(latest_sig, signature)

    # Re-read from disk and self-verify both manifests against release-public.pem.
    public_key.verify(version_sig.read_bytes(), version_manifest.read_bytes())
    public_key.verify(latest_sig.read_bytes(), latest_manifest.read_bytes())

    print(f"published {archive_name} size={len(archive_bytes)} sha256={manifest['sha256']}")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Test, build, sign and publish lightweight Codex TG Gateway")
    parser.add_argument("release", choices=("release",))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--version")
    group.add_argument("--bump", choices=("patch", "minor", "major"))
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--project-root", type=Path, default=PROJECT)
    parser.add_argument("--release-dir", type=Path, default=None)
    parser.add_argument("--keys-dir", type=Path, default=None)
    parser.add_argument("--version-file", type=Path, default=None)
    args = parser.parse_args()

    project_root: Path = args.project_root.resolve()
    version_file: Path = (args.version_file or (project_root / "VERSION")).resolve()
    release_dir: Path = (args.release_dir or (project_root / "releases")).resolve()
    keys_dir: Path = (args.keys_dir or (project_root / "keys")).resolve()

    if args.bump is not None:
        if not version_file.is_file():
            raise RuntimeError(f"version file not found for --bump: {version_file}")
        current = version_file.read_text(encoding="ascii").strip()
        version = bump(current, args.bump)
    else:
        current = version_file.read_text(encoding="ascii").strip() if version_file.is_file() else ""
        version = str(args.version)

    if not args.skip_tests:
        run_quality_checks(project_root)
    publish(version, project_root=project_root, release_dir=release_dir, keys_dir=keys_dir)
    if version != current or not version_file.is_file():
        version_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(version_file, (version + "\n").encode("ascii"))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"release failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
