"""Check relay changes against both installer and SDK configuration paths."""
from __future__ import annotations

from pathlib import Path

import pytest
import tomlkit

from codex_tg.config_defaults import CodexTemplateOptions, render_codex_config
from codex_tg.engine._codex_runtime import CodexEngineConfig
from codex_tg.engine._codex_sdk import build_sdk_config
from codex_tg.updater.config_init import render_and_merge_codex_config


@pytest.mark.parametrize(
    ("base", "catalog", "preserve"),
    [
        ("https://relay.invalid/v1/", "https://RELAY.invalid:443/native/catalog", True),
        ("https://relay.invalid/v1", "https://other.invalid/catalog", False),
        ("https://relay.invalid/v1", "https://relay.invalid:8443/catalog", False),
        ("https://relay.invalid/v1", "http://relay.invalid/catalog", False),
        ("https://relay.invalid/v1", "https://user@relay.invalid/catalog", False),
        ("https://relay.invalid/v1", "https://relay.invalid/catalog?key=opaque", False),
        ("https://relay.invalid/new/v1", "https://relay.invalid/native/catalog", False),
        ("https://new.invalid/v1", "https://relay.invalid/native/catalog", False),
    ],
)
def test_catalog_stays_bound_to_configured_relay(tmp_path: Path, base: str, catalog: str, preserve: bool) -> None:
    template = render_codex_config(CodexTemplateOptions(base_url="https://relay.invalid/v1"))
    template += f'model_catalog_url = "{catalog}"\n'
    installed = render_and_merge_codex_config({"base_url": base, "codex_config_template": template})
    provider = tomlkit.parse(installed).unwrap()["model_providers"]["codex_tg"]
    assert provider.get("model_catalog_url") == (catalog if preserve else None)

    (tmp_path / "config.toml").write_text(template, encoding="utf-8")
    config = CodexEngineConfig(codex_home=tmp_path, endpoint_base_url=base, endpoint_api_key="fake-key")
    sdk = build_sdk_config(config)
    overrides = tomlkit.parse("\n".join(sdk.config_overrides)).unwrap()
    active = config.active_provider_id
    assert overrides["model_providers"][active].get("model_catalog_url") == (catalog if preserve else None)
    assert (active == "codex_tg") is preserve
    assert "fake-key" not in str(sdk.config_overrides)


@pytest.mark.parametrize("setting", [
    'http_headers = { x-openai-actor-authorization = "true" }',
    'env_http_headers = { x-tenant = "TENANT_KEY" }',
    'experimental_bearer_token = "old-token"',
    'query_params = { tenant = "old-tenant" }',
])
def test_changing_provider_discards_previous_relay_request_settings(tmp_path: Path, setting: str) -> None:
    template = render_codex_config(CodexTemplateOptions(base_url="https://old.invalid/v1"))
    template += setting + "\n"
    template += '[model_providers.codex_tg_runtime]\nname = "Existing"\nbase_url = "https://stale.invalid/v1"\n'
    template += 'model_catalog_url = "https://stale.invalid/catalog"\n'
    base = "https://new.invalid/v1"
    installed = render_and_merge_codex_config({"base_url": base, "codex_config_template": template})
    provider = tomlkit.parse(installed).unwrap()["model_providers"]["codex_tg"]
    assert setting.split()[0] not in provider
    assert "model_catalog_url" not in provider

    (tmp_path / "config.toml").write_text(template, encoding="utf-8")
    config = CodexEngineConfig(codex_home=tmp_path, endpoint_base_url=base, endpoint_api_key="fake-key")
    sdk = build_sdk_config(config)
    overrides = tomlkit.parse("\n".join(sdk.config_overrides)).unwrap()
    active = config.active_provider_id
    assert active not in tomlkit.parse(template).unwrap()["model_providers"]
    assert overrides["model_provider"] == active
    assert overrides["model_providers"][active]["base_url"] == base
    assert "model_catalog_url" not in overrides["model_providers"][active]


def test_sdk_pins_model_discovery_to_thread_provider(tmp_path: Path) -> None:
    template = render_codex_config(CodexTemplateOptions(provider_id="other"))
    (tmp_path / "config.toml").write_text(template, encoding="utf-8")
    config = CodexEngineConfig(
        codex_home=tmp_path, endpoint_base_url="https://new.invalid/v1", endpoint_api_key="fake-key",
    )
    sdk = build_sdk_config(config)
    assert f'model_provider="{config.active_provider_id}"' in sdk.config_overrides
