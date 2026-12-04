"""Static manifest/settings checks, Codex SDK probe builder, and Claude CLI smoke verifier."""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
from pathlib import Path

from ...config import CLAUDE_EFFORTS
from ...security import redact
from .models import (
    CLAUDE_REQUIRED_HELP_FLAGS,
    SHA256_RE,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    VerificationCheck,
    _import_gateway_config_modules,
    _is_valid_https_url,
    _isolated_subprocess_env,
    _parse_semver,
    resolve_package_attr,
)


def build_codex_probe_script(expected_version: str, *, verify_version: bool = True) -> str:
    """Build a standalone Python probe checking Codex 0.173.0+ SDK/protocol symbols."""
    payload = json.dumps(
        {"expected_version": expected_version, "verify_version": verify_version},
        ensure_ascii=True,
    )
    return (
        "import importlib.metadata as md, json, sys\n"
        f"cfg = json.loads({payload!r})\n"
        "errors = []\n"
        "if cfg['verify_version']:\n"
        "    for pkg in ('openai-codex', 'openai-codex-cli-bin'):\n"
        "        try:\n"
        "            got = md.version(pkg)\n"
        "            if got != cfg['expected_version']:\n"
        "                errors.append(f'{pkg} version {got} != {cfg[\"expected_version\"]}')\n"
        "        except Exception as exc:\n"
        "            errors.append(f'{pkg} metadata missing: {exc}')\n"
        "try:\n"
        "    import openai_codex.api as api\n"
        "    import openai_codex.models as models\n"
        "    try:\n"
        "        import openai_codex.generated.v2_all as v2_all\n"
        "    except Exception:\n"
        "        v2_all = None\n"
        "    for cls_name in ('AsyncCodexClient', 'AsyncThread', 'AsyncTurnHandle'):\n"
        "        if not hasattr(api, cls_name):\n"
        "            errors.append(f'openai_codex.api missing {cls_name}')\n"
        "    method_checks = (\n"
        "        ('AsyncTurnHandle', 'steer'),\n"
        "        ('AsyncThread', 'compact'),\n"
        "        ('AsyncCodexClient', 'thread_goal_set'),\n"
        "        ('AsyncCodexClient', 'thread_goal_clear'),\n"
        "        ('AsyncCodexClient', 'pause_goal'),\n"
        "        ('AsyncCodexClient', 'start_goal_operation'),\n"
        "    )\n"
        "    for cls_name, attr in method_checks:\n"
        "        cls = getattr(api, cls_name, None)\n"
        "        if cls is None or not hasattr(cls, attr):\n"
        "            errors.append(f'missing {cls_name}.{attr}')\n"
        "    model_symbols = (\n"
        "        'ThreadGoal',\n"
        "        'TurnPlanUpdatedNotification',\n"
        "        'ContextCompactedNotification',\n"
        "        'CollabAgentToolCallThreadItem',\n"
        "        'SubAgentActivityThreadItem',\n"
        "    )\n"
        "    for sym in model_symbols:\n"
        "        in_models = hasattr(models, sym)\n"
        "        in_v2 = v2_all is not None and hasattr(v2_all, sym)\n"
        "        if not (in_models or in_v2):\n"
        "            errors.append(f'missing protocol symbol {sym}')\n"
        "except Exception as exc:\n"
        "    errors.append(f'import failure: {type(exc).__name__}: {exc}')\n"
        "print(json.dumps({'ok': not errors, 'errors': errors}, ensure_ascii=False))\n"
        "raise SystemExit(0 if not errors else 1)\n"
    )


def verify_claude_cli_binary(
    binary_path: Path,
    expected_version: str,
    *,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
    timeout: float = 20.0,
) -> VerificationCheck:
    """Verify a local Claude CLI binary's SHA-256, ``--version``, and required v3.0 flags."""
    start = time.monotonic()

    def _elapsed_ms() -> int:
        return int((time.monotonic() - start) * 1000)

    if not binary_path.is_file():
        return VerificationCheck(
            name="claude_cli_smoke",
            passed=False,
            detail=f"Claude 二进制不存在：{binary_path}",
            duration_ms=_elapsed_ms(),
        )

    if expected_sha256 is not None or expected_size is not None:
        hasher = hashlib.sha256()
        total = 0
        with binary_path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                hasher.update(chunk)
                total += len(chunk)
        if expected_size is not None and total != expected_size:
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail=f"Claude 二进制大小不匹配：{total} != {expected_size}",
                duration_ms=_elapsed_ms(),
            )
        if expected_sha256 is not None and hasher.hexdigest() != expected_sha256.lower():
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail="Claude 二进制 SHA-256 校验失败",
                duration_ms=_elapsed_ms(),
            )

    with tempfile.TemporaryDirectory(prefix="codex-claude-smoke-") as tmp_dir:
        env = _isolated_subprocess_env(Path(tmp_dir))
        try:
            ver_proc = subprocess.run(
                [str(binary_path), "--version"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail=redact(f"Claude --version 执行失败：{type(exc).__name__}: {exc}"),
                duration_ms=_elapsed_ms(),
            )
        version_out = f"{ver_proc.stdout}\n{ver_proc.stderr}".strip()
        if ver_proc.returncode != 0 or expected_version not in version_out:
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail=redact(
                    f"Claude --version 不匹配（期望 {expected_version}，输出 {version_out[:180]!r}）"
                ),
                duration_ms=_elapsed_ms(),
            )

        try:
            help_proc = subprocess.run(
                [str(binary_path), "--help"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail=redact(f"Claude --help 执行失败：{type(exc).__name__}: {exc}"),
                duration_ms=_elapsed_ms(),
            )
        help_out = f"{help_proc.stdout}\n{help_proc.stderr}"
        if help_proc.returncode != 0 and not help_proc.stdout.strip():
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail=redact(f"Claude --help 退出码异常：{help_proc.returncode}"),
                duration_ms=_elapsed_ms(),
            )
        missing = [flag for flag in CLAUDE_REQUIRED_HELP_FLAGS if flag not in help_out]
        if missing:
            return VerificationCheck(
                name="claude_cli_smoke",
                passed=False,
                detail="Claude CLI 缺少 Gateway 必需参数：" + ", ".join(missing),
                duration_ms=_elapsed_ms(),
            )

    return VerificationCheck(
        name="claude_cli_smoke",
        passed=True,
        detail=f"Claude CLI {expected_version} SHA-256、--version 与全部 {len(CLAUDE_REQUIRED_HELP_FLAGS)} 项必需参数校验通过",
        duration_ms=_elapsed_ms(),
    )


def check_codex_manifest(candidate: CodexReleaseCandidate) -> VerificationCheck:
    """Validate Codex SDK/CLI semver pairing and dual-arch wheel URL/SHA-256 integrity."""
    start = time.monotonic()
    errors: list[str] = []
    if _parse_semver(candidate.version) is None:
        errors.append(f"Codex SDK 版本非法：{candidate.version}")
    if _parse_semver(candidate.cli_version) is None:
        errors.append(f"Codex CLI 版本非法：{candidate.cli_version}")
    if candidate.version != candidate.cli_version:
        errors.append(f"Codex SDK ({candidate.version}) 与 CLI ({candidate.cli_version}) 版本不一致")
    if not _is_valid_https_url(candidate.sdk_wheel.url) or not SHA256_RE.fullmatch(candidate.sdk_wheel.sha256):
        errors.append("Codex SDK wheel URL 或 SHA-256 无效")
    for arch in ("x86_64", "aarch64"):
        wheel = candidate.cli_wheels.get(arch)
        if wheel is None:
            errors.append(f"Codex CLI 缺少 {arch} wheel")
        elif not _is_valid_https_url(wheel.url) or not SHA256_RE.fullmatch(wheel.sha256):
            errors.append(f"Codex CLI {arch} wheel URL 或 SHA-256 无效")
    elapsed = int((time.monotonic() - start) * 1000)
    if errors:
        return VerificationCheck("codex_manifest_pairing", False, "；".join(errors), elapsed)
    return VerificationCheck(
        "codex_manifest_pairing",
        True,
        f"Codex SDK/CLI {candidate.version} 配对与双架构 wheel SHA-256 有效",
        elapsed,
    )


def check_claude_manifest(candidate: ClaudeReleaseCandidate) -> VerificationCheck:
    """Validate Claude release semver and dual-platform binary URL/SHA-256/size metadata."""
    start = time.monotonic()
    errors: list[str] = []
    if _parse_semver(candidate.version) is None:
        errors.append(f"Claude 版本非法：{candidate.version}")
    for plat in ("linux-x64", "linux-arm64"):
        asset = candidate.assets.get(plat)
        if asset is None:
            errors.append(f"Claude 缺少 {plat} 平台条目")
        else:
            if not _is_valid_https_url(asset.url):
                errors.append(f"Claude {plat} URL 非 HTTPS")
            if not SHA256_RE.fullmatch(asset.sha256):
                errors.append(f"Claude {plat} SHA-256 无效")
            if asset.size <= 0:
                errors.append(f"Claude {plat} size 无效")
    elapsed = int((time.monotonic() - start) * 1000)
    if errors:
        return VerificationCheck("claude_manifest_integrity", False, "；".join(errors), elapsed)
    return VerificationCheck(
        "claude_manifest_integrity",
        True,
        f"Claude {candidate.version} linux-x64/linux-arm64 清单与 SHA-256 有效",
        elapsed,
    )


def check_claude_v3_settings() -> VerificationCheck:
    """Validate the authoritative Claude v3.0 settings template and all 5 effort levels."""
    start = time.monotonic()
    import_fn = resolve_package_attr("_import_gateway_config_modules", _import_gateway_config_modules)
    config_defaults, _ = import_fn()
    rendered = str(config_defaults.render_claude_settings())
    parsed = json.loads(rendered)
    errors: list[str] = [str(err) for err in config_defaults.validate_claude_settings(parsed)]
    perms = parsed.get("permissions")
    if not isinstance(perms, dict) or perms.get("defaultMode") != "bypassPermissions":
        errors.append("默认 Claude 模板未启用 permissions.defaultMode=bypassPermissions")
    for effort in CLAUDE_EFFORTS:
        sample = dict(parsed)
        sample["effortLevel"] = effort
        effort_errors = config_defaults.validate_claude_settings(sample)
        if effort_errors:
            errors.append(f"effort={effort} 校验失败：{'; '.join(str(e) for e in effort_errors)}")
    elapsed = int((time.monotonic() - start) * 1000)
    if errors:
        return VerificationCheck("claude_v3_settings_validation", False, "；".join(errors), elapsed)
    return VerificationCheck(
        "claude_v3_settings_validation",
        True,
        "Claude v3.0 权威模板（bypassPermissions + 5 档 effort）校验通过",
        elapsed,
    )
