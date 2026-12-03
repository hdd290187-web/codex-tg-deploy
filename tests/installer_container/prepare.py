#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import tarfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    private = Ed25519PrivateKey.generate()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    (output / "public.pem").write_bytes(public_pem)

    release_root = output / "release-root"
    (release_root / "codex_tg").mkdir(parents=True)
    (release_root / "bin").mkdir()
    (release_root / "systemd").mkdir()
    (release_root / "VERSION").write_text("3.0.0\n", "ascii")
    (release_root / "requirements.lock").write_text("", "ascii")
    (release_root / "codex_tg/__init__.py").write_text("__version__ = '3.0.0'\n", "ascii")
    shutil.copy2(ROOT / "gateway/codex_tg/credentials.py", release_root / "codex_tg/credentials.py")
    if (ROOT / "keys/config-template-public.pem").exists():
        shutil.copy2(ROOT / "keys/config-template-public.pem", release_root / "config-template-public.pem")
    for module in ('pre_instructions.py', 'store.py', 'components.py'):
        shutil.copy2(ROOT / 'gateway/codex_tg' / module, release_root / 'codex_tg' / module)
    (release_root / 'codex_cli_bin.py').write_text('from pathlib import Path\ndef bundled_codex_path():\n return Path(__file__).parent / "bin/codex-runtime"\n')
    (release_root / 'bin/codex-runtime').write_text('''#!/bin/sh
if [ "${CODEX_INSTALL_FAILURE:-0}" = 1 ]; then
    echo 'Bundled Codex runtime verification failed' >&2
    exit 37
fi
echo 'codex-cli 0.173.0'
''')
    (release_root / "codex_tg/app.py").write_text("VALUE = 'container-test'\n", "ascii")
    (release_root / "bin/codex-tg-selftest").write_text(
        "#!/usr/bin/env python3\nprint('CODEX_TG_SELFTEST_OK')\n", "ascii"
    )
    (release_root / "bin/codex-tg-updater").write_text("#!/bin/sh\nexit 0\n", "ascii")
    shutil.copy2(ROOT / "gateway/systemd/codex-tg.service", release_root / "systemd/codex-tg.service")
    shutil.copy2(
        ROOT / "gateway/systemd/codex-tg-update@.service",
        release_root / "systemd/codex-tg-update@.service",
    )
    for item in (release_root / "bin").iterdir():
        item.chmod(0o755)
    archive = output / "codex-tg-3.0.0.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for item in sorted(release_root.rglob("*")):
            bundle.add(item, arcname=item.relative_to(release_root), recursive=False)
    manifest = {
        "version": "3.0.0",
        "archive": archive.name,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "size": archive.stat().st_size,
    }
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    (output / "codex-tg-3.0.0.json").write_bytes(manifest_bytes)
    (output / "codex-tg-3.0.0.json.sig").write_bytes(private.sign(manifest_bytes))
    (output / "bad.sig").write_bytes(b"invalid-signature")
    claim = {
        "deployment_id": "container-test",
        "installation_token": "install-session-token",
        "release_base_url": "https://center.invalid/codex-deploy/releases",
        "release_manifest_url": "https://center.invalid/codex-deploy/releases/codex-tg-3.0.0.json",
        "base_url": "https://relay.invalid/v1",
        "api_key": "container-api-secret",
        "claude_base_url": "https://claude-relay.invalid",
        "claude_api_key": "container-claude-secret",
        "claude_model": "sonnet",
        "claude_effort": "high",
        "model": "gpt-5.6-sol",
        "reasoning_effort": "xhigh",
        "plan_reasoning_effort": "xhigh",
        "codex_pre_instructions_enabled": True,
        "codex_pre_instructions": "Container prompt first line\nContainer prompt second line",
        "telegram_bot_token": "123456:container-telegram-secret",
        "allowed_user_id": 10001,
        "allowed_chat_id": 10001,
        "gateway_version": "3.0.0",
    }
    (output / "claim.json").write_text(json.dumps(claim), "utf-8")
    installer = (ROOT / "installer/install.sh").read_text("utf-8")
    installer = installer.replace("__PUBLIC_BASE_URL__", "https://center.invalid/codex-deploy")
    installer = installer.replace("__CLAIM_TOKEN__", "container-claim-token")
    installer = installer.replace(
        "__RELEASE_PUBLIC_KEY_B64__", base64.b64encode(public_pem).decode("ascii")
    )
    (output / "install.sh").write_text(installer, "utf-8")
    (output / "install.sh").chmod(0o755)


if __name__ == "__main__":
    main()
