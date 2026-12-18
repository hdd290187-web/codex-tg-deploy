"""Read the stopped Gateway queue as the service user before increasing privileges."""
from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
import sys
from pathlib import Path

# Exit 1 may also mean the interpreter could not initialize.
BUSY_EXIT = 23

_PENDING = (
    "SELECT 1 FROM tasks WHERE status IN ('RECEIVING','QUEUED','RUNNING','STOPPING') LIMIT 1",
    "SELECT 1 FROM inbound_updates WHERE state IN ('RECEIVED','PROCESSING') LIMIT 1",
    "SELECT 1 FROM upload_batches WHERE state IN ('OPEN','ERROR','SUBMIT','SUBMITTING') LIMIT 1",
    "SELECT 1 FROM artifacts WHERE status='SENDING' LIMIT 1",
    "SELECT 1 FROM goals WHERE status='active' LIMIT 1",
)


def pending(database: Path) -> bool:
    info = database.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or database.resolve() != database:
        raise ValueError("Unsafe database")
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return any(db.execute(query).fetchone() is not None for query in _PENDING)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or (hasattr(os, "geteuid") and os.geteuid() == 0):
        return 2
    try:
        return BUSY_EXIT if pending(Path(argv[0])) else 0
    except (OSError, ValueError, sqlite3.Error):
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
