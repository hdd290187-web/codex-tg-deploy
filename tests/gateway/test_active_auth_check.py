"""Exercise check output with a real, temporary credential history and no live service."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from codex_tg.credentials import Credentials
from codex_tg.updater import UpdaterPaths, deployment, messages
from codex_tg.updater.config_init import validate_bot_identity

_PRIVATE = "synthetic-private-marker"


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UpdaterPaths:
    paths = UpdaterPaths(root=tmp_path, env_file=tmp_path / "gateway.env", codex_home=tmp_path / "home")
    paths.data_dir.mkdir()
    monkeypatch.setattr(deployment, "wait_healthy", lambda *a, **kw: {"engines": {"codex": {"healthy": True}}})
    return paths


def _check(paths: UpdaterPaths, capsys: pytest.CaptureFixture[str], bootstrap: str) -> str:
    paths.env_file.write_text(f"CODEX_TG_AUTH={bootstrap}\nCODEX_TG_ENABLE_CLAUDE=0\n", encoding="utf-8")
    deployment.check(paths, version="4.0.0")
    output = capsys.readouterr()
    rendered = output.out + output.err
    assert _PRIVATE not in rendered and "provider.invalid" not in rendered
    assert "/status" in rendered and "/diagnose" in rendered
    return rendered


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize("active", ["api_key", "login", "disabled"])
def test_check_follows_active_codex_revision_after_rebinding(
    paths: UpdaterPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], locale: str, active: str,
) -> None:
    monkeypatch.setenv("CODEX_TG_LANGUAGE", locale)
    store = Credentials(paths.credentials_path)
    original_login = store.save("codex", "", "", "login")
    store.save("codex", "https://provider.invalid/v1", _PRIVATE)
    if active == "login":
        # A restore can select an earlier revision while retaining later history.
        store.data["active"]["codex"] = original_login
        paths.credentials_path.write_text(json.dumps(store.data), encoding="utf-8")
    elif active == "disabled":
        store.deactivate("codex")
    store.save("claude", "https://provider.invalid/v1", "synthetic-claude-only")
    before = paths.credentials_path.read_bytes()
    result = _check(paths, capsys, "api_key" if active == "login" else "login")
    assert paths.credentials_path.read_bytes() == before
    assert "synthetic-claude-only" not in result and all(ref not in result for ref in store.data["versions"])
    if active == "login":
        assert "sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login status" in result
    else:
        assert "login status" not in result
        if active == "api_key":
            assert "API" in result
        else:
            assert ("not configured" if locale == "en" else "未配置") in result


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize("case", [
    "missing", "directory", "unreadable", "corrupt", "duplicate", "dangling", "foreign", "invalid", "unknown_mode",
    "oversized", "empty", "hardlink",
])
def test_check_never_guesses_or_echoes_an_unavailable_binding(
    paths: UpdaterPaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], locale: str, case: str,
) -> None:
    monkeypatch.setenv("CODEX_TG_LANGUAGE", locale)
    path = paths.credentials_path
    if case == "directory":
        path.mkdir()
    elif case == "unreadable":
        Credentials(path).save("codex", "", "", "login")
        original = Path.lstat

        def restricted(candidate: Path) -> os.stat_result:
            if candidate == path:
                raise PermissionError(_PRIVATE)
            return original(candidate)

        monkeypatch.setattr(Path, "lstat", restricted)
    elif case == "hardlink":
        Credentials(path).save("codex", "", "", "login")
        (paths.data_dir / "alias.json").hardlink_to(path)
    elif case == "empty":
        Credentials(path).ensure_exists()
    elif case == "corrupt":
        path.write_text("{" + _PRIVATE, encoding="utf-8")
    elif case == "duplicate":
        path.write_text(
            '{"active":{},"active":{"codex":"r"},"versions":{"r":{"engine":"codex","auth":"login"}}}',
            encoding="utf-8",
        )
    elif case == "oversized":
        with path.open("wb") as stream:
            stream.write(b'{"active":{"codex":"r"},"versions":{"r":{"engine":"codex","auth":"login"}}}')
            stream.write(b" " * (8 * 1024 * 1024))
    elif case != "missing":
        entry = {"engine": "codex", "auth": "login"}
        if case == "foreign":
            entry["engine"] = "claude"
        elif case == "invalid":
            entry["api_key"] = _PRIVATE
        elif case == "unknown_mode":
            entry["auth"] = _PRIVATE
        ref = _PRIVATE if case == "dangling" else "r"
        path.write_text(json.dumps({"active": {"codex": ref}, "versions": {"r": entry}}), encoding="utf-8")
    output = _check(paths, capsys, "login")
    assert "login status" not in output
    assert ("unknown" if locale == "en" else "未知") in output
    if case == "missing":
        assert not path.exists()


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_bot_conflict_guidance_covers_unknown_identity_and_rotation(paths: UpdaterPaths, locale: str) -> None:
    paths.current.mkdir()
    claim = {"telegram_bot_token": "123456:synthetic-new"}
    for previous in ({}, {"TELEGRAM_BOT_TOKEN": "654321:synthetic-other"}):
        with pytest.raises(RuntimeError, match="^BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION$"):
            validate_bot_identity(claim, previous, paths)
    validate_bot_identity(claim, {"TELEGRAM_BOT_TOKEN": "123456:synthetic-old"}, paths)

    hint = messages.text("source.bot_conflict", locale).lower()
    required = (
        ("differ", "cannot be verified", "backup", "same bot", "logs", "chat", "separate installation")
        if locale == "en" else ("不一致", "无法核实", "备份", "同一 bot", "日志", "聊天", "单独安装")
    )
    assert all(word in hint for word in required)
