"""Synthetic, offline regression tests for credentials and service-account migration."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from codex_tg.credentials import Credentials, endpoint_ready, official_base_url
from codex_tg.models import ModelCatalog, ModelDiscoveryError
from codex_tg.updater import config_init, migrate_helper
from codex_tg.updater.models import UpdaterPaths


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UpdaterPaths:
    paths = UpdaterPaths(root=tmp_path / "app", codex_home=tmp_path / "home", env_file=tmp_path / "staged.env")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(paths.codex_home))
    monkeypatch.delenv("CODEX_TG_EXECUTION_MODE", raising=False)
    paths.data_dir.mkdir(parents=True)
    paths.codex_home.mkdir()
    return paths


def claim(**kwargs: Any) -> dict[str, Any]:
    return {
        "telegram_bot_token": "fixture-bot", "allowed_user_id": 21, "allowed_chat_id": 21,
        "gateway_version": "4.0.0", "release_base_url": "", "codex_auth_mode": "unconfigured",
        "claude_auth_mode": "unconfigured", **kwargs,
    }


def migrate(paths: UpdaterPaths) -> dict[str, Any]:
    return migrate_helper.migrate_configurations(
        root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file, target_version="4.0.0",
        config_public_key=paths.root / "config.pub",
    )


@pytest.mark.parametrize(("engine", "auth"), [("codex", "api_key"), ("claude", "api_key"), ("claude", "bearer")])
@pytest.mark.parametrize("base", ["", "  ", None])
def test_legacy_unbound_revisions_never_acquire_an_origin(paths: UpdaterPaths, engine: str, auth: str, base: str | None) -> None:
    record = {"engine": engine, "api_key": "fixture-unbound", "auth": auth}
    if base is not None:
        record["base_url"] = base
    versions = {"active-id": record, "queued-id": {k: v for k, v in record.items() if k != "auth"}}
    original = json.dumps({"active": {engine: "active-id"}, "versions": versions}, indent=4).encode()
    paths.credentials_path.write_bytes(original)
    vault = Credentials(paths.credentials_path)
    assert not endpoint_ready(record)
    assert vault.current_ref(engine) == "active-id" and vault.get(engine) == {}
    assert vault.get(engine, "queued-id") == {}
    assert "fixture-unbound" in vault.secrets()
    config_init.initialize_configurations(claim(), paths=paths, env={})
    assert paths.credentials_path.read_bytes() == original
    # Deliberately creating a new official key is the only implicit URL selection here.
    new_id = vault.save(engine, "", "fixture-new")
    reloaded = Credentials(paths.credentials_path)
    assert reloaded.get(engine, new_id)["base_url"] == official_base_url(engine)
    for revision, original_record in versions.items():
        assert reloaded.get(engine, revision) == {}
        assert reloaded.data["versions"][revision] == original_record


@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_catalog_declines_a_raw_unbound_revision(engine: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreachable(*args: object) -> None:
        pytest.fail("model discovery attempted with an unbound key")

    monkeypatch.setattr(ModelCatalog, "_fetch", unreachable)
    with pytest.raises(ModelDiscoveryError):
        await ModelCatalog().options(engine, {"engine": engine, "api_key": "synthetic", "base_url": ""})


def test_unconfigured_initialization_creates_reusable_empty_state(paths: UpdaterPaths) -> None:
    config_init.initialize_configurations(claim(), paths=paths, env={}, write_state=False)
    assert not paths.credentials_path.exists()
    config_init.initialize_configurations(claim(), paths=paths, env={})
    assert json.loads(paths.credentials_path.read_bytes()) == {"active": {}, "versions": {}}
    if os.name == "posix":
        assert stat.S_IMODE(paths.credentials_path.stat().st_mode) == 0o600
    assert paths.database_path.is_file()
    assert tomlkit.loads((paths.codex_home / "config.toml").read_text("utf-8"))["sandbox_mode"] == "workspace-write"
    before = paths.credentials_path.stat().st_ino
    config_init.initialize_configurations(claim(), paths=paths, env={})
    assert paths.credentials_path.stat().st_ino == before


@pytest.mark.parametrize("malformed", [b"", b"{", b"[]", b"{}", b'{"active":{},"versions":null}',
    b'{"active":{},"versions":{},"versions":{}}', b'{"active":[],"versions":{}}'])
def test_damaged_vault_stops_before_writing_any_state(paths: UpdaterPaths, malformed: bytes) -> None:
    paths.credentials_path.write_bytes(malformed)
    paths.env_file.write_bytes(b"PREVIOUS=kept\n")
    with pytest.raises(ValueError):
        config_init.initialize_configurations(claim(), paths=paths, env={})
    assert paths.env_file.read_bytes() == b"PREVIOUS=kept\n"
    assert paths.credentials_path.read_bytes() == malformed
    assert not paths.claude_settings_path.exists() and not paths.database_path.exists()


@pytest.mark.parametrize(("locale", "snippet"), [("zh_CN.UTF-8", "配置"), ("en", "configuration"), ("xx", "configuration")])
def test_localized_help_and_redacted_arguments(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                                               locale: str, snippet: str) -> None:
    monkeypatch.setenv("CODEX_TG_LANGUAGE", locale)
    with pytest.raises(SystemExit) as result:
        config_init.main(["--help"])
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    assert snippet in help_text.lower() and "--skip-state" in help_text and "--claim" in help_text
    assert ("Show this help" in help_text) == (locale != "zh_CN.UTF-8")
    with pytest.raises(SystemExit) as result:
        config_init.main(["--claim", "x", "--unknown", "fixture-sensitive-value"])
    assert result.value.code == 2 and "fixture-sensitive-value" not in capsys.readouterr().err


@pytest.mark.parametrize(("engine", "bad"), [
    ("codex", 'sandbox_mode="read-only"\nprivate="fixture-private"\nbroken=['),
    ("codex", 'sandbox_mode="unknown"'), ("codex", 'default_permissions="locked-down"'),
    ("codex", 'profile="missing"'), ("claude", '{"permissions":{"deny":["Read"]},'),
    ("claude", '{"permissions":{"deny":["Read"]},"permissions":{}}'),
    ("claude", '{"permissions":{"deny":"Read"}}'), ("claude", '[]'), ("claude", ''),
])
@pytest.mark.parametrize("action", ["deploy", "migrate", "stage"])
def test_unknown_permissions_fail_before_replacement(paths: UpdaterPaths, engine: str, bad: str, action: str) -> None:
    paths.env_file.write_bytes(b"PREVIOUS=unchanged\n")
    paths.claude_settings_path.parent.mkdir()
    files = {"codex": paths.codex_home / "config.toml", "claude": paths.claude_settings_path}
    files["codex"].write_bytes(b'sandbox_mode="read-only"\n')
    files["claude"].write_bytes(b'{"permissions":{"deny":["Edit"]}}')
    root_codex = paths.root / "legacy-config.toml"
    root_codex.write_bytes(b'sandbox_mode="read-only"\n')
    target = root_codex if engine == "codex" and action == "stage" else files[engine]
    target.write_bytes(bad.encode())
    before = {file: file.read_bytes() for file in (*files.values(), paths.env_file, root_codex)}
    with pytest.raises(ValueError) as err:
        if action == "stage":
            migrate_helper.stage_legacy_restrictions(paths=paths, root_codex=root_codex)
        elif action == "deploy":
            config_init.initialize_configurations(claim(), paths=paths, env={})
        else:
            migrate(paths)
    assert "fixture-private" not in str(err.value)
    assert all(file.read_bytes() == data for file, data in before.items())
    assert not paths.credentials_path.exists() and not paths.database_path.exists()


@pytest.mark.parametrize("action", ["deploy", "migrate", "upgrade"])
@pytest.mark.parametrize(("root_policy", "service_policy"), [
    ('sandbox_mode="read-only"', 'sandbox_mode="workspace-write"'),
    ('sandbox_mode="danger-full-access"', 'default_permissions=":read-only"'),
    ('profile="locked"\n[profiles.locked]\nsandbox_mode="read-only"', ''),
])
def test_root_configuration_is_never_transferred(paths: UpdaterPaths, action: str, root_policy: str, service_policy: str) -> None:
    root_codex = paths.root / "legacy-config.toml"
    root_doc = ('# fixture-private-root\nmodel="fixture-private-model"\n' + root_policy + '\n'
                '[mcp_servers.personal]\ncommand="fixture-private-root"\n'
                '[model_providers.codex_tg]\nbase_url="https://fixture-private-root.invalid"\n'
                '[shell_environment_policy.set]\nHTTP_PROXY="fixture-private-root"\n').encode()
    root_codex.write_bytes(root_doc)
    codex = paths.codex_home / "config.toml"
    codex.write_text(service_policy + '\n[mcp_servers.extra]\ncommand="fixture-private-mcp"\n'
                     '[agents.review]\nconfig_file="fixture-private-agent"\n', encoding="utf-8")
    paths.claude_settings_path.parent.mkdir()
    paths.claude_settings_path.write_bytes(json.dumps({
        "permissions": {"defaultMode": "plan", "deny": ["Read(./private)"], "ask": ["Write(./logs)"], "allow": ["Bash"]},
        "hooks": {"SessionStart": ["fixture-private-hook"]}, "apiKeyHelper": "fixture-private-helper",
        "env": {"HTTPS_PROXY": "fixture-private-proxy"}, "mcpServers": {"a": {"command": "fixture-private-server"}},
        "modelSettings": {"sonnet": {"effortLevel": "high", "env": {"SECRET": "fixture-private-nested"}}},
    }).encode())
    paths.env_file.write_bytes(b'HTTPS_PROXY="fixture-private-proxy"\nCODEX_TG_EXECUTION_MODE=full\n')
    migrate_helper.stage_legacy_restrictions(paths=paths, root_codex=root_codex)
    if action == "deploy":
        config_init.initialize_configurations(claim(codex_config_template='sandbox_mode="workspace-write"',
            claude_config_template='{"permissions":{"defaultMode":"dontAsk"}}'), paths=paths, env={})
    else:
        migrate(paths)
    assert root_codex.read_bytes() == root_doc
    assert not (paths.data_dir / "permission-backups").exists()
    for file in (codex, paths.claude_settings_path, paths.env_file):
        assert b"fixture-private" not in file.read_bytes()
    doc = tomlkit.loads(codex.read_text("utf-8"))
    assert doc["sandbox_mode"] == "read-only" and doc["approval_policy"] == "never"
    assert "mcp_servers" not in doc and "profiles" not in doc
    settings = json.loads(paths.claude_settings_path.read_bytes())
    assert settings["permissions"] == {"defaultMode": "dontAsk", "ask": ["Write(./logs)"],
        "deny": ["Read(./private)", "Edit", "Write", "NotebookEdit"]}
    assert all(key not in settings for key in ("hooks", "env", "mcpServers", "apiKeyHelper"))
    assert migrate_helper.parse_env_file(paths.env_file).get("CODEX_TG_EXECUTION_MODE", "workspace") == "workspace"


@pytest.mark.parametrize("claude_key", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_legacy_env_never_turns_unbound_keys_into_new_official_credentials(paths: UpdaterPaths, claude_key: str) -> None:
    original = (f'CODEX_TG_AUTH=api_key\nCODEX_TG_API_KEY="synthetic-old-codex"\n{claude_key}="synthetic-old-claude"\n'
                'CODEX_TG_BASE_URL=" "\nANTHROPIC_BASE_URL=""\nCODEX_TG_BOT_LANGUAGE=zh-CN\n'
                'ANTHROPIC_CUSTOM_HEADERS="fixture-header"\nMY_PROXY="fixture-proxy"\nBASH_ENV=fixture-process\n').encode()
    paths.env_file.write_bytes(original)
    summary = migrate(paths)
    assert summary["requires_endpoint_confirmation"]
    assert next((paths.root / "backups").glob("staged.env.before-workspace-*")).read_bytes() == original
    values = migrate_helper.parse_env_file(paths.env_file)
    assert values["CODEX_TG_BOT_LANGUAGE"] == "zh-CN"
    assert values["CODEX_TG_UNBOUND_API_KEY"] == values["CODEX_TG_UNBOUND_CLAUDE_KEY"] == "1"
    assert not {claude_key, "CODEX_TG_API_KEY", "CODEX_TG_BASE_URL", "ANTHROPIC_BASE_URL", "MY_PROXY",
                "ANTHROPIC_CUSTOM_HEADERS", "BASH_ENV"}.intersection(values)
    for secret in ("synthetic-old-codex", "synthetic-old-claude", "fixture-proxy", "fixture-header", "fixture-process"):
        assert secret not in json.dumps(summary) + paths.env_file.read_text("utf-8")


def test_invalid_active_vault_never_combines_with_env_or_template(paths: UpdaterPaths) -> None:
    entries = {engine: {"engine": engine, "base_url": "", "api_key": f"synthetic-{engine}"} for engine in ("codex", "claude")}
    vault = json.dumps({"active": {engine: engine for engine in entries}, "versions": entries}, indent=2).encode()
    paths.credentials_path.write_bytes(vault)
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'[model_providers.codex_tg]\nbase_url="https://template.invalid"\n')
    paths.env_file.write_bytes(b'CODEX_TG_BASE_URL="https://other.invalid"\nCODEX_TG_API_KEY="synthetic-codex"\n'
                               b'ANTHROPIC_API_KEY="synthetic-claude"\nANTHROPIC_BASE_URL="https://other.invalid"\n')
    summary = migrate(paths)
    env = migrate_helper.parse_env_file(paths.env_file)
    assert summary["requires_endpoint_confirmation"] and summary["codex"]["base_url_source"] == "unbound"
    assert "base_url" not in tomlkit.loads(codex.read_text("utf-8"))["model_providers"]["codex_tg"]
    assert not {"CODEX_TG_API_KEY", "CODEX_TG_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"}.intersection(env)
    assert paths.credentials_path.read_bytes() == vault
    assert not any(Credentials(paths.credentials_path).get(engine) for engine in entries)


def test_unconfigured_creation_never_replaces_a_concurrent_vault(paths: UpdaterPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    original = b'{"active":{},"versions":{},"fixture":"concurrent"}'
    link = os.link

    def race(src: str, dst: Path) -> None:
        dst.write_bytes(original)
        link(src, dst)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(FileExistsError):
        config_init.initialize_configurations(claim(), paths=paths, env={})
    assert paths.credentials_path.read_bytes() == original


def test_legacy_stage_absent_root_keeps_named_read_only_and_denies(paths: UpdaterPaths) -> None:
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'default_permissions=":read-only"\n')
    paths.claude_settings_path.parent.mkdir()
    paths.claude_settings_path.write_bytes(b'{"permissions":{"deny":["Read(./private)"]}}')
    migrate_helper.stage_legacy_restrictions(paths=paths, root_codex=paths.root / "missing.toml")
    config_init.initialize_configurations(claim(claude_config_template='{"permissions":{"deny":["Bash","Read(./private)"]}}',
        codex_config_template='sandbox_mode="danger-full-access"'), paths=paths, env={})
    assert tomlkit.loads(codex.read_text("utf-8"))["sandbox_mode"] == "read-only"
    assert json.loads(paths.claude_settings_path.read_bytes())["permissions"]["deny"] == ["Read(./private)", "Bash"]


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_unknown_historical_key_cannot_be_reseeded_as_official(paths: UpdaterPaths, engine: str) -> None:
    vault = {"active": {}, "versions": {"queued": {"engine": engine, "base_url": "", "api_key": "fixture-prior"}}}
    original = json.dumps(vault, indent=2).encode()
    paths.credentials_path.write_bytes(original)
    paths.env_file.write_bytes(b"PRESERVE=1\n")
    with pytest.raises(ValueError, match="unknown destination"):
        Credentials(paths.credentials_path).save(engine, "", "fixture-prior")
    params = {engine + "_auth_mode": "official", "api_key" if engine == "codex" else "claude_api_key": "fixture-prior"}
    with pytest.raises(ValueError, match="unknown destination"):
        config_init.initialize_configurations(claim(**params), paths=paths, env={})
    assert paths.credentials_path.read_bytes() == original and paths.env_file.read_bytes() == b"PRESERVE=1\n"
    assert not (paths.codex_home / "config.toml").exists()


def test_legacy_dotenv_stays_in_private_backup_and_missing_vault_is_created(paths: UpdaterPaths) -> None:
    raw = b'HTTPS_PROXY="fixture-private"\nANTHROPIC_AUTH_TOKEN=fixture-private\nCODEX_TG_API_KEY=fixture-private\n'
    old_dotenv = paths.codex_home / ".env"
    old_dotenv.write_bytes(raw)
    paths.env_file.write_bytes(b"CODEX_TG_AUTH=api_key\n")
    assert migrate(paths)["dotenv_written"]
    assert old_dotenv.read_bytes() == b""
    backup = next((paths.root / "backups").glob(".env.before-workspace-*"))
    assert backup.read_bytes() == raw and not (paths.data_dir / "permission-backups").exists()
    assert json.loads(paths.credentials_path.read_bytes()) == {"active": {}, "versions": {}}
    assert not migrate(paths)["dotenv_written"] and backup.read_bytes() == raw


@pytest.mark.parametrize("action", ["initialize", "migrate"])
def test_keep_discarded_private_configuration_outside_service_state(paths: UpdaterPaths, action: str) -> None:
    codex = paths.codex_home / "config.toml"
    original = b'sandbox_mode="read-only"\n[mcp_servers.personal]\ncommand="private-command"\n'
    codex.write_bytes(original)
    claude = paths.claude_settings_path
    claude.parent.mkdir()
    raw = b'{"permissions":{"deny":["Read"]},"hooks":{"PreToolUse":["private-hook"]}}'
    claude.write_bytes(raw)
    paths.env_file.write_bytes(b"CODEX_TG_AUTH=api_key\n")
    if action == "initialize":
        result = config_init.initialize_configurations(claim(), paths=paths, env={})
    else:
        result = migrate(paths)
    assert not result["requires_full_access_confirmation"]
    assert next((paths.root / "backups").glob("config.toml.before-workspace-*")).read_bytes() == original
    assert next((paths.root / "backups").glob("settings.json.before-workspace-*")).read_bytes() == raw
    assert not (paths.data_dir / "permission-backups").exists()
    assert b"private-command" not in codex.read_bytes() and b"private-hook" not in claude.read_bytes()
    assert tomlkit.loads(codex.read_text("utf-8"))["sandbox_mode"] == "read-only"
    assert json.loads(claude.read_bytes())["permissions"]["deny"] == ["Read"]


def test_same_key_must_not_cross_deployment_origins(paths: UpdaterPaths) -> None:
    params = claim(codex_auth_mode="custom", claude_auth_mode="custom", api_key="fixture-duplicate",
                   claude_api_key="fixture-duplicate", base_url="https://one.invalid", claude_base_url="https://two.invalid")
    with pytest.raises(ValueError, match="different key"):
        config_init.initialize_configurations(params, paths=paths, env={})
    assert not paths.credentials_path.exists() and not paths.env_file.exists()
    params["claude_base_url"] = params["base_url"]
    config_init.initialize_configurations(params, paths=paths, env={})
    vault = Credentials(paths.credentials_path)
    assert vault.get("claude")["base_url"] == vault.get("codex")["base_url"] == params["base_url"]
    with pytest.raises(ValueError, match="destination"):
        vault.save("claude", "https://two.invalid", "fixture-duplicate")
