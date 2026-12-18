"""Offline checks for Telegram catalogs, locale isolation, time zones and the Bot API adapter."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import string
from pathlib import Path
from typing import Any

import httpx
import pytest

from codex_tg import i18n
from codex_tg.i18n import (
    current_locale,
    current_timezone,
    locale_scope,
    normalize_locale,
    t,
    timezone_info,
    workspace_scope,
)
from codex_tg.router import register_bot_commands, telegram_menu_commands
from codex_tg.storage import UnifiedStorage
from codex_tg.telegram import Telegram, TelegramError, split_text
from codex_tg.ui import format_timestamp_utc, humanize_error

ROOT = Path(i18n.__file__).parent


def _fields(template: str) -> dict[str, tuple[str, str | None]]:
    return {field: (spec, conversion) for _, field, spec, conversion in string.Formatter().parse(template) if field}


def _unique(entries: list[tuple[str, str]]) -> dict[str, str]:
    data = dict(entries)
    assert len(data) == len(entries), "duplicate translation key"
    return data


def test_complete_catalogs_and_named_fields() -> None:
    root = ROOT / "locales"
    directories = [root, root / "runtime"]
    seen: set[str] = set()
    for directory in directories:
        en, zh = [
            json.loads((directory / f"{name}.json").read_text("utf-8"), object_pairs_hook=_unique)
            for name in i18n.LOCALES
        ]
        assert en and en.keys() == zh.keys()
        assert not (seen & en.keys())
        seen.update(en)
        for key, template in en.items():
            assert isinstance(template, str) and template.strip(), key
            assert isinstance(zh[key], str) and zh[key].strip(), key
            assert _fields(template) == _fields(zh[key]), key
            assert all(field.isidentifier() for field in _fields(template)), key
            if directory == root and key != "preferences.name.zh-CN":
                assert not re.search(r"[\u3400-\u9fff]", template), key
            for code in i18n.LOCALES:
                with locale_scope(code):
                    assert t(key, **dict.fromkeys(_fields(template), 2)) != key


def test_all_router_and_ui_calls_reference_catalogs() -> None:
    catalog = i18n._catalog("en")
    paths = [
        *(ROOT / "router").glob("*.py"),
        *(ROOT / "ui").glob("*.py"),
        *(ROOT / name for name in ("telegram.py", "inbox.py", "batches.py", "diagnostics.py", "activity.py")),
    ]
    for path in paths:
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Legacy error fragments are input matchers, never rendered to the user.
                if path.name == "formatters.py" and node.value in {"超时", "目录不存在"}:
                    continue
                assert not re.search(r"[\u3400-\u9fff]", node.value), (path.name, node.lineno)
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "t"):
                continue
            if isinstance(node.args[0], ast.Constant):
                key = node.args[0].value
                assert key in catalog, (path.name, key)
                assert set(_fields(catalog[key])) == {kw.arg for kw in node.keywords}, (path.name, key)


@pytest.mark.parametrize(
    ("code", "locale"),
    [
        ("zh-Hans-CN", "zh-CN"),
        ("ZH_cn", "zh-CN"),
        ("zh", "zh-CN"),
        (None, "en"),
        ("", "en"),
        ("ja-JP", "en"),
        ("en-US", "en"),
    ],
)
def test_client_locale(code: str | None, locale: str) -> None:
    assert normalize_locale(code) == locale


def test_fallback_and_runtime_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "runtime").mkdir()
    (tmp_path / "en.json").write_text('{"base":"English", "empty":"Fallback"}', encoding="utf-8")
    (tmp_path / "zh-CN.json").write_text('{"empty":""}', encoding="utf-8")
    (tmp_path / "runtime" / "en.json").write_text('{"runtime.welcome":"Welcome {name}"}', encoding="utf-8")
    monkeypatch.setattr(i18n, "_CATALOG_ROOT", tmp_path)
    i18n._catalog.cache_clear()
    try:
        with locale_scope("zh-CN"):
            assert t("base") == "English"
            assert t("empty") == "Fallback"
            assert t("runtime.welcome", name="{id} 中文 <b>&_*") == "Welcome {id} 中文 <b>&_*"
            assert t("no.such.message") == "no.such.message"
        (tmp_path / "runtime" / "zh-CN.json").write_text('{"empty":"conflict"}', encoding="utf-8")
        i18n._catalog.cache_clear()
        with pytest.raises(ValueError, match="Duplicate translation"):
            i18n._catalog("zh-CN")
    finally:
        i18n._catalog.cache_clear()


async def test_task_isolation_nested_scopes_and_cancellation() -> None:
    assert current_locale() == "zh-CN" and current_timezone() == "UTC"
    gate = asyncio.Event()

    async def reader() -> tuple[str, str, str]:
        await gate.wait()
        await asyncio.sleep(0)
        return current_locale(), await asyncio.to_thread(t, "button.details"), format_timestamp_utc(3600)

    with locale_scope("en", "UTC-03:30"):
        english = asyncio.create_task(reader())
        with pytest.raises(RuntimeError), locale_scope("zh", "Asia/Shanghai"):
            chinese = asyncio.create_task(reader())
            raise RuntimeError
        assert current_locale() == "en" and current_timezone() == "UTC-03:30"
        assert t("queue.more", count=1).endswith("1 more task")
        assert t("queue.more", count=2).endswith("2 more tasks")
        assert "HTTP 429" in humanize_error("429")
        assert "timed out" in humanize_error(TimeoutError("read timeout"))
    gate.set()
    assert await english == ("en", "Details", "1969-12-31 21:30 UTC-03:30")
    assert await chinese == ("zh-CN", "查看详情", "1970-01-01 09:00 Asia/Shanghai")
    assert current_locale() == "zh-CN" and current_timezone() == "UTC"
    with pytest.raises(asyncio.CancelledError), locale_scope("en", "UTC+05:30"):
        raise asyncio.CancelledError
    assert current_locale() == "zh-CN" and current_timezone() == "UTC"


@pytest.mark.parametrize(
    "invalid", ["../secret", "/etc/passwd", "UTC+14:01", "UTC+00:60", "UTCx", "Missing/Region", "UTC+９９:００"]
)
def test_timezone_validation(invalid: str) -> None:
    with pytest.raises(ValueError):
        timezone_info(invalid)
    with pytest.raises(ValueError), locale_scope("en", invalid):
        pytest.fail("A malformed zone must not create a partial locale scope")
    assert current_locale() == "zh-CN"


def test_shared_topic_preference_survives_restart_and_does_not_override_legacy(tmp_path: Path) -> None:
    database = tmp_path / "test.sqlite"
    a, b, dm = "topic:-42:1", "topic:-42:2", "dm:42"
    with UnifiedStorage(database) as store:
        store.db.set_meta_batch({f"locale:{dm}": "zh-CN", f"timezone:{dm}": "Asia/Shanghai"})
        with workspace_scope(store, dm, "en-GB"):
            assert current_locale() == "zh-CN" and current_timezone() == "Asia/Shanghai"
        with workspace_scope(store, a):
            assert current_locale() == "en"
        assert store.db.get_meta(f"locale:{a}") == ""
        with workspace_scope(store, a, "zh-hans"):
            assert current_locale() == "zh-CN"
        with workspace_scope(store, b, ""):
            assert current_locale() == "en"
        store.db.set_meta(f"timezone:{a}", "UTC+05:30")
        store.db.set_meta(f"timezone:{b}", "Etc/Invalid")
    with UnifiedStorage(database) as store, workspace_scope(store, a, "en-GB"):
        assert current_locale() == "zh-CN" and current_timezone() == "UTC+05:30"
        with workspace_scope(store, b, "zh-CN"):
            assert current_locale() == "en" and current_timezone() == "UTC"
        assert current_locale() == "zh-CN" and current_timezone() == "UTC+05:30"


async def test_adapter_commands_webhook_unicode_and_plain_text() -> None:
    requests: list[tuple[str, dict[str, Any]]] = []
    hook: dict[str, Any] = {"url": "https://example.invalid/receiver", "pending_update_count": 5}

    def respond(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1]
        requests.append((method, json.loads(request.content)))
        return httpx.Response(
            200, json={"ok": True, "result": hook if method == "getWebhookInfo" else {"message_id": len(requests)}}
        )

    bot = Telegram("synthetic")
    await bot.close()
    bot.client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
    try:
        assert await bot.get_webhook_info() == hook
        assert requests == [("getWebhookInfo", {})]
        hook.clear()
        with pytest.raises(TelegramError):
            await bot.get_webhook_info()
        await register_bot_commands(bot)
        assert [(method, body.get("language_code", "")) for method, body in requests[2:]] == [
            ("setMyCommands", ""),
            ("setMyCommands", "zh"),
        ]
        assert requests[2][1]["commands"][0]["description"] == telegram_menu_commands("en")[0][1]
        assert requests[3][1]["commands"][0]["description"] == telegram_menu_commands("zh-CN")[0][1]
        with pytest.raises(ValueError):
            await bot.set_my_commands([], language_code="zh-CN")
        requests.clear()
        content = "中文 <b>_&* `x` {value} 🚀" * 500
        key = [[{"text": "View <file>", "callback_data": "a" + "界" * 21}]]
        result = await bot.send_keyboard(1, content, key, message_thread_id=7, reply_to_message_id=3)
        assert len(requests) >= 3 and result == len(requests)
        assert "".join(body["text"] for _, body in requests) == content
        assert all(
            0 < len(body["text"]) <= 4096 and "parse_mode" not in body and body["message_thread_id"] == 7
            for _, body in requests
        )
        assert requests[0][1]["reply_to_message_id"] == 3
        assert all("reply_to_message_id" not in body for _, body in requests[1:])
        assert all("reply_markup" not in body for _, body in requests[:-1])
        assert requests[-1][1]["reply_markup"]["inline_keyboard"] == key
        with pytest.raises(ValueError):
            await bot.send_keyboard(1, "text", [[{"text": "x", "callback_data": "界" * 22}]])
        with pytest.raises(ValueError):
            await bot.edit_keyboard(1, 1, "text", [[{"text": "x", "callback_data": ""}]])
        await bot.edit(1, 1, content)
        assert len(requests[-1][1]["text"]) == 4096
        assert "已截断" in requests[-1][1]["text"]
    finally:
        await bot.close()


def test_split_text_preserves_empty_lines_and_rejects_zero_limit() -> None:
    with pytest.raises(ValueError):
        split_text("abc", 0)
    assert split_text("a\n\nb", 1) == ["a", "\n", "\n", "b"]
    assert split_text("a" * 8 + "\n\n\nb", 9) == ["a" * 8, "\n\nb"]
    with locale_scope("en"):
        assert split_text("") == ["(The agent returned no text.)"]


def test_localized_audit_reports_preserve_values_and_legacy_goal_details(tmp_path: Path) -> None:
    from codex_tg.config_audit import audit_claude, audit_codex
    from codex_tg.config_defaults import render_codex_config
    from codex_tg.diagnostics import _audit_row
    from codex_tg.i18n import localize_config_report, localize_internal

    codex = tmp_path / "example.toml"
    codex.write_text(render_codex_config(), encoding="utf-8")
    claude = tmp_path / "example.json"
    claude.write_text("{}", encoding="utf-8")
    reports = [audit_codex(codex), audit_claude(claude)]
    assert all(report.state == "正常" for report in reports)
    with locale_scope("en"):
        for report in reports:
            _, state, detail = _audit_row("test", report)
            assert state == "OK" and not re.search(r"[\u3400-\u9fff]", detail), detail
            assert "Gateway" in detail and "model=" in detail
        for key, source in i18n._catalog("zh-CN").items():
            if key.startswith(("legacy.", "audit.")):
                fields = dict.fromkeys(_fields(source), "sample")
                original = source.format_map(fields)
                assert localize_config_report(original) == t(key, **fields), key
        assert localize_internal("目标已完成（共推进 5 轮）。").endswith("Turns used: 5.")
        assert localize_internal("Claude Code 就绪：demo-v1 {version}") == "Claude Code ready: demo-v1 {version}"
        assert localize_config_report("model=用户原始模型 / effort=high") == "model=用户原始模型 / effort=high"
        assert localize_config_report("language 必须是非空字符串；permissions 必须是对象") == (
            "language must be a nonempty string. · permissions must be an object."
        )
    assert localize_config_report(reports[0].detail) == reports[0].detail
