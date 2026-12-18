"""Validate an explicit offline wheelhouse against the reviewed Gateway lock."""
from __future__ import annotations

import io
import re
import stat
import struct
import zipfile
import zlib
from email.parser import BytesHeaderParser
from pathlib import Path

WHEELHOUSE = Path("/srv/wheels")


class InvalidWheelhouse(Exception):
    """Only constant failure categories may reach the acceptance log."""


def wheel_name(archive: zipfile.ZipFile, pins: dict[str, str]) -> str | None:
    metadata = [n for n in archive.namelist() if n.endswith(".dist-info/WHEEL")]
    if len(metadata) != 1 or not re.fullmatch(r"[\w.]+-[\w.+]+\.dist-info/WHEEL", metadata[0], re.ASCII):
        return None
    directory = metadata[0].partition("/")[0]
    package = directory.removesuffix(".dist-info")
    name, version = package.split("-")
    key = name.lower().replace("_", "-")
    if pins.get(key) != version:
        return None
    parser = BytesHeaderParser()
    header = parser.parsebytes(archive.read(directory + "/METADATA"))
    if str(header["Name"]).lower().replace("_", "-") != key or str(header["Version"]) != version:
        return None
    wheel = parser.parsebytes(archive.read(metadata[0]))
    tag = str(wheel["Tag"])
    if not re.fullmatch(r"[\w.]+-[\w.]+-[\w.]+", tag, re.ASCII) or wheel.get("Build"):
        return None
    return f"{package}-{tag}.whl"


def wheel_bytes(data: bytes, pins: dict[str, str]) -> tuple[str, bytes] | None:
    # Inspect ZIP metadata as data. Never extract members, import code or rewrite a distribution.
    end = data.rfind(b"PK\x05\x06")
    if end < 0 or end + 22 > len(data):
        return None
    stop = end + 22 + struct.unpack_from("<H", data, end + 20)[0]
    if stop > len(data):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data[:stop])) as archive:
            filename = wheel_name(archive, pins)
            if not filename:
                return None
            start = min(info.header_offset for info in archive.infolist())
            if not data.startswith(b"PK\x03\x04", start):
                return None
            return filename, data[start:stop]
    except (zipfile.BadZipFile, KeyError, ValueError):
        return None


def trusted(path: Path, *, directory: bool = False) -> bool:
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    return kind and not info.st_uid and not info.st_mode & 0o022 and path.resolve() == path


def validate(lock: Path) -> int:
    """Check the exact directory pip will use. Never buffer or stage whole wheel files."""
    pins: dict[str, str] = {}
    for line in lock.read_text("ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, version = line.partition("==")
        if not version or name in pins:
            raise InvalidWheelhouse("INVALID_WHEEL_LOCK")
        pins[name] = version
    if pins.get("openai-codex") != "0.173.0" or pins.get("openai-codex-cli-bin") != "0.173.0":
        raise InvalidWheelhouse("INVALID_WHEEL_LOCK")
    total = len(pins)
    if not trusted(WHEELHOUSE.parent, directory=True) or not trusted(WHEELHOUSE, directory=True):
        raise InvalidWheelhouse("UNSAFE_WHEELHOUSE")
    # pip sees every directory entry. Reject unrelated archives, links and nested directories.
    for path in WHEELHOUSE.iterdir():
        if not trusted(path) or path.suffix != ".whl" or path.stat().st_size > 180 * 1024**2:
            raise InvalidWheelhouse("UNSAFE_WHEELHOUSE")
        try:
            with path.open("rb") as handle, zipfile.ZipFile(handle) as archive:
                filename = wheel_name(archive, pins)
                # Check both ZIP boundaries, including any legitimate archive comment.
                handle.seek(0)
                if handle.read(4) != b"PK\x03\x04":
                    raise InvalidWheelhouse("INVALID_WHEEL")
                handle.seek(-22 - len(archive.comment), io.SEEK_END)
                end = handle.read(22)
                if (not filename or min(info.header_offset for info in archive.infolist()) != 0
                        or not end.startswith(b"PK\x05\x06") or len(end) != 22
                        or struct.unpack_from("<H", end, 20)[0] != len(archive.comment)):
                    raise InvalidWheelhouse("INVALID_WHEEL")
                package = filename.rsplit("-", 3)[0]
                if not re.fullmatch(re.escape(package) + r"-[\w.]+-[\w.]+-[\w.]+\.whl", path.name, re.ASCII):
                    raise InvalidWheelhouse("INVALID_WHEEL")
                del pins[package.split("-", 1)[0].lower().replace("_", "-")]
        except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, RuntimeError):
            raise InvalidWheelhouse("INVALID_WHEEL") from None
    if pins:
        raise InvalidWheelhouse("INCOMPLETE_WHEELS")
    return total
