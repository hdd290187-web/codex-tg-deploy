"""Real-systemd assertions for disposable guests. No tests here manipulate a host unit."""
from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

SOCKET = Path("/run/codex-tg-update.sock")
ROOT = Path("/opt/codex-tg")
UNITS = Path("/etc/systemd/system")
LISTENER = "codex-tg-update-request.socket"
HANDLER = "codex-tg-update-request@.service"
SERVICE = "codex-tg.service"
UPDATE = "codex-tg-update@normal.service"
HELPER = Path("/usr/local/bin/codex-tg-update-request")
STATUS = ROOT / "data/update-status.json"


def require_guest() -> None:
    if (sys.platform != "linux" or os.geteuid() or os.environ.get("MATRIX_ISOLATED") != "1"
            or os.environ.get("MATRIX_REAL_SYSTEMD") != "1" or Path("/proc/1/comm").read_text().strip() != "systemd"
            or not Path("/matrix-data/fixtures/candidate").is_file() or not Path("/matrix-src/gateway").is_dir()):
        raise SystemExit("Real-systemd checks require an isolated disposable guest")


def systemctl(*args: str) -> str:
    return subprocess.check_output(["/usr/bin/systemctl", "--no-pager", *args], text=True, timeout=15).strip()


def journal(*units: str) -> list[dict[str, Any]]:
    selectors = [arg for unit in units for arg in ("-u", unit)]
    subprocess.run(["journalctl", "--sync"], check=True, timeout=30)
    lines = subprocess.check_output(["journalctl", "-b", "--no-pager", "--all", "-o", "json", *selectors], timeout=30)
    return [json.loads(line) for line in lines.splitlines() if line]


def check_redaction(rows: list[dict[str, Any]], secrets: Iterable[str]) -> None:
    if not rows:
        raise AssertionError("No journal evidence for the service")
    needles = [value for value in secrets if len(value) >= 8]
    if not needles:
        raise AssertionError("Missing synthetic journal canaries")
    def inspect(value: object) -> None:
        if isinstance(value, list):
            if not all(type(item) is int and 0 <= item <= 255 for item in value):
                for item in value:  # Repeated fields in journalctl JSON can be arrays.
                    inspect(item)
                return
            value = bytes(value).decode(errors="replace")
        if isinstance(value, str) and (any(secret in value for secret in needles)
                or re.search(r"\d{5,16}:[a-zA-Z0-9_-]{20,}|matrix-(?:claim|install)-secret-[a-f0-9]+|sk-[\w.-]{12,}", value)):
            raise AssertionError("Synthetic secret leaked to the service journal")

    for row in rows:
        for value in row.values():
            inspect(value)


def journal_secrets() -> None:
    fixtures = Path("/matrix-data/fixtures")
    secrets = [json.loads((fixtures / "metadata.json").read_bytes())["telegram_bot_token"],
               "matrix-synthetic-official", "matrix-rebound-synthetic-only", "matrix-synthetic-v320", "tvly-legacy-12345", "https://sub.example.com/secret",
               "private-legacy-canary", "preserved-oauth-token", "owner-only-matrix-v320"]
    env = Path("/etc/codex-tg.env")
    if env.is_file():
        for line in env.read_text().splitlines():
            key, _, raw = line.partition("=")
            if key.endswith(("_KEY", "_TOKEN")) and not key.endswith("PUBLIC_KEY"):
                secrets.extend(shlex.split(raw))
    state = Path("/tmp/matrix-center-state/state.json")
    if state.exists():
        for dep in json.loads(state.read_bytes())["deployments"].values():
            secrets.extend(str(dep.get(key) or "") for key in ("installation_token", "claim_token"))
    rows = journal(SERVICE, LISTENER, "codex-tg-update-request@*.service", "codex-tg-update@*.service")
    check_redaction(rows, secrets)
    print(f"Verified {len(rows)} real systemd journal records without disclosing messages")


def check_listener() -> None:
    import grp

    assert systemctl("is-active", LISTENER) == "active"
    assert systemctl("is-enabled", LISTENER) == "enabled"
    info = SOCKET.lstat()
    assert stat.S_ISSOCK(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o660
    assert info.st_gid == grp.getgrnam("codex-tg").gr_gid and info.st_nlink == 1
    for path in (UNITS / LISTENER, UNITS / HANDLER, HELPER):
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode) and not info.st_uid and info.st_nlink == 1
        assert stat.S_IMODE(info.st_mode) == (0o700 if path == HELPER else 0o644)
    assert (UNITS / (SERVICE + ".wants") / LISTENER).resolve(strict=True) == UNITS / LISTENER
    assert systemctl("show", "--property=User", "--value", UPDATE) == "root"
    assert systemctl("show", "--property=User", "--value", SERVICE) == "codex-tg"
    assert HELPER.read_bytes() == (ROOT / "current/codex_tg/updater/update_request.py").read_bytes()
    print("Verified signed listener, root helper, and separate service accounts")


def telegram(action: str = "") -> dict[str, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", int(os.environ.get("MATRIX_CENTER_PORT", "18080")), timeout=5)
    try:
        if action:
            conn.request("POST", "/_matrix/telegram/update", json.dumps({"action": action}), {"Content-Type": "application/json"})
        else:
            conn.request("GET", "/_matrix/telegram/calls")
        response = conn.getresponse()
        assert response.status == 200
        return dict(json.loads(response.read()))
    finally:
        conn.close()


def wait_for(description: str, check: Callable[[], bool], seconds: int = 90) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.5)
    summary = telegram()
    raise SystemExit(f"Timed out waiting for {description}. Telegram method counts {summary['counts']}, "
                     f"signed manifest requests {summary['latest_signatures']}")


def exercise_broker(expected: str) -> None:
    check_listener()
    assert not STATUS.exists()
    # The service group alone must not confer the ability to launch updates.
    for user in ("nobody", "codex-tg"):
        subprocess.run(["setpriv", f"--reuid={user}", "--init-groups", "--regid=" + ("nogroup" if user == "nobody" else user),
                        "/usr/bin/python3", "-I", "-B", "-c", _PEER_TEST, user], check=True, timeout=30, cwd="/")
    assert not STATUS.exists()
    before = telegram()["latest_signatures"]
    telegram("request")
    wait_for("owner confirmation button", lambda: telegram()["confirmation_ready"])
    assert telegram()["latest_signatures"] == before and not STATUS.exists()
    telegram("confirm")
    wait_for("verified systemd dispatch", lambda: STATUS.is_file() and json.loads(STATUS.read_bytes()).get("state") in {"FAILED", "SUCCESS"})
    report = json.loads(STATUS.read_bytes())
    assert report["mode"] == "normal" and report["state"] == expected
    if expected == "FAILED":
        assert "signature verification failed" in report["detail"]
    assert telegram()["callback_alerts"].get("matrix-confirm") is False
    # The Gateway reserves the first 15 s after a request for updater startup.
    wait_for("end of the startup reservation", lambda: time.time() - report["updated_at"] > 16 and
             systemctl("show", "--value", "--property=ActiveState", UPDATE) in {"inactive", "failed"})
    telegram("replay")
    wait_for("rejection of a consumed button", lambda: telegram()["callback_alerts"].get("matrix-replay") is True)
    assert telegram()["latest_signatures"] == before + 1 and json.loads(STATUS.read_bytes())["id"] == report["id"]
    entries = [row for row in journal(UPDATE) if row.get("_SYSTEMD_UNIT") == UPDATE and row.get("_UID") == "0"]
    assert entries and len({row.get("_SYSTEMD_INVOCATION_ID") for row in entries}) == 1
    print(f"Owner confirmed once, rejected sibling UID process and replay, root updater returned {expected}")


_PEER_TEST = '''
import os, socket, sys
for name in ('/usr/local/bin/codex-tg-update-request', '/etc/systemd/system/codex-tg-update-request.socket',
             '/etc/systemd/system/codex-tg-update-request@.service', '/opt/codex-tg/installation.json'):
    assert not os.access(name, os.W_OK)
assert not os.access('/usr/local/bin/codex-tg-update-request', os.R_OK | os.X_OK)
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(15)
    try:
        sock.connect('/run/codex-tg-update.sock')
    except PermissionError:
        assert sys.argv[1] == 'nobody'
    else:
        assert sys.argv[1] == 'codex-tg'
        sock.sendall(b'normal\\n')
        sock.shutdown(socket.SHUT_WR)
        assert sock.makefile('rb').read(8) == b'NO\\n'
'''


if __name__ == "__main__":
    require_guest()
    actions: dict[str, Callable[[], None]] = {"journal": journal_secrets, "listener": check_listener,
               "request": lambda: exercise_broker("SUCCESS"), "tamper": lambda: exercise_broker("FAILED")}
    actions[sys.argv[1]]()
