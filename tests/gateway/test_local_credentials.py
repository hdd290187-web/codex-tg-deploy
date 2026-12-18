"""Local credential rotation uses a disposable vault and never makes a model request."""

from __future__ import annotations

import getpass
import subprocess
import sys
from pathlib import Path

import pytest

from codex_tg.credentials import Credentials, official_base_url
from codex_tg.storage import UnifiedStorage
from codex_tg.updater import local_credentials as tool


@pytest.fixture
def offline(tmp_path, monkeypatch):
    data = tmp_path / "data"
    with UnifiedStorage(data / "gateway.db") as store:
        store.db.set_meta("endpoint_state:codex", "READY")
    vault = Credentials(data / "credentials.json")
    vault.save("codex", "https://original.invalid/v1", "synthetic-old-secret")
    monkeypatch.setattr(tool.host, "ROOT", tmp_path)
    monkeypatch.setattr(tool, "_host_ready", lambda _: True)
    return data


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize(
    ("engine", "method"), [("codex", "login"), ("codex", "api"), ("claude", "api"), ("claude", "custom")]
)
def test_select_exact_service_and_keep_old_revision(offline, monkeypatch, capsys, engine, method, locale) -> None:
    old = Credentials(offline / "credentials.json").current_ref("codex")
    address = "https://example.invalid/custom"
    entered = iter([address, engine] if method == "custom" else [engine])
    monkeypatch.setattr("builtins.input", lambda prompt: next(entered))
    key = "synthetic-new-credential"

    def read_key(prompt):
        assert method != "login"
        return key

    monkeypatch.setattr(getpass, "getpass", read_key)
    assert tool.main([engine, method, "--locale", locale]) == 0
    out, err = capsys.readouterr()
    assert not err and key not in out and ("Saved" if locale == "en" else "已保存") in out
    vault = Credentials(offline / "credentials.json")
    assert vault.get("codex", old)["base_url"] == "https://original.invalid/v1"
    endpoint = vault.get(engine)
    assert endpoint["base_url"] == (
        "" if method == "login" else address if method == "custom" else official_base_url(engine)
    )
    assert endpoint["api_key"] == ("" if method == "login" else key)
    assert endpoint["auth"] == ("login" if method == "login" else "api_key")
    with UnifiedStorage(offline / "gateway.db") as store:
        assert store.db.get_meta("endpoint_state:" + engine) == "UNTESTED"


def test_no_cross_endpoint_reuse_or_unconfirmed_replacement(offline, monkeypatch, capsys) -> None:
    original = (offline / "credentials.json").read_bytes()
    entered = iter(["https://example.invalid/v1", "codex", "wrong", "codex"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(entered))
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "synthetic-old-secret")
    assert tool.main(["codex", "custom"]) == 1
    assert tool.main(["codex", "api"]) == 2
    assert tool.main(["claude", "login"]) == 1
    ready = iter([True, False])
    monkeypatch.setattr(tool, "_host_ready", lambda _: next(ready))
    assert tool.main(["codex", "api"]) == 1
    assert (offline / "credentials.json").read_bytes() == original
    out, err = capsys.readouterr()
    assert "synthetic-old-secret" not in out + err


def test_stopped_service_rejects_queued_work(offline, monkeypatch) -> None:
    with UnifiedStorage(offline / "gateway.db") as store:
        store.sessions.ensure_chat(1001, 2002)
        store.tasks.enqueue(1001, 2002, "demo", "queued task", [], workspace_key="dm:2002")
    monkeypatch.setattr("builtins.input", lambda prompt: "codex")
    assert tool.main(["codex", "login"]) == 1
    assert Credentials(offline / "credentials.json").get("codex")["auth"] == "api_key"


def test_no_tty_and_bad_command_disclose_no_arguments(tmp_path) -> None:
    key = "sensitive-placeholder-value"
    for extra, code in [(["--help"], 0), (["codex", "api"], 1), (["codex", "api", key], 2)]:
        proc = subprocess.run(
            [sys.executable, "-IB", "-X", "utf8", str(Path(tool.__file__).resolve()), "--locale", "zh-CN", *extra],
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert proc.returncode == code and key not in proc.stdout + proc.stderr
        assert "Traceback" not in proc.stderr and (
            "中文" in proc.stdout or "登录" in proc.stdout or "网关" in proc.stdout or proc.stderr
        )
