"""One fixed, offline Gateway turn. Only a loopback-only Linux guest may launch the CLI."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
from importlib.metadata import distribution
from pathlib import Path
from typing import TYPE_CHECKING, Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if TYPE_CHECKING or __package__:
    from . import api, check
else:
    # Python -I deliberately omits the script directory and the working directory.
    sys.path.insert(0, str(HERE.parent))
    from offline_flow import api, check


CODES = {
    0: "PASS OFFLINE_FLOW sdk=0.173.0 cli=0.173.0 sse=1 progress=edited sqlite=DONE reply=acknowledged",
    2: "FAIL NO_ARGUMENTS_EXPECTED",
    3: "BLOCKED LINUX_LOOPBACK_ONLY_REQUIRED",
    4: "BLOCKED LOCK_OR_BUNDLE_MISMATCH",
    5: "FAIL ISOLATION_OR_LAUNCH_POLICY",
    6: "FAIL GATEWAY_OR_ENGINE",
    7: "FAIL HTTP_CONTRACT",
    8: "FAIL NO_LIVE_DELTA",
    9: "FAIL SQLITE_CHAIN",
    10: "FAIL WORKSPACE_CHECK",
    11: "FAIL TIMEOUT",
    12: "FAIL CLEANUP_OR_WORKER",
    13: "FAIL RESPONSES_CONTRACT",
    14: "FAIL TELEGRAM_RECEIPTS",
    15: "FAIL HEALTH_SNAPSHOT",
    16: "FAIL APP_SERVER_VERSION",
    130: "FAIL INTERRUPTED",
}


def pinned_server_version(version: object) -> bool:
    # validate_initialize_metadata can derive serverInfo.version from the user
    # agent, including platform details. Match the same first token as CodexClient.
    return isinstance(version, str) and version.split(maxsplit=1)[:1] == [api.VERSION]


def can_launch() -> bool:
    if sys.platform != "linux":
        return False
    return os.geteuid() != 0 and api.offline()


def check_peer(address: object, port: int) -> None:
    if address != (api.HOST, port):
        raise PermissionError("UNEXPECTED_PEER")


def bootstrap_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if os.name == "nt" and key in os.environ}


def environment(root: Path) -> dict[str, str]:
    home, tmp = root / "home", root / "tmp"
    return {
        **bootstrap_env(), "PATH": "/usr/bin:/bin" if os.name != "nt" else str(Path(sys.executable).parent),
        "USER": "offline", "LOGNAME": "offline", "LANG": "C.UTF-8", "TZ": "UTC",
        "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(home / ".codex"),
        "APPDATA": str(home / "config"), "LOCALAPPDATA": str(home / "local"),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
        "TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp), "SQLITE_TMPDIR": str(tmp),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "OTEL_SDK_DISABLED": "true", "DO_NOT_TRACK": "1", "PYTHONDONTWRITEBYTECODE": "1",
    }


def gateway_env(root: Path, server: api.Fixtures) -> dict[str, str]:
    # No URLs or data paths from the caller. Even optional files resolve inside this run.
    return {
        "ALLOWED_CHAT_ID": str(api.OWNER), "ALLOWED_USER_ID": str(api.OWNER), "TELEGRAM_BOT_TOKEN": api.BOT,
        "CODEX_TG_TELEGRAM_API_BASE": server.origin, "CODEX_TG_BASE_URL": server.origin + "/v1",
        "CODEX_TG_AUTH": "api_key", "CODEX_TG_API_KEY": api.KEY, "CODEX_TG_MODEL": api.MODEL,
        "CODEX_TG_EXECUTION_MODE": "workspace", "CODEX_TG_ENABLE_CLAUDE": "0", "CODEX_TG_HEALTH_PORT": "0",
        "CODEX_TG_BOT_LANGUAGE": "en", "CODEX_TG_TIMEZONE": "UTC", "CODEX_TG_WORKSPACE_ROOT": str(root / "repo"),
        "CODEX_TG_DATABASE": str(root / "data/gateway.db"), "CODEX_TG_UPLOAD_DIR": str(root / "data/uploads"),
        "CODEX_TG_LOG_DIR": str(root / "logs"), "CODEX_TG_ENV_FILE": str(root / "fixture.env"),
        "CODEX_TG_RELEASE_PUBLIC_KEY": str(root / "release.pub"), "CODEX_TG_CONFIG_PUBLIC_KEY": str(root / "config.pub"),
        "CODEX_TG_VERSION_FILE": str(root / "VERSION"),
    }


CONFIG = '''sandbox_mode = "read-only"
approval_policy = "never"
check_for_update_on_startup = false
cli_auth_credentials_store = "file"
web_search = "disabled"
[features]
api_key_model_discovery = false
shell_snapshot = false
memories = false
[analytics]
enabled = false
[feedback]
enabled = false
[otel]
exporter = "none"
trace_exporter = "none"
metrics_exporter = "none"
log_user_prompt = false
'''


def locked_bundle() -> Path:
    import codex_cli_bin
    import openai_codex

    lock = (ROOT / "gateway/requirements.lock").read_text("utf-8").splitlines()
    for name, module in (("openai-codex", openai_codex), ("openai-codex-cli-bin", codex_cli_bin)):
        dist = distribution(name)
        location = Path(str(dist.locate_file(module.__name__))).resolve(strict=True)
        if (dist.version != api.VERSION or [line for line in lock if line.startswith(name + "==")] != [f"{name}=={api.VERSION}"]
                or module.__file__ is None or location != Path(module.__file__).resolve().parent or not location.is_relative_to(Path(sys.prefix).resolve())):
            raise ValueError
    package = codex_cli_bin.bundled_package_dir()
    meta = json.loads((package / "codex-package.json").read_bytes())
    binary = Path(codex_cli_bin.bundled_codex_path())
    if (meta["version"] != api.VERSION or binary != package / meta["entrypoint"]
            or binary.resolve() != binary or not binary.is_relative_to(package)):
        raise ValueError
    return binary


class LaunchGuard:
    """Audit the actual SDK Popen, including the Gateway's restricted exec wrapper."""

    def __init__(self, server: api.Fixtures, binary: Path, deny_launch: bool) -> None:
        self.server = server
        self.binary = binary
        self.deny_launch = deny_launch
        self.attempts = 0
        self.violation = False

    def __call__(self, event: str, args: tuple[Any, ...]) -> None:
        try:
            if event == "socket.connect":
                check_peer(args[1], self.server.port)
            elif event == "socket.getaddrinfo":
                check_peer(args[:2], self.server.port)
            elif (event == "socket.bind" and args[1] != (api.HOST, 0)) or event in {
                "socket.sendto", "socket.gethostbyname", "socket.gethostbyaddr", "os.system", "os.exec"
            }:
                raise PermissionError
            elif event == "subprocess.Popen":
                if not self.expected_launch(*args):
                    raise PermissionError
                self.attempts += 1
                if not self.deny_launch and (not api.offline() or self.attempts != 1):
                    raise PermissionError
        except Exception:
            self.violation = True
            raise PermissionError("ISOLATION_POLICY") from None
        if event == "subprocess.Popen" and self.deny_launch:
            raise PermissionError("DENIED_BY_NEGATIVE_TEST")

    def expected_launch(self, executable: str, argv: Any, cwd: str, env: dict[str, str]) -> bool:
        # On Windows the Popen audit argument is already a serialized command line.
        if isinstance(argv, str):
            return os.name == "nt" and self.deny_launch and str(self.binary) in argv and "_codex_launch.py" in argv
        wrapper = ROOT / "gateway/codex_tg/engine/_codex_launch.py"
        if (executable != sys.executable or argv[:4] != [sys.executable, "-I", "-S", str(wrapper)]
                or argv[5] != str(self.binary) or argv[-3:] != ["app-server", "--listen", "stdio://"]
                or Path(cwd) != Path.cwd() or env.get("CODEX_TG_API_KEY") != api.KEY):
            return False
        names = set(json.loads(argv[4]))
        permitted = set(environment(Path.cwd().parent)) | {"CODEX_TG_API_KEY", "CODEX_TG_DELIVERY_TOKEN"}
        if not {"HOME", "CODEX_HOME", "CODEX_TG_API_KEY", "TMPDIR"} <= names <= permitted:
            return False
        if any(env.get(k) != os.environ[k] for k in ("HOME", "CODEX_HOME", "TMPDIR")):
            return False
        options = argv[6:-3]
        if options[::2] != ["--config"] * (len(options) // 2):
            return False
        overrides = dict(option.split("=", 1) for option in options[1::2])
        expected = {
            "model_provider": '"codex_tg"', "model_providers.codex_tg.base_url": json.dumps(self.server.origin + "/v1"),
            "model_providers.codex_tg.wire_api": '"responses"', "model_providers.codex_tg.requires_openai_auth": "false",
            "model_providers.codex_tg.env_key": '"CODEX_TG_API_KEY"', "sandbox_mode": '"read-only"',
            "approval_policy": '"never"', "web_search": '"disabled"', "analytics.enabled": "false",
        }
        if len(overrides) != len(options) // 2 or not expected.items() <= overrides.items():
            return False
        return not any("://" in value for key, value in overrides.items() if key not in expected)


def workspace_ok(workspace: Path) -> bool:
    # The harness reads its own fixture. No HTTP body or model output becomes a command.
    source = workspace / "numbers.json"
    return (not source.is_symlink() and source.is_file() and source.read_bytes() == b"[2, 3, 5]\n"
            and sum(json.loads(source.read_bytes())) == 10
            and all(child.name in {"numbers.json", ".git"} for child in workspace.iterdir()))


def protocol_code(state: api.Evidence) -> int:
    return {"NO_LIVE_DELTA": 8, "SQLITE_CHAIN": 9, "RESPONSES_CONTRACT": 13}.get(state.error, 7)


async def exercise(root: Path, guard: LaunchGuard) -> int:
    sys.addaudithook(guard)
    sys.path.insert(0, str(ROOT / "gateway"))
    from codex_tg.app import Gateway
    from codex_tg.config import Config

    server, state = guard.server, guard.server.state
    os.environ.update(gateway_env(root, server))
    config = Config.from_env()
    gateway = Gateway(config)
    if (gateway.registry.engine_ids() != ("codex",) or config.workspace_root != Path.cwd()
            or gateway.telegram.base != f"{server.origin}/bot{api.BOT}"
            or gateway.credentials.get("codex").get("base_url") != server.origin + "/v1"):
        await gateway.close()
        return 5
    server.task_running = lambda: check.running(config.database_path)
    job = asyncio.create_task(gateway.run())
    try:
        while not job.done():
            if guard.violation:
                return 5
            if state.error:
                return protocol_code(state)
            status = check.finished(config.database_path)
            if status and state.acknowledged:
                if status != ("ERROR" if guard.deny_launch else "DONE"):
                    return 6
                if guard.deny_launch:
                    if not (guard.attempts and state.failure_hint and state.terminal == "ERROR"
                            and not state.requests and not state.delivered):
                        return 14
                else:
                    if not state.complete():
                        return 14
                    health = await gateway.health.snapshot()
                    if (guard.attempts != 1 or health["gateway"] != "ok" or not health["db"]
                            or not health["engines"]["codex"]["healthy"]):
                        return 15
                    if not pinned_server_version(health["engines"]["codex"]["version"]):
                        return 16
                break
            await asyncio.sleep(0.05)
        else:
            return 6
    finally:
        gateway.stop_event.set()
        await asyncio.wait_for(job, timeout=8)
    if guard.violation:
        return 5
    if state.error:
        return protocol_code(state)
    if not check.valid(config.database_path, Path.cwd(), denied=guard.deny_launch):
        return 9
    if not workspace_ok(Path.cwd()):
        return 10
    return 0


def worker(deny_launch: bool) -> int:
    # Only the supervisor creates this interpreter, with a new cwd and an allowlisted environment.
    logging.disable(logging.CRITICAL)
    if not deny_launch and not can_launch():
        return 3
    root = Path.cwd().parent
    if (not sys.flags.isolated or Path.cwd() != root / "repo" or Path.home() != root / "home"
            or Path(os.environ["CODEX_HOME"]) != root / "home/.codex"
            or any(name in os.environ for name in ("OPENAI_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "CODEX_API_KEY"))):
        return 5
    try:
        binary = locked_bundle()
        if not deny_launch:
            version = subprocess.run([str(binary), "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=10, check=True).stdout.decode("ascii").strip()
            if version != f"codex-cli {api.VERSION}":
                return 4
    except Exception:
        return 4
    if not workspace_ok(Path.cwd()):
        return 10
    server = api.Fixtures()
    guard = LaunchGuard(server, binary, deny_launch)
    try:
        server.start()
        with contextlib.ExitStack() as stack:
            if deny_launch and sys.platform == "win32":
                # Python 3.10's platform.uname() shells out to `ver` for the startup
                # notice. Supply synthetic host metadata only in this negative worker.
                # The audit hook must continue to reject every actual shell or CLI.
                import platform
                from unittest.mock import patch

                host = platform.uname_result("Windows", "offline", "test", "0", "")
                stack.enter_context(patch.object(platform, "uname", return_value=host))
            return asyncio.run(asyncio.wait_for(exercise(root, guard), timeout=55))
    except (TimeoutError, asyncio.TimeoutError):
        return 11
    except sqlite3.Error:
        return 9
    except Exception:
        return 5 if guard.violation else 6
    finally:
        server.close()


def supervise(*, deny_launch: bool = False) -> int:
    if not deny_launch and not can_launch():
        return 3
    # Never consult TMP, HOME, PATH or the host's default credentials to choose a run directory.
    parent = HERE if os.name == "nt" else Path("/tmp")
    with tempfile.TemporaryDirectory(prefix="offline-flow-", dir=parent) as tmp:
        root = Path(tmp).resolve()
        repo = root / "repo"
        for folder in (repo, root / "tmp", root / "home/.codex"):
            folder.mkdir(mode=0o700, parents=True)
        (repo / "numbers.json").write_bytes(b"[2, 3, 5]\n")
        (root / "home/.codex/config.toml").write_text(CONFIG, encoding="utf-8")
        env = environment(root)
        if not deny_launch:
            # Stop project discovery at the disposable repository. No hooks, remotes or commits.
            subprocess.run(["/usr/bin/git", "init", "--quiet", "--template=", "."], cwd=repo, env=env,
                           check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5)
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from offline_flow.run import worker; "
                  "raise SystemExit(worker(sys.argv[2] == 'deny'))")
        command = [sys.executable, "-I", "-B", "-c", script, str(HERE.parent), "deny" if deny_launch else "exercise"]
        proc = subprocess.Popen(command, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=os.name == "posix")
        try:
            result = proc.wait(timeout=75)
            return result if result in CODES else 12
        except subprocess.TimeoutExpired:
            return 11
        finally:
            # The SDK normally closes its own app-server. Reap any remaining children on interruption too.
            if sys.platform != "win32":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            elif proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    try:
        result = 2 if sys.argv[1:] else supervise()
    except KeyboardInterrupt:
        result = 130
    except Exception:
        result = 12
    print(CODES[result])
    return result


if __name__ == "__main__":
    raise SystemExit(main())
