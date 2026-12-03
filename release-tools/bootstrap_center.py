#!/usr/bin/env python3
"""Generate a clean v3.0 /etc/codex-deploy.env configuration file."""
from __future__ import annotations

import argparse
import base64
import os
from collections.abc import Sequence
from pathlib import Path

from argon2 import PasswordHasher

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
    data_base = data_dir.rstrip("/")
    keys_base = keys_dir.rstrip("/")
    return [
        f'CODEX_DEPLOY_PASSWORD_HASH="{password_hash}"',
        f'CODEX_DEPLOY_MASTER_KEY="{encoded_random()}"',
        f'CODEX_DEPLOY_TOKEN_PEPPER="{encoded_random()}"',
        f'PUBLIC_BASE_URL="{public_base_url.rstrip("/")}"',
        f'CODEX_DEPLOY_DATABASE="{data_base}/deploy.db"',
        f'CODEX_DEPLOY_RELEASES="{releases_dir.rstrip("/")}"',
        f'CODEX_DEPLOY_INSTALLER="{installer_path}"',
        f'CODEX_DEPLOY_PUBLIC_KEY="{keys_base}/release-public.pem"',
        f'CODEX_DEPLOY_CONFIG_PRIVATE_KEY="{keys_base}/config-template-private.pem"',
        f'CODEX_DEPLOY_CONFIG_PUBLIC_KEY="{keys_base}/config-template-public.pem"',
        f'CODEX_DEPLOY_TRIGGER_FILE="{data_base}/component-sync.trigger"',
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap v3.0 Deployment Center environment file")
    parser.add_argument("--output", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--public-base-url", default="https://gpt.cevyo.com/codex-deploy")
    parser.add_argument("--data-dir", default="/opt/codex-deploy/data")
    parser.add_argument("--releases-dir", default="/opt/codex-deploy/releases")
    parser.add_argument("--keys-dir", default="/opt/codex-deploy/keys")
    parser.add_argument("--installer", default="/opt/codex-deploy/installer/install.sh")
    args = parser.parse_args(list(argv) if argv is not None else None)

    target: Path = args.output
    if target.exists():
        raise SystemExit(f"{target} already exists; refusing to overwrite it")
    password = os.environ.pop("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "")
    if not password:
        raise SystemExit("CODEX_DEPLOY_BOOTSTRAP_PASSWORD is required")

    password_hash = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4).hash(password)
    lines = build_env_lines(
        password_hash=password_hash,
        public_base_url=args.public_base_url,
        data_dir=args.data_dir,
        releases_dir=args.releases_dir,
        keys_dir=args.keys_dir,
        installer_path=args.installer,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write("\n".join(lines) + "\n")
        output.flush()
        os.fsync(output.fileno())
    if os.name != "nt":
        os.chmod(target, 0o600)
    print(f"created {target} with Argon2id password hash and random 256-bit keys")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
