"""Build a canonical Gateway source tree without copying or executing checkout code."""

from __future__ import annotations

import gzip
import io
import json
import re
import stat
import string
import tarfile
from collections import Counter
from pathlib import Path, PurePosixPath

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from release_fs import check_license, check_path, linked, read_file
from release_i18n import ToolError

FILES = frozenset(read_file(Path(__file__).with_name("gateway-files.txt")).decode("ascii").splitlines())
DIRECTORIES = {p.as_posix() for name in FILES for p in PurePosixPath(name).parents}
PRIVATE = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}"
    rb"|AKIA[A-Z0-9]{16}|\bsk-(?:ant-)?[A-Za-z0-9_-]{24,}|(?i:\b|(?<=/bot))[0-9]{6,15}:[A-Za-z0-9_-]{30,}"
    rb"|https?://[^/\s:@\[\]{}]+:[^/\s@{}]{8,}@"
    rb"|(?im:^\s*(?:CODEX_DEPLOY_(?:MASTER_KEY|TOKEN_PEPPER)|TELEGRAM_BOT_TOKEN|(?:CODEX_TG|ANTHROPIC|OPENAI)_API_KEY)"
    rb"\s*=\s*['\"]?[a-z0-9_+/=:.-]{24,})"
    rb"|(?im:^\s*(?:[A-Z0-9_]+_)?(?:API_KEY|BOT_TOKEN|MASTER_KEY|TOKEN_PEPPER|PASSWORD)\s*=\s*['\"][\w+/:=-]{16,}['\"])"
)
VERSION_LINE = re.compile(rb'^__version__\s*=\s*"[0-9]+\.[0-9]+\.[0-9]+"$', re.MULTILINE)


def source_bytes(path: Path) -> bytes:
    return _text(path, read_file(path).replace(b"\r\n", b"\n"))


def _text(path: Path | str, raw: bytes) -> bytes:
    if b"\x00" in raw or PRIVATE.search(raw):
        raise ToolError("file.secret", path=path)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("file.invalid", path=path) from None
    return raw


def public_key(path: Path) -> Ed25519PublicKey:
    """PEM loaders can accept trailing data. Never bundle an arbitrary PEM file verbatim."""
    data = read_file(path, 4096).replace(b"\r\n", b"\n")
    try:
        key = serialization.load_pem_public_key(data)
    except (TypeError, ValueError):
        raise ToolError("key.invalid", path=path) from None
    if not isinstance(key, Ed25519PublicKey) or pem(key).strip() != data.strip():
        raise ToolError("key.invalid", path=path)
    return key


def pem(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _walk(root: Path, folder: Path, files: dict[str, bytes]) -> None:
    for child in folder.iterdir():
        info = child.lstat()
        name = child.relative_to(root).as_posix()
        if linked(info) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ToolError("file.unsafe", path=child)
        if stat.S_ISDIR(info.st_mode):
            if name not in DIRECTORIES and child.name != "__pycache__":
                raise ToolError("file.unlisted", path=child)
            _walk(root, child, files)
        elif info.st_nlink != 1:
            raise ToolError("file.unsafe", path=child)
        elif child.suffix in {".pyc", ".pyo"}:
            continue
        elif name not in FILES:
            raise ToolError("file.unlisted", path=child)
        else:
            files[name] = source_bytes(child)


Fields = Counter[tuple[str, str, str | None]]


def _fields(pairs: list[tuple[str, object]]) -> dict[str, Fields]:
    # Mirror the offline project check without depending on development scripts in a staged Center.
    result: dict[str, Fields] = {}
    for key, value in pairs:
        if key in result or not key.strip() or not isinstance(value, str) or not value.strip():
            raise ValueError
        fields: Fields = Counter()
        for _, field, spec, conversion in string.Formatter().parse(value):
            if field is None:
                continue
            if not field.isidentifier() or conversion not in (None, "s", "r", "a"):
                raise ValueError
            fields[field, spec or "", conversion] += 1
        result[key] = fields
    return result


def validate_locales(files: dict[str, bytes]) -> None:
    seen: set[str] = set()
    for name in sorted(files):
        if not name.endswith("/en.json"):
            continue
        paired = name.removesuffix("en.json") + "zh-CN.json"
        try:
            en, zh = (json.loads(files[path], object_pairs_hook=_fields) for path in (name, paired))
            if not isinstance(en, dict) or not en or en != zh:
                raise ValueError
            if name.startswith("codex_tg/locales/"):
                if seen.intersection(en):
                    raise ValueError
                seen.update(en)
        except (KeyError, ValueError, TypeError):
            raise ToolError("file.invalid", path=f"{name}, {paired}") from None


def sdk_pin(lock: bytes) -> str:
    pins: dict[str, str] = {}
    for item in lock.decode("utf-8").splitlines():
        if not item.strip() or item.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9.+_-]+)", item.strip())
        if not match or match[1].lower() in pins:
            raise ToolError("file.invalid", path="gateway/requirements.lock")
        pins[match[1].lower()] = match[2]
    sdk = pins.get("openai-codex", "")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", sdk) or pins.get("openai-codex-cli-bin") != sdk:
        raise ToolError("file.invalid", path="gateway/requirements.lock (openai-codex, openai-codex-cli-bin)")
    return "openai-codex==" + sdk


def gateway_files(root: Path, version: str) -> dict[str, bytes]:
    gateway = root / "gateway"
    if not check_path(gateway, directory=True):
        raise ToolError("file.missing", path=gateway)
    files: dict[str, bytes] = {}
    _walk(gateway, gateway, files)
    if files.keys() != FILES:
        raise ToolError("file.missing", path=min(FILES - files.keys()))
    init = "codex_tg/__init__.py"
    files[init], count = VERSION_LINE.subn(f'__version__ = "{version}"'.encode("ascii"), files[init])
    if count != 1:
        raise ToolError("file.invalid", path=init)
    _validate_sources(files)
    return files


def _validate_sources(files: dict[str, bytes]) -> None:
    if "LICENSE" in files:
        check_license(files["LICENSE"], "LICENSE")
    validate_locales(files)
    sdk_pin(files["requirements.lock"])
    for name, data in files.items():
        if not data.strip() and not name.endswith("/__init__.py"):
            raise ToolError("file.invalid", path=name)
        if name.endswith(".py") or name.startswith("bin/"):
            try:
                compile(data, name, "exec", dont_inherit=True)
            except (SyntaxError, ValueError):
                raise ToolError("file.invalid", path=name) from None
            if name.startswith("bin/") and not data.startswith(b"#!/usr/bin/env python3\n"):
                raise ToolError("file.invalid", path=name)
        if name.startswith("systemd/"):
            if name.endswith(".socket"):
                section, directive = b"[Socket]", b"ListenStream="
            elif name.endswith(".service"):
                section, directive = b"[Service]", b"ExecStart="
            else:
                raise ToolError("file.invalid", path=name)
            active = False
            for line in data.splitlines():
                line = line.strip()
                if line.startswith(b"["):
                    active = line == section
                elif active and line.startswith(directive) and line.removeprefix(directive).strip():
                    break
            else:
                raise ToolError("file.invalid", path=name)


def pack(files: dict[str, bytes], limit: int) -> bytes:
    """No platform-specific stat, PAX, drive, locale, source mtime or gzip filename fields."""
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0, compresslevel=9) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as bundle,
    ):
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.uname = info.gname = "root"
            info.mode = 0o755 if name.startswith("bin/") else 0o644
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    raw = buffer.getvalue()
    if len(raw) > limit:
        raise ToolError("release.limit", size=len(raw), limit=limit)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as reader:
        if reader.getnames() != sorted(files):
            raise ToolError("release.invalid", path="tar.gz")
        for member in reader:
            payload = reader.extractfile(member)
            if not member.isfile() or payload is None or payload.read() != files[member.name]:
                raise ToolError("release.invalid", path=member.name)
    return raw


def verify_runtime(raw: bytes, version: str, template_key: Ed25519PublicKey) -> None:
    """Check a signed archive against the installer's contract, including its template trust root."""
    required = FILES | {"VERSION", "config-template-public.pem"}
    members: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as bundle:
            for info in bundle:
                name = info.name
                total += info.size
                if (
                    name not in required
                    or name in members
                    or not info.isfile()
                    or info.mode != (0o755 if name.startswith("bin/") else 0o644)
                    or not 0 <= info.size <= 2 * 1024 * 1024
                    or total > 128 * 1024 * 1024
                ):
                    raise ValueError
                payload = bundle.extractfile(info)
                if payload is None:
                    raise ValueError
                members[name] = _text(name, payload.read())
        if (
            members.keys() != required
            or members["VERSION"] != (version + "\n").encode("ascii")
            or members["config-template-public.pem"] != pem(template_key)
            or VERSION_LINE.findall(members["codex_tg/__init__.py"]) != [f'__version__ = "{version}"'.encode()]
        ):
            raise ValueError
        _validate_sources(members)
    except (ValueError, EOFError, tarfile.TarError, OSError):
        raise ToolError("release.invalid", path=f"codex-tg-{version}.tar.gz") from None
