from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from _commander_doubles import FakeEngine, FakeModelCatalog, FakeTelegram, make_callback, make_message, make_test_config

from codex_tg.app import Gateway
from codex_tg.i18n import locale_scope
from codex_tg.model_capabilities import ModelCapabilities
from codex_tg.models import ModelCatalog, ProviderModel


def test_capabilities_do_not_guess_from_missing_or_malformed_fields() -> None:
    unknown = ModelCapabilities.from_catalog({
        "context_window": True, "context_length": -1, "max_input_tokens": 0,
        "capabilities": {"tools": "true"}, "input_modalities": [{}], "output_modalities": ["text"],
    })
    assert unknown == ModelCapabilities()
    assert unknown.summary().count("未知") == 4
    caps = ModelCapabilities.from_catalog({
        "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]},
        "capabilities": {"supports_image_generation": False},
        "supported_parameters": ["tools"], "max_input_tokens": 9216,
    })
    assert caps == ModelCapabilities(max_input_tokens=9216, image_input=False, image_generation=False, tools=True)
    assert "上下文 未知 · 最大输入 9,216" in caps.summary()


def test_unknown_capabilities_are_localized_without_guessing() -> None:
    caps = ModelCapabilities.from_catalog({"input_modalities": ["unknown"], "context_length": "1000000"})
    assert caps.image_input is None and caps.context_window is None
    with locale_scope("en"):
        assert caps.summary().count("Unknown") == 4
        assert "Context 4,096" in ModelCapabilities(context_window=4096, image_generation=True).summary()
    with locale_scope("zh-CN"):
        assert caps.summary().count("未知") == 4


def test_incomplete_modality_list_does_not_rule_out_image_input() -> None:
    assert ModelCapabilities.from_catalog({"input_modalities": ["text", {}]}).image_input is None
    assert ModelCapabilities.from_catalog({"input_modalities": [None, "image"]}).image_input is True
    assert ModelCapabilities.from_catalog({"input_modalities": ["text"]}).image_input is False


@pytest.mark.asyncio
async def test_native_model_slug_and_protocol_filtering() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, json={"models": [
            {"slug": "model-a", "context_window": 10000, "input_modalities": ["text", "image"]},
            {"id": "model-b", "supported_endpoint_types": [{}, "messages"]},
            {"id": "model-a"},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        models = await ModelCatalog._pages(client, "https://relay.invalid/v1/models", {}, "codex")
    assert models == [ProviderModel("model-a", "model-a", ModelCapabilities(context_window=10000, image_input=True))]


@pytest.mark.asyncio
async def test_tg_model_panel_shows_declarations_and_rejects_stale_buttons(tmp_path: Path) -> None:
    tg = FakeTelegram()
    model = ProviderModel("model-a", "Model A", ModelCapabilities(context_window=10000, tools=True))
    gw = Gateway(
        make_test_config(tmp_path), engines=[FakeEngine("codex", display_name="Codex")],
        telegram=tg, model_catalog=FakeModelCatalog({"codex": [model]}), default_cwd=str(tmp_path),
    )
    gw.credentials.save("codex", "https://old.invalid/v1", "fake-test-key")
    try:
        await gw.start()
        await gw.handle_message(make_message("/settings", message_id=1))
        mid = tg.keyboards[-1]["message_id"]
        await gw.handle_callback(make_callback("cfg:model", message_id=mid))
        assert "上下文 10,000" in tg.edits[-1]["text"]
        assert "生图 未知 · 工具 支持" in tg.edits[-1]["text"]
        button = tg.edits[-1]["keyboard"][0][0]["callback_data"]
        gw.credentials.save("codex", "https://new.invalid/v1", "fake-new-key")
        await gw.handle_callback(make_callback(button, message_id=mid))
        assert "中转站已变更" in tg.answers[-1]["text"]
    finally:
        await gw.close()
