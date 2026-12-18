"""Command-line entrypoint for the independent ``codex-tg-updater`` service."""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from . import host
from .io_ops import sanitize_detail
from .messages import CommandParser, text
from .models import UpdaterPaths
from .workflows import UpdaterService


def _load_env_file_defaults(env_file: Path, base_env: Mapping[str, str]) -> dict[str, str]:
    """Merge missing variables from ``env_file`` without overriding explicit ``base_env`` values."""
    merged = dict(base_env)
    if not env_file.is_file():
        return merged
    try:
        raw_lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return merged
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        if not key or key in merged:
            continue
        try:
            parts = shlex.split(raw_value)
            merged[key] = parts[0] if parts else ""
        except ValueError:
            merged[key] = raw_value.strip().strip('"').strip("'")
    return merged


def main(argv: Sequence[str] | None = None) -> int:
    parser = CommandParser(
        prog="codex-tg-updater",
        description=text("update.help"),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--mode",
        choices=("normal", "gateway", "force", "codex", "claude", "all"),
        default="normal",
        help=text("update.mode"),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    initial_paths = UpdaterPaths.from_env(os.environ)
    production = initial_paths.env_file == host.ENV
    # A local administrator's shell may contain unrelated service credentials. The managed
    # file owns provider, Telegram and release settings. Keep only explicit CLI/test controls.
    inherited = {key: os.environ[key] for key in (
        "CODEX_TG_LANGUAGE", "CODEX_TG_FORCE_SELFTEST_FAIL", "CODEX_TG_TEST_PIP_FIND_LINKS",
        "CODEX_TG_TEST_NO_INDEX", "CODEX_TG_TEST_PIP_INDEX_URL", "PIP_CACHE_DIR",
    ) if key in os.environ} if production else dict(os.environ)
    paths = initial_paths
    merged_env = inherited
    try:
        if production:
            host.require_root()
            host.check_directory(host.ROOT)
        with host.maintenance_lock(host.ROOT) if production else contextlib.nullcontext():
            if production:
                # Re-evaluate the installed generation after queuing, under the same
                # lock as install/rollback/uninstall. A pending recovery wins.
                host.check_layout()
                if any((host.ROOT / name).exists() for name in ("pending.json", "failed-install.json")):
                    raise RuntimeError("PENDING_RECOVERY")
                host.check_file(host.ENV, private=True, must_exist=True)
                marker = host.ROOT / "installation.json"
                if not marker.is_file() or json.loads(marker.read_bytes()).get("uninstalled"):
                    raise RuntimeError("NO_INSTALLATION")
            merged_env = _load_env_file_defaults(initial_paths.env_file, inherited)
            paths = UpdaterPaths(codex_home=host.HOME / ".codex") if production else UpdaterPaths.from_env(merged_env)
            if production:
                merged_env["PATH"] = host.SYSTEM_PATH
                merged_env["HOME"] = str(host.HOME)
                merged_env["CODEX_HOME"] = str(paths.codex_home)
            release_base = merged_env.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/")
            service = UpdaterService(paths, release_base, env=merged_env)
            outcome = service.run(args.mode)
    except Exception as exc:
        safe = sanitize_detail(str(exc), credentials_path=paths.credentials_path, env=merged_env)
        print("UPDATER_FAILED: " + text("update.cli_error", merged_env.get("CODEX_TG_LANGUAGE"), reason=safe), file=sys.stderr)
        return 1
    print(outcome.detail)
    return 0 if outcome.state in {"SUCCESS", "SKIPPED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
