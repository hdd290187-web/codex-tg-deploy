"""Read-only WAL checks for stopped, private SQLite snapshots.

SQLite file format sections 4.1–4.4 describe the checksum and checkpoint reuse.
A stale suffix after a restart can be legitimate, but a WAL alone cannot prove
that ignoring it is safe. Reject ambiguous tails and preserve the whole set.
Recover from a verified backup or take a fresh snapshot of a known-good source.
"""

from __future__ import annotations

import os
import stat
import struct
from io import BufferedReader
from pathlib import Path

_HEADER = struct.Struct(">III4x8sII")  # Skip the checkpoint counter only when decoding.
_FRAME = struct.Struct(">II8sII")
_MAX_PAGE = 0xFFFFFFFE


def _checksum(words: struct.Struct, block: memoryview, state: tuple[int, int]) -> tuple[int, int]:
    first, second = state
    for x, y in words.iter_unpack(block):
        first = (first + x + second) & 0xFFFFFFFF
        second = (second + y + first) & 0xFFFFFFFF
    return first, second


def _verify_contents(stream: BufferedReader, size: int) -> None:
    header = memoryview(stream.read(_HEADER.size))
    if len(header) != _HEADER.size:
        raise ValueError("Incomplete WAL header")
    magic, version, page_size, salt, c1, c2 = _HEADER.unpack(header)
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000:
        raise ValueError("Unsupported WAL format")
    if not 512 <= page_size <= 65536 or page_size & (page_size - 1):
        raise ValueError("Invalid WAL page size")

    # Only the checksum input words change byte order. Stored fields are big-endian.
    words = struct.Struct(">II" if magic & 1 else "<II")
    state = _checksum(words, header[:24], (0, 0))
    if state != (c1, c2):
        raise ValueError("Invalid WAL header checksum")

    frame_size = _FRAME.size + page_size
    count, trailing = divmod(size - _HEADER.size, frame_size)
    if trailing or not 1 <= count <= 0xFFFFFFFF:
        raise ValueError("Invalid WAL length")

    # One pass, one reusable frame. Never reset the chain on a commit or salt change.
    frame = memoryview(bytearray(frame_size))
    prefix, page = frame[:8], frame[_FRAME.size :]
    lock_page = (1 << 30) // page_size + 1
    db_size = 0
    for _ in range(count):
        if stream.readinto(frame) != frame_size:
            raise ValueError("Incomplete WAL frame")
        number, db_size, frame_salt, c1, c2 = _FRAME.unpack_from(frame)
        if not 1 <= number <= _MAX_PAGE or number == lock_page:
            raise ValueError("Invalid WAL page number")
        # Earlier cache spills may exceed the database size after a shrink.
        if db_size and not number <= db_size <= _MAX_PAGE:
            raise ValueError("Invalid WAL commit size")
        if frame_salt != salt:
            raise ValueError("Inconsistent WAL salts")
        state = _checksum(words, prefix, state)
        state = _checksum(words, page, state)
        if state != (c1, c2):
            raise ValueError("Invalid WAL frame checksum")
    if not db_size:
        raise ValueError("Uncommitted WAL tail")


def _path_info(path: Path) -> os.stat_result:
    # Inspect every component without resolving away dangling links or NTFS junctions.
    for node in (*reversed(path.parents), path):
        info = node.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Unsafe WAL path")
        if node != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsafe WAL directory")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Unsafe WAL file")
    return info


def _check_unchanged(before: os.stat_result, current: os.stat_result) -> None:
    if (
        not os.path.samestat(before, current)
        or not stat.S_ISREG(current.st_mode)
        or current.st_nlink != 1
        or current.st_size != before.st_size
        or current.st_mtime_ns != before.st_mtime_ns
    ):
        raise ValueError("WAL changed during verification")


def verify_wal(path: Path) -> None:
    """Validate all bytes of an optional WAL, accepting absent and empty files.

    The caller must independently bind presence, length and digest to the snapshot.
    A WAL cannot reveal lost whole commits or authenticate its companion database.
    """
    if ".." in path.parts:
        raise ValueError("Unsafe WAL path")
    path = path.absolute()
    try:
        before = _path_info(path)
    except FileNotFoundError:
        return

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        _check_unchanged(before, os.fstat(stream.fileno()))
        if before.st_size:
            _verify_contents(stream, before.st_size)
        if stream.read(1):
            raise ValueError("Unexpected WAL data")
        _check_unchanged(before, os.fstat(stream.fileno()))
        _check_unchanged(before, _path_info(path))
