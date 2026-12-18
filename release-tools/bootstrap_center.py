#!/usr/bin/env python3
"""Initialize a private systemd EnvironmentFile for an operator-owned center."""

from __future__ import annotations

import base64
import getpass
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from argon2 import PasswordHasher

sys.path.insert(0, str(Path(__file__).resolve().parent))

from center_source import center_url  # noqa: E402
from release_fs import check_path, write_exclusive  # noqa: E402
from release_i18n import Parser, ToolError, arguments, run, text  # noqa: E402

DEFAULT_TARGET = Path("/etc/codex-deploy.env")


def encoded_random(size: int = 32) -> str:
    return base64.urlsafe_b64encode(os.urandom(size)).decode("ascii")


def build_env_lines(
    *,
    password_hash: str,
    public_base_url: str,
    data_dir: str,
    releases_dir: str,
    keys_dir: str,
    installer_path: str,
) -> list[str]:
    canonical = center_url(public_base_url)
    for path in (data_dir, releases_dir, keys_dir, installer_path):
        if (
            not re.fullmatch(r"/[a-zA-Z0-9_./+-]+", path)
            or any(p in {"", ".", ".."} for p in path.rstrip("/").split("/")[1:])
            or not path.rstrip("/")
        ):
            raise ToolError("env.path")
    if not re.fullmatch(r"\$argon2id\$[A-Za-z0-9$=,+/]+", password_hash):
        raise ToolError("env.password")
    data_base = data_dir.rstrip("/")
    keys_base = keys_dir.rstrip("/")
    return [
        f'CODEX_DEPLOY_PASSWORD_HASH="{password_hash}"',
        f'CODEX_DEPLOY_MASTER_KEY="{encoded_random()}"',
        f'CODEX_DEPLOY_TOKEN_PEPPER="{encoded_random()}"',
        f'PUBLIC_BASE_URL="{canonical}"',
        f'CODEX_DEPLOY_DATABASE="{data_base}/deploy.db"',
        f'CODEX_DEPLOY_RELEASES="{releases_dir.rstrip("/")}"',
        f'CODEX_DEPLOY_INSTALLER="{installer_path}"',
        f'CODEX_DEPLOY_PUBLIC_KEY="{keys_base}/release-public.pem"',
        f'CODEX_DEPLOY_CONFIG_PRIVATE_KEY="{keys_base}/config-template-private.pem"',
        f'CODEX_DEPLOY_CONFIG_PUBLIC_KEY="{keys_base}/config-template-public.pem"',
        f'CODEX_DEPLOY_TRIGGER_FILE="{data_base}/component-sync.trigger"',
    ]


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("env.help", locale))
    parser.add_argument("--output", type=Path, default=DEFAULT_TARGET, help=parser.t("env.output"))
    parser.add_argument("--public-base-url", default=os.environ.get("PUBLIC_BASE_URL", ""), help=parser.t("env.url"))
    parser.add_argument("--data-dir", default="/opt/codex-deploy/data", help=parser.t("env.data"))
    parser.add_argument("--releases-dir", default="/opt/codex-deploy/releases", help=parser.t("release.dir"))
    parser.add_argument("--keys-dir", default="/opt/codex-deploy/keys", help=parser.t("key.dir"))
    parser.add_argument("--installer", default="/opt/codex-deploy/installer/install.sh", help=parser.t("env.installer"))
    parser.add_argument("--from-backup", type=Path, help=parser.t("host.import"))
    args = parser.parse_args(raw)
    target: Path = args.output
    try:
        url = center_url(args.public_base_url)
        if check_path(target):
            raise ToolError("file.exists", path=target)
        if args.from_backup:
            from center_restore import restore_snapshot

            if (args.data_dir, args.releases_dir, args.keys_dir) != (
                "/opt/codex-deploy/data",
                "/opt/codex-deploy/releases",
                "/opt/codex-deploy/keys",
            ):
                raise ToolError("env.path")
            restore_snapshot(args.from_backup, Path(args.keys_dir).parent, target, url)
            print(parser.t("host.imported"))
            return 0
        password = os.environ.pop("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "")
        if not password and sys.stdin.isatty():
            password = getpass.getpass(parser.t("env.prompt"))
            if password != getpass.getpass(parser.t("env.repeat")):
                raise ToolError("env.password")
        if not 12 <= len(password) <= 256 or not password.strip() or "\n" in password or "\r" in password:
            raise ToolError("env.password")
        lines = build_env_lines(
            password_hash=PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4).hash(password),
            public_base_url=url,
            data_dir=args.data_dir,
            releases_dir=args.releases_dir,
            keys_dir=args.keys_dir,
            installer_path=args.installer,
        )
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_exclusive(target, ("\n".join(lines) + "\n").encode("utf-8"), 0o600)
    except ToolError as exc:
        raise SystemExit(exc.render(locale)) from None
    print(parser.t("env.created", path=target))
    return 0


if __name__ == "__main__":
    run(main)
