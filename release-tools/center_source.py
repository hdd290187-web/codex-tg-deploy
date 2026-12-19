"""Dependency-free staging for the optional multi-host Deployment Center."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from release_fs import check_license, check_path, read_file, write_exclusive
from release_i18n import ToolError

SOURCE = Path(__file__).resolve().parents[1]
WEB = "codex-deploy.service"
WORKER = "codex-deploy-component-sync.service"
SCHEDULED = "codex-deploy-component-scheduled.service"
BOOTSTRAP = "codex-deploy-component-bootstrap.service"
TRIGGERS = ("codex-deploy-component-sync.path", "codex-deploy-component-sync.timer")
PROBES = ("codex-deploy-component-probe.socket", "codex-deploy-component-probe@.service")
SIGNERS = (WORKER, SCHEDULED, BOOTSTRAP)
UNITS = (WEB, *SIGNERS, *TRIGGERS, *PROBES)
# Verified versions from before each split legitimately lack these units.
LATER_UNITS = (SCHEDULED, *PROBES)
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def center_url(value: str) -> str:
    """Validate the public origin before a venv exists. Disallow ambiguous shell/URL syntax."""
    try:
        if not re.fullmatch(r"https://[A-Za-z0-9.\[\]:-]+/codex-deploy/?", value):
            raise ValueError
        parsed = urlsplit(value)
        host, port = parsed.hostname or "", parsed.port
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if (
                len(host) > 253
                or re.fullmatch(r"(?:0x[a-f0-9]+|[0-9]+)(?:\.(?:0x[a-f0-9]+|[0-9]+))*", host)
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split("."))
            ):
                raise ValueError from None
        else:
            if address.version == 6:
                host = f"[{host}]"
        if port == 0 or parsed.netloc.lower() != (host if port is None else f"{host}:{port}"):
            raise ValueError
        return f"https://{host}" + ("" if port in {None, 443} else f":{port}") + "/codex-deploy"
    except ValueError:
        raise ToolError("env.invalid") from None


def version_number(raw: bytes) -> tuple[int, int, int]:
    """Strictly parse the public VERSION format before numeric comparisons or path construction."""
    match = re.fullmatch(rb"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\r?\n)?", raw)
    if not match or len(raw) > 128:
        raise ToolError("release.bad_version")
    return int(match[1]), int(match[2]), int(match[3])


def source_files(source: Path, *, historical: bool = False) -> tuple[str, dict[str, bytes]]:
    """Only deploy explicitly listed runtime files. Ignore checkout state, caches and the demo."""
    data: dict[str, bytes] = {}
    for filename, prefix in (("center-files.txt", ""), ("gateway-files.txt", "gateway/")):
        names = read_file(source / "release-tools" / filename).decode("ascii").splitlines()
        # The allowlisted timer names its one fixed companion. Never follow an
        # arbitrary Unit= or add it to the digest of a pre-split installation.
        timer = f"deployment-center/systemd/{TRIGGERS[1]}"
        companion = f"deployment-center/systemd/{SCHEDULED}"
        if (
            not prefix
            and timer in names
            and companion not in names
            and f"Unit={SCHEDULED}".encode() in read_file(source / timer).splitlines()
        ):
            names.append(companion)
        for name in names:
            if not re.fullmatch(r"[a-zA-Z0-9_@./-]+", name) or name.startswith("/") or ".." in name.split("/"):
                raise ToolError("file.invalid", path=filename)
            path = source / (prefix + name)
            content = read_file(path).replace(b"\r\n", b"\n")
            if b"\x00" in content or re.search(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", content):
                raise ToolError("file.secret", path=path)
            if name == "LICENSE" and not historical:
                check_license(content, path)
            if name.endswith(".py"):
                try:
                    compile(content, name, "exec", dont_inherit=True)
                except (SyntaxError, ValueError):
                    raise ToolError("file.invalid", path=path) from None
            data[prefix + name] = content
    version = ".".join(map(str, version_number(data.get("VERSION", b""))))
    for marker in (b"__CLAIM_TOKEN__", b"__PUBLIC_BASE_URL__", b"__RELEASE_PUBLIC_KEY_B64__"):
        if marker not in data["installer/install.sh"]:
            raise ToolError("file.invalid", path="installer/install.sh")
    if not historical and not all(f"deployment-center/systemd/{name}" in data for name in UNITS):
        raise ToolError("file.invalid", path="deployment-center/systemd")
    return version, data


def source_digest(data: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, content in sorted(data.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def execute(command: list[str], *, password: str | None = None, cwd: Path | None = None) -> None:
    env = {"PATH": SYSTEM_PATH, "LANG": "C.UTF-8", "HOME": "/nonexistent", "PIP_CONFIG_FILE": os.devnull}
    if password:
        env["CODEX_DEPLOY_BOOTSTRAP_PASSWORD"] = password
    result = subprocess.run(command, env=env, cwd=cwd, check=False)
    if result.returncode:
        raise ToolError("host.command", step=Path(command[0]).name, code=result.returncode)


def stage_source(versions: Path, version: str, data: dict[str, bytes], wheels: Path | None) -> Path:
    """Create the venv at its final path. Never move it or reuse a partial installation."""
    if wheels is not None and not check_path(wheels, directory=True):
        raise ToolError("file.missing", path=wheels)
    folder = Path(tempfile.mkdtemp(prefix=version + "-", dir=versions))
    for name, payload in data.items():
        target = folder / name
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        write_exclusive(target, payload, 0o755 if name.startswith("gateway/bin/") else 0o644)
    execute([sys.executable, "-I", "-m", "venv", str(folder / ".venv")])
    python = str(folder / ".venv/bin/python")
    install = [
        python,
        "-I",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "install",
        "--no-cache-dir",
        "--only-binary=:all:",
        "-r",
        str(folder / "requirements-center.lock"),
    ]
    if wheels is not None:
        install.extend(["--no-index", "--find-links", str(wheels.absolute())])
    execute(install)
    execute([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "check"])
    execute(
        [
            python,
            "-I",
            "-B",
            "-c",
            "import sys; sys.path[:0]=['deployment-center','gateway','release-tools']; "
            "import uvicorn, codex_deploy.app, component_sync_cli, release; "
            "from gateway_archive import gateway_files; from pathlib import Path; "
            "gateway_files(Path.cwd(), Path('VERSION').read_text('ascii').strip())",
        ],
        cwd=folder,
    )
    write_exclusive(folder / "source.sha256", source_digest(data).encode("ascii"), 0o644)
    folder.chmod(0o755)
    return folder
