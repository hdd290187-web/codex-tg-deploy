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
for _extra in (PROJECT_ROOT / "deployment-center", PROJECT_ROOT / "gateway", PROJECT_ROOT / "release-tools"):
    _extra_str = str(_extra)
    if _extra.is_dir() and _extra_str not in sys.path:
        sys.path.insert(0, _extra_str)

from component_probe import ProbeClient  # noqa: E402
from release_i18n import Parser, arguments, run, text  # noqa: E402

from codex_deploy.db import Database  # noqa: E402
from codex_deploy.services.component_sync import (  # noqa: E402
    CLAUDE_BASELINE_VERSION,
    CODEX_BASELINE_VERSION,
    DEFAULT_CLAUDE_RELEASES_URL,
    DEFAULT_PYPI_BASE,
    ComponentSyncEngine,
    HttpUpstreamFetcher,
    SyncOutcome,
    _exclusive_file_lock,
    _read_and_verify_manifest,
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
        sandbox_verifier=ProbeClient()
        if (
            os.getenv("CODEX_DEPLOY_ISOLATED_PROBE") == "1" or PROJECT_ROOT.parent == Path("/opt/codex-deploy/versions")
        )
        else None,
    )


def _emit(payload: Any, *, as_json: bool, locale: str = "en") -> None:
    if as_json or (isinstance(payload, dict) and "signature_valid" in payload):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if not as_json:
            print(text("sync.valid" if payload["signature_valid"] else "sync.invalid", locale), file=sys.stderr)
        return
    if not payload:
        print(text("sync.none", locale))
    for item in payload if isinstance(payload, list) else [payload]:
        print(
            text(
                "sync.outcome",
                locale,
                status=item["status"],
                action=item["action"],
                job=item["job_id"],
                codex=item.get("codex_version") or "-",
                claude=item.get("claude_version") or "-",
                release=item.get("release_id") or "-",
                message=text("sync." + item["status"], locale),
            )
        )


def build_parser(locale: str = "en") -> argparse.ArgumentParser:
    parser = Parser(locale=locale, description=text("sync.help", locale))
    for flag, env, default, key in (
        ("--database", "CODEX_DEPLOY_DATABASE", "data/deploy.db", "sync.database"),
        ("--release-dir", "CODEX_DEPLOY_RELEASES", "releases", "release.dir"),
        ("--private-key", "CODEX_DEPLOY_RELEASE_PRIVATE_KEY", "keys/release-private.pem", "sync.private"),
        ("--public-key", "CODEX_DEPLOY_PUBLIC_KEY", "keys/release-public.pem", "sync.public"),
        ("--trigger-file", "CODEX_DEPLOY_TRIGGER_FILE", "data/component-sync.trigger", "sync.trigger"),
    ):
        parser.add_argument(
            flag, type=Path, default=_default_path(env, "/opt/codex-deploy/" + default), help=parser.t(key)
        )
    parser.add_argument("--pypi-base", default=DEFAULT_PYPI_BASE, help=parser.t("sync.pypi"))
    parser.add_argument("--claude-base", default=DEFAULT_CLAUDE_RELEASES_URL, help=parser.t("sync.claude"))
    parser.add_argument("--json", action="store_true", dest="as_json", default=False, help=parser.t("sync.json"))

    class CommandParser(Parser):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(locale=locale, **kwargs)

    sub = parser.add_subparsers(dest="command", required=True, parser_class=CommandParser)
    for name in ("sync", "scheduled", "check", "rollback", "bootstrap", "verify"):
        # The existing localized empty-queue check description applies only to the scheduled job.
        key = {"sync": "empty", "scheduled": "sync"}.get(name, name)
        help_text = parser.t("sync." + key)
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.add_argument(
            "--json", action="store_true", dest="as_json", default=argparse.SUPPRESS, help=parser.t("sync.json")
        )
        if name == "sync":
            command.add_argument("--no-empty-check", action="store_true", help=parser.t("sync.empty"))
        if name == "rollback":
            command.add_argument("--release-id", required=True, help=parser.t("sync.release_id"))
        if name in {"check", "bootstrap"}:
            command.add_argument("--force", action="store_true", help=parser.t("sync.force"))
            command.add_argument(
                "--codex-version",
                default=CODEX_BASELINE_VERSION if name == "bootstrap" else None,
                help=parser.t("sync.codex_version"),
            )
            command.add_argument(
                "--claude-version",
                default=CLAUDE_BASELINE_VERSION if name == "bootstrap" else None,
                help=parser.t("sync.claude_version"),
            )
    return parser


def _outcome_exit_code(outcome: SyncOutcome, *, allow_blocked: bool = False) -> int:
    if outcome.status in {"SUCCEEDED", "NO_UPDATE"}:
        return 0
    if allow_blocked and outcome.status == "BLOCKED":
        return 0
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    args = build_parser(locale).parse_args(raw)

    if args.command == "verify":
        result = _read_and_verify_manifest(args.release_dir, args.public_key)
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
        _emit(summary, as_json=args.as_json, locale=locale)
        return 0 if (summary["present"] and summary["signature_valid"]) else 1

    engine = _build_engine(args)

    if args.command in {"sync", "scheduled"}:
        # A trigger is just a wakeup, even if it survived a failed commit. Keep
        # --no-empty-check as a compatible spelling of the queue-only default.
        outcomes = engine.process_pending_jobs(check_if_empty=args.command == "scheduled")
        _emit([item.to_dict() for item in outcomes], as_json=args.as_json, locale=locale)
        return 1 if any(_outcome_exit_code(item, allow_blocked=True) != 0 for item in outcomes) else 0

    # The queue already holds the same lock. Direct CLI jobs must not interleave
    # with a timer- or path-triggered publication or rollback.
    with _exclusive_file_lock(engine.lock_path):
        if args.command in {"check", "bootstrap"}:
            outcome = engine.run_check_job(
                requested_by="bootstrap" if args.command == "bootstrap" else "cli",
                force=args.force,
                codex_version=args.codex_version,
                claude_version=args.claude_version,
            )
        elif args.command == "rollback":
            outcome = engine.run_rollback_job(args.release_id, requested_by="cli")
        else:
            return 2  # pragma: no cover
    _emit(outcome.to_dict(), as_json=args.as_json, locale=locale)
    return _outcome_exit_code(outcome)


if __name__ == "__main__":
    run(main)
