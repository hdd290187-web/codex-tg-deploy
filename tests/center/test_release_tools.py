"""Tests for release-tools: release.py, component_sync_cli.py, prune_releases.py, bootstrap scripts."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import bootstrap_center
import bootstrap_keys
import component_sync_cli
import prune_releases
import pytest
import release as release_tool
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from codex_deploy.db import Database
from codex_deploy.services.component_sync import ComponentSyncEngine
from codex_tg.i18n import locale_scope, t
from codex_tg.router import update_panel
from codex_tg.ui.formatters import Sanitizer
from codex_tg.updater.crypto import parse_gateway_manifest

from .conftest import (
    ROOT,
    KeyMaterial,
    OsProxy,
    StaticSandboxVerifier,
    StaticUpstreamFetcher,
    make_component_candidate,
)


def test_bootstrap_keys_generates_ed25519_keypairs_and_refuses_overwrite(tmp_path: Path) -> None:
    keys_dir = tmp_path / "keys"
    assert bootstrap_keys.main(["--keys-dir", str(keys_dir), "--only", "all"]) == 0

    for name in (
        "release-private.pem",
        "release-public.pem",
        "config-template-private.pem",
        "config-template-public.pem",
    ):
        assert (keys_dir / name).is_file()

    # Verify generated release keypair actually signs and verifies.
    priv = serialization.load_pem_private_key((keys_dir / "release-private.pem").read_bytes(), password=None)
    pub = serialization.load_pem_public_key((keys_dir / "release-public.pem").read_bytes())
    assert isinstance(priv, Ed25519PrivateKey) and isinstance(pub, Ed25519PublicKey)
    sig = priv.sign(b"codex-tg-v3-check")
    pub.verify(sig, b"codex-tg-v3-check")

    # Running a second time must refuse to overwrite existing keys.
    with pytest.raises(SystemExit):
        bootstrap_keys.main(["--keys-dir", str(keys_dir), "--only", "all"])


def test_bootstrap_center_writes_clean_v3_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_env = tmp_path / "codex-deploy.env"
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "bootstrap-demo-passphrase")

    rc = bootstrap_center.main(
        [
            "--output",
            str(out_env),
            "--public-base-url",
            "https://deploy.example.invalid/codex-deploy",
            "--data-dir",
            "/opt/codex-deploy/data",
            "--releases-dir",
            "/opt/codex-deploy/releases",
            "--keys-dir",
            "/opt/codex-deploy/keys",
        ]
    )
    assert rc == 0
    assert out_env.is_file()

    parsed: dict[str, str] = {}
    for line in out_env.read_text(encoding="utf-8").splitlines():
        key, raw_val = line.split("=", 1)
        parsed[key] = raw_val.strip('"')

    assert PasswordHasher().verify(parsed["CODEX_DEPLOY_PASSWORD_HASH"], "bootstrap-demo-passphrase")
    assert len(base64.urlsafe_b64decode(parsed["CODEX_DEPLOY_MASTER_KEY"])) == 32
    assert len(base64.urlsafe_b64decode(parsed["CODEX_DEPLOY_TOKEN_PEPPER"])) == 32
    assert parsed["PUBLIC_BASE_URL"] == "https://deploy.example.invalid/codex-deploy"
    assert parsed["CODEX_DEPLOY_TRIGGER_FILE"] == "/opt/codex-deploy/data/component-sync.trigger"
    assert "CODEX_DEPLOY_RELEASE_PRIVATE_KEY" not in parsed

    # Refuses to overwrite existing file.
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "another-pass")
    with pytest.raises(SystemExit, match="already exists"):
        bootstrap_center.main(
            ["--output", str(out_env), "--locale", "en", "--public-base-url", parsed["PUBLIC_BASE_URL"]]
        )


def test_release_tool_builds_lightweight_signed_gateway_archive_under_500kb(
    tmp_path: Path,
    key_material: KeyMaterial,
) -> None:
    releases_dir = tmp_path / "releases"
    keys_dir = key_material.release_private.parent
    version = (ROOT / "VERSION").read_text(encoding="ascii").strip()

    manifest = release_tool.publish(
        version,
        project_root=ROOT,
        release_dir=releases_dir,
        keys_dir=keys_dir,
    )
    archive_path = releases_dir / f"codex-tg-{version}.tar.gz"
    assert archive_path.is_file()
    archive_size = archive_path.stat().st_size
    assert 0 < archive_size < 500 * 1024, f"Gateway archive unexpectedly large: {archive_size} bytes"
    assert manifest["size"] == archive_size
    assert manifest["sdk"].startswith("openai-codex==")

    # Inspect tar contents: no bytecode, includes VERSION, requirements.lock, and config public key.
    with tarfile.open(archive_path, "r:gz") as bundle:
        names = bundle.getnames()
    assert not any("__pycache__" in n or n.endswith((".pyc", ".pyo")) for n in names)
    assert "VERSION" in names
    assert "requirements.lock" in names
    assert "codex_tg/__init__.py" in names
    assert "config-template-public.pem" in names

    # Both signed manifests must include only this release's changelog section.
    pub = serialization.load_pem_public_key(key_material.release_public.read_bytes())
    assert isinstance(pub, Ed25519PublicKey)
    for stem in ("latest", f"codex-tg-{version}"):
        m_bytes = (releases_dir / f"{stem}.json").read_bytes()
        s_bytes = (releases_dir / f"{stem}.json.sig").read_bytes()
        pub.verify(s_bytes, m_bytes)
        parsed = parse_gateway_manifest(m_bytes)
        assert parsed.version == version
        assert 0 < len(parsed.notes) <= 800 and "## [" not in parsed.notes
        assert parsed.notes == manifest["notes"]
        english, chinese = parsed.notes.splitlines()
        assert english.startswith("[en] ") and "backup" in english and "rollback" in english
        assert chinese.startswith("[zh-CN] ") and "备份" in chinese and "回退" in chinese

    # Re-publishing the same version fails safely.
    with pytest.raises(RuntimeError, match="already exists"):
        release_tool.publish(
            version,
            project_root=ROOT,
            release_dir=releases_dir,
            keys_dir=keys_dir,
        )


async def test_signed_update_preview_selects_language_and_keeps_legacy_notes(
    tmp_path: Path, key_material: KeyMaterial, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "releases"
    version = (ROOT / "VERSION").read_text("ascii").strip()
    manifest = release_tool.publish(
        version, project_root=ROOT, keys_dir=key_material.release_private.parent, release_dir=directory,
    )
    files = {name: (directory / name).read_bytes() for name in ("latest.json", "latest.json.sig")}

    def download(url: str, path: Path, **kwargs: object) -> int:
        name = url.rsplit("/", 1)[-1]
        if name == "components.json":
            raise FileNotFoundError(name)
        return path.write_bytes(files[name])

    async def health() -> dict[str, object]:
        return {}

    monkeypatch.setattr(update_panel, "download_file", download)
    context = SimpleNamespace(
        config=SimpleNamespace(
            version="3.1.0", release_base_url="https://example.invalid/releases",
            release_public_key_path=key_material.release_public,
        ),
        registry=SimpleNamespace(health_check_all=health),
        sanitizer=Sanitizer(include_env_secrets=False),
    )
    for locale in ("en", "zh-CN"):
        with locale_scope(locale):
            panel = await update_panel.update_preview(context)
            assert t("update.notes") in panel and version in panel and len(panel) <= 800
            assert "[en]" not in panel and "[zh-CN]" not in panel
            if locale == "en":
                assert "backup" in panel and "rollback" in panel and "回退" not in panel
            else:
                assert "备份" in panel and "回退" in panel and "rollback" not in panel

    # Exercise the same verification path with an older single-string manifest.
    private, _ = release_tool.load_signing_keys(key_material.release_private.parent)
    for old in ("Earlier release notes.", "旧版更新记录。", "[en] a single historic line", "", None):
        historic = {**manifest, "version": "3.2.0", "archive": "codex-tg-3.2.0.tar.gz", "notes": old}
        if old is None:
            del historic["notes"]
        raw = json.dumps(historic).encode()
        files.update({"latest.json": raw, "latest.json.sig": private.sign(raw)})
        for locale in ("en", "zh-CN"):
            with locale_scope(locale):
                panel = await update_panel.update_preview(context)
                assert "3.2.0" in panel and (t("update.notes") in panel) == bool(old)
                if old:
                    assert old in panel
    files["latest.json"] = json.dumps(manifest).encode()
    with locale_scope("en"):
        panel = await update_panel.update_preview(context)
        assert t("update.notes") not in panel and version not in panel


def test_bilingual_notes_limit_and_explicit_version_precedence(tmp_path: Path) -> None:
    (tmp_path / "VERSION").write_text("4.0.0\n", encoding="ascii")
    changelog = tmp_path / "CHANGELOG.md"
    notes = "[en] " + "A" * (800 - len("[en] \n[zh-CN] 更新")) + "\n[zh-CN] 更新"
    assert len(notes) == 800

    def write_summary(summary: str) -> None:
        changelog.write_text(
            f"## [Unreleased] — 4.0.0 candidate\n\n<!-- gateway-notes\n{summary}\n-->\n"
            + "Full details. " * 200 + "\n## [3.2.0]\nPrior version.\n", encoding="utf-8",
        )

    write_summary(notes)
    assert release_tool._manifest("4.0.0", b"test", "sdk", tmp_path)["notes"] == notes
    assert release_tool._manifest("3.2.0", b"test", "sdk", tmp_path)["notes"] == "Prior version."
    assert "notes" not in release_tool._manifest("4.0.1", b"test", "sdk", tmp_path)
    for invalid in (notes + "字", "[en] Only one language", "[en] A\n[zh-CN] ", "[en] A\n[en] B"):
        write_summary(invalid)
        with pytest.raises(release_tool.ToolError, match="CHANGELOG.md"):
            release_tool._manifest("4.0.0", b"test", "sdk", tmp_path)


def test_component_sync_cli_bootstrap_verify_sync_and_rollback(
    tmp_path: Path,
    key_material: KeyMaterial,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "data" / "deploy.db"
    releases_dir = tmp_path / "releases"
    trigger_path = tmp_path / "data" / "component-sync.trigger"
    cand_v1 = make_component_candidate("0.173.0", "2.1.332")
    cand_v2 = make_component_candidate("0.174.0", "2.1.340")
    fetcher = StaticUpstreamFetcher(cand_v1)
    verifier = StaticSandboxVerifier()

    def fake_build_engine(args: argparse.Namespace) -> ComponentSyncEngine:
        return ComponentSyncEngine(
            db=Database(args.database),
            release_dir=args.release_dir,
            private_key_path=args.private_key,
            public_key_path=args.public_key,
            upstream_fetcher=fetcher,
            sandbox_verifier=verifier,
        )

    monkeypatch.setattr(component_sync_cli, "_build_engine", fake_build_engine)

    common = [
        "--database",
        str(db_path),
        "--release-dir",
        str(releases_dir),
        "--private-key",
        str(key_material.release_private),
        "--public-key",
        str(key_material.release_public),
        "--trigger-file",
        str(trigger_path),
        "--json",
    ]

    # 1) bootstrap v1
    assert component_sync_cli.main([*common, "bootstrap"]) == 0
    boot_out = json.loads(capsys.readouterr().out)
    assert boot_out["status"] == "SUCCEEDED"
    v1_release_id = boot_out["release_id"]
    assert v1_release_id

    # 2) verify live components.json(.sig)
    assert component_sync_cli.main([*common, "verify"]) == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["present"] is True
    assert verify_out["signature_valid"] is True
    assert verify_out["release_id"] == v1_release_id

    # 3) Only the opt-in timer checks v2 when no Web request is queued.
    fetcher.candidate = cand_v2
    before = list(fetcher.calls)
    assert component_sync_cli.main([*common, "sync"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert fetcher.calls == before
    assert component_sync_cli.main([*common, "scheduled"]) == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert len(sync_out) == 1 and sync_out[0]["status"] == "SUCCEEDED"
    assert sync_out[0]["codex_version"] == "0.174.0"

    # 4) rollback back to v1
    assert component_sync_cli.main([*common, "rollback", "--release-id", v1_release_id]) == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["status"] == "SUCCEEDED"
    assert rb_out["release_id"] == v1_release_id

    # 5) verify confirms v1 is active and signed (both leading --json and trailing --json work)
    assert component_sync_cli.main([*common, "verify"]) == 0
    verify_after = json.loads(capsys.readouterr().out)
    assert verify_after["release_id"] == v1_release_id
    assert verify_after["codex_version"] == "0.173.0"

    common_no_json = [arg for arg in common if arg != "--json"]
    assert component_sync_cli.main([*common_no_json, "verify", "--json"]) == 0
    verify_trailing = json.loads(capsys.readouterr().out)
    assert verify_trailing["present"] is True
    assert verify_trailing["signature_valid"] is True
    assert verify_trailing["release_id"] == v1_release_id

    assert component_sync_cli.main([*common_no_json, "sync", "--no-empty-check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    # Verify leading --json is never clobbered by subcommand defaults.
    parsed_leading = component_sync_cli.build_parser().parse_args(["--json", "check"])
    parsed_trailing = component_sync_cli.build_parser().parse_args(["check", "--json"])
    parsed_plain = component_sync_cli.build_parser().parse_args(["check"])
    assert parsed_leading.as_json is True
    assert parsed_trailing.as_json is True
    assert parsed_plain.as_json is False


def test_prune_releases_protects_latest_and_active_component_snapshot(tmp_path: Path) -> None:
    rel = tmp_path / "releases"
    hist = rel / "history"
    hist.mkdir(parents=True)

    # Create 7 Gateway releases (keep=3 should keep top 3 + pinned latest if older).
    for idx in range(1, 8):
        ver = f"3.0.{idx}"
        (rel / f"codex-tg-{ver}.json").write_text(json.dumps({"version": ver}), encoding="utf-8")
        (rel / f"codex-tg-{ver}.json.sig").write_bytes(b"s" * 64)
        (rel / f"codex-tg-{ver}.tar.gz").write_bytes(b"tar")
    # Pin latest.json to 3.0.1 to prove latest.json target is always protected even if older!
    (rel / "latest.json").write_text(json.dumps({"version": "3.0.1"}), encoding="utf-8")
    (rel / "latest.json.sig").write_bytes(b"s" * 64)

    # Create 6 component history snapshots with monotonic mtimes; active is oldest snap-01.
    for idx in range(1, 7):
        rid = f"2026010{idx}T000000Z-codex-0.173.{idx}-claude-2.1.33{idx}"
        jf = hist / f"components-{rid}.json"
        sf = hist / f"components-{rid}.json.sig"
        jf.write_text(json.dumps({"release_id": rid}), encoding="utf-8")
        sf.write_bytes(b"c" * 64)
        mtime = 1_700_000_000 + idx * 100
        os.utime(jf, (mtime, mtime))
        os.utime(sf, (mtime, mtime))

    oldest_rid = "20260101T000000Z-codex-0.173.1-claude-2.1.331"
    (rel / "components.json").write_text(json.dumps({"release_id": oldest_rid}), encoding="utf-8")
    (rel / "components.json.sig").write_bytes(b"c" * 64)

    # Dry run does not delete anything.
    assert prune_releases.main(["--release-dir", str(rel), "--keep", "3", "--keep-components", "2"]) == 0
    assert (rel / "codex-tg-3.0.2.tar.gz").is_file()

    # Apply pruning.
    assert prune_releases.main(["--release-dir", str(rel), "--keep", "3", "--keep-components", "2", "--apply"]) == 0

    # Protected Gateway releases: 3.0.7, 3.0.6, 3.0.5 (top 3) + 3.0.1 (latest.json) + latest.json(.sig).
    for kept in ("3.0.7", "3.0.6", "3.0.5", "3.0.1"):
        assert (rel / f"codex-tg-{kept}.json").is_file()
        assert (rel / f"codex-tg-{kept}.tar.gz").is_file()
    for pruned in ("3.0.4", "3.0.3", "3.0.2"):
        assert not (rel / f"codex-tg-{pruned}.json").exists()
        assert not (rel / f"codex-tg-{pruned}.tar.gz").exists()
    assert (rel / "latest.json").is_file() and (rel / "latest.json.sig").is_file()

    # Protected Component snapshots: top 2 newest (06, 05) + active (01) + live components.json(.sig).
    assert (rel / "components.json").is_file() and (rel / "components.json.sig").is_file()
    for kept_idx in (1, 5, 6):
        rid = f"2026010{kept_idx}T000000Z-codex-0.173.{kept_idx}-claude-2.1.33{kept_idx}"
        assert (hist / f"components-{rid}.json").is_file()
        assert (hist / f"components-{rid}.json.sig").is_file()
    for pruned_idx in (2, 3, 4):
        rid = f"2026010{pruned_idx}T000000Z-codex-0.173.{pruned_idx}-claude-2.1.33{pruned_idx}"
        assert not (hist / f"components-{rid}.json").exists()
        assert not (hist / f"components-{rid}.json.sig").exists()


def test_release_ensure_public_dir_sets_0755_on_posix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker #3: release.ensure_public_dir creates directory and enforces 0o755 on POSIX."""
    target = tmp_path / "nested" / "releases"
    chmod_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        release_tool,
        "os",
        OsProxy(name="posix", chmod=lambda path, mode: chmod_calls.append((str(path), mode))),
    )

    release_tool.ensure_public_dir(target)
    assert target.is_dir()
    assert chmod_calls == [(str(target), 0o755)]


def test_release_cli_main_missing_version_file_bump_and_deterministic_gzip(
    tmp_path: Path,
    key_material: KeyMaterial,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Major #5 & Minor #3: release.py CLI works without pre-existing VERSION, supports --bump, and is deterministic."""
    releases_dir = tmp_path / "cli-releases"
    keys_dir = key_material.release_private.parent
    version_file = tmp_path / "meta" / "VERSION"
    assert not version_file.exists()

    # --bump must fail clearly when VERSION does not exist yet.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release.py",
            "release",
            "--bump",
            "patch",
            "--skip-tests",
            "--project-root",
            str(ROOT),
            "--release-dir",
            str(releases_dir),
            "--keys-dir",
            str(keys_dir),
            "--version-file",
            str(version_file),
        ],
    )
    with pytest.raises(RuntimeError, match="version file not found"):
        release_tool.main()

    # --version succeeds when VERSION does not exist and writes VERSION atomically.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release.py",
            "release",
            "--version",
            "3.0.0",
            "--skip-tests",
            "--project-root",
            str(ROOT),
            "--release-dir",
            str(releases_dir),
            "--keys-dir",
            str(keys_dir),
            "--version-file",
            str(version_file),
        ],
    )
    release_tool.main()
    assert version_file.read_text(encoding="ascii") == "3.0.0\n"
    assert (releases_dir / "codex-tg-3.0.0.tar.gz").is_file()
    assert (releases_dir / "latest.json").is_file()

    # --bump patch increments VERSION to 3.0.1 and publishes signed release.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "release.py",
            "release",
            "--bump",
            "patch",
            "--skip-tests",
            "--project-root",
            str(ROOT),
            "--release-dir",
            str(releases_dir),
            "--keys-dir",
            str(keys_dir),
            "--version-file",
            str(version_file),
        ],
    )
    release_tool.main()
    assert version_file.read_text(encoding="ascii") == "3.0.1\n"
    latest = json.loads((releases_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest["version"] == "3.0.1"

    # Byte-for-byte deterministic gzip (mtime=0) across repeated archive builds (< 500 KB).
    archive_a = tmp_path / "det-a" / "codex-tg-3.0.2.tar.gz"
    archive_b = tmp_path / "det-b" / "codex-tg-3.0.2.tar.gz"
    release_tool.build_archive("3.0.2", archive_a, project_root=ROOT, keys_dir=keys_dir)
    release_tool.build_archive("3.0.2", archive_b, project_root=ROOT, keys_dir=keys_dir)
    bytes_a = archive_a.read_bytes()
    bytes_b = archive_b.read_bytes()
    assert bytes_a == bytes_b
    assert 0 < len(bytes_a) < 500 * 1024
