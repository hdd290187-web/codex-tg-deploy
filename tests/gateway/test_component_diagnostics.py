"""Keep diagnostics useful on a clean Codex-only installation."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from codex_tg import components, diagnostics
from codex_tg.i18n import locale_scope


@pytest.mark.parametrize("external", [False, True])
def test_probe_runs_only_pinned_cli_with_private_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external: bool) -> None:
    import codex_cli_bin

    bundled = tmp_path / "bundled"
    global_cli = tmp_path / "system-cli"
    monkeypatch.setattr(codex_cli_bin, "bundled_codex_path", lambda: bundled)
    monkeypatch.setattr(components.shutil, "which", lambda name: str(global_cli) if external else None)
    monkeypatch.setattr(components.metadata, "version", lambda _: "0.173.0")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "not-for-probe")
    monkeypatch.setenv("CODEX_TG_API_KEY", "not-for-probe")
    seen: list[Path] = []

    def version(argv: list[str], *, cwd: str, env: dict[str, str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == [str(bundled.resolve()), "--version"]
        assert env["HOME"] == env["CODEX_HOME"] == cwd and env["PATH"] == ""
        assert "not-for-probe" not in env.values() and list(Path(cwd).iterdir()) == []
        seen.append(Path(cwd))
        return subprocess.CompletedProcess(argv, 0, stdout="codex-cli 0.173.0\n")

    monkeypatch.setattr(components.subprocess, "run", version)
    result = components.codex_components()
    assert result["paired"] and len(seen) == 1 and not seen[0].exists()
    assert result["cli_installation"] == ("external" if external else "absent")
    assert result["cli_version"] == ""


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
@pytest.mark.parametrize("path", ["", "/usr/local/bin/codex"])
def test_system_cli_is_optional_in_both_locales(
    locale: str, path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics, "codex_components", lambda: {
        "sdk": "0.173.0", "runtime_version": "codex-cli 0.173.0", "runtime_path": "/bundled",
        "paired": True, "cli_path": path, "cli_installation": "external" if path else "absent",
    })
    monkeypatch.setattr(diagnostics, "_resolve_codex_home", lambda: tmp_path)
    with locale_scope(locale):
        rows = diagnostics._audit_codex_local(tmp_path, {})
    _, status, detail = rows[1]
    assert status == ("Optional" if locale == "en" else "可选")
    assert ("bundled runtime" if locale == "en" else "自带的运行时") in detail
    assert "未安装" not in detail and "None" not in detail
    if path:
        assert path in detail
