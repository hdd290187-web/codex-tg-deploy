"""Source bootstrap and signed deployment tests. No systemd, network, host accounts or credentials."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import string
import sys
import tarfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from test_updater import (
    ROOT,
    _build_paths,
    _fake_components,
    _fake_metadata,
    _fake_venv_builder,
    _gen_keypair,
    _make_components_fixture,
    _make_gateway_release,
)

from codex_tg.credentials import Credentials
from codex_tg.storage import UnifiedStorage
from codex_tg.updater import UpdaterPaths, UpdaterService, deployment, host, messages, recovery, workflows
from codex_tg.updater.io_ops import resolve_link_target
from codex_tg.updater.migrate_helper import parse_env_file
from codex_tg.updater.probe import current_version

TOKEN = f"{123456789}:isolated-example-bot-token-only"
SECRET = "matrix-example-synthetic-token"


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("self_host", ROOT / "installer/self_host.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.host, "ENV", tmp_path / "etc/codex-tg.env")
    monkeypatch.setattr(module.host, "ROOT", tmp_path / "opt/codex-tg")
    return module


def test_bilingual_catalogs_preserve_interpolation(monkeypatch: pytest.MonkeyPatch) -> None:
    en, zh = messages.catalog("en"), messages.catalog("zh-CN")
    assert set(en) == set(zh)
    for key in en:
        def placeholders(template: str) -> set[str]:
            return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
        fields = placeholders(en[key])
        assert fields == placeholders(zh[key]), key
        assert en[key] and zh[key]
        assert messages.text(key, "unknown", **dict.fromkeys(fields, "{untrusted}")) == en[key].format_map(dict.fromkeys(fields, "{untrusted}"))
    monkeypatch.setenv("CODEX_TG_LANGUAGE", "zh_CN.UTF-8")
    assert messages.language() == "zh-CN"
    assert messages.text("yes", "en") == "yes"
    assert messages.text("unknown") == "unknown"


@pytest.mark.parametrize(("args", "code"), [
    (["--help"], 0), (["mode", "full"], 2), (["rollback"], 2), (["mode", "workspace", "--accept-full-access"], 2),
    (["install", "--telegram-token", TOKEN], 2), (["install", "--locale", TOKEN], 2),
    (["install", "--claude-bin", "/cli"], 2), (["upgrade", "--bot-language", "en"], 2),
])
def test_local_command_consent_and_secret_free_usage(source: Any, args: list[str], code: int, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        source.parse_args(args)
    assert exc.value.code == code
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err


def test_auth_login_and_api_default_origin(source: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    config: dict[str, Any] = {"telegram_bot_token": TOKEN, "owner_id": 10001}
    monkeypatch.setattr(source, "read_settings", lambda _: dict(config))
    monkeypatch.setattr(source, "verify_bot", lambda *_: "matrix_bot")
    args = source.parse_args(["install", "--locale", "zh-CN"])
    assert args.auth == "login" and args.bot_language is None
    login = source.make_claim(args, "4.0.0")
    assert login["allowed_user_id"] == login["allowed_chat_id"] == 10001
    assert login["codex_auth"] == "login" and not login.get("api_key") and not login.get("base_url")
    config["api_key"] = SECRET
    with pytest.raises(RuntimeError, match="LOGIN_API_CONFLICT"):
        source.make_claim(args, "4.0.0")
    api = source.parse_args(["install", "--auth", "api_key", "--bot-language", "en"])
    assert api.bot_language == "en"
    assert source.make_claim(api, "4.0.0")["base_url"] == "https://api.openai.com/v1"
    config["base_url"] = "https://relay.example.invalid/v1"
    assert source.make_claim(api, "4.0.0")["base_url"] == config["base_url"]
    config["owner_id"] = True
    with pytest.raises(RuntimeError, match="INVALID_OWNER_ID"):
        source.make_claim(api, "4.0.0")


def test_webhook_requires_exact_confirmation_and_keeps_pending_updates(source: Any, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    responses: dict[str, Any] = {"getMe": {"is_bot": True, "username": "matrix_bot"},
                                  "getWebhookInfo": {"url": "https://example.invalid/secret-path"}, "deleteWebhook": True}
    def request(token: str, method: str, **kwargs: Any) -> Any:
        assert token == TOKEN
        calls.append((method, kwargs))
        return responses[method]
    settings = {"telegram_bot_token": TOKEN}
    assert source.verify_bot(settings, "verify-bot", None, request=request) == "matrix_bot"
    for action, confirm in (("install", None), ("takeover", "wrong_bot"), ("install", "matrix_bot")):
        with pytest.raises(RuntimeError, match="WEBHOOK_PRESENT"):
            source.verify_bot(settings, action, confirm, request=request)
    assert all(method in {"getMe", "getWebhookInfo"} for method, _ in calls)
    source.verify_bot(settings, "takeover", "matrix_bot", request=request)
    assert calls[-1] == ("deleteWebhook", {"drop_pending_updates": False})
    responses["getWebhookInfo"] = {}
    with pytest.raises(RuntimeError, match="WEBHOOK_UNKNOWN"):
        source.verify_bot(settings, "install", None, request=request)
    output = capsys.readouterr()
    for secret in (TOKEN, "secret-path"):
        assert secret not in output.out + output.err


def test_private_owner_binding_rejects_foreign_chat_bot_and_expired_challenge(source: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source.secrets, "token_urlsafe", lambda _: "example-nonce")
    def request(_token: str, method: str, **kwargs: Any) -> list[dict[str, object]]:
        assert method == "getUpdates" and kwargs["allowed_updates"] == ["message"]
        return [{"update_id": i, "message": {"chat": {"type": kind, "id": chat}, "from": {"id": user, "is_bot": bot},
                   "text": "/start " + nonce}} for i, (kind, chat, user, bot, nonce) in enumerate([
                        ("group", 1, 1, False, "example-nonce"), ("private", 2, 3, False, "example-nonce"),
                        ("private", 4, 4, True, "example-nonce"), ("private", 5, 5, False, "other"),
                        ("private", 10001, 10001, False, "example-nonce")])]
    assert source.bind_owner(TOKEN, "matrix_bot", request=request) == (10001, 5)
    deadlines = iter([0, 121])
    monkeypatch.setattr(source, "time", argparse.Namespace(monotonic=lambda: next(deadlines)))
    with pytest.raises(RuntimeError, match="BINDING_EXPIRED"):
        source.bind_owner(TOKEN, "matrix_bot", request=request)


@pytest.mark.parametrize("together", [True, False])
def test_binding_consumes_only_through_challenge_and_never_rewinds_state(
    source: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, together: bool,
) -> None:
    from codex_tg.updater.config_init import initialize_configurations

    monkeypatch.setattr(source.secrets, "token_urlsafe", lambda _: "local-proof")
    owner = {"id": 10001, "is_bot": False}
    private = {"id": 10001, "type": "private"}
    start = "/start local-proof"
    events: list[dict[str, Any]] = [{"update_id": index, "message": {"from": owner, "chat": private, "text": message}}
              for index, message in enumerate(("old task", start, start, "/status"), 40)]
    events[1]["message"]["forward_date"] = 123
    seen = []

    def poll(_token: str, method: str, **kwargs: Any) -> list[dict[str, Any]]:
        assert method == "getUpdates"
        seen.append(kwargs["offset"])
        return events if together else events[:2] if len(seen) == 1 else events[2:]

    bind = source.bind_owner
    monkeypatch.setattr(source, "bind_owner", lambda token, bot: bind(token, bot, request=poll))
    monkeypatch.setattr(source, "read_settings", lambda _: {"telegram_bot_token": TOKEN})
    monkeypatch.setattr(source, "verify_bot", lambda *_: "matrix_bot")
    claim = source.make_claim(source.parse_args(["install"]), "4.0.0")
    assert claim["allowed_user_id"] == claim["allowed_chat_id"] == 10001
    assert claim["telegram_offset"] == 43 and seen == ([0] if together else [0, 42])
    paths = UpdaterPaths(root=tmp_path / "isolated", codex_home=tmp_path / "home", env_file=tmp_path / "service.env")
    initialize_configurations(claim, paths=paths)
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.inbox.get_offset() == 43
        assert storage.inbox.next_received() is None
        storage.inbox.enqueue_batch([], 44)
    initialize_configurations(claim, paths=paths)
    legacy = dict(claim)
    del legacy["telegram_offset"]
    initialize_configurations(legacy, paths=paths)
    with UnifiedStorage(paths.database_path) as storage:
        assert storage.inbox.get_offset() == 44
    for value in (-1, 2**63, True, "43", None):
        with pytest.raises(ValueError, match="INVALID_TELEGRAM_OFFSET"):
            initialize_configurations({**claim, "telegram_offset": value}, paths=paths)


def test_noninteractive_owner_will_not_consume_old_updates(source: Any) -> None:
    config = {"telegram_bot_token": TOKEN, "owner_id": 10001}
    info: dict[str, Any] = {"url": ""}

    def request(_token: str, method: str, **kwargs: object) -> dict[str, Any]:
        assert method in ("getMe", "getWebhookInfo")
        return info if method == "getWebhookInfo" else {"is_bot": True, "username": "matrix_bot"}

    for count in (None, 2, False, -1):
        info["pending_update_count"] = count
        assert source.verify_bot(config, "verify-bot", None, request=request) == "matrix_bot"
        with pytest.raises(RuntimeError, match="PENDING_BOT_UPDATES"):
            source.verify_bot(config, "install", None, request=request)
    info["pending_update_count"] = 0
    assert source.verify_bot(config, "install", None, request=request) == "matrix_bot"


def test_source_staging_includes_runtime_catalogs_and_only_pinned_dependencies(source: Any, tmp_path: Path) -> None:
    version = source.source_version()
    stage = tmp_path / "stage"
    source.copy_source(stage, version)
    for locale in ("zh-CN", "en"):
        for directory in ("codex_tg/locales", "codex_tg/locales/runtime", "codex_tg/updater/locales"):
            assert json.loads((stage / directory / f"{locale}.json").read_bytes())
    assert (stage / "bin/codex-tg-gateway").is_file()
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        assert (stage / name).read_bytes() == (source.SOURCE / "gateway" / name).read_bytes()
        if os.name != "nt":
            assert (stage / name).stat().st_mode & 0o777 == 0o644
    assert (stage / "VERSION").read_text("ascii").strip() == version
    assert not any(item.suffix in {".pyc", ".env", ".pem"} for item in stage.rglob("*"))
    lock = stage / "requirements.lock"
    for value in ("foo>=1", "-r untrusted", "foo==1\nfoo==1", "openai-codex==1\nopenai-codex-cli-bin==2"):
        lock.write_text(value, encoding="ascii")
        with pytest.raises(RuntimeError):
            source.validate_lock(lock)


def test_signed_offline_upgrade_uses_pinned_ed25519_and_rejects_corruption(source: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private, pub = _gen_keypair(tmp_path)
    archive, manifest, signature = _make_gateway_release(tmp_path, "4.0.0", private)
    if os.name == "nt" and not shutil.which("openssl"):
        git = Path(shutil.which("git") or "").resolve()
        monkeypatch.setenv("PATH", str(git.parents[1] / "usr/bin") + os.pathsep + os.environ["PATH"])
    # Filesystem ownership is enforced by the VM matrix. Test signatures using real OpenSSL here.
    monkeypatch.setattr(source.host, "check_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(source.host, "check_directory", lambda *_a, **_kw: None)
    native = host.clean_build_env(os.environ)
    monkeypatch.setattr(source.host, "clean_build_env", lambda _: native)
    stage = tmp_path / "verified"
    stage.mkdir()
    assert source.verify_upgrade(manifest, pub, stage) == "4.0.0"
    assert (stage / "verified-release.pub").read_bytes() == pub.read_bytes()
    pinned = source.host.ENV.with_name("codex-tg-release.pub")
    pinned.parent.mkdir()
    pinned.write_bytes(pub.read_bytes())
    untrusted = tmp_path / "other"
    untrusted.mkdir()
    other_private, other_key = _gen_keypair(untrusted)
    stage = tmp_path / "rejected"
    stage.mkdir()
    signature.write_bytes(other_private.sign(manifest.read_bytes()))
    with pytest.raises(RuntimeError, match="STEP_FAILED|SIGNATURE"):
        source.verify_upgrade(manifest, other_key, stage)
    signature.write_bytes(private.sign(manifest.read_bytes()))
    archive.write_bytes(archive.read_bytes() + b"tamper")
    with pytest.raises(RuntimeError, match="SHA256_MISMATCH"):
        source.verify_upgrade(manifest, None, stage)
    assert not list(stage.iterdir())


@pytest.mark.parametrize(("name", "kind"), [("../escape", tarfile.REGTYPE), ("/absolute", tarfile.DIRTYPE),
    ("link", tarfile.SYMTYPE), ("hard", tarfile.LNKTYPE), ("pipe", tarfile.FIFOTYPE), ("win\\name", tarfile.REGTYPE)])
def test_archive_never_materializes_links_or_special_files(tmp_path: Path, name: str, kind: bytes) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        item = tarfile.TarInfo(name)
        item.type = kind
        bundle.addfile(item)
    archive.seek(0)
    dest = tmp_path / "extracted"
    dest.mkdir()
    with tarfile.open(fileobj=archive, mode="r:gz") as bundle, pytest.raises(RuntimeError):
        host.extract_release(bundle, dest)
    assert not list(dest.iterdir()) and not (tmp_path / "escape").exists()


def test_preflight_port_and_build_environment() -> None:
    for invalid in (0, 1, 1023, 65536):
        with pytest.raises(RuntimeError, match="INVALID_HEALTH_PORT"):
            host.assert_port_free(invalid)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        with pytest.raises(RuntimeError, match="PORT_IN_USE"):
            host.assert_port_free(port)
    host.assert_port_free(port)
    forbidden = {"CODEX_TG_API_KEY", "ANTHROPIC_AUTH_TOKEN", "TELEGRAM_BOT_TOKEN", "PIP_EXTRA_INDEX_URL", "HTTPS_PROXY", "LD_PRELOAD", "PYTHONPATH"}
    assert not forbidden.intersection(host.clean_build_env(dict.fromkeys(forbidden, SECRET)))


def test_policy_separates_terminal_locale_from_bot_and_blocks_template_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    monkeypatch.setenv("CODEX_TG_LANGUAGE", "zh-CN")
    injected = {"CODEX_TG_EXECUTION_MODE": "full", "CODEX_TG_WORKSPACE_ROOT": "/", "LD_PRELOAD": "unsafe",
                "CODEX_TG_LANGUAGE": "zh-CN", "CODEX_TG_BOT_LANGUAGE": "zh-CN"}
    kw: dict[str, Any] = dict(version="4.0.0", auth="login", claude=False, legacy=False)
    values = deployment.apply_policy(injected, previous={}, **kw)
    assert "CODEX_TG_LANGUAGE" not in values and "CODEX_TG_BOT_LANGUAGE" not in values
    assert values["CODEX_TG_EXECUTION_MODE"] == "workspace" and values["CODEX_TG_ENABLE_CLAUDE"] == "0"
    assert values["CODEX_TG_AUTH"] == "login" and values["CODEX_TG_TIMEZONE"] == "UTC"
    assert values["CODEX_TG_WORKSPACE_ROOT"] == str(host.HOME / "workspaces") and "LD_PRELOAD" not in values
    assert deployment.apply_policy({}, previous={}, bot_language="en", **kw)["CODEX_TG_BOT_LANGUAGE"] == "en"
    assert deployment.apply_policy({}, previous=injected, **kw)["CODEX_TG_EXECUTION_MODE"] == "full"
    old = deployment.apply_policy({}, previous=injected, **{**kw, "legacy": True})
    assert old["CODEX_TG_EXECUTION_MODE"] == "workspace" and old["CODEX_TG_BOT_LANGUAGE"] == "zh-CN"
    assert old["CODEX_TG_TIMEZONE"] == "Asia/Shanghai"
    assert "CODEX_TG_UNBOUND_API_KEY" not in deployment.apply_policy({"CODEX_TG_UNBOUND_API_KEY": SECRET}, previous={}, **kw)


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_check_after_restart_allows_slow_readiness_without_claiming_model_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], locale: str,
) -> None:
    from codex_tg.updater import probe

    paths = isolated_paths(tmp_path)
    (paths.root / "installation.json").write_bytes(b"{}")
    deployment.write_env(paths.env_file, {"CODEX_TG_AUTH": "login", "CODEX_TG_ENABLE_CLAUDE": "0"})
    monkeypatch.setenv("CODEX_TG_LANGUAGE", locale)
    monkeypatch.setattr(deployment, "current_version", lambda _: "4.0.0")
    credentials = Credentials(paths.credentials_path)
    credentials.save("codex", "", "", "login")
    charge_warning = "Model requests may cost money" if locale == "en" else "模型请求可能产生费用"
    detail = "Login required"
    elapsed = 0.0

    def wait(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    def fetch(_url: str) -> str:
        if elapsed < 3:
            raise ConnectionRefusedError
        return json.dumps({"version": "4.0.0", "db": True, "gateway": "ok",
                           "engines": {"codex": {"healthy": True, "detail": detail}}})

    def health(version: str, **kw: Any) -> dict[str, Any]:
        return probe.wait_healthy(version, check_service_active=lambda: True, fetch_health=fetch, sleeper=wait, **kw)

    monkeypatch.setattr(deployment, "wait_healthy", health)
    deployment.perform(argparse.Namespace(action="check"), paths)
    output = capsys.readouterr().out
    assert 3 <= elapsed <= 10
    assert "4.0.0" in output and "/status" in output and "/diagnose" in output
    assert "login status" in output and "summary of the workspace" not in output and "概述工作区" not in output
    assert "CODEX_TG_SELFTEST_OK" not in output
    assert charge_warning in output

    detail = "Signed in"
    deployment.perform(argparse.Namespace(action="check"), paths)
    signed_in = capsys.readouterr().out
    assert "login status" in signed_in and charge_warning in signed_in
    assert "CODEX_TG_SELFTEST_OK" not in signed_in and detail not in signed_in

    # A local rebind leaves the bootstrap environment in login mode.
    credentials.save("codex", "https://provider.invalid/v1", SECRET)
    detail = "Ready"
    deployment.perform(argparse.Namespace(action="check"), paths)
    api_output = capsys.readouterr().out
    assert "login status" not in api_output and "/status" in api_output
    assert "API" in api_output and charge_warning in api_output
    assert SECRET not in api_output and "provider.invalid" not in api_output


def test_mode_fails_closed_on_enable_and_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pub = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub)
    commands: list[str] = []
    monkeypatch.setattr(deployment, "systemctl", lambda cmd, *_a, **_kw: commands.append(cmd))
    monkeypatch.setattr(deployment, "check", lambda _: (_ for _ in ()).throw(RuntimeError("health failed")))
    monkeypatch.setattr(deployment, "require_idle_for_grant", lambda _: None)
    args = argparse.Namespace(mode="full", accept_full_access=False)
    before = paths.env_file.read_bytes()
    with pytest.raises(RuntimeError, match="FULL_ACCESS_REQUIRES"):
        deployment.change_mode(paths, args)
    assert commands == []
    args.accept_full_access = True
    with pytest.raises(RuntimeError, match="health failed"):
        deployment.change_mode(paths, args)
    assert commands == ["is-active", "restart", "restart"] and paths.env_file.read_bytes() == before
    deployment.write_env(paths.env_file, {"CODEX_TG_EXECUTION_MODE": "full"})
    args.mode = "workspace"
    with pytest.raises(RuntimeError, match="health failed"):
        deployment.change_mode(paths, args)
    assert commands[-1] == "stop"
    assert parse_env_file(paths.env_file)["CODEX_TG_EXECUTION_MODE"] == "workspace"


@pytest.mark.parametrize("action", ["mode", "uninstall"])
def test_live_gateway_blocks_grant_and_uninstall_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    from codex_tg.updater import io_ops

    events = fake_host(monkeypatch)
    paths = isolated_paths(tmp_path)
    args = signed_unconfigured(tmp_path, paths)
    args.action, args.mode, args.accept_full_access = action, "full", True
    events.clear()
    marker = paths.root / "installation.json"
    before = {f: f.read_bytes() for f in (paths.env_file, paths.service_unit, marker)}

    def blocked(path: Path) -> None:
        assert path == paths.data_dir / "activity.lock"
        raise RuntimeError("GATEWAY_BUSY")

    monkeypatch.setattr(io_ops, "shared_state_lock", blocked)
    with pytest.raises(RuntimeError, match="GATEWAY_BUSY"):
        deployment.perform(args, paths)
    assert not events and all(path.read_bytes() == data for path, data in before.items())
    if action == "mode":
        deployment.write_env(paths.env_file, {"CODEX_TG_EXECUTION_MODE": "full"})
        args.mode = "workspace"
        deployment.perform(args, paths)
        assert parse_env_file(paths.env_file)["CODEX_TG_EXECUTION_MODE"] == "workspace"
        assert events == ["restart", "health"]


@pytest.mark.parametrize("code", [1, 2, -1, 64])
def test_grant_inspector_process_failures_are_not_reported_as_a_busy_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    import subprocess

    paths = isolated_paths(tmp_path)
    monkeypatch.setattr(host, "service_identity", lambda: {})
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-no-inheritance")

    def failed(cmd: list[str], *, env: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert "OPENAI_API_KEY" not in env and "-IBS" in cmd
        return subprocess.CompletedProcess(cmd, code, b"", b"synthetic launch failure")

    monkeypatch.setattr(deployment.subprocess, "run", failed)
    with pytest.raises(RuntimeError, match="^QUEUE_CHECK_FAILED$"):
        deployment.require_idle_for_grant(paths)


def test_full_access_aborts_if_work_is_queued_when_gateway_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_tg.storage import UnifiedStorage

    events = fake_host(monkeypatch)
    paths = isolated_paths(tmp_path)
    args = signed_unconfigured(tmp_path, paths)
    args.action, args.mode, args.accept_full_access = "mode", "full", True
    before = paths.env_file.read_bytes()
    with UnifiedStorage(paths.database_path) as store:
        store.inbox.enqueue_batch([(10001, b"synthetic pending update", True)], 10002)
    events.clear()

    def controls(action: str, *_args: str, **_kwargs: Any) -> bool:
        events.append(action)
        return True

    monkeypatch.setattr(deployment, "systemctl", controls)
    monkeypatch.setattr(host, "service_identity", lambda: {})
    with pytest.raises(RuntimeError, match="PENDING_GATEWAY_WORK"):
        deployment.change_mode(paths, args)
    assert paths.env_file.read_bytes() == before
    assert events == ["is-active", "stop", "start"]


def test_signed_upgrade_restores_sqlite_vault_and_unit_after_startup_failure(tmp_path: Path) -> None:
    private, pub = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub)
    old = resolve_link_target(paths.current)
    archive, manifest, signature = _make_gateway_release(tmp_path, "4.0.0", private)
    components, component_sig, _ = _make_components_fixture(tmp_path, private)
    mapping = {"latest.json": manifest, "latest.json.sig": signature, archive.name: archive,
               "components.json": components, "components.json.sig": component_sig}
    calls: list[str] = []
    def record(args: Sequence[str]) -> int:
        calls.append(args[0])
        return 0
    def download(url: str, path: Path, limit: int) -> int:
        data = mapping[url.rsplit("/", 1)[-1]].read_bytes()
        assert len(data) <= limit
        return path.write_bytes(data)
    def check(version: str) -> dict[str, Any]:
        if version == "4.0.0":
            with closing(sqlite3.connect(paths.database_path)) as db:
                db.execute("CREATE TABLE new_schema (x)")
                db.commit()
            paths.credentials_path.write_bytes(b"changed")
            raise RuntimeError("unhealthy")
        return {"gateway": "ok"}
    original = {p: p.read_bytes() for p in (paths.credentials_path, paths.database_path, paths.service_unit, paths.env_file)}
    service = UpdaterService(paths, "https://example.invalid", env={"CODEX_TG_LANGUAGE": "en"},
        downloader=download, systemctl=record, venv_builder=_fake_venv_builder,
        notifier=lambda _: True, backup_runner=lambda *_: None, selftest_runner=lambda *_a, **_kw: None, health_checker=check,
        codex_components_prober=lambda *_: _fake_components())
    component_sig.write_bytes(b"x" * 64)
    with pytest.raises(RuntimeError, match="signature"):
        service.update_gateway()
    assert not calls and resolve_link_target(paths.current) == old
    component_sig.write_bytes(private.sign(components.read_bytes()))
    with pytest.raises(RuntimeError, match="rolled back"):
        service.update_gateway()
    assert resolve_link_target(paths.current) == old and current_version(paths) == "3.0.0"
    assert all(path.read_bytes() == data for path, data in original.items())
    assert not (paths.root / "pending.json").exists()
    assert calls.count("restart") == 2


def test_codex_activation_error_does_not_roll_back_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    private, pub = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub)
    components, signature, _ = _make_components_fixture(tmp_path, private)
    def download(url: str, path: Path, _limit: int) -> int:
        return path.write_bytes((signature if url.endswith(".sig") else components).read_bytes())
    def fail_before_swap(*_args: object) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(workflows, "activate_runtime_venv", fail_before_swap)
    service = UpdaterService(paths, "https://example.invalid", env={"CODEX_TG_LANGUAGE": "en"},
        downloader=download, systemctl=lambda _args: 0, venv_builder=_fake_venv_builder,
        notifier=lambda _: True, backup_runner=lambda *_: None, selftest_runner=lambda *_a, **_kw: None,
        codex_components_prober=lambda *_: _fake_components(), health_checker=lambda _: {})
    with pytest.raises(RuntimeError, match="disk full"):
        service.update_codex()
    assert (paths.current / ".venv/marker").read_bytes() == b"old-venv"


def deployment_args(work: Path, action: str = "install") -> argparse.Namespace:
    return argparse.Namespace(action=action, stage=work / "stage", env_file=work / "candidate.env", public_key=None,
                              config_key=None, claude_bin=None, claude_sha256=None, claim=None, release_base=None,
                              auth=None, bot_language=None, codex_only=False, accept_rollback=False)


def isolated_paths(root: Path) -> UpdaterPaths:
    paths = UpdaterPaths(root=root / "app", codex_home=root / "home/.codex", env_file=root / "etc/service.env",
                         release_public_key=root / "etc/release.pub", config_public_key=root / "etc/config.pub",
                         cli_wrapper=root / "bin/codex", updater_bin=root / "bin/updater",
                         service_unit=root / "units/gateway.service", update_unit=root / "units/update.service")
    paths.root.mkdir()
    paths.codex_home.mkdir(parents=True)
    return paths


def make_stage(stage: Path, version: str) -> None:
    (stage / "bin").mkdir(parents=True, exist_ok=True)
    (stage / "systemd").mkdir(exist_ok=True)
    (stage / "codex_tg").mkdir(exist_ok=True)
    for name in ("app.py", "components.py"):
        (stage / "codex_tg" / name).touch()
    (stage / "VERSION").write_text(version, encoding="ascii")
    (stage / "codex_tg/updater").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "gateway/codex_tg/updater/update_request.py", stage / "codex_tg/updater/update_request.py")
    _fake_metadata(stage)
    for name in (host.SERVICE, host.UPDATE, host.REQUEST_SOCKET, host.REQUEST_HANDLER):
        shutil.copyfile(ROOT / "gateway/systemd" / name, stage / "systemd" / name)
    for binary in ("codex-tg-updater", "codex-tg-manage", "codex-tg-gateway", "codex-tg-selftest"):
        shutil.copyfile(ROOT / "gateway/bin" / binary, stage / "bin" / binary)
    _fake_venv_builder(stage, stage / ".venv", {})


def fake_host(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    events: list[str] = []
    def control(action: str, *_a: str, **_kw: Any) -> bool:
        events.append(action)
        return action not in {"is-active", "is-enabled"} or "restart" in events
    monkeypatch.setattr(deployment, "systemctl", control)
    monkeypatch.setattr(deployment, "prepare_home", lambda *_: events.append("prepare"))
    monkeypatch.setattr(host, "account_ids", lambda **_kw: (1001, 1001))
    monkeypatch.setattr(host, "private_tree", lambda *_: None)
    monkeypatch.setattr(deployment, "run_selftest", lambda *_: events.append("selftest"))
    monkeypatch.setattr(deployment, "check", lambda *_a, **_kw: events.append("health"))
    return events


@pytest.mark.parametrize("auth", ["login", "api"])
def test_real_configuration_transaction_and_rollback_without_systemd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth: str) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = deployment_args(tmp_path)
    make_stage(args.stage, "4.0.0")
    args.auth = auth
    args.claim = tmp_path / "claim.json"
    claim: dict[str, Any] = dict(telegram_bot_token=TOKEN, allowed_user_id=10001, allowed_chat_id=10001,
                                 gateway_version="4.0.0", release_base_url="", execution_mode="full")
    if auth == "api":
        claim.update(api_key=SECRET, codex_auth_mode="official")
        args.bot_language = "en"
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    deployment.perform(args, paths)
    assert events.index("selftest") < events.index("restart") < events.index("health")
    assert current_version(paths) == "4.0.0" and paths.database_path.is_file()
    assert not (paths.root / "pending.json").exists()
    env = parse_env_file(paths.env_file)
    entry = Credentials(paths.credentials_path).get("codex")
    assert env["CODEX_TG_AUTH"] == entry["auth"] == ("login" if auth == "login" else "api_key")
    assert env.get("CODEX_TG_BOT_LANGUAGE") == args.bot_language and "CODEX_TG_LANGUAGE" not in env
    assert env["CODEX_TG_EXECUTION_MODE"] == "workspace" and env["CODEX_TG_ENABLE_CLAUDE"] == "0"
    assert env["CODEX_TG_DATABASE"] == str(paths.database_path)
    assert entry["base_url"] == ("" if auth == "login" else "https://api.openai.com/v1")
    assert not (paths.codex_home / ".env").exists()
    assert "User=codex-tg" in paths.service_unit.read_text("utf8")
    assert "User=root" in paths.update_unit.read_text("utf8")
    assert TOKEN not in paths.cli_wrapper.read_text("utf8")
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        deployment.perform(args, paths)
    with pytest.raises(RuntimeError, match="NO_EARLIER_RELEASE"):
        deployment.perform(argparse.Namespace(action="rollback", accept_rollback=True), paths)
    preserved = {path: path.read_bytes() for path in (paths.env_file, paths.credentials_path, paths.database_path,
                                                     paths.codex_home / "config.toml", paths.service_unit, paths.update_unit)}
    if auth == "api":
        monkeypatch.setattr(host, "service_identity", lambda: {})
        deployment.change_mode(paths, argparse.Namespace(mode="full", accept_full_access=True))
    args = deployment_args(tmp_path, "upgrade")
    make_stage(args.stage, "4.0.1")
    deployment.perform(args, paths)
    assert current_version(paths) == "4.0.1"
    if auth == "api":
        assert parse_env_file(paths.env_file)["CODEX_TG_EXECUTION_MODE"] == "full"
        deployment.change_mode(paths, argparse.Namespace(mode="workspace", accept_full_access=False))
    paths.credentials_path.write_bytes(b"changed after upgrade")
    with closing(sqlite3.connect(paths.database_path)) as conn:
        conn.execute("CREATE TABLE later (test)")
        conn.commit()
    args.action = "rollback"
    with pytest.raises(RuntimeError, match="ROLLBACK_CONFIRMATION_REQUIRED"):
        deployment.perform(args, paths)
    args.accept_rollback = True
    deployment.perform(args, paths)
    assert current_version(paths) == "4.0.0"
    assert parse_env_file(paths.env_file)["CODEX_TG_EXECUTION_MODE"] == "workspace"
    assert all(path.read_bytes() == value for path, value in preserved.items())
    marker = paths.root / "installation.json"
    receipt = json.loads(marker.read_bytes())
    args.action = "uninstall"
    deployment.perform(args, paths)
    assert not paths.service_unit.exists() and not paths.cli_wrapper.exists() and not paths.updater_bin.exists()
    assert all(path.read_bytes() == value for path, value in preserved.items() if path not in (paths.service_unit, paths.update_unit))
    assert json.loads(marker.read_bytes())["uninstalled"] is True
    events.clear()
    paths.cli_wrapper.write_bytes(b"reserved by another package")
    deployment.perform(args, paths)
    assert not events and paths.cli_wrapper.read_bytes() == b"reserved by another package"
    with pytest.raises(RuntimeError, match="RESUME_INSTALLATION_FIRST"):
        deployment.perform(deployment_args(tmp_path, "upgrade"), paths)
    args = deployment_args(tmp_path, "resume")
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        deployment.perform(args, paths)
    assert paths.cli_wrapper.read_bytes() == b"reserved by another package"
    paths.cli_wrapper.unlink()
    app = paths.current / "codex_tg/app.py"
    app.unlink()
    with pytest.raises(RuntimeError, match="INCOMPLETE_INSTALLATION"):
        deployment.perform(args, paths)
    app.touch()
    deployment.write_env(paths.env_file, {**env, "CODEX_TG_EXECUTION_MODE": "full"})
    def fail_probe(*_: object) -> None:
        raise RuntimeError("forced resume failure")
    with monkeypatch.context() as patch:
        patch.setattr(deployment, "run_selftest", fail_probe)
        with pytest.raises(RuntimeError, match="forced resume failure"):
            deployment.perform(args, paths)
    assert not any(path.exists() for path in deployment.managed_commands(paths))
    assert json.loads(marker.read_bytes())["uninstalled"] is True
    assert parse_env_file(paths.env_file)["CODEX_TG_EXECUTION_MODE"] == "full"
    assert current_version(paths) == "4.0.0" and not (paths.root / "pending.json").exists()
    events.clear()
    deployment.perform(args, paths)
    assert events.index("selftest") < events.index("restart") < events.index("health")
    assert all(path.is_file() for path in deployment.managed_commands(paths))
    assert json.loads(marker.read_bytes()) == receipt
    assert all(path.read_bytes() == value for path, value in preserved.items())
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        deployment.perform(args, paths)


@pytest.mark.parametrize("removed", [True, False])
def test_repeated_install_uses_retained_manager(source: Any, monkeypatch: pytest.MonkeyPatch, removed: bool) -> None:
    manager = source.host.ROOT / "current/bin/codex-tg-manage"
    manager.parent.mkdir(parents=True)
    manager.touch()
    (source.host.ROOT / "installation.json").write_bytes(json.dumps({"uninstalled": removed}).encode())
    monkeypatch.setattr(source, "os", argparse.Namespace(umask=lambda _: None, environ={}))
    monkeypatch.setattr(source.host, "check_dependencies", lambda: None)
    monkeypatch.setattr(source.host, "require_root", lambda: None)
    monkeypatch.setattr(source.host, "check_layout", lambda **_: None)
    calls: list[list[str]] = []
    monkeypatch.setattr(source, "run_checked", lambda command, *_a, **_kw: calls.append(command))
    monkeypatch.setattr(source, "make_claim", lambda *_: pytest.fail("repeated install must not read new credentials"))
    source.run(source.parse_args(["install", "--config", "unused", "--auth", "api"]))
    assert calls == [[str(source.host.ROOT / "current/.venv/bin/python"), "-I", "-B", str(manager), "resume" if removed else "check"]]


def test_signed_claim_conflict_restores_files_and_can_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = deployment_args(tmp_path, "deploy")
    _, args.public_key = _gen_keypair(tmp_path)
    make_stage(args.stage, "4.0.0")
    args.auth = "login"
    args.claim = tmp_path / "claim.json"
    args.claim.write_text(json.dumps(dict(telegram_bot_token=TOKEN, allowed_user_id=10001, allowed_chat_id=10001,
        gateway_version="4.0.0", release_base_url="https://example.invalid/", codex_auth_mode="official", api_key=SECRET)), encoding="utf-8")
    with pytest.raises(RuntimeError, match="AUTH_CLAIM_CONFLICT"):
        deployment.perform(args, paths)
    assert "restart" not in events and not paths.current.exists() and not paths.env_file.exists()
    assert (paths.root / "failed-install.json").is_file() and not (paths.root / "pending.json").exists()
    args.auth = "api"
    deployment.perform(args, paths)
    assert resolve_link_target(paths.current) == paths.releases / "4.0.0"
    assert not (paths.root / "failed-install.json").exists()
    assert parse_env_file(paths.env_file)["CODEX_TG_AUTH"] == "api_key"


def test_previous_database_and_legacy_configuration_survive_failed_selftest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pub = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub)
    events = fake_host(monkeypatch)
    events.append("restart")
    deployment.write_env(paths.env_file, {"TELEGRAM_BOT_TOKEN": TOKEN, "CODEX_TG_API_KEY": SECRET,
        "ALLOWED_USER_ID": "10001", "ALLOWED_CHAT_ID": "10001", "CODEX_TG_EXECUTION_MODE": "full"})
    (paths.codex_home / "config.toml").write_text('sandbox_mode = "danger-full-access"\n', encoding="utf-8")
    before = {p: p.read_bytes() for p in (paths.database_path, paths.credentials_path, paths.env_file,
             paths.codex_home / "config.toml", paths.cli_wrapper, paths.service_unit)}
    args = deployment_args(tmp_path, "migrate")
    make_stage(args.stage, "4.0.0")
    def fail_probe(_release: Path, values: dict[str, str]) -> None:
        assert values["CODEX_TG_EXECUTION_MODE"] == "workspace"
        assert values["CODEX_TG_BOT_LANGUAGE"] == "zh-CN" and values["CODEX_TG_TIMEZONE"] == "Asia/Shanghai"
        assert SECRET not in values.values()
        paths.database_path.write_bytes(b"new incompatible schema")
        raise RuntimeError("intentional selftest failure")
    monkeypatch.setattr(deployment, "run_selftest", fail_probe)
    with pytest.raises(RuntimeError, match="intentional selftest failure"):
        deployment.perform(args, paths)
    assert current_version(paths) == "3.0.0"
    assert all(path.read_bytes() == data for path, data in before.items())
    assert events.count("restart") == 2
    assert not (paths.root / "pending.json").exists()
    assert not (paths.releases / "4.0.0").exists()
    assert next((paths.root / "backups").glob("recovery-*/environment")).read_bytes() == before[paths.env_file]


def test_invalid_snapshot_and_pending_receipt_block_changes(tmp_path: Path) -> None:
    paths = isolated_paths(tmp_path)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        recovery.restore(paths, tmp_path / "outside")
    (paths.root / "pending.json").write_bytes(b'{"previous":"../untrusted"}')
    for action in ("mode", "upgrade", "check", "uninstall"):
        with pytest.raises(RuntimeError, match="PENDING_RECOVERY"):
            deployment.perform(deployment_args(tmp_path, action), paths)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        deployment.perform(argparse.Namespace(action="rollback", accept_rollback=True), paths)


def test_process_identity_rejects_root_capabilities_or_supplementary_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    status = "Uid: 91 91 91 91\nGid: 92 92 92 92\nGroups: 92\nCapEff: 0000\nCapPrm: 0000\nCapAmb: 0000\nNoNewPrivs: 1\n"
    host.verify_process(status, 91, 92)
    for before, after in (("91 91", "91 0"), ("92 92", "92 0"), ("Groups: 92", "Groups: 92 0"),
                          ("CapEff: 0000", "CapEff: 0001"), ("CapPrm: 0000", "CapPrm: 0020"),
                          ("CapAmb: 0000", "CapAmb: 0100"), ("NoNewPrivs: 1", "NoNewPrivs: 0")):
        with pytest.raises(RuntimeError, match="PRIVILEGE_MISMATCH"):
            host.verify_process(status.replace(before, after), 91, 92)
    monkeypatch.setattr(host, "account_ids", lambda: (91, 92))
    monkeypatch.setattr(host, "subprocess", argparse.Namespace(check_output=lambda *_a, **_kw: b"0"))
    with pytest.raises(RuntimeError, match="SERVICE_PID_MISSING"):
        host.verify_running_service()
    monkeypatch.setattr(host, "subprocess", argparse.Namespace(check_output=lambda *_a, **_kw: b"200"))
    monkeypatch.setattr(host, "Path", lambda p: argparse.Namespace(read_text=lambda _encoding: status if p == "/proc/200/status" else ""))
    host.verify_running_service()


def test_account_creation_and_conflict_preflight_uses_no_real_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    account = argparse.Namespace(pw_uid=91, pw_gid=92, pw_dir=str(host.HOME), pw_shell="/usr/sbin/nologin")
    group = argparse.Namespace(gr_gid=92, gr_mem=[])
    accounts: dict[str, Any] = {}
    groups: dict[str, Any] = {}
    commands: list[list[str]] = []
    def add_user(command: list[str], *, check: bool) -> None:
        assert check and command[0] == "useradd" and command[-1] == "codex-tg"
        commands.append(command)
        accounts[host.ACCOUNT] = account
        groups[host.ACCOUNT] = group
    monkeypatch.setattr(host, "sys", argparse.Namespace(platform="linux"))
    monkeypatch.setattr(host, "os", argparse.Namespace(geteuid=lambda: 0, getgrouplist=lambda _name, gid: [gid]))
    monkeypatch.setattr(host, "subprocess", argparse.Namespace(run=add_user))
    monkeypatch.setitem(sys.modules, "pwd", argparse.Namespace(getpwnam=accounts.__getitem__))
    monkeypatch.setitem(sys.modules, "grp", argparse.Namespace(getgrnam=groups.__getitem__))
    assert host.account_ids() is None
    with pytest.raises(RuntimeError, match="ACCOUNT_MISSING"):
        host.service_identity()
    groups[host.ACCOUNT] = group
    with pytest.raises(RuntimeError, match="ACCOUNT_CONFLICT"):
        host.account_ids(create=True)
    groups.clear()
    assert host.account_ids(create=True) == (91, 92)
    assert len(commands) == 1 and "--system" in commands[0] and "--no-create-home" in commands[0]
    assert host.service_identity() == {"user": 91, "group": 92, "extra_groups": [], "umask": 0o077}
    for key, invalid in (("pw_uid", 0), ("pw_gid", 0), ("pw_dir", "/root"), ("pw_shell", "/bin/bash")):
        with monkeypatch.context() as patch:
            patch.setattr(account, key, invalid)
            with pytest.raises(RuntimeError, match="ACCOUNT_CONFLICT"):
                host.account_ids()
    group.gr_mem = ["someone_else"]
    with pytest.raises(RuntimeError, match="ACCOUNT_CONFLICT"):
        host.account_ids()
    groups.clear()
    with pytest.raises(RuntimeError, match="ACCOUNT_CONFLICT"):
        host.account_ids()
    monkeypatch.setattr("codex_tg.updater.host.os.geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="LINUX_ROOT_REQUIRED"):
        host.require_root()
    monkeypatch.setattr("codex_tg.updater.host.sys.platform", "win32")
    with pytest.raises(RuntimeError, match="LINUX_REQUIRED"):
        host.account_ids()


def test_platform_dependencies_preflight_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    import platform
    checks: list[list[str]] = []
    def fake_run(args: list[str], **_kw: object) -> Any:
        checks.append(args)
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(host, "sys", argparse.Namespace(platform="linux", version_info=(3, 10), executable="python3"))
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(platform, "freedesktop_os_release", lambda: {"ID": "debian", "VERSION_ID": "12"})
    monkeypatch.setattr(host, "Path", lambda _p: argparse.Namespace(is_file=lambda: True))
    monkeypatch.setattr(host, "shutil", argparse.Namespace(which=lambda name, **_kw: name))
    monkeypatch.setattr(host, "subprocess", argparse.Namespace(run=fake_run))
    host.check_dependencies()
    assert checks == [["python3", "-I", "-c", "import ensurepip, venv"], ["systemctl", "--no-pager", "show", "--property=Version"]]
    monkeypatch.setattr("codex_tg.updater.host.subprocess.run", lambda argv, **_kw: argparse.Namespace(returncode=int(argv[0] == "systemctl")))
    with pytest.raises(RuntimeError, match="SYSTEMD_UNAVAILABLE"):
        host.check_dependencies()
    monkeypatch.setattr("codex_tg.updater.host.subprocess.run", lambda *_a, **_kw: argparse.Namespace(returncode=1))
    with pytest.raises(RuntimeError, match="python3-venv"):
        host.check_dependencies()
    monkeypatch.setattr(host, "Path", lambda _p: argparse.Namespace(is_file=lambda: False))
    with pytest.raises(RuntimeError, match="ca-certificates"):
        host.check_dependencies()
    monkeypatch.setattr("codex_tg.updater.host.shutil.which", lambda *_a, **_kw: None)
    with pytest.raises(RuntimeError, match="DEPENDENCY_MISSING"):
        host.check_dependencies()
    monkeypatch.setattr(platform, "freedesktop_os_release", lambda: {"ID": "unsupported"})
    with pytest.raises(RuntimeError, match="UNSUPPORTED_PLATFORM"):
        host.check_dependencies()
    monkeypatch.setattr(platform, "machine", lambda: "other")
    with pytest.raises(RuntimeError, match="UNSUPPORTED_PLATFORM"):
        host.check_dependencies()
    monkeypatch.setattr("codex_tg.updater.host.sys.platform", "win32")
    with pytest.raises(RuntimeError, match="LINUX_REQUIRED"):
        host.check_dependencies()


def test_administrator_path_and_hardlink_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stat
    path = tmp_path / "private.env"
    host.check_file(path)
    with pytest.raises(RuntimeError, match="FILE_MISSING"):
        host.check_file(path, must_exist=True)
    path.write_bytes(b"synthetic")
    os.link(path, tmp_path / "alias")
    with pytest.raises(RuntimeError, match="UNSAFE_FILE"):
        host.check_file(path)
    with pytest.raises(RuntimeError, match="UNSAFE_DIRECTORY"):
        host.check_directory(Path("..") / "unsafe")
    with monkeypatch.context() as patch:
        mapping: dict[Path, Any] = {}
        def fake_lstat(item: Path) -> Any:
            entry = mapping.get(item)
            if entry is FileNotFoundError:
                raise FileNotFoundError
            return entry or argparse.Namespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
        patch.setattr(type(tmp_path), "lstat", fake_lstat)
        mapping[path] = FileNotFoundError
        host.check_directory(path)
        mapping[path] = argparse.Namespace(st_uid=0, st_mode=stat.S_IFDIR | 0o700)
        host.check_directory(path, private=True)
        mapping[tmp_path] = argparse.Namespace(st_uid=1000, st_mode=stat.S_IFDIR | 0o755)
        with pytest.raises(RuntimeError, match="UNSAFE_DIRECTORY"):
            host.check_directory(path)
        mapping[path] = argparse.Namespace(st_uid=0, st_mode=stat.S_IFREG | 0o600, st_nlink=1)
        host.check_file(path, private=True, must_exist=True)
        mapping[path].st_mode |= 0o040
        with pytest.raises(RuntimeError, match="UNSAFE_FILE"):
            host.check_file(path, private=True, must_exist=True)


def test_conflicting_admin_paths_rejected_before_mutation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, name in {"ROOT": "app", "HOME": "home", "SYSTEMD": "units", "ENV": "etc/app.env", "WRAPPER": "bin/codex", "UPDATER": "bin/update"}.items():
        monkeypatch.setattr(host, key, tmp_path / name)
    monkeypatch.setattr(host, "account_ids", lambda: None)
    monkeypatch.setattr(host, "check_directory", lambda *_a, **_kw: None)
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    host.check_layout(fresh=True)
    assert not host.ROOT.exists() and not host.retryable_install()
    host.ROOT.mkdir()
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        host.check_layout(fresh=True)
    (host.ROOT / "failed-install.json").write_bytes(b"{}")
    assert host.retryable_install()
    host.ENV.parent.mkdir()
    host.ENV.write_bytes(b"{}")
    assert not host.retryable_install()
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        host.check_layout(fresh=True)
    host.HOME.mkdir()
    with pytest.raises(RuntimeError, match="HOME_CONFLICT"):
        host.check_layout()
    (host.ROOT / "current").mkdir()
    with pytest.raises(RuntimeError, match="UNSAFE_RELEASE"):
        host.check_layout()
    (host.ROOT / "data").touch()
    with pytest.raises(RuntimeError, match="UNSAFE_DIRECTORY"):
        host.check_layout()
    overrides = host.SYSTEMD / (host.SERVICE + ".d")
    overrides.mkdir(parents=True)
    (overrides / "unmanaged.conf").write_text("[Service]\nUser=root", encoding="ascii")
    with pytest.raises(RuntimeError, match="UNIT_OVERRIDE"):
        host.check_layout()


def test_selftest_arguments_and_health_require_enabled_engines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    def run(command: list[str], **kw: Any) -> Any:
        calls.append((command, kw))
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(deployment, "subprocess", argparse.Namespace(run=run))
    monkeypatch.setattr(host, "account_ids", lambda: (91, 92))
    monkeypatch.setenv("CODEX_TG_LANGUAGE", "en")
    monkeypatch.setenv("CODEX_TG_FORCE_SELFTEST_FAIL", "1")
    deployment.run_selftest(tmp_path, {"CODEX_TG_ENABLE_CLAUDE": "0"})
    command, params = calls.pop()
    assert command[-2:] == ["--only-engine", "codex"] and "--model-call" not in command
    assert "-I" in command and "-B" in command
    assert params["user"] == 91 and params["group"] == 92 and not params["extra_groups"]
    assert params["env"]["CODEX_TG_FORCE_SELFTEST_FAIL"] == "1"
    assert deployment.systemctl("is-active", "--quiet", host.SERVICE)
    paths = isolated_paths(tmp_path)
    deployment.write_env(paths.env_file, {"CODEX_TG_ENABLE_CLAUDE": "0", "CODEX_TG_HEALTH_PORT": "15678"})
    def health(version: str, **kw: Any) -> dict[str, Any]:
        assert kw["health_port"] == 15678 and version == "4.0.0"
        return {"engines": {"codex": {"healthy": True}}}
    monkeypatch.setattr(deployment, "wait_healthy", health)
    deployment.check(paths, version="4.0.0")
    deployment.write_env(paths.env_file, {"CODEX_TG_ENABLE_CLAUDE": "1", "CODEX_TG_HEALTH_PORT": "15678"})
    with pytest.raises(RuntimeError, match="ENABLED_ENGINES_MISMATCH"):
        deployment.check(paths, version="4.0.0")
    with pytest.raises(ValueError, match="INVALID_ENVIRONMENT"):
        deployment.write_env(paths.env_file, {"X": "new\nLD_PRELOAD=bad"})


def test_management_cli_guard_and_recovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from contextlib import nullcontext
    paths = isolated_paths(tmp_path)
    # This CLI test redirects every production path before replacing Linux-only calls.
    monkeypatch.setattr(deployment, "UpdaterPaths", lambda **_kw: paths)
    monkeypatch.setattr(deployment, "os", argparse.Namespace(umask=lambda _: None, environ={}))
    monkeypatch.setattr(host, "ROOT", paths.root)
    monkeypatch.setattr(host, "require_root", lambda: None)
    monkeypatch.setattr(host, "check_layout", lambda **_: None)
    monkeypatch.setattr(host, "maintenance_lock", lambda _: nullcontext())
    assert deployment.main(["uninstall"]) == 1
    assert "NO_INSTALLATION" in capsys.readouterr().err
    events: list[str] = []
    (paths.root / "installation.json").write_bytes(b"{}")
    deployment.write_env(paths.env_file, {"CODEX_TG_EXECUTION_MODE": "workspace"})
    monkeypatch.setattr(deployment, "check", lambda *_a, **_kw: events.append("check"))
    assert deployment.main(["check"]) == 0
    assert deployment.main(["mode"]) == 0
    assert events == ["check"]
    assert deployment.main(["mode", "--mode", "full"]) == 1
    assert deployment.main(["rollback"]) == 1


def test_ready_poll_requires_exact_engine_set_and_honors_elapsed_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from codex_tg.updater import probe

    elapsed = [0.0]
    def tick(seconds: float) -> None:
        elapsed[0] += seconds
    monkeypatch.setattr(probe, "time", argparse.Namespace(monotonic=lambda: elapsed[0], sleep=tick))
    old = {"gateway": "ok", "db": True, "version": "3.2.0"}
    def fetch(_url: str) -> str:
        if elapsed[0] < 20:
            raise ConnectionRefusedError
        if elapsed[0] < 26:
            return json.dumps(dict(old, engines={"codex": {"healthy": True}}))
        return json.dumps(dict(old, engines={"codex": {"healthy": True}, "claude": {"healthy": True}}))
    result = probe.wait_healthy("3.2.0", check_service_active=lambda: elapsed[0] >= 8, fetch_health=fetch,
                                expected_engines={"codex", "claude"})
    assert result["version"] == "3.2.0" and elapsed[0] == 26
    def slow(_url: str) -> str:
        tick(8)
        return json.dumps(dict(old, version="private value", gateway="private detail", db="private state"))
    with pytest.raises(RuntimeError, match="Gateway health check failed") as exc:
        probe.wait_healthy("3.2.0", check_service_active=lambda: True, fetch_health=slow, timeout_seconds=20)
    assert elapsed[0] == 46 and "private" not in str(exc.value)
    assert probe.wait_healthy("2.4.1", check_service_active=lambda: True, legacy_recovery=True,
                              fetch_health=lambda _: json.dumps(dict(old, version="2.4.1"))) == dict(old, version="2.4.1")


def test_service_probe_does_not_inherit_operator_secrets(tmp_path: Path) -> None:
    from codex_tg.updater import probe

    paths = isolated_paths(tmp_path)
    settings = {"CODEX_TG_AUTH": "login", "ALLOWED_USER_ID": "10001", "ALLOWED_CHAT_ID": "10001",
                "TELEGRAM_BOT_TOKEN": TOKEN, "CODEX_TG_FORCE_SELFTEST_FAIL": "1", "CODEX_TG_ENABLE_CLAUDE": "0"}
    forbidden = {"GITHUB_TOKEN", "OPENAI_API_KEY", "CODEX_TG_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
                 "LD_PRELOAD", "PYTHONPATH", "PIP_EXTRA_INDEX_URL", "HTTPS_PROXY", "SSH_AUTH_SOCK"}
    inherited = {**settings, **dict.fromkeys(forbidden, SECRET), "CODEX_TG_EXECUTION_MODE": "full"}
    (tmp_path / "probe").mkdir()
    env = probe.isolated_selftest_env(inherited, paths, tmp_path / "probe")
    assert all(env[key] == expected for key, expected in settings.items())
    assert env["CODEX_TG_EXECUTION_MODE"] == "workspace"
    assert not forbidden.intersection(env) and SECRET not in env.values()
    assert Path(env["CODEX_TG_DATABASE"]).is_relative_to(tmp_path / "probe")


def test_production_updater_uses_only_managed_credentials_and_preserves_fault_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import nullcontext

    from codex_tg.updater import cli

    paths = isolated_paths(tmp_path)
    deployment.write_env(paths.env_file, {
        "TELEGRAM_BOT_TOKEN": TOKEN, "CODEX_TG_AUTH": "login", "CODEX_TG_ALLOW_INSECURE_TEST_URLS": "1",
        "CODEX_TG_RELEASE_BASE_URL": "http://127.0.0.1:18080/releases",
    })
    (paths.root / "installation.json").write_bytes(b'{"source":false,"update_request":true}')
    monkeypatch.setattr(host, "check_directory", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "os", argparse.Namespace(environ={
        "SSH_AUTH_SOCK": SECRET, "OPENAI_API_KEY": SECRET, "TELEGRAM_BOT_TOKEN": SECRET,
        "CODEX_TG_RELEASE_BASE_URL": "https://unrelated.example.invalid", "CODEX_TG_FORCE_SELFTEST_FAIL": "1",
    }))
    monkeypatch.setattr(host, "ENV", paths.env_file)
    monkeypatch.setattr(host, "ROOT", paths.root)
    monkeypatch.setattr(host, "require_root", lambda: None)
    monkeypatch.setattr(host, "check_layout", lambda: None)
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(host, "maintenance_lock", lambda _: nullcontext())
    monkeypatch.setattr(UpdaterPaths, "from_env", staticmethod(lambda _: paths))
    operator_calls: list[dict[str, str]] = []
    def service(_paths: UpdaterPaths, base: str, *, env: dict[str, str]) -> Any:
        assert base == "http://127.0.0.1:18080/releases"
        operator_calls.append(env)
        return argparse.Namespace(run=lambda _: argparse.Namespace(state="SUCCESS", detail="ready"))
    monkeypatch.setattr(cli, "UpdaterService", service)
    assert cli.main(["--mode", "normal"]) == 0
    assert len(operator_calls) == 1
    operator = operator_calls[0]
    assert SECRET not in operator.values() and operator["TELEGRAM_BOT_TOKEN"] == TOKEN
    assert operator["CODEX_TG_ALLOW_INSECURE_TEST_URLS"] == operator["CODEX_TG_FORCE_SELFTEST_FAIL"] == "1"
    (paths.root / "pending.json").write_bytes(b"{}")
    assert cli.main(["--mode", "normal"]) == 1
    assert len(operator_calls) == 1 and "PENDING_RECOVERY" in capsys.readouterr().err


def signed_unconfigured(tmp_path: Path, paths: UpdaterPaths) -> argparse.Namespace:
    args = deployment_args(tmp_path, "deploy")
    _, args.public_key = _gen_keypair(tmp_path)
    make_stage(args.stage, "4.0.0")
    args.claim = tmp_path / "unconfigured.json"
    args.claim.write_text(json.dumps({"telegram_bot_token": TOKEN, "allowed_user_id": 10001, "allowed_chat_id": 10001,
        "gateway_version": "4.0.0", "release_base_url": "https://release.example.invalid/", "codex_auth_mode": "unconfigured"}), encoding="utf8")
    deployment.perform(args, paths)
    return args


@pytest.mark.parametrize("legacy", [False, True])
def test_redeploy_refuses_another_bot_before_install_or_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool,
) -> None:
    events = fake_host(monkeypatch)
    if legacy:
        _, pub = _gen_keypair(tmp_path)
        paths = _build_paths(tmp_path, pub)
        deployment.write_env(paths.env_file, {
            "TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_USER_ID": "10001", "ALLOWED_CHAT_ID": "10001",
        })
        args = deployment_args(tmp_path, "deploy")
        make_stage(args.stage, "4.0.0")
        args.claim = tmp_path / "claim.json"
    else:
        paths = isolated_paths(tmp_path)
        args = signed_unconfigured(tmp_path, paths)
    with UnifiedStorage(paths.database_path) as store:
        store.inbox.enqueue_batch([(20, b"original pending message", True)], 5000)
        store.sessions.ensure_chat(10001, 10001)
        task, _, _ = store.tasks.enqueue(10001, 10001, "thread", "pending", [], workspace_key="dm:10001")
    other = "987654321:synthetic-other"
    args.claim.write_text(json.dumps({
        "telegram_bot_token": other, "allowed_user_id": 10001, "allowed_chat_id": 10001,
        "gateway_version": "4.0.0", "release_base_url": "", "telegram_offset": 20, "codex_auth_mode": "login",
    }), encoding="utf-8")
    before = {p: p.read_bytes() for p in (paths.env_file, paths.database_path, paths.credentials_path)}
    releases = set(paths.releases.iterdir())
    events.clear()
    with pytest.raises(RuntimeError, match="BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION") as error:
        deployment.perform(args, paths)
    assert TOKEN not in str(error.value) and other not in str(error.value)
    assert not events and set(paths.releases.iterdir()) == releases and not (paths.root / "pending.json").exists()
    assert all(p.read_bytes() == raw for p, raw in before.items())
    with UnifiedStorage(paths.database_path) as store:
        assert store.inbox.get_offset() == 5000 and store.inbox.get_update(20).payload == b"original pending message"
        assert store.tasks.task(task, 10001)["status"] == "QUEUED"


def test_redeploy_accepts_rotated_token_for_same_bot_without_rewinding_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    claim = json.loads(args.claim.read_bytes())
    with UnifiedStorage(paths.database_path) as store:
        store.inbox.enqueue_batch([(20, None, False)], 5000)
    claim.update(telegram_bot_token="123456789:synthetic-rotated", telegram_offset=20)
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    deployment.perform(args, paths)
    assert parse_env_file(paths.env_file)["TELEGRAM_BOT_TOKEN"] == claim["telegram_bot_token"]
    with UnifiedStorage(paths.database_path) as store:
        assert store.inbox.get_offset() == 5000
        assert store.inbox.enqueue_batch([(20, b"duplicate", True)], None) == 0


def test_redeploy_rechecks_the_claim_against_the_snapshot_paired_with_the_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    snapshot = recovery.capture(paths, active=False, enabled=False, reason="deploy")
    # Simulate a change after preflight. Neither the live env nor a candidate
    # environment can authorize another bot to use the sealed database.
    claim = json.loads(args.claim.read_bytes())
    claim.update(telegram_bot_token="987654321:other", telegram_offset=20)
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    settings = {**parse_env_file(paths.env_file), "TELEGRAM_BOT_TOKEN": claim["telegram_bot_token"]}
    deployment.write_env(paths.env_file, settings)
    deployment.write_env(args.env_file, settings)
    stage = tmp_path / "preparation"
    stage.mkdir()
    with pytest.raises(RuntimeError, match="BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION"):
        deployment.prepare_config(args, paths, snapshot, stage, "4.0.0", legacy=False, claude=False)
    assert parse_env_file(snapshot / "environment")["TELEGRAM_BOT_TOKEN"] == TOKEN
    assert recovery.validate_snapshot(paths, snapshot)["reason"] == "deploy"


@pytest.mark.parametrize("local_auth", [None, "login"])
def test_fresh_deploy_without_credentials_requires_explicit_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_auth: str | None,
) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = deployment_args(tmp_path, "deploy")
    _, args.public_key = _gen_keypair(tmp_path)
    make_stage(args.stage, "4.0.0")
    args.claim = tmp_path / "claim.json"
    args.claim.write_text(json.dumps({
        "telegram_bot_token": TOKEN, "allowed_user_id": 10001, "allowed_chat_id": 10001,
        "gateway_version": "4.0.0", "release_base_url": "https://example.invalid/releases",
        "api_key": "", "base_url": "", "claude_api_key": "", "claude_base_url": "",
    }), encoding="utf-8")
    args.auth = local_auth
    deployment.perform(args, paths)
    vault = Credentials(paths.credentials_path)
    assert parse_env_file(paths.env_file)["CODEX_TG_AUTH"] == (local_auth or "api_key")
    assert not vault.current_ref("claude")
    if local_auth:
        assert vault.get("codex")["auth"] == "login"
    else:
        assert not vault.current_ref("codex")
        assert not vault.get("codex").get("api_key")


@pytest.mark.parametrize(("enabled", "disconnect", "expected"), [("0", False, "0"), ("1", False, "1"), ("1", True, "0")])
def test_deploy_with_no_claude_key_preserves_intent_even_with_a_retained_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: str, disconnect: bool, expected: str,
) -> None:
    fake_host(monkeypatch)
    paths = isolated_paths(tmp_path)
    args = signed_unconfigured(tmp_path, paths)
    versions = paths.claude_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    executable = versions / "2.1.332"
    executable.write_bytes(b"synthetic executable")
    executable.chmod(0o755)
    deployment.switch_symlink(paths.claude_dir / "current", executable)
    values = parse_env_file(paths.env_file)
    values["CODEX_TG_ENABLE_CLAUDE"] = enabled
    deployment.write_env(paths.env_file, values)
    claim = json.loads(args.claim.read_bytes())
    if disconnect:
        claim["claude_auth_mode"] = "unconfigured"
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    make_stage(args.stage, "4.0.0")
    deployment.perform(args, paths)
    assert parse_env_file(paths.env_file)["CODEX_TG_ENABLE_CLAUDE"] == expected
    assert (paths.claude_dir / "current").read_bytes() == b"synthetic executable"


def test_redeploy_choice_distinguishes_omission_from_unconfigured_and_can_roll_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_tg.config_defaults import render_default_template

    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = deployment_args(tmp_path, "deploy")
    _, args.public_key = _gen_keypair(tmp_path)
    make_stage(args.stage, "4.0.0")
    args.claim = tmp_path / "claim.json"
    claim = {
        "telegram_bot_token": TOKEN, "allowed_user_id": 10001, "allowed_chat_id": 10001, "telegram_offset": 5000,
        "gateway_version": "4.0.0", "release_base_url": "https://example.invalid/releases", "api_key": "", "base_url": "",
        "codex_config_template": render_default_template("codex"), "claude_config_template": render_default_template("claude"),
    }
    args.claim.write_text(json.dumps({**claim, "codex_auth_mode": "login", "claude_auth_mode": "official",
                                      "claude_api_key": SECRET}), encoding="utf-8")
    deployment.perform(args, paths)
    original = Credentials(paths.credentials_path)
    login_file = paths.codex_home / "auth.json"
    login_file.write_bytes(b'{"synthetic":"preserve offline"}')
    # Old protocol: neither mode was supplied. The two existing revisions stay active.
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    deployment.perform(args, paths)
    assert Credentials(paths.credentials_path).data == original.data
    assert parse_env_file(paths.env_file)["CODEX_TG_AUTH"] == "login"
    claim.update(codex_auth_mode="unconfigured", claude_auth_mode="unconfigured", claude_base_url="", claude_api_key="")
    args.claim.write_text(json.dumps(claim), encoding="utf-8")
    deployment.perform(args, paths)
    vault = Credentials(paths.credentials_path)
    settings = parse_env_file(paths.env_file)
    assert login_file.read_bytes() == b'{"synthetic":"preserve offline"}'
    assert settings["CODEX_TG_AUTH"] == "api_key" and SECRET not in settings.values()
    for engine in ("codex", "claude"):
        assert not vault.get(engine) and vault.get(engine, original.current_ref(engine)) == original.get(engine)
    with UnifiedStorage(paths.database_path) as store:
        assert store.inbox.get_offset() == 5000
    args.action, args.accept_rollback = "rollback", True
    deployment.perform(args, paths)
    assert Credentials(paths.credentials_path).data == original.data


def test_redeploy_choice_rejects_conflicting_login_override_without_losing_old_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    old_ref = Credentials(paths.credentials_path).save("codex", "", SECRET)
    before = paths.env_file.read_bytes()
    args.auth = "login"
    with pytest.raises(RuntimeError, match="AUTH_CLAIM_CONFLICT"):
        deployment.perform(args, paths)
    assert paths.env_file.read_bytes() == before
    assert Credentials(paths.credentials_path).current_ref("codex") == old_ref


def test_redeploy_choice_cannot_treat_a_missing_live_env_as_a_fresh_login_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    snapshot = recovery.capture(paths, active=False, enabled=False, reason="deploy")
    paths.env_file.unlink()
    args.auth = "login"
    stage = tmp_path / "preparation"
    stage.mkdir()
    with pytest.raises(RuntimeError, match="AUTH_CLAIM_CONFLICT"):
        deployment.prepare_config(args, paths, snapshot, stage, "4.0.0", legacy=False, claude=False)
    assert not Credentials(paths.credentials_path).get("codex")


def test_signed_unconfigured_uninstall_resume_and_socket_activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    marker = paths.root / "installation.json"
    receipt = json.loads(marker.read_bytes())
    assert receipt["source"] is False and receipt["update_request"] is True
    assert not json.loads(paths.credentials_path.read_bytes())["active"]
    original = {p: p.read_bytes() for p in (paths.credentials_path, paths.env_file, paths.codex_home / "config.toml",
                                           *deployment.request_files(paths))}
    assert paths.request_helper.read_bytes() == (args.stage / "codex_tg/updater/update_request.py").read_bytes()
    calls: list[tuple[str, ...]] = []
    with monkeypatch.context() as patch:
        def record(*argv: str, **_kw: Any) -> bool:
            calls.append(argv)
            return True
        patch.setattr(deployment, "systemctl", record)
        deployment.sync_request_socket(paths, enabled=None)
        assert calls.pop() == ("enable", host.REQUEST_SOCKET)
        args.action = "uninstall"
        deployment.perform(args, paths)
        assert calls[0] == ("disable", "--now", host.REQUEST_SOCKET) and calls[1] == ("disable", "--now", host.SERVICE)
    assert not any(path.exists() for path in (*deployment.managed_commands(paths), *deployment.request_files(paths)))
    events.clear()
    args.action = "resume"
    paths.request_helper.write_bytes(b"not owned by this installation")
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        deployment.perform(args, paths)
    assert not events
    paths.request_helper.unlink()
    deployment.perform(args, paths)
    assert all(p.read_bytes() == expected for p, expected in original.items())
    assert json.loads(marker.read_bytes()) == receipt


def test_two_interruptions_keep_the_first_pending_target_and_manager_and_recheck_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    args.action = "upgrade"
    args.claim = None
    make_stage(args.stage, "4.0.1")
    deployment.perform(args, paths)
    original = json.loads((paths.root / "installation.json").read_bytes())
    pending = paths.root / "pending.json"
    record = json.dumps({"previous": original["previous"], "manager": paths.current.resolve().name,
                         "keep_workspace": True, "guard": "preserve bytes"}, indent=2).encode()
    pending.write_bytes(record)
    args.action = "rollback"
    args.accept_rollback = True
    capture_count = len(list((paths.root / "backups").iterdir()))
    with monkeypatch.context() as patch:
        def stop_after_restore(*_args: Any, **_kwargs: Any) -> None:
            assert pending.read_bytes() == record and current_version(paths) == "4.0.0"
            raise KeyboardInterrupt
        patch.setattr(deployment, "check", stop_after_restore)
        for _ in range(2):
            (paths.root / "installation.json").write_bytes(b"incomplete")
            paths.env_file.write_bytes(b'CODEX_TG_DATABASE="/old/partial.db"')
            with pytest.raises(KeyboardInterrupt):
                deployment.perform(args, paths)
            assert pending.read_bytes() == record and events[-1] == "stop"
            assert (paths.releases / "4.0.1/bin/codex-tg-manage").exists()
            assert len(list((paths.root / "backups").iterdir())) == capture_count
    deployment.perform(args, paths)
    assert not pending.exists() and events[-1] == "health" and current_version(paths) == "4.0.0"
    assert json.loads((paths.root / "installation.json").read_bytes())["update_request"]
    assert all(item.is_file() for item in deployment.request_files(paths))


def test_manual_rollback_records_current_manager_during_a_failed_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    args.action, args.claim = "upgrade", None
    make_stage(args.stage, "4.0.1")
    deployment.perform(args, paths)
    args.action, args.accept_rollback = "rollback", True
    pending = paths.root / "pending.json"
    tried: list[bytes] = []
    with monkeypatch.context() as patch:
        def interrupted(*_args: Any, **_kwargs: Any) -> None:
            tried.append(pending.read_bytes())
            raise OSError("I/O error")
        patch.setattr(deployment, "recover", interrupted)
        with pytest.raises(OSError):
            deployment.perform(args, paths)
        with pytest.raises(OSError):
            deployment.perform(args, paths)
    assert len(tried) == 3 and len(set(tried)) == 1
    assert json.loads(pending.read_bytes())["manager"] == "4.0.1"
    deployment.perform(args, paths)
    assert current_version(paths) == "4.0.1" and not pending.exists()


def test_damaged_rollback_target_refused_before_stopping_or_saving_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    args.action, args.claim = "upgrade", None
    make_stage(args.stage, "4.0.1")
    deployment.perform(args, paths)
    args.action, args.accept_rollback = "rollback", True
    parent = paths.root / "backups"
    count = len(list(parent.iterdir()))
    target = parent / json.loads((paths.root / "installation.json").read_bytes())["previous"]
    (target / "update-request-helper").unlink()
    events.clear()
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        deployment.perform(args, paths)
    with pytest.raises(RuntimeError, match="INVALID_SNAPSHOT"):
        deployment.recover(paths, target)
    assert not events and len(list(parent.iterdir())) == count and not (paths.root / "pending.json").exists()


def test_root_publication_and_pre_transaction_disk_failures_can_be_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    paths = replace(isolated_paths(tmp_path), root=tmp_path / "new")
    fake_host(monkeypatch)
    monkeypatch.setattr(host, "ROOT", paths.root)
    monkeypatch.setattr(host, "ENV", paths.env_file)
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    with monkeypatch.context() as patch:
        patch.setattr(deployment, "atomic_write_bytes", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            deployment.initialize_root(paths.root)
    assert not paths.root.exists()
    deployment.initialize_root(paths.root)
    assert host.retryable_install()
    with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
        deployment.initialize_root(paths.root)
    args = deployment_args(tmp_path)
    make_stage(args.stage, "4.0.0")
    for component, name in ((deployment, "relocate_venv_scripts"), (recovery, "capture")):
        with monkeypatch.context() as patch:
            patch.setattr(component, name, lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
            with pytest.raises(OSError, match="disk full"):
                deployment.perform(args, paths)
        assert host.retryable_install() and not (paths.root / "current").exists()
        assert not (paths.root / "pending.json").exists()
    # Subsequent activation uses the same root. Return to the fake non-production layout.
    monkeypatch.setattr(host, "ROOT", tmp_path / "unrelated")
    signed_unconfigured(tmp_path, paths)
    assert not (paths.root / "failed-install.json").exists()


@pytest.mark.parametrize("action", ["deploy", "migrate", "upgrade"])
def test_legacy_restrictions_and_private_material_are_separated_before_chown(tmp_path: Path, action: str) -> None:
    import tomlkit

    _, pub = _gen_keypair(tmp_path)
    paths = _build_paths(tmp_path, pub)
    deployment.write_env(paths.env_file, {"TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_USER_ID": "10001", "ALLOWED_CHAT_ID": "10001",
                                         "CODEX_TG_AUTH": "login", "CODEX_TG_EXECUTION_MODE": "full"})
    private = "personal-marker-never-include"
    files = ("backups/secret.ctgbackup", "backup.key", "permission-backups/config.bak", "claude/settings.bak",
             "config-template-state/state.json", "miscellaneous_private.env")
    for name in files:
        target = paths.data_dir / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(private, encoding="utf-8")
    paths.claude_settings_path.write_text(json.dumps({"permissions": {"deny": ["Read(/private/**)"]},
                                                      "env": {"ADMIN": private}}), encoding="utf8")
    snapshot = recovery.capture(paths, active=False, enabled=False, reason=action)
    (snapshot / "legacy-config.toml").write_text(f'sandbox_mode = "read-only"\n[mcp_servers.personal]\ncommand = "{private}"\n', encoding="utf8")
    (snapshot / "legacy-.env").write_text(private, encoding="utf8")
    args = deployment_args(tmp_path, action)
    if action == "deploy":
        args.claim = tmp_path / "claim.json"
        args.claim.write_text(json.dumps({"telegram_bot_token": TOKEN, "allowed_chat_id": 10001, "allowed_user_id": 10001,
            "gateway_version": "4.0.0", "release_base_url": "https://release.example.invalid", "codex_auth": "login"}), encoding="utf8")
    args.stage.mkdir()
    cfg = deployment.prepare_config(args, paths, snapshot, args.stage, "4.0.0", legacy=True, claude=True)
    assert cfg["CODEX_TG_EXECUTION_MODE"] == "workspace"
    assert tomlkit.loads((args.stage / "home/config.toml").read_text("utf8"))["sandbox_mode"] == "read-only"
    assert json.loads((args.stage / "data/claude/settings.json").read_bytes())["permissions"]["deny"] == ["Read(/private/**)"]
    assert not (args.stage / "home/.env").exists()
    assert all(private.encode() not in file.read_bytes() for file in args.stage.rglob("*") if file.is_file())
    assert all((snapshot / "data" / name).read_text("utf8") == private for name in files)
    assert recovery.validate_snapshot(paths, snapshot)["reason"] == action
    (snapshot / "legacy-config.toml").write_text(f'[invalid = "{private}"', encoding="utf8")
    rejected = tmp_path / "reject"
    rejected.mkdir()
    with pytest.raises(ValueError) as exc:
        deployment.prepare_config(args, paths, snapshot, rejected, "4.0.0", legacy=True, claude=True)
    assert private not in str(exc.value)


def test_legacy_config_must_be_a_real_file_and_match_the_saved_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "root"
    snapshot = tmp_path / "snapshot"
    home.mkdir()
    snapshot.mkdir()
    monkeypatch.setattr(host, "check_directory", lambda *_a, **_kw: None)
    config = home / "config.toml"
    config.mkdir()
    with pytest.raises(RuntimeError, match="UNSAFE_FILE"):
        deployment.save_legacy_home(snapshot, home)
    config.rmdir()
    config.write_text('sandbox_mode="read-only"', encoding="ascii")
    os.link(config, home / "alias")
    with pytest.raises(RuntimeError, match="UNSAFE_FILE"):
        deployment.save_legacy_home(snapshot, home)
    (home / "alias").unlink()
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    deployment.save_legacy_home(snapshot, home)
    deployment.verify_legacy_config(snapshot, home)
    (snapshot / "legacy-config.toml").unlink()
    with pytest.raises(RuntimeError, match="LEGACY_CONFIG_CHANGED"):
        deployment.verify_legacy_config(snapshot, home)


def test_both_unknown_endpoint_markers_are_removed_and_never_bind_keys(capsys: pytest.CaptureFixture[str]) -> None:
    settings = {"CODEX_TG_UNBOUND_API_KEY": "1", "CODEX_TG_UNBOUND_CLAUDE_KEY": "1", "ANTHROPIC_API_KEY": SECRET,
                "ANTHROPIC_BASE_URL": "https://example.invalid", "CODEX_TG_API_KEY": SECRET}
    result = deployment.apply_policy(settings, previous={}, version="4.0.0", auth="api", claude=True, legacy=True)
    assert not settings.keys() & result.keys() and SECRET not in capsys.readouterr().err


def test_legacy_production_rollback_requires_both_engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    fake_host(monkeypatch)
    monkeypatch.setattr(host, "ROOT", paths.root)
    monkeypatch.setattr(recovery, "validate_snapshot", lambda *_: {})
    monkeypatch.setattr(recovery, "restore", lambda *_: {"enabled": False, "active": True})
    monkeypatch.setattr(deployment, "current_version", lambda _: "3.2.0")
    called: list[dict[str, Any]] = []
    monkeypatch.setattr(deployment, "wait_healthy", lambda _v, **kw: called.append(kw))
    deployment.recover(paths, tmp_path / "legacy")
    assert called and called[0]["expected_engines"] == {"codex", "claude"}


@pytest.mark.parametrize("fault", ["higher", "unpaired", "duplicate", "malformed", "missing", "mixed"])
def test_local_signed_upgrade_refuses_unknown_or_newer_codex_before_install(
    source: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    private, pub = _gen_keypair(tmp_path)
    _, manifest, _ = _make_gateway_release(tmp_path, "4.0.1", private)
    if os.name == "nt" and not shutil.which("openssl"):
        git = Path(shutil.which("git") or "").resolve()
        monkeypatch.setenv("PATH", str(git.parents[1] / "usr/bin") + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(source.host, "check_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(source.host, "check_directory", lambda *_a, **_kw: None)
    native = host.clean_build_env(os.environ)
    monkeypatch.setattr(source.host, "clean_build_env", lambda _: native)
    current = source.host.ROOT / "current"
    _fake_metadata(current, "0.174.0" if fault == "higher" else "0.173.0")
    (current / "VERSION").write_bytes(b"4.0.0")
    cli = next(current.glob(".venv/lib/*/site-packages/openai_codex_cli_bin-*.dist-info/METADATA"))
    if fault == "missing":
        cli.unlink()
    if fault in ("mixed", "malformed", "unpaired"):
        version = {"mixed": "0.173.0\nVersion: 0.200.0", "malformed": "beta", "unpaired": "0.199.0"}[fault]
        cli.write_text(f"Name: openai-codex-cli-bin\nVersion: {version}\n", encoding="ascii")
    if fault == "duplicate":
        _fake_metadata(current, "0.180.0")
    stage = tmp_path / "candidate"
    stage.mkdir()
    with pytest.raises(RuntimeError, match="CODEX_DOWNGRADE_REFUSED" if fault == "higher" else "UNKNOWN_CODEX_VERSION"):
        source.verify_upgrade(manifest, pub, stage)
    assert not (stage / "verified-release.pub").exists() and not (stage / ".venv").exists()
    assert (current / "VERSION").read_bytes() == b"4.0.0"


def test_deployment_rechecks_installed_wheels_under_lock_before_stopping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    args = signed_unconfigured(tmp_path, paths)
    events.clear()
    args.action, args.claim = "upgrade", None
    make_stage(args.stage, "4.0.1")
    for file in list(paths.current.glob(".venv/lib/*/site-packages/*.dist-info/METADATA")):
        file.write_bytes(file.read_bytes().replace(b"0.173.0", b"0.182.0"))
        file.parent.rename(file.parent.with_name(file.parent.name.replace("0.173.0", "0.182.0")))
    with pytest.raises(RuntimeError, match="CODEX_DOWNGRADE_REFUSED"):
        deployment.perform(args, paths)
    assert not events and not (paths.releases / "4.0.1").exists() and current_version(paths) == "4.0.0"


@pytest.mark.parametrize("output", [b"codex-cli 0.173.0\n", b"garbage", b"codex-cli 0.173.0-beta", b"codex-cli 0.180.0"])
def test_managed_cli_probe_uses_no_global_cli_or_owner_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: bytes,
) -> None:
    monkeypatch.setattr(host, "service_identity", lambda: {"user": 91, "group": 92, "extra_groups": []})
    monkeypatch.setattr(host, "sys", argparse.Namespace(platform="win32"))
    def run(command: list[str], **kw: Any) -> Any:
        assert command[:4] == [tmp_path / ".venv/bin/python", "-I", "-B", "-c"]
        assert "--version" in command[-1] and "bundled_codex_path" in command[-1]
        assert "relative_to(Path(sys.prefix)" in command[-1]
        assert kw["cwd"] == "/" and kw["user"] == 91 and kw["group"] == 92 and kw["extra_groups"] == []
        assert kw["env"]["PATH"] == os.devnull and set(kw["env"]) == {"LANG", "HOME", "PATH"}
        return argparse.Namespace(stdout=output)
    monkeypatch.setattr("codex_tg.updater.host.subprocess.run", run)
    if output == b"codex-cli 0.173.0\n":
        host.check_bundled_runtime(tmp_path, "0.173.0")
    else:
        with pytest.raises(RuntimeError, match="UNKNOWN_CODEX_VERSION"):
            host.check_bundled_runtime(tmp_path, "0.173.0")


def test_preflight_blocks_unowned_trigger_files_and_socket_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, name in (("ROOT", "app"), ("SYSTEMD", "units"), ("UPDATER", "bin/update"), ("SOCKET_PATH", "run/socket")):
        monkeypatch.setattr(host, key, tmp_path / name)
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    monkeypatch.setattr(host, "check_directory", lambda *_a, **_kw: None)
    for path in (host.SYSTEMD / host.REQUEST_HANDLER, host.SYSTEMD / host.REQUEST_SOCKET,
                 host.UPDATER.with_name("codex-tg-update-request"), host.SYSTEMD / (host.SERVICE + ".wants") / host.REQUEST_SOCKET):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        with pytest.raises(RuntimeError, match="INSTALL_CONFLICT"):
            host.check_request_layout(None)
        path.unlink()
    host.SOCKET_PATH.parent.mkdir()
    host.SOCKET_PATH.touch()
    with pytest.raises(RuntimeError, match="UPDATE_SOCKET_CONFLICT"):
        host.check_request_layout((91, 92))


def test_source_pending_first_install_directs_preflight_to_recovery(source: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = source.host.ROOT
    root.mkdir(parents=True)
    pending = root / "pending.json"
    pending.write_bytes(b'{"manager":"4.0.0","previous":"recovery-123"}')
    monkeypatch.setattr(source, "os", argparse.Namespace(umask=lambda _: None, environ={}))
    monkeypatch.setattr(source.host, "check_dependencies", lambda: None)
    monkeypatch.setattr(source.host, "check_layout", lambda **_: pytest.fail("pending must take priority"))
    for action in ("preflight", "install", "upgrade"):
        with pytest.raises(RuntimeError, match="PENDING_RECOVERY"):
            source.run(source.parse_args([action]))
    assert list(root.iterdir()) == [pending]


def test_home_ownership_must_be_set_before_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = isolated_paths(tmp_path)
    home = tmp_path / "new-home"
    monkeypatch.setattr(host, "HOME", home)
    monkeypatch.setattr(deployment, "sys", argparse.Namespace(platform="linux"))
    def fail_chown(path: Path, uid: int, gid: int, *, follow_symlinks: bool) -> None:
        assert uid == 91 and gid == 92 and not follow_symlinks
        assert path.parent.parent == tmp_path and path.is_dir() and not home.exists()
        raise OSError("interrupted before ownership assigned")
    monkeypatch.setattr(deployment, "os", argparse.Namespace(chown=fail_chown))
    with pytest.raises(OSError, match="interrupted before ownership"):
        deployment.prepare_home(paths, (91, 92))
    assert not home.exists() and not list(tmp_path.glob(".codex-tg-home-*"))


@pytest.mark.parametrize("deny_seal", [False, True])
def test_legacy_proxy_is_sealed_before_removal_and_recovers_from_private_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deny_seal: bool,
) -> None:
    paths = isolated_paths(tmp_path)
    events = fake_host(monkeypatch)
    snapshot = recovery.capture(paths, active=False, enabled=False, reason="deploy")
    proxy = paths.service_unit.parent / "codex-tg-proxy.service"
    proxy.parent.mkdir(parents=True, exist_ok=True)
    proxy.write_bytes(b"legacy unit")
    folder = tmp_path / "legacy-proxy"
    folder.mkdir()
    (folder / "state").write_bytes(b"private state")
    monkeypatch.setattr(recovery, "legacy_proxy_files", lambda _: (proxy, folder))
    real_seal = recovery.seal_legacy_proxy
    def seal(layout: UpdaterPaths, directory: Path) -> None:
        assert proxy.exists() and (folder / "state").is_file()
        assert (directory / "legacy" / proxy.name).read_bytes() == proxy.read_bytes()
        if deny_seal:
            raise RuntimeError("SIMULATED_INVALID_ARCHIVE")
        real_seal(layout, directory)
    monkeypatch.setattr(recovery, "seal_legacy_proxy", seal)
    with monkeypatch.context() as patch:
        patch.setattr(host, "ROOT", paths.root)
        patch.setattr(host, "check_directory", lambda *_a, **_kw: None)
        patch.setattr(host, "check_file", lambda *_a, **_kw: None)
        if deny_seal:
            with pytest.raises(RuntimeError, match="SIMULATED_INVALID_ARCHIVE"):
                deployment.retire_legacy_proxy(paths, snapshot)
            assert not (snapshot / "legacy").exists()
        else:
            deployment.retire_legacy_proxy(paths, snapshot)
            assert not proxy.exists() and not folder.exists()
    assert "disable" in events
    recovery.validate_snapshot(paths, snapshot)
    deployment.recover(paths, snapshot)
    assert proxy.read_bytes() == b"legacy unit" and (folder / "state").read_bytes() == b"private state"


@pytest.mark.parametrize(("old", "new", "error"), [
    ("2.1.332", "2.1.333", ""), ("2.1.332", "2.1.331", "CLAUDE_DOWNGRADE_REFUSED"),
    ("unknown", "2.1.332", "CLAUDE_VERSION_UNKNOWN"), ("2.1.332", "unknown", "CLAUDE_VERSION_UNKNOWN"),
])
def test_existing_claude_cannot_switch_to_an_unknown_or_older_local_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str, error: str,
) -> None:
    from codex_tg.updater.io_ops import switch_symlink

    paths = isolated_paths(tmp_path)
    prior = paths.claude_dir / "versions/old"
    prior.parent.mkdir(parents=True)
    prior.write_bytes(b"existing binary")
    current = paths.claude_dir / "current"
    switch_symlink(current, prior)
    args = deployment_args(tmp_path, "upgrade")
    args.claude_bin = tmp_path / "candidate"
    args.claude_bin.write_bytes(b"test binary")
    args.claude_sha256 = hashlib.sha256(args.claude_bin.read_bytes()).hexdigest()
    monkeypatch.setattr(host, "check_file", lambda *_a, **_kw: None)
    def probe(binary: Path, env: dict[str, str]) -> str:
        assert not env
        return (new if binary.name.startswith("local-") else old) + " (Claude Code)"
    monkeypatch.setattr("codex_tg.updater._workflow_helpers.default_probe_claude_version", probe)
    if error:
        with pytest.raises(RuntimeError, match=error):
            deployment.install_claude(args, paths)
        assert current.samefile(prior)
    else:
        deployment.install_claude(args, paths)
        assert current.read_bytes() == b"test binary" and not current.samefile(prior)
