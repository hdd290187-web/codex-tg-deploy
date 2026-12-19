from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType

import bootstrap_keys
import gateway_archive
import pytest
import release

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolate_installed_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_TG_ROOT", str(tmp_path / "isolated-gateway"))


def load_updater() -> ModuleType:
    path = ROOT / "gateway/bin/codex-tg-updater"
    loader = SourceFileLoader("codex_tg_updater", str(path))
    spec = importlib.util.spec_from_loader("codex_tg_updater", loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_updater_rejects_archive_path_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "malicious.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo("../../escape")
        payload = b"bad"
        info.size = len(payload)
        bundle.addfile(info, io.BytesIO(payload))
    updater = load_updater()
    with pytest.raises(RuntimeError, match="unsafe archive path"):
        updater.safe_extract(archive, tmp_path / "extract")
    assert not (tmp_path.parent / "escape").exists()


def test_updater_rejects_symlink_and_fifo_entries(tmp_path: Path) -> None:
    updater = load_updater()

    sym_archive = tmp_path / "symlink.tar.gz"
    with tarfile.open(sym_archive, "w:gz") as bundle:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        bundle.addfile(info)
    with pytest.raises(RuntimeError, match="unsupported special entry"):
        updater.safe_extract(sym_archive, tmp_path / "extract-sym")

    fifo_archive = tmp_path / "fifo.tar.gz"
    with tarfile.open(fifo_archive, "w:gz") as bundle:
        info = tarfile.TarInfo("pipe")
        info.type = tarfile.FIFOTYPE
        bundle.addfile(info, io.BytesIO())
    with pytest.raises(RuntimeError, match="unsupported special entry"):
        updater.safe_extract(fifo_archive, tmp_path / "extract-fifo")


def test_published_release_has_unique_safe_entries(tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    bootstrap_keys.main(["--keys-dir", str(keys)])
    latest = release.publish("4.0.0", project_root=ROOT, keys_dir=keys, release_dir=tmp_path / "public")
    archive = tmp_path / "public" / latest["archive"]
    with tarfile.open(archive, "r:gz") as bundle:
        names = bundle.getnames()
        assert names == sorted(gateway_archive.FILES | {"VERSION", "config-template-public.pem"})
        assert len(names) == len(set(names))
        for member in bundle:
            assert member.isfile() and not member.pax_headers
            assert member.uid == member.gid == member.mtime == 0
            assert member.mode == (0o755 if member.name.startswith("bin/") else 0o644)
            stream = bundle.extractfile(member)
            assert stream is not None
            raw = stream.read()
            assert b"\r\n" not in raw and not gateway_archive.PRIVATE.search(raw)
        for notice in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
            stream = bundle.extractfile(notice)
            expected = (ROOT / "gateway" / notice).read_bytes().replace(b"\r\n", b"\n")
            assert stream is not None and stream.read() == expected
        template = bundle.extractfile("config-template-public.pem")
        assert template is not None and template.read() == (keys / "config-template-public.pem").read_bytes()
        assert not any(Path(name).is_absolute() or ".." in Path(name).parts for name in names)


def test_release_builder_excludes_bytecode(tmp_path: Path) -> None:
    path = ROOT / "release-tools/release.py"
    loader = SourceFileLoader("codex_tg_release_builder", str(path))
    spec = importlib.util.spec_from_loader("codex_tg_release_builder", loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    archive = tmp_path / "candidate.tar.gz"
    module.build_archive("9.9.9", archive, keys_dir=tmp_path / "no-keys")
    with tarfile.open(archive, "r:gz") as bundle:
        names = bundle.getnames()
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)


def test_extracted_candidate_imports_and_renders_all_catalogs(tmp_path: Path) -> None:
    """Import only extracted modules in a fresh process, never the editable source checkout."""
    archive = tmp_path / "gateway.tar.gz"
    release.build_archive("4.0.0", archive, keys_dir=tmp_path / "no-keys")
    tree = tmp_path / "run"
    load_updater().safe_extract(archive, tree)
    code = """
import pathlib, sys
root = pathlib.Path.cwd()
sys.path.insert(0, str(root))
import codex_tg.app, codex_tg.updater.deployment, codex_tg.engine.claude, codex_tg.engine.codex
from codex_tg import __version__, i18n
from codex_tg.updater import messages
assert pathlib.Path(codex_tg.app.__file__).is_relative_to(root)
assert __version__ == (root / "VERSION").read_text().strip() == "4.0.0"
for locale in ("en", "zh-CN"):
    with i18n.locale_scope(locale):
        assert i18n.t("runtime.accepted", number=43) != "runtime.accepted"
        assert "43" in i18n.t("activity.agent", name="43")
        assert messages.text("source.help", locale) != "source.help"
"""
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH", "WINDIR") if key in os.environ}
    env.update(
        HOME=str(tmp_path), USERPROFILE=str(tmp_path), CODEX_HOME=str(tmp_path / "home"), CODEX_TG_ROOT=str(tree)
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", code], env=env, cwd=tree, check=True, timeout=30)
