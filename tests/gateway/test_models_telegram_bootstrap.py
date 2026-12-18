"""Unit tests for ModelCatalog (models.py), Telegram HTTP client (telegram.py), _bootstrap.py, config.py, and engine lazy exports."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from _commander_doubles import FakeTelegram, make_test_config

from codex_tg import _bootstrap, config
from codex_tg import engine as engine_pkg
from codex_tg import models as models_mod
from codex_tg.credentials import Credentials
from codex_tg.models import ModelCatalog, ModelDiscoveryError, ProviderModel
from codex_tg.storage import UnifiedStorage
from codex_tg.telegram import (
    Telegram,
    TelegramDeliveryUncertain,
    TelegramError,
    TelegramRateLimitError,
    _extract_retry_after,
    clean_filename,
    resolve_telegram_api_base,
    safe_error,
    split_text,
)

# ---------------------------------------------------------------------------
# models.py (ModelCatalog)
# ---------------------------------------------------------------------------


def test_model_catalog_urls_and_headers() -> None:
    assert ModelCatalog.urls("https://relay.example.invalid/v1") == [
        "https://relay.example.invalid/v1/models",
        "https://relay.example.invalid/models",
    ]
    assert ModelCatalog.urls("https://relay.example.invalid/prefix") == [
        "https://relay.example.invalid/prefix/v1/models",
        "https://relay.example.invalid/prefix/models",
    ]
    assert models_mod._codex_headers("k1", None) == [{"Authorization": "Bearer k1"}]
    assert list(models_mod._claude_headers("k1", "api_key")[0].keys())[0] == "x-api-key"
    assert list(models_mod._claude_headers("k1", "bearer")[0].keys())[0] == "Authorization"


@pytest.mark.asyncio
async def test_model_catalog_discovery_pagination_auth_fallback_and_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), dict(request.headers), dict(request.url.params)))
        path = request.url.path
        # Codex: /v1/models returns 404 -> falls back to /models with pagination
        if request.url.host == "codex.example.invalid":
            if path == "/v1/models":
                return httpx.Response(404)
            after_id = request.url.params.get("after_id")
            if not after_id:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": "gpt-6.2-sol", "display_name": "  GPT   6.2  ", "supported_endpoint_types": ["responses"]},
                            {"id": "disabled-m", "enabled": False},
                            {"id": "unavailable-m", "available": False},
                            {"id": "claude-only", "supported_endpoint_types": ["messages"]},
                            {"id": "bad id with spaces"},
                            {"id": "../etc/passwd"},
                            {"id": "foo..bar"},
                            {"id": "opus[]"},
                            {"id": "a\nb"},
                            12345,
                        ],
                        "has_more": True,
                        "last_id": "cursor-1",
                    },
                )
            assert after_id == "cursor-1"
            return httpx.Response(200, json={"data": ["gpt-6.2-astra"], "has_more": False})

        # Claude: x-api-key returns 401 -> retries same origin with Bearer
        if request.url.host == "claude.example.invalid":
            if "x-api-key" in request.headers:
                return httpx.Response(401)
            assert request.headers.get("authorization") == "Bearer claude-key-123"
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"model": "claude-sonnet-4-6", "display_name": "Sonnet 4.6", "supported_endpoint_types": ["messages"]},
                        {"model": "opus[1m]", "display_name": "Opus 1M", "supported_endpoint_types": ["messages"]},
                        {"model": "sonnet[1m]", "display_name": "Sonnet 1M", "supported_endpoint_types": ["messages"]},
                        {"model": "claude-opus-4-6[1m]", "supported_endpoint_types": ["messages"]},
                        {"model": "../escape", "supported_endpoint_types": ["messages"]},
                        {"model": "opus[1m", "supported_endpoint_types": ["messages"]},
                    ]
                },
            )
        return httpx.Response(500)

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        models_mod.httpx,
        "AsyncClient",
        lambda **_kw: real_async_client(transport=httpx.MockTransport(handler)),
    )

    catalog = ModelCatalog()
    codex_ep = {"base_url": "https://codex.example.invalid/v1", "api_key": "sk-codex-123456"}
    res1 = await catalog.options("codex", codex_ep)
    assert res1 == [ProviderModel("gpt-6.2-sol", "GPT 6.2"), ProviderModel("gpt-6.2-astra", "gpt-6.2-astra")]

    # Cache hit avoids additional HTTP calls
    n_before = len(calls)
    res_cached = await catalog.options("codex", codex_ep)
    assert res_cached == res1
    assert len(calls) == n_before

    # Claude auth fallback + [1m] context-window suffix support + path-traversal filtering
    claude_ep = {"base_url": "https://claude.example.invalid", "api_key": "claude-key-123"}
    claude_models = await catalog.options("claude", claude_ep)
    assert claude_models == [
        ProviderModel("claude-sonnet-4-6", "Sonnet 4.6"),
        ProviderModel("opus[1m]", "Opus 1M"),
        ProviderModel("sonnet[1m]", "Sonnet 1M"),
        ProviderModel("claude-opus-4-6[1m]", "claude-opus-4-6[1m]"),
    ]

    # Cache eviction when >= 8 entries
    for idx in range(9):
        catalog.cache[f"k{idx}"] = (time.monotonic(), [])
    await catalog.options("claude", claude_ep, refresh=True)
    assert len(catalog.cache) == 1
    catalog.invalidate()
    assert catalog.cache == {}


@pytest.mark.asyncio
async def test_model_catalog_error_conditions(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = ModelCatalog()
    with pytest.raises(ModelDiscoveryError, match="未知引擎"):
        await catalog.options("unknown", {"base_url": "https://x.invalid", "api_key": "k"})
    with pytest.raises(ModelDiscoveryError, match="未知引擎"):
        await catalog._fetch("unknown", {"base_url": "https://x.invalid", "api_key": "k"})
    with pytest.raises(ModelDiscoveryError, match="尚未配置中转站"):
        await catalog.options("codex", {"base_url": "", "api_key": ""})

    ep = {"base_url": "https://err.example.invalid/v1", "api_key": "sk-test-123456"}
    real_async_client = httpx.AsyncClient

    def _patch(fn: Any) -> None:
        monkeypatch.setattr(
            models_mod.httpx,
            "AsyncClient",
            lambda **_kw: real_async_client(transport=httpx.MockTransport(fn)),
        )

    # Timeout & generic HTTPError
    def raise_timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    _patch(raise_timeout)
    with pytest.raises(ModelDiscoveryError, match="超时"):
        await catalog.options("codex", ep)

    def raise_connect(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    _patch(raise_connect)
    with pytest.raises(ModelDiscoveryError, match="无法连接"):
        await catalog.options("codex", ep)

    # HTTP 500 immediate raise
    _patch(lambda _r: httpx.Response(500))
    with pytest.raises(ModelDiscoveryError, match="HTTP 500"):
        await catalog.options("codex", ep)

    # All 404s aggregated
    _patch(lambda _r: httpx.Response(404))
    with pytest.raises(ModelDiscoveryError, match="目录接口不可用"):
        await catalog.options("codex", ep)

    # Non-JSON body
    _patch(lambda _r: httpx.Response(200, text="<html>oops</html>"))
    with pytest.raises(ModelDiscoveryError, match="未返回 JSON"):
        await catalog.options("codex", ep)

    # Unrecognized JSON shape
    _patch(lambda _r: httpx.Response(200, json={"unexpected": 123}))
    with pytest.raises(ModelDiscoveryError, match="无法识别模型目录格式"):
        await catalog.options("codex", ep)

    # Rows present but zero valid model IDs
    _patch(lambda _r: httpx.Response(200, json={"data": [{"id": "bad id!"}]}))
    with pytest.raises(ModelDiscoveryError, match="没有有效的模型 ID"):
        await catalog.options("codex", ep)

    # Invalid pagination cursor (duplicate or empty)
    _patch(lambda _r: httpx.Response(200, json={"data": ["gpt-5"], "has_more": True, "last_id": ""}))
    with pytest.raises(ModelDiscoveryError, match="分页无效"):
        await catalog.options("codex", ep)

    # Pagination exceeds 50 pages
    page_counter = {"n": 0}

    def endless_pages(_r: httpx.Request) -> httpx.Response:
        page_counter["n"] += 1
        return httpx.Response(
            200, json={"data": ["gpt-5"], "has_more": True, "last_id": f"cur-{page_counter['n']}"}
        )

    _patch(endless_pages)
    with pytest.raises(ModelDiscoveryError, match="分页超出上限"):
        await catalog.options("codex", ep)

    # Oversized (> 2 MiB) response
    _patch(lambda _r: httpx.Response(200, content=b"a" * (2 * 1024 * 1024 + 10)))
    with pytest.raises(ModelDiscoveryError, match="响应过大"):
        await catalog.options("codex", ep)


# ---------------------------------------------------------------------------
# telegram.py
# ---------------------------------------------------------------------------


def test_telegram_pure_helpers() -> None:
    assert resolve_telegram_api_base({}) == "https://api.telegram.org"
    assert resolve_telegram_api_base(raw="https://tg.example.invalid/") == "https://tg.example.invalid"
    assert resolve_telegram_api_base(raw="http://127.0.0.1:18080") == "http://127.0.0.1:18080"
    assert resolve_telegram_api_base(raw="http://localhost:9000") == "http://localhost:9000"
    with pytest.raises(ValueError, match="control characters"):
        resolve_telegram_api_base(raw="https://tg.invalid/a\r\nb")
    with pytest.raises(ValueError, match="missing host"):
        resolve_telegram_api_base(raw="https:///nohost")
    with pytest.raises(ValueError, match="credentials"):
        resolve_telegram_api_base(raw="https://u:p@tg.invalid")
    with pytest.raises(ValueError, match="HTTPS"):
        resolve_telegram_api_base(raw="http://remote.example.invalid")

    redacted = safe_error(
        "tok=111111:AAAAAAAAAAAAAAAAAAAAAAAAA key=sk-secretkey123456789 "
        "Authorization: Bearer abc.def.ghi extra=my-secret-value short=abc",
        "111111:AAAAAAAAAAAAAAAAAAAAAAAAA",
        "my-secret-value",
        "abc",
    )
    assert "111111:AAAA" not in redacted
    assert "sk-secretkey" not in redacted
    assert "abc.def.ghi" not in redacted
    assert "my-secret-value" not in redacted
    assert "short=abc" in redacted

    assert split_text("") == ["（Agent 未返回文本）"]
    chunks = split_text("a" * 60 + "\n" + "b" * 60, limit=80)
    assert chunks == ["a" * 60, "b" * 60]
    hard_chunks = split_text("x" * 100, limit=40)
    assert [len(c) for c in hard_chunks] == [40, 40, 20]

    assert clean_filename("../../weird file!@#.txt") == "weird_file___.txt"
    assert _extract_retry_after({"parameters": {"retry_after": 7}}, {}) == 7.0
    assert _extract_retry_after({}, {"Retry-After": "4"}) == 4.0
    assert _extract_retry_after({}, {"retry-after": "bad"}) == 2.0
    assert _extract_retry_after("not-dict", {}) == 2.0


@pytest.mark.asyncio
async def test_telegram_client_calls_retries_429_uploads_and_downloads(tmp_path: Path) -> None:
    token = "123456789:" "FakeTelegramTokenForUnitTests000"
    slept: list[float] = []

    async def instant_sleep(sec: float) -> None:
        slept.append(sec)

    state: dict[str, int] = {"flaky_500": 0, "flaky_429": 0, "flaky_conn": 0, "upload_conn": 0}
    seen_payloads: list[tuple[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = path.rsplit("/", 1)[-1]
        if "/file/bot" in path:
            if path.endswith("/ok.bin"):
                return httpx.Response(200, content=b"file-content-ok")
            if path.endswith("/huge.bin"):
                return httpx.Response(200, content=b"Z" * 100)
            return httpx.Response(404, text=f"missing {token}")

        body = None
        if request.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append((method, body))

        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 42, "username": "bot"}})
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 1}]})
        if method in {"deleteWebhook", "setMyCommands", "answerCallbackQuery"}:
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "deleteMessage":
            return httpx.Response(400, json={"ok": False, "description": "message can't be deleted"})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})
        if method == "editMessageText":
            txt = (body or {}).get("text", "")
            if txt == "unchanged":
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: message is not modified"})
            if txt == "rate":
                return httpx.Response(429, json={"ok": False, "description": "Too Many", "parameters": {"retry_after": 3}})
            return httpx.Response(400, json={"ok": False, "description": "other edit error"})
        if method == "flaky500":
            state["flaky_500"] += 1
            if state["flaky_500"] == 1:
                return httpx.Response(502, text="bad gateway")
            return httpx.Response(200, json={"ok": True, "result": "recovered"})
        if method == "flaky429":
            state["flaky_429"] += 1
            if state["flaky_429"] == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited")
            return httpx.Response(200, json={"ok": True, "result": "after-429"})
        if method == "flakyConn":
            state["flaky_conn"] += 1
            if state["flaky_conn"] == 1:
                raise httpx.ConnectError(f"cannot reach {token}")
            return httpx.Response(200, json={"ok": True, "result": "conn-ok"})
        if method == "alwaysConn":
            raise httpx.ConnectError(f"down {token}")
        if method == "badToken":
            return httpx.Response(401, json={"ok": False, "description": f"Unauthorized {token}"})
        if method == "sendDocument":
            cap = request.content.decode("latin1", errors="ignore")
            if "read-timeout" in cap:
                raise httpx.ReadTimeout("timeout during upload")
            if "server-500" in cap:
                return httpx.Response(500, text="boom")
            if "incomplete" in cap:
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})
            if "retry-conn" in cap and state["upload_conn"] == 0:
                state["upload_conn"] += 1
                raise httpx.ConnectError("transient connect")
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 77, "document": {"file_id": "fid-77"}}},
            )
        if method == "getFile":
            fid = (body or {}).get("file_id", "")
            if fid == "f-ok":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "ok.bin", "file_size": 15}})
            if fid == "f-big-meta":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "ok.bin", "file_size": 999999}})
            if fid == "f-big-stream":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "huge.bin", "file_size": 0}})
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "missing.bin", "file_size": 5}})
        return httpx.Response(404, json={"ok": False, "description": "not found"})

    tg = Telegram(token, sleeper=instant_sleep)
    await tg.client.aclose()
    tg.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert (await tg.network_status())["state"] == "NOT_TESTED"
        assert (await tg.get_me())["id"] == 42
        assert (await tg.network_status())["state"] == "正常"
        assert await tg.get_updates(0) == [{"update_id": 1}]
        await tg.delete_webhook()
        await tg.set_my_commands([("/status", "desc"), {"command": "goal", "description": "g"}, ("", "skip")])
        assert await tg.send(1, "hello", message_thread_id=9, reply_to_message_id=5) == [101]
        assert await tg.send_keyboard(1, "kb", [], message_thread_id=9, reply_to_message_id=5) == 101
        await tg.answer_callback("cb-1", "ok")
        await tg.delete_message(1, 2)  # swallows TelegramError

        # edit & edit_keyboard error handling
        await tg.edit(1, 2, "unchanged")
        await tg.edit_keyboard(1, 2, "unchanged", [])
        with pytest.raises(TelegramRateLimitError) as rl_exc:
            await tg.edit(1, 2, "rate", raise_on_rate_limit=True)
        assert rl_exc.value.retry_after == 3.0
        with pytest.raises(TelegramRateLimitError):
            await tg.edit_keyboard(1, 2, "rate", [], raise_on_rate_limit=True)
        with pytest.raises(TelegramError, match="other edit error"):
            await tg.edit(1, 2, "other")
        with pytest.raises(TelegramError, match="other edit error"):
            await tg.edit_keyboard(1, 2, "other", [])

        # Retries for 500, 429, ConnectError, and 401 TOKEN_ERROR sanitization
        assert await tg.call("flaky500") == "recovered"
        assert await tg.call("flaky429") == "after-429"
        assert await tg.call("flakyConn") == "conn-ok"
        assert len(slept) >= 3

        with pytest.raises(TelegramError) as conn_exc:
            await tg.call("alwaysConn", max_attempts=2)
        assert token not in str(conn_exc.value)

        with pytest.raises(TelegramError) as tok_exc:
            await tg.call("badToken")
        assert token not in str(tok_exc.value)
        assert tg.last_error_code == "TOKEN_ERROR"

        # send_document: normal + connect retry + uncertain errors
        doc = tmp_path / "report.txt"
        doc.write_bytes(b"hello report")
        sent_doc = await tg.send_document(1, doc, caption="retry-conn", message_thread_id=2, reply_to_message_id=3)
        assert sent_doc["message_id"] == 77
        with pytest.raises(TelegramDeliveryUncertain):
            await tg.send_document(1, doc, caption="read-timeout")
        with pytest.raises(TelegramDeliveryUncertain):
            await tg.send_document(1, doc, caption="server-500")
        with pytest.raises(TelegramDeliveryUncertain):
            await tg.send_document(1, doc, caption="incomplete")

        # download: ok + metadata too large + stream too large + HTTP 404 sanitized
        dl_ok = tmp_path / "dl" / "ok.bin"
        await tg.download("f-ok", dl_ok, max_bytes=1024)
        assert dl_ok.read_bytes() == b"file-content-ok"

        with pytest.raises(TelegramError, match="文件超过限制"):
            await tg.download("f-big-meta", tmp_path / "dl" / "big1.bin", max_bytes=100)
        with pytest.raises(TelegramError, match="超过大小限制"):
            await tg.download("f-big-stream", tmp_path / "dl" / "big2.bin", max_bytes=20)
        with pytest.raises(TelegramError) as dl_err:
            await tg.download("f-404", tmp_path / "dl" / "bad.bin", max_bytes=1024)
        assert token not in str(dl_err.value)
        assert not (tmp_path / "dl" / "bad.bin.part").exists()
    finally:
        await tg.close()


# ---------------------------------------------------------------------------
# _bootstrap.py, config.py, and engine/__init__.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_helpers_uploads_cleanup_and_monitors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("CODEX_TG_BASE_URL", raising=False)
    assert _bootstrap.default_codex_home() == codex_home

    # recover_codex_base_url from config.toml and env override
    (codex_home / "config.toml").write_text(
        '[model_providers.codex_tg]\nbase_url = "https://toml-relay.invalid/v1"\n', encoding="utf-8"
    )
    assert _bootstrap.recover_codex_base_url() == "https://toml-relay.invalid/v1"
    monkeypatch.setenv("CODEX_TG_BASE_URL", "https://env-relay.invalid/v1")
    assert _bootstrap.recover_codex_base_url() == "https://env-relay.invalid/v1"

    # seed_initial_credentials & build_default_engines
    cfg = make_test_config(tmp_path)
    cfg_with_claude = config.Config(
        **{
            **{f: getattr(cfg, f) for f in cfg.__dataclass_fields__},
            "claude_base_url": "https://claude.invalid",
            "claude_api_key": "sk-ant-seed-123456",
        }
    )
    monkeypatch.setenv("CODEX_TG_API_KEY", "sk-codex-seed-123456")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "bearer-token-123")
    creds = Credentials(tmp_path / "data" / "credentials.json")
    _bootstrap.seed_initial_credentials(cfg_with_claude, creds)
    assert creds.get("codex")["base_url"] == "https://env-relay.invalid/v1"
    assert creds.get("claude")["auth"] == "bearer"

    with UnifiedStorage(cfg.database_path) as storage:
        engines = _bootstrap.build_default_engines(
            cfg_with_claude, creds, storage.goals, default_cwd=str(tmp_path)
        )
        assert [e.engine_id for e in engines] == ["codex", "claude"]

        # cleanup_expired_uploads: missing dir -> 0; keeps protected & recent, removes expired
        assert _bootstrap.cleanup_expired_uploads(cfg, storage) == 0
        old_dir = cfg.upload_dir / "2002" / "20200101"
        old_dir.mkdir(parents=True)
        expired_file = old_dir / "old.txt"
        expired_file.write_text("old", encoding="utf-8")
        protected_file = cfg.upload_dir / "2002" / "keep.txt"
        protected_file.write_text("protected", encoding="utf-8")
        recent_file = cfg.upload_dir / "2002" / "recent.txt"
        recent_file.write_text("recent", encoding="utf-8")

        now_ts = time.time()
        old_ts = now_ts - 30 * 86400
        os.utime(expired_file, (old_ts, old_ts))
        os.utime(protected_file, (old_ts, old_ts))

        storage.sessions.ensure_chat(1001, 2002)
        storage.tasks.enqueue(
            user_id=1001,
            chat_id=2002,
            thread_id="thr-1",
            text="keep attachment",
            attachments=[{"path": str(protected_file), "kind": "document", "name": "keep.txt"}],
            cwd=str(tmp_path),
            engine="codex",
            workspace_key="dm:2002:/tmp",
        )
        removed = _bootstrap.cleanup_expired_uploads(cfg, storage, now=now_ts)
        assert removed == 1
        assert not expired_file.exists()
        assert protected_file.exists()
        assert recent_file.exists()

        # download_message_attachment: photo, image doc, video, audio, none, oversized
        tg = FakeTelegram()
        tg.download_payloads["p1"] = b"jpg"
        tg.download_payloads["d1"] = b"png"
        tg.download_payloads["v1"] = b"mp4"
        tg.download_payloads["a1"] = b"mp3"

        assert await _bootstrap.download_message_attachment(cfg, storage, tg, {"text": "plain"}) == []
        photo_atts = await _bootstrap.download_message_attachment(
            cfg, storage, tg, {"chat": {"id": 2002}, "photo": [{"file_id": "p0"}, {"file_id": "p1", "file_size": 3}]}
        )
        assert photo_atts[0]["kind"] == "image" and photo_atts[0]["mime_type"] == "image/jpeg"

        img_doc = await _bootstrap.download_message_attachment(
            cfg, storage, tg, {"document": {"file_id": "d1", "file_name": "pic.png", "mime_type": "image/png"}}
        )
        assert img_doc[0]["kind"] == "image"

        vid = await _bootstrap.download_message_attachment(
            cfg, storage, tg, {"video": {"file_id": "v1", "file_name": "clip.mp4"}}
        )
        assert vid[0]["mime_type"] == "video/mp4"

        aud = await _bootstrap.download_message_attachment(
            cfg, storage, tg, {"audio": {"file_id": "a1"}}
        )
        assert aud[0]["mime_type"] == "audio/mpeg"

        with pytest.raises(TelegramError, match="文件超过限制"):
            await _bootstrap.download_message_attachment(
                cfg, storage, tg, {"document": {"file_id": "big", "file_size": cfg.max_upload_bytes + 1}}
            )

        # run_update_status_monitor announces finished update once
        sent_msgs: list[tuple[int, str]] = []
        stop_ev = asyncio.Event()

        class _DummyRouterCtx:
            def update_status(self) -> dict[str, Any]:
                return {"id": "upd-42", "state": "SUCCESS", "detail": "Upgraded to 3.0.1 synthetic-update-secret", "notified": False}

            async def send(self, chat_id: int, text: str) -> None:
                sent_msgs.append((chat_id, text))
                stop_ev.set()

        from codex_tg.ui.formatters import Sanitizer

        class _DummyGateway:
            config = cfg
            sanitize = Sanitizer(static_secrets=["synthetic-update-secret"]).sanitize
            stop_event = stop_ev
            router_ctx = _DummyRouterCtx()

        dummy = _DummyGateway()
        dummy.storage = storage  # type: ignore[attr-defined]
        await _bootstrap.run_update_status_monitor(dummy)
        assert sent_msgs == [(cfg.allowed_chat_id, "Upgraded to 3.0.1 [REDACTED]")]
        assert storage.db.get_meta("announced_update_id") == "upd-42"


def test_config_from_env_and_engine_lazy_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="missing required environment variable"):
        config.required("TELEGRAM_BOT_TOKEN")

    ver_file = tmp_path / "VERSION"
    ver_file.write_text("3.0.0\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_TG_VERSION_FILE", str(ver_file))
    assert config.version_from_release_file("fallback") == "3.0.0"
    monkeypatch.setenv("CODEX_TG_VERSION_FILE", str(tmp_path / "missing"))
    assert config.version_from_release_file("fallback") == "fallback"

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tok")
    monkeypatch.setenv("ALLOWED_USER_ID", "1001")
    monkeypatch.setenv("ALLOWED_CHAT_ID", "2002")
    monkeypatch.setenv("CODEX_TG_RELEASE_BASE_URL", "https://rel.invalid/")
    monkeypatch.setenv("CODEX_TG_CODEX_PROMPT_ENABLED", "1")
    monkeypatch.delenv("CODEX_TG_VERSION", raising=False)
    monkeypatch.delenv("CODEX_TG_RELEASE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("CODEX_TG_CONFIG_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("CODEX_TG_MODEL", raising=False)
    monkeypatch.delenv("CODEX_TG_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("CODEX_TG_PLAN_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_MODEL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_EFFORT", raising=False)
    loaded = config.Config.from_env()
    assert loaded.allowed_user_id == 1001
    assert loaded.model == "default"
    assert loaded.reasoning_effort == "medium"
    assert loaded.plan_reasoning_effort == "medium"
    assert loaded.claude_model == "sonnet"
    assert loaded.claude_effort == "high"
    assert loaded.release_base_url == "https://rel.invalid"
    assert loaded.codex_prompt_enabled is True
    assert loaded.version == "4.0.0"
    assert loaded.release_public_key_path == Path("/etc/codex-tg-release.pub")
    assert loaded.config_public_key_path == Path("/etc/codex-tg-config.pub")

    # Explicit effort without plan effort inherits effort; empty env strings fall back to authoritative defaults
    monkeypatch.setenv("CODEX_TG_REASONING_EFFORT", "medium")
    loaded_eff = config.Config.from_env()
    assert loaded_eff.reasoning_effort == "medium"
    assert loaded_eff.plan_reasoning_effort == "medium"
    monkeypatch.setenv("CODEX_TG_MODEL", "   ")
    monkeypatch.setenv("CODEX_TG_REASONING_EFFORT", "")
    monkeypatch.setenv("CODEX_TG_PLAN_REASONING_EFFORT", "  ")
    monkeypatch.setenv("CLAUDE_CODE_MODEL", "")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT", "")
    loaded_blank = config.Config.from_env()
    assert loaded_blank.model == "default"
    assert loaded_blank.reasoning_effort == "medium"
    assert loaded_blank.plan_reasoning_effort == "medium"
    assert loaded_blank.claude_model == "sonnet"
    assert loaded_blank.claude_effort == "high"

    # Explicit CODEX_TG_CONFIG_PUBLIC_KEY override
    custom_cfg_pub = tmp_path / "custom-config.pub"
    monkeypatch.setenv("CODEX_TG_CONFIG_PUBLIC_KEY", str(custom_cfg_pub))
    assert config.Config.from_env().config_public_key_path == custom_cfg_pub

    # Empty / whitespace-only key env vars safely fall back to production defaults
    monkeypatch.setenv("CODEX_TG_CONFIG_PUBLIC_KEY", "   ")
    monkeypatch.setenv("CODEX_TG_RELEASE_PUBLIC_KEY", "")
    fallback_loaded = config.Config.from_env()
    assert fallback_loaded.config_public_key_path == Path("/etc/codex-tg-config.pub")
    assert fallback_loaded.release_public_key_path == Path("/etc/codex-tg-release.pub")

    # Backward-compatible Config(...) construction without config_public_key_path
    compat_cfg = config.Config(
        telegram_token="123:tok",
        allowed_user_id=1001,
        allowed_chat_id=2002,
        model="gpt-6.2-sol",
        reasoning_effort="high",
        plan_reasoning_effort="high",
        release_base_url="https://rel.invalid",
        release_public_key_path=tmp_path / "rel.pub",
        database_path=tmp_path / "gw.db",
        upload_dir=tmp_path / "up",
        log_dir=tmp_path / "logs",
        health_port=0,
        version="3.0.2",
        max_upload_bytes=1024,
        upload_retention_days=7,
    )
    assert compat_cfg.config_public_key_path == Path("/etc/codex-tg-config.pub")

    # engine/__init__.py lazy exports
    assert engine_pkg.CodexEngine.__name__ == "CodexEngine"
    assert engine_pkg.ClaudeEngine.__name__ == "ClaudeEngine"
    with pytest.raises(AttributeError):
        _ = engine_pkg.NonExistentEngine  # type: ignore[attr-defined]
