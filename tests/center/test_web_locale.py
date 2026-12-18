"""Contract tests for the center's request-scoped catalogs and localized HTML."""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from string import Formatter

import httpx
import pytest
from fastapi.testclient import TestClient

from codex_deploy import i18n
from codex_deploy.deps import PACKAGE_DIR, TEMPLATES
from codex_deploy.services.deploy_service import STAGES

from .conftest import extract_csrf, login_and_get_csrf


def _read_catalog(code: str) -> dict[str, str]:
    def unique(pairs: list[tuple[str, str]]) -> dict[str, str]:
        assert len(dict(pairs)) == len(pairs), f"duplicate message keys in {code}"
        return dict(pairs)

    return json.loads((PACKAGE_DIR / "locales" / f"{code}.json").read_text("utf-8"), object_pairs_hook=unique)


def test_web_catalog_keys_parameters_and_local_assets() -> None:
    en, zh = (_read_catalog(code) for code in i18n.LOCALES)
    assert en.keys() == zh.keys()
    assert {f"stage.{stage}" for stage in STAGES} <= en.keys()
    assert not any(re.search(r"[\u4e00-\u9fff]", value) for value in en.values())
    for key in en:
        fields = []
        for message in (en[key], zh[key]):
            assert isinstance(message, str) and message.strip(), key
            fields.append(sorted(name for _, name, _, _ in Formatter().parse(message) if name is not None))
        assert fields[0] == fields[1], key
        assert all(re.fullmatch(r"[a-zA-Z_]\w*", name) for name in fields[0]), key
    for directory, glob in (("templates", "*.html"), ("static", "*.js")):
        for path in (PACKAGE_DIR / directory).glob(glob):
            text = path.read_text("utf-8")
            assert not re.search(r"[\u4e00-\u9fff]", text), path.name
            for key in re.findall(r'''\bt\(["']([a-zA-Z]+\.\w+(?:\.\w+)*)["']\s*[,)]''', text):
                assert key in en or {key + ".one", key + ".other"} <= en.keys(), (path.name, key)
    for path in [PACKAGE_DIR / "deps.py", PACKAGE_DIR / "config.py", *PACKAGE_DIR.glob("routes/*.py"),
                 *PACKAGE_DIR.glob("services/*_service.py")]:
        text = path.read_text("utf-8")
        for key in re.findall(r'"((?:auth|provider|deploy|telegram|install|component|error|config)\.[A-Za-z_]+)"', text):
            if key not in {"config.toml", "config.html"}:
                assert key in en, (path.name, key)
    for directory in ("locales", "templates", "static"):
        assert (PACKAGE_DIR / directory).is_dir()
    assert (PACKAGE_DIR / "static" / "mark.svg").is_file()


@pytest.mark.parametrize(("header", "preference", "expected"), [
    ("", None, "en"),
    ("fr, es-MX", None, "en"),
    ("zh-Hans-CN", None, "zh-CN"),
    ("zh_TW", None, "zh-CN"),
    ("zh-CN;q=0.2,en-US;q=0.8", None, "en"),
    ("fr-FR,zh;q=0.9,en;q=0.8", None, "zh-CN"),
    ("zh;q=0,en;q=0.8", None, "en"),
    ("zh;q=bad, zh-CN;q=2, zh;q=NaN", None, "en"),
    ("ZH;q=.7, en;q=.7", None, "zh-CN"),
    ("en", "zh-CN", "zh-CN"),
    ("zh", "en", "en"),
    ("zh-CN", "../../other", "zh-CN"),
])
def test_web_locale_negotiation(header: str, preference: str | None, expected: str) -> None:
    assert i18n.negotiate_locale(header, preference) == expected


def test_catalog_fallback_and_safe_interpolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    i18n._catalog.cache_clear()
    monkeypatch.setattr(i18n, "_ROOT", tmp_path)
    try:
        (tmp_path / "en.json").write_text('{"hello":"Hello {text}","missing":"Fallback"}', encoding="utf-8")
        with i18n.locale_scope("zh-CN"):
            assert i18n.t("missing") == "Fallback"
            i18n._catalog.cache_clear()
            (tmp_path / "zh-CN.json").write_text('{"hello":"你好 {text}","missing":""}', encoding="utf-8")
            assert i18n.t("missing") == "Fallback"
            assert i18n.t("unknown.message") == "unknown.message"
            template = TEMPLATES.from_string("{% autoescape true %}{{ t('hello', text=value) }}{% endautoescape %}")
            assert template.render(value='<span>{text}</span>\n世界') == "你好 &lt;span&gt;{text}&lt;/span&gt;\n世界"
            with i18n.locale_scope("unsupported"):
                assert i18n.t("hello", text="世界") == "Hello 世界"
            assert i18n.current_locale() == "zh-CN"
        assert i18n.current_locale() == "en"
    finally:
        i18n._catalog.cache_clear()


def test_web_catalog_counts_and_release_states() -> None:
    assert i18n.t("provider.results", count=1, ms=42) == "1 model · 42 ms"
    assert i18n.t("provider.results", count=0, ms=5) == "0 models · 5 ms"
    assert i18n.release_label("3.2.0") == "v3.2.0"
    assert i18n.release_label("未发布") == "Unpublished"
    assert i18n.release_label("清单错误") == "Invalid manifest"
    assert i18n.release_label("rc") == "rc"
    with i18n.locale_scope("zh-CN"):
        assert i18n.t("provider.results", count=2, ms=42) == "已获取 2 个模型 · 42 ms"
        assert i18n.release_label("") == "未发布"
        assert "provider.results.one" not in i18n.browser_messages("login")
        assert i18n.browser_messages("config")["config.title"] == "配置模板"


def test_locale_persistence_does_not_change_login_csrf_or_signed_files(center_client: TestClient) -> None:
    get = center_client.get
    url = "/codex-deploy/"
    first = get(url, headers={"Accept-Language": "de-DE,zh;q=0.5"})
    assert '<html lang="zh-CN"' in first.text and "管理员登录" in first.text
    assert "set-cookie" not in first.headers
    en = get(url + "?lang=en", headers={"Accept-Language": "zh"})
    assert '<html lang="en"' in en.text and "Administrator sign-in" in en.text
    assert en.headers["content-language"] == "en"
    assert en.headers["cache-control"] == "no-store"
    assert "Accept-Language" in en.headers["vary"] and "Cookie" in en.headers["vary"]
    assert "default-src 'self'" in en.headers["content-security-policy"]
    assert "HttpOnly" in en.headers["set-cookie"] and "Path=/codex-deploy/" in en.headers["set-cookie"]
    assert "Max-Age=" in en.headers["set-cookie"]
    bad = get(url + "?lang=../zh-CN", headers={"Accept-Language": "zh"})
    assert "set-cookie" not in bad.headers and bad.headers["content-language"] == "en"
    assert get(url + "config").headers["content-language"] == "en"
    assert get(url + "static/mark.svg").headers["content-type"].startswith("image/svg+xml")
    csrf = login_and_get_csrf(center_client)
    home = get(url)
    assert "Set up your first Gateway" in home.text
    assert 'value="https://api.openai.com/v1"' in home.text
    assert 'value="full"' not in home.text
    manifest = get(url + "config-templates/latest.json")
    assert "content-language" not in manifest.headers
    zh = get(url + "config?lang=zh-CN")
    assert "配置模板" in zh.text
    assert extract_csrf(zh.text) == extract_csrf(home.text) == csrf
    assert get(url, headers={"Accept-Language": "en"}).headers["content-language"] == "zh-CN"
    api = get(url + "api/config/defaults?lang=en")
    assert "set-cookie" not in api.headers
    assert get(url + "config-templates/latest.json").content == manifest.content
    assert get(url + "config-templates/latest.json").headers["etag"] == manifest.headers["etag"]
    assert center_client.post(url + "api/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert "管理员登录" in get(url).text


@pytest.mark.asyncio
async def test_concurrent_page_locales_and_validation_are_request_local(center_client: TestClient) -> None:
    csrf = login_and_get_csrf(center_client)
    transport = httpx.ASGITransport(app=center_client.app)
    cookies = dict(center_client.cookies)
    async with httpx.AsyncClient(transport=transport, base_url=str(center_client.base_url), cookies=cookies) as client:
        async def visit(locale: str) -> None:
            headers = {"Accept-Language": locale, "X-CSRF-Token": csrf}
            page = await client.get("/codex-deploy/config", headers=headers)
            assert page.headers["content-language"] == locale
            assert f'<html lang="{locale}"' in page.text
            response = await client.post(
                "/codex-deploy/api/config/templates/validate",
                json={"engine": "codex", "content": "invalid-utf8-test = ["},
                headers=headers,
            )
            assert response.status_code == 200
            result = response.json()
            assert not result["valid"] and result["issues"][0]["code"] == "config.invalidSyntax"
            assert result["errors"] == [_read_catalog(locale)["config.invalidSyntax"]]
            assert "invalid-utf8-test" not in response.text

        await asyncio.gather(*(visit(code) for code in i18n.LOCALES * 6))
    assert i18n.current_locale() == "en"
