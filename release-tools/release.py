#!/usr/bin/env python3
from __future__ import annotations

import argparse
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

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PROJECT = Path(__file__).resolve().parents[1]
VERSION_FILE = PROJECT / "VERSION"
RELEASE_DIR = PROJECT / "releases"
PRIVATE_KEY_FILE = PROJECT / "keys/release-private.pem"
PUBLIC_KEY_FILE = PROJECT / "keys/release-public.pem"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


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


def signing_key() -> Ed25519PrivateKey:
    if not PRIVATE_KEY_FILE.exists() or not PUBLIC_KEY_FILE.exists():
        raise RuntimeError("release signing keys are missing; run bootstrap first")
    key = serialization.load_pem_private_key(PRIVATE_KEY_FILE.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("release private key is not Ed25519")
    return key


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("xb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(mode)
    temporary.replace(path)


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


def build_archive(version: str, target: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="codex-tg-release-") as name:
        staging = Path(name)
        shutil.copytree(
            PROJECT / "gateway/codex_tg",
            staging / "codex_tg",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        init_file = staging / "codex_tg/__init__.py"
        init_text = re.sub(
            r'^__version__\s*=\s*"[^"]+"$',
            f'__version__ = "{version}"',
            init_file.read_text("utf-8"),
            flags=re.MULTILINE,
        )
        init_file.write_text(init_text, "utf-8")
        shutil.copytree(
            PROJECT / "gateway/bin",
            staging / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(PROJECT / "gateway/systemd", staging / "systemd")
        if (PROJECT / 'keys/config-template-public.pem').exists():
            shutil.copy2(PROJECT / 'keys/config-template-public.pem', staging / 'config-template-public.pem')
        shutil.copy2(PROJECT / "gateway/requirements.lock", staging / "requirements.lock")
        (staging / "VERSION").write_text(version + "\n", encoding="ascii")
        for executable in (staging / "bin").iterdir():
            executable.chmod(0o755)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as bundle:
            for path in sorted(staging.rglob("*")):
                bundle.add(
                    path,
                    arcname=path.relative_to(staging),
                    recursive=False,
                    filter=deterministic_filter,
                )
        atomic_write(target, buffer.getvalue())


def run_quality_checks() -> None:
    python = PROJECT / ".venv/bin/python"
    ruff = PROJECT / ".venv/bin/ruff"
    subprocess.run([str(python), "-m", "compileall", "-q", str(PROJECT / "gateway")], check=True)
    if ruff.exists():
        subprocess.run([str(ruff), "check", str(PROJECT / "gateway"), str(PROJECT / "deployment-center")], check=True)
    subprocess.run([str(python), "-m", "pytest", "-q", str(PROJECT / "tests")], check=True)


def publish(version: str) -> None:
    if not SEMVER.fullmatch(version):
        raise ValueError("version must use semantic versioning")
    key = signing_key()
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    archive_name = f"codex-tg-{version}.tar.gz"
    archive_path = RELEASE_DIR / archive_name
    if archive_path.exists():
        raise RuntimeError(f"release {version} already exists")
    build_archive(version, archive_path)
    archive_bytes = archive_path.read_bytes()
    manifest = {
        "version": version,
        "archive": archive_name,
        "sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "size": len(archive_bytes),
        "sdk": next(
            line
            for line in (PROJECT / "gateway/requirements.lock").read_text().splitlines()
            if line.startswith("openai-codex==")
        ),
        "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    version_manifest = RELEASE_DIR / f"codex-tg-{version}.json"
    atomic_write(version_manifest, manifest_bytes)
    atomic_write(version_manifest.with_suffix(".json.sig"), key.sign(manifest_bytes))
    atomic_write(RELEASE_DIR / "latest.json", manifest_bytes)
    atomic_write(RELEASE_DIR / "latest.json.sig", key.sign(manifest_bytes))
    print(f"published {archive_name} sha256={manifest['sha256']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Test, build, sign and publish Codex TG Gateway")
    parser.add_argument("release", choices=("release",))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--version")
    group.add_argument("--bump", choices=("patch", "minor", "major"))
    parser.add_argument("--skip-tests", action="store_true")
    args = parser.parse_args()
    current = VERSION_FILE.read_text("ascii").strip()
    version = args.version or bump(current, args.bump)
    if not args.skip_tests:
        run_quality_checks()
    publish(version)
    if version != current:
        atomic_write(VERSION_FILE, (version + "\n").encode("ascii"))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"release failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
