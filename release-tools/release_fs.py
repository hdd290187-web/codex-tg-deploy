"""Filesystem checks shared by the offline publisher and bootstrap tools."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from pathlib import Path

from release_i18n import ToolError

# Pin the reviewed MIT text, including the copyright line. Sources use LF in archives.
MIT_SHA256 = "4acc6670ba8cc8e409f48edc2b837cc85fc8e4709abb90c2388000a94304c5bc"


def check_license(content: bytes, path: Path | str) -> None:
    if hashlib.sha256(content).hexdigest() != MIT_SHA256:
        raise ToolError("file.invalid", path=path)


def linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def check_path(path: Path, *, directory: bool = False) -> bool:
    """Check existing components before resolving, including broken links and NTFS junctions."""
    path = path.absolute()
    if ".." in path.parts:
        raise ToolError("file.unsafe", path=path)
    for node in [*reversed(path.parents), path]:
        try:
            info = node.lstat()
        except FileNotFoundError:
            return False
        is_dir = directory or node != path
        if (
            linked(info)
            or (is_dir and not stat.S_ISDIR(info.st_mode))
            or (not is_dir and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
        ):
            raise ToolError("file.unsafe", path=node)
    return True


def read_file(path: Path, limit: int = 2 * 1024 * 1024) -> bytes:
    if not check_path(path):
        raise ToolError("file.missing", path=path)
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, path.lstat()):
            raise ToolError("file.unsafe", path=path)
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ToolError("file.large", path=path)
    return data


def write_exclusive(path: Path, data: bytes, mode: int) -> None:
    if check_path(path):
        raise ToolError("file.exists", path=path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            path.chmod(mode)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            temp.chmod(mode)
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
