"""Local configuration/schema checks used by the Gateway diagnostics.

These checks deliberately do not call a model or a provider.  They validate
the files that are actually present on the VPS against the authoritative v3.0
schema rules in :mod:`codex_tg.config_defaults`, ask the bundled runtimes to
parse them, and separately describe the command-line settings that the Gateway
applies for unattended turns.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .config_defaults import (
    validate_claude_settings,
    validate_codex_config,
)

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 compatibility (Ubuntu 22.04)
    import tomli as tomllib


@dataclass(frozen=True, slots=True)
class AuditResult:
    state: str
    detail: str


_WINDOWS_RUNTIME_ENV_KEYS: Final[tuple[str, ...]] = (
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "USERPROFILE",
    "HOME",
)
_CLAUDE_REQUIRED_FLAGS: Final[tuple[str, ...]] = (
    "--permission-mode",
    "--dangerously-skip-permissions",
    "--effort",
    "--autocompact",
    "--forward-subagent-text",
    "--output-format",
)
_BENIGN_TEMP_ALIAS_MARKER: Final[str] = "Refusing to create helper binaries under temporary dir"


def validate_codex_document(document: object) -> str | None:
    """Return a concise structural error for Codex 0.174.0 config shapes."""
    errors = validate_codex_config(document)
    return "；".join(errors) if errors else None


def validate_claude_document(document: object) -> str | None:
    """Return a concise structural error for Claude 2.1.332 settings shapes."""
    errors = validate_claude_settings(document)
    return "；".join(errors) if errors else None


def _read(path: Path) -> tuple[str | None, str | None]:
    if not path.exists():
        return None, None
    # Existing installations may deliberately keep CODEX_HOME/config.toml as
    # a symlink to an administrator-managed file; the Installer already writes
    # through that link atomically.  Follow it for the same effective file the
    # runtime reads, while rejecting directories and other special paths.
    if not path.is_file():
        return None, "配置路径不是普通文件"
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            return None, "配置文件超过 8 MiB 限制"
        return path.read_text("utf-8-sig"), None
    except (OSError, UnicodeError) as exc:
        return None, f"读取失败：{type(exc).__name__}"


def _build_codex_runtime_env(codex_home: Path) -> dict[str, str]:
    env: dict[str, str] = {
        "CODEX_HOME": str(codex_home),
        "PATH": os.environ.get("PATH", ""),
    }
    if sys.platform == "win32":
        for key in _WINDOWS_RUNTIME_ENV_KEYS:
            value = os.environ.get(key)
            if value:
                env[key] = value
    return env


def _classify_codex_stderr(stderr: str) -> AuditResult | None:
    invalid_lines: list[str] = []
    ignored_lines: list[str] = []
    deprecated_lines: list[str] = []

    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line or _BENIGN_TEMP_ALIAS_MARKER in line:
            continue
        if "Invalid configuration" in line or "Ignoring malformed agent role definition" in line:
            invalid_lines.append(line)
        elif " is ignored" in line:
            ignored_lines.append(line)
        elif "is deprecated" in line:
            deprecated_lines.append(line)

    if invalid_lines:
        return AuditResult("异常", "bundled runtime 报告配置无效：" + "；".join(invalid_lines)[:700])
    if ignored_lines:
        return AuditResult("警告", "bundled runtime 可启动，但忽略配置项：" + "；".join(ignored_lines)[:700])
    if deprecated_lines:
        return AuditResult("警告", "bundled runtime 可启动，但存在废弃配置项：" + "；".join(deprecated_lines)[:700])
    return None


def audit_codex(path: Path, runtime: str | None = None) -> AuditResult:
    text, error = _read(path)
    if error:
        return AuditResult("异常", error)
    if text is None:
        return AuditResult("未配置", "没有 config.toml；Gateway 仍通过 SDK 启动参数提供运行设置")
    try:
        document: object = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return AuditResult("异常", f"TOML 无效：{type(exc).__name__}")
    structure_error = validate_codex_document(document)
    if structure_error:
        return AuditResult("异常", structure_error)
    assert isinstance(document, dict)

    # This is a parser check against the exact bundled app-server binary used
    # by the Python SDK.  It catches unknown/deprecated/invalid keys without
    # making a network request.  The subprocess receives a copy in a private
    # temp home and never receives Gateway credentials.
    if runtime:
        try:
            with tempfile.TemporaryDirectory(prefix="codex-config-audit-") as directory:
                home = Path(directory)
                (home / "config.toml").write_text(text, encoding="utf-8")
                proc = subprocess.run(
                    [runtime, "app-server"],
                    input="",
                    text=True,
                    capture_output=True,
                    timeout=8,
                    env=_build_codex_runtime_env(home),
                )
                if proc.returncode:
                    detail = (proc.stderr or proc.stdout).strip().splitlines()[-1:]
                    return AuditResult(
                        "异常",
                        "bundled runtime 无法加载配置：" + (detail[0] if detail else "未知错误"),
                    )
                stderr_result = _classify_codex_stderr(proc.stderr or "")
                if stderr_result is not None:
                    return stderr_result
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AuditResult("未验证", f"无法运行 bundled runtime：{type(exc).__name__}")

    provider_id = str(document["model_provider"])
    providers_obj = document.get("model_providers")
    provider_cfg = providers_obj.get(provider_id) if isinstance(providers_obj, dict) else None
    ws_raw = provider_cfg.get("supports_websockets") if isinstance(provider_cfg, dict) else None
    if ws_raw is True:
        ws_status = "enabled"
    elif ws_raw is False:
        ws_status = "disabled"
    else:
        ws_status = "default(HTTP SSE)"

    context_window = document.get("model_context_window")
    compact_limit = document.get("model_auto_compact_token_limit")
    has_context = isinstance(context_window, int) and not isinstance(context_window, bool)
    has_compact = isinstance(compact_limit, int) and not isinstance(compact_limit, bool)
    if has_context:
        compact_desc = str(compact_limit) if has_compact else "Runtime 默认"
        limits = (
            f"context={context_window}, auto_compact={compact_desc}"
            "（中转站实际上限仍需模型目录或请求验证）"
        )
    elif has_compact:
        limits = (
            f"context=Runtime 默认, auto_compact={compact_limit}"
            "（上下文窗口由模型/Runtime决定）"
        )
    else:
        limits = "未在文件中固定上下文窗口（由模型/Runtime决定）"
    effective = (
        f"WebSocket={ws_status}；Gateway Turn 覆盖 approval=never、"
        f"sandbox=danger-full-access、provider={provider_id}"
    )
    return AuditResult(
        "正常",
        f"{provider_id} / Responses / model={document.get('model', '未设置')}；{limits}；{effective}",
    )


def audit_claude(path: Path, command: str | None = None) -> AuditResult:
    text, error = _read(path)
    if error:
        return AuditResult("异常", error)
    if text is None:
        return AuditResult("未配置", "没有 settings.json；Gateway 使用明确的 CLI 启动覆盖")
    try:
        document: object = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return AuditResult("异常", f"JSON 无效：{type(exc).__name__}")
    structure_error = validate_claude_document(document)
    if structure_error:
        return AuditResult("异常", structure_error)
    assert isinstance(document, dict)

    if command:
        try:
            probe = subprocess.run([command, "--help"], capture_output=True, text=True, timeout=8)
            if probe.returncode and not probe.stdout:
                return AuditResult("未验证", "Claude CLI --help 执行失败")
            missing = [flag for flag in _CLAUDE_REQUIRED_FLAGS if flag not in probe.stdout]
            if missing:
                return AuditResult("异常", "Claude CLI 缺少 Gateway 所需参数：" + ", ".join(missing))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AuditResult("未验证", f"无法读取 Claude CLI 参数：{type(exc).__name__}")

    effort_desc = document.get("effortLevel", "由 Gateway --effort 提供")
    effective = (
        "Gateway 使用 bypassPermissions + skip-permissions + --autocompact + --forward-subagent-text"
        "（完整加载用户与项目级 CLAUDE.md、AGENTS.md、Skills、Plugins 与 Hooks）"
    )
    return AuditResult(
        "正常",
        f"model={document.get('model', '由 Gateway --model 提供')} / effort={effort_desc}；{effective}",
    )
