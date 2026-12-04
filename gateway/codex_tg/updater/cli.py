"""Command-line entrypoint for the independent ``codex-tg-updater`` service."""
from __future__ import annotations

import argparse
import os
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from .io_ops import sanitize_detail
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
    parser = argparse.ArgumentParser(
        prog="codex-tg-updater",
        description="Ed25519-verified atomic updater for Codex TG Gateway, Codex, and Claude Code.",
    )
    parser.add_argument(
        "--mode",
        choices=("normal", "gateway", "force", "codex", "claude", "all"),
        default="normal",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    initial_paths = UpdaterPaths.from_env(os.environ)
    merged_env = _load_env_file_defaults(initial_paths.env_file, os.environ)
    paths = UpdaterPaths.from_env(merged_env)
    release_base = merged_env.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/")
    service = UpdaterService(paths, release_base, env=merged_env)
    try:
        outcome = service.run(args.mode)
    except Exception as exc:
        safe = sanitize_detail(str(exc), credentials_path=paths.credentials_path, env=merged_env)
        print(f"UPDATER_FAILED: {safe}", file=sys.stderr)
        return 1
    return 0 if outcome.state in {"SUCCESS", "SKIPPED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
