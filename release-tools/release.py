#!/usr/bin/env python3
"""Build, Ed25519-sign and verify local Gateway releases. Never uploads files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

# The installation matrix imports this file by path, without extending PYTHONPATH.
TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from gateway_archive import gateway_files, pack, pem, public_key, sdk_pin, source_bytes, verify_runtime  # noqa: E402
from release_fs import atomic_write, check_path, read_file, sync_directory  # noqa: E402
from release_i18n import Parser, ToolError, arguments, run, text  # noqa: E402

PROJECT: Final[Path] = TOOLS.parent
VERSION_FILE: Final[Path] = PROJECT / "VERSION"
RELEASE_DIR: Final[Path] = PROJECT / "releases"
KEYS_DIR: Final[Path] = PROJECT / "keys"
SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
MAX_ARCHIVE_BYTES: Final[int] = 500 * 1024


def bump(version: str, part: str) -> str:
    match = SEMVER.fullmatch(version)
    if not match:
        raise ToolError("release.bad_version")
    major, minor, patch = map(int, match.groups())
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def load_signing_keys(keys_dir: Path) -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    public = public_key(keys_dir / "release-public.pem")
    try:
        private = serialization.load_pem_private_key(read_file(keys_dir / "release-private.pem", 4096), password=None)
    except (TypeError, ValueError):
        raise ToolError("key.invalid", path=keys_dir) from None
    if not isinstance(private, Ed25519PrivateKey) or pem(private.public_key()) != pem(public):
        raise ToolError("key.invalid", path=keys_dir)
    return private, public


def ensure_public_dir(path: Path) -> None:
    check_path(path, directory=True)
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o755)


def _archive(version: str, root: Path, keys: Path, signer: Ed25519PublicKey | None = None) -> tuple[bytes, str]:
    if not SEMVER.fullmatch(version):
        raise ToolError("release.bad_version")
    files = gateway_files(root, version)
    template = keys / "config-template-public.pem"
    if signer is not None or check_path(template):
        payload = pem(public_key(template))
        if signer is not None and pem(signer) == payload:
            raise ToolError("key.invalid", path=template)
        files[template.name] = payload
    files["VERSION"] = (version + "\n").encode("ascii")
    return pack(files, MAX_ARCHIVE_BYTES), sdk_pin(files["requirements.lock"])


def build_archive(
    version: str,
    target: Path,
    *,
    project_root: Path | None = None,
    keys_dir: Path | None = None,
) -> None:
    """An unsigned source-only build may omit the template key. Publishing always requires it."""
    root = project_root or PROJECT
    data, _ = _archive(version, root, keys_dir or (root / "keys"))
    atomic_write(target, data)


def _resolve_venv_tool(project_root: Path, tool_name: str) -> Path:
    if os.name == "nt":
        return project_root / ".venv/Scripts" / f"{tool_name}.exe"
    return project_root / ".venv/bin" / tool_name


def run_quality_checks(project_root: Path | None = None) -> None:
    root = (project_root or PROJECT).resolve()
    python = _resolve_venv_tool(root, "python")
    if not python.is_file():
        python = Path(sys.executable)
    try:
        for args in (
            ["compileall", "-q", "gateway"],
            ["ruff", "check", "gateway", "deployment-center", "release-tools"],
            ["pytest", "-q", "tests"],
        ):
            subprocess.run([str(python), "-m", *args], cwd=root, check=True)
    except subprocess.CalledProcessError:
        raise ToolError("release.test") from None


def _release_notes(body: str) -> str:
    """Keep one signed plain-text field readable by older Gateways in both languages."""
    body = body.strip()
    marker = "<!-- gateway-notes"
    if marker not in body:
        return body[:800]
    head, end, _ = body.partition("\n-->")
    notes = head.removeprefix(marker + "\n")
    if (
        not end or body.count(marker) != 1 or len(notes) > 800
        or not re.fullmatch(r"\[en\] \S[^\r\n]*\n\[zh-CN\] \S[^\r\n]*", notes)
    ):
        raise ToolError("file.invalid", path="CHANGELOG.md (gateway-notes)")
    return notes


def _manifest(version: str, archive: bytes, sdk: str, root: Path) -> dict[str, Any]:
    epoch = os.getenv("SOURCE_DATE_EPOCH")
    stamp = datetime.fromtimestamp(int(epoch), timezone.utc) if epoch else datetime.now(timezone.utc)
    manifest: dict[str, Any] = {
        "version": version,
        "archive": f"codex-tg-{version}.tar.gz",
        "sha256": hashlib.sha256(archive).hexdigest(),
        "size": len(archive),
        "sdk": sdk,
        "published_at": stamp.replace(microsecond=0).isoformat(),
    }
    changelog = root / "CHANGELOG.md"
    if check_path(changelog):
        sections = re.split(r"^##\s+", source_bytes(changelog).decode("utf-8"), flags=re.MULTILINE)[1:]
        fallback = ""
        for section in sections:
            heading, _, body = section.partition("\n")
            if re.match(rf"^\[?{re.escape(version)}(?:\]|\s|$)", heading):
                manifest["notes"] = _release_notes(body)
                break
            if re.match(r"^\[?Unreleased(?:\]|\s|$)", heading, re.IGNORECASE):
                fallback = body.strip()
        if (
            "notes" not in manifest
            and fallback
            and check_path(root / "VERSION")
            and read_file(root / "VERSION", 256).decode("ascii").strip() == version
        ):
            manifest["notes"] = _release_notes(fallback)
    return manifest


def verify_release(directory: Path, public: Ed25519PublicKey, version: str | None = None) -> dict[str, Any]:
    """Use only the public key. Authenticate bytes before trusting names or opening an archive."""
    if version is not None and not SEMVER.fullmatch(version):
        raise ToolError("release.bad_version")
    path = directory / (f"codex-tg-{version}.json" if version else "latest.json")
    raw = read_file(path, 64 * 1024)
    sig = read_file(path.with_suffix(".json.sig"), 64)
    try:
        public.verify(sig, raw)
        manifest = json.loads(raw)
        actual = manifest["version"]
        if not SEMVER.fullmatch(actual) or (version is not None and version != actual):
            raise ValueError
        name = f"codex-tg-{actual}.tar.gz"
        if manifest["archive"] != name or type(manifest["size"]) is not int:
            raise ValueError
        archive = read_file(directory / name, MAX_ARCHIVE_BYTES)
        if not archive or manifest["size"] != len(archive) or manifest["sha256"] != hashlib.sha256(archive).hexdigest():
            raise ValueError
        if version is None and (
            read_file(directory / f"codex-tg-{actual}.json", 64 * 1024) != raw
            or read_file(directory / f"codex-tg-{actual}.json.sig", 64) != sig
        ):
            raise ValueError
    except (InvalidSignature, KeyError, TypeError, ValueError):
        raise ToolError("release.invalid", path=path) from None
    return dict(manifest)


@contextmanager
def release_lock(directory: Path) -> Iterator[None]:
    """Serialize publication and retention on POSIX and Windows. A crash fails closed."""
    check_path(directory, directory=True)
    lock = directory / ".gateway-release.lock"
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError:
        raise ToolError("release.busy", path=lock) from None
    try:
        yield
    finally:
        lock.rmdir()


def _commit(
    directory: Path,
    public: Ed25519PublicKey,
    manifest: dict[str, Any],
    raw: bytes,
    sig: bytes,
    archive: bytes | None,
    version_file: Path | None = None,
) -> None:
    """Verify staged and final bytes. Preserve old pointers before any visible switch."""
    version = manifest["version"]
    name = f"codex-tg-{version}.json"
    previous: dict[Path, bytes | None] = {}
    destinations = [directory / "latest.json.sig", directory / "latest.json"]
    if version_file is not None:
        destinations.append(version_file)
    for target in destinations:
        previous[target] = read_file(target, 64 * 1024) if check_path(target) else None
    new_files: list[Path] = []
    stage = Path(tempfile.mkdtemp(prefix=".gateway-", dir=directory))
    keep = False
    try:
        if archive is not None:
            for filename, payload in ((manifest["archive"], archive), (name + ".sig", sig), (name, raw)):
                if check_path(directory / filename):
                    raise ToolError("file.exists", path=directory / filename)
                atomic_write(stage / filename, payload)
            if verify_release(stage, public, version) != manifest:
                raise ToolError("release.invalid", path=stage)
        for path, data in previous.items():
            if data is not None:
                atomic_write(stage / ("previous-" + path.name), data, 0o600)
        try:
            if archive is not None:
                for filename in (manifest["archive"], name + ".sig", name):
                    os.replace(stage / filename, directory / filename)
                    new_files.append(directory / filename)
                sync_directory(directory)
            if verify_release(directory, public, version) != manifest:
                raise ToolError("release.invalid", path=directory / name)
            # Detached signatures are separate protocol resources. Make latest.json the last pointer.
            atomic_write(directory / "latest.json.sig", sig)
            atomic_write(directory / "latest.json", raw)
            if verify_release(directory, public) != manifest:
                raise ToolError("release.invalid", path=directory)
            if version_file is not None:
                atomic_write(version_file, (version + "\n").encode("ascii"))
        except BaseException:
            try:
                for path, data in previous.items():
                    if data is None:
                        path.unlink(missing_ok=True)
                    elif not path.is_file() or path.read_bytes() != data:
                        atomic_write(path, data)
                for path in new_files:
                    path.unlink(missing_ok=True)
                sync_directory(directory)
            except Exception:
                keep = True
                raise ToolError("release.recovery", path=stage) from None
            raise
    finally:
        if not keep:
            shutil.rmtree(stage)


def publish(
    version: str,
    *,
    project_root: Path | None = None,
    release_dir: Path | None = None,
    keys_dir: Path | None = None,
    version_file: Path | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    if not SEMVER.fullmatch(version):
        raise ToolError("release.bad_version")
    root = (project_root or PROJECT).absolute()
    directory = (release_dir or root / "releases").absolute()
    keys = (keys_dir or root / "keys").absolute()
    if (
        keys.is_relative_to(directory)
        or directory.is_relative_to(keys)
        or root.is_relative_to(directory)
        or directory.is_relative_to(root / "gateway")
        or (
            version_file is not None
            and (version_file.absolute().is_relative_to(directory) or version_file.absolute().is_relative_to(keys))
        )
    ):
        raise ToolError("file.unsafe", path=directory)
    private, public = load_signing_keys(keys)
    archive, sdk = _archive(version, root, keys, public)
    manifest = _manifest(version, archive, sdk, root)
    raw = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    sig = private.sign(raw)
    public.verify(sig, raw)
    ensure_public_dir(directory)
    with release_lock(directory):
        # Never silently rotate a pinned signer or overwrite a damaged live channel.
        if check_path(directory / "latest.json") or check_path(directory / "latest.json.sig"):
            verify_release(directory, public)
        _commit(directory, public, manifest, raw, sig, archive, version_file)
    print(
        text("release.written", locale, archive=manifest["archive"], size=manifest["size"], digest=manifest["sha256"])
    )
    return manifest


def _compatible(directory: Path, keys: Path, item: dict[str, Any]) -> None:
    archive = read_file(directory / item["archive"], MAX_ARCHIVE_BYTES)
    if hashlib.sha256(archive).hexdigest() != item["sha256"]:
        raise ToolError("release.invalid", path=item["archive"])
    verify_runtime(archive, item["version"], public_key(keys / "config-template-public.pem"))


def main(argv: Sequence[str] | None = None) -> None:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("release.help", locale))
    parser.add_argument("release", choices=("release", "verify", "activate"), help=parser.t("release.command"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--version", help=parser.t("release.version"))
    group.add_argument("--bump", choices=("patch", "minor", "major"), help=parser.t("release.bump"))
    parser.add_argument("--skip-tests", action="store_true", help=parser.t("release.skip"))
    parser.add_argument("--require-runtime", action="store_true", help=parser.t("release.runtime"))
    parser.add_argument("--project-root", type=Path, default=PROJECT, help=parser.t("release.root"))
    parser.add_argument("--release-dir", type=Path, help=parser.t("release.dir"))
    parser.add_argument("--keys-dir", type=Path, help=parser.t("key.dir"))
    parser.add_argument("--version-file", type=Path, help=parser.t("release.version_file"))
    args = parser.parse_args(raw)
    root: Path = args.project_root.absolute()
    version_file: Path = args.version_file or root / "VERSION"
    directory: Path = args.release_dir or root / "releases"
    keys: Path = args.keys_dir or root / "keys"
    if args.release != "release":
        if args.bump or args.skip_tests or args.version_file or (args.release == "activate" and not args.version):
            parser.error("--version")
        public = public_key(keys / "release-public.pem")
        if args.release == "verify":
            item = verify_release(directory, public, args.version)
            if args.require_runtime:
                _compatible(directory, keys, item)
            print(parser.t("release.verified", archive=item["archive"], size=item["size"], digest=item["sha256"]))
        else:
            with release_lock(directory):
                item = verify_release(directory, public, args.version)
                if args.require_runtime:
                    _compatible(directory, keys, item)
                path = directory / f"codex-tg-{args.version}.json"
                _commit(directory, public, item, read_file(path), read_file(path.with_suffix(".json.sig")), None)
            print(parser.t("release.activated", version=args.version))
        return
    if args.require_runtime:
        parser.error("--require-runtime")
    if not (args.version or args.bump):
        parser.error("--version")
    current = read_file(version_file, 256).decode("ascii").strip() if check_path(version_file) else ""
    if args.bump and not current:
        raise ToolError("release.no_version", path=version_file)
    version = bump(current, args.bump) if args.bump else args.version
    if not SEMVER.fullmatch(version):
        raise ToolError("release.bad_version")
    if not args.skip_tests:
        run_quality_checks(root)
    publish(
        version,
        project_root=root,
        release_dir=directory,
        keys_dir=keys,
        locale=locale,
        version_file=version_file if version != current else None,
    )


if __name__ == "__main__":
    run(main)
