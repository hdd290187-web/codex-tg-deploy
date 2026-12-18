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
from typing import Any

FIXTURES = Path("/matrix-data/fixtures")
SOURCE = Path("/matrix-src/installer/self_host.py")
DB = Path("/opt/codex-tg/data/gateway.db")
ENV_FILE = Path("/etc/codex-tg.env")
ENGLISH = SOURCE.parents[1] / "gateway/codex_tg/locales/en.json"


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


def fixture_request(port: int, endpoint: str, body: dict[str, str] | None = None) -> dict[str, Any]:
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as client:
        route = "/_matrix/telegram/" + endpoint
        if body is None:
            client.request("GET", route)
        else:
            client.request("POST", route, json.dumps(body), {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError("Local binding fixture refused the request")
        result = json.loads(response.read(65536))
        if not isinstance(result, dict) or (body is not None and result.get("ok") is not True):
            raise RuntimeError("Invalid binding fixture response")
        return result


def submit_challenge(port: int, challenge: bytes) -> None:
    fixture_request(port, "binding", {"challenge": challenge.decode("ascii")})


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


def restart_observed(summary: dict[str, Any], expected_reply: str) -> bool:
    if summary["first_offset"] is None:
        return False
    if summary["first_offset"] != 504 or summary["wrong_offset"]:
        raise RuntimeError("Expected first restart poll at 504 and only 505 thereafter")
    if summary["deliveries"] != 1:
        raise RuntimeError("Expected exactly one delivery of update 504")
    # The gateway can also send a startup notification. Only count the new /queue reply.
    replies = [msg for msg in summary["send_messages"] if msg["text"] == expected_reply]
    if len(replies) > 1 or any(str(msg["chat_id"]) != "10001" for msg in replies):
        raise RuntimeError("Duplicate or misdirected /queue reply")
    return summary["acknowledged"] is True and len(replies) == 1


def inbox_ready(db: sqlite3.Connection, *, restart: bool) -> bool:
    expected = [503, 504] if restart else [503]
    rows = db.execute("SELECT update_id,state FROM inbound_updates ORDER BY update_id").fetchall()
    if [uid for uid, _ in rows] != expected[:len(rows)] or (restart and rows[:1] != [(503, "DONE")]):
        raise RuntimeError("Unexpected inbox history or binding replay")
    if any(state not in {"RECEIVED", "PROCESSING", "DONE"} for _, state in rows):
        raise RuntimeError("Post-binding command failed")
    if db.execute("SELECT count(*) FROM tasks").fetchone() != (0,):
        raise RuntimeError("An unsolicited task was submitted")
    if rows != [(uid, "DONE") for uid in expected]:
        return False
    if db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone() != (str(expected[-1] + 1),):
        raise RuntimeError("Polling cursor not persisted")
    return True


def verify_result(port: int, *, restart: bool = False) -> None:
    settings = dict(shlex.split(line)[0].split("=", 1) for line in ENV_FILE.read_text().splitlines())
    if (settings["ALLOWED_USER_ID"] != "10001" or settings["ALLOWED_CHAT_ID"] != "10001"
            or settings["CODEX_TG_AUTH"] != "login" or settings["CODEX_TG_ENABLE_CLAUDE"] != "0"
            or settings.get("CODEX_TG_API_KEY")):
        raise RuntimeError("Unexpected owner, engine or auth mode")
    reply = json.loads(ENGLISH.read_bytes())["queue.empty"] if restart else ""
    deadline = time.monotonic() + 90
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
        while time.monotonic() < deadline:
            # The poller commits the cursor before the dispatcher sends its reply.
            # Acknowledgement and dispatch can complete in either order.
            done = inbox_ready(db, restart=restart)
            observed = not restart or restart_observed(fixture_request(port, "binding-restart"), reply)
            if done and observed:
                if restart:
                    print("Verified first restart poll 504, one /queue reply, DONE 503+504 and cursor/poll 505")
                else:
                    print("Verified interactive login mode, hidden token, private owner, /status and no pre-binding replay")
                return
            time.sleep(0.25)
    raise RuntimeError("Timed out waiting for /queue and offset 505" if restart else "Timed out waiting for /status")


def main(args: list[str]) -> None:
    port = require_isolated_gateway()
    if not args:
        interactive_install(port)
        verify_result(port)
    elif args == ["--arm-restart"]:
        # Do not open the stopped service's SQLite WAL as root between processes.
        fixture_request(port, "binding-restart", {})
    elif args == ["--verify-restart"]:
        verify_result(port, restart=True)
    else:
        raise SystemExit("Unknown scenario check")


if __name__ == "__main__":
    main(sys.argv[1:])
