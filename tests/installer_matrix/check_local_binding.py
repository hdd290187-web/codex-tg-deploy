"""Exercise hidden local input in scenario G of the disposable Linux matrix only."""

from __future__ import annotations

import json
import os
import select
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from systemd_checks import ROOT, SERVICE, check_redaction, journal, require_guest, systemctl

ORIGINAL = "matrix-synthetic-official"
REPLACEMENT = "matrix-rebound-synthetic-only"
DESTINATION = "https://api.openai.com/v1"


def change_in_private_terminal() -> None:
    import pty

    command = [
        str(ROOT / "current/.venv/bin/python"),
        "-IB",
        "-X",
        "utf8",
        str(ROOT / "current/codex_tg/updater/local_credentials.py"),
        "codex",
        "api",
        "--locale",
        "en",
    ]
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            command,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd="/",
            user="codex-tg",
            group="codex-tg",
            extra_groups=(),
            start_new_session=True,
            env={"LANG": "C.UTF-8", "HOME": "/var/lib/codex-tg", "PATH": "/usr/bin:/bin"},
        ) as proc:
            transcript = b""
            deadline = time.monotonic() + 60
            try:
                for prompt, response in [
                    (b"to confirm:", b"codex"),
                    (b"(hidden):", REPLACEMENT.encode()),
                    (b"No model request was made.", None),
                ]:
                    while prompt not in transcript:
                        if time.monotonic() >= deadline or len(transcript) > 4096:
                            raise RuntimeError("Local prompt did not complete")
                        if select.select([master], [], [], 0.25)[0]:
                            transcript += os.read(master, 2048)
                        elif proc.poll() is not None:
                            raise RuntimeError(f"Local binding stopped early, exit {proc.returncode}")
                    if response is not None:
                        os.write(master, response + b"\n")
                if proc.wait(timeout=15) or DESTINATION.encode() not in transcript:
                    raise RuntimeError("Failed to confirm official destination")
                if REPLACEMENT.encode() in transcript or ORIGINAL.encode() in transcript:
                    raise RuntimeError("Synthetic key appeared in terminal output")
            finally:
                if proc.poll() is None:
                    proc.terminate()
    finally:
        os.close(slave)
        os.close(master)


def main() -> None:
    require_guest()
    if (
        os.environ.get("MATRIX_SCENARIO") != "G"
        or not Path("/tmp/matrix-local.json").is_file()
        or not os.environ.get("CODEX_TG_TELEGRAM_API_BASE", "").startswith("http://127.0.0.1:")
        or sys.argv[1:] not in ([], ["--verify-restart"])
    ):
        raise SystemExit("Requires the matrix G loopback fixture")
    after = bool(sys.argv[1:])
    expected = "active" if after else "inactive"
    if systemctl("show", SERVICE, "--property=ActiveState", "--value") != expected:
        raise RuntimeError("Unexpected service state")
    path = ROOT / "data/credentials.json"
    store = json.loads(path.read_bytes())
    if not after:
        if store["versions"][store["active"]["codex"]]["api_key"] != ORIGINAL:
            raise RuntimeError("Refusing to edit a non-fixture vault")
        change_in_private_terminal()
        store = json.loads(path.read_bytes())
    current = store["versions"][store["active"]["codex"]]
    assert current["base_url"] == DESTINATION and current["api_key"] == REPLACEMENT
    assert any(record.get("api_key") == ORIGINAL for record in store["versions"].values())
    assert path.stat().st_mode & 0o077 == 0
    with sqlite3.connect(f"file:{ROOT}/data/gateway.db?mode=ro", uri=True) as db:
        assert db.execute("SELECT value FROM meta WHERE key='endpoint_state:codex'").fetchone()[0] == "UNTESTED"
    check_redaction(journal(SERVICE), [ORIGINAL, REPLACEMENT])
    print("Local binding persisted across restart" if after else "Verified hidden input, previous revision and journal")


if __name__ == "__main__":
    main()
