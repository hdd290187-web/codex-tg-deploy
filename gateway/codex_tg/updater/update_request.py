"""One fixed update request per local connection. The root entry point uses stdlib only.

The installed copy runs with /usr/bin/python3 -I -B -S and no application imports.
The client imports this module normally from the Gateway's own signed release.
"""
from __future__ import annotations

import json
import os
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path

SOCKET = Path("/run/codex-tg-update.sock")
HELPER = Path("/usr/local/bin/codex-tg-update-request")
ROOT = Path("/opt/codex-tg")
SYSTEMD = Path("/etc/systemd/system")
SOCKET_UNIT = "codex-tg-update-request.socket"
HANDLER_UNIT = "codex-tg-update-request@.service"
ACCOUNT = "codex-tg"
# Untrusted bytes are only lookup keys. None become program names, arguments or paths.
UNITS = {
    b"normal\n": "codex-tg-update@normal.service",
    b"gateway\n": "codex-tg-update@gateway.service",
    b"force\n": "codex-tg-update@force.service",
    b"codex\n": "codex-tg-update@codex.service",
    b"claude\n": "codex-tg-update@claude.service",
    b"all\n": "codex-tg-update@all.service",
}
PEER = struct.Struct("=iII")


def _account() -> tuple[int, int]:
    if sys.platform != "linux":
        raise PermissionError
    import grp
    import pwd

    account = pwd.getpwnam(ACCOUNT)
    if not account.pw_uid or not account.pw_gid or account.pw_gid != grp.getgrnam(ACCOUNT).gr_gid:
        raise PermissionError
    return account.pw_uid, account.pw_gid


def _peer(connection: socket.socket) -> tuple[int, int, int]:
    if connection.family != getattr(socket, "AF_UNIX", None) or connection.type != socket.SOCK_STREAM:
        raise PermissionError
    raw = connection.getsockopt(socket.SOL_SOCKET, getattr(socket, "SO_PEERCRED", -1), PEER.size)
    pid, uid, gid = PEER.unpack(raw)
    return pid, uid, gid


def _trusted_socket(gid: int) -> bool:
    directory = SOCKET.parent.lstat()
    entry = SOCKET.lstat()
    return (
        stat.S_ISDIR(directory.st_mode) and not directory.st_uid and not directory.st_mode & 0o022
        and stat.S_ISSOCK(entry.st_mode) and not entry.st_uid and entry.st_gid == gid
        and stat.S_IMODE(entry.st_mode) == 0o660 and entry.st_nlink == 1
    )


def _read_message(connection: socket.socket, limit: int, timeout: float) -> bytes:
    """Require EOF. A prefix, second line, incomplete write or slow stream never dispatches."""
    deadline = time.monotonic() + timeout
    data = b""
    while len(data) <= limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection.settimeout(remaining)
        fragment = connection.recv(limit + 1 - len(data))
        if not fragment:
            return data
        data += fragment
    raise ValueError("REQUEST_TOO_LONG")


def request_update(mode: str) -> int:
    """Return 0 only for a positive queue acknowledgement. Never retry a lost reply."""
    if sys.platform != "linux" or not isinstance(mode, str) or not mode.isascii():
        return 1
    message = mode.encode("ascii") + b"\n"
    if message not in UNITS:
        return 1
    try:
        uid, gid = _account()
        if (os.geteuid(), os.getegid()) != (uid, gid) or not _trusted_socket(gid):
            return 1
        with socket.socket(getattr(socket, "AF_UNIX", -1), socket.SOCK_STREAM) as connection:
            connection.settimeout(2)
            connection.connect(str(SOCKET))
            # SO_PEERCRED on the client reports the owner of the listening socket (PID 1).
            if _peer(connection) != (1, 0, 0):
                return 1
            connection.sendall(message)
            connection.shutdown(socket.SHUT_WR)
            return 0 if _read_message(connection, 3, 12) == b"OK\n" else 1
    except (OSError, KeyError, ValueError, AttributeError, struct.error):
        return 1


def _admin_file(path: Path, *, private: bool = False) -> None:
    for directory in path.parents:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise PermissionError
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1
            or info.st_mode & (0o077 if private else 0o022)):
        raise PermissionError


def _systemctl(*args: str) -> bytes:
    return subprocess.run(
        ["/usr/bin/systemctl", "--no-ask-password", "--no-pager", *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd="/", env={"PATH": "/usr/bin:/bin", "LANG": "C"}, timeout=3, check=True,
    ).stdout


def _authorize(pid: int) -> None:
    """Only a live Gateway main process, outside maintenance, on a signed installation."""
    if sys.platform != "linux":
        raise PermissionError
    import fcntl

    lock = ROOT / ".maintenance.lock"
    _admin_file(lock, private=True)
    with lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if any(os.path.lexists(ROOT / name) for name in ("pending.json", "failed-install.json")):
            raise PermissionError
        _admin_file(HELPER, private=True)
        for path in (HELPER.with_name("codex-tg-updater"), SYSTEMD / SOCKET_UNIT,
                     SYSTEMD / HANDLER_UNIT, SYSTEMD / "codex-tg-update@.service", SYSTEMD / "codex-tg.service",
                     Path("/etc/codex-tg-release.pub")):
            _admin_file(path)
        marker = ROOT / "installation.json"
        _admin_file(marker, private=True)
        if marker.stat().st_size > 4096:
            raise PermissionError
        receipt = json.loads(marker.read_bytes())
        if (not isinstance(receipt, dict) or receipt.get("source") is not False or receipt.get("uninstalled")
                or receipt.get("update_request") is not True):
            raise PermissionError
        current = ROOT / "current"
        target = current.resolve(strict=True)
        if not current.is_symlink() or current.lstat().st_uid or target.parent != ROOT / "releases":
            raise PermissionError
        for name in ("VERSION", ".venv/pyvenv.cfg", "codex_tg/updater/cli.py", "codex_tg/updater/workflows.py"):
            _admin_file(target / name)
        interpreter = target / ".venv/bin/python"
        # A normal Linux venv uses a symlink to the machine's Python executable.
        bin_dir = interpreter.parent.lstat()
        if (not stat.S_ISDIR(bin_dir.st_mode) or bin_dir.st_uid or bin_dir.st_mode & 0o022
                or interpreter.lstat().st_uid or interpreter.parent.resolve(strict=True) != interpreter.parent):
            raise PermissionError
        _admin_file(interpreter.resolve(strict=True))
        if (target / "VERSION").read_text("ascii").strip() != receipt.get("version"):
            raise PermissionError
        # Other processes sharing the service account (including child tools) cannot launch updates.
        main = _systemctl("show", "--value", "--property=MainPID", "codex-tg.service")
        if pid <= 1 or main.strip() != str(pid).encode("ascii"):
            raise PermissionError


def handle_connection(connection: socket.socket) -> bool:
    """Handle exactly one already-accepted connection from systemd. No retry or persistent queue."""
    accepted = False
    try:
        uid, gid = _account()
        pid, caller_uid, caller_gid = _peer(connection)
        if ((caller_uid, caller_gid) == (uid, gid) and pid > 1 and _trusted_socket(gid)
                and connection.getsockname() == str(SOCKET)):
            unit = UNITS.get(_read_message(connection, max(map(len, UNITS)), 3))
            if unit is not None:
                _authorize(pid)
                _systemctl("--no-block", "start", unit)
                accepted = True
    except (OSError, KeyError, ValueError, AttributeError, struct.error, subprocess.SubprocessError):
        pass
    try:
        connection.sendall(b"OK\n" if accepted else b"NO\n")
        connection.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    return accepted


def main() -> int:
    if (sys.platform != "linux" or os.geteuid() or os.getegid() or len(sys.argv) != 1
            or not sys.flags.isolated or not sys.flags.no_site or Path(__file__) != HELPER or Path.cwd() != Path("/")):
        return 1
    try:
        with socket.socket(fileno=0) as connection:
            handle_connection(connection)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
