#!/usr/bin/env python3
"""Generate independent Ed25519 keys without replacing any existing key material."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_fs import check_path, write_exclusive  # noqa: E402
from release_i18n import Parser, ToolError, arguments, run, text  # noqa: E402

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
KEY_PAIRS: Final[dict[str, tuple[str, str]]] = {
    "release": ("release-private.pem", "release-public.pem"),
    "config": ("config-template-private.pem", "config-template-public.pem"),
}


def generate_keypair(keys_dir: Path, private_name: str, public_name: str) -> tuple[Path, Path]:
    private_path = keys_dir / private_name
    public_path = keys_dir / public_name
    for path in (private_path, public_path):
        if check_path(path):
            raise ToolError("file.exists", path=path)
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
    try:
        write_exclusive(
            public_path,
            private.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            ),
            0o644,
        )
    except BaseException:
        private_path.unlink(missing_ok=True)
        raise
    return private_path, public_path


def main(argv: Sequence[str] | None = None) -> int:
    locale, raw = arguments(argv)
    parser = Parser(locale=locale, description=text("key.help", locale))
    parser.add_argument("--keys-dir", type=Path, default=ROOT / "keys", help=parser.t("key.dir"))
    parser.add_argument("--only", choices=("all", "release", "config"), default="all", help=parser.t("key.only"))
    args = parser.parse_args(raw)
    keys_dir: Path = args.keys_dir
    targets = ("release", "config") if args.only == "all" else (args.only,)
    created: list[tuple[Path, Path]] = []
    try:
        check_path(keys_dir, directory=True)
        keys_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for kind in targets:
            for name in KEY_PAIRS[kind]:
                if check_path(keys_dir / name):
                    raise ToolError("file.exists", path=keys_dir / name)
        try:
            for kind in targets:
                created.append(generate_keypair(keys_dir, *KEY_PAIRS[kind]))
        except BaseException:
            for pair in created:
                for path in pair:
                    path.unlink(missing_ok=True)
            raise
    except ToolError as exc:
        raise SystemExit(exc.render(locale)) from None
    for private, public in created:
        print(parser.t("key.created", private=private, public=public))
    return 0


if __name__ == "__main__":
    run(main)
