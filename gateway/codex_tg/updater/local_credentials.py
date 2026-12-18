"""Bind an engine locally without exposing credentials to Telegram or process arguments."""

from __future__ import annotations

import getpass
import os
import stat
import subprocess
import sys
import warnings
from collections.abc import Sequence
from pathlib import Path

if __name__ == "__main__" and not __package__:
    if not sys.flags.isolated:
        raise SystemExit("Use python -I")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from codex_tg.activity import acquire_activity
from codex_tg.credentials import Credentials, normalized_endpoint, official_base_url, validate_url
from codex_tg.storage import UnifiedStorage
from codex_tg.updater import host
from codex_tg.updater.messages import CommandParser, language, text


def _host_ready(data: Path) -> bool:
    """Only the installed, stopped service owner can change its own vault."""
    if sys.platform != "linux" or not sys.flags.isolated or not sys.stdin.isatty():
        return False
    import pwd

    uid = os.geteuid()
    if not uid or uid != pwd.getpwnam(host.ACCOUNT).pw_uid:
        return False
    if data.is_symlink() or not data.is_dir() or data.resolve() != data:
        return False
    for location in (data, data / "gateway.db", data / "credentials.json"):
        info = location.lstat()
        if info.st_uid != uid or info.st_mode & 0o022:
            return False
        if location != data and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            return False
    state = subprocess.run(
        ["/usr/bin/systemctl", "show", host.SERVICE, "--property=ActiveState", "--value"],
        capture_output=True,
        timeout=10,
        env={"PATH": host.SYSTEM_PATH, "LANG": "C"},
    )
    return state.returncode == 0 and state.stdout.strip() == b"inactive"


def _bind(data: Path, engine: str, method: str, locale: str) -> int:
    if method == "login" and engine != "codex":
        raise ValueError("invalid login mode")
    if method == "custom":
        address = validate_url(input(text("bind.address", locale)))
    else:
        address = "" if method == "login" else official_base_url(engine)
    # Do not echo a URL which itself embeds a secret or reuse any previous secret.
    if address and any(ord(ch) > 126 for ch in address):
        raise ValueError("use an ASCII service address")
    destination = address if address else text("bind.login", locale)
    if input(text("bind.confirm", locale, engine=engine, target=destination)).strip() != engine:
        print(text("bind.cancel", locale), file=sys.stderr)
        return 2
    key = ""
    if method != "login":
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass(text("bind.key", locale))
    endpoint = normalized_endpoint(engine, address, key, "login" if method == "login" else "api_key")
    if not _host_ready(data):
        raise RuntimeError("service changed during input")
    lock = acquire_activity(data, exclusive=True)
    if lock is None:
        raise RuntimeError("maintenance in progress")
    with lock, UnifiedStorage(data / "gateway.db") as store:
        if store.tasks.list_active() or store.tasks.queue_count() or store.artifacts.delivery_busy():
            print(text("bind.busy", locale), file=sys.stderr)
            return 1
        vault = Credentials(data / "credentials.json")
        if key and any(
            entry.get("api_key") == endpoint["api_key"]
            and (entry.get("base_url"), entry.get("engine")) != (endpoint["base_url"], engine)
            for entry in vault.data["versions"].values()
        ):
            print(text("bind.reuse", locale), file=sys.stderr)
            return 1
        # Record an unverified status first. A crash must never label the new key verified.
        store.db.set_meta(f"endpoint_state:{engine}", "UNTESTED")
        vault.save(engine, endpoint["base_url"], endpoint["api_key"], endpoint["auth"])
    print(text("bind.saved", locale, engine=engine))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    options = CommandParser(add_help=False, allow_abbrev=False)
    options.add_argument("--locale", choices=("en", "zh-CN"))
    locale = language(options.parse_known_args(argv)[0].locale)
    parser = CommandParser(locale=locale, description=text("bind.help", locale), allow_abbrev=False)
    parser.add_argument("--locale", choices=("en", "zh-CN"), help=text("source.locale", locale))
    parser.add_argument("engine", choices=("codex", "claude"))
    parser.add_argument("method", choices=("login", "api", "custom"))
    args = parser.parse_args(argv)
    data = host.ROOT / "data"
    try:
        if not _host_ready(data):
            print(text("bind.stopped", locale), file=sys.stderr)
            return 1
        return _bind(data, args.engine, args.method, locale)
    except (EOFError, KeyboardInterrupt):
        print(text("bind.cancel", locale), file=sys.stderr)
        return 2
    except Exception as exc:
        # Never include input, exception text, endpoint URLs or credential paths.
        print("BIND_FAILED: " + text("bind.failed", locale, reason=type(exc).__name__), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
