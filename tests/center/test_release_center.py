"""Exercise the center host plan without accessing system paths, systemd, Nginx or PyPI."""

from __future__ import annotations

import json
import os
import re
import string
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Literal, NoReturn

import bootstrap_center
import bootstrap_keys
import center_host as host
import center_restore
import center_source
import component_sync_cli
import gateway_archive
import prune_releases
import pytest
import release
import release_i18n as i18n
from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.routes.releases import _PUBLIC_ASSET
from codex_deploy.services.component_sync import ComponentSyncEngine, IsolatedSandboxVerifier

from .conftest import ROOT, KeyMaterial, StaticSandboxVerifier, StaticUpstreamFetcher, make_component_candidate
from .test_release_upgrade import _source

URL = "https://center.example.invalid/codex-deploy"


def test_tool_catalogs_and_language_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    en = i18n.catalog("en")
    zh = i18n.catalog("zh-CN")
    assert en.keys() == zh.keys() and en

    def fields(value: str) -> set[str]:
        return {field for _, field, _, _ in string.Formatter().parse(value) if field is not None}

    for key, msg in en.items():
        assert msg.strip() and zh[key].strip() and fields(msg) == fields(zh[key])
    monkeypatch.setenv("CODEX_TG_LANGUAGE", "zh_CN.UTF-8")
    assert i18n.arguments([])[0] == "zh-CN"
    assert i18n.arguments(["--locale", "en"])[0] == "en"
    assert i18n.arguments(["--locale=unknown"])[0] == "en"
    monkeypatch.delitem(zh, "sync.valid")
    assert i18n.text("sync.valid", "zh-CN") == en["sync.valid"]
    assert i18n.text("unknown.key", "zh-CN") == "unknown.key"


@pytest.mark.parametrize(
    "tool", [bootstrap_center, bootstrap_keys, release, component_sync_cli, prune_releases, host, center_restore]
)
@pytest.mark.parametrize(("locale", "heading"), [("zh-CN", "显示帮助并退出"), ("en", "Show this help and exit")])
def test_cli_help_and_subcommands_are_localized(
    tool: ModuleType, locale: str, heading: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = (
        [[]]
        if tool is not component_sync_cli
        else [[], ["sync"], ["scheduled"], ["check"], ["verify"], ["rollback"], ["bootstrap"]]
    )
    for commands in cases:
        with pytest.raises(SystemExit) as exc:
            tool.main([*commands, "--help", "--locale", locale])
        output = capsys.readouterr()
        assert exc.value.code == 0 and not output.err
        assert heading in output.out and "--locale" in output.out
        assert not re.search(
            r"\b(?:host|key|env|prune|sync|cli|release)\.[a-z_]+\b(?!\.)", output.out.replace("release.py", "")
        )


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://center.example.invalid/codex-deploy",
        "https://center.example.invalid/other",
        "https://operator@host/codex-deploy",
        URL + "?q=1",
        URL + "#fragment",
        URL + "\nMore=bad",
        "https://127.0.0.1:65537/codex-deploy",
        "https://host:0/codex-deploy",
        "https://[bad]/codex-deploy",
    ],
)
def test_no_private_origin_fallback_or_environment_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    target = tmp_path / "deploy.env"
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "synthetic-center-password")
    with pytest.raises(SystemExit, match="HTTPS"):
        bootstrap_center.main(["--output", str(target), "--locale", "en", *(["--public-base-url", url] if url else [])])
    assert not target.exists()


def test_environment_paths_are_single_values_and_output_is_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "deploy.env"
    assert center_source.center_url("https://EXAMPLE.ORG:443/codex-deploy/") == "https://example.org/codex-deploy"
    assert center_source.center_url("https://[::1]:9443/codex-deploy") == "https://[::1]:9443/codex-deploy"
    for bad in ("relative", "/data/../keys", '/abc"\nOTHER="bad', "/", "/data$HOME"):
        with pytest.raises(i18n.ToolError, match="absolute"):
            bootstrap_center.build_env_lines(
                password_hash="unused",
                public_base_url=URL,
                data_dir=bad,
                releases_dir="/releases",
                keys_dir="/keys",
                installer_path="/installer",
            )
    monkeypatch.setenv("PUBLIC_BASE_URL", URL)
    target.write_bytes(b"preserve")
    with pytest.raises(SystemExit, match="already exists"):
        bootstrap_center.main(["--locale", "en", "--output", str(target)])
    assert target.read_bytes() == b"preserve"


def test_verify_is_read_only_and_json_stable_in_both_languages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "--database",
        str(tmp_path / "no-db"),
        "--release-dir",
        str(tmp_path / "no-release"),
        "--public-key",
        str(tmp_path / "no-key"),
        "--private-key",
        str(tmp_path / "no-private"),
    ]
    observed = []
    for locale in ("en", "zh-CN"):
        assert component_sync_cli.main([*args, "verify", "--json", "--locale", locale]) == 1
        output = capsys.readouterr()
        assert not output.err
        observed.append(json.loads(output.out))
    assert observed[0] == observed[1] and observed[0]["signature_valid"] is False
    assert not (tmp_path / "no-db").exists() and not (tmp_path / "no-release").exists()
    component_sync_cli._emit([], as_json=False, locale="zh-CN")
    assert "暂无" in capsys.readouterr().out
    component_sync_cli._emit(
        {"job_id": "job", "status": "BLOCKED", "action": "check", "summary": "internal detail"},
        as_json=False,
        locale="en",
    )
    notice = capsys.readouterr().out
    assert "BLOCKED" in notice and "--json" in notice and "internal detail" not in notice


def test_staged_center_imports_from_an_isolated_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    version, material = center_source.source_files(ROOT)
    assert not any(
        "__pycache__" in name or "/demo/" in name or name.endswith((".env", ".pem", ".db")) for name in material
    )
    assert {name[8:] for name in material if name.startswith("gateway/")} == gateway_archive.FILES
    terms = (ROOT / "LICENSE").read_bytes().replace(b"\r\n", b"\n")
    assert material["LICENSE"] == material["gateway/LICENSE"] == terms
    assert b"Cole Bemis" in material["THIRD_PARTY_NOTICES.md"]
    assert b"requirements.lock" in material["gateway/THIRD_PARTY_NOTICES.md"]
    assert {
        "codex_tg/boundaries.py",
        "codex_tg/updater/legacy_preferences.py",
        "codex_tg/updater/local_credentials.py",
        "codex_tg/updater/update_request.py",
        "systemd/codex-tg-update-request.socket",
        "systemd/codex-tg-update-request@.service",
        "codex_tg/locales/runtime/en.json",
        "codex_tg/locales/runtime/zh-CN.json",
    } <= gateway_archive.FILES
    assert b"tomli==" in material["requirements-center.lock"]
    assert material["deployment-center/requirements.txt"] == material["requirements-center.lock"]
    for directory in ("deployment-center/codex_deploy", "deployment-center/systemd", "release-tools"):
        required = {
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / directory).rglob("*")
            if p.is_file()
            and not {"demo", "__pycache__"}.intersection(p.relative_to(ROOT).parts)
            and p.suffix in {".py", ".json", ".css", ".js", ".html", ".svg", ".service", ".path", ".timer", ".socket"}
        }
        assert required <= material.keys()
    wheels = tmp_path / "offline-wheels"
    wheels.mkdir()
    executed: list[list[str]] = []
    monkeypatch.setattr(center_source, "execute", lambda cmd, **kw: executed.append(cmd))
    stage = center_source.stage_source(tmp_path, version, material, wheels)
    assert (stage / "source.sha256").read_text() == center_source.source_digest(material)
    assert any("--no-index" in call and str(wheels) in call and "--only-binary=:all:" in call for call in executed)
    assert all("--no-cache-dir" in call for call in executed if "install" in call)
    assert any(str(stage / "requirements-center.lock") in call for call in executed)
    assert executed[-1][-2] == "-c"
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "WINDIR") if k in os.environ}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        CODEX_HOME=str(tmp_path / "empty"),
        TMP=str(tmp_path),
        TEMP=str(tmp_path),
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", executed[-1][-1]], cwd=stage, env=env, check=True, timeout=30)
    for tool in (stage / "release-tools").glob("*.py"):
        if tool.stem not in {
            "center_host",
            "center_restore",
            "release",
            "component_sync_cli",
            "bootstrap_center",
            "bootstrap_keys",
            "prune_releases",
        }:
            continue
        help_text = subprocess.check_output(
            [sys.executable, "-I", "-B", str(tool), "--locale", "zh-CN", "--help"], cwd=tmp_path, env=env, timeout=30
        ).decode("utf-8")
        assert "显示帮助并退出" in help_text


def test_signed_gateway_channel_must_match_the_center_across_rollback(tmp_path: Path, key_material: KeyMaterial) -> None:
    """Two center CLIs, one signer and one retained history. No historical checkout is needed."""
    previous, target = tmp_path / "previous", tmp_path / "target"
    live, staged = tmp_path / "releases", tmp_path / "offline"
    keys = key_material.release_public.parent
    _, material = center_source.source_files(ROOT)
    # Reproduce the earlier file set without patching the verifier or the signing code.
    notices = {"LICENSE", "THIRD_PARTY_NOTICES.md"}
    for center, version in ((previous, "4.0.0"), (target, "4.0.1")):
        for name, payload in material.items():
            if not name.startswith(("release-tools/", "gateway/")):
                continue
            if center == previous:
                if name.removeprefix("gateway/") in notices:
                    continue
                if name == "release-tools/gateway-files.txt":
                    payload = ("\n".join(sorted(gateway_archive.FILES - notices)) + "\n").encode("ascii")
            path = center / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        (center / "VERSION").write_bytes((version + "\n").encode("ascii"))

    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "WINDIR") if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path))

    def cli(center: Path, *args: str, directory: Path = live, error: str = "") -> None:
        result = subprocess.run(
            [
                sys.executable, "-IB", str(center / "release-tools/release.py"), *args, "--locale", "en",
                "--keys-dir", str(keys), "--release-dir", str(directory),
            ],
            cwd=tmp_path, env=env, capture_output=True, encoding="utf-8", timeout=30,
        )
        assert result.returncode == (1 if error else 0), result.stderr or result.stdout
        if error:
            assert error in result.stderr

    def channel() -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in live.iterdir()}

    cli(previous, "release", "--version", "4.0.0", "--skip-tests")
    cli(previous, "verify", "--require-runtime")
    original = channel()
    conflict = i18n.text("file.exists", "en", path=live / "codex-tg-4.0.0.tar.gz")
    cli(target, "release", "--version", "4.0.0", "--skip-tests", error=conflict)
    assert channel() == original

    # Publishing changes latest in the specified directory. Stage away from live downloads.
    cli(target, "release", "--version", "4.0.1", "--skip-tests", directory=staged)
    key_material.release_private.unlink()
    key_material.config_private.unlink()
    cli(target, "verify", "--require-runtime", directory=staged)
    assert channel() == original
    for suffix in ("tar.gz", "json", "json.sig"):
        name = f"codex-tg-4.0.1.{suffix}"
        with (live / name).open("xb") as handle:
            handle.write((staged / name).read_bytes())
    retained = channel()

    for current, destination, active, wanted in (
        (previous, target, "4.0.0", "4.0.1"),
        (target, previous, "4.0.1", "4.0.0"),
    ):
        before = channel()
        # Both signatures are valid. Strict preflight must distinguish the two layouts.
        cli(destination, "verify")
        mismatch = i18n.text("release.invalid", "en", path=f"codex-tg-{active}.tar.gz")
        cli(destination, "verify", "--require-runtime", error=mismatch)
        wrong = i18n.text("release.invalid", "en", path=f"codex-tg-{wanted}.tar.gz")
        cli(current, "activate", "--require-runtime", "--version", wanted, error=wrong)
        cli(destination, "verify", "--require-runtime", "--version", wanted)
        assert channel() == before
        cli(destination, "activate", "--require-runtime", "--version", wanted)
        cli(destination, "verify", "--require-runtime")
        assert channel() == {
            **retained,
            "latest.json": retained[f"codex-tg-{wanted}.json"],
            "latest.json.sig": retained[f"codex-tg-{wanted}.json.sig"],
        }
    assert original.items() <= channel().items()


def test_synthetic_center_signing_and_health_chain(
    tmp_path: Path, key_material: KeyMaterial, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = key_material.release_public.parent
    releases = tmp_path / "public"
    env_file = tmp_path / "bootstrap.env"
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "temporary-fake-pass")
    bootstrap_center.main(["--public-base-url", URL, "--output", str(env_file)])
    for line in env_file.read_text("utf-8").splitlines():
        name, value = line.split("=", 1)
        monkeypatch.setenv(name, value.strip('"'))
    # Map every Linux service path to the test tree before creating the app.
    for name, path in {
        "DATABASE": tmp_path / "data/deploy.db",
        "RELEASES": releases,
        "INSTALLER": ROOT / "installer/install.sh",
        "PUBLIC_KEY": key_material.release_public,
        "CONFIG_PRIVATE_KEY": key_material.config_private,
        "CONFIG_PUBLIC_KEY": key_material.config_public,
        "TRIGGER_FILE": tmp_path / "data/trigger",
        "MIGRATE_SCRIPT": ROOT / "installer/migrate-v3.sh",
    }.items():
        monkeypatch.setenv("CODEX_DEPLOY_" + name, str(path))
    settings = Settings.from_env()
    assert settings.secure_cookie and settings.public_base_url == URL
    assert not hasattr(settings, "release_private_key_path")
    app = create_app(settings)
    with TestClient(app, base_url="https://center.example.invalid") as client:
        status = client.get("/codex-deploy/health").json()
        assert status["status"] == "ok" and status["database"] and not status["components_signature_valid"]
        manifest = release.publish("4.0.0", project_root=ROOT, release_dir=releases, keys_dir=keys)
        engine = ComponentSyncEngine(
            app.state.db,
            releases,
            key_material.release_private,
            key_material.release_public,
            upstream_fetcher=StaticUpstreamFetcher(make_component_candidate()),
            sandbox_verifier=StaticSandboxVerifier(),
        )
        assert engine.run_check_job(requested_by="bootstrap").status == "SUCCEEDED"
        status = client.get("/codex-deploy/health").json()
        assert status["release"] == manifest["version"] and status["components_signature_valid"]
        assert client.get("/codex-deploy/releases/latest.json").json() == manifest
        assert client.get("/codex-deploy/releases/release-private.pem").status_code == 404
        payload = client.get("/codex-deploy/config-templates/latest.json").content
        sig = client.get("/codex-deploy/config-templates/latest.json.sig").content
        gateway_archive.public_key(key_material.config_public).verify(sig, payload)
        assert (
            client.post(
                "/codex-deploy/api/login",
                headers={"Origin": "https://center.example.invalid"},
                json={"password": "temporary-fake-pass"},
            ).status_code
            == 200
        )
        assert "Secure" in client.get("/codex-deploy/?lang=zh-CN").headers["set-cookie"]


def test_service_accounts_and_static_download_boundaries() -> None:
    systemd = ROOT / "deployment-center/systemd"
    web = (systemd / center_source.WEB).read_text("utf8")
    assert "--host 127.0.0.1 --port 8787" in web and "--no-access-log" in web
    assert "User=codex-deploy\n" in web and "EnvironmentFile=/etc/codex-deploy.env" in web
    assert "InaccessiblePaths=/opt/codex-deploy/keys/release-private.pem" in web
    assert "ReadWritePaths=/opt/codex-deploy/data\n" in web
    for worker, action in (
        (center_source.WORKER, "sync --no-empty-check"),
        (center_source.SCHEDULED, "scheduled"),
        (center_source.BOOTSTRAP, "bootstrap"),
    ):
        unit = (systemd / worker).read_text("utf8")
        assert "User=codex-deploy-sync\n" in unit and "EnvironmentFile=" not in unit
        assert "InaccessiblePaths=/opt/codex-deploy/keys/config-template-private.pem /etc/codex-deploy.env" in unit
        assert "SupplementaryGroups=codex-deploy-data" in unit and "ProtectSystem=strict" in unit
        assert "User=root" not in unit and f"component_sync_cli.py {action}\n" in unit
        assert f"Requires={center_source.PROBES[0]}\n" in unit and "CODEX_DEPLOY_ISOLATED_PROBE=1" in unit
        assert "ReadWritePaths=/opt/codex-deploy/data /opt/codex-deploy/releases\n" in unit
        assert "NoNewPrivileges=true" in unit and "UMask=0007" in unit
    nginx = (ROOT / "deployment-center/nginx-location.conf").read_text("utf8")
    assert "disable_symlinks on" in nginx and "$proxy_add_x_forwarded_for" not in nginx
    assert "zone=codex_deploy_login:" in (ROOT / "release-tools/nginx-http.conf").read_text("utf8")
    assert "zone=codex_deploy_login " in nginx
    assert nginx.count("access_log off;") >= 2 and nginx.count("error_log /dev/null;") >= 2
    pattern = re.search(r'if \(\$uri !~ "([^"]+)"', nginx)
    assert pattern
    for asset in (
        "latest.json",
        "components.json.sig",
        "codex-tg-4.0.0.tar.gz",
        "codex-tg-4.0.0.json.sig",
        "history/components-v1.json",
        "release-private.pem",
        "keys/auth.json",
        ".stage/secret",
        "history/.env",
        "latest.json.tmp",
        "components.json.bak",
        "codex-tg-4.0.0.tar.gz/other",
    ):
        assert bool(re.fullmatch(pattern[1], "/codex-deploy/releases/" + asset)) == bool(_PUBLIC_ASSET.fullmatch(asset))


def test_failed_upgrade_restores_offline_database_and_trigger_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = host.Layout(tmp_path, tmp_path / "service.env", tmp_path / "units")
    (tmp_path / "backups").mkdir()
    data = tmp_path / "data"
    data.mkdir()

    db = Database(tmp_path / "offline/deploy.db")
    with closing(db.connect()) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.create_component_sync_job("check", requested_by="offline", job_id="retained")
        main = db.path.read_bytes()
        wal = (db.path.parent / "deploy.db-wal").read_bytes()
    (data / "deploy.db").write_bytes(main)
    (data / "deploy.db-wal").write_bytes(wal)
    old = tmp_path / "versions/4.0.0-first"
    files = _source(old, b"4.0.0", b"old")
    (old / "source.sha256").write_text(center_source.source_digest(files), encoding="ascii")
    monkeypatch.setattr(host, "_admin", lambda *a, **kw: None)
    new = tmp_path / "versions/4.0.1-second"
    calls: list[object] = []

    def switch(target_layout: host.Layout, target: Path) -> None:
        assert target_layout == layout
        calls.append(target)
        if target == new:
            (data / "deploy.db").write_bytes(b"migrated")
            (data / "deploy.db-wal").unlink()
            (data / "deploy.db-shm").write_bytes(b"new shared memory")
            raise i18n.ToolError("host.health")

    monkeypatch.setattr(host, "_switch", switch)
    monkeypatch.setattr(host, "_owner", lambda *a: None)
    monkeypatch.setattr(host, "_active", lambda unit: unit == center_source.TRIGGERS[0])
    monkeypatch.setattr(host, "execute", calls.append)
    with pytest.raises(i18n.ToolError, match="restored"):
        host.activate(layout, old, new, "en")
    assert (data / "deploy.db").read_bytes() == main
    assert (data / "deploy.db-wal").read_bytes() == wal and not (data / "deploy.db-shm").exists()
    assert Database(data / "deploy.db").get_component_sync_job("retained")
    assert calls == [
        ["systemctl", "stop", center_source.TRIGGERS[0]],
        ["systemctl", "stop", center_source.WEB],
        new,
        ["systemctl", "stop", center_source.WEB],
        old,
        ["systemctl", "start", center_source.TRIGGERS[0]],
    ]
    assert next((tmp_path / "backups").iterdir()).joinpath("version").read_text() == old.name
    with pytest.raises(i18n.ToolError, match="conflict|Conflict"):
        host.snapshot_target(layout, "../outside")


def test_transfer_of_key_read_permissions_and_sqlite_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = host.Layout(tmp_path, tmp_path / "env", tmp_path / "units")
    keys = tmp_path / "keys"
    bootstrap_keys.main(["--keys-dir", str(keys)])
    permissions: dict[Path, tuple[int, int, int]] = {}
    monkeypatch.setattr(host, "_owner", lambda path, uid, gid, mode: permissions.update({path: (uid, gid, mode)}))
    host._permissions(layout, (101, 102, 103, 104), initialize=True)
    assert permissions[keys / "config-template-private.pem"] == (0, 101, 0o640)
    assert permissions[keys / "release-private.pem"] == (0, 103, 0o640)
    assert permissions[tmp_path / "releases"] == (102, 103, 0o755)
    assert permissions[tmp_path / "data"] == (0, 104, 0o2770)
    assert permissions[tmp_path / "data/deploy.db"] == (0, 104, 0o660)
    assert permissions[layout.env] == (0, 0, 0o600)


def test_busy_worker_and_wrong_install_target_fail_before_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = host.Layout(tmp_path, tmp_path / "env", tmp_path / "units")
    monkeypatch.setattr(host, "_active", lambda unit: unit == center_source.WORKER)
    monkeypatch.setattr(host, "execute", lambda cmd: pytest.fail(f"Unexpected command {cmd}"))
    with pytest.raises(i18n.ToolError, match="worker"):
        host.activate(layout, tmp_path / "versions/old", tmp_path / "versions/new", "en")
    (tmp_path / "current").mkdir()
    with pytest.raises(i18n.ToolError, match="[Cc]onflict"):
        layout.current()
    with pytest.raises(i18n.ToolError, match="[Cc]onflict"):
        host._switch(layout, tmp_path / "outside-versions")


def test_preflight_does_not_stage_or_change_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path / "managed"
    layout = host.Layout(base, tmp_path / "env", tmp_path / "units")
    monkeypatch.setattr(host, "_check_platform", lambda: None)
    monkeypatch.setattr(host, "_admin", lambda *a, **kw: None)
    monkeypatch.setattr(host, "_identity", lambda **kw: (-1, -1, -1, -1))
    monkeypatch.setattr(host, "_active", lambda unit: False)
    monkeypatch.setattr(host, "_port_free", lambda: None)
    monkeypatch.setattr(host, "execute", lambda cmd: pytest.fail(f"Unexpected command {cmd}"))
    args = SimpleNamespace(action="preflight", from_backup=None, wheelhouse=None, public_base_url=URL, locale="en")
    host.maintain(layout, args, None)
    assert not base.exists() and not layout.env.exists() and not layout.units.exists()
    layout.units.mkdir()
    (layout.units / center_source.WEB).write_bytes(b"unmanaged unit")
    with pytest.raises(i18n.ToolError, match="[Cc]onflict"):
        host.maintain(layout, args, None)
    assert not base.exists()
    (layout.units / center_source.WEB).unlink()
    base.mkdir()
    with pytest.raises(i18n.ToolError, match="[Cc]onflict"):
        host.maintain(layout, args, None)
    assert not list(base.iterdir())


def test_offline_import_preserves_keys_and_database_and_refuses_tampering(
    tmp_path: Path,
    key_material: KeyMaterial,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    backup = tmp_path / "offline"
    backup.mkdir(mode=0o700)
    keys = backup / "keys"
    shutil.copytree(key_material.release_public.parent, keys)
    monkeypatch.setenv("CODEX_DEPLOY_BOOTSTRAP_PASSWORD", "temporary-migration-password")
    env = backup / "codex-deploy.env"
    bootstrap_center.main(["--output", str(env), "--public-base-url", URL])
    with env.open("a", encoding="utf8") as stream:
        stream.write('EXTRA_SETTING="must never be executed or imported"\n')
    releases = backup / "releases"
    release.publish("4.0.0", project_root=ROOT, release_dir=releases, keys_dir=keys)
    (releases / "unrelated.log").write_bytes(b"not an artifact")
    db = Database(tmp_path / "old" / "deploy.db")
    engine = ComponentSyncEngine(
        db,
        releases,
        keys / "release-private.pem",
        keys / "release-public.pem",
        upstream_fetcher=StaticUpstreamFetcher(make_component_candidate()),
        sandbox_verifier=StaticSandboxVerifier(),
    )
    outcome = engine.run_check_job(requested_by="bootstrap")
    assert outcome.status == "SUCCEEDED"
    with closing(db.connect()) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.create_component_sync_job("check", requested_by="test", job_id="migration-wal")
        center_restore.export_snapshot(db.path.parent, backup)
    assert not (backup / "deploy.db-wal").exists()
    target = tmp_path / "new"
    target.mkdir()
    new_env = tmp_path / "new.env"
    with pytest.raises(i18n.ToolError, match="HTTPS"):
        center_restore.restore_snapshot(backup, target, new_env, "https://different.example.invalid/codex-deploy")
    signature = releases / "components.json.sig"
    original = signature.read_bytes()
    signature.write_bytes(b"x" * 64)
    with pytest.raises(i18n.ToolError, match="integrity"):
        center_restore.restore_snapshot(backup, target, new_env, URL)
    assert not list(target.iterdir()) and not new_env.exists()
    # Matching SHA-256 records never substitute for the release signature check.
    invalid = tmp_path / "bad-signature"
    invalid.mkdir(mode=0o700)
    shutil.copytree(keys, invalid / "keys")
    shutil.copytree(releases, invalid / "releases")
    shutil.copyfile(env, invalid / env.name)
    # Mismatched metadata must fail before an export can be sealed. The separate
    # matching-row test also exercises the independent signature check on import.
    with pytest.raises(i18n.ToolError) as error:
        center_restore.export_snapshot(db.path.parent, invalid)
    assert error.value.key == "host.snapshot_invalid"
    assert not (invalid / "snapshot.json").exists() and not (invalid / "deploy.db").exists()
    with pytest.raises(i18n.ToolError):
        center_restore.restore_snapshot(invalid, target, new_env, URL)
    assert not list(target.iterdir()) and not new_env.exists()
    signature.write_bytes(original)

    copy_releases = center_restore._copy_releases

    def lose_staged_key(source: Path, dest: Path, public: object):
        copied = copy_releases(source, dest, public)
        (dest.parent / "keys/release-private.pem").unlink()
        return copied

    with monkeypatch.context() as patch:
        patch.setattr(center_restore, "_copy_releases", lose_staged_key)
        with pytest.raises(i18n.ToolError) as error:
            center_restore.restore_snapshot(backup, target, new_env, URL)
        assert error.value.key == "host.snapshot_invalid"
    assert not list(target.iterdir()) and not new_env.exists()

    rename = Path.rename

    def interrupt_after_move(source: Path, dest: Path) -> Path:
        result = rename(source, dest)
        if dest == target / "keys":
            raise KeyboardInterrupt
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_after_move)
        with pytest.raises(KeyboardInterrupt):
            center_restore.restore_snapshot(backup, target, new_env, URL)
    assert not list(target.iterdir()) and not new_env.exists()
    center_restore.restore_snapshot(backup, target, new_env, URL)
    assert (target / "data/deploy.db").read_bytes() == (backup / "deploy.db").read_bytes()
    assert Database(target / "data/deploy.db").get_component_sync_job("migration-wal")
    for key in keys.iterdir():
        assert key.read_bytes() == (target / "keys" / key.name).read_bytes()
    assert not (target / "releases/unrelated.log").exists()
    assert (target / "releases/history" / f"components-{outcome.release_id}.json").exists()
    assert new_env.read_text("utf8").splitlines()[:4] == env.read_text("utf8").splitlines()[:4]
    assert "EXTRA_SETTING" not in new_env.read_text("utf8")
    assert "/current/installer/install.sh" in new_env.read_text("utf8")
    with pytest.raises(i18n.ToolError, match="[Cc]onflict"):
        center_restore.restore_snapshot(backup, target, new_env, URL)


def test_probe_transport_binds_all_checks_to_one_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    import component_probe as probe

    verifier = StaticSandboxVerifier()
    candidate = make_component_candidate()
    request = probe._request(candidate)
    assert not any(part in request for part in (b"PRIVATE", b"deploy.db", b"MASTER_KEY", b"password"))
    result = io.BytesIO()
    probe.serve_once(io.BytesIO(request), result, verifier)
    assert verifier.calls == [candidate]
    assert probe._report(request, result.getvalue()).passed
    other = probe._request(make_component_candidate("0.174.0", "2.1.340"))
    with pytest.raises(ValueError, match="PROBE_INVALID_REPORT"):
        probe._report(other, result.getvalue())
    malformed = json.loads(result.getvalue())
    malformed["report"]["checks"].pop()
    with pytest.raises(ValueError, match="PROBE_INVALID_REPORT"):
        probe._report(request, json.dumps(malformed).encode())
    with pytest.raises(ValueError, match="PROBE_INVALID_MESSAGE"):
        probe._read(io.BytesIO(b"x" * probe.MAX_MESSAGE + b"\n"))

    class LocalConnection:
        def __enter__(self) -> LocalConnection:
            return self

        def __exit__(self, *args: object) -> Literal[False]:
            return False

        def settimeout(self, value: int) -> None:
            assert 0 < value <= 1200

        def connect(self, name: str) -> None:
            assert name == probe.SOCKET

        def sendall(self, payload: bytes) -> None:
            assert payload == request

        def shutdown(self, direction: int) -> None:
            assert direction == 1

        def makefile(self, mode: str) -> io.BytesIO:
            assert mode == "rb"
            return io.BytesIO(result.getvalue())

    monkeypatch.setattr(
        probe, "socket", SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, SHUT_WR=1, socket=lambda *a: LocalConnection())
    )
    assert probe.ProbeClient().verify(candidate).passed


def test_isolation_failure_never_runs_a_local_probe_or_signs(
    tmp_path: Path, key_material: KeyMaterial, monkeypatch: pytest.MonkeyPatch
) -> None:
    import component_probe as probe

    def offline(*args: object) -> NoReturn:
        raise OSError("synthetic offline probe")

    monkeypatch.setenv("CODEX_DEPLOY_ISOLATED_PROBE", "1")
    monkeypatch.setattr(probe, "socket", SimpleNamespace(AF_UNIX=1, SOCK_STREAM=1, socket=offline))
    monkeypatch.setattr(IsolatedSandboxVerifier, "verify", lambda *_: pytest.fail("local execution is forbidden"))
    fetcher = StaticUpstreamFetcher(make_component_candidate())
    monkeypatch.setattr(component_sync_cli, "HttpUpstreamFetcher", lambda **kw: fetcher)
    output = tmp_path / "releases"
    args = component_sync_cli.build_parser().parse_args(
        [
            "--database",
            str(tmp_path / "data/deploy.db"),
            "--release-dir",
            str(output),
            "--public-key",
            str(key_material.release_public),
            "--private-key",
            str(key_material.release_private),
            "bootstrap",
        ]
    )
    engine = component_sync_cli._build_engine(args)
    outcome = engine.run_check_job(requested_by="bootstrap")
    assert outcome.status == "BLOCKED" and "ISOLATED_COMPONENT_PROBE_FAILED" in outcome.summary
    assert not (output / "components.json").exists() and not (output / "components.json.sig").exists()
    units = ROOT / "deployment-center/systemd"
    socket_unit = (units / center_source.PROBES[0]).read_text("utf8")
    sandbox = (units / center_source.PROBES[1]).read_text("utf8")
    assert f"ListenStream={probe.SOCKET}\n" in socket_unit and "SocketMode=0600" in socket_unit
    assert "DynamicUser=yes" in sandbox and "EnvironmentFile=" not in sandbox and "StandardInput=socket" in sandbox
    assert "InaccessiblePaths=/opt/codex-deploy/keys /opt/codex-deploy/data /opt/codex-deploy/releases" in sandbox
    for worker in (center_source.WORKER, center_source.SCHEDULED, center_source.BOOTSTRAP):
        unit = (units / worker).read_text("utf8")
        assert f"Requires={center_source.PROBES[0]}\n" in unit and "CODEX_DEPLOY_ISOLATED_PROBE=1" in unit
