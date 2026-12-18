"""Install and check a real service, only inside an isolated disposable Linux VM."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import select
import socket
import stat
import subprocess
import sys
import time
import traceback
from contextlib import closing
from importlib.metadata import distributions
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from . import api, check, run, wheels
    from .installed_api import CONTROL
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from offline_flow import api, check, run, wheels
    from offline_flow.installed_api import CONTROL

SOURCE = Path("/srv/codex-tg-test")
CONSENT = Path("/run/codex-tg-disposable")
SERVICE = "codex-tg.service"
UNIT = Path("/etc/systemd/system") / SERVICE
DROP_IN = Path("/run/systemd/system/codex-tg.service.d/90-offline-test.conf")
ROOT = Path("/opt/codex-tg")
CURRENT = ROOT / "current"
HOME = Path("/var/lib/codex-tg")
WORKSPACE = HOME / "workspaces"
DATABASE = ROOT / "data/gateway.db"
SELF_NET = Path("/proc/self/ns/net")
ORIGIN = "http://127.0.0.1:18765"
PYTHON = "/usr/bin/python3"


class Rejected(Exception):
    def __init__(self, code: int, reason: str):
        self.code, self.reason = code, reason


def require(ok: bool, code: int, reason: str) -> None:
    if not ok:
        raise Rejected(code, reason)


def fixed_settings(settings: object) -> bool:
    return settings == {"telegram_bot_token": api.BOT, "owner_id": api.OWNER, "model": api.MODEL,
                        "api_key": api.KEY, "base_url": ORIGIN + "/v1"}


def unprivileged(status: str, uid: int, gid: int) -> bool:
    fields = {key: value.split() for line in status.splitlines() for key, _, value in [line.partition(":")]}
    return (uid > 0 and gid > 0 and fields.get("Uid") == [str(uid)] * 4 and fields.get("Gid") == [str(gid)] * 4
            and "Groups" in fields and set(fields["Groups"]) <= {str(gid)} and fields.get("NoNewPrivs") == ["1"]
            and all(int(fields.get(name, ["1"])[0], 16) == 0 for name in ("CapInh", "CapEff", "CapPrm", "CapAmb", "CapBnd")))


def disposable() -> bool:
    """Require both a VM and an administrator's explicit opt-in for this boot."""
    try:
        marker = CONSENT.lstat()
        if (not stat.S_ISREG(marker.st_mode) or marker.st_uid or marker.st_gid or marker.st_nlink != 1
                or stat.S_IMODE(marker.st_mode) != 0o600 or not 1 < marker.st_size <= 65
                or CONSENT.read_bytes() != (socket.gethostname() + "\n").encode("ascii")):
            return False
        for kind, expected in (("--vm", 0), ("--container", 1)):
            probe = subprocess.run(["/usr/bin/systemd-detect-virt", "--quiet", kind], stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=5)
            if probe.returncode != expected:
                return False
        return True
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return False


def fresh() -> bool:
    return (sys.platform == "linux" and api.offline() and bool(sys.flags.isolated) and sys.dont_write_bytecode and os.geteuid() == 0
            and Path.cwd() == SOURCE == run.ROOT and SOURCE.stat().st_uid == 0 and not SOURCE.stat().st_mode & 0o022
            and Path("/proc/1/comm").read_text().strip() == "systemd" and not SELF_NET.samefile("/proc/1/ns/net")
            and (Path("/sys/fs/cgroup") / "cgroup.controllers").is_file() and disposable()
            and not any(os.path.lexists(p) for p in (ROOT, HOME, UNIT, "/etc/codex-tg.env", CONTROL, DROP_IN.parent)))


def systemctl(*args: str) -> str:
    child = subprocess.run(["/usr/bin/systemctl", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=65)
    require(child.returncode == 0, 24, "SYSTEMD_CONTROL")
    return child.stdout.decode().strip()


def verify_wheels(lock: Path) -> int:
    try:
        return wheels.validate(lock)
    except wheels.InvalidWheelhouse as exc:
        raise Rejected(20, str(exc)) from None
    except (OSError, UnicodeError):
        raise Rejected(20, "WHEELHOUSE_IO") from None


def install(action: str) -> None:
    env = {"LANG": "C.UTF-8", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(CONTROL / "admin"),
           "CODEX_TG_TELEGRAM_API_BASE": ORIGIN, "CODEX_TG_ALLOW_INSECURE_TEST_URLS": "1",
           "CODEX_TG_TEST_NO_INDEX": "1", "CODEX_TG_TEST_PIP_FIND_LINKS": str(wheels.WHEELHOUSE),
           "OTEL_SDK_DISABLED": "true", "DO_NOT_TRACK": "1"}
    command = [PYTHON, "-IB", "installer/self_host.py", action, "--locale", "en"]
    if action == "install":
        command += ["--auth", "api", "--bot-language", "en", "--config", str(CONTROL / "admin/config.json")]
    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=660)
    if result.returncode:
        # Only constant diagnostics. Never print installer output, process arguments, secrets or exception text.
        data = result.stdout + result.stderr
        for clue in (b"STEP_FAILED pip", b"STEP_FAILED venv", b"SELFTEST", b"selftest", b"health check failed",
                     b"UNSAFE", b"TELEGRAM_", b"INSTALL_CONFLICT", b"DEPENDENCY_MISSING", b"UNIT_OVERRIDE",
                     b"ValueError", b"PermissionError", b"TimeoutExpired", b"CalledProcessError", b"STEP_FAILED"):
            if clue in data:
                print("QA installer", clue.decode().replace(" ", "_"), flush=True)
                break
        raise Rejected({"preflight": 21, "install": 22, "check": 23}[action], action.upper())
    if action == "check":
        require(b"Execution mode: workspace. User: codex-tg. Workspace: /var/lib/codex-tg/workspaces." in result.stdout,
                25, "EXECUTION_MODE")
    print("QA", action, "ok", flush=True)


def health() -> None:
    with closing(http.client.HTTPConnection(api.HOST, 17654, timeout=15)) as client:
        client.request("GET", "/health")
        response = client.getresponse()
        require(response.status == 200, 15, "HEALTH_HTTP")
        data = json.loads(response.read(65536))
    require(data["gateway"] == "ok" and data["db"] is True and set(data["engines"]) == {"codex"}
            and data["engines"]["codex"]["healthy"] is True
            and data["version"] == (SOURCE / "VERSION").read_text().strip(), 15, "HEALTH")
    require(run.pinned_server_version(data["engines"]["codex"]["version"]), 16, "APP_SERVER_VERSION")


def bundle() -> Path:
    receipt = json.loads((ROOT / "installation.json").read_bytes())
    require(receipt["source"] is True and receipt["update_request"] is False and CURRENT.is_symlink()
            and CURRENT.resolve().parent == ROOT / "releases", 25, "SOURCE_INSTALLATION")
    for item in ("requirements.lock", "bin/codex-tg-gateway", "systemd/" + SERVICE):
        require((CURRENT / item).read_bytes() == (SOURCE / "gateway" / item).read_bytes(), 25, "INSTALLED_SOURCE")
    require(UNIT.read_bytes() == (SOURCE / "gateway/systemd" / SERVICE).read_bytes(), 25, "INSTALLED_UNIT")
    for source in (SOURCE / "gateway/codex_tg").rglob("*.py"):
        dest = CURRENT / source.relative_to(SOURCE / "gateway")
        attrs = dest.lstat()
        require(stat.S_ISREG(attrs.st_mode) and attrs.st_uid == 0 and not attrs.st_mode & 0o022
                and source.read_bytes() == dest.read_bytes(), 25, "INSTALLED_SOURCE")
    site, = (CURRENT.resolve() / ".venv/lib").glob("python*/site-packages")
    expected = {"openai-codex", "openai-codex-cli-bin"}
    found = [(dist.metadata["Name"].lower().replace("_", "-"), dist.version) for dist in distributions(path=[str(site)])]
    require(sorted(item for item in found if item[0] in expected) == sorted((name, api.VERSION) for name in expected),
            4, "SDK_LOCK")
    binary = site / "codex_cli_bin/bin/codex"
    info = json.loads((site / "codex_cli_bin/codex-package.json").read_bytes())
    require(info["version"] == api.VERSION and info["entrypoint"] == "bin/codex" and binary.resolve() == binary
            and binary.stat().st_uid == 0 and not binary.stat().st_mode & 0o022, 4, "BUNDLE_LOCK")
    return binary


def processes(binary: Path, *, live: bool) -> int:
    if sys.platform != "linux":
        raise Rejected(3, "LINUX_REQUIRED")
    import pwd

    account = pwd.getpwnam("codex-tg")
    uid, gid = account.pw_uid, account.pw_gid
    require(account.pw_dir == str(HOME) and account.pw_shell.endswith("/nologin")
            and uid != pwd.getpwnam("qa").pw_uid and os.getgrouplist("codex-tg", gid) == [gid], 25, "SERVICE_ACCOUNT")
    for folder in (HOME, HOME / ".codex", WORKSPACE, ROOT / "data", ROOT / "logs"):
        attrs = folder.lstat()
        require(stat.S_ISDIR(attrs.st_mode) and attrs.st_uid == uid and attrs.st_gid == gid
                and stat.S_IMODE(attrs.st_mode) == 0o700, 25, "PRIVATE_DIRECTORY")
    attrs = Path("/etc/codex-tg.env").lstat()
    require(stat.S_ISREG(attrs.st_mode) and not attrs.st_uid and stat.S_IMODE(attrs.st_mode) == 0o600, 25, "ENV_MODE")
    raw = systemctl("show", SERVICE, "--property=MainPID,ActiveState,ControlGroup,FragmentPath,DropInPaths,NRestarts")
    props = dict(line.split("=", 1) for line in raw.splitlines())
    require(props["ActiveState"] == "active" and props["NRestarts"] == "0" and props["FragmentPath"] == str(UNIT)
            and props["DropInPaths"] == str(DROP_IN) and props["ControlGroup"] == "/system.slice/" + SERVICE,
            25, "ACTIVE_UNIT")
    main = int(props["MainPID"])
    group = Path("/sys/fs/cgroup/system.slice") / SERVICE / "cgroup.procs"
    members = {int(value) for value in group.read_text().split()}
    require(main > 1 and main in members, 25, "MAIN_PID")
    seen = False
    for pid in members:
        process = Path("/proc") / str(pid)
        try:
            if pid == main:
                require((process / "exe").samefile(CURRENT / ".venv/bin/python")
                        and (process / "cwd").samefile(WORKSPACE), 25, "GATEWAY_EXECUTABLE")
            elif not (process / "exe").samefile(binary):
                continue
            require((process / "ns/net").samefile(SELF_NET), 25, "SERVICE_NAMESPACE")
            require(unprivileged((process / "status").read_text(), uid, gid), 25, "SERVICE_PRIVILEGES")
            if pid != main and (process / "exe").samefile(binary):
                seen = True
        except FileNotFoundError:
            if pid == main:
                raise
    require(not live or seen, 25, "LIVE_BUNDLE_MISSING")
    return main


def receive(child: subprocess.Popen[bytes], timeout: int) -> bytes:
    if not child.stdout or not select.select([child.stdout], [], [], timeout)[0]:
        raise Rejected(11, "HTTP_TIMEOUT")
    event = child.stdout.readline(80).strip()
    errors = {b"NO_SUPPORTED_TOOL": 29, b"INVALID_TOOL_RECEIPT": 29, b"SANDBOX_DENIED": 30,
              b"RESPONSES_AUTH": 13, b"HTTP_PROTOCOL": 7, b"HTTP_IO": 7, b"NO_LIVE_DELTA": 8,
              b"SQLITE_CHAIN": 9, b"RESPONSES_CONTRACT": 13, b"TASK_FAILED": 6}
    if event in {b"SANDBOX_LOOPBACK_DENIED", b"SANDBOX_UID_MAPPING", b"SANDBOX_USER_NAMESPACE",
                 b"SANDBOX_NAMESPACE_CREATION", b"SANDBOX_READ_ONLY", b"SANDBOX_MOUNT_DENIED",
                 b"SANDBOX_APPARMOR", b"SANDBOX_SECCOMP", b"SANDBOX_BWRAP_DENIED"}:
        raise Rejected(30, event.decode())
    if event in errors:
        raise Rejected(errors[event], event.decode())
    require(event in {b"READY", b"REQUEST", b"RECEIVED"}, 26, "FIXTURE_EXIT")
    return event


def fixture_files(tool: bool) -> dict[str, bytes]:
    if not tool:
        return {}
    if sys.platform != "linux":
        raise Rejected(3, "LINUX_REQUIRED")
    import pwd

    account = pwd.getpwnam("codex-tg")
    challenge = api.encoded({"numbers": [2, 3, 5], "uid": account.pw_uid, "gid": account.pw_gid,
                             "challenge": secrets.token_hex(16)})
    return {"numbers.json": challenge, "checks.py": (run.HERE / "checks.py").read_bytes()}


def workspace_ok(files: dict[str, bytes]) -> bool:
    if {p.name for p in WORKSPACE.iterdir()} != set(files):
        return False
    for name, data in files.items():
        path = WORKSPACE / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o444 or path.read_bytes() != data):
            return False
    return True


def exercise(child: subprocess.Popen[bytes], tool: bool) -> None:
    require(receive(child, 15) == b"READY", 26, "FIXTURE_READY")
    install("preflight")
    install("install")
    install("check")
    binary = bundle()
    health()
    pid = processes(binary, live=False)
    print("QA installed=source unit=verified account=codex-tg caps=zero nnp=1 mode=workspace net=lo", flush=True)
    require(not any(WORKSPACE.iterdir()), 10, "WORKSPACE_NOT_EMPTY")
    files = fixture_files(tool)
    for name, data in files.items():
        path = WORKSPACE / name
        with path.open("xb") as handle:
            handle.write(data)
        path.chmod(0o444)
    if tool:
        expected = CONTROL / "expected"
        expected.write_text(hashlib.sha256(files["numbers.json"]).hexdigest(), "ascii")
        expected.chmod(0o444)
    require(workspace_ok(files), 10, "WORKSPACE_SETUP")
    require(check.pristine(DATABASE), 9, "PREEXISTING_UPDATE")
    (CONTROL / "release").touch()
    for number in range(1, 3 if tool else 2):
        require(receive(child, 110) == b"REQUEST", 7, "MISSING_REQUEST")
        require(check.running(DATABASE, tool=tool), 9, "SQLITE_RUNNING")
        require(processes(binary, live=True) == pid, 25, "SERVICE_RESTART")
        require(workspace_ok(files), 10, "WORKSPACE_CHANGED")
        print(f"QA request={number} live_cli=0.173.0 sdk=0.173.0 uid=service caps=zero nnp=1 net=lo sqlite=RUNNING", flush=True)
        (CONTROL / f"observed-{number}").touch()
    require(receive(child, 80) == b"RECEIVED", 14, "NO_RECEIPT")
    limit = time.monotonic() + 10
    while not check.finished(DATABASE) and time.monotonic() < limit:
        time.sleep(0.05)
    require(check.valid(DATABASE, WORKSPACE, tool=tool), 9, "SQLITE_RECEIPT")
    require(workspace_ok(files), 10, "WORKSPACE_CHANGED")
    health()
    require(processes(binary, live=False) == pid, 25, "SERVICE_RESTART")
    if tool:
        print("QA tool=verified exit=0 challenge=matched workspace=unchanged", flush=True)
    print("QA bot=pending_zero first_poll=empty", flush=True)
    print(f"QA sse={2 if tool else 1} progress=edited offset=102 sqlite=DONE reply=acknowledged", flush=True)


def sandbox_info() -> None:
    # Report platform prerequisites without changing any kernel or AppArmor setting.
    policy = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    restricted = policy.is_file() and policy.read_text("ascii").strip() == "1"
    executable = os.access("/usr/bin/bwrap", os.X_OK)
    print(f"QA python={sys.version_info.major}.{sys.version_info.minor} bwrap={int(executable)} "
          f"apparmor_userns_restricted={int(restricted)}", flush=True)


def report_sandbox() -> None:
    # Read only fresh AppArmor denial records for this disposable guest's sandbox, never journal contents in evidence.
    try:
        events = subprocess.run(["/usr/bin/journalctl", "-b", "-k", "--quiet", "--no-pager", "-o", "cat", "-n", "20",
                                 "--since=-30s", "--grep", 'apparmor="DENIED".*profile="unprivileged_userns".*capname="(net_admin|sys_admin)"'],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        if events.returncode == 0 and events.stdout:
            details = events.stdout
            print("QA apparmor_denial=1 userns=" + str(int(b"userns" in details))
                  + " net_admin=" + str(int(b"net_admin" in details))
                  + " sys_admin=" + str(int(b"sys_admin" in details)), flush=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


def scenario(action: str) -> None:
    require(fresh(), 3, "DISPOSABLE_PRIVATE_GUEST_REQUIRED")
    CONSENT.unlink()  # One attempt per explicit opt-in, including failed installations.
    sandbox_info()
    os.umask(0o077)
    CONTROL.mkdir()
    CONTROL.chmod(0o755)
    (CONTROL / "admin").mkdir()
    settings = (run.HERE / "install.json").read_bytes()
    require(fixed_settings(json.loads(settings)), 5, "FIXED_SETTINGS")
    (CONTROL / "admin/config.json").write_bytes(settings)
    count = verify_wheels(SOURCE / "gateway/requirements.lock")
    print(f"QA wheels={count} network=loopback index=disabled", flush=True)
    DROP_IN.parent.mkdir()
    DROP_IN.write_text(f"[Service]\nNetworkNamespacePath=/proc/{os.getpid()}/ns/net\n"
                       "Environment=OTEL_SDK_DISABLED=true DO_NOT_TRACK=1\n", encoding="ascii")
    with subprocess.Popen(["/usr/bin/setpriv", "--no-new-privs", PYTHON, "-IB", "tests/offline_flow/installed_api.py", action], user="qa", group="qa",
                          extra_groups=[], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={"LANG": "C.UTF-8", "HOME": "/nonexistent", "PATH": "/usr/bin:/bin"}, bufsize=0) as child:
        try:
            exercise(child, action == "systemd-tool")
        except Rejected as exc:
            if exc.code == 30:
                report_sandbox()
            raise
        finally:
            try:
                if UNIT.is_file():
                    systemctl("stop", SERVICE)
                    require(systemctl("show", SERVICE, "-p", "ActiveState", "--value") == "inactive", 27, "STOP_SERVICE")
                    print("QA service_stopped", flush=True)
            finally:
                (CONTROL / "stop").touch()
                try:
                    child.wait(8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(5)
        require(child.returncode == 0, 26, "FIXTURE_SHUTDOWN")
        last = child.stdout.read(64) if child.stdout else b""
        require(last in (b"DENIED 0\n", b"DENIED 1\n"), 26, "UNEXPECTED_FIXTURE_STATUS")
        print("QA memory_requests_denied=" + str(int(last.split()[-1])), flush=True)


def main() -> int:
    if sys.argv[1:] not in (["systemd"], ["systemd-tool"]):
        print("FAIL INVALID_SCENARIO")
        return 2
    try:
        scenario(sys.argv[1])
    except Rejected as exc:
        print("FAIL", exc.reason)
        return exc.code
    except Exception as exc:
        for frame in traceback.extract_tb(exc.__traceback__):
            if Path(frame.filename).name in {"systemd_guest.py", "wheels.py", "check.py"}:
                print("QA", Path(frame.filename).name, frame.lineno, type(exc).__name__)
        print("FAIL GUEST_RUNTIME")
        return 28
    print("QA PASS SYSTEMD_TOOL" if sys.argv[1] == "systemd-tool" else "QA PASS SYSTEMD_TEXT")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
