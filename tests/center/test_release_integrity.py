"""All signer, publication and failure injection tests use private temporary trees."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import bootstrap_keys
import gateway_archive
import prune_releases
import pytest
import release
import release_fs
from release_i18n import ToolError

from .conftest import ROOT, KeyMaterial


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    target = tmp_path / "checkout"
    for name in gateway_archive.FILES:
        dest = target / "gateway" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / "gateway" / name, dest)
    (target / "VERSION").write_text("4.0.0\n", encoding="ascii")
    (target / "CHANGELOG.md").write_text(
        "## [Unreleased]\n\nCandidate notes.\n\n## [3.2.0]\nOlder notes.\n", encoding="utf-8"
    )
    return target


@pytest.mark.parametrize(
    "name",
    [
        "codex_tg/.env",
        "codex_tg/engine/private.py",
        "bin/release-private.pem",
        "systemd/extra.service",
        "codex_tg/locales/auth.json",
        "codex_tg/session.db",
        "backup.log",
    ],
)
def test_rejects_any_unreviewed_file(checkout: Path, name: str) -> None:
    output = checkout / "out.tar.gz"
    (checkout / "gateway" / name).write_bytes(b"synthetic")
    with pytest.raises(ToolError, match="Unexpected Gateway entry"):
        release.build_archive("4.0.0", output, project_root=checkout)
    assert not output.exists()


def test_rejects_linked_sources_and_reparse_points(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    victim = checkout / "gateway/codex_tg/telegram.py"
    os.link(victim, checkout / "copy")
    with pytest.raises(ToolError, match="linked"):
        release.build_archive("4.0.0", checkout / "out", project_root=checkout)
    (checkout / "copy").unlink()
    if os.name != "nt":
        (checkout / "gateway/bin/linked").symlink_to(checkout / "missing")
        with pytest.raises(ToolError, match="linked"):
            release.build_archive("4.0.0", checkout / "out", project_root=checkout)
        (checkout / "gateway/bin/linked").unlink()
    # Windows Developer Mode isn't required for this regression check.
    original = Path.lstat
    linked_dir = checkout / "gateway/codex_tg/locales"

    def junction(path: Path) -> os.stat_result | SimpleNamespace:
        if path == linked_dir:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", junction)
    with pytest.raises(ToolError, match="linked"):
        release.build_archive("4.0.0", checkout / "out", project_root=checkout)


@pytest.mark.parametrize(
    "name",
    [
        "bin/codex-tg-manage",
        "codex_tg/engine/claude.py",
        "codex_tg/boundaries.py",
        "codex_tg/locales/runtime/zh-CN.json",
        "codex_tg/updater/locales/en.json",
        "systemd/codex-tg-update@.service",
        "systemd/codex-tg-update-request.socket",
        "systemd/codex-tg-update-request@.service",
        "codex_tg/updater/update_request.py",
        "requirements.lock",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
    ],
)
def test_incomplete_runtime_cannot_be_signed(checkout: Path, key_material: KeyMaterial, name: str) -> None:
    (checkout / "gateway" / name).unlink()
    with pytest.raises(ToolError, match="missing"):
        release.publish("4.0.0", project_root=checkout, keys_dir=key_material.release_private.parent)
    assert not (checkout / "releases").exists()


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("codex_tg/engine/claude.py", b"# " + b"sk-" + b"z" * 42),
        ("codex_tg/app.py", b"# " + b"-----BEGIN " + b"PRIVATE KEY-----"),
        ("codex_tg/app.py", b"CODEX_DEPLOY_MASTER_KEY=" + b"a" * 43),
        ("codex_tg/app.py", b"# https://user:" + b"a" * 16 + b"@example.invalid"),
        ("codex_tg/boundaries.py", b"\n"),
        ("systemd/codex-tg-update-request.socket", b"[Service]\nExecStart=/bin/false\n"),
        ("systemd/codex-tg-update-request.socket", b"[Socket]\n# ListenStream=/dummy\nListenStream=\n"),
        ("systemd/codex-tg-update-request@.service", b"[Socket]\nListenStream=/dummy\n"),
        ("bin/codex-tg-manage", b"not valid python!"),
        ("codex_tg/__init__.py", b"__version__ = None"),
        ("codex_tg/locales/en.json", b'{"invalid":"x","invalid":"y"}'),
        ("codex_tg/updater/locales/en.json", b'{"missing":"{value}"}'),
        ("requirements.lock", b"openai-codex==0.173.0\nopenai-codex-cli-bin==0.170.0\n"),
    ],
    ids=[
        "api-token",
        "private-key",
        "bare-secret",
        "url-password",
        "truncated-module",
        "socket-wrong-section",
        "socket-empty-listener",
        "service-missing-exec",
        "invalid-entry-point",
        "invalid-version",
        "duplicate-message",
        "placeholder",
        "sdk-mismatch",
    ],
)
def test_invalid_or_sensitive_content_is_blocked_without_echo(checkout: Path, name: str, payload: bytes) -> None:
    (checkout / "gateway" / name).write_bytes(payload)
    with pytest.raises(ToolError) as error:
        release.build_archive("4.0.0", checkout / "out", project_root=checkout)
    assert payload.decode() not in str(error.value) and not (checkout / "out").exists()


@pytest.mark.parametrize(
    ("english", "chinese"),
    [
        ("{name}", "{name} {name}"),
        ("{n:.1f} {n:.2f} {n:.2f}", "{n:.1f} {n:.1f} {n:.2f}"),
        ("{name!s} {name!r} {name!s}", "{name!s} {name!r} {name!r}"),
        ("{}", "{}"),
        ("{0}", "{0}"),
        ("{user.name}", "{user.name}"),
        ("{name!q}", "{name!q}"),
    ],
)
def test_catalog_fields_checked_before_signing_and_during_runtime_verification(
    checkout: Path, key_material: KeyMaterial, english: str, chinese: str,
) -> None:
    files = gateway_archive.gateway_files(checkout, "4.0.0")
    for locale, message in (("en", english), ("zh-CN", chinese)):
        name = f"codex_tg/locales/runtime/{locale}.json"
        catalog = json.loads(files[name])
        catalog["runtime.example"] = message
        files[name] = json.dumps(catalog, ensure_ascii=False).encode()
        (checkout / "gateway" / name).write_bytes(files[name])
    with pytest.raises(ToolError) as error:
        release.publish("4.0.0", project_root=checkout, keys_dir=key_material.release_private.parent)
    assert error.value.key == "file.invalid" and not (checkout / "releases").exists()
    template = gateway_archive.public_key(key_material.config_public)
    files.update({"VERSION": b"4.0.0\n", "config-template-public.pem": gateway_archive.pem(template)})
    archive = gateway_archive.pack(files, release.MAX_ARCHIVE_BYTES)
    with pytest.raises(ToolError) as error:
        gateway_archive.verify_runtime(archive, "4.0.0", template)
    assert error.value.key == "file.invalid"


def test_incomplete_license_is_rejected_before_signing_and_by_strict_verification(
    checkout: Path, key_material: KeyMaterial,
) -> None:
    files = gateway_archive.gateway_files(checkout, "4.0.0")
    files["LICENSE"] = files["LICENSE"].split(b"Permission is hereby", 1)[0]
    (checkout / "gateway/LICENSE").write_bytes(files["LICENSE"])
    with pytest.raises(ToolError, match="LICENSE"):
        release.publish("4.0.0", project_root=checkout, keys_dir=key_material.release_private.parent)
    assert not (checkout / "releases").exists()
    template = gateway_archive.public_key(key_material.config_public)
    files.update({"VERSION": b"4.0.0\n", "config-template-public.pem": gateway_archive.pem(template)})
    raw = gateway_archive.pack(files, release.MAX_ARCHIVE_BYTES)
    with pytest.raises(ToolError, match="LICENSE"):
        gateway_archive.verify_runtime(raw, "4.0.0", template)


def test_catalog_fields_allow_reordering_repetition_and_escaped_braces() -> None:
    gateway_archive.validate_locales({
        "locales/en.json": b'{"label":"{{example}} {n:,.2f} {name!s} {n:,.2f}"}',
        "locales/zh-CN.json": b'{"label":"{name!s} {n:,.2f} {n:,.2f} {{example}}"}',
    })


@pytest.mark.parametrize("prefix", [b"/bot", b"/BOT"], ids=["bot-url", "uppercase-bot-url"])
def test_telegram_url_is_rejected_without_echo(checkout: Path, prefix: bytes) -> None:
    token = b"0" * 9 + b":" + b"x" * 35
    url = b"https://telegram.example.invalid" + prefix + token + b"/getMe"
    with (checkout / "gateway/codex_tg/telegram.py").open("ab") as module:
        module.write(b"\n# " + url + b"\n")
    output = checkout / "blocked.tar.gz"
    with pytest.raises(ToolError) as error:
        release.build_archive("4.0.0", output, project_root=checkout)
    assert error.value.key == "file.secret"
    assert all(token.decode() not in error.value.render(locale) for locale in ("en", "zh-CN"))
    assert not output.exists()


def test_archive_limit_is_enforced_without_clobbering_target(checkout: Path) -> None:
    assert release.MAX_ARCHIVE_BYTES == 500 * 1024
    output = checkout / "out"
    output.write_bytes(b"prior")
    with (checkout / "gateway/codex_tg/app.py").open("ab") as app:
        app.write(b"\n# " + os.urandom(600_000).hex().encode("ascii"))
    with pytest.raises(ToolError, match="512000"):
        release.build_archive("4.0.0", output, project_root=checkout)
    assert output.read_bytes() == b"prior"


def test_cross_checkout_reproducibility_and_version_notes(
    checkout: Path, key_material: KeyMaterial, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    keys = key_material.release_private.parent
    first = checkout / "first"
    second = checkout / "second"
    for source in (checkout / "gateway").rglob("*"):
        if source.is_file():
            source.write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
    a = release.publish("4.0.0", project_root=checkout, keys_dir=keys, release_dir=first)
    assert a["notes"] == "Candidate notes." and a["published_at"] == "2023-11-14T22:13:20+00:00"
    for source in (checkout / "gateway").rglob("*"):
        if source.is_file():
            source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))
            os.utime(source, (1700000100, 1700000100))
            source.chmod(0o755)
    b = release.publish("4.0.0", project_root=checkout, keys_dir=keys, release_dir=second)
    assert a == b
    assert {p.name: p.read_bytes() for p in first.iterdir()} == {p.name: p.read_bytes() for p in second.iterdir()}
    assert "notes" not in release.publish("4.0.1", project_root=checkout, keys_dir=keys, release_dir=second)


@pytest.mark.parametrize("fault", ["latest.json.sig", "latest.json", "VERSION", "codex-tg-4.0.1.json"])
def test_interrupted_write_restores_previous_release_and_permits_retry(
    checkout: Path,
    key_material: KeyMaterial,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    output, version_file = checkout / "releases", checkout / "VERSION"
    keys = key_material.release_private.parent
    release.publish("4.0.0", project_root=checkout, keys_dir=keys)
    old = {p.name: p.read_bytes() for p in output.iterdir()}
    replace = os.replace
    failed = False

    def interrupt(src: Path, dst: Path) -> None:
        nonlocal failed
        if not failed and (dst == output / fault or (fault == "VERSION" and dst == version_file)):
            failed = True
            raise OSError("synthetic disk failure")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="synthetic"):
            release.publish("4.0.1", project_root=checkout, keys_dir=keys, version_file=version_file)
    assert failed and version_file.read_text().strip() == "4.0.0"
    assert old == {p.name: p.read_bytes() for p in output.iterdir()}
    release.publish("4.0.1", project_root=checkout, keys_dir=keys, version_file=version_file)
    assert version_file.read_text().strip() == "4.0.1"


def test_mismatched_keys_and_trailing_pem_never_publish(checkout: Path, key_material: KeyMaterial) -> None:
    keys = key_material.release_private.parent
    public = key_material.release_public.read_bytes()
    key_material.release_public.write_bytes(key_material.config_public.read_bytes())
    with pytest.raises(ToolError, match="Ed25519"):
        release.publish("4.0.0", project_root=checkout, keys_dir=keys)
    key_material.release_public.write_bytes(public)
    key_material.config_public.write_bytes(key_material.config_public.read_bytes() + b"unintended data")
    with pytest.raises(ToolError, match="Ed25519"):
        release.publish("4.0.0", project_root=checkout, keys_dir=keys)
    key_material.config_public.write_bytes(public)
    with pytest.raises(ToolError, match="Ed25519"):
        release.publish("4.0.0", project_root=checkout, keys_dir=keys)
    assert not (checkout / "releases").exists()


def test_verified_activation_does_not_require_signing_privileges(checkout: Path, key_material: KeyMaterial) -> None:
    keys = key_material.release_private.parent
    for version in ("4.0.0", "4.0.1"):
        release.publish(version, project_root=checkout, keys_dir=keys)
    key_material.release_private.unlink()
    options = ["--project-root", str(checkout), "--keys-dir", str(keys)]
    release.main(["verify", "--require-runtime", *options])
    pinned = key_material.config_public.read_bytes()
    key_material.config_public.write_bytes(key_material.release_public.read_bytes())
    with pytest.raises(ToolError, match="integrity"):
        release.main(["activate", "--require-runtime", "--version", "4.0.0", *options])
    assert json.loads((checkout / "releases/latest.json").read_bytes())["version"] == "4.0.1"
    key_material.config_public.write_bytes(pinned)
    release.main(["activate", "--require-runtime", "--version", "4.0.0", *options])
    active = checkout / "releases/latest.json"
    assert json.loads(active.read_bytes())["version"] == "4.0.0"
    (checkout / "releases/codex-tg-4.0.1.tar.gz").write_bytes(b"corrupt")
    with pytest.raises(ToolError, match="integrity"):
        release.main(["activate", "--version", "4.0.1", *options])
    assert json.loads(active.read_bytes())["version"] == "4.0.0"
    (checkout / "releases/latest.json.sig").write_bytes(b"x" * 64)
    with pytest.raises(ToolError, match="integrity"):
        release.main(["verify", *options])


def test_key_creation_rolls_back_only_its_own_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keys = tmp_path / "keys"

    def fail_last(path: Path, data: bytes, mode: int) -> None:
        if path.name == "config-template-public.pem":
            raise OSError("synthetic disk failure")
        release_fs.write_exclusive(path, data, mode)

    monkeypatch.setattr(bootstrap_keys, "write_exclusive", fail_last)
    with pytest.raises(OSError, match="synthetic"):
        bootstrap_keys.main(["--keys-dir", str(keys)])
    assert not list(keys.iterdir())


def test_pruning_refuses_invalid_active_pointer_lock_and_unrelated_files(tmp_path: Path) -> None:
    output = tmp_path / "public"
    output.mkdir()
    for name in ("codex-tg-1.0.0.json", "codex-tg-2.0.0.json", "codex-tg-3.0.0.json", "codex-tg-manual.txt"):
        (output / name).write_text("{}")
    pointer = output / "latest.json"
    pointer.write_bytes(b"corrupt")
    args = ["--release-dir", str(output), "--keep", "1", "--apply"]
    with pytest.raises(ToolError, match="invalid|Invalid"):
        prune_releases.main(args)
    pointer.write_text('{"version":"1.0.0"}')
    with release.release_lock(output), pytest.raises(ToolError, match="progress"):
        prune_releases.main(args)
    prune_releases.main(args)
    assert (output / "codex-tg-manual.txt").is_file() and (output / "codex-tg-1.0.0.json").is_file()
    assert not (output / "codex-tg-2.0.0.json").exists()


def test_a_different_signer_or_corrupt_live_channel_cannot_replace_latest(
    checkout: Path, key_material: KeyMaterial
) -> None:
    keys = key_material.release_private.parent
    release.publish("4.0.0", project_root=checkout, keys_dir=keys)
    output = checkout / "releases"
    old = {p.name: p.read_bytes() for p in output.iterdir()}
    unrelated = checkout / "other-keys"
    bootstrap_keys.main(["--keys-dir", str(unrelated)])
    with pytest.raises(ToolError, match="integrity"):
        release.publish("4.0.1", project_root=checkout, keys_dir=unrelated)
    assert old == {p.name: p.read_bytes() for p in output.iterdir()}
    (output / "latest.json.sig").write_bytes(b"x" * 64)
    with pytest.raises(ToolError, match="integrity"):
        release.publish("4.0.1", project_root=checkout, keys_dir=keys)
    assert not (output / "codex-tg-4.0.1.tar.gz").exists()
    release.main(["activate", "--version", "4.0.0", "--keys-dir", str(keys), "--release-dir", str(output)])
    assert old == {p.name: p.read_bytes() for p in output.iterdir()}


def test_runtime_verification_covers_every_module_and_rejects_extras(checkout: Path, key_material: KeyMaterial) -> None:
    files = gateway_archive.gateway_files(checkout, "4.0.0")
    template = gateway_archive.public_key(key_material.config_public)
    files.update({"VERSION": b"4.0.0\n", "config-template-public.pem": gateway_archive.pem(template)})
    for change in ("missing", "unexpected", "broken"):
        candidate = files.copy()
        if change == "missing":
            del candidate["codex_tg/boundaries.py"]
        elif change == "unexpected":
            candidate["codex_tg/unreviewed.py"] = b"pass\n"
        else:
            candidate["codex_tg/boundaries.py"] = b"invalid syntax!"
        raw = gateway_archive.pack(candidate, release.MAX_ARCHIVE_BYTES)
        with pytest.raises(ToolError):
            gateway_archive.verify_runtime(raw, "4.0.0", template)
