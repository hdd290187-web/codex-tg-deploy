"""Linux privilege boundaries shared by the installer and the independent updater.

This module has no third-party imports so a reviewed checkout can run preflight
before it has a virtual environment. No operation follows a mutable symlink into
an administrator path. Only the service identity ever starts an agent.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

ACCOUNT = "codex-tg"
HOME = Path("/var/lib/codex-tg")
ROOT = Path("/opt/codex-tg")
ENV = Path("/etc/codex-tg.env")
SYSTEMD = Path("/etc/systemd/system")
WRAPPER = Path("/usr/local/bin/codex-tg-codex")
UPDATER = Path("/usr/local/bin/codex-tg-updater")
SERVICE = "codex-tg.service"
UPDATE = "codex-tg-update@.service"
REQUEST_SOCKET = "codex-tg-update-request.socket"
REQUEST_HANDLER = "codex-tg-update-request@.service"
SOCKET_PATH = Path("/run/codex-tg-update.sock")
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DEFAULT_PORT = 17654
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def require_root() -> None:
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("LINUX_ROOT_REQUIRED")


def check_directory(path: Path, *, private: bool = False) -> None:
    """Check every existing ancestor, including the final directory, using lstat."""
    if not path.is_absolute() or ".." in path.parts:
        raise RuntimeError(f"UNSAFE_DIRECTORY {path}")
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        mask = 0o077 if private and part == path else 0o022
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & mask:
            raise RuntimeError(f"UNSAFE_DIRECTORY {part}")


def check_file(path: Path, *, private: bool = False, must_exist: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if must_exist:
            raise RuntimeError(f"FILE_MISSING {path}") from None
        return
    mask = 0o077 if private else 0o022
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid or info.st_mode & mask:
        raise RuntimeError(f"UNSAFE_FILE {path}")


def account_ids(*, create: bool = False) -> tuple[int, int] | None:
    if sys.platform != "linux":
        raise RuntimeError("LINUX_REQUIRED")
    import grp
    import pwd

    try:
        user = pwd.getpwnam(ACCOUNT)
    except KeyError:
        try:
            grp.getgrnam(ACCOUNT)
        except KeyError:
            pass
        else:
            raise RuntimeError("ACCOUNT_CONFLICT") from None
        if not create:
            return None
        require_root()
        subprocess.run([
            "useradd", "--system", "--user-group", "--no-create-home", "--home-dir", str(HOME),
            "--shell", "/usr/sbin/nologin", ACCOUNT,
        ], check=True)
        user = pwd.getpwnam(ACCOUNT)
    try:
        group = grp.getgrnam(ACCOUNT)
    except KeyError:
        raise RuntimeError("ACCOUNT_CONFLICT") from None
    if (user.pw_uid == 0 or user.pw_gid == 0 or user.pw_gid != group.gr_gid
            or user.pw_dir != str(HOME) or user.pw_shell not in {"/usr/sbin/nologin", "/sbin/nologin", "/bin/false"}
            or set(os.getgrouplist(ACCOUNT, user.pw_gid)) != {user.pw_gid}
            or set(group.gr_mem) - {ACCOUNT}):
        raise RuntimeError("ACCOUNT_CONFLICT")
    return user.pw_uid, user.pw_gid


def service_identity() -> dict[str, Any]:
    ids = account_ids()
    if ids is None:
        raise RuntimeError("ACCOUNT_MISSING")
    return {"user": ids[0], "group": ids[1], "extra_groups": [], "umask": 0o077}


def verify_process(status: str, uid: int, gid: int) -> None:
    """Check the kernel's effective account and privilege state, including saved IDs."""
    fields = {key: value.split() for line in status.splitlines() for key, _, value in [line.partition(":")]}
    if (not uid or not gid or fields.get("Uid") != [str(uid)] * 4 or fields.get("Gid") != [str(gid)] * 4
            or set(fields.get("Groups", [])) - {str(gid)} or fields.get("NoNewPrivs") != ["1"]
            or any(int(fields.get(name, ["1"])[0], 16) != 0 for name in ("CapEff", "CapPrm", "CapAmb"))):
        raise RuntimeError("SERVICE_PRIVILEGE_MISMATCH")


def verify_running_service() -> None:
    identity = service_identity()
    pid = int(subprocess.check_output(["systemctl", "show", "--value", "--property=MainPID", SERVICE], timeout=10))
    if pid <= 1:
        raise RuntimeError("SERVICE_PID_MISSING")
    verify_process(Path(f"/proc/{pid}/status").read_text("utf-8"), identity["user"], identity["group"])


def assert_port_free(port: int) -> None:
    if not 1024 <= port <= 65535:
        raise RuntimeError("INVALID_HEALTH_PORT")
    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen(1)
    except OSError:
        raise RuntimeError(f"PORT_IN_USE 127.0.0.1:{port}") from None


def retryable_install() -> bool:
    marker = ROOT / "failed-install.json"
    check_file(marker, private=True)
    return (marker.is_file() and not (ROOT / "current").exists() and not ENV.exists()
            and not (ROOT / "pending.json").exists() and not (ROOT / "installation.json").exists())


def check_layout(*, fresh: bool = False) -> None:
    """Refuse ambiguous installs, account collisions and writable admin paths."""
    for path in (ROOT, ROOT / "releases", ROOT / "claude" / "versions", HOME.parent,
                 ENV.parent, SYSTEMD, UPDATER.parent, ROOT / "backups"):
        check_directory(path)
    for marker in ("installation.json", "pending.json", "failed-install.json", ".maintenance.lock"):
        check_file(ROOT / marker, private=True)
    retry = retryable_install()
    for path in (ENV, UPDATER, WRAPPER, SYSTEMD / SERVICE, SYSTEMD / UPDATE,
                 ENV.with_name("codex-tg-release.pub"), ENV.with_name("codex-tg-config.pub")):
        check_file(path, private=path == ENV)
        if (fresh or retry) and path.exists():
            raise RuntimeError(f"INSTALL_CONFLICT {path}")
    for unit in (SERVICE, UPDATE, REQUEST_SOCKET, REQUEST_HANDLER):
        dropins = SYSTEMD / (unit + ".d")
        check_directory(dropins)
        if dropins.is_dir() and any(fresh or retry or unit != SERVICE or p.name != "telegram-proxy.conf" for p in dropins.glob("*.conf")):
            raise RuntimeError(f"UNIT_OVERRIDE {dropins}")
    for path in (HOME, ROOT / "logs", ROOT / "data"):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise RuntimeError(f"UNSAFE_DIRECTORY {path}")
    for link, parent in ((ROOT / "current", ROOT / "releases"), (ROOT / "claude/current", ROOT / "claude/versions")):
        if link.is_symlink() or link.exists():
            if not link.is_symlink() or not link.exists() or link.resolve().parent != parent:
                raise RuntimeError(f"UNSAFE_RELEASE {link}")
            if link == ROOT / "current":
                check_directory(link.resolve())
            else:
                check_file(link.resolve(), must_exist=True)
    if fresh and (ROOT.exists() or HOME.exists()):
        raise RuntimeError("INSTALL_CONFLICT")
    ids = account_ids()
    check_request_layout(ids)
    if ids is not None and fresh:
        raise RuntimeError("ACCOUNT_CONFLICT")
    if HOME.exists() and (ids is None or HOME.stat().st_uid != ids[0]):
        raise RuntimeError("HOME_CONFLICT")
    if retry and (ROOT / "data").exists():
        raise RuntimeError("INSTALL_CONFLICT")


def check_request_layout(ids: tuple[int, int] | None) -> None:
    """Never take over unrelated units, helpers, listener paths, or enablement links."""
    marker = ROOT / "installation.json"
    pending = (ROOT / "pending.json").is_file()
    receipt = json.loads(marker.read_bytes()) if not pending and marker.is_file() else {}
    managed = pending or (receipt.get("source") is False and receipt.get("update_request") is True
                          and not receipt.get("uninstalled"))
    for path in (SYSTEMD / REQUEST_SOCKET, SYSTEMD / REQUEST_HANDLER, UPDATER.with_name("codex-tg-update-request")):
        check_file(path)
        if path.exists() and not managed:
            raise RuntimeError(f"INSTALL_CONFLICT {path}")
    wants = SYSTEMD / (SERVICE + ".wants")
    check_directory(wants)
    link = wants / REQUEST_SOCKET
    if os.path.lexists(link) and (not managed or not link.is_symlink() or link.lstat().st_uid
                                or link.resolve() != SYSTEMD / REQUEST_SOCKET):
        raise RuntimeError(f"INSTALL_CONFLICT {link}")
    if os.path.lexists(SOCKET_PATH):
        info = SOCKET_PATH.lstat()
        if (not managed or not ids or not stat.S_ISSOCK(info.st_mode) or info.st_uid or info.st_gid != ids[1]
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o660):
            raise RuntimeError("UPDATE_SOCKET_CONFLICT")


def installed_codex_version(release: Path) -> str:
    """Inspect the installed wheel metadata without importing or executing an old release."""
    names = {"openai-codex", "openai-codex-cli-bin"}
    versions: dict[str, str] = {}
    for directory in (release / ".venv/lib").glob("python*/site-packages"):
        for package in directory.glob("*.dist-info"):
            distribution = package.name.split("-", 1)[0].replace("_", "-").lower()
            if distribution not in names:
                continue
            metadata = package / "METADATA"
            if package.is_symlink() or metadata.is_symlink() or not metadata.is_file():
                raise RuntimeError("UNKNOWN_CODEX_VERSION")
            with metadata.open("rb") as handle:
                headers = BytesHeaderParser().parsebytes(handle.read(65536))
            name = re.sub(r"[-_.]+", "-", str(headers.get("Name", ""))).lower()
            version = str(headers.get("Version", ""))
            if (name != distribution or name in versions or not VERSION_RE.fullmatch(version)
                    or package.name.split("-", 1)[-1] != version + ".dist-info"
                    or len(headers.get_all("Name", [])) != 1 or len(headers.get_all("Version", [])) != 1):
                raise RuntimeError("UNKNOWN_CODEX_VERSION")
            versions[name] = version
    if versions.keys() != names or len(set(versions.values())) != 1:
        raise RuntimeError("UNKNOWN_CODEX_VERSION")
    return versions["openai-codex"]


def require_codex_upgrade(release: Path, candidate: str) -> None:
    old = installed_codex_version(release)
    if not VERSION_RE.fullmatch(candidate):
        raise RuntimeError("UNKNOWN_CODEX_VERSION")
    if sys.platform == "linux" and release == ROOT / "current" and (ROOT / "installation.json").is_file():
        check_bundled_runtime(release, old)
    if tuple(map(int, candidate.split("."))) < tuple(map(int, old.split("."))):
        raise RuntimeError("CODEX_DOWNGRADE_REFUSED")


def check_bundled_runtime(release: Path, expected: str) -> None:
    """For an installed service, confirm the actual bundled CLI using its own unprivileged UID."""
    try:
        identity = service_identity()
        with tempfile.TemporaryDirectory(prefix="codex-tg-version-") as temporary:
            if sys.platform == "linux":
                os.chown(temporary, identity["user"], identity["group"])
            result = subprocess.run(
                [release / ".venv/bin/python", "-I", "-B", "-c",
                 "import os,sys; from pathlib import Path; from codex_cli_bin import bundled_codex_path; "
                 "binary=Path(bundled_codex_path()).resolve(strict=True); "
                 "binary.relative_to(Path(sys.prefix).resolve(strict=True)); os.execv(binary,[str(binary),'--version'])"],
                cwd="/", env={"PATH": os.devnull, "LANG": "C.UTF-8", "HOME": temporary},
                check=True, capture_output=True, timeout=30, **identity,
            )
            output = result.stdout.decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("UNKNOWN_CODEX_VERSION") from None
    if output not in {expected, f"codex-cli {expected}"}:
        raise RuntimeError("UNKNOWN_CODEX_VERSION")


def make_code_readable(release: Path) -> None:
    """Undo a private build umask without following interpreter symlinks."""
    for entry in [release, *release.rglob("*")]:
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode):
            continue
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise RuntimeError("UNSAFE_RELEASE_ENTRY")
        if sys.platform == "linux" and os.geteuid() == 0 and info.st_uid:
            raise RuntimeError("UNTRUSTED_CODE_OWNER")
        entry.chmod(0o755 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o644)


def private_tree(path: Path, ids: tuple[int, int]) -> None:
    """Transfer an offline, administrator-controlled data tree, never a workspace."""
    if sys.platform != "linux":
        raise RuntimeError("LINUX_REQUIRED")
    # Transfer parents last. Reject links and special files before any chmod/chown.
    for item in [*reversed(list(path.rglob("*"))), path]:
        info = item.lstat()
        if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
            raise RuntimeError(f"UNSAFE_STATE_ENTRY {item.name}")
        item.chmod(0o700 if stat.S_ISDIR(info.st_mode) else 0o600)
        os.chown(item, *ids, follow_symlinks=False)


def clean_build_env(env: Mapping[str, str]) -> dict[str, str]:
    """No inherited provider/Bot keys, user site, PYTHONPATH, proxies or pip hooks."""
    result = {"PATH": SYSTEM_PATH, "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1",
              "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    if os.name == "nt":
        result.update({k: env[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in env})
        result["PATH"] = env.get("PATH", "")
    for key in ("CODEX_TG_TEST_PIP_FIND_LINKS", "CODEX_TG_TEST_PIP_INDEX_URL", "CODEX_TG_TEST_NO_INDEX",
                "CODEX_TG_ALLOW_INSECURE_TEST_URLS", "PIP_CACHE_DIR"):
        if env.get(key):
            result[key] = env[key]
    return result


def restricted_user_namespaces() -> bool:
    """A host policy signal, not a verdict on whether any particular command can run."""
    if sys.platform != "linux":
        return False
    try:
        policy = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
        return policy.read_text("ascii").strip() == "1"
    except (OSError, UnicodeError):
        return False


def check_dependencies() -> None:
    if sys.platform != "linux":
        raise RuntimeError("LINUX_REQUIRED")
    import platform

    if sys.version_info < (3, 10) or platform.machine().lower() not in {"x86_64", "aarch64", "arm64"}:
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    release = platform.freedesktop_os_release()
    if (release.get("ID"), release.get("VERSION_ID")) not in {
        ("ubuntu", "22.04"), ("ubuntu", "24.04"), ("debian", "12"), ("debian", "13"),
    }:
        raise RuntimeError("UNSUPPORTED_PLATFORM")
    for name in ("systemctl", "useradd", "git", "openssl", "setpriv"):
        if not shutil.which(name, path=SYSTEM_PATH):
            raise RuntimeError(f"DEPENDENCY_MISSING {name}")
    if not Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        raise RuntimeError("DEPENDENCY_MISSING ca-certificates")
    if subprocess.run([sys.executable, "-I", "-c", "import ensurepip, venv"], capture_output=True).returncode:
        raise RuntimeError("DEPENDENCY_MISSING python3-venv")
    if subprocess.run(["systemctl", "--no-pager", "show", "--property=Version"], capture_output=True).returncode:
        raise RuntimeError("SYSTEMD_UNAVAILABLE")


@contextmanager
def maintenance_lock(root: Path = ROOT) -> Iterator[None]:
    """Serialize local changes on a root-controlled inode, outside service data."""
    if sys.platform != "linux":
        raise RuntimeError("LINUX_REQUIRED")
    import fcntl

    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(root / ".maintenance.lock", flags, 0o600)
    with os.fdopen(fd, "a") as handle:
        info = os.fstat(fd)
        if info.st_uid or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            raise RuntimeError("UNSAFE_MAINTENANCE_LOCK")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("MAINTENANCE_BUSY") from None
        yield


def extract_release(bundle: Any, destination: Path) -> None:
    """Extract regular files only, ignoring uid/gid/mode metadata, on Python 3.10+."""
    if destination.is_symlink() or any(destination.iterdir()):
        raise RuntimeError("unsafe archive destination")
    seen: set[Path] = set()
    total = 0
    for member in bundle:
        name = member.name
        path = Path(name)
        if (not name or name.startswith("/") or "\\" in name or ":" in name or ".." in path.parts
                or not path.parts or path in seen or path.is_absolute() or len(name) > 1024):
            raise RuntimeError("unsafe archive path")
        if not (member.isdir() or member.isfile()):
            raise RuntimeError("release archive contains unsupported special entry")
        seen.add(path)
        total += int(member.size)
        if total > 128 * 1024 * 1024 or len(seen) > 10000:
            raise RuntimeError("release archive exceeds size limit")
        output = destination / path
        if member.isdir():
            output.mkdir(parents=True, exist_ok=True)
            continue
        source = bundle.extractfile(member)
        if source is None:
            raise RuntimeError("invalid archive member")
        output.parent.mkdir(parents=True, exist_ok=True)
        with source, output.open("xb") as dest:
            shutil.copyfileobj(source, dest)
        output.chmod(0o755 if path.parts[0] == "bin" else 0o644)
