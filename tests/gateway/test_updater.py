"""Comprehensive unit and workflow tests for modular ``codex_tg.updater``, ``config_init``, and ``codex-tg-selftest``."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codex_tg.activity import acquire_activity
from codex_tg.config_defaults import (
    CLAUDE_EFFORT_LEVELS,
    ClaudeTemplateOptions,
    CodexTemplateOptions,
    render_claude_settings,
    render_codex_config,
)
from codex_tg.operations import is_updater_locked
from codex_tg.storage import UnifiedStorage
from codex_tg.telegram import Telegram, resolve_telegram_api_base
from codex_tg.updater import (
    UpdaterPaths,
    UpdaterService,
    acquire_updater_lock,
    activate_runtime_venv,
    download_and_verify_codex_wheels,
    filter_requirements_without_codex,
    initialize_configurations,
    is_health_payload_ready,
    notify_telegram,
    parse_components_manifest,
    parse_gateway_manifest,
    prepare_claude_binary,
    render_and_merge_claude_settings,
    render_and_merge_codex_config,
    resolve_link_target,
    restore_runtime_venv,
    run_candidate_selftest,
    scoped_install_network,
    switch_symlink,
    validate_download_url,
    verify_claude_binary,
    verify_ed25519_file,
    verify_sha256_and_size,
    wait_healthy,
    write_update_status,
)
from codex_tg.updater.config_init import build_env_file_content

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[2]


def _gen_keypair(directory: Path) -> tuple[Ed25519PrivateKey, Path]:
    private = Ed25519PrivateKey.generate()
    pub_path = directory / "release-public.pem"
    pub_path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return private, pub_path


def _make_gateway_release(
    directory: Path,
    version: str,
    private_key: Ed25519PrivateKey,
    *,
    include_selftest: bool = True,
) -> tuple[Path, Path, Path]:
    source = directory / f"source-{version}"
    (source / "codex_tg").mkdir(parents=True)
    (source / "bin").mkdir()
    (source / "systemd").mkdir()
    (source / "VERSION").write_text(version + "\n", encoding="ascii")
    (source / "requirements.lock").write_text(
        "httpx==0.29.0\nopenai-codex==0.173.0\nopenai-codex-cli-bin==0.173.0\n", encoding="ascii"
    )
    (source / "codex_tg/__init__.py").write_text(f'__version__ = "{version}"\n', encoding="ascii")
    (source / "codex_tg/app.py").write_text("READY = True\n", encoding="ascii")
    (source / "bin/codex-tg-updater").write_text(f"#!/usr/bin/env python3\n# updater {version}\n", encoding="ascii")
    if include_selftest:
        (source / "bin/codex-tg-selftest").write_text(
            "#!/usr/bin/env python3\nprint('CODEX_TG_SELFTEST_OK')\n", encoding="ascii"
        )
    (source / "systemd/codex-tg.service").write_text(f"# service {version}\n", encoding="ascii")
    (source / "systemd/codex-tg-update@.service").write_text(f"# update {version}\n", encoding="ascii")
    (source / "config-template-public.pem").write_text(f"config-pub-{version}\n", encoding="ascii")

    archive = directory / f"codex-tg-{version}.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for item in sorted(source.rglob("*")):
            bundle.add(item, arcname=item.relative_to(source).as_posix(), recursive=False)
    archive_bytes = archive.read_bytes()
    manifest = {
        "version": version,
        "archive": archive.name,
        "sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "size": len(archive_bytes),
        "sdk": "openai-codex==0.173.0",
    }
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    manifest_path = directory / f"latest-{version}.json"
    sig_path = directory / f"latest-{version}.json.sig"
    manifest_path.write_bytes(manifest_bytes)
    sig_path.write_bytes(private_key.sign(manifest_bytes))
    return archive, manifest_path, sig_path


def _make_components_fixture(
    directory: Path,
    private_key: Ed25519PrivateKey,
    *,
    codex_version: str = "0.174.0",
    claude_version: str = "2.1.335",
    base_url: str = "https://artifacts.invalid",
) -> tuple[Path, Path, dict[str, Path]]:
    sdk_bytes = f"fake-sdk-wheel-{codex_version}".encode()
    x64_bytes = f"fake-cli-x86_64-{codex_version}".encode()
    arm_bytes = f"fake-cli-aarch64-{codex_version}".encode()
    claude_x64_bytes = f"fake-claude-x64-{claude_version}".encode()
    claude_arm_bytes = f"fake-claude-arm64-{claude_version}".encode()

    files: dict[str, Path] = {}
    for fname, data in (
        (f"openai_codex-{codex_version}-py3-none-any.whl", sdk_bytes),
        (f"openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_x86_64.whl", x64_bytes),
        (f"openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_aarch64.whl", arm_bytes),
        (f"claude-{claude_version}-linux-x64", claude_x64_bytes),
        (f"claude-{claude_version}-linux-arm64", claude_arm_bytes),
    ):
        p = directory / fname
        p.write_bytes(data)
        files[fname] = p

    manifest = {
        "format": 1,
        "release_id": f"20261204T000000Z-codex-{codex_version}-claude-{claude_version}",
        "published_at": "2026-12-04T00:00:00+00:00",
        "codex": {
            "version": codex_version,
            "cli_version": codex_version,
            "sdk": {
                "package": "openai-codex",
                "version": codex_version,
                "filename": f"openai_codex-{codex_version}-py3-none-any.whl",
                "url": f"{base_url}/openai_codex-{codex_version}-py3-none-any.whl",
                "sha256": hashlib.sha256(sdk_bytes).hexdigest(),
                "size": len(sdk_bytes),
                "arch": "any",
            },
            "cli_bin": {
                "package": "openai-codex-cli-bin",
                "version": codex_version,
                "wheels": {
                    "x86_64": {
                        "filename": f"openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_x86_64.whl",
                        "url": f"{base_url}/openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_x86_64.whl",
                        "sha256": hashlib.sha256(x64_bytes).hexdigest(),
                        "size": len(x64_bytes),
                        "arch": "x86_64",
                    },
                    "aarch64": {
                        "filename": f"openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_aarch64.whl",
                        "url": f"{base_url}/openai_codex_cli_bin-{codex_version}-py3-none-manylinux_2_28_aarch64.whl",
                        "sha256": hashlib.sha256(arm_bytes).hexdigest(),
                        "size": len(arm_bytes),
                        "arch": "aarch64",
                    },
                },
            },
        },
        "claude": {
            "version": claude_version,
            "base_url": f"{base_url}/claude/{claude_version}",
            "platforms": {
                "linux-x64": {
                    "platform": "linux-x64",
                    "arch": "x86_64",
                    "file": "linux-x64/claude",
                    "url": f"{base_url}/claude-{claude_version}-linux-x64",
                    "sha256": hashlib.sha256(claude_x64_bytes).hexdigest(),
                    "size": len(claude_x64_bytes),
                },
                "linux-arm64": {
                    "platform": "linux-arm64",
                    "arch": "aarch64",
                    "file": "linux-arm64/claude",
                    "url": f"{base_url}/claude-{claude_version}-linux-arm64",
                    "sha256": hashlib.sha256(claude_arm_bytes).hexdigest(),
                    "size": len(claude_arm_bytes),
                },
            },
            "assets": {
                "x86_64": {
                    "file": "linux-x64/claude",
                    "url": f"{base_url}/claude-{claude_version}-linux-x64",
                    "sha256": hashlib.sha256(claude_x64_bytes).hexdigest(),
                    "size": len(claude_x64_bytes),
                },
                "aarch64": {
                    "file": "linux-arm64/claude",
                    "url": f"{base_url}/claude-{claude_version}-linux-arm64",
                    "sha256": hashlib.sha256(claude_arm_bytes).hexdigest(),
                    "size": len(claude_arm_bytes),
                },
            },
        },
    }
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    manifest_path = directory / "components.json"
    sig_path = directory / "components.json.sig"
    manifest_path.write_bytes(manifest_bytes)
    sig_path.write_bytes(private_key.sign(manifest_bytes))
    return manifest_path, sig_path, files


def _record_commands(calls: list[list[str]]) -> Callable[[Sequence[str]], int]:
    def control(args: Sequence[str]) -> int:
        calls.append(list(args))
        return 0
    return control


def _fake_components(version: str = "0.173.0") -> dict[str, Any]:
    return {"sdk": version, "runtime_package": version, "runtime_version": f"codex-cli {version}", "paired": True}


def _fake_metadata(release: Path, version: str = "0.173.0") -> None:
    for name in ("openai_codex", "openai_codex_cli_bin"):
        dist = release / ".venv/lib/python3.10/site-packages" / f"{name}-{version}.dist-info"
        dist.mkdir(exist_ok=True, parents=True)
        (dist / "METADATA").write_text(f"Name: {name.replace('_', '-')}\nVersion: {version}\n\n", encoding="ascii")


def _build_paths(tmp_path: Path, pub_path: Path) -> UpdaterPaths:
    root = tmp_path / "opt-codex-tg"
    old_release = root / "releases" / "3.0.0"
    (old_release / "bin").mkdir(parents=True)
    (old_release / "VERSION").write_text("3.0.0\n", encoding="ascii")
    (old_release / "bin/codex-tg-selftest").write_text("#!/usr/bin/env python3\n", encoding="ascii")
    (old_release / ".venv/bin").mkdir(parents=True)
    (old_release / ".venv/bin/python").write_text("old-py", encoding="ascii")
    (old_release / ".venv/marker").write_text("old-venv", encoding="ascii")
    _fake_metadata(old_release)
    (root / "data").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)
    with UnifiedStorage(root / "data/gateway.db") as storage:
        storage.db.set_meta("test_marker", "persistent-db-marker")
    (root / "data/credentials.json").write_text('{"active":{},"versions":{}}', encoding="utf-8")
    (root / "data/codex-pre-instructions.txt").write_bytes(b"  preserved\r\nexact prompt\n")
    (root / "data/codex-pre-instructions.txt").chmod(0o600)
    (root / "data/codex-pre-instructions.versions").mkdir(parents=True)
    (root / "data/codex-pre-instructions.versions/retained.txt").write_text("queued snapshot", encoding="utf-8")

    switch_symlink(root / "current", old_release)

    service_unit = tmp_path / "codex-tg.service"
    update_unit = tmp_path / "codex-tg-update@.service"
    updater_bin = tmp_path / "codex-tg-updater"
    config_pub = tmp_path / "codex-tg-config.pub"
    cli_wrapper = tmp_path / "local-bin" / "codex"
    env_file = tmp_path / "codex-tg.env"
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()

    service_unit.write_text("# old service\n", encoding="ascii")
    update_unit.write_text("# old update\n", encoding="ascii")
    updater_bin.write_text("# old updater\n", encoding="ascii")
    config_pub.write_text("old-config-pub\n", encoding="ascii")
    cli_wrapper.parent.mkdir(parents=True)
    cli_wrapper.write_text("#!/bin/sh\n# old wrapper\n", encoding="ascii")
    env_file.write_text('CODEX_TG_VERSION="3.0.0"\n', encoding="ascii")

    return UpdaterPaths(
        root=root,
        release_public_key=pub_path,
        config_public_key=config_pub,
        service_unit=service_unit,
        update_unit=update_unit,
        updater_bin=updater_bin,
        cli_wrapper=cli_wrapper,
        env_file=env_file,
        codex_home=codex_home,
    )


def _fake_venv_builder(
    release: Path,
    target: Path,
    _env: Mapping[str, str],
    *,
    components: Any = None,
    **_kwargs: Any,
) -> dict[str, Any] | None:
    (target / "bin").mkdir(parents=True, exist_ok=True)
    (target / "bin/python").write_text("new-py", encoding="ascii")
    (target / "bin/entrypoint").write_text(f"#!{target}/bin/python\nprint('ok')\n", encoding="ascii")
    (target / "marker").write_text(f"built-{release.name}", encoding="ascii")
    if components is not None:
        return {
            "sdk": components.codex.version,
            "runtime_package": components.codex.cli_version,
            "runtime_version": f"codex-cli {components.codex.cli_version}",
            "paired": True,
        }
    return _fake_components()


def _make_fake_claude_script(directory: Path, name: str, version: str, help_flags: str) -> Path:
    if os.name == "nt":
        script = directory / f"{name}.cmd"
        script.write_text(
            "@echo off\r\n"
            'if "%~1"=="--version" goto version\r\n'
            'if "%~1"=="--help" goto help\r\n'
            "exit /b 0\r\n"
            f":version\r\necho {version} (Claude Code)\r\nexit /b 0\r\n"
            f":help\r\necho {help_flags}\r\nexit /b 0\r\n",
            encoding="ascii",
        )
        return script
    script = directory / name
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "{version} (Claude Code)"; exit 0; fi\n'
        f'if [ "$1" = "--help" ]; then echo "{help_flags}"; exit 0; fi\n'
        "exit 0\n",
        encoding="ascii",
    )
    script.chmod(0o755)
    return script


# ---------------------------------------------------------------------------
# 1. Crypto, Ed25519, SHA-256, URL policy & manifest parsing
# ---------------------------------------------------------------------------


def test_ed25519_and_sha256_verification_rejects_all_tampering(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    archive, manifest_path, sig_path = _make_gateway_release(tmp_path, "3.0.1", private)
    comp_path, comp_sig, artifact_files = _make_components_fixture(tmp_path, private)

    # Valid Ed25519 + parsing
    verify_ed25519_file(pub_path, manifest_path, sig_path)
    gw = parse_gateway_manifest(manifest_path.read_bytes())
    assert gw.version == "3.0.1"
    verify_sha256_and_size(archive, gw.sha256, gw.size)

    verify_ed25519_file(pub_path, comp_path, comp_sig)
    comp = parse_components_manifest(comp_path.read_bytes())
    assert comp.codex.version == "0.174.0"
    assert comp.claude.version == "2.1.335"

    # Tampered latest.json.sig
    bad_sig = tmp_path / "bad.sig"
    bad_sig.write_bytes(bytes([sig_path.read_bytes()[0] ^ 0xFF]) + sig_path.read_bytes()[1:])
    with pytest.raises(RuntimeError, match="signature verification failed"):
        verify_ed25519_file(pub_path, manifest_path, bad_sig)

    # Tampered components.json body against original signature
    tampered_comp = tmp_path / "tampered-components.json"
    tampered_comp.write_bytes(comp_path.read_bytes().replace(b"0.174.0", b"0.179.9"))
    with pytest.raises(RuntimeError, match="signature verification failed"):
        verify_ed25519_file(pub_path, tampered_comp, comp_sig)

    # Tampered tarball SHA-256
    tampered_tar = tmp_path / "tampered.tar.gz"
    tampered_tar.write_bytes(archive.read_bytes() + b"corrupt")
    with pytest.raises(RuntimeError, match="size mismatch|SHA-256 mismatch"):
        verify_sha256_and_size(tampered_tar, gw.sha256, gw.size)

    # Tampered Codex wheel SHA-256
    sdk_file = artifact_files[comp.codex.sdk.filename]
    bad_wheel = tmp_path / "bad.whl"
    bad_wheel.write_bytes(b"X" * len(sdk_file.read_bytes()))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        verify_sha256_and_size(bad_wheel, comp.codex.sdk.sha256, comp.codex.sdk.size)

    # Tampered Claude binary SHA-256
    claude_asset = comp.claude.asset_for_arch("x86_64")
    bad_claude = tmp_path / "bad-claude"
    bad_claude.write_bytes(b"Y" * claude_asset.size)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        verify_sha256_and_size(bad_claude, claude_asset.sha256, claude_asset.size)


def test_download_url_policy_enforces_https_unless_explicit_loopback_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_TG_ALLOW_INSECURE_TEST_URLS", raising=False)
    assert validate_download_url("https://release.example.com/latest.json") == "https://release.example.com/latest.json"
    with pytest.raises(ValueError, match="HTTPS"):
        validate_download_url("http://127.0.0.1:18080/latest.json")
    with pytest.raises(ValueError, match="credentials"):
        validate_download_url("https://user:pass@release.example.com/latest.json")
    with pytest.raises(ValueError, match="invalid download URL"):
        validate_download_url("https://release.example.com/a\nb")

    monkeypatch.setenv("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "1")
    assert validate_download_url("http://127.0.0.1:18080/latest.json") == "http://127.0.0.1:18080/latest.json"
    assert validate_download_url("http://localhost:8080/components.json") == "http://localhost:8080/components.json"
    # Even in test mode, non-loopback HTTP is strictly forbidden!
    with pytest.raises(ValueError, match="HTTPS"):
        validate_download_url("http://evil.example.com/latest.json")


# ---------------------------------------------------------------------------
# 2. Gateway update: normal, gateway, force, selftest guard, & rollback
# ---------------------------------------------------------------------------


def test_gateway_update_health_failure_rolls_back_all_state(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    old_target = resolve_link_target(paths.current)
    assert old_target is not None

    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    archive, manifest_path, sig_path = _make_gateway_release(fixtures, "3.0.2", private)
    mapping = {
        "latest.json": manifest_path,
        "latest.json.sig": sig_path,
        archive.name: archive,
    }

    def fake_download(url: str, target: Path, _max_bytes: int) -> int:
        name = url.rsplit("/", 1)[-1]
        if name not in mapping:
            raise RuntimeError("404 not found")
        raw = mapping[name].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    systemctl_calls: list[list[str]] = []
    health_versions: list[str] = []

    def fake_health(version: str) -> dict[str, Any]:
        health_versions.append(version)
        if version == "3.0.2":
            raise RuntimeError("simulated v3.0.2 health failure")
        return {"gateway": "ok", "db": True, "version": version, "engines": {"codex": {"healthy": True}}}

    service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=fake_health,
        selftest_runner=lambda *_a, **_kw: None,
        venv_builder=_fake_venv_builder,
        codex_components_prober=lambda *_: _fake_components(),
        backup_runner=lambda *_a: None,
    )

    with pytest.raises(RuntimeError, match="已回退至 3.0.0"):
        service.update_gateway(force=False)

    assert resolve_link_target(paths.current) == old_target
    assert paths.service_unit.read_text(encoding="ascii") == "# old service\n"
    assert paths.update_unit.read_text(encoding="ascii") == "# old update\n"
    assert paths.updater_bin.read_text(encoding="ascii") == "# old updater\n"
    assert paths.config_public_key.read_text(encoding="ascii") == "old-config-pub\n"
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.db.get_meta("test_marker") == "persistent-db-marker"
    assert paths.pre_instructions_path.read_bytes() == b"  preserved\r\nexact prompt\n"
    assert (paths.data_dir / "codex-pre-instructions.versions/retained.txt").read_text(encoding="utf-8") == "queued snapshot"
    assert health_versions == ["3.0.2", "3.0.0"]
    assert ["restart", "codex-tg.service"] in systemctl_calls


def test_gateway_force_reinstall_and_selftest_failure_preserves_running_service(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    archive, manifest_path, sig_path = _make_gateway_release(fixtures, "3.0.0", private)
    mapping = {"latest.json": manifest_path, "latest.json.sig": sig_path, archive.name: archive}

    def fake_download(url: str, target: Path, _max_bytes: int) -> int:
        name = url.rsplit("/", 1)[-1]
        if name not in mapping:
            raise RuntimeError("404 not found")
        raw = mapping[name].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    # 1) normal mode sees same version -> no restart
    systemctl_calls: list[list[str]] = []
    service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=lambda ver: {"gateway": "ok", "db": True, "version": ver, "engines": {}},
        selftest_runner=lambda *_a, **_kw: None,
        venv_builder=_fake_venv_builder,
        codex_components_prober=lambda *_: _fake_components(),
        backup_runner=lambda *_a: None,
    )
    res_same = service.update_gateway(force=False)
    assert "已是最新版" in res_same.detail
    assert systemctl_calls == []

    # 2) candidate selftest failure -> never touches systemctl or units
    failing_service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=lambda ver: {"gateway": "ok", "db": True, "version": ver, "engines": {}},
        selftest_runner=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("candidate selftest failed: boom")),
        venv_builder=_fake_venv_builder,
        codex_components_prober=lambda *_: _fake_components(),
        backup_runner=lambda *_a: None,
    )
    with pytest.raises(RuntimeError, match="candidate selftest failed"):
        failing_service.update_gateway(force=True)
    assert systemctl_calls == []
    assert paths.service_unit.read_text(encoding="ascii") == "# old service\n"

    # 3) force reinstall succeeds and keeps DB & pre-instructions intact
    res_force = service.update_gateway(force=True)
    assert res_force.state == "SUCCESS"
    assert paths.service_unit.read_text(encoding="ascii") == "# service 3.0.0\n"
    assert paths.update_unit.read_text(encoding="ascii") == "# update 3.0.0\n"
    assert "updater 3.0.0" in paths.updater_bin.read_text(encoding="ascii")
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.db.get_meta("test_marker") == "persistent-db-marker"
    assert paths.pre_instructions_path.read_bytes() == b"  preserved\r\nexact prompt\n"
    assert ["daemon-reload"] in systemctl_calls


# ---------------------------------------------------------------------------
# 3. Codex upgrade: verified wheels, anti-downgrade, selftest guard, & rollback
# ---------------------------------------------------------------------------


def test_filter_requirements_and_download_verified_codex_wheels(tmp_path: Path) -> None:
    req = tmp_path / "requirements.lock"
    req.write_text(
        "# comment\nhttpx==0.29.0\nopenai-codex==0.173.0\nopenai_codex_cli_bin==0.173.0\npydantic==2.14.4\n",
        encoding="utf-8",
    )
    filtered = filter_requirements_without_codex(req, tmp_path / "base.lock")
    text = filtered.read_text(encoding="utf-8")
    assert "httpx==0.29.0" in text
    assert "pydantic==2.14.4" in text
    assert "openai-codex" not in text
    assert "openai_codex_cli_bin" not in text

    private, _ = _gen_keypair(tmp_path)
    comp_path, _, files = _make_components_fixture(tmp_path, private, codex_version="0.174.0")
    comp = parse_components_manifest(comp_path.read_bytes())

    def dl(url: str, target: Path, _max_bytes: int) -> int:
        raw = files[url.rsplit("/", 1)[-1]].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    sdk_whl, cli_whl = download_and_verify_codex_wheels(comp.codex, tmp_path / "dl", arch="x86_64", downloader=dl)
    assert sdk_whl.is_file() and cli_whl.is_file()

    # Corrupted wheel rejected by SHA-256 check
    def bad_dl(url: str, target: Path, _max_bytes: int) -> int:
        raw = files[url.rsplit("/", 1)[-1]].read_bytes()
        if "cli_bin" in url:
            raw = b"Z" * len(raw)
        target.write_bytes(raw)
        return len(raw)

    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        download_and_verify_codex_wheels(comp.codex, tmp_path / "dl-bad", arch="x86_64", downloader=bad_dl)


def test_codex_update_anti_downgrade_selftest_guard_and_rollback(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    comp_path, comp_sig, files = _make_components_fixture(fixtures, private, codex_version="0.174.0")
    mapping = {"components.json": comp_path, "components.json.sig": comp_sig, **files}

    def fake_download(url: str, target: Path, _max_bytes: int) -> int:
        raw = mapping[url.rsplit("/", 1)[-1]].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    # 1) Anti-downgrade when installed SDK 0.180.0 > signed 0.174.0
    systemctl_calls: list[list[str]] = []
    anti_service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        venv_builder=_fake_venv_builder,
        backup_runner=lambda *_a: None,
        codex_components_prober=lambda *_a: _fake_components("0.180.0"),
    )
    res_keep = anti_service.update_codex()
    assert "不自动降级" in res_keep.detail
    assert systemctl_calls == []

    # 2) Candidate selftest failure does NOT stop running Gateway
    selftest_fail_service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        venv_builder=_fake_venv_builder,
        selftest_runner=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("codex selftest failed")),
        backup_runner=lambda *_a: None,
        codex_components_prober=lambda *_a: _fake_components(),
    )
    with pytest.raises(RuntimeError, match="当前 CLI/SDK/Runtime 未切换"):
        selftest_fail_service.update_codex()
    assert ["stop", "codex-tg.service"] not in systemctl_calls
    assert (resolve_link_target(paths.current) / ".venv/marker").read_text(encoding="ascii") == "old-venv"  # type: ignore[operator]

    # 3) Post-switch health failure rolls back .venv & /root/.local/bin/codex wrapper
    health_calls: list[str] = []

    def fail_then_ok(ver: str) -> dict[str, Any]:
        health_calls.append(ver)
        if len(health_calls) == 1:
            raise RuntimeError("new codex runtime unhealthy")
        return {"gateway": "ok", "db": True, "version": ver, "engines": {"codex": {"healthy": True}}}

    rollback_service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=_record_commands(systemctl_calls),
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=fail_then_ok,
        venv_builder=_fake_venv_builder,
        selftest_runner=lambda *_a, **_kw: None,
        backup_runner=lambda *_a: None,
        cli_wrapper_verifier=lambda *_a: None,
        codex_components_prober=lambda *_a: _fake_components(),
    )
    with pytest.raises(RuntimeError, match="已回滚且健康检查通过"):
        rollback_service.update_codex()

    release_dir = resolve_link_target(paths.current)
    assert release_dir is not None
    assert (release_dir / ".venv/marker").read_text(encoding="ascii") == "old-venv"
    assert "# old wrapper" in paths.cli_wrapper.read_text(encoding="ascii")
    assert len(health_calls) == 2


# ---------------------------------------------------------------------------
# 4. Claude upgrade: verified flags, anti-downgrade, rollback, & rejection
# ---------------------------------------------------------------------------


def test_verify_claude_binary_requires_v3_flags_and_version(tmp_path: Path) -> None:
    good_flags = (
        "--autocompact --forward-subagent-text --effort --output-format stream-json "
        "--permission-mode --permission-prompts --strict-mcp-config --restricted --tools dontAsk"
    )
    good_bin = _make_fake_claude_script(tmp_path, "claude-good", "2.1.335", good_flags)
    good_sha = hashlib.sha256(good_bin.read_bytes()).hexdigest()
    verify_claude_binary(good_bin, "2.1.335", expected_sha256=good_sha, expected_size=good_bin.stat().st_size)

    # Missing required --autocompact / --forward-subagent-text rejected
    bad_bin = _make_fake_claude_script(tmp_path, "claude-missing-flags", "2.1.335", "--effort --permission-mode")
    with pytest.raises(RuntimeError, match="missing required v3.0 flags"):
        verify_claude_binary(bad_bin, "2.1.335")

    # Wrong version rejected
    wrong_ver = _make_fake_claude_script(tmp_path, "claude-wrong-ver", "2.0.1", good_flags)
    with pytest.raises(RuntimeError, match="version mismatch"):
        verify_claude_binary(wrong_ver, "2.1.335")


@pytest.mark.parametrize("fail_health", [False, True])
def test_claude_update_switch_and_rollback(tmp_path: Path, fail_health: bool) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    comp_path, comp_sig, files = _make_components_fixture(fixtures, private, claude_version="2.1.335")
    mapping = {"components.json": comp_path, "components.json.sig": comp_sig, **files}

    def fake_download(url: str, target: Path, _max_bytes: int) -> int:
        raw = mapping[url.rsplit("/", 1)[-1]].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    claude_versions = paths.claude_dir / "versions"
    claude_versions.mkdir(parents=True)
    old_claude = claude_versions / "2.1.332"
    old_claude.write_bytes(b"old-claude-bin")
    switch_symlink(paths.claude_dir / "current", old_claude)

    def fake_prepare(claude_manifest: Any, claude_root: Path, **kwargs: Any) -> Path:
        return prepare_claude_binary(
            claude_manifest,
            claude_root,
            arch="x86_64",
            downloader=kwargs["downloader"],
            verify_binary=False,
        )

    health_calls: list[str] = []

    def health_check(ver: str) -> dict[str, Any]:
        health_calls.append(ver)
        if fail_health and len(health_calls) == 1:
            raise RuntimeError("claude startup health failure")
        return {"gateway": "ok", "db": True, "version": ver, "engines": {"claude": {"healthy": True}}}

    service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=lambda _args: 0,
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=health_check,
        selftest_runner=lambda *_a, **_kw: None,
        backup_runner=lambda *_a: None,
        claude_preparer=fake_prepare,
        claude_version_prober=lambda binary: f"{binary.resolve().name} (Claude Code)",
    )

    if fail_health:
        with pytest.raises(RuntimeError, match="已回滚且健康检查通过"):
            service.update_claude()
        assert resolve_link_target(paths.claude_dir / "current", versions_dir=claude_versions) == old_claude.resolve()
        assert len(health_calls) == 2
    else:
        outcome = service.update_claude()
        assert outcome.state == "SUCCESS"
        expected_new = (claude_versions / "2.1.335").resolve()
        assert resolve_link_target(paths.claude_dir / "current", versions_dir=claude_versions) == expected_new
    assert paths.credentials_path.read_text(encoding="utf-8") == '{"active":{},"versions":{}}'


def test_claude_update_anti_downgrade(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    comp_path, comp_sig, files = _make_components_fixture(fixtures, private, claude_version="2.1.332")
    mapping = {"components.json": comp_path, "components.json.sig": comp_sig, **files}

    claude_versions = paths.claude_dir / "versions"
    claude_versions.mkdir(parents=True)
    newer = claude_versions / "2.2.0"
    newer.write_bytes(b"newer-claude")
    switch_symlink(paths.claude_dir / "current", newer)

    service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=lambda _args: 0,
        downloader=lambda url, target, _m: (target.write_bytes(mapping[url.rsplit("/", 1)[-1]].read_bytes()), 1)[1],
        notifier=lambda _msg: True,
        claude_version_prober=lambda _bin: "2.2.0 (Claude Code)",
    )
    outcome = service.update_claude()
    assert "不自动降级" in outcome.detail


# ---------------------------------------------------------------------------
# 5. Combined `all` mode upgrade
# ---------------------------------------------------------------------------


def test_update_all_executes_gateway_codex_and_claude_in_order(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    archive, manifest_path, sig_path = _make_gateway_release(fixtures, "3.1.0", private)
    comp_path, comp_sig, files = _make_components_fixture(fixtures, private, codex_version="0.175.0", claude_version="2.1.340")
    mapping = {
        "latest.json": manifest_path,
        "latest.json.sig": sig_path,
        archive.name: archive,
        "components.json": comp_path,
        "components.json.sig": comp_sig,
        **files,
    }

    def fake_download(url: str, target: Path, _max_bytes: int) -> int:
        raw = mapping[url.rsplit("/", 1)[-1]].read_bytes()
        target.write_bytes(raw)
        return len(raw)

    old_claude = paths.claude_dir / "versions/2.1.332"
    old_claude.parent.mkdir(parents=True)
    old_claude.write_bytes(b"old-claude")
    switch_symlink(paths.claude_dir / "current", old_claude)
    service = UpdaterService(
        paths,
        "https://release.invalid",
        systemctl=lambda _args: 0,
        downloader=fake_download,
        notifier=lambda _msg: True,
        health_checker=lambda ver: {"gateway": "ok", "db": True, "version": ver, "engines": {}},
        selftest_runner=lambda *_a, **_kw: None,
        venv_builder=_fake_venv_builder,
        backup_runner=lambda *_a: None,
        cli_wrapper_verifier=lambda *_a: None,
        codex_components_prober=lambda *_a: _fake_components(),
        claude_version_prober=lambda binary: f"{binary.resolve().name} (Claude Code)",
        claude_preparer=lambda cm, root, **kw: prepare_claude_binary(
            cm, root, arch="x86_64", downloader=kw["downloader"], verify_binary=False
        ),
    )
    outcome = service.run("all")
    assert outcome.state == "SUCCESS"
    assert "1) Gateway：" in outcome.detail
    assert "2) Codex：" in outcome.detail
    assert "3) Claude：" in outcome.detail
    assert (paths.current / "VERSION").read_text(encoding="ascii").strip() == "3.1.0"
    status_data = json.loads(paths.update_status_path.read_text(encoding="utf-8"))
    assert status_data["mode"] == "all"
    assert status_data["state"] == "SUCCESS"


# ---------------------------------------------------------------------------
# 6. Cross-process locks: updater.lock <-> operations.is_updater_locked & activity.lock
# ---------------------------------------------------------------------------


def test_updater_lock_interoperates_with_operations_and_activity_lock(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub_path)

    # 1) updater.lock held -> is_updater_locked() == True & second updater run returns SKIPPED
    assert is_updater_locked(paths.updater_lock_path) is False
    lock = acquire_updater_lock(paths.updater_lock_path)
    assert lock is not None
    try:
        assert is_updater_locked(paths.updater_lock_path) is True
        assert acquire_updater_lock(paths.updater_lock_path) is None
        service = UpdaterService(paths, "https://release.invalid", notifier=lambda _m: True)
        skipped = service.run("gateway")
        assert skipped.state == "SKIPPED"
        assert "已有更新任务正在运行" in skipped.detail
    finally:
        lock.close()
    assert is_updater_locked(paths.updater_lock_path) is False

    # 2) activity.lock held by active agent/delivery -> updater rejects safely & writes FAILED status
    shared_activity = acquire_activity(paths.data_dir, exclusive=False)
    assert shared_activity is not None
    try:
        service = UpdaterService(paths, "https://release.invalid", notifier=lambda _m: True)
        blocked = service.run("normal")
        assert blocked.state == "FAILED"
        assert "更新未开始" in blocked.detail
        status = json.loads(paths.update_status_path.read_text(encoding="utf-8"))
        assert status["state"] == "FAILED"
        assert status["mode"] == "normal"
    finally:
        shared_activity.close()


# ---------------------------------------------------------------------------
# 7. scoped_install_network & runtime venv / status / selftest redaction
# ---------------------------------------------------------------------------


def test_scoped_install_network_strips_proxies_and_supports_test_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://proxy.invalid:1080")
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:8080")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:8080")
    monkeypatch.delenv("CODEX_TG_TEST_PIP_INDEX_URL", raising=False)
    monkeypatch.delenv("CODEX_TG_TEST_PIP_FIND_LINKS", raising=False)
    monkeypatch.delenv("CODEX_TG_TEST_NO_INDEX", raising=False)
    monkeypatch.delenv("CODEX_TG_ALLOW_INSECURE_TEST_URLS", raising=False)

    with scoped_install_network(tmp_path) as (env, net_root):
        for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
            assert proxy_key not in env
        assert env["PIP_INDEX_URL"] == "https://pypi.org/simple"
        assert "PIP_TRUSTED_HOST" not in env
        pip_conf = Path(env["PIP_CONFIG_FILE"])
        assert pip_conf == net_root / "pip.conf"
        assert pip_conf.is_file()
        if os.name != "nt":
            assert pip_conf.stat().st_mode & 0o777 == 0o600

    # Plaintext loopback HTTP must be rejected without explicit CODEX_TG_ALLOW_INSECURE_TEST_URLS=1
    monkeypatch.setenv("CODEX_TG_TEST_PIP_INDEX_URL", "http://127.0.0.1:18088/simple")
    with pytest.raises(ValueError, match="HTTPS"), scoped_install_network(tmp_path):
        pass

    # Plaintext non-loopback HTTP MUST ALWAYS be rejected (even with CODEX_TG_ALLOW_INSECURE_TEST_URLS=1)
    monkeypatch.setenv("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "1")
    monkeypatch.setenv("CODEX_TG_TEST_PIP_INDEX_URL", "http://pypi.evil.invalid/simple")
    with pytest.raises(ValueError, match="HTTPS"), scoped_install_network(tmp_path):
        pass

    # Explicit CODEX_TG_ALLOW_INSECURE_TEST_URLS=1 + loopback HTTP is allowed and sets PIP_TRUSTED_HOST
    monkeypatch.setenv("CODEX_TG_TEST_PIP_INDEX_URL", "http://127.0.0.1:18088/simple")
    monkeypatch.setenv("CODEX_TG_TEST_PIP_FIND_LINKS", str(tmp_path))
    monkeypatch.setenv("CODEX_TG_TEST_NO_INDEX", "1")
    with scoped_install_network(tmp_path) as (env, _net_root):
        assert env["PIP_INDEX_URL"] == "http://127.0.0.1:18088/simple"
        assert env["PIP_TRUSTED_HOST"] == "127.0.0.1"
        assert env["PIP_FIND_LINKS"] == str(tmp_path)
        assert env["PIP_NO_INDEX"] == "1"

    # HTTPS custom index never sets PIP_TRUSTED_HOST
    monkeypatch.setenv("CODEX_TG_TEST_PIP_INDEX_URL", "https://pypi.custom.example/simple")
    with scoped_install_network(tmp_path) as (env, _net_root):
        assert env["PIP_INDEX_URL"] == "https://pypi.custom.example/simple"
        assert "PIP_TRUSTED_HOST" not in env


def test_telegram_api_base_enforces_https_or_loopback_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_TG_TELEGRAM_API_BASE", raising=False)
    assert resolve_telegram_api_base() == "https://api.telegram.org"

    # Valid HTTPS and loopback HTTP
    assert resolve_telegram_api_base(raw="https://tg-relay.example.com/api/") == "https://tg-relay.example.com/api"
    assert resolve_telegram_api_base(raw="http://127.0.0.1:18080/") == "http://127.0.0.1:18080"
    assert resolve_telegram_api_base(raw="http://localhost:18081") == "http://localhost:18081"
    assert resolve_telegram_api_base(raw="http://[::1]:18082") == "http://[::1]:18082"

    # Public plaintext HTTP, credentials, query, and control characters MUST be rejected
    for bad in (
        "http://evil.example.com",
        "http://8.8.8.8:8080",
        "https://user:pass@api.telegram.org",
        "https://api.telegram.org/path?leak=1",
        "https://api.telegram.org\nX-Injected: 1",
        "ftp://127.0.0.1:21",
    ):
        with pytest.raises(ValueError):
            resolve_telegram_api_base(raw=bad)

    # Verify Telegram client, notify_telegram, and codex-tg-selftest all enforce this boundary
    monkeypatch.setenv("CODEX_TG_TELEGRAM_API_BASE", "http://public-plaintext.invalid")
    with pytest.raises(ValueError, match="HTTPS"):
        Telegram("123456:" + "A" * 30)
    with pytest.raises(ValueError, match="HTTPS"):
        notify_telegram(
            "test",
            env={
                "TELEGRAM_BOT_TOKEN": "123456:" + "A" * 30,
                "ALLOWED_CHAT_ID": "2002",
                "CODEX_TG_TELEGRAM_API_BASE": "http://public-plaintext.invalid",
            },
        )
    selftest_mod = _load_selftest_module()
    with pytest.raises(ValueError, match="HTTPS"):
        selftest_mod._telegram_api_base()


def test_runtime_venv_activation_relocation_and_rollback(tmp_path: Path) -> None:
    release = tmp_path / "release"
    active = release / ".venv"
    candidate = release / ".venv.candidate"
    active.mkdir(parents=True)
    candidate.mkdir()
    (active / "marker").write_text("old", encoding="ascii")
    (candidate / "marker").write_text("new", encoding="ascii")
    (candidate / "bin").mkdir()
    (candidate / "bin/tool").write_text(f"#!{candidate}/bin/python\nprint('hi')\n", encoding="utf-8")

    backup = activate_runtime_venv(release, candidate)
    assert backup is not None
    assert (active / "marker").read_text(encoding="ascii") == "new"
    assert (active / "bin/tool").read_text(encoding="utf-8").startswith(f"#!{active}/bin/python")
    restore_runtime_venv(release, backup)
    assert (active / "marker").read_text(encoding="ascii") == "old"
    assert list(release.glob(".venv.failed-*"))


def test_update_status_atomic_and_selftest_error_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    status_path = tmp_path / "data/update-status.json"
    write_update_status(status_path, "upd-42", "codex", "FAILED", "safe detail", notified=False)
    loaded = json.loads(status_path.read_text(encoding="utf-8"))
    assert loaded == {
        "id": "upd-42",
        "mode": "codex",
        "state": "FAILED",
        "detail": "safe detail",
        "notified": False,
        "updated_at": pytest.approx(time.time(), abs=5),
    }
    if os.name != "nt":
        assert status_path.stat().st_mode & 0o777 == 0o600

    token = "123456:" + "A" * 30
    api_key = "sk-test-secret-1234567890"
    fake_proc = subprocess.CompletedProcess(
        ["python", "selftest"],
        1,
        stdout="",
        stderr=f"SELFTEST_FAILED: Telegram {token} with {api_key} timed out\n",
    )
    monkeypatch.setattr("codex_tg.updater.probe.subprocess.run", lambda *_a, **_kw: fake_proc)
    with pytest.raises(RuntimeError) as raised:
        run_candidate_selftest(
            tmp_path / "python",
            tmp_path / "selftest",
            {"TELEGRAM_BOT_TOKEN": token, "CODEX_TG_API_KEY": api_key},
        )
    msg = str(raised.value)
    assert "candidate selftest failed" in msg
    assert "timed out" in msg
    assert token not in msg
    assert api_key not in msg


# ---------------------------------------------------------------------------
# 8. config_init (single authoritative source config_defaults.py)
# ---------------------------------------------------------------------------


def test_config_init_merges_authoritative_defaults_all_efforts_and_repeat_install(tmp_path: Path) -> None:
    pub_path = tmp_path / "release.pub"
    pub_path.write_text("pub", encoding="ascii")
    paths = UpdaterPaths(
        root=tmp_path / "root",
        release_public_key=pub_path,
        config_public_key=tmp_path / "config.pub",
        service_unit=tmp_path / "codex-tg.service",
        update_unit=tmp_path / "codex-tg-update@.service",
        updater_bin=tmp_path / "codex-tg-updater",
        cli_wrapper=tmp_path / "local-bin" / "codex",
        codex_home=tmp_path / "codex-home",
        env_file=tmp_path / "codex-tg.env",
    )
    paths.codex_home.mkdir(parents=True)
    (paths.codex_home / ".env").write_text('UNRELATED="keep-me"\nCODEX_TG_API_KEY="old"\n', encoding="utf-8")

    # Verify all 5 Claude effort levels (including max) and legacy modelSettings.effortLevel migration
    for effort in CLAUDE_EFFORT_LEVELS:
        merged_claude = json.loads(
            render_and_merge_claude_settings(
                {
                    "claude_model": "claude-opus-4-7",
                    "claude_effort": effort,
                    "claude_config_template": json.dumps(
                        {
                            "permissions": {"defaultMode": "default"},
                            "modelSettings": {"effortLevel": "low"},
                            "mcpServers": {},
                        }
                    ),
                }
            )
        )
        assert merged_claude["effortLevel"] == effort
        assert "modelSettings" not in merged_claude
        assert merged_claude["permissions"]["defaultMode"] == "dontAsk"

    # Legacy modelSettings.effortLevel cleanup preserves sibling model-scoped entries when present
    merged_with_nested = json.loads(
        render_and_merge_claude_settings(
            {
                "claude_config_template": json.dumps(
                    {
                        "model": "opus[1m]",
                        "modelSettings": {
                            "effortLevel": "high",
                            "opus": {"effortLevel": "max"},
                        },
                    }
                )
            }
        )
    )
    assert merged_with_nested["model"] == "opus[1m]"
    assert merged_with_nested["effortLevel"] == "high"
    assert merged_with_nested["modelSettings"] == {"opus": {"effortLevel": "max"}}

    claim = {
        "telegram_bot_token": "123456:" + "B" * 30,
        "allowed_user_id": 1001,
        "allowed_chat_id": 2002,
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
        "plan_reasoning_effort": "max",
        "gateway_version": "3.0.0",
        "release_base_url": "https://center.invalid/releases",
        "base_url": "https://codex.invalid/v1",
        "api_key": "sk-codex-secret-1234567890",
        "claude_base_url": "https://claude.invalid",
        "claude_api_key": "sk-ant-secret-1234567890",
        "claude_model": "claude-sonnet-4-6",
        "claude_effort": "max",
        "codex_config_template": render_codex_config(),
        "codex_config_template_version": 2,
        "claude_config_template": render_claude_settings(),
        "claude_config_template_version": 3,
        "codex_pre_instructions": "First line\nSecond line",
        "codex_pre_instructions_enabled": True,
    }
    summary = initialize_configurations(claim, paths=paths)
    assert summary["codex_config_written"] is True
    assert summary["claude_settings_written"] is True
    assert summary["dotenv_written"] is True
    assert summary["prompt_updated"] is True

    codex_cfg = tomllib.loads((paths.codex_home / "config.toml").read_text(encoding="utf-8"))
    assert codex_cfg["model_provider"] == "codex_tg"
    assert codex_cfg["model"] == "gpt-6.2-sol"
    assert codex_cfg["plan_mode_reasoning_effort"] == "max"
    assert "supports_websockets" not in codex_cfg["model_providers"]["codex_tg"]
    assert codex_cfg["model_providers"]["codex_tg"]["wire_api"] == "responses"
    assert codex_cfg["model_providers"]["codex_tg"]["base_url"] == "https://codex.invalid/v1"
    assert "model_catalog_url" not in codex_cfg["model_providers"]["codex_tg"]

    # Explicit supports_websockets = true / false in template must be preserved verbatim.
    ws_true_rendered = render_and_merge_codex_config(
        dict(
            claim,
            codex_config_template=render_codex_config(
                CodexTemplateOptions(supports_websockets=True)
            ),
        )
    )
    assert tomllib.loads(ws_true_rendered)["model_providers"]["codex_tg"]["supports_websockets"] is True

    ws_false_rendered = render_and_merge_codex_config(
        dict(
            claim,
            codex_config_template=render_codex_config(
                CodexTemplateOptions(supports_websockets=False)
            ),
        )
    )
    assert tomllib.loads(ws_false_rendered)["model_providers"]["codex_tg"]["supports_websockets"] is False

    # Omitting template falls back to default (no supports_websockets), while claim bool overrides cleanly.
    no_tpl_claim = {k: v for k, v in claim.items() if k != "codex_config_template"}
    default_rendered = render_and_merge_codex_config(no_tpl_claim)
    assert "supports_websockets" not in tomllib.loads(default_rendered)["model_providers"]["codex_tg"]
    claim_ws_true = render_and_merge_codex_config(
        dict(no_tpl_claim, supports_websockets=True)
    )
    assert tomllib.loads(claim_ws_true)["model_providers"]["codex_tg"]["supports_websockets"] is True
    with pytest.raises(ValueError, match="supports_websockets 必须是布尔值"):
        render_and_merge_codex_config(
            dict(no_tpl_claim, supports_websockets="yes")
        )

    claude_cfg = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
    assert claude_cfg["model"] == "claude-sonnet-4-6"
    assert claude_cfg["effortLevel"] == "max"
    assert claude_cfg["permissions"]["defaultMode"] == "dontAsk"

    dotenv_text = (paths.codex_home / ".env").read_text(encoding="utf-8")
    assert 'UNRELATED="keep-me"' in dotenv_text
    assert "CODEX_TG_API_KEY" not in dotenv_text
    assert "sk-codex-secret-1234567890" not in dotenv_text
    assert codex_cfg["sandbox_mode"] == "workspace-write"
    assert "sk-codex-secret-1234567890" in paths.credentials_path.read_text(encoding="utf-8")

    env_text = paths.env_file.read_text(encoding="utf-8")
    assert "HTTP_PROXY=" not in env_text
    assert "HTTPS_PROXY=" not in env_text
    assert 'CODEX_TG_CODEX_PROMPT_ENABLED="1"' in env_text

    # Repeat install with empty codex_pre_instructions MUST preserve existing prompt & DB state
    conn = sqlite3.connect(paths.database_path)
    try:
        conn.execute("UPDATE codex_prompt_state SET enabled=0, updated_at=5678 WHERE id=1")
        conn.commit()
    finally:
        conn.close()
    repeat_claim = dict(claim, codex_pre_instructions="", codex_pre_instructions_enabled=False)
    repeat_summary = initialize_configurations(repeat_claim, paths=paths)
    assert repeat_summary["prompt_updated"] is False
    assert paths.pre_instructions_path.read_text(encoding="utf-8") == "First line\nSecond line"
    with UnifiedStorage(paths.database_path) as storage:
        st = storage.sessions.codex_prompt_state()
        assert not st["enabled"]
        assert st["updated_at"] == 5678

    # Reject invalid/tampered templates cleanly
    with pytest.raises(ValueError, match="Codex 配置模板解析失败"):
        render_and_merge_codex_config({**claim, "codex_config_template": "not = [valid toml"})
    with pytest.raises(ValueError, match="Claude effortLevel"):
        render_and_merge_claude_settings({**claim, "claude_effort": "bogus"})


def test_config_init_blank_claim_inherits_custom_templates_and_omits_placeholder_base_url(
    tmp_path: Path,
) -> None:
    paths = UpdaterPaths(
        root=tmp_path / "root",
        release_public_key=tmp_path / "release.pub",
        config_public_key=tmp_path / "config.pub",
        service_unit=tmp_path / "codex-tg.service",
        update_unit=tmp_path / "codex-tg-update@.service",
        updater_bin=tmp_path / "codex-tg-updater",
        cli_wrapper=tmp_path / "local-bin" / "codex",
        codex_home=tmp_path / "codex-home",
        env_file=tmp_path / "codex-tg.env",
    )

    custom_codex_tpl = render_codex_config(
        CodexTemplateOptions(
            base_url=None,
            model="gpt-6.2-astra",
            effort="medium",
            plan_effort="ultra",
            verbosity="low",
        )
    )
    custom_claude_tpl = render_claude_settings(
        ClaudeTemplateOptions(model="opus[1m]", effort="max")
    )

    # 1. Blank/omitted/None model & effort & base_url fields inherit authoritative custom templates cleanly
    blank_claim: dict[str, Any] = {
        "telegram_bot_token": "123456:" + "D" * 30,
        "allowed_user_id": 1001,
        "allowed_chat_id": 2002,
        "model": "",
        "reasoning_effort": None,
        "plan_reasoning_effort": "",
        "claude_model": None,
        "claude_effort": "",
        "base_url": "",
        "gateway_version": "3.0.4",
        "release_base_url": "https://center.invalid/releases",
        "codex_config_template": custom_codex_tpl,
        "codex_config_template_version": 5,
        "claude_config_template": custom_claude_tpl,
        "claude_config_template_version": 6,
    }
    summary = initialize_configurations(blank_claim, paths=paths)
    assert summary["codex_config_written"] is True
    assert summary["claude_settings_written"] is True

    codex_raw = (paths.codex_home / "config.toml").read_text(encoding="utf-8")
    assert "https://api.openai.com/v1" not in codex_raw
    codex_cfg = tomllib.loads(codex_raw)
    assert codex_cfg["model"] == "gpt-6.2-astra"
    assert codex_cfg["model_reasoning_effort"] == "medium"
    assert codex_cfg["plan_mode_reasoning_effort"] == "ultra"
    assert "base_url" not in codex_cfg["model_providers"]["codex_tg"]

    claude_cfg = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
    assert claude_cfg["model"] == "opus[1m]"
    assert claude_cfg["effortLevel"] == "max"
    assert "modelSettings" not in claude_cfg
    assert "mcpServers" not in claude_cfg

    env_text = paths.env_file.read_text(encoding="utf-8")
    assert 'CODEX_TG_MODEL="gpt-6.2-astra"' in env_text
    assert 'CODEX_TG_REASONING_EFFORT="medium"' in env_text
    assert 'CODEX_TG_PLAN_REASONING_EFFORT="ultra"' in env_text
    assert 'CLAUDE_CODE_MODEL="opus[1m]"' in env_text
    assert 'CLAUDE_CODE_EFFORT="max"' in env_text

    # 2. Explicit claim overrides take precedence over template; explicit effort without plan follows effort
    override_claim = {
        **blank_claim,
        "model": "gpt-6.2-sol",
        "reasoning_effort": "xhigh",
        "plan_reasoning_effort": "",
        "claude_model": "sonnet[1m]",
        "claude_effort": "high",
        "base_url": "https://override.relay.invalid/v1",
    }
    with pytest.raises(ValueError):
        initialize_configurations(override_claim, paths=paths)
    merged_codex = tomllib.loads(render_and_merge_codex_config(override_claim))
    assert merged_codex["model"] == "gpt-6.2-sol"
    assert merged_codex["model_reasoning_effort"] == "xhigh"
    assert merged_codex["plan_mode_reasoning_effort"] == "xhigh"
    assert merged_codex["model_providers"]["codex_tg"]["base_url"] == "https://override.relay.invalid/v1"

    merged_claude = json.loads(render_and_merge_claude_settings(override_claim))
    assert merged_claude["model"] == "sonnet[1m]"
    assert merged_claude["effortLevel"] == "high"
    assert "modelSettings" not in merged_claude

    override_env = build_env_file_content(override_claim, paths=paths)
    assert 'CODEX_TG_MODEL="gpt-6.2-sol"' in override_env
    assert 'CODEX_TG_REASONING_EFFORT="xhigh"' in override_env
    assert 'CODEX_TG_PLAN_REASONING_EFFORT="xhigh"' in override_env
    assert 'CLAUDE_CODE_MODEL="sonnet[1m]"' in override_env
    assert 'CLAUDE_CODE_EFFORT="high"' in override_env

    # 3. Missing keys entirely in claim without templates fall back cleanly to single-source defaults (no KeyError)
    minimal_claim = {
        "telegram_bot_token": "123456:" + "E" * 30,
        "allowed_user_id": 1001,
        "allowed_chat_id": 2002,
        "gateway_version": "3.0.4",
        "release_base_url": "https://center.invalid/releases",
    }
    minimal_env = build_env_file_content(minimal_claim, paths=paths)
    assert 'CODEX_TG_MODEL="default"' in minimal_env
    assert 'CODEX_TG_REASONING_EFFORT="medium"' in minimal_env
    assert 'CODEX_TG_PLAN_REASONING_EFFORT="medium"' in minimal_env
    assert 'CLAUDE_CODE_MODEL="sonnet"' in minimal_env
    assert 'CLAUDE_CODE_EFFORT="high"' in minimal_env


# ---------------------------------------------------------------------------
# 9. wait_healthy v3.0 HealthServer payload contract
# ---------------------------------------------------------------------------


def test_wait_healthy_v3_engines_and_actual_response_on_failure() -> None:
    assert is_health_payload_ready(
        {
            "gateway": "ok",
            "db": True,
            "version": "3.0.0",
            "engines": {
                "codex": {"healthy": True, "detail": "ok"},
                "claude": {"healthy": True, "detail": "ok"},
            },
        },
        "3.0.0",
    )
    # Degraded or unhealthy engine must be rejected
    assert not is_health_payload_ready(
        {
            "gateway": "ok",
            "db": True,
            "version": "3.0.0",
            "engines": {
                "codex": {"healthy": True},
                "claude": {"healthy": False},
            },
        },
        "3.0.0",
    )
    # Legacy fallback without engines key
    assert is_health_payload_ready(
        {"gateway": "ok", "db": True, "codex_runtime": True, "version": "2.9.0"},
        "2.9.0",
    )

    # wait_healthy succeeds on v3.0 payload
    result = wait_healthy(
        "3.0.5",
        health_port=17654,
        timeout_attempts=2,
        poll_interval=0.0,
        check_service_active=lambda: True,
        fetch_health=lambda _url: json.dumps(
            {
                "gateway": "ok",
                "db": True,
                "version": "3.0.5",
                "engines": {"codex": {"healthy": True}, "claude": {"healthy": True}},
            }
        ),
        sleeper=lambda _s: None,
    )
    assert result["version"] == "3.0.5"

    # wait_healthy timeout includes actual response payload
    with pytest.raises(RuntimeError, match=r'"version":"3\.0\.1"'):
        wait_healthy(
            "3.0.5",
            health_port=17654,
            timeout_attempts=2,
            poll_interval=0.0,
            check_service_active=lambda: True,
            fetch_health=lambda _url: '{"gateway":"degraded","db":true,"version":"3.0.1","engines":{"codex":{"healthy":false}}}',
            sleeper=lambda _s: None,
        )


# ---------------------------------------------------------------------------
# 10. codex-tg-selftest: normal, bad config, fault injection, & sanitization
# ---------------------------------------------------------------------------


def _load_selftest_module() -> Any:
    name = f"codex_tg_selftest_{uuid.uuid4().hex}"
    path = ROOT / "gateway/bin/codex-tg-selftest"
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_selftest_fault_injection_config_audit_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selftest_script = ROOT / "gateway/bin/codex-tg-selftest"

    # 1) Fault injection hook immediately fails with clear message
    secret_token = "999888:" + "Z" * 30
    proc = subprocess.run(
        [sys.executable, str(selftest_script), "--skip-telegram"],
        env={
            **os.environ,
            "CODEX_TG_FORCE_SELFTEST_FAIL": "1",
            "TELEGRAM_BOT_TOKEN": secret_token,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert "CODEX_TG_FORCE_SELFTEST_FAIL" in proc.stderr
    assert secret_token not in proc.stderr

    # 2) Invalid Codex config causes check_configs to fail
    selftest_mod = _load_selftest_module()
    bad_codex_home = tmp_path / "bad-codex"
    bad_codex_home.mkdir()
    (bad_codex_home / "config.toml").write_text('model_provider = "missing_provider"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(bad_codex_home))
    monkeypatch.setenv("CODEX_TG_DATABASE", str(tmp_path / "data/gateway.db"))
    with pytest.raises(RuntimeError, match="Codex config audit failed"):
        selftest_mod.check_configs(only="codex")

    # 3) Valid authoritative v3.0 configs pass check_imports + check_configs
    good_codex_home = tmp_path / "good-codex"
    good_codex_home.mkdir()
    (good_codex_home / "config.toml").write_text(render_codex_config(), encoding="utf-8")
    claude_settings = tmp_path / "data/claude/settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    claude_settings.write_text(render_claude_settings(), encoding="utf-8")
    good_claude_bin = _make_fake_claude_script(
        tmp_path,
        "claude-selftest",
        "2.1.335",
        "--autocompact --forward-subagent-text --effort --output-format stream-json --permission-mode --permission-prompts --strict-mcp-config --restricted --tools dontAsk",
    )
    monkeypatch.setenv("CODEX_HOME", str(good_codex_home))
    monkeypatch.setenv("CODEX_TG_CLAUDE_BIN", str(good_claude_bin))
    selftest_mod.check_imports()
    selftest_mod.check_configs(only="claude")

    # 4) Secret redaction strips tokens and API keys
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secret_token)
    monkeypatch.setenv("CODEX_TG_API_KEY", "sk-codex-super-secret-9999")
    redacted = selftest_mod.sanitize_error_message(
        f"boom with {secret_token} and sk-codex-super-secret-9999 and Bearer my-jwt-secret"
    )
    assert secret_token not in redacted
    assert "sk-codex-super-secret-9999" not in redacted
    assert "my-jwt-secret" not in redacted


@pytest.mark.asyncio
async def test_selftest_telegram_and_health_url_via_local_mock_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import threading

    selftest_mod = _load_selftest_module()
    token = "777888:" + "T" * 30

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path == f"/bot{token}/getMe":
                body = json.dumps({"ok": True, "result": {"id": 777, "username": "test_bot"}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                body = json.dumps(
                    {
                        "gateway": "ok",
                        "db": True,
                        "version": "3.0.0",
                        "engines": {
                            "codex": {"healthy": True, "detail": "ok"},
                            "claude": {"healthy": True, "detail": "ok"},
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
        monkeypatch.setenv("CODEX_TG_TELEGRAM_API_BASE", f"http://127.0.0.1:{port}")
        await selftest_mod.check_telegram()
        await selftest_mod.check_health_url(f"http://127.0.0.1:{port}/health", expected_version="3.0.0")
        with pytest.raises(RuntimeError, match="unhealthy"):
            await selftest_mod.check_health_url(f"http://127.0.0.1:{port}/health", expected_version="9.9.9")
    finally:
        server.shutdown()
        server.server_close()


def test_config_init_and_install_helper_clis(tmp_path: Path) -> None:
    private, pub_path = _gen_keypair(tmp_path)
    _archive, gw_manifest, gw_sig = _make_gateway_release(tmp_path, "3.0.4", private)
    comp_manifest, comp_sig, _files = _make_components_fixture(tmp_path, private)

    env = {**os.environ, "PYTHONPATH": str(ROOT / "gateway")}

    # 1) install_helper verify-manifests
    verify_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "codex_tg.updater.install_helper",
            "verify-manifests",
            "--public-key",
            str(pub_path),
            "--gateway-manifest",
            str(gw_manifest),
            "--gateway-sig",
            str(gw_sig),
            "--expected-version",
            "3.0.4",
            "--components-manifest",
            str(comp_manifest),
            "--components-sig",
            str(comp_sig),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert verify_proc.returncode == 0, verify_proc.stderr
    parsed = json.loads(verify_proc.stdout)
    assert parsed["gateway_version"] == "3.0.4"
    assert parsed["codex_version"] == "0.174.0"
    assert parsed["claude_version"] == "2.1.335"

    # 2) config_init CLI end-to-end
    claim_file = tmp_path / "claim.json"
    claim_file.write_text(
        json.dumps(
            {
                "telegram_bot_token": "555666:" + "C" * 30,
                "allowed_user_id": 1001,
                "allowed_chat_id": 2002,
                "model": "gpt-6.2-sol",
                "reasoning_effort": "high",
                "plan_reasoning_effort": "xhigh",
                "gateway_version": "3.0.4",
                "release_base_url": "https://center.invalid/releases",
                "base_url": "https://codex.invalid/v1",
                "api_key": "sk-codex-cli-secret-123456",
                "claude_base_url": "https://claude.invalid",
                "claude_api_key": "sk-ant-cli-secret-123456",
                "claude_model": "sonnet",
                "claude_effort": "max",
            }
        ),
        encoding="utf-8",
    )
    cfg_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "codex_tg.updater.config_init",
            "--claim",
            str(claim_file),
            "--root",
            str(tmp_path / "inst-root"),
            "--codex-home",
            str(tmp_path / "inst-codex"),
            "--env-file",
            str(tmp_path / "inst.env"),
            "--release-public-key",
            str(pub_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cfg_proc.returncode == 0, cfg_proc.stderr
    assert "sk-codex-cli-secret-123456" not in cfg_proc.stdout
    assert "sk-ant-cli-secret-123456" not in cfg_proc.stdout
    assert (tmp_path / "inst-codex/config.toml").is_file()
    assert (tmp_path / "inst-root/data/claude/settings.json").is_file()
    assert (tmp_path / "inst.env").is_file()


def test_updater_cli_loads_env_file_defaults_without_overriding(tmp_path: Path) -> None:
    from codex_tg.updater.cli import _load_env_file_defaults

    env_file = tmp_path / "codex-tg.env"
    env_file.write_text(
        '# comment\nCODEX_TG_RELEASE_BASE_URL="https://example.invalid/releases"\n'
        'CODEX_TG_HEALTH_PORT=17654\nCODEX_TG_FORCE_SELFTEST_FAIL="0"\n',
        encoding="utf-8",
    )
    merged = _load_env_file_defaults(env_file, {"CODEX_TG_FORCE_SELFTEST_FAIL": "1"})
    assert merged["CODEX_TG_RELEASE_BASE_URL"] == "https://example.invalid/releases"
    assert merged["CODEX_TG_HEALTH_PORT"] == "17654"
    assert merged["CODEX_TG_FORCE_SELFTEST_FAIL"] == "1"


def test_updater_reexec_checks_sys_prefix_not_executable_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "opt"
    venv_dir = root / "current" / ".venv"
    venv_py = venv_dir / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="ascii")

    updater_path = ROOT / "gateway/bin/codex-tg-updater"
    loader = SourceFileLoader("codex_tg_updater_reexec_test", str(updater_path))
    spec = importlib.util.spec_from_loader("codex_tg_updater_reexec_test", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setenv("CODEX_TG_ROOT", str(root))
    monkeypatch.delenv("CODEX_TG_UPDATER_NO_REEXEC", raising=False)
    monkeypatch.delenv("CODEX_TG_UPDATER_REEXECED", raising=False)
    monkeypatch.setattr(mod.sys, "prefix", str(tmp_path / "usr"))
    # Even when sys.executable points to the same target as venv_py, sys.prefix mismatch must trigger reexec.
    monkeypatch.setattr(mod.sys, "executable", str(venv_py))
    monkeypatch.setattr(mod.os, "execv", lambda exe, argv: exec_calls.append((exe, list(argv))))

    mod._maybe_reexec_in_venv()
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == str(venv_py)

    # Once sys.prefix matches venv_dir (inside venv), no reexec occurs.
    exec_calls.clear()
    monkeypatch.delenv("CODEX_TG_UPDATER_REEXECED", raising=False)
    monkeypatch.setattr(mod.sys, "prefix", str(venv_dir))
    mod._maybe_reexec_in_venv()
    assert exec_calls == []


