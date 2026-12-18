"""Exercise the multi-host upgrade policy entirely within synthetic source and host trees."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import center_host as host
import center_source
import pytest
from release_i18n import ToolError

from codex_deploy.db import Database


def _source(path: Path, version: bytes, note: bytes) -> dict[str, bytes]:
    files = {
        "VERSION": version,
        "CHANGELOG.md": note,
        "installer/install.sh": b"__CLAIM_TOKEN__ __PUBLIC_BASE_URL__ __RELEASE_PUBLIC_KEY_B64__",
        "release-tools/gateway-files.txt": b"",
        **{f"deployment-center/systemd/{unit}": b"synthetic-unit" for unit in center_source.UNITS},
    }
    files["release-tools/center-files.txt"] = (
        "\n".join(sorted([*files, "release-tools/center-files.txt"])) + "\n"
    ).encode()
    for name, payload in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return files


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[host.Layout, Path, Path, list[str]]:
    layout = host.Layout(tmp_path / "base", tmp_path / "env", tmp_path / "units")
    installed = layout.root / "versions/4.10.2-stable"
    candidate = tmp_path / "candidate"
    prior = _source(installed, b"4.10.2\n", b"earlier")
    (installed / "source.sha256").write_text(center_source.source_digest(prior), encoding="ascii")
    (layout.root / ".managed").write_bytes(b"codex-deploy-v1\n")
    layout.env.write_bytes(b"synthetic")
    layout.units.mkdir()
    for unit in center_source.UNITS:
        (layout.units / unit).write_bytes(b"synthetic-unit")
    calls: list[str] = []
    monkeypatch.setattr(host, "SOURCE", candidate)
    monkeypatch.setattr(host.Layout, "current", lambda self: installed)
    monkeypatch.setattr(host, "_check_platform", lambda: None)
    monkeypatch.setattr(host, "_admin", lambda *args, **kw: None)
    monkeypatch.setattr(host, "_identity", lambda **kw: (1, 2, 3, 4))
    monkeypatch.setattr(host, "_permissions", lambda *args, **kw: None)
    monkeypatch.setattr(host, "execute", lambda *args, **kw: pytest.fail("No host commands in upgrade policy tests"))
    monkeypatch.setattr(host, "health", lambda *_: calls.append("health"))

    def stage(versions: Path, version: str, data: dict[str, bytes], wheels: Path | None) -> Path:
        calls.append("stage-" + version)
        return versions / (version + "-new")

    def activate(
        target_layout: host.Layout, current: Path, target: Path, locale: str, restore: Path | None = None
    ) -> None:
        assert target_layout == layout and current == installed
        calls.append(("restore-" if restore else "activate-") + target.name)

    monkeypatch.setattr(host, "stage_source", stage)
    monkeypatch.setattr(host, "activate", activate)
    return layout, installed, candidate, calls


def _args(action: str) -> SimpleNamespace:
    return SimpleNamespace(
        action=action,
        from_backup=None,
        wheelhouse=None,
        public_base_url=None,
        locale="en",
        snapshot="20261218T100000Z-1234abcd",
    )


@pytest.mark.parametrize("version", ["4.10.2", "4.10.10", "4.11.0", "5.0.0", "10.0.0"])
def test_forward_and_same_version_refresh(managed: tuple[host.Layout, Path, Path, list[str]], version: str) -> None:
    layout, _, candidate, calls = managed
    _source(candidate, version.encode() + b"\n", b"new")
    host.maintain(layout, _args("preflight"), None)
    assert calls == []
    host.maintain(layout, _args("upgrade"), None)
    assert calls == ["stage-" + version, "activate-" + version + "-new"]


def test_identical_source_checks_health_without_reinstallation(
    managed: tuple[host.Layout, Path, Path, list[str]],
) -> None:
    layout, _, candidate, calls = managed
    _source(candidate, b"4.10.2\n", b"earlier")
    host.maintain(layout, _args("upgrade"), None)
    assert calls == ["health"]


@pytest.mark.parametrize("version", [b"4.10.1", b"4.9.99", b"3.99.99"])
def test_preflight_and_upgrade_refuse_downgrade_before_staging(
    managed: tuple[host.Layout, Path, Path, list[str]], version: bytes
) -> None:
    layout, _, candidate, calls = managed
    _source(candidate, version + b"\n", b"new")
    for action in ("preflight", "upgrade"):
        with pytest.raises(ToolError) as error:
            host.maintain(layout, _args(action), None)
        assert error.value.key == "host.downgrade"
        for locale in ("en", "zh-CN"):
            message = error.value.render(locale)
            assert "rollback" in message and "4.10.2" in message and version.decode() in message
    assert not calls and not (layout.root / "backups").exists()


@pytest.mark.parametrize(
    "version", [b"", b"unknown", b"v4.0.1", b"04.11.0", b"4.11", b"4.11.0rc1", b"4.11.0\n4.8.0", b"\xff"]
)
@pytest.mark.parametrize("side", ["installed", "candidate"])
def test_unknown_versions_fail_closed(
    managed: tuple[host.Layout, Path, Path, list[str]], version: bytes, side: str
) -> None:
    layout, installed, candidate, calls = managed
    _source(candidate, version if side == "candidate" else b"5.0.0", b"new")
    if side == "installed":
        files = _source(installed, version, b"earlier")
        (installed / "source.sha256").write_text(center_source.source_digest(files), encoding="ascii")
    with pytest.raises(ToolError) as error:
        host.maintain(layout, _args("upgrade"), None)
    assert error.value.key == "release.bad_version"
    assert not calls and not (layout.root / "backups").exists()


def test_older_code_restored_only_with_matching_snapshot(managed: tuple[host.Layout, Path, Path, list[str]]) -> None:
    layout, _, _, calls = managed
    args = _args("rollback")
    (layout.root / "backups").mkdir(mode=0o700)
    older = layout.root / "versions/4.9.1-older"
    data = _source(older, b"4.9.1", b"old snapshot")
    (older / "source.sha256").write_text(center_source.source_digest(data), encoding="ascii")
    Database(layout.root / "data/deploy.db")
    args.snapshot = host.snapshot(layout, older).name
    for version in (b"4.8.0", b"4.9.1"):
        data = _source(older, version, b"old snapshot")
        (older / "source.sha256").write_text(center_source.source_digest(data), encoding="ascii")
        if version == b"4.8.0":
            with pytest.raises(ToolError, match="[Cc]onflict"):
                host.maintain(layout, args, None)
            assert calls == []
        else:
            host.maintain(layout, args, None)
            assert calls == ["restore-4.9.1-older"]
