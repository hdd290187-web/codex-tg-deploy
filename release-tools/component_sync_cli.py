#!/usr/bin/env python3
"""Privileged CLI for upstream component sync, sandbox verification, signing, and rollback."""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for _extra in (PROJECT_ROOT / "deployment-center", PROJECT_ROOT / "gateway"):
    _extra_str = str(_extra)
    if _extra.is_dir() and _extra_str not in sys.path:
        sys.path.insert(0, _extra_str)

from codex_deploy.db import Database  # noqa: E402
from codex_deploy.services.component_sync import (  # noqa: E402
    CLAUDE_BASELINE_VERSION,
    CODEX_BASELINE_VERSION,
    DEFAULT_CLAUDE_RELEASES_URL,
    DEFAULT_PYPI_BASE,
    ComponentSyncEngine,
    HttpUpstreamFetcher,
    SyncOutcome,
)


def _default_path(env_key: str, fallback: str) -> Path:
    raw = os.getenv(env_key, "").strip()
    return Path(raw) if raw else Path(fallback)


def _build_engine(args: argparse.Namespace) -> ComponentSyncEngine:
    db = Database(args.database)
    fetcher = HttpUpstreamFetcher(pypi_base=args.pypi_base, claude_base=args.claude_base)
    return ComponentSyncEngine(
        db=db,
        release_dir=args.release_dir,
        private_key_path=args.private_key,
        public_key_path=args.public_key,
        upstream_fetcher=fetcher,
    )


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, list):
        if not payload:
            print("no pending component sync jobs")
            return
        for item in payload:
            print(f"[{item['status']}] action={item['action']} job={item['job_id']} {item['summary']}")
        return
    if isinstance(payload, dict) and "status" in payload and "summary" in payload:
        print(f"[{payload['status']}] action={payload.get('action', '')} job={payload.get('job_id', '')} {payload['summary']}")
        return
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Codex TG Deployment Center upstream component sync and signing CLI",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=_default_path("CODEX_DEPLOY_DATABASE", "/opt/codex-deploy/data/deploy.db"),
    )
    parser.add_argument(
        "--release-dir",
        type=Path,
        default=_default_path("CODEX_DEPLOY_RELEASES", "/opt/codex-deploy/releases"),
    )
    parser.add_argument(
        "--private-key",
        type=Path,
        default=_default_path("CODEX_DEPLOY_RELEASE_PRIVATE_KEY", "/opt/codex-deploy/keys/release-private.pem"),
    )
    parser.add_argument(
        "--public-key",
        type=Path,
        default=_default_path("CODEX_DEPLOY_PUBLIC_KEY", "/opt/codex-deploy/keys/release-public.pem"),
    )
    parser.add_argument(
        "--trigger-file",
        type=Path,
        default=_default_path("CODEX_DEPLOY_TRIGGER_FILE", "/opt/codex-deploy/data/component-sync.trigger"),
    )
    parser.add_argument("--pypi-base", default=DEFAULT_PYPI_BASE)
    parser.add_argument("--claude-base", default=DEFAULT_CLAUDE_RELEASES_URL)
    parser.add_argument("--json", action="store_true", dest="as_json", default=False)

    # Allow --json either before or after the subcommand without clobbering a leading --json.
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_cmd = subparsers.add_parser(
        "sync",
        parents=[json_parent],
        help="Drain queued jobs, or run upstream check if queue is empty",
    )
    sync_cmd.add_argument("--no-empty-check", action="store_true")

    check_cmd = subparsers.add_parser(
        "check",
        parents=[json_parent],
        help="Run an immediate upstream check and sandbox verification",
    )
    check_cmd.add_argument("--force", action="store_true")
    check_cmd.add_argument("--codex-version", default=None)
    check_cmd.add_argument("--claude-version", default=None)

    rollback_cmd = subparsers.add_parser(
        "rollback",
        parents=[json_parent],
        help="Verify and atomically roll back to a historical snapshot",
    )
    rollback_cmd.add_argument("--release-id", required=True)

    boot_cmd = subparsers.add_parser(
        "bootstrap",
        parents=[json_parent],
        help="Verify and sign the initial baseline components.json(.sig)",
    )
    boot_cmd.add_argument("--codex-version", default=CODEX_BASELINE_VERSION)
    boot_cmd.add_argument("--claude-version", default=CLAUDE_BASELINE_VERSION)
    boot_cmd.add_argument("--force", action="store_true")

    subparsers.add_parser(
        "verify",
        parents=[json_parent],
        help="Verify live releases/components.json against release-public.pem",
    )
    return parser


def _outcome_exit_code(outcome: SyncOutcome, *, allow_blocked: bool = False) -> int:
    if outcome.status in {"SUCCEEDED", "NO_UPDATE"}:
        return 0
    if allow_blocked and outcome.status == "BLOCKED":
        return 0
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "verify":
        engine = _build_engine(args)
        result = engine.verify_release_files()
        manifest = result.get("manifest")
        summary = {
            "present": bool(result["present"]),
            "signature_valid": bool(result["signature_valid"]),
            "sha256": result.get("sha256"),
            "release_id": manifest.get("release_id") if isinstance(manifest, dict) else None,
            "codex_version": (
                manifest["codex"].get("version")
                if isinstance(manifest, dict) and isinstance(manifest.get("codex"), dict)
                else None
            ),
            "claude_version": (
                manifest["claude"].get("version")
                if isinstance(manifest, dict) and isinstance(manifest.get("claude"), dict)
                else None
            ),
        }
        _emit(summary, as_json=args.as_json)
        return 0 if (summary["present"] and summary["signature_valid"]) else 1

    engine = _build_engine(args)

    if args.command == "sync":
        outcomes = engine.process_pending_jobs(
            check_if_empty=not args.no_empty_check,
            requested_by="systemd",
        )
        _emit([item.to_dict() for item in outcomes], as_json=args.as_json)
        return 1 if any(_outcome_exit_code(item, allow_blocked=True) != 0 for item in outcomes) else 0

    if args.command == "check":
        outcome = engine.run_check_job(
            requested_by="cli",
            force=args.force,
            codex_version=args.codex_version,
            claude_version=args.claude_version,
        )
        _emit(outcome.to_dict(), as_json=args.as_json)
        return _outcome_exit_code(outcome)

    if args.command == "rollback":
        outcome = engine.run_rollback_job(args.release_id, requested_by="cli")
        _emit(outcome.to_dict(), as_json=args.as_json)
        return _outcome_exit_code(outcome)

    if args.command == "bootstrap":
        outcome = engine.run_check_job(
            requested_by="bootstrap",
            force=args.force,
            codex_version=args.codex_version,
            claude_version=args.claude_version,
        )
        _emit(outcome.to_dict(), as_json=args.as_json)
        return _outcome_exit_code(outcome)

    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
