"""Exercise the normal, interactive first-run flow inside disposable matrix guests."""
from __future__ import annotations

import http.client
import json
import os
import re
import select
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

FIXTURES = Path("/matrix-data/fixtures")
SOURCE = Path("/matrix-src/installer/self_host.py")
DB = Path("/opt/codex-tg/data/gateway.db")


def require_isolated_gateway() -> int:
    origin = os.environ.get("CODEX_TG_TELEGRAM_API_BASE", "")
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", origin)
    if (sys.platform != "linux" or os.geteuid() or os.environ.get("MATRIX_ISOLATED") != "1"
            or os.environ.get("MATRIX_SCENARIO") != "H" or not match or not 1 <= int(match[1]) <= 65535
            or os.environ.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS") != "1"
            or not (FIXTURES / "candidate").is_file() or not SOURCE.is_file()
            or not (Path("/.dockerenv").is_file() or (os.environ.get("MATRIX_REAL_SYSTEMD") == "1"
                    and Path("/proc/1/comm").read_text().strip() == "systemd"))):
        raise SystemExit("Interactive setup requires the disposable H fixture with a loopback Bot API")
    return int(match[1])


def submit_challenge(port: int, challenge: bytes) -> None:
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        client.request("POST", "/_matrix/telegram/binding", json.dumps({"challenge": challenge.decode("ascii")}),
                     {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200 or json.loads(response.read(512)).get("ok") is not True:
            raise RuntimeError("Local binding fixture refused the request")


def read_challenge(transcript: bytes) -> bytes | None:
    # A PTY read may end mid-command. Wait for a delimiter outside the URL-safe alphabet.
    match = re.search(rb"/start ([A-Za-z0-9_-]{24})(?=[^A-Za-z0-9_-])", transcript)
    return match[1] if match else None


def interactive_install(port: int) -> None:
    import pty

    if DB.exists() or Path("/etc/codex-tg.env").exists() or Path("/opt/codex-tg").exists():
        raise SystemExit("An empty disposable system is required")
    token = json.loads((FIXTURES / "claim-template.json").read_bytes())["telegram_bot_token"].encode("ascii")
    master, slave = pty.openpty()
    try:
        with subprocess.Popen([sys.executable, "-I", str(SOURCE), "install"], cwd="/", stdin=slave, stdout=slave,
                              stderr=slave, start_new_session=True) as proc:
            transcript = b""
            sent = bound = False
            deadline = time.monotonic() + 900
            try:
                while True:
                    if time.monotonic() > deadline or len(transcript) > 64 * 1024:
                        raise RuntimeError("Unexpected installer output size or timeout")
                    if select.select([master], [], [], 0.25)[0]:
                        transcript += os.read(master, 4096)
                    elif proc.poll() is not None:
                        break
                    if not sent and b"(hidden):" in transcript:
                        os.write(master, token + b"\n")
                        sent = True
                    if sent and not bound:
                        challenge = read_challenge(transcript)
                        if challenge:
                            submit_challenge(port, challenge)
                            bound = True
                if token in transcript:
                    raise RuntimeError("A synthetic credential was echoed by the terminal")
                if not sent or not bound or proc.returncode or b"CODEX_TG_SELFTEST_OK" not in transcript:
                    # Never print the terminal transcript. It contains the one-use challenge.
                    reasons = re.findall(rb"Operation failed \(([A-Za-z0-9_]{1,64})\)", transcript)
                    codes = [code.decode("ascii") for code in reasons]
                    raise RuntimeError(f"Interactive install failed, exit={proc.returncode} sent={sent} bound={bound} codes={codes}")
            finally:
                if proc.poll() is None:
                    proc.terminate()
    finally:
        os.close(slave)
        os.close(master)


def verify_result() -> None:
    settings = dict(shlex.split(line)[0].split("=", 1) for line in Path("/etc/codex-tg.env").read_text().splitlines())
    if (settings["ALLOWED_USER_ID"] != "10001" or settings["ALLOWED_CHAT_ID"] != "10001"
            or settings["CODEX_TG_AUTH"] != "login" or settings["CODEX_TG_ENABLE_CLAUDE"] != "0"
            or settings.get("CODEX_TG_API_KEY")):
        raise RuntimeError("Unexpected owner, engine or auth mode")
    deadline = time.monotonic() + 90
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
        while time.monotonic() < deadline:
            rows = db.execute("SELECT update_id,state FROM inbound_updates ORDER BY update_id").fetchall()
            if any(row[0] <= 502 for row in rows):
                raise RuntimeError("An update preceding or containing the binding challenge reached the inbox")
            if rows == [(503, "DONE")]:
                if db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone() != ("504",):
                    raise RuntimeError("Polling cursor not persisted")
                if db.execute("SELECT count(*) FROM tasks").fetchone() != (0,):
                    raise RuntimeError("An unsolicited task was submitted")
                print("Verified interactive login mode, hidden token, private owner, /status and no pre-binding replay")
                return
            time.sleep(0.25)
    raise RuntimeError("The first post-binding status command was not processed")


if __name__ == "__main__":
    fixture_port = require_isolated_gateway()
    if not sys.argv[1:]:
        interactive_install(fixture_port)
    elif sys.argv[1:] != ["--verify-restart"]:
        raise SystemExit("Unknown scenario check")
    verify_result()
