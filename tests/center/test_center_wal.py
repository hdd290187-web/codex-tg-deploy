"""Exercise offline WAL validation on disposable SQLite snapshots only."""

from __future__ import annotations

import os
import sqlite3
import struct
from contextlib import closing
from pathlib import Path
from typing import Literal

import pytest
from center_wal import verify_wal


def _capture(tmp_path: Path, page_size: int = 1024, *, restart_writes: int = 0, blob_size: int = 8) -> Path:
    source = tmp_path / "source.db"
    wal = tmp_path / "copy.db-wal"
    with closing(sqlite3.connect(source, isolation_level=None)) as conn:
        conn.execute(f"PRAGMA page_size={page_size}")
        conn.execute("PRAGMA auto_vacuum=NONE")
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("CREATE TABLE entries (payload BLOB)")
        assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        for _ in range(3):
            conn.execute("INSERT INTO entries VALUES (zeroblob(?))", (blob_size,))
        if restart_writes:
            assert conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
            for _ in range(restart_writes):
                conn.execute("INSERT INTO entries VALUES (zeroblob(8))")
        (tmp_path / "copy.db").write_bytes(source.read_bytes())
        wal.write_bytes((tmp_path / "source.db-wal").read_bytes())
    return wal


def _sqlite_count(tmp_path: Path) -> int:
    # Only reopen a disposable copy. SQLite can checkpoint or remove its WAL on close.
    with closing(sqlite3.connect(tmp_path / "copy.db")) as conn:
        assert conn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        return int(conn.execute("SELECT count(*) FROM entries").fetchone()[0])


def _rechecksum(data: bytearray, page_size: int) -> None:
    """Generate test vectors word by word, independently of the verifier."""
    byte_order: Literal["big", "little"] = "big" if data[3] & 1 else "little"
    sums = [0, 0]

    def update(block: bytearray) -> None:
        for pos in range(0, len(block), 4):
            word = int.from_bytes(block[pos : pos + 4], byte_order)
            sums[(pos // 4) % 2] = (sum(sums) + word) % (2**32)

    update(data[:24])
    struct.pack_into(">II", data, 24, *sums)
    for frame in range(32, len(data), 24 + page_size):
        update(data[frame : frame + 8])
        update(data[frame + 24 : frame + 24 + page_size])
        struct.pack_into(">II", data, frame + 16, *sums)


@pytest.mark.parametrize("page_size", [512, 1024, 2048, 4096, 8192, 16384, 32768, 65536])
def test_real_transactions_are_accepted_without_changing_files(tmp_path: Path, page_size: int) -> None:
    wal = _capture(tmp_path, page_size)
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.iterdir() if p.is_file()}
    assert len(before[wal.name][1]) == 32 + 3 * (24 + page_size)
    verify_wal(wal)
    assert {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.iterdir() if p.is_file()} == before
    assert _sqlite_count(tmp_path) == 3


@pytest.mark.parametrize("magic", [0x377F0682, 0x377F0683])
def test_both_checksum_orders_with_multiple_frames_per_transaction(tmp_path: Path, magic: int) -> None:
    wal = _capture(tmp_path, blob_size=5000)
    data = bytearray(wal.read_bytes())
    assert data[36:40] == bytes(4)  # The first frame does not commit.
    struct.pack_into(">I", data, 0, magic)
    _rechecksum(data, 1024)
    wal.write_bytes(data)
    verify_wal(wal)
    assert _sqlite_count(tmp_path) == 3


def test_corrupt_last_commit_passes_sqlite_quick_check_but_must_be_rejected(tmp_path: Path) -> None:
    wal = _capture(tmp_path)
    data = bytearray(wal.read_bytes())
    data[-1] ^= 1
    wal.write_bytes(data)
    with pytest.raises(ValueError):
        verify_wal(wal)
    assert wal.read_bytes() == data
    assert _sqlite_count(tmp_path) == 2


def test_checkpoint_reuse_cannot_hide_an_old_tail(tmp_path: Path) -> None:
    wal = _capture(tmp_path, restart_writes=1)
    data = wal.read_bytes()
    stride = 24 + 1024
    assert data[16:24] == data[40:48] != data[40 + stride : 48 + stride]
    with pytest.raises(ValueError):
        verify_wal(wal)
    assert wal.read_bytes() == data
    assert _sqlite_count(tmp_path) == 4


def test_complete_rewrite_after_checkpoint_is_valid(tmp_path: Path) -> None:
    wal = _capture(tmp_path, restart_writes=3)
    verify_wal(wal)
    assert _sqlite_count(tmp_path) == 6


def test_frame_aligned_truncation_in_a_transaction_is_rejected(tmp_path: Path) -> None:
    wal = _capture(tmp_path, blob_size=5000)
    stride = 24 + 1024
    data = wal.read_bytes()[:-stride]
    assert data[-stride + 4 : -stride + 8] == bytes(4)
    wal.write_bytes(data)
    with pytest.raises(ValueError):
        verify_wal(wal)


def test_spilled_pages_can_precede_a_commit_that_shrinks_the_database(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "spill.db", isolation_level=None)) as conn:
        conn.executescript(
            "PRAGMA page_size=1024; PRAGMA auto_vacuum=FULL; PRAGMA journal_mode=WAL;"
            "PRAGMA cache_size=5; PRAGMA cache_spill=ON; PRAGMA wal_autocheckpoint=0;"
            "CREATE TABLE entries (payload BLOB); PRAGMA wal_checkpoint(TRUNCATE);"
            "BEGIN; INSERT INTO entries VALUES (zeroblob(80000)); DELETE FROM entries;"
            "INSERT INTO entries VALUES (zeroblob(8)); COMMIT;"
        )
        wal = tmp_path / "copy.db-wal"
        data = (tmp_path / "spill.db-wal").read_bytes()
        wal.write_bytes(data)
        (tmp_path / "copy.db").write_bytes((tmp_path / "spill.db").read_bytes())
    frames = [struct.unpack_from(">II", data, pos) for pos in range(32, len(data), 1048)]
    assert max(page for page, size in frames if not size) > frames[-1][1]
    verify_wal(wal)
    assert _sqlite_count(tmp_path) == 1


@pytest.mark.parametrize("offset", [12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 32 + 1048 + 16, -1024])
def test_header_and_every_frame_must_validate(tmp_path: Path, offset: int) -> None:
    wal = _capture(tmp_path)
    data = bytearray(wal.read_bytes())
    data[offset] ^= 1
    wal.write_bytes(data)
    with pytest.raises(ValueError):
        verify_wal(wal)


@pytest.mark.parametrize("length", [1, 31, 32, 33, 56, 32 + 1048 + 23, -1])
def test_incomplete_header_frame_or_commit_is_rejected(tmp_path: Path, length: int) -> None:
    wal = _capture(tmp_path)
    wal.write_bytes(wal.read_bytes()[:length])
    with pytest.raises(ValueError):
        verify_wal(wal)


@pytest.mark.parametrize("extra", [1, 1048])
def test_no_bytes_or_replayed_frames_may_follow_the_chain(tmp_path: Path, extra: int) -> None:
    wal = _capture(tmp_path)
    data = wal.read_bytes()
    wal.write_bytes(data + data[-extra:])
    with pytest.raises(ValueError):
        verify_wal(wal)


@pytest.mark.parametrize(
    ("offset", "value"),
    [
        (0, 0x377F0684),
        (4, 3007001),
        (8, 0),
        (8, 1),  # Only the main database's two-byte field encodes 64 KiB as 1.
        (8, 256),
        (8, 3072),
        (8, 131072),
        (32, 0),
        (32, 0xFFFFFFFF),
        (32, (1 << 30) // 1024 + 1),  # Lock-byte page.
        (32, 3),  # The commit declares a two-page database.
        (36, 0xFFFFFFFF),
        (36 + 2 * 1048, 0),  # A valid checksum on an uncommitted tail is insufficient.
    ],
)
def test_invalid_fields_even_with_correct_checksums(tmp_path: Path, offset: int, value: int) -> None:
    wal = _capture(tmp_path)
    data = bytearray(wal.read_bytes())
    page_size = 1024
    if offset == 8:
        # Keep the frame aligned even under the invalid interpretation.
        page_size = 65536 if value == 1 else value
        data = data[:56] + bytearray(page_size)
    if offset == 32 and value > 3:
        # Exercise page number limits independently of the commit's size field.
        struct.pack_into(">I", data, 36, 0)
        struct.pack_into(">I", data, 36 + 1048, 0xFFFFFFFE)
    struct.pack_into(">I", data, offset, value)
    _rechecksum(data, page_size)
    wal.write_bytes(data)
    with pytest.raises(ValueError):
        verify_wal(wal)


def test_absent_and_empty_wal_are_optional_and_silent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    wal = tmp_path / "optional.db-wal"
    verify_wal(wal)
    assert not wal.exists()
    wal.touch()
    verify_wal(wal)
    assert wal.read_bytes() == b""
    wal.write_bytes(b"synthetic invalid input")
    with pytest.raises(ValueError):
        verify_wal(wal)
    assert capsys.readouterr() == ("", "")


def test_non_regular_and_hard_linked_files_are_rejected_even_if_empty(tmp_path: Path) -> None:
    with pytest.raises((ValueError, OSError)):
        verify_wal(tmp_path)
    wal = tmp_path / "empty.db-wal"
    wal.touch()
    os.link(wal, tmp_path / "alias")
    with pytest.raises((ValueError, OSError)):
        verify_wal(wal)


def test_symbolic_links_and_linked_parents_are_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "real"
    directory.mkdir()
    wal = directory / "empty.db-wal"
    link = tmp_path / "link"
    parent = tmp_path / "linked-parent"
    try:
        link.symlink_to(wal)
        parent.symlink_to(directory, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating Windows symlinks requires permission")
        raise
    with pytest.raises((ValueError, OSError)):
        verify_wal(link)
    wal.touch()
    for path in (link, parent / wal.name):
        with pytest.raises((ValueError, OSError)):
            verify_wal(path)


def test_real_directory_redirect_with_valid_wal_is_refused(tmp_path: Path) -> None:
    """NTFS directory junctions are also reparse points, even without symlink permission."""
    root = tmp_path / "origin"
    data = root / "nested"
    data.mkdir(parents=True)
    wal = _capture(data)
    verify_wal(wal)
    original = wal.read_bytes()
    redirect = tmp_path / "redirect"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(root), str(redirect))
    else:
        redirect.symlink_to(root, target_is_directory=True)
    try:
        other = redirect / "nested" / wal.name
        assert os.path.samefile(wal, other)
        with pytest.raises((ValueError, OSError)):
            verify_wal(other)
    finally:
        if os.name == "nt":
            redirect.rmdir()
        else:
            redirect.unlink()
    assert wal.read_bytes() == original
