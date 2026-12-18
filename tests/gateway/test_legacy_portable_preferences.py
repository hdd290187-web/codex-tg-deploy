"""Offline v3.2 → service-account migration and redeploy regressions."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from codex_tg.config import Config
from codex_tg.config_defaults import (
    render_claude_settings,
    render_codex_config,
    validate_claude_settings,
    validate_codex_config,
)
from codex_tg.updater import config_init, deployment, migrate_helper, recovery
from codex_tg.updater.models import UpdaterPaths

_OWNER = "TELEGRAM_BOT_TOKEN=101:fixture\nALLOWED_USER_ID=101\nALLOWED_CHAT_ID=101\nCODEX_TG_VERSION=3.2.0\n"
_LIMITS = 'CODEX_TG_UPLOAD_RETENTION_DAYS="30"\nCODEX_TG_MAX_UPLOAD_BYTES="5242880"\nCODEX_TG_HEALTH_PORT=17655\n'


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UpdaterPaths:
    paths = UpdaterPaths(
        root=tmp_path / "app", codex_home=tmp_path / "home", env_file=tmp_path / "host.env",
        config_public_key=tmp_path / "config.pub", release_public_key=tmp_path / "release.pub",
        service_unit=tmp_path / "units/gateway.service", update_unit=tmp_path / "units/update.service",
        updater_bin=tmp_path / "bin/updater", cli_wrapper=tmp_path / "bin/wrapper",
    )
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(paths.codex_home))
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("CODEX_TG_VERSION_FILE", str(tmp_path / "VERSION"))
    for key in ("CODEX_TG_EXECUTION_MODE", "CODEX_TG_AUTH", "CODEX_TG_API_KEY", "CODEX_TG_BASE_URL",
                "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CODEX_TG_MAX_UPLOAD_BYTES",
                "CODEX_TG_TELEGRAM_API_BASE", "CODEX_TG_ALLOW_INSECURE_TEST_URLS"):
        monkeypatch.delenv(key, raising=False)
    paths.codex_home.mkdir()
    paths.claude_settings_path.parent.mkdir(parents=True)
    return paths


def claim(**options: Any) -> dict[str, Any]:
    return {"telegram_bot_token": "101:fixture", "allowed_user_id": 101, "allowed_chat_id": 101,
            "gateway_version": "4.0.0", "release_base_url": "", **options}


def upgrade(paths: UpdaterPaths, entry: str, target: Path, **options: Any) -> None:
    if entry == "deploy":
        config_init.initialize_configurations(claim(**options), paths=paths, target_env=target, env={})
    else:
        migrate_helper.migrate_configurations(
            root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file, env_output=target,
            target_version="4.0.0", config_public_key=paths.config_public_key,
        )


@pytest.mark.parametrize("entry", ["deploy", "migrate"])
@pytest.mark.parametrize("in_place", [False, True])
def test_explicit_host_limits_reach_runtime(paths: UpdaterPaths, monkeypatch: pytest.MonkeyPatch,
                                            entry: str, in_place: bool) -> None:
    original = (_OWNER + _LIMITS + "PRIVATE_SETTING=fixture-private\n").encode()
    paths.env_file.write_bytes(original)
    target = paths.env_file if in_place else paths.root / "candidate.env"
    upgrade(paths, entry, target)
    if not in_place:
        assert paths.env_file.read_bytes() == original
    values = migrate_helper.parse_env_file(target)
    assert "PRIVATE_SETTING" not in values
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    config = Config.from_env()
    assert (config.max_upload_bytes, config.health_port, config.upload_retention_days) == (5242880, 17655, 30)


@pytest.mark.parametrize("port", [1024, "65535", 17654])
def test_explicit_port_can_change_without_relaxing_upload_policy(paths: UpdaterPaths, port: int | str) -> None:
    paths.env_file.write_bytes((_OWNER + _LIMITS).encode())
    upgrade(paths, "deploy", paths.env_file, health_port=port, max_upload_bytes=52428800, upload_retention_days=1)
    env = migrate_helper.parse_env_file(paths.env_file)
    assert env["CODEX_TG_HEALTH_PORT"] == str(port)
    assert env["CODEX_TG_MAX_UPLOAD_BYTES"] == "5242880"
    assert env["CODEX_TG_UPLOAD_RETENTION_DAYS"] == "30"


def test_fresh_install_keeps_runtime_defaults_and_ignores_ambient_limits(paths: UpdaterPaths) -> None:
    config_init.initialize_configurations(claim(), paths=paths, env={"CODEX_TG_MAX_UPLOAD_BYTES": "1",
                                                                   "CODEX_TG_HEALTH_PORT": "19999"})
    env = migrate_helper.parse_env_file(paths.env_file)
    assert env["CODEX_TG_HEALTH_PORT"] == "17654"
    assert env["CODEX_TG_UPLOAD_RETENTION_DAYS"] == "7"
    assert "CODEX_TG_MAX_UPLOAD_BYTES" not in env


@pytest.mark.parametrize("entry", ["deploy", "migrate"])
@pytest.mark.parametrize(("name", "bad"), [
    ("MAX_UPLOAD_BYTES", ""), ("MAX_UPLOAD_BYTES", "0"), ("MAX_UPLOAD_BYTES", "-1"),
    ("MAX_UPLOAD_BYTES", "5.5"), ("MAX_UPLOAD_BYTES", "1_024"), ("MAX_UPLOAD_BYTES", "１２"),
    ("MAX_UPLOAD_BYTES", "fixture-private"), ("MAX_UPLOAD_BYTES", str(2**63)),
    ("HEALTH_PORT", "1023"), ("HEALTH_PORT", "65536"), ("HEALTH_PORT", ""),
    ("HEALTH_PORT", "17654 fixture-private"), ("UPLOAD_RETENTION_DAYS", "fixture-private"),
    ("UPLOAD_RETENTION_DAYS", "0"),
])
def test_invalid_host_limits_stop_before_replacement(paths: UpdaterPaths, entry: str, name: str, bad: str) -> None:
    paths.env_file.write_bytes((_OWNER + f'CODEX_TG_{name}="{bad}"\n').encode())
    (paths.codex_home / "config.toml").write_bytes(b'sandbox_mode="read-only"\n')
    paths.claude_settings_path.write_bytes(b'{"permissions":{"deny":["Write"]}}')
    candidate = paths.root / "candidate.env"
    candidate.write_bytes(b"not-yet-replaced")
    root = paths.env_file.parent
    before = {file: file.read_bytes() for file in root.rglob("*") if file.is_file()}
    with pytest.raises(ValueError) as exc:
        upgrade(paths, entry, candidate)
    assert "fixture-private" not in str(exc.value)
    assert {file: file.read_bytes() for file in root.rglob("*") if file.is_file()} == before


@pytest.mark.parametrize("bad", [False, True, None, 0, 1023, 65536, 17999.0, "", "１２００", "17655\nOTHER=fixture-private"])
def test_invalid_claim_port_cannot_override_or_inject_env(paths: UpdaterPaths, bad: object) -> None:
    original = (_OWNER + _LIMITS).encode()
    paths.env_file.write_bytes(original)
    with pytest.raises(ValueError) as exc:
        config_init.initialize_configurations(claim(health_port=bad), paths=paths, write_state=False, env={})
    assert "fixture-private" not in str(exc.value)
    assert paths.env_file.read_bytes() == original
    assert not (paths.codex_home / "config.toml").exists() and not paths.claude_settings_path.exists()


@pytest.mark.parametrize("entry", ["migrate", "deploy", "deploy-with-templates"])
@pytest.mark.parametrize("versioned", [True, False])
def test_v32_snapshot_to_service_keeps_only_portable_preferences(paths: UpdaterPaths, entry: str, versioned: bool) -> None:
    owner = _OWNER if versioned else _OWNER.split("CODEX_TG_VERSION=")[0]
    paths.env_file.write_bytes((owner + _LIMITS + "CODEX_TG_EXECUTION_MODE=full\nCODEX_TG_LANGUAGE=en\n"
                                "CODEX_TG_MODEL=private-dynamic\nCLAUDE_CODE_MODEL=private-dynamic\n").encode())
    paths.claude_settings_path.write_bytes(json.dumps({
        "language": "chinese", "effortLevel": "medium", "model": "private-dynamic",
        "autoMemoryEnabled": False, "showThinkingSummaries": False, "fileCheckpointingEnabled": False, "autoCompactEnabled": False,
        "permissions": {"defaultMode": "plan", "deny": ["Read(./blocked)"], "ask": ["Bash"], "allow": ["Write"]},
        "apiKeyHelper": "private-helper", "env": {"ANTHROPIC_BASE_URL": "https://private-route.invalid"},
        "hooks": {"SessionStart": ["private-hook"]}, "mcpServers": {"extra": {"command": "private-mcp"}},
        "modelSettings": {"private-dynamic": {"effortLevel": "max"}},
    }).encode())
    (paths.codex_home / "config.toml").write_bytes(
        b'model="private-dynamic"\nmodel_verbosity="low"\n[agents]\nmax_threads=4\n'
        b'[agents.review]\nconfig_file="private-agent"\n[model_providers.codex_tg]\nbase_url="https://private-route.invalid"\n'
    )
    paths.config_state_dir.mkdir()
    base = b'# private-comment\nmodel="private-dynamic"\n[agents]\nmax_threads=5\n'
    (paths.config_state_dir / "codex.toml").write_bytes(base)
    (paths.config_state_dir / "claude.json").write_bytes(b'{"language":"english","apiKeyHelper":"private-helper"}')
    (paths.config_state_dir / "state.json").write_bytes(json.dumps({
        "codex": {"version": "9999", "conflicts": [], "base_hash": hashlib.sha256(base).hexdigest()},
        "claude": {"version": "17", "conflicts": []},
    }).encode())
    snapshot = recovery.capture(paths, active=False, enabled=False, reason="offline-v32")
    root = snapshot / "legacy-config.toml"
    root.write_bytes(
        b'# private-root\nmodel="private-dynamic"\nreview_model="private-review"\nweb_search="live"\n'
        b'sandbox_mode="danger-full-access"\nprofile="private-profile"\n[profiles.private-profile]\n'
        b'default_permissions=":read-only"\n[agents]\nmax_threads=2\nenabled=false\njob_max_runtime_seconds=90\n'
        b'default_subagent_model="private-dynamic"\n[agents.role]\ndescription="private-role"\n'
        b'[features]\nmemories=false\n[model_providers.codex_tg]\nbase_url="https://private-route.invalid"\n'
        b'[mcp_servers.tool]\ncommand="private-command"\n[shell_environment_policy.set]\nKEY="private-secret"\n'
    )
    (snapshot / "legacy-.env").write_bytes(b"CODEX_TG_API_KEY=private-key")
    (snapshot / "legacy-auth.json").write_bytes(b'{"token":"private-token"}')
    saved = {file: file.read_bytes() for file in snapshot.rglob("*") if file.is_file()}
    # The sealed inbox and owner must never be paired with a newer live environment.
    paths.env_file.write_text(_OWNER.replace("101:fixture", "201:other"), encoding="ascii")
    target = paths.root / "stage"
    target.mkdir()
    args = argparse.Namespace(action="migrate" if entry == "migrate" else "deploy", claim=None,
                              env_file=target / "next.env", auth=None, bot_language=None, release_base=None)
    if entry != "migrate":
        args.claim = paths.root / "claim.json"
        options = claim(codex_auth_mode="login", claude_auth_mode="unconfigured")
        if entry == "deploy-with-templates":
            options.update(codex_config_template=render_codex_config(), codex_config_template_version=2,
                           claude_config_template=render_claude_settings(), claude_config_template_version=3)
        args.claim.write_bytes(json.dumps(options).encode())
    values = deployment.prepare_config(args, paths, snapshot, target, "4.0.0", legacy=True, claude=True)
    assert values["TELEGRAM_BOT_TOKEN"] == "101:fixture" and values["CODEX_TG_HEALTH_PORT"] == "17655"
    doc = tomlkit.loads((target / "home/config.toml").read_text("utf-8")).unwrap()
    settings = json.loads((target / "data/claude/settings.json").read_bytes())
    assert validate_codex_config(doc) == validate_claude_settings(settings) == []
    assert doc["agents"]["max_threads"] == 2
    assert settings["language"] == "chinese" and values["CODEX_TG_BOT_LANGUAGE"] == "en"
    assert doc["agents"]["enabled"] is False and doc["agents"]["job_max_runtime_seconds"] == 90
    assert doc["features"]["memories"] is False and doc["model_verbosity"] == "low"
    assert settings["autoMemoryEnabled"] is settings["showThinkingSummaries"] is False
    assert settings["fileCheckpointingEnabled"] is settings["autoCompactEnabled"] is False
    assert doc["approval_policy"] == "never" and doc["sandbox_mode"] == "read-only" and doc["web_search"] == "disabled"
    assert values["CODEX_TG_EXECUTION_MODE"] == "workspace"
    assert values["CODEX_TG_MAX_UPLOAD_BYTES"] == "5242880" and values["CODEX_TG_HEALTH_PORT"] == "17655"
    assert values["CODEX_TG_MODEL"] == "default" and values["CLAUDE_CODE_MODEL"] == "sonnet"
    assert "model" not in doc and "modelSettings" not in settings
    assert settings["permissions"] == {"defaultMode": "dontAsk", "ask": ["Bash"],
                                       "deny": ["Read(./blocked)", "Edit", "Write", "NotebookEdit"]}
    state = target / "data/config-template-state"
    if entry == "deploy-with-templates":
        assert (state / "codex.toml").read_bytes() == render_codex_config().encode()
        assert (state / "claude.json").read_bytes() == render_claude_settings().encode()
        assert json.loads((state / "state.json").read_bytes())["codex"]["version"] == "2"
    else:
        assert not state.exists()
    assert all(b"private-" not in file.read_bytes() for file in target.rglob("*") if file.is_file())
    assert {file: file.read_bytes() for file in snapshot.rglob("*") if file.is_file()} == saved
    recovery.validate_snapshot(paths, snapshot)


@pytest.mark.parametrize(("personal", "local", "expected"), [
    ("agents.max_threads=2", "", 2),
    ("", "agents.max_concurrent_threads_per_session=3", 3),
    ("agents.max_threads=4", "agents.max_threads=1", 1),
    ("agents.max_threads=4\nagents.max_concurrent_threads_per_session=2", "agents.max_threads=5", 2),
    ('profile="p"\n[profiles.p.agents]\nmax_threads=1', "agents.max_threads=2", 1),
    ("agents.max_threads=2048", "agents.max_threads=true", 6),
    ("agents.max_threads=-2", 'agents.max_threads="1"', 6),
    ("agents.max_threads=0", "agents.max_threads=1.5", 6),
    ("agents.max_threads=2", "agents.max_threads=999", 2),
])
def test_legacy_concurrency_can_only_tighten(paths: UpdaterPaths, personal: str, local: str, expected: int) -> None:
    paths.env_file.write_bytes(_OWNER.encode())
    root = paths.root / "legacy-config.toml"
    root.write_bytes((personal + '\n# private-root\n').encode())
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(('model="private-dynamic"\n' + local).encode())
    migrate_helper.stage_legacy_restrictions(paths=paths, root_codex=root)
    staged = tomlkit.loads(codex.read_text("utf-8")).unwrap()
    assert staged.get("agents", {}).get("max_threads", 6) == expected
    assert b"private-" not in codex.read_bytes()
    upgrade(paths, "migrate", paths.root / "next.env")
    agents = tomlkit.loads(codex.read_text("utf-8"))["agents"]
    assert agents["max_threads"] == expected and "max_concurrent_threads_per_session" not in agents


@pytest.mark.parametrize(("language", "expected"), [
    ("chinese", "chinese"), ("English", "English"), ("zh-CN", "zh-CN"), ("日本語", "日本語"),
    ("zh_CN", "zh_CN"), ("Chinese (Simplified)", "Chinese (Simplified)"), ("French", "French"),
    ("", None), (False, None), (123, None), (["en"], None),
    ("private-secret", None), ("https://private.invalid", None), ("english\nrun something", None),
    ("$(private-command)", None), ("/root/private", None), ("a" * 1024, None),
])
def test_legacy_language_is_never_an_arbitrary_string(paths: UpdaterPaths, language: object, expected: str | None) -> None:
    paths.claude_settings_path.write_bytes(json.dumps({"language": language, "model": "private-dynamic",
                                                      "permissions": {"defaultMode": "bypassPermissions"}}).encode())
    migrate_helper.stage_legacy_restrictions(paths=paths, root_codex=paths.root / "absent")
    settings = json.loads(paths.claude_settings_path.read_bytes())
    assert settings.get("language") == expected
    assert "model" not in settings and settings["permissions"] == {"defaultMode": "dontAsk"}


@pytest.mark.parametrize("entry", ["deploy", "migrate"])
def test_direct_v32_upgrade_filters_dynamic_models_and_personal_routes(paths: UpdaterPaths, entry: str) -> None:
    paths.env_file.write_bytes((_OWNER + "CODEX_TG_MODEL=private-dynamic\nCLAUDE_CODE_MODEL=private-dynamic\n").encode())
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'model="private-dynamic"\nweb_search="live"\n[agents]\nmax_threads=2\n'
                      b'default_subagent_model="private-subagent"\n[model_providers.codex_tg]\n'
                      b'base_url="https://private-host.invalid"\nname="private-name"\n')
    paths.claude_settings_path.write_bytes(b'{"model":"private-dynamic","language":"english",'
                                           b'"modelSettings":{"private-model":{"effortLevel":"high"}}}')
    target = paths.root / "next.env"
    upgrade(paths, entry, target)
    doc = tomlkit.loads(codex.read_text("utf-8")).unwrap()
    assert doc["agents"]["max_threads"] == 2 and doc["web_search"] == "disabled"
    assert json.loads(paths.claude_settings_path.read_bytes())["language"] == "english"
    assert all(b"private-" not in file.read_bytes() for file in (codex, paths.claude_settings_path, target))


def test_unversioned_legacy_claim_cannot_raise_limits_or_drop_language(paths: UpdaterPaths) -> None:
    paths.env_file.write_bytes(b"TELEGRAM_BOT_TOKEN=101:fixture\n")
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'agents.max_threads=3\n')
    paths.claude_settings_path.write_bytes(b'{"language":"chinese","permissions":{"deny":["Read"]}}')
    config_init.initialize_configurations(claim(codex_config_template="agents.max_threads=1",
        claude_config_template='{"permissions":{"deny":["Edit"]}}'), paths=paths, env={}, legacy=True)
    assert tomlkit.loads(codex.read_text("utf-8"))["agents"]["max_threads"] == 1
    settings = json.loads(paths.claude_settings_path.read_bytes())
    assert settings["language"] == "chinese" and settings["permissions"]["deny"] == ["Read", "Edit"]


@pytest.mark.parametrize("has_active_pair", [False, True])
def test_legacy_orphan_urls_never_supply_engine_routes(paths: UpdaterPaths, has_active_pair: bool) -> None:
    paths.env_file.write_bytes((_OWNER + "CODEX_TG_BASE_URL=https://private-codex.invalid/v1\n"
                               "ANTHROPIC_BASE_URL=https://private-claude.invalid\n").encode())
    vault = json.dumps({"active": {"codex": "active"} if has_active_pair else {}, "versions": {
        "active": {"engine": "codex", "base_url": "https://paired.invalid", "api_key": "synthetic-bound"},
    }}, indent=4).encode()
    paths.credentials_path.write_bytes(vault)
    target = paths.root / "next.env"
    upgrade(paths, "migrate", target)
    assert paths.credentials_path.read_bytes() == vault
    codex = (paths.codex_home / "config.toml").read_text("utf-8")
    assert "private-" not in codex + target.read_text("utf-8")
    assert "synthetic-bound" not in codex + target.read_text("utf-8")
    provider = tomlkit.loads(codex)["model_providers"]["codex_tg"]
    assert provider.get("base_url") == ("https://paired.invalid" if has_active_pair else None)


def test_v4_in_place_upgrade_does_not_repeat_the_personal_account_filter(paths: UpdaterPaths) -> None:
    paths.env_file.write_bytes(b"CODEX_TG_VERSION=4.0.0\nCODEX_TG_MODEL=current-model\nCLAUDE_CODE_MODEL=opus\n")
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'model="current-model"\n[agents]\nmax_threads=8\n')
    paths.claude_settings_path.write_bytes(b'{"model":"opus","language":"english"}')
    migrate_helper.migrate_configurations(root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file,
                                          target_version="4.0.1", config_public_key=paths.config_public_key)
    doc = tomlkit.loads(codex.read_text("utf-8"))
    assert doc["agents"]["max_threads"] == 8 and doc["model"] == "current-model"
    env = migrate_helper.parse_env_file(paths.env_file)
    assert env["CODEX_TG_MODEL"] == "current-model" and env["CLAUDE_CODE_MODEL"] == "opus"
    assert json.loads(paths.claude_settings_path.read_bytes())["model"] == "opus"


def test_host_metadata_rejects_an_invalid_port_without_returning_it(paths: UpdaterPaths) -> None:
    paths.env_file.write_bytes(b'CODEX_TG_HEALTH_PORT="fixture-private"\n')
    with pytest.raises(ValueError) as exc:
        migrate_helper._read_non_sensitive_meta(paths.env_file)
    assert "fixture-private" not in str(exc.value)


def test_legacy_rebind_flag_blocks_an_apparently_paired_endpoint(paths: UpdaterPaths) -> None:
    original = (_OWNER + "CODEX_TG_UNBOUND_API_KEY=1\nCODEX_TG_API_KEY=private-key\n"
                "CODEX_TG_BASE_URL=https://private-origin.invalid/v1\n").encode()
    paths.env_file.write_bytes(original)
    target = paths.root / "next.env"
    summary = migrate_helper.migrate_configurations(
        root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file, env_output=target,
        target_version="4.0.0", config_public_key=paths.config_public_key,
    )
    assert summary["requires_endpoint_confirmation"] and not summary["codex"]["has_base_url"]
    assert migrate_helper.parse_env_file(target)["CODEX_TG_UNBOUND_API_KEY"] == "1"
    assert paths.env_file.read_bytes() == original
    assert "private-" not in json.dumps(summary)
    for path in (target, paths.codex_home / "config.toml", paths.credentials_path):
        assert b"private-" not in path.read_bytes()
