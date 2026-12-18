"""The broker protocol runs against synthetic sockets and identities only."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from codex_tg.router._ops_actions import VALID_UPDATE_MODES
from codex_tg.updater import update_request as request
from codex_tg.updater.io_ops import switch_symlink
from codex_tg.updater.models import SUPPORTED_UPDATE_MODES


class Connection:
    def __init__(self, *chunks: bytes, credentials: tuple[int, int, int] = (431, 91, 92)) -> None:
        self.family = getattr(socket, "AF_UNIX", 1)
        self.type = socket.SOCK_STREAM
        self.credentials = credentials
        self.chunks = list(chunks)
        self.writes: list[bytes] = []
        self.shutdowns: list[int] = []

    def as_socket(self) -> socket.socket:
        # Test-only structural double. It never opens a real socket on the host.
        return cast(socket.socket, self)

    def getsockopt(self, _level: int, _key: int, size: int) -> bytes:
        assert size == request.PEER.size
        return request.PEER.pack(*self.credentials)

    def settimeout(self, seconds: float) -> None:
        assert 0 < seconds <= 12

    def shutdown(self, direction: int) -> None:
        self.shutdowns.append(direction)

    def sendall(self, data: bytes) -> None:
        self.writes.append(data)

    def recv(self, size: int) -> bytes:
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if len(chunk) > size:
            self.chunks.insert(0, chunk[size:])
        return chunk[:size]

    def getsockname(self) -> str:
        return str(request.SOCKET)

    def connect(self, name: str) -> None:
        assert name == str(request.SOCKET)

    def __enter__(self) -> Connection:
        return self

    def __exit__(self, *_args: Any) -> None:
        pass


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    monkeypatch.setattr(request, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(request, "os", SimpleNamespace(geteuid=lambda: 91, getegid=lambda: 92, path=os.path))
    monkeypatch.setattr(request, "_trusted_socket", lambda gid: gid == 92)
    monkeypatch.setattr(socket, "AF_UNIX", getattr(socket, "AF_UNIX", 1), raising=False)
    monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=91, pw_gid=92)))
    monkeypatch.setitem(sys.modules, "grp", SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=92)))
    calls: list[tuple[str, ...]] = []

    def run(*args: str) -> bytes:
        calls.append(args)
        return b"431\n" if args[0] == "show" else b""

    monkeypatch.setattr(request, "_systemctl", run)
    return calls


@pytest.fixture
def installed(tmp_path: Path, broker: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "app"
    target = root / "releases/4.0.0"
    target.mkdir(parents=True)
    (target / "VERSION").write_bytes(b"4.0.0\n")
    (target / ".venv/bin").mkdir(parents=True)
    (target / ".venv/bin/python").touch()
    switch_symlink(root / "current", target)
    (root / ".maintenance.lock").touch()
    (root / "installation.json").write_bytes(b'{"version":"4.0.0","source":false,"update_request":true}')
    monkeypatch.setattr(request, "ROOT", root)
    monkeypatch.setattr(request, "_admin_file", lambda *_args, **_kwargs: None)
    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(LOCK_SH=1, LOCK_NB=4, flock=lambda *_: None))
    # Unprivileged Windows test runners may have created a junction instead of a symlink.
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == root / "current" or original(path))
    original_stat = Path.lstat
    def controlled(path: Path) -> os.stat_result:
        if path in (root / "current", target / ".venv/bin/python"):
            return cast(os.stat_result, SimpleNamespace(st_uid=0))
        if path == target / ".venv/bin":
            return cast(os.stat_result, SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0))
        return original_stat(path)
    monkeypatch.setattr(Path, "lstat", controlled)
    return root


@pytest.mark.parametrize("mode", sorted(SUPPORTED_UPDATE_MODES))
def test_only_fixed_units_are_queued_once_under_a_trusted_process(
    installed: Path, broker: list[tuple[str, ...]], mode: str,
) -> None:
    assert SUPPORTED_UPDATE_MODES == VALID_UPDATE_MODES == {key.decode().strip() for key in request.UNITS}
    msg = mode.encode()
    peer = Connection(msg[:1], msg[1:], b"\n")
    assert request.handle_connection(peer.as_socket())
    assert broker == [("show", "--value", "--property=MainPID", "codex-tg.service"),
                      ("--no-block", "start", f"codex-tg-update@{mode}.service")]
    assert peer.writes == [b"OK\n"] and peer.shutdowns == [socket.SHUT_WR]


@pytest.mark.parametrize("attempt", [b"", b"normal", b"normal\r\n", b"normal\n\n", b"all\nall\n", b"all\n\x00", b"force ",
                                      b"--help\n", b"ALL\n", b"./foo\n", b"all;id\n", b"\xff\n", b"x" * 4096])
def test_unknown_partial_extra_and_non_ascii_frames_do_not_enter_authorization(
    broker: list[tuple[str, ...]], attempt: bytes,
) -> None:
    peer = Connection(attempt)
    assert not request.handle_connection(peer.as_socket())
    assert peer.writes == [b"NO\n"] and not broker


@pytest.mark.parametrize("credentials", [(1, 91, 92), (431, 0, 0), (431, 91, 93), (432, 91, 92), (0, 91, 92)])
def test_root_wrong_group_and_sibling_service_process_cannot_launch(
    installed: Path, broker: list[tuple[str, ...]], credentials: tuple[int, int, int],
) -> None:
    peer = Connection(b"all\n", credentials=credentials)
    assert not request.handle_connection(peer.as_socket()) and peer.writes == [b"NO\n"]
    assert not [args for args in broker if "start" in args]


@pytest.mark.parametrize("marker", ["pending.json", "failed-install.json"])
def test_pending_work_is_never_interrupted(installed: Path, broker: list[tuple[str, ...]], marker: str) -> None:
    (installed / marker).touch()
    assert not request.handle_connection(Connection(b"force\n").as_socket()) and not broker


@pytest.mark.parametrize("receipt", [{}, {"uninstalled": True}, {"source": True}, {"version": "4.0.1"},
                                      {"update_request": False}, {"update_request": 1}])
def test_signed_receipt_must_enable_the_same_generation(installed: Path, broker: list[tuple[str, ...]], receipt: dict[str, Any]) -> None:
    marker = installed / "installation.json"
    marker.write_text(json.dumps({**json.loads(marker.read_bytes()), **receipt}) if receipt else "{}", encoding="utf-8")
    assert not request.handle_connection(Connection(b"normal\n").as_socket()) and not broker


def test_no_ack_on_lock_failure_or_rejected_systemctl(installed: Path, broker: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch) -> None:
    for attribute, module, error in (("flock", sys.modules["fcntl"], BlockingIOError()),
                                     ("_systemctl", request, subprocess.TimeoutExpired("systemctl", 3))):
        with monkeypatch.context() as patch:
            patch.setattr(module, attribute, lambda *_args, error=error: (_ for _ in ()).throw(error))
            peer = Connection(b"normal\n")
            assert not request.handle_connection(peer.as_socket()) and peer.writes == [b"NO\n"]
    assert not broker


def test_malformed_stream_time_and_reply_loss_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter((1, 2, 5))
    monkeypatch.setattr(request, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(TimeoutError):
        request._read_message(Connection(b"c", b"odex\n").as_socket(), 8, 3)
    wrong = Connection()
    wrong.type = socket.SOCK_DGRAM
    with pytest.raises(PermissionError):
        request._peer(wrong.as_socket())


@pytest.mark.parametrize(("ack", "pid", "result"), [(b"OK\n", 1, 0), (b"OK\n", 20, 1), (b"NO\n", 1, 1),
                                                     (b"", 1, 1), (b"OK", 1, 1), (b"OK\nOK\n", 1, 1)])
def test_client_only_trusts_pid_one_and_complete_ack_without_retries(
    broker: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, ack: bytes, pid: int, result: int,
) -> None:
    conn = Connection(ack, credentials=(pid, 0, 0))
    monkeypatch.setattr(socket, "socket", lambda *_: conn)
    assert request.request_update("normal") == result
    assert conn.writes == ([b"normal\n"] if pid == 1 else [])
    assert not broker


def test_no_client_fallback_to_systemctl_when_not_supported(broker: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch) -> None:
    for value in ("normal\n", " ALL", "x", "异常"):
        assert request.request_update(value) != 0
    monkeypatch.setattr("codex_tg.updater.update_request.os.geteuid", lambda: 0)
    assert request.request_update("all") != 0
    monkeypatch.setattr("codex_tg.updater.update_request.os.geteuid", lambda: 91)
    monkeypatch.setattr(socket, "socket", lambda *_: (_ for _ in ()).throw(FileNotFoundError()))
    assert request.request_update("all") != 0 and not broker


def test_systemctl_arguments_and_environment_are_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> Any:
        seen.append(command)
        assert kwargs["cwd"] == "/" and kwargs["env"] == {"PATH": "/usr/bin:/bin", "LANG": "C"}
        assert kwargs["timeout"] == 3 and "shell" not in kwargs and kwargs["check"]
        assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["stderr"] == subprocess.DEVNULL
        return SimpleNamespace(stdout=b"ok")

    monkeypatch.setattr(subprocess, "run", fake_run)
    request._systemctl("--no-block", "start", request.UNITS[b"all\n"])
    assert seen == [["/usr/bin/systemctl", "--no-ask-password", "--no-pager", "--no-block", "start", "codex-tg-update@all.service"]]


def test_owner_type_hardlinks_parent_and_socket_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "request.sock"
    monkeypatch.setattr(request, "SOCKET", path)
    directory = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
    file = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=0, st_gid=92, st_nlink=1)
    monkeypatch.setattr(type(tmp_path), "lstat", lambda obj: file if obj == path else directory)
    assert request._trusted_socket(92)
    for attr, invalid in (("st_uid", 91), ("st_gid", 93), ("st_nlink", 2), ("st_mode", stat.S_IFREG | 0o660),
                          ("st_mode", stat.S_IFSOCK | 0o666)):
        with monkeypatch.context() as patch:
            patch.setattr(file, attr, invalid)
            assert not request._trusted_socket(92)
    file.st_mode = stat.S_IFREG | 0o600
    request._admin_file(path, private=True)
    file.st_mode |= 0o040
    with pytest.raises(PermissionError):
        request._admin_file(path, private=True)
    directory.st_mode |= 0o002
    with pytest.raises(PermissionError):
        request._admin_file(path)


def test_standalone_units_use_only_read_only_root_code_and_never_run_a_daemon() -> None:
    gateway = Path(__file__).resolve().parents[2] / "gateway"
    listener = (gateway / "systemd" / request.SOCKET_UNIT).read_text(encoding="utf8")
    handler = (gateway / "systemd" / request.HANDLER_UNIT).read_text(encoding="utf8")
    assert all(line in listener.splitlines() for line in ["Accept=yes", "SocketUser=root", "SocketGroup=codex-tg",
        "SocketMode=0660", "PartOf=codex-tg.service", "WantedBy=codex-tg.service", "MaxConnections=1", "RemoveOnStop=yes"])
    assert all(line in handler.splitlines() for line in ["User=root", "StandardInput=socket", "WorkingDirectory=/",
        "NoNewPrivileges=yes", "CapabilityBoundingSet=", "RestrictAddressFamilies=AF_UNIX", "ProtectSystem=strict",
        "ExecStart=/usr/bin/python3 -I -B -S /usr/local/bin/codex-tg-update-request"])
    assert "EnvironmentFile=" not in handler and "%i" not in handler and "Restart=" not in handler
    assert not any(word in handler.lower() for word in ("sudo", "polkit", "/bin/sh"))


@pytest.mark.parametrize(("name", "uid", "mode"), [
    ("bin", 91, stat.S_IFDIR | 0o755), ("bin", 0, stat.S_IFDIR | 0o775),
    ("bin", 0, stat.S_IFLNK | 0o777), ("bin/python", 91, stat.S_IFLNK | 0o777),
])
def test_interpreter_link_and_parent_must_be_managed(
    installed: Path, broker: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, name: str, uid: int, mode: int,
) -> None:
    path = installed / "releases/4.0.0/.venv" / name
    original = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda obj: SimpleNamespace(st_mode=mode, st_uid=uid) if obj == path else original(obj))
    peer = Connection(b"normal\n")
    assert not request.handle_connection(peer.as_socket()) and peer.writes == [b"NO\n"] and not broker
