#!/usr/bin/env python3
"""Generate Ed25519 signing keypairs for Gateway releases and config templates."""
from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
KEY_PAIRS: Final[dict[str, tuple[str, str]]] = {
    "release": ("release-private.pem", "release-public.pem"),
    "config": ("config-template-private.pem", "config-template-public.pem"),
}


def write_exclusive(path: Path, data: bytes, mode: int) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    if os.name != "nt":
        os.chmod(path, mode)


def generate_keypair(keys_dir: Path, private_name: str, public_name: str) -> tuple[Path, Path]:
    private_path = keys_dir / private_name
    public_path = keys_dir / public_name
    if private_path.exists() or public_path.exists():
        raise RuntimeError(f"signing keys already exist ({private_path} / {public_path}); refusing to overwrite")
    private = Ed25519PrivateKey.generate()
    write_exclusive(
        private_path,
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o600,
    )
    write_exclusive(
        public_path,
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ),
        0o644,
    )
    return private_path, public_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap Ed25519 signing keys for Codex TG Deployment Center")
    parser.add_argument("--keys-dir", type=Path, default=ROOT / "keys")
    parser.add_argument("--only", choices=("all", "release", "config"), default="all")
    args = parser.parse_args(list(argv) if argv is not None else None)

    keys_dir: Path = args.keys_dir
    keys_dir.mkdir(parents=True, exist_ok=True)
    targets = ("release", "config") if args.only == "all" else (args.only,)

    # Pre-check all target paths so --only all is all-or-nothing.
    for key_kind in targets:
        priv_name, pub_name = KEY_PAIRS[key_kind]
        if (keys_dir / priv_name).exists() or (keys_dir / pub_name).exists():
            raise SystemExit(f"{key_kind} signing keys already exist in {keys_dir}; refusing to replace them")

    for key_kind in targets:
        priv_name, pub_name = KEY_PAIRS[key_kind]
        priv_path, pub_path = generate_keypair(keys_dir, priv_name, pub_name)
        print(f"created {priv_path} and {pub_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
