#!/usr/bin/env python3
"""Conservative retention for signed Gateway releases and component snapshots."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "release-tools"))

from release import SEMVER, release_lock  # noqa: E402
from release_fs import check_path, read_file  # noqa: E402
from release_i18n import Parser, ToolError, arguments, run, text  # noqa: E402

DEFAULT_RELEASES = ROOT / "releases"
GATEWAY_MANIFEST_RE = re.compile(r"codex-tg-([0-9]+)\.([0-9]+)\.([0-9]+)\.json")
COMPONENT_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
COMPONENT_HISTORY_RE = re.compile(rf"components-({COMPONENT_ID.pattern})\.json")


def gateway_versions(release_dir: Path) -> list[tuple[tuple[int, int, int], Path]]:
    values: list[tuple[tuple[int, int, int], Path]] = []
    if not check_path(release_dir, directory=True):
        return values
    for path in release_dir.glob("codex-tg-*.json"):
        match = GATEWAY_MANIFEST_RE.fullmatch(path.name)
        if match and SEMVER.fullmatch(".".join(match.groups())) and check_path(path):
            values.append(((int(match[1]), int(match[2]), int(match[3])), path))
    return sorted(values, key=lambda item: item[0], reverse=True)


def _pointer(path: Path, key: str, pattern: re.Pattern[str]) -> str:
    try:
        value = json.loads(read_file(path))[key]
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ToolError("file.invalid", path=path) from None
    return value


def plan(
    release_dir: Path = DEFAULT_RELEASES,
    *,
    keep: int = 5,
    keep_components: int = 10,
) -> tuple[set[str], list[Path], set[str], list[Path]]:
    rows = gateway_versions(release_dir)
    versions = [".".join(map(str, version)) for version, _ in rows]
    retained = set(versions[: max(1, keep)])
    latest = release_dir / "latest.json"
    if rows or check_path(latest):
        retained.add(_pointer(latest, "version", SEMVER))
    remove_gateway = [
        p
        for version in versions
        if version not in retained
        for suffix in (".json", ".json.sig", ".tar.gz")
        if check_path(p := release_dir / f"codex-tg-{version}{suffix}")
    ]
    history = release_dir / "history"
    manifests: list[tuple[int, str]] = []
    if check_path(history, directory=True):
        for path in history.glob("components-*.json"):
            match = COMPONENT_HISTORY_RE.fullmatch(path.name)
            if match and check_path(path):
                manifests.append((path.stat().st_mtime_ns, match[1]))
    manifests.sort(reverse=True)
    snapshots = {rid for _, rid in manifests[: max(1, keep_components)]}
    live = release_dir / "components.json"
    if manifests or check_path(live):
        snapshots.add(_pointer(live, "release_id", COMPONENT_ID))
    remove_components = [
        p
        for _, rid in manifests
        if rid not in snapshots
        for suffix in (".json", ".json.sig")
        if check_path(p := history / f"components-{rid}{suffix}")
    ]
    return retained, remove_gateway, snapshots, remove_components


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("prune.help", locale))
    parser.add_argument("--release-dir", type=Path, default=DEFAULT_RELEASES, help=parser.t("release.dir"))
    parser.add_argument("--keep", type=int, default=5, help=parser.t("prune.keep"))
    parser.add_argument("--keep-components", type=int, default=10, help=parser.t("prune.components"))
    parser.add_argument("--apply", action="store_true", help=parser.t("prune.apply"))
    args = parser.parse_args(raw)
    with release_lock(args.release_dir) if args.apply else nullcontext():
        # The signer creates this intent before checking our lock. Even after a
        # crash, keep both the old and proposed archives until SQLite is reconciled.
        pending = args.release_dir / ".component-sync.pending"
        if args.apply and check_path(pending):
            raise ToolError("release.busy", path=pending)
        retained, gateway, components, history = plan(
            args.release_dir, keep=args.keep, keep_components=args.keep_components
        )
        remove = [*gateway, *history]
        print(parser.t("prune.gateway", items=", ".join(sorted(retained)) or parser.t("prune.none")))
        print(parser.t("prune.history", items=", ".join(sorted(components)) or parser.t("prune.none")))
        print(parser.t("prune.count", count=len(remove)))
        for path in remove:
            print(path)
        if args.apply:
            for path in remove:
                if check_path(path):
                    path.unlink()
            print(parser.t("prune.done"))
    return 0


if __name__ == "__main__":
    run(main)
