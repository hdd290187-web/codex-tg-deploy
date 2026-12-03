#!/usr/bin/env python3
"""Conservative release retention for Gateway releases and archived component snapshots."""
from __future__ import annotations

import argparse
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
DEFAULT_RELEASES: Final[Path] = ROOT / "releases"
GATEWAY_MANIFEST_RE: Final[re.Pattern[str]] = re.compile(r"^codex-tg-(\d+)\.(\d+)\.(\d+)\.json$")
COMPONENT_HISTORY_RE: Final[re.Pattern[str]] = re.compile(r"^components-(.+)\.json$")
PROTECTED_ROOT_FILES: Final[frozenset[str]] = frozenset(
    {"latest.json", "latest.json.sig", "components.json", "components.json.sig"}
)


def gateway_versions(release_dir: Path) -> list[tuple[tuple[int, int, int], Path]]:
    values: list[tuple[tuple[int, int, int], Path]] = []
    if not release_dir.is_dir():
        return values
    for path in release_dir.glob("codex-tg-*.json"):
        match = GATEWAY_MANIFEST_RE.fullmatch(path.name)
        if match:
            ver = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
            values.append((ver, path))
    return sorted(values, key=lambda item: item[0], reverse=True)


def _active_component_release_id(release_dir: Path) -> str | None:
    comp_file = release_dir / "components.json"
    if not comp_file.is_file():
        return None
    try:
        data = json.loads(comp_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        release_id = data.get("release_id")
        if isinstance(release_id, str):
            return release_id
    return None


def plan(
    release_dir: Path = DEFAULT_RELEASES,
    *,
    keep: int = 5,
    keep_components: int = 10,
) -> tuple[set[str], list[Path], set[str], list[Path]]:
    keep = max(1, keep)
    keep_components = max(1, keep_components)

    rows = gateway_versions(release_dir)
    retained_gateway: set[str] = {".".join(map(str, version)) for version, _ in rows[:keep]}
    latest_file = release_dir / "latest.json"
    if latest_file.is_file():
        try:
            latest_ver = json.loads(latest_file.read_text(encoding="utf-8")).get("version")
            if isinstance(latest_ver, str) and latest_ver:
                retained_gateway.add(latest_ver)
        except (OSError, ValueError):
            pass

    protected_gateway_files: set[str] = set(PROTECTED_ROOT_FILES)
    for version in retained_gateway:
        protected_gateway_files.update(
            {
                f"codex-tg-{version}.json",
                f"codex-tg-{version}.json.sig",
                f"codex-tg-{version}.tar.gz",
            }
        )

    remove_gateway: list[Path] = []
    if release_dir.is_dir():
        for path in sorted(release_dir.iterdir()):
            if path.name in protected_gateway_files or not path.is_file():
                continue
            if path.name.startswith("codex-tg-"):
                remove_gateway.append(path)

    retained_components: set[str] = set()
    active_comp = _active_component_release_id(release_dir)
    if active_comp:
        retained_components.add(active_comp)

    history_dir = release_dir / "history"
    remove_components: list[Path] = []
    if history_dir.is_dir():
        manifests: list[tuple[float, str, Path]] = []
        for path in history_dir.glob("components-*.json"):
            match = COMPONENT_HISTORY_RE.fullmatch(path.name)
            if match:
                manifests.append((path.stat().st_mtime, match.group(1), path))
        manifests.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, rid, _ in manifests[:keep_components]:
            retained_components.add(rid)

        protected_history_files: set[str] = set()
        for rid in retained_components:
            protected_history_files.add(f"components-{rid}.json")
            protected_history_files.add(f"components-{rid}.json.sig")

        for path in sorted(history_dir.iterdir()):
            if not path.is_file() or path.name in protected_history_files:
                continue
            if path.name.startswith("components-"):
                remove_components.append(path)

    return retained_gateway, remove_gateway, retained_components, remove_components


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prune old Gateway releases and component history snapshots")
    parser.add_argument("--release-dir", type=Path, default=DEFAULT_RELEASES)
    parser.add_argument("--keep", type=int, default=5)
    parser.add_argument("--keep-components", type=int, default=10)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    retained_gw, remove_gw, retained_comp, remove_comp = plan(
        args.release_dir,
        keep=args.keep,
        keep_components=args.keep_components,
    )
    all_remove = [*remove_gw, *remove_comp]
    print("Retaining Gateway releases:", ", ".join(sorted(retained_gw)) or "(none)")
    print("Retaining Component snapshots:", ", ".join(sorted(retained_comp)) or "(none)")
    print("Removal candidates:", len(all_remove))
    for path in all_remove:
        print(path)
    if args.apply:
        for path in all_remove:
            path.unlink(missing_ok=True)
        print("Applied pruning. Protected latest.json(.sig), components.json(.sig), and active history snapshot.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
