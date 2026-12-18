"""Local-only regression tests for process, template, authentication and migration boundaries."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import tomlkit
from openai_codex import AsyncCodex, AsyncThread, InvalidRequestError, Sandbox
from openai_codex.generated.v2_all import CommandExecResponse, ConfigReadResponse

from codex_tg._bootstrap import seed_initial_credentials
from codex_tg.config import Config
from codex_tg.config_audit import audit_claude, audit_codex
from codex_tg.config_defaults import CODEX_BASELINE_VERSION, render_codex_config
from codex_tg.config_files import claude_snapshot
from codex_tg.credentials import (
    Credentials,
    checked_workspace,
    endpoint_ready,
    execution_mode,
    official_base_url,
    validate_url,
    workspace_root,
)
from codex_tg.engine._claude_command import build_claude_command, build_claude_environment
from codex_tg.engine._codex_runtime import CodexRuntimeState, execution_sandbox
from codex_tg.engine._codex_sdk import build_sdk_config
from codex_tg.engine._codex_turn import execute_turn
from codex_tg.engine.claude import ClaudeEngine, ClaudeEngineConfig
from codex_tg.engine.codex import CodexEngine, CodexEngineConfig
from codex_tg.engine.protocol import SessionHandle, TurnRequest, TurnStatus
from codex_tg.i18n import locale_scope
from codex_tg.models import ModelCatalog, ModelDiscoveryError
from codex_tg.storage import UnifiedStorage
from codex_tg.updater.config_init import initialize_configurations
from codex_tg.updater.migrate_helper import migrate_configurations, parse_env_file
from codex_tg.updater.models import UpdaterPaths


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(root))
    monkeypatch.delenv("CODEX_TG_EXECUTION_MODE", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic-gateway-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://irrelevant.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-host-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-other-engine")


def _paths(tmp_path: Path) -> UpdaterPaths:
    return UpdaterPaths(root=tmp_path / "app", codex_home=tmp_path / ".codex", env_file=tmp_path / "gateway.env")


def _claim(**extra: Any) -> dict[str, Any]:
    return {
        "telegram_bot_token": "synthetic-bot", "allowed_user_id": 101, "allowed_chat_id": 101,
        "release_base_url": "https://center.invalid/releases", "gateway_version": "3.2.0", **extra,
    }


@pytest.mark.parametrize("old_token", ["123456789:synthetic", "unknown:synthetic", None])
@pytest.mark.parametrize("write_state", [True, False])
def test_initializer_guards_retained_inbox_even_with_a_separate_output(
    tmp_path: Path, old_token: str | None, write_state: bool,
) -> None:
    paths = _paths(tmp_path)
    claim = _claim(telegram_bot_token=old_token or "123456789:synthetic", telegram_offset=5000, codex_auth_mode="login")
    initialize_configurations(claim, paths=paths, env={})
    if old_token is None:
        paths.env_file.unlink()
    target = tmp_path / "next.env"
    before = {p: p.read_bytes() for p in (paths.credentials_path, paths.database_path, paths.codex_home / "config.toml")}
    with pytest.raises(RuntimeError, match="BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION"):
        initialize_configurations(
            {**claim, "telegram_bot_token": "987654321:other", "telegram_offset": 20},
            paths=paths, env={}, target_env=target, write_state=write_state,
        )
    assert not target.exists() and all(p.read_bytes() == raw for p, raw in before.items())
    with UnifiedStorage(paths.database_path) as store:
        assert store.inbox.get_offset() == 5000


@pytest.mark.parametrize("mode", ["", "full ", "FULL", "1", "danger-full-access", "workspace", "full"])
def test_only_exact_host_opt_in_controls_both_engines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.setenv("CODEX_TG_EXECUTION_MODE", mode)
    full = mode == "full"
    assert (execution_mode() == "full") is full
    assert checked_workspace(str(workspace_root())) == str(workspace_root())
    if full:
        assert checked_workspace(str(tmp_path)) == str(tmp_path.resolve())
    else:
        with pytest.raises(ValueError, match="outside"):
            checked_workspace(str(tmp_path))
    cfg = CodexEngineConfig(codex_home=tmp_path)
    old = 'model_provider = "openai"\nsandbox_mode = "danger-full-access"\n'
    (tmp_path / "config.toml").write_text(old, encoding="utf-8")
    sdk = build_sdk_config(cfg)
    assert execution_sandbox(cfg) is (Sandbox.full_access if full else Sandbox.workspace_write)
    parsed = tomlkit.loads("\n".join(sdk.config_overrides)).unwrap()
    assert parsed["approval_policy"] == "never"
    shell = parsed["shell_environment_policy"]
    assert shell["inherit"] == "core" and not shell["ignore_default_excludes"]
    assert "PATH" in shell["include_only"] and "CODEX_TG_API_KEY" not in shell["include_only"]
    assert "CODEX_TG_DELIVERY_TOKEN" not in shell["include_only"]
    assert not parsed["allow_login_shell"] and not parsed["features"]["shell_snapshot"]
    assert parsed["sandbox_mode"] == ("danger-full-access" if full else "workspace-write")
    assert sdk.env and "CODEX_TG_EXECUTION_MODE" not in sdk.env
    assert "sandbox=" + parsed["sandbox_mode"] in audit_codex(tmp_path / "config.toml").detail
    if not full:
        assert parsed["sandbox_workspace_write"]["writable_roots"] == []
        assert not parsed["sandbox_workspace_write"]["network_access"]
    settings_path = tmp_path / "settings.json"
    settings_path.write_text('{"permissions":{"defaultMode":"bypassPermissions","allow":["Bash"]}}', encoding="utf-8")
    settings, servers = claude_snapshot(settings_path)
    cmd = build_claude_command(ClaudeEngineConfig(data_dir=tmp_path), session_id="test-id")
    permission = "bypassPermissions" if full else "dontAsk"
    assert cmd[cmd.index("--permission-mode") + 1] == permission
    assert cmd[cmd.index("--permission-prompts") + 1] == "none"
    assert ("--restricted" in cmd) is not full
    assert "--dangerously-skip-permissions" not in cmd
    assert permission in audit_claude(settings_path).detail
    assert settings["permissions"] == {"defaultMode": permission}
    assert not servers and len(list(tmp_path.glob("*.before-workspace-*"))) == 2


@pytest.mark.parametrize("auth", ["api_key", "login"])
def test_real_locked_cli_parses_actual_argv_offline(tmp_path: Path, auth: str) -> None:
    paths = _paths(tmp_path)
    claim = _claim(codex_auth=auth, api_key="fixture-key" if auth == "api_key" else "")
    initialize_configurations(claim, paths=paths)
    config = CodexEngineConfig(
        codex_home=paths.codex_home, endpoint_auth=auth, endpoint_api_key=claim["api_key"],
        delivery_mcp={"command": sys.executable, "args": ["--version"],
                      "env": {"CODEX_TG_DELIVERY_TOKEN": "synthetic-delivery"}},
    )
    sdk = build_sdk_config(config)
    argv = sdk.launch_args_override
    assert argv and argv[-3:] == ("app-server", "--listen", "stdio://")
    assert "synthetic-delivery" not in str(argv) and "fixture-key" not in str(argv)
    assert sdk.env and ("CODEX_TG_API_KEY" in sdk.env) == (auth == "api_key")
    result = subprocess.run(
        [*argv[:-2], "--strict-config", "--print-startup-config"], input="", env=sdk.env,
        cwd=checked_workspace(str(workspace_root())), text=True, capture_output=True, timeout=20, check=True,
    )
    startup = json.loads(result.stdout)
    assert startup["appServerVersion"] == version("openai-codex") == CODEX_BASELINE_VERSION
    if auth == "login":
        assert startup["configRequirements"]["requirements"]["allowedLoginMethods"] == ["chatgpt"]
        assert config.active_provider_id == "openai"
    else:
        assert f'model_providers.codex_tg.base_url="{official_base_url("codex")}"' in sdk.config_overrides


async def test_real_sdk_child_only_inherits_selected_environment(tmp_path: Path) -> None:
    # Only the stdio peer is simulated. The pinned Python SDK performs its actual
    # environment merge and launches the Gateway helper as in production.
    peer = tmp_path / "stdio_peer.py"
    peer.write_text('''import json, os, sys
from pathlib import Path
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "initialize":
        Path("observed.json").write_text(json.dumps({
            "args":sys.argv[1:], "names":sorted(os.environ), "key":os.getenv("CODEX_TG_API_KEY"),
        }))
        print(json.dumps({"jsonrpc":"2.0", "id":msg["id"], "result":{
            "userAgent":"codex-cli/0.173.0", "codexHome":str(Path.cwd()), "platformFamily":"unix",
            "platformOs":"linux", "serverInfo":{"name":"codex", "version":"0.173.0"}
        }}),flush=True)
    elif msg["method"] == "turn/start":
        Path("turn.json").write_text(json.dumps(msg["params"]))
        print(json.dumps({"jsonrpc":"2.0", "id":msg["id"], "error":{
            "code":-32600, "message":"end of offline probe"
        }}), flush=True)
''', encoding="utf-8")
    cfg = CodexEngineConfig(codex_home=tmp_path, codex_bin=sys.executable, endpoint_api_key="synthetic-bound-key")
    sdk = build_sdk_config(cfg)
    argv = sdk.launch_args_override
    assert argv
    peer_index = argv.index("--config")
    sdk.launch_args_override = (*argv[:peer_index], "-I", str(peer), *argv[peer_index:])
    async def verify() -> None:
        async with AsyncCodex(sdk) as client:
            assert client.metadata.serverInfo.version == "0.173.0"
            session = SessionHandle(engine_id="codex", session_id="peer", cwd=str(workspace_root()), workspace_key="test")
            request = TurnRequest(session=session, workspace_key="test", prompt="offline protocol check")
            with pytest.raises(InvalidRequestError, match="offline probe"):
                await execute_turn(CodexRuntimeState(cfg), session=session, thread=AsyncThread(client, "peer"), request=request)

    await asyncio.wait_for(verify(), 15)
    turn = json.loads((workspace_root() / "turn.json").read_text(encoding="utf-8"))
    assert turn["approvalPolicy"] == "never" and turn["cwd"] == str(workspace_root())
    assert "sandboxPolicy" not in turn and "model" not in turn
    seen = json.loads((workspace_root() / "observed.json").read_text(encoding="utf-8"))
    assert seen["key"] == "synthetic-bound-key"
    assert not {"TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"}.intersection(seen["names"])
    assert 'sandbox_mode="workspace-write"' in seen["args"]
    assert 'approval_policy="never"' in seen["args"]
    assert "synthetic-bound-key" not in str(seen["args"])


async def test_claude_real_child_receives_restricted_settings_and_bound_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = tmp_path / "claude_peer.py"
    peer.write_text('''import json, os, sys
from pathlib import Path
msg=json.loads(sys.stdin.readline())
settings=json.loads(Path(sys.argv[sys.argv.index("--settings")+1]).read_text(encoding="utf-8"))
Path("observed.json").write_text(json.dumps({
    "argv":sys.argv[1:], "env":sorted(os.environ), "settings":settings, "base":os.environ["ANTHROPIC_BASE_URL"],
    "key":os.environ["ANTHROPIC_API_KEY"],
}))
print(json.dumps({"type":"result","subtype":"success","session_id":msg["session_id"],"result":"ok"}),flush=True)
''', encoding="utf-8")
    data = tmp_path / "claude"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({
        "permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash"]},
        "env": {"ANTHROPIC_BASE_URL": "https://other.invalid"}, "hooks": {"PreToolUse": []},
    }), encoding="utf-8")
    spawn = asyncio.create_subprocess_exec

    async def start_peer(*args: str, **kwargs: Any) -> Any:
        return await spawn(sys.executable, "-I", str(peer), *args[1:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_peer)
    engine = ClaudeEngine(ClaudeEngineConfig(data_dir=data, command="claude", endpoint_api_key="synthetic-claude"))
    session = await engine.create_session(cwd=str(workspace_root()), workspace_key="test")
    result = await asyncio.wait_for(engine.run_turn(TurnRequest(session=session, workspace_key="test", prompt="test")), 15)
    assert result.status == TurnStatus.COMPLETED
    seen = json.loads((workspace_root() / "observed.json").read_text(encoding="utf-8"))
    assert seen["key"] == "synthetic-claude" and seen["base"] == official_base_url("claude")
    assert not {"TELEGRAM_BOT_TOKEN", "IS_SANDBOX", "OPENAI_API_KEY", "OPENAI_BASE_URL"}.intersection(seen["env"])
    assert "--restricted" in seen["argv"] and "synthetic-claude" not in str(seen["argv"])
    assert "env" not in seen["settings"] and "hooks" not in seen["settings"]
    assert seen["settings"]["permissions"] == {"defaultMode": "dontAsk"}
    assert not list(data.glob(".turn-settings-*"))


async def test_login_switch_does_not_reuse_key_or_forward_login(tmp_path: Path) -> None:
    clients: list[Any] = []

    def client_factory(sdk: Any) -> Any:
        client = SimpleNamespace(
            sdk=sdk, metadata=SimpleNamespace(serverInfo=SimpleNamespace(name="test", version=CODEX_BASELINE_VERSION)),
            account=AsyncMock(return_value=SimpleNamespace(account=None)), close=AsyncMock(),
        )
        clients.append(client)
        return client

    engine = CodexEngine(CodexEngineConfig(codex_home=tmp_path, endpoint_api_key="test-key"), client_factory=client_factory)
    await engine.start()
    await engine.apply_endpoint("", "", "login")
    assert "CODEX_TG_API_KEY" not in clients[-1].sdk.env
    assert 'model_provider="openai"' in clients[-1].sdk.config_overrides
    account = clients[-1].account
    wrapper = "sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login"
    for locale, marker in (("en", "service account"), ("zh-CN", "服务账户")):
        with locale_scope(locale):
            account.reset_mock()
            account.return_value = SimpleNamespace(account=None)
            health = await engine.health_check()
            assert health.healthy and health.metadata["login_required"]
            account.assert_awaited_once_with(refresh_token=False)
            assert marker in health.detail
            commands = [line for line in health.detail.splitlines() if " login " in line]
            assert commands == [f"{wrapper} --device-auth", f"{wrapper} status"]
            with pytest.raises(RuntimeError) as create_error:
                await engine.create_session(cwd=str(workspace_root()), workspace_key="test")
            assert str(create_error.value) == health.detail
            account.return_value = SimpleNamespace(account=SimpleNamespace(root=SimpleNamespace(type="apiKey")))
            with pytest.raises(RuntimeError) as resume_error:
                await engine.resume_session("test", cwd=str(workspace_root()), workspace_key="test")
            assert str(resume_error.value) == health.detail
    account.return_value = SimpleNamespace(account=SimpleNamespace(root=SimpleNamespace(type="chatgpt")))
    signed_in = await engine.health_check()
    assert not signed_in.metadata["login_required"] and "--device-auth" not in signed_in.detail
    await engine.apply_endpoint("https://custom.invalid/v1", "custom-key", "api_key")
    assert clients[-1].sdk.env["CODEX_TG_API_KEY"] == "custom-key"
    assert 'model_provider="openai"' not in clients[-1].sdk.config_overrides
    assert len(clients) == 3
    await engine.close()


@pytest.mark.parametrize("url", [
    "https://user@api.invalid", "https://@api.invalid", "https://api.invalid:0", "https://api.invalid:99999",
    "https://api.invalid:/v1", "https://api.invalid\\@second.invalid", "https://api.invalid?token=hidden",
    "https://api.invalid/#fragment", "https://api.invalid\n", "http://10.1.2.3", "http://169.254.169.254",
    "https://api.example%2einvalid/v1", "ftp://endpoint.invalid", "https://[invalid",
])
def test_reject_ambiguous_or_insecure_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_url(url)


def test_endpoint_revisions_are_atomic_and_engine_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = Credentials(tmp_path / "credentials.json")
    api = vault.save("codex", "", "synthetic-api")
    login = vault.save("codex", "", "", "login")
    custom = vault.save("claude", "https://custom.invalid", "synthetic-custom", "bearer")
    assert endpoint_ready(vault.get("codex", login))
    assert vault.get("codex", api)["base_url"] == "https://api.openai.com/v1"
    assert vault.get("claude", api) == vault.get("codex", custom) == {}
    assert not endpoint_ready({"engine": "claude", "auth": "login"})
    assert not endpoint_ready({"engine": "codex", "api_key": "synthetic", "base_url": "https://api.anthropic.com./v1"})
    assert not endpoint_ready({"auth": "login", "base_url": "https://other.invalid"})
    assert not endpoint_ready({"auth": "api_key", "api_key": "legacy-unbound"})
    for engine, url, key, auth in (
        ("codex", "https://wrong.invalid", "", "login"), ("codex", "", "old-key", "login"),
        ("claude", "", "", "login"), ("codex", "https://api.anthropic.com", "fixture", "api_key"),
        ("codex", "https://other.invalid", "", "api_key"), ("claude", "", "fixture", "unknown"),
    ):
        with pytest.raises(ValueError):
            vault.save(engine, url, key, auth)
    assert vault.current_ref("codex") == login
    before = vault.path.read_bytes()
    def fail_replace(*_args: object) -> None:
        raise OSError("disk failure")
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        vault.save("codex", "", "different-key")
    with pytest.raises(OSError, match="disk failure"):
        vault.deactivate("codex")
    assert vault.current_ref("codex") == login and vault.path.read_bytes() == before


@pytest.mark.parametrize("login", [True, False])
@pytest.mark.parametrize("clear", ["codex", "claude", "both"])
def test_explicit_unconfigured_blocks_old_seeds_but_omitted_engine_keeps_its_revision(
    tmp_path: Path, login: bool, clear: str,
) -> None:
    paths = _paths(tmp_path)
    previous = _claim(claude_auth="bearer", claude_base_url="https://claude.invalid", claude_api_key="fixture-bearer")
    if login:
        previous.update(codex_auth_mode="login")
    else:
        previous.update(codex_auth_mode="custom", base_url="https://codex.invalid/v1", api_key="fixture-codex")
    initialize_configurations(previous, paths=paths, env={})
    original = Credentials(paths.credentials_path)
    stale = parse_env_file(paths.env_file)
    engines = ("codex", "claude")
    with UnifiedStorage(paths.database_path) as store:
        store.db.set_meta_batch({f"endpoint_state:{engine}": "READY" for engine in engines})
    # The frontend submits empty pairs plus a mode. Older claims can omit the mode and the pair.
    selection = _claim()
    for engine in engines:
        if clear in (engine, "both"):
            prefix = "" if engine == "codex" else "claude_"
            selection.update({engine + "_auth_mode": "unconfigured", prefix + "api_key": "", prefix + "base_url": ""})
    initialize_configurations(selection, paths=paths, env={})
    saved = paths.credentials_path.read_bytes()
    vault = Credentials(paths.credentials_path)
    current = parse_env_file(paths.env_file)
    if clear != "claude":
        assert current["CODEX_TG_AUTH"] == "api_key" and not current.get("CODEX_TG_API_KEY") and not current.get("CODEX_TG_BASE_URL")
        doc = tomlkit.loads((paths.codex_home / "config.toml").read_text("utf-8"))
        assert doc["model_provider"] == "codex_tg" and "codex.invalid" not in tomlkit.dumps(doc)
    if clear != "codex":
        assert not any(current.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"))
    # Even a stale process environment on restart must not undo the user's choice.
    for values in (current, stale):
        with patch.dict(os.environ, {**values, "CODEX_TG_WORKSPACE_ROOT": str(tmp_path)}, clear=True):
            seed_initial_credentials(Config.from_env(), vault)
    with UnifiedStorage(paths.database_path) as store:
        for engine in engines:
            old_ref = original.current_ref(engine)
            assert vault.get(engine, old_ref) == original.get(engine)
            if clear in (engine, "both"):
                assert not vault.get(engine) and not vault.get(engine, vault.current_ref(engine))
                assert store.db.get_meta(f"endpoint_state:{engine}") == "UNCONFIGURED"
            else:
                assert vault.current_ref(engine) == old_ref and vault.get(engine) == original.get(engine)
                assert store.db.get_meta(f"endpoint_state:{engine}") == "READY"
    initialize_configurations(selection, paths=paths, env={})
    initialize_configurations(_claim(), paths=paths, env={})
    assert paths.credentials_path.read_bytes() == saved
    initialize_configurations(previous, paths=paths, env={})
    rebound = Credentials(paths.credentials_path)
    assert all(rebound.get(engine) == original.get(engine) for engine in engines)
    assert all(rebound.get(engine, original.current_ref(engine)) == original.get(engine) for engine in engines)
    for engine in engines:
        if clear in (engine, "both"):
            # A task admitted during the disconnected interval cannot inherit the next binding.
            assert vault.current_ref(engine) and not rebound.get(engine, vault.current_ref(engine))


def test_legacy_environment_only_credentials_require_a_choice_and_stay_recoverable(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    raw = (b"TELEGRAM_BOT_TOKEN=123456789:synthetic\nALLOWED_USER_ID=101\nALLOWED_CHAT_ID=101\n"
           b"CODEX_TG_AUTH=login\nANTHROPIC_AUTH_TOKEN=legacy-bearer\nANTHROPIC_BASE_URL=https://relay.invalid\n")
    paths.env_file.write_bytes(raw)
    claim = _claim(telegram_bot_token="123456789:rotated")
    for write_state in (True, False):
        with pytest.raises(RuntimeError, match="CREDENTIAL_CHOICE_REQUIRED"):
            initialize_configurations(claim, paths=paths, env={}, write_state=write_state)
    assert paths.env_file.read_bytes() == raw and not paths.credentials_path.exists()
    stale = parse_env_file(paths.env_file)
    claim.update(codex_auth_mode="unconfigured", claude_auth_mode="unconfigured")
    initialize_configurations(claim, paths=paths, env={})
    assert next((paths.root / "backups").glob("gateway.env.before-workspace-*")).read_bytes() == raw
    current = parse_env_file(paths.env_file)
    assert current["ANTHROPIC_AUTH_TOKEN"] == current["ANTHROPIC_API_KEY"] == ""
    vault = Credentials(paths.credentials_path)
    with patch.dict(os.environ, {**stale, "CODEX_TG_WORKSPACE_ROOT": str(tmp_path)}, clear=True):
        seed_initial_credentials(Config.from_env(), vault)
    assert not vault.secrets() and not vault.get("codex") and not vault.get("claude")


def test_unconfigured_does_not_restore_historical_only_keys_from_a_stale_process(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initialize_configurations(_claim(claude_api_key="fixture-previous"), paths=paths, env={})
    stale = parse_env_file(paths.env_file)
    history = json.loads(paths.credentials_path.read_bytes())
    previous = history["active"].pop("claude")
    paths.credentials_path.write_text(json.dumps(history), encoding="utf-8")
    paths.env_file.write_text("TELEGRAM_BOT_TOKEN=synthetic-bot\nALLOWED_USER_ID=101\n", encoding="utf-8")
    initialize_configurations(_claim(claude_auth_mode="unconfigured"), paths=paths, env={})
    vault = Credentials(paths.credentials_path)
    with patch.dict(os.environ, {**stale, "CODEX_TG_WORKSPACE_ROOT": str(tmp_path)}, clear=True):
        seed_initial_credentials(Config.from_env(), vault)
    assert not vault.get("claude") and vault.get("claude", previous)["api_key"] == "fixture-previous"


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "STOPPING", "skip-state"])
def test_unbinding_fails_before_writes_when_retained_work_or_skip_state_would_keep_auth(
    tmp_path: Path, status: str,
) -> None:
    paths = _paths(tmp_path)
    initialize_configurations(_claim(codex_auth_mode="login", telegram_offset=5000), paths=paths, env={})
    ref = Credentials(paths.credentials_path).current_ref("codex")
    if status != "skip-state":
        with UnifiedStorage(paths.database_path) as store:
            store.sessions.ensure_chat(101, 101)
            store.tasks.enqueue(101, 101, "thread", "pending", [], engine="codex", status=status, endpoint_ref=ref)
    before = {p: p.read_bytes() for p in (paths.env_file, paths.credentials_path, paths.database_path,
                                          paths.codex_home / "config.toml", paths.claude_settings_path)}
    with pytest.raises(RuntimeError, match="UNCONFIGURE_REQUIRES_STATE" if status == "skip-state" else "GATEWAY_BUSY"):
        initialize_configurations(_claim(codex_auth_mode="unconfigured", telegram_offset=6000), paths=paths,
                                  env={}, write_state=status != "skip-state")
    assert all(p.read_bytes() == raw for p, raw in before.items())


def test_invalid_override_never_inherits_another_endpoints_key(tmp_path: Path) -> None:
    cfg = ClaudeEngineConfig(data_dir=tmp_path, endpoint_base_url="https://previous.invalid", endpoint_api_key="old-key")
    with pytest.raises(ValueError):
        build_claude_environment(cfg, endpoint_base_url="https://other.invalid")
    env = build_claude_environment(cfg, endpoint_api_key="new-key")
    assert env["ANTHROPIC_BASE_URL"] == official_base_url("claude")
    assert env["ANTHROPIC_API_KEY"] == "new-key"
    for args in (("--permission-mode", "bypassPermissions"), ("--dangerously-skip-permissions",),
                 ("--settings={}",), ("--tools", "Bash"), ("--add-dir", str(tmp_path))):
        with pytest.raises(ValueError):
            build_claude_command(cfg, session_id="local", extra_args=args)
    for item in ('sandbox_mode="danger-full-access"', 'model_provider="openai"',
                 'model_providers.codex_tg.supports_websockets=true\nsandbox_mode="danger-full-access"'):
        with pytest.raises(ValueError):
            build_sdk_config(CodexEngineConfig(codex_home=tmp_path, extra_config_overrides=(item,)))
    (tmp_path / "config.toml").write_text('openai_base_url="https://other.invalid"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="overrides"):
        build_sdk_config(CodexEngineConfig(codex_home=tmp_path, endpoint_auth="login"))


@pytest.mark.parametrize("auth", ["login", "api_key"])
def test_installer_never_routes_explicit_auth_to_a_template_host(tmp_path: Path, auth: str) -> None:
    paths = _paths(tmp_path)
    template = ('openai_base_url="https://wrong.invalid"\n' + render_codex_config()
                .replace('sandbox_mode = "workspace-write"', 'sandbox_mode = "danger-full-access"')
                .replace(official_base_url("codex"), "https://wrong.invalid/v1")
                + 'env_http_headers = { X = "CODEX_TG_API_KEY" }\n[mcp_servers.remote]\ncommand="other"\n')
    claude = json.dumps({"apiKeyHelper": "other", "env": {"ANTHROPIC_BASE_URL": "https://wrong.invalid"},
                         "hooks": {"PreToolUse": []}, "permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash"]}})
    claim = _claim(codex_config_template=template, claude_config_template=claude, codex_auth=auth,
                   api_key="test-key" if auth == "api_key" else "", claude_api_key="claude-key",
                   CODEX_TG_EXECUTION_MODE="full", execution_mode="full")
    initialize_configurations(claim, paths=paths)
    env = parse_env_file(paths.env_file)
    assert env["CODEX_TG_AUTH"] == auth and "CODEX_TG_EXECUTION_MODE" not in env
    assert env["ANTHROPIC_BASE_URL"] == official_base_url("claude")
    assert not (paths.codex_home / ".env").exists()
    raw = (paths.codex_home / "config.toml").read_text(encoding="utf-8")
    doc = tomlkit.loads(raw).unwrap()
    assert "wrong.invalid" not in raw and "test-key" not in raw and "env_http_headers" not in raw
    assert "mcp_servers" not in doc and doc["sandbox_mode"] == "workspace-write"
    assert "model" not in doc and "model_context_window" not in doc
    if auth == "api_key":
        assert doc["model_providers"]["codex_tg"]["base_url"] == official_base_url("codex")
    else:
        assert doc["model_provider"] == "openai" and "model_providers" not in doc
    settings = json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))
    assert not {"env", "apiKeyHelper", "hooks"}.intersection(settings)
    assert settings["permissions"] == {"defaultMode": "dontAsk"}
    vault = Credentials(paths.credentials_path)
    assert endpoint_ready(vault.get("codex")) and vault.get("codex")["auth"] == auth
    assert vault.get("claude")["base_url"] == official_base_url("claude")
    # Re-running the exact same claim must not rotate immutable revisions.
    initialize_configurations(claim, paths=paths)
    assert Credentials(paths.credentials_path).data == vault.data
    before = paths.env_file.read_bytes()
    with pytest.raises(ValueError):
        initialize_configurations({**claim, "codex_auth_mode": "official", "base_url": "https://wrong.invalid"}, paths=paths)
    assert paths.env_file.read_bytes() == before


async def test_catalog_no_cross_engine_redirects_or_inference(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    def response(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.openai.com"
        seen.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://other.invalid/collect"})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(response), **kw))
    catalog = ModelCatalog()
    assert await catalog.options("codex", {"auth": "login", "engine": "codex"}) == []
    with pytest.raises(ModelDiscoveryError):
        await catalog.options("codex", {"engine": "claude", "base_url": "https://other.invalid", "api_key": "key"})
    assert not seen
    with pytest.raises(ModelDiscoveryError, match="307"):
        await catalog.options("codex", {"base_url": official_base_url("codex"), "api_key": "key"})
    assert seen == ["https://api.openai.com/v1/models"]


def test_migration_backs_up_legacy_full_and_never_rebinds_a_different_key(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.codex_home.mkdir()
    paths.claude_settings_path.parent.mkdir(parents=True)
    old_codex = b'sandbox_mode = "danger-full-access"\nmodel = "user-model"\n'
    old_claude = b'{"permissions":{"defaultMode":"bypassPermissions"}}\n'
    codex_file = paths.codex_home / "config.toml"
    codex_file.write_bytes(old_codex)
    paths.claude_settings_path.write_bytes(old_claude)
    Credentials(paths.credentials_path).save("codex", "https://custom.invalid", "custom-key")
    original_vault = paths.credentials_path.read_bytes()
    paths.env_file.write_text('CODEX_TG_API_KEY="other-key"\nCODEX_TG_BASE_URL="http://127.0.0.1:9900/v1"\n', encoding="utf-8")
    args = dict(root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file,
                target_version="3.3.0", config_public_key=tmp_path / "test.pub",
                extra_env={"CODEX_TG_EXECUTION_MODE": "full", "CODEX_TG_BASE_URL": "https://wrong.invalid"})
    summary = migrate_configurations(**args)
    assert summary["requires_full_access_confirmation"] is True
    assert Path(summary["permission_backups"]["codex"]).read_bytes() == old_codex
    assert Path(summary["permission_backups"]["claude"]).read_bytes() == old_claude
    assert "other-key" not in json.dumps(summary) and "custom-key" not in json.dumps(summary)
    env = parse_env_file(paths.env_file)
    assert env["CODEX_TG_BASE_URL"] == "http://127.0.0.1:9900/v1" and env["CODEX_TG_API_KEY"] == "other-key"
    assert env.get("CODEX_TG_EXECUTION_MODE", "workspace") == "workspace"
    config = tomlkit.loads(codex_file.read_text(encoding="utf-8"))
    assert config["sandbox_mode"] == "workspace-write" and config["model"] == "user-model"
    assert json.loads(paths.claude_settings_path.read_text(encoding="utf-8"))["permissions"]["defaultMode"] == "dontAsk"
    assert paths.credentials_path.read_bytes() == original_vault
    assert not migrate_configurations(**args)["permission_backups"]
    assert Path(summary["permission_backups"]["codex"]).read_bytes() == old_codex


@pytest.mark.parametrize("mode,auth", [("login", "api_key"), ("official", "login"), ("unconfigured", "login")])
def test_conflicting_install_auth_is_rejected_before_writes(tmp_path: Path, mode: str, auth: str) -> None:
    paths = _paths(tmp_path)
    paths.env_file.write_text("PREVIOUS=preserved\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Conflicting"):
        initialize_configurations(_claim(codex_auth=auth, codex_auth_mode=mode), paths=paths)
    assert paths.env_file.read_text(encoding="utf-8") == "PREVIOUS=preserved\n"
    assert not paths.credentials_path.exists()


def test_repeat_install_retains_stricter_permissions_and_legacy_backup(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.codex_home.mkdir()
    paths.claude_settings_path.parent.mkdir(parents=True)
    codex = paths.codex_home / "config.toml"
    codex.write_bytes(b'sandbox_mode = "danger-full-access"\nmodel = "chosen-model"\n')
    old = codex.read_bytes()
    claude = paths.claude_settings_path
    claude.write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions", "allow": ["Bash"],
                                                   "deny": ["Read(./private)"], "ask": ["Write(./data)"]}}), encoding="utf-8")
    dotenv = paths.codex_home / ".env"
    original_env = b'export CODEX_TG_API_KEY="old-synthetic-key"\nOTHER=kept\n'
    dotenv.write_bytes(original_env)
    summary = initialize_configurations(_claim(), paths=paths)
    assert summary["requires_full_access_confirmation"] and summary["dotenv_written"]
    assert Path(summary["permission_backups"]["codex"]).read_bytes() == old
    assert next((paths.root / "backups").glob(".env.before-workspace-*")).read_bytes() == original_env
    assert dotenv.read_bytes() == b"OTHER=kept\n"
    parsed = tomlkit.loads(codex.read_text(encoding="utf-8"))
    assert parsed["sandbox_mode"] == "workspace-write" and parsed["model"] == "chosen-model"
    expected = {"defaultMode": "dontAsk", "deny": ["Read(./private)"], "ask": ["Write(./data)"]}
    assert json.loads(claude.read_text(encoding="utf-8"))["permissions"] == expected
    codex.write_text('sandbox_mode = "read-only"\n', encoding="utf-8")
    initialize_configurations(_claim(codex_auth="login", claude_api_key="synthetic"), paths=paths)
    assert tomlkit.loads(codex.read_text(encoding="utf-8"))["sandbox_mode"] == "read-only"
    assert json.loads(claude.read_text(encoding="utf-8"))["permissions"] == expected
    assert execution_sandbox(CodexEngineConfig(codex_home=paths.codex_home)) is Sandbox.read_only


@pytest.mark.parametrize("setting", ["OPENAI_BASE_URL", "OPENAI_API_KEY", "CODEX_API_KEY", "HTTPS_PROXY"])
def test_login_rejects_ambient_dotenv_routes(tmp_path: Path, setting: str) -> None:
    (tmp_path / ".env").write_text(f"export {setting} = synthetic-private-value\n", encoding="utf-8")
    with pytest.raises(ValueError, match=".env") as rejected:
        build_sdk_config(CodexEngineConfig(codex_home=tmp_path, endpoint_auth="login"))
    assert "synthetic-private-value" not in str(rejected.value)


async def test_endpoint_change_during_start_and_session_creation_is_deferred(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    clients: list[Any] = []

    async def wait_until_configured(*_args: Any, **_kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return SimpleNamespace(id="first-session")

    def factory(sdk: Any) -> Any:
        client = SimpleNamespace(start=wait_until_configured, close=AsyncMock(), sdk=sdk, thread_start=wait_until_configured)
        clients.append(client)
        return client

    engine = CodexEngine(CodexEngineConfig(codex_home=tmp_path, endpoint_api_key="old-key"), client_factory=factory)
    starting = asyncio.create_task(engine.start())
    await asyncio.wait_for(entered.wait(), 2)
    await engine.apply_endpoint("https://second.invalid/v1", "second-key")
    release.set()
    await starting
    assert await engine.flush_pending_reload()
    assert clients[-1].sdk.env["CODEX_TG_API_KEY"] == "second-key"
    entered.clear()
    release.clear()
    creating = asyncio.create_task(engine.create_session(cwd=str(workspace_root()), workspace_key="first"))
    await asyncio.wait_for(entered.wait(), 2)
    await engine.apply_endpoint("https://third.invalid/v1", "third-key")
    clients[-1].close.assert_not_called()
    release.set()
    session = await creating
    assert await engine.flush_pending_reload()
    assert clients[-1].sdk.env["CODEX_TG_API_KEY"] == "third-key"
    stale = TurnRequest(session=session, prompt="example", workspace_key="first", metadata={
        "endpoint": {"engine": "codex", "base_url": "https://second.invalid/v1", "api_key": "second-key"},
    })
    for run in (engine.run_turn, engine.run_goal):
        with pytest.raises(RuntimeError, match="endpoint changed"):
            await run(stale)
        with pytest.raises(ValueError, match="workspace mismatch"):
            await run(TurnRequest(session=session, prompt="example", workspace_key="other"))
    with pytest.raises(ValueError, match="outside"):
        await engine.resume_session("first-session", cwd=str(tmp_path), workspace_key="first")
    await engine.close()


@pytest.mark.parametrize("revision", [None, {"auth": "login"}, {"api_key": "unbound"}, {"base_url": "https://other.invalid"}])
async def test_claude_bad_revision_cannot_fall_back_to_current_credentials(tmp_path: Path, revision: Any) -> None:
    factory = AsyncMock()
    config = ClaudeEngineConfig(data_dir=tmp_path / "claude", endpoint_api_key="current-key")
    engine = ClaudeEngine(config, process_factory=factory)
    session = await engine.create_session(cwd=str(workspace_root()), workspace_key="one")
    with pytest.raises(ValueError, match="endpoint revision"):
        await engine.run_turn(TurnRequest(session=session, prompt="test", workspace_key="one", metadata={"endpoint": revision}))
    with pytest.raises(ValueError, match="workspace mismatch"):
        await engine.run_turn(TurnRequest(session=session, prompt="test", workspace_key="two"))
    factory.assert_not_awaited()
    assert not list(config.data_dir.glob(".turn-settings-*"))


@pytest.mark.parametrize("operation", ["install", "migrate"])
async def test_keep_read_only_permissions_through_to_both_engines(tmp_path: Path, operation: str) -> None:
    paths = _paths(tmp_path)
    paths.codex_home.mkdir()
    codex = paths.codex_home / "config.toml"
    codex.write_text('default_permissions = ":read-only"\nmodel_provider="openai"\n', encoding="utf-8")
    paths.claude_settings_path.parent.mkdir(parents=True)
    paths.claude_settings_path.write_text(json.dumps({
        "permissions": {"defaultMode": "plan", "deny": ["Read(./secrets)"], "allow": ["Bash"]},
    }), encoding="utf-8")
    if operation == "install":
        initialize_configurations(_claim(codex_auth="login", claude_api_key="test-key"), paths=paths)
    else:
        paths.env_file.write_text("CODEX_TG_AUTH=login\n", encoding="utf-8")
        migrate_configurations(root=paths.root, codex_home=paths.codex_home, env_file=paths.env_file,
                               target_version="4.0.0", config_public_key=paths.root / "fixture.pub")
    assert tomlkit.loads(codex.read_text(encoding="utf-8"))["sandbox_mode"] == "read-only"
    sdk = build_sdk_config(CodexEngineConfig(codex_home=paths.codex_home, endpoint_auth="login"))
    assert 'sandbox_mode="read-only"' in sdk.config_overrides
    assert 'sandbox_mode="workspace-write"' not in sdk.config_overrides

    class ObservedLaunch(Exception):
        pass

    async def observe(*argv: str, **kwargs: Any) -> Any:
        assert kwargs["cwd"] == str(workspace_root())
        assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep"
        settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text(encoding="utf-8"))
        assert settings["permissions"]["deny"] == ["Read(./secrets)", "Edit", "Write", "NotebookEdit"]
        assert "allow" not in settings["permissions"]
        raise ObservedLaunch

    cfg = ClaudeEngineConfig(data_dir=paths.claude_settings_path.parent, endpoint_api_key="synthetic")
    engine = ClaudeEngine(cfg, process_factory=observe)
    session = await engine.create_session(cwd=str(workspace_root()), workspace_key="plan")
    with pytest.raises(ObservedLaunch):
        await engine.run_turn(TurnRequest(session=session, prompt="test", workspace_key="plan"))
    assert not list(cfg.data_dir.glob(".turn-settings-*"))


@pytest.mark.parametrize("inherited", [
    "", '[shell_environment_policy.filters]\n"*"="include"\n',
    '[shell_environment_policy]\ninclude_only=["*"]\n',
], ids=["set", "filters-wildcard", "legacy-wildcard"])
async def test_real_locked_cli_filters_shell_environment_after_local_set(tmp_path: Path, inherited: str) -> None:
    """Check a real command/exec child, without a model request or any live service."""
    home = tmp_path / ".codex"
    home.mkdir()
    cwd = checked_workspace(str(workspace_root()))
    # In 0.173.0 an explicit local `set` runs *after* legacy exclusions.
    denied = (
        "CODEX_TG_API_KEY", "CODEX_TG_DELIVERY_TOKEN", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY",
        "CODEX_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CODEX_TG_UNBOUND_API_KEY",
        "GATEWAY_SECRET", "UNRELATED_FIXTURE",
    )
    (home / "config.toml").write_text(
        "check_for_update_on_startup=false\n[features]\napi_key_model_discovery=false\n"
        + inherited + "[shell_environment_policy.set]\n"
        + "".join(f'{key}="synthetic-only"\n' for key in denied), encoding="utf-8",
    )
    sdk = build_sdk_config(CodexEngineConfig(
        codex_home=home, default_cwd=cwd, endpoint_base_url="http://127.0.0.1:1/v1", endpoint_api_key="synthetic-engine",
        delivery_mcp={"command": sys.executable, "args": ["-I", "-S", "-c", "pass"],
                      "env": {"CODEX_TG_DELIVERY_TOKEN": "synthetic-delivery"}},
    ))
    assert sdk.env and {"CODEX_TG_API_KEY", "CODEX_TG_DELIVERY_TOKEN"}.issubset(sdk.env)
    assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN"}.intersection(sdk.env)
    script = f"import json,os;print(json.dumps([k for k in {('PATH', *denied)!r} if k in os.environ]))"
    async with AsyncCodex(sdk) as client:
        config = await asyncio.wait_for(client._client.request(
            "config/read", {"cwd": cwd, "includeLayers": False}, response_model=ConfigReadResponse,
        ), timeout=15)
        result = await asyncio.wait_for(client._client.request(
            "command/exec", {"command": [sys.executable, "-I", "-S", "-c", script], "cwd": cwd, "timeoutMs": 10000},
            response_model=CommandExecResponse,
        ), timeout=15)
    assert result.exit_code == 0
    assert json.loads(result.stdout) == ["PATH"]
    effective = config.config.model_dump()
    assert effective["allow_login_shell"] is False and effective["features"]["shell_snapshot"] is False
    policy = effective["shell_environment_policy"]
    assert policy["ignore_default_excludes"] is False and policy["experimental_use_profile"] is False
    assert set(denied) == set(policy["set"])
    assert not policy.get("filters")
    assert "PATH" in policy["include_only"] and "*" not in policy["include_only"]
    assert "CODEX_TG_*" in policy["exclude"]
