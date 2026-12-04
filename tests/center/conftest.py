"""Shared fixtures and deterministic helpers for Deployment Center unit tests."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.services.component_sync import (
    CLAUDE_BASELINE_VERSION,
    CLAUDE_REQUIRED_HELP_FLAGS,
    CODEX_BASELINE_VERSION,
    ClaudeBinaryAsset,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    VerificationCheck,
    VerificationReport,
    WheelAsset,
)
from codex_deploy.telegram import TelegramAPI

ROOT = Path(__file__).resolve().parents[2]
TEST_PASSWORD = "ops-center-unit-passphrase"
_FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=16384, parallelism=1)
_CACHED_PASSWORD_HASH = _FAST_HASHER.hash(TEST_PASSWORD)


class OsProxy:
    """Module-local ``os`` proxy so tests never mutate global ``os.name`` or ``os.chmod``."""

    def __init__(self, **overrides: Any) -> None:
        self._overrides = overrides

    def __getattr__(self, item: str) -> Any:
        if item in self._overrides:
            return self._overrides[item]
        return getattr(os, item)


@dataclass(frozen=True, slots=True)
class KeyMaterial:
    release_private: Path
    release_public: Path
    config_private: Path
    config_public: Path


def write_ed25519_pair(directory: Path, prefix: str) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    private = Ed25519PrivateKey.generate()
    priv_path = directory / f"{prefix}-private.pem"
    pub_path = directory / f"{prefix}-public.pem"
    priv_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pub_path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return priv_path, pub_path


def extract_csrf(html: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert match is not None, "csrf-token meta tag not found in rendered HTML"
    return match.group(1)


def login_and_get_csrf(client: TestClient, password: str = TEST_PASSWORD) -> str:
    resp = client.post(
        "/codex-deploy/api/login",
        json={"password": password},
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code == 200, resp.text
    page = client.get("/codex-deploy/")
    assert page.status_code == 200
    return extract_csrf(page.text)


def patch_telegram_binding(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot_id: int = 900100,
    username: str = "center_ops_bot",
    user_id: int = 55501,
    chat_id: int = 55501,
    webhook_removed: bool = True,
) -> None:
    async def fake_prepare(_self: TelegramAPI) -> tuple[dict[str, Any], int, bool]:
        return {"id": bot_id, "username": username, "first_name": "Center Ops"}, 10, webhook_removed

    async def fake_poll(_self: TelegramAPI, offset: int, challenge: str) -> tuple[int, int | None, int | None]:
        return offset + 1, user_id, chat_id

    monkeypatch.setattr(TelegramAPI, "prepare_binding", fake_prepare)
    monkeypatch.setattr(TelegramAPI, "poll_start", fake_poll)


def make_component_candidate(
    codex_version: str = CODEX_BASELINE_VERSION,
    claude_version: str = CLAUDE_BASELINE_VERSION,
    *,
    codex_cli_version: str | None = None,
    claude_sha_x64: str | None = None,
    claude_size_x64: int = 4096,
    source: str = "upstream",
) -> ComponentCandidate:
    cli_ver = codex_cli_version or codex_version
    sdk_sha = hashlib.sha256(f"sdk:{codex_version}".encode()).hexdigest()
    x64_sha = hashlib.sha256(f"cli-x64:{cli_ver}".encode()).hexdigest()
    arm_sha = hashlib.sha256(f"cli-arm64:{cli_ver}".encode()).hexdigest()
    c_x64_sha = claude_sha_x64 or hashlib.sha256(f"claude-x64:{claude_version}".encode()).hexdigest()
    c_arm_sha = hashlib.sha256(f"claude-arm64:{claude_version}".encode()).hexdigest()

    codex = CodexReleaseCandidate(
        version=codex_version,
        cli_version=cli_ver,
        sdk_wheel=WheelAsset(
            filename=f"openai_codex-{codex_version}-py3-none-any.whl",
            url=f"https://files.pythonhosted.org/packages/openai_codex-{codex_version}-py3-none-any.whl",
            sha256=sdk_sha,
            size=102400,
            arch="any",
        ),
        cli_wheels={
            "x86_64": WheelAsset(
                filename=f"openai_codex_cli_bin-{cli_ver}-py3-none-manylinux_2_17_x86_64.whl",
                url=f"https://files.pythonhosted.org/packages/openai_codex_cli_bin-{cli_ver}-x86_64.whl",
                sha256=x64_sha,
                size=2048000,
                arch="x86_64",
            ),
            "aarch64": WheelAsset(
                filename=f"openai_codex_cli_bin-{cli_ver}-py3-none-manylinux_2_17_aarch64.whl",
                url=f"https://files.pythonhosted.org/packages/openai_codex_cli_bin-{cli_ver}-aarch64.whl",
                sha256=arm_sha,
                size=2048000,
                arch="aarch64",
            ),
        },
    )
    claude = ClaudeReleaseCandidate(
        version=claude_version,
        base_url=f"https://downloads.claude.ai/claude-code-releases/{claude_version}",
        assets={
            "linux-x64": ClaudeBinaryAsset(
                platform="linux-x64",
                arch="x86_64",
                file="linux-x64/claude",
                url=f"https://downloads.claude.ai/claude-code-releases/{claude_version}/linux-x64/claude",
                sha256=c_x64_sha,
                size=claude_size_x64,
            ),
            "linux-arm64": ClaudeBinaryAsset(
                platform="linux-arm64",
                arch="aarch64",
                file="linux-arm64/claude",
                url=f"https://downloads.claude.ai/claude-code-releases/{claude_version}/linux-arm64/claude",
                sha256=c_arm_sha,
                size=4096,
            ),
        },
    )
    return ComponentCandidate(codex=codex, claude=claude, source=source)


def create_fake_claude_cli(
    directory: Path,
    version: str,
    *,
    flags: tuple[str, ...] = CLAUDE_REQUIRED_HELP_FLAGS,
    name: str = "fake-claude",
) -> Path:
    """Create a cross-platform fake Claude CLI executable for subprocess smoke tests."""
    directory.mkdir(parents=True, exist_ok=True)
    help_text = "Usage: claude [options]\nOptions:\n" + "\n".join(f"  {flag}" for flag in flags)
    py_script = directory / f"{name}.py"
    py_script.write_text(
        "import sys\n"
        f"VERSION = {version!r}\n"
        f"HELP = {help_text!r}\n"
        "if '--version' in sys.argv:\n"
        "    print(f'{VERSION} (Claude Code)')\n"
        "    raise SystemExit(0)\n"
        "if '--help' in sys.argv:\n"
        "    print(HELP)\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = directory / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = directory / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


class StaticUpstreamFetcher:
    """Deterministic upstream fetcher returning a mutable candidate."""

    def __init__(self, candidate: ComponentCandidate) -> None:
        self.candidate = candidate
        self.calls: list[tuple[str | None, str | None]] = []

    def fetch_latest(
        self,
        *,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> ComponentCandidate:
        self.calls.append((codex_version, claude_version))
        return self.candidate


class StaticSandboxVerifier:
    """Deterministic sandbox verifier returning a preconfigured VerificationReport."""

    def __init__(self, report: VerificationReport | None = None) -> None:
        self.report = report
        self.calls: list[ComponentCandidate] = []

    def verify(self, candidate: ComponentCandidate) -> VerificationReport:
        self.calls.append(candidate)
        if self.report is not None:
            return self.report
        checks = (
            VerificationCheck("codex_manifest_pairing", True, f"Codex {candidate.codex.version} ok", 2),
            VerificationCheck("codex_sdk_protocol_symbols", True, "SDK symbols ok", 4),
            VerificationCheck("codex_cli_and_config_smoke", True, "CLI smoke ok", 5),
            VerificationCheck("claude_manifest_integrity", True, f"Claude {candidate.claude.version} ok", 2),
            VerificationCheck("claude_cli_smoke", True, "Claude CLI smoke ok", 4),
            VerificationCheck("claude_v3_settings_validation", True, "Claude v3 settings ok", 1),
        )
        return VerificationReport(
            passed=True,
            checks=checks,
            summary=f"全部 6 项沙箱自检通过（Codex {candidate.codex.version} / Claude {candidate.claude.version}）",
        )


@pytest.fixture
def key_material(tmp_path: Path) -> KeyMaterial:
    keys_dir = tmp_path / "keys"
    rel_priv, rel_pub = write_ed25519_pair(keys_dir, "release")
    cfg_priv, cfg_pub = write_ed25519_pair(keys_dir, "config-template")
    return KeyMaterial(
        release_private=rel_priv,
        release_public=rel_pub,
        config_private=cfg_priv,
        config_public=cfg_pub,
    )


@pytest.fixture
def center_settings(tmp_path: Path, key_material: KeyMaterial) -> Settings:
    releases = tmp_path / "releases"
    releases.mkdir()
    latest_payload = {
        "version": "3.0.0",
        "archive": "codex-tg-3.0.0.tar.gz",
        "sha256": "b" * 64,
    }
    latest_bytes = json.dumps(latest_payload).encode("utf-8")
    (releases / "latest.json").write_bytes(latest_bytes)
    (releases / "codex-tg-3.0.0.json").write_bytes(latest_bytes)

    installer = tmp_path / "install.sh"
    installer.write_text(
        "#!/usr/bin/env bash\n"
        "BASE='__PUBLIC_BASE_URL__'\n"
        "TOKEN='__CLAIM_TOKEN__'\n"
        "KEY='__RELEASE_PUBLIC_KEY_B64__'\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return Settings(
        password_hash=_CACHED_PASSWORD_HASH,
        master_key=b"M" * 32,
        token_pepper=b"P" * 32,
        public_base_url="http://testserver/codex-deploy",
        database_path=data_dir / "deploy.db",
        release_dir=releases,
        installer_template=installer,
        signing_public_key_path=key_material.release_public,
        session_seconds=3600,
        deployment_seconds=600,
        install_session_seconds=1800,
        secure_cookie=False,
        config_signing_private_key_path=key_material.config_private,
        config_public_key_path=key_material.config_public,
        component_trigger_path=data_dir / "component-sync.trigger",
    )


@pytest.fixture
def center_client(center_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(center_settings), base_url="http://testserver") as client:
        yield client
