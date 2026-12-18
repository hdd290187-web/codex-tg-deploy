"""CLI helper subcommands invoked by ``installer/install.sh`` for verified component & health steps."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import host
from .crypto import (
    parse_components_manifest,
    parse_gateway_manifest,
    safe_extract,
    verify_ed25519_file,
)
from .io_ops import atomic_write_bytes, sanitize_detail
from .messages import CommandParser, language, text
from .probe import wait_healthy
from .runtime import (
    activate_claude_binary,
    filter_requirements_without_codex,
    install_verified_codex_wheels,
    prepare_claude_binary,
    venv_python_path,
)

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _cmd_verify_manifests(args: argparse.Namespace) -> int:
    verify_ed25519_file(args.public_key, args.gateway_manifest, args.gateway_sig)
    gw = parse_gateway_manifest(args.gateway_manifest.read_bytes())
    if args.expected_version and gw.version != args.expected_version:
        raise RuntimeError(
            f"release version mismatch: expected {args.expected_version}, got {gw.version}"
        )
    output: dict[str, object] = {
        "gateway_version": gw.version,
        "archive": gw.archive,
        "sha256": gw.sha256,
        "size": gw.size,
    }
    if args.components_manifest is not None:
        if args.components_sig is None:
            raise RuntimeError("--components-sig is required when --components-manifest is provided")
        verify_ed25519_file(args.public_key, args.components_manifest, args.components_sig)
        comp = parse_components_manifest(args.components_manifest.read_bytes())
        output["codex_version"] = comp.codex.version
        output["claude_version"] = comp.claude.version
        output["components_release_id"] = comp.release_id
    print(json.dumps(output, ensure_ascii=False))
    return 0


def _cmd_filter_requirements(args: argparse.Namespace) -> int:
    filter_requirements_without_codex(args.input, args.output)
    return 0


def _cmd_safe_extract(args: argparse.Namespace) -> int:
    safe_extract(args.archive, args.destination)
    return 0


def _cmd_install_codex(args: argparse.Namespace) -> int:
    verify_ed25519_file(args.public_key, args.components_manifest, args.components_sig)
    components = parse_components_manifest(args.components_manifest.read_bytes())
    python = args.python or venv_python_path(args.release / ".venv")
    env = host.clean_build_env(os.environ)
    env["HOME"] = str(args.release.parent)
    if args.work_dir is not None:
        versions = install_verified_codex_wheels(
            python,
            args.release,
            components.codex,
            env,
            args.work_dir,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="codex-tg-install-codex-") as tmp_name:
            versions = install_verified_codex_wheels(
                python,
                args.release,
                components.codex,
                env,
                Path(tmp_name),
            )
    print(json.dumps(versions, ensure_ascii=False))
    return 0


def _cmd_install_claude(args: argparse.Namespace) -> int:
    verify_ed25519_file(args.public_key, args.components_manifest, args.components_sig)
    components = parse_components_manifest(args.components_manifest.read_bytes())
    prepared = prepare_claude_binary(components.claude, args.claude_root)
    if not args.no_activate:
        activate_claude_binary(prepared, args.claude_root)
    print(str(prepared))
    return 0


def _cmd_activate_claude(args: argparse.Namespace) -> int:
    activate_claude_binary(args.target, args.claude_root)
    return 0


def _cmd_check_health(args: argparse.Namespace) -> int:
    check_service = (lambda: True) if args.skip_systemctl else None
    payload = wait_healthy(
        args.expected_version,
        health_port=args.port,
        timeout_attempts=1 if args.once else args.attempts,
        poll_interval=args.interval,
        check_service_active=check_service,
    )
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _cmd_sanitize_log(args: argparse.Namespace) -> int:
    raw = args.raw.read_text(encoding="utf-8", errors="replace") if args.raw.is_file() else ""
    extra_secrets: list[str] = []
    if args.claim is not None and args.claim.is_file():
        try:
            claim = json.loads(args.claim.read_text(encoding="utf-8"))
            if isinstance(claim, dict):
                for key in ("api_key", "claude_api_key", "telegram_bot_token", "installation_token"):
                    val = str(claim.get(key) or "")
                    if len(val) >= 6:
                        extra_secrets.append(val)
        except ValueError:
            pass
    cleaned = sanitize_detail(raw, extra_secrets=extra_secrets)
    cleaned = _ANSI_RE.sub("", cleaned).replace("\x00", "")[-65536:]
    atomic_write_bytes(args.output, cleaned.encode("utf-8"), mode=0o600)
    lines = [re.sub(r"\s+", " ", line).strip() for line in cleaned.splitlines() if line.strip()]
    summary = " | ".join(lines[-4:]) if lines else args.fallback
    print(summary[-args.max_chars :])
    return 0


def _build_parser(locale: str | None = None) -> argparse.ArgumentParser:
    parser = CommandParser(
        prog="python -m codex_tg.updater.install_helper", locale=locale,
        description=text("install_helper.help", locale), allow_abbrev=False,
    )
    parser.add_argument("--locale", choices=("en", "zh-CN"), default=locale, help=text("source.locale", locale))

    class SubcommandParser(CommandParser):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(locale=locale, allow_abbrev=False, **kwargs)

    sub = parser.add_subparsers(dest="command", required=True, parser_class=SubcommandParser)

    p_verify = sub.add_parser("verify-manifests")
    p_verify.add_argument("--public-key", type=Path, required=True)
    p_verify.add_argument("--gateway-manifest", type=Path, required=True)
    p_verify.add_argument("--gateway-sig", type=Path, required=True)
    p_verify.add_argument("--expected-version", default="")
    p_verify.add_argument("--components-manifest", type=Path, default=None)
    p_verify.add_argument("--components-sig", type=Path, default=None)

    p_filter = sub.add_parser("filter-requirements")
    p_filter.add_argument("--input", type=Path, required=True)
    p_filter.add_argument("--output", type=Path, required=True)

    p_extract = sub.add_parser("safe-extract")
    p_extract.add_argument("--archive", type=Path, required=True)
    p_extract.add_argument("--destination", type=Path, required=True)

    p_codex = sub.add_parser("install-codex")
    p_codex.add_argument("--release", type=Path, required=True)
    p_codex.add_argument("--components-manifest", type=Path, required=True)
    p_codex.add_argument("--components-sig", type=Path, required=True)
    p_codex.add_argument("--public-key", type=Path, required=True)
    p_codex.add_argument("--python", type=Path, default=None)
    p_codex.add_argument("--work-dir", type=Path, default=None)

    p_claude = sub.add_parser("install-claude")
    p_claude.add_argument("--claude-root", type=Path, required=True)
    p_claude.add_argument("--components-manifest", type=Path, required=True)
    p_claude.add_argument("--components-sig", type=Path, required=True)
    p_claude.add_argument("--public-key", type=Path, required=True)
    p_claude.add_argument("--no-activate", action="store_true")

    p_act_claude = sub.add_parser("activate-claude")
    p_act_claude.add_argument("--target", type=Path, required=True)
    p_act_claude.add_argument("--claude-root", type=Path, required=True)

    p_health = sub.add_parser("check-health")
    p_health.add_argument("--expected-version", required=True)
    p_health.add_argument("--port", type=int, default=None)
    p_health.add_argument("--attempts", type=int, default=30)
    p_health.add_argument("--interval", type=float, default=2.0)
    p_health.add_argument("--once", action="store_true")
    p_health.add_argument("--skip-systemctl", action="store_true")

    p_log = sub.add_parser("sanitize-log")
    p_log.add_argument("--claim", type=Path, default=None)
    p_log.add_argument("--raw", type=Path, required=True)
    p_log.add_argument("--output", type=Path, required=True)
    p_log.add_argument("--fallback", default=text("install_helper.empty", locale))
    p_log.add_argument("--max-chars", type=int, default=260)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    lang = CommandParser(add_help=False, allow_abbrev=False)
    lang.add_argument("--locale", choices=("en", "zh-CN"))
    parser = _build_parser(language(lang.parse_known_args(argv)[0].locale))
    args = parser.parse_args(list(argv) if argv is not None else None)
    handlers = {
        "verify-manifests": _cmd_verify_manifests,
        "filter-requirements": _cmd_filter_requirements,
        "safe-extract": _cmd_safe_extract,
        "install-codex": _cmd_install_codex,
        "install-claude": _cmd_install_claude,
        "activate-claude": _cmd_activate_claude,
        "check-health": _cmd_check_health,
        "sanitize-log": _cmd_sanitize_log,
    }
    try:
        return handlers[args.command](args)
    except Exception as exc:
        print("INSTALL_HELPER_FAILED: " + text("install_helper.failed", args.locale, reason=sanitize_detail(str(exc))), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
