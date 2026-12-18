"""Unit tests for public GET /codex-deploy/migrate-v3.sh route and home migration card."""
from __future__ import annotations

import base64
import dataclasses
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codex_deploy.app import create_app
from codex_deploy.config import Settings

from .conftest import ROOT, TEST_PASSWORD, login_and_get_csrf

_FIXTURE_MIGRATE_TEMPLATE = (
    "#!/usr/bin/env bash\n"
    "set -Eeuo pipefail\n"
    "PUBLIC_BASE_URL='__PUBLIC_BASE_URL__'\n"
    "CONFIG_PUBLIC_KEY_B64='__CONFIG_PUBLIC_KEY_B64__'\n"
    "printf '%s\\n' \"$PUBLIC_BASE_URL\"\n"
)


def _extract_shell_var(script: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}='([^']*)'$", script, flags=re.MULTILINE)
    assert match is not None, f"shell variable {name} not found in rendered script"
    return match.group(1)


def test_migrate_route_public_render_and_zero_secret_leakage(center_settings: Settings) -> None:
    sibling_template = center_settings.installer_template.parent / "migrate-v3.sh"
    sibling_template.write_text(_FIXTURE_MIGRATE_TEMPLATE, encoding="utf-8")
    assert center_settings.migrate_template is None
    assert center_settings.resolved_migrate_template == sibling_template

    with TestClient(create_app(center_settings), base_url="http://127.0.0.1") as client:
        # Unauthenticated public GET must succeed without session cookie or token.
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 200, resp.text
        assert "text/x-shellscript" in resp.headers.get("content-type", "")
        assert "no-store" in resp.headers.get("cache-control", "").lower()

        body = resp.text
        assert "__PUBLIC_BASE_URL__" not in body
        assert "__CONFIG_PUBLIC_KEY_B64__" not in body
        assert _extract_shell_var(body, "PUBLIC_BASE_URL") == center_settings.public_base_url

        encoded_pub = _extract_shell_var(body, "CONFIG_PUBLIC_KEY_B64")
        decoded_pub = base64.b64decode(encoded_pub.encode("ascii")).decode("ascii")
        expected_pub = center_settings.config_public_key_path.read_text(encoding="ascii")
        assert decoded_pub == expected_pub
        assert "BEGIN PUBLIC KEY" in decoded_pub

        # Strictly zero private key or deployment-center secrets in public script.
        private_key_text = center_settings.config_signing_private_key_path.read_text(encoding="ascii")
        master_b64 = base64.urlsafe_b64encode(center_settings.master_key).decode("ascii")
        pepper_b64 = base64.urlsafe_b64encode(center_settings.token_pepper).decode("ascii")
        for forbidden in (
            "PRIVATE KEY",
            private_key_text.strip(),
            center_settings.master_key.decode("ascii"),
            master_b64,
            center_settings.token_pepper.decode("ascii"),
            pepper_b64,
            center_settings.password_hash,
            TEST_PASSWORD,
        ):
            assert forbidden not in body, f"unexpected secret material leaked in migrate-v3.sh: {forbidden[:16]}"


def test_migrate_route_explicit_template_and_from_env(
    center_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_script = tmp_path / "custom-migrate.sh"
    custom_script.write_text(
        "#!/usr/bin/env bash\n"
        "# CUSTOM_MARKER\n"
        "PUBLIC_BASE_URL='__PUBLIC_BASE_URL__'\n"
        "CONFIG_PUBLIC_KEY_B64='__CONFIG_PUBLIC_KEY_B64__'\n",
        encoding="utf-8",
    )
    settings = dataclasses.replace(center_settings, migrate_template=custom_script)
    assert settings.resolved_migrate_template == custom_script

    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 200
        assert "# CUSTOM_MARKER" in resp.text
        assert _extract_shell_var(resp.text, "PUBLIC_BASE_URL") == settings.public_base_url

    b64_32 = base64.urlsafe_b64encode(b"K" * 32).decode("ascii")
    monkeypatch.setenv("CODEX_DEPLOY_PASSWORD_HASH", "$argon2id$dummy")
    monkeypatch.setenv("CODEX_DEPLOY_MASTER_KEY", b64_32)
    monkeypatch.setenv("CODEX_DEPLOY_TOKEN_PEPPER", b64_32)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ops.example.invalid/codex-deploy/")
    monkeypatch.setenv("CODEX_DEPLOY_INSTALLER", "/srv/codex/installer/install.sh")
    monkeypatch.delenv("CODEX_DEPLOY_MIGRATE_SCRIPT", raising=False)

    loaded_default = Settings.from_env()
    assert loaded_default.migrate_template is None
    assert loaded_default.resolved_migrate_template == Path("/srv/codex/installer/migrate-v3.sh")

    monkeypatch.setenv("CODEX_DEPLOY_MIGRATE_SCRIPT", "/srv/override/migrate-v3.sh")
    loaded_override = Settings.from_env()
    assert loaded_override.migrate_template == Path("/srv/override/migrate-v3.sh")
    assert loaded_override.resolved_migrate_template == Path("/srv/override/migrate-v3.sh")


def test_migrate_route_returns_503_when_template_or_public_key_missing_or_invalid(
    center_settings: Settings,
    tmp_path: Path,
) -> None:
    # 1. Missing migrate-v3.sh template -> 503.
    missing_template = tmp_path / "does-not-exist-migrate.sh"
    settings_no_tpl = dataclasses.replace(center_settings, migrate_template=missing_template)
    with TestClient(create_app(settings_no_tpl), base_url="http://127.0.0.1") as client:
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "install.template_missing"

    # 2. Missing config public key -> 503.
    tpl = tmp_path / "valid-migrate.sh"
    tpl.write_text(_FIXTURE_MIGRATE_TEMPLATE, encoding="utf-8")
    settings_no_pub = dataclasses.replace(
        center_settings,
        migrate_template=tpl,
        config_public_key_path=tmp_path / "missing-config-pub.pem",
    )
    with pytest.raises(RuntimeError, match="public key"), TestClient(create_app(settings_no_pub)):
        pytest.fail("Startup must refuse to sign snapshots without a verification key")
    # If the public key disappears after startup, fail closed without exposing secret material.
    temp_pub = tmp_path / "temporary-config-pub.pem"
    temp_pub.write_bytes(center_settings.config_public_key_path.read_bytes())
    with TestClient(create_app(dataclasses.replace(settings_no_pub, config_public_key_path=temp_pub))) as client:
        temp_pub.unlink()
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 503

    # 3. Runtime-corrupted config_public_key_path (e.g. overwritten with private key) -> 503, zero leak.
    corrupt_pub_path = tmp_path / "runtime-corrupt-pub.pem"
    corrupt_pub_path.write_bytes(center_settings.config_public_key_path.read_bytes())
    settings_corrupt_pub = dataclasses.replace(
        center_settings,
        migrate_template=tpl,
        config_public_key_path=corrupt_pub_path,
    )
    with TestClient(create_app(settings_corrupt_pub), base_url="http://127.0.0.1") as client:
        # Overwrite public key path with private key PEM after startup.
        corrupt_pub_path.write_bytes(center_settings.config_signing_private_key_path.read_bytes())
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 503
        assert "PRIVATE KEY" not in resp.text

    # 4. Residual placeholder guard -> 503.
    settings_residual = dataclasses.replace(
        center_settings,
        migrate_template=tpl,
        public_base_url="http://127.0.0.1/__PUBLIC_BASE_URL__",
    )
    with TestClient(create_app(settings_residual), base_url="http://127.0.0.1") as client:
        resp_res = client.get("/codex-deploy/migrate-v3.sh")
        assert resp_res.status_code == 503


def test_migrate_route_renders_real_repo_migrate_template(center_settings: Settings) -> None:
    real_template = ROOT / "installer" / "migrate-v3.sh"
    assert real_template.is_file(), "The legacy migration endpoint requires its installer template"

    settings = dataclasses.replace(center_settings, migrate_template=real_template)
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        resp = client.get("/codex-deploy/migrate-v3.sh")
        assert resp.status_code == 200, resp.text
        assert "text/x-shellscript" in resp.headers.get("content-type", "")
        assert "no-store" in resp.headers.get("cache-control", "").lower()

        body = resp.text
        assert body.startswith("#!/usr/bin/env bash\n")
        assert "__PUBLIC_BASE_URL__" not in body
        assert "__CONFIG_PUBLIC_KEY_B64__" not in body
        assert "PRIVATE KEY" not in body
        assert _extract_shell_var(body, "PUBLIC_BASE_URL") == settings.public_base_url

        decoded_pub = base64.b64decode(
            _extract_shell_var(body, "CONFIG_PUBLIC_KEY_B64").encode("ascii")
        ).decode("ascii")
        assert decoded_pub == settings.config_public_key_path.read_text(encoding="ascii")


@pytest.mark.parametrize(("locale", "upgrade_rule", "prerequisites"), [
    pytest.param("en", "The old /update command cannot", (
        "trusted deployment center", "matching components", "original release source", "pinned",
        "host owner", "review", "same file", "protected backup", "No second update",
    ), id="en"),
    pytest.param("zh-CN", "旧版 /update 无法", (
        "已信任的部署中心", "配套组件", "原发布源", "固定的发布公钥",
        "机主", "审阅", "同一份文件", "备份", "无需再次升级",
    ), id="zh-CN"),
])
def test_home_page_renders_collapsible_legacy_migrate_card(
    center_client: TestClient,
    center_settings: Settings,
    locale: str,
    upgrade_rule: str,
    prerequisites: tuple[str, ...],
) -> None:
    login_and_get_csrf(center_client)
    page = center_client.get("/codex-deploy/", headers={"Accept-Language": locale})
    assert page.status_code == 200
    assert page.headers["content-language"] == locale
    html = page.text

    # The migration target must not override the center's actual published version.
    release = center_client.get("/codex-deploy/health").json()["release"]
    assert release and f'id="gateway-version">v{release}</dd>' in html

    # Check the displayed guidance separately from the hidden panel and the JS catalog.
    maintenance = html.split('<section id="maintenance"', 1)[1]
    guidance, marker, rest = maintenance.partition('<section id="legacy-migrate-card"')
    assert marker
    for text in ("2.4.x", "3.2.0", "4.0", "codex-tg", upgrade_rule, "4.x", "Telegram"):
        assert text in guidance
    assert "/update" in guidance.rsplit("4.x", 1)[1]
    card = rest.split("</section>", 1)[0]
    assert 'id="toggle-legacy-migrate"' in card
    assert 'aria-expanded="false"' in card
    assert 'id="panel-legacy-migrate"' in card
    assert 'id="download-migration"' in card
    assert 'download="migrate-v3.sh"' in card and 'href="/codex-deploy/migrate-v3.sh"' in card
    for text in (*prerequisites, "/status"):
        assert text in card
    assert re.search(r'<code id="migrate-command"[^>]*>sudo bash /root/migrate-v3\.sh</code>', card)
    assert 'id="copy-migrate-command"' in card
    assert center_settings.public_base_url not in card
    assert "curl" not in card and "| bash" not in card and "/i/" not in card
