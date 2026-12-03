"""Upstream component tracking, isolated sandbox verification, Ed25519 publishing, and rollback."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib
import json
import logging
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

import httpx

from ..config import CLAUDE_EFFORTS, Settings
from ..db import Database
from ..security import (
    atomic_write_bytes,
    load_ed25519_private_key,
    redact,
    verify_ed25519_signature,
)

LOG = logging.getLogger("codex_deploy.component_sync")

CODEX_BASELINE_VERSION: Final[str] = "0.173.0"
CLAUDE_BASELINE_VERSION: Final[str] = "2.1.332"
DEFAULT_PYPI_BASE: Final[str] = "https://pypi.org/pypi"
DEFAULT_CLAUDE_RELEASES_URL: Final[str] = "https://downloads.claude.ai/claude-code-releases"
MAX_DOWNLOAD_BYTES: Final[int] = 512 * 1024 * 1024
SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

CLAUDE_REQUIRED_HELP_FLAGS: Final[tuple[str, ...]] = (
    "--autocompact",
    "--forward-subagent-text",
    "--setting-sources",
    "--effort",
    "--output-format",
    "stream-json",
    "--permission-mode",
    "--dangerously-skip-permissions",
)
_WINDOWS_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
)


def _import_gateway_config_modules() -> tuple[Any, Any]:
    try:
        from codex_tg import config_audit, config_defaults
    except ModuleNotFoundError:
        for parent in Path(__file__).resolve().parents:
            candidate = parent / "gateway"
            if (candidate / "codex_tg" / "config_defaults.py").is_file():
                gateway_dir = str(candidate)
                if gateway_dir not in sys.path:
                    sys.path.insert(0, gateway_dir)
                break
        from codex_tg import config_audit, config_defaults
    return config_defaults, config_audit


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    match = SEMVER_RE.fullmatch(version.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _is_valid_https_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username and not parsed.password


def _host_arch() -> str:
    raw = platform.machine().lower()
    if raw in {"x86_64", "amd64"}:
        return "x86_64"
    if raw in {"aarch64", "arm64"}:
        return "aarch64"
    return raw


def _isolated_subprocess_env(sandbox_dir: Path) -> dict[str, str]:
    home = sandbox_dir / "home"
    codex_home = sandbox_dir / "codex-home"
    tmp_dir = sandbox_dir / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    codex_home.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CODEX_HOME": str(codex_home),
        "TMPDIR": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "TMP": str(tmp_dir),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    }
    if os.name == "nt":
        for key in _WINDOWS_ENV_ALLOWLIST:
            val = os.environ.get(key)
            if val:
                env[key] = val
    return env


@dataclass(frozen=True, slots=True)
class WheelAsset:
    """Verified Python wheel asset metadata from PyPI."""

    filename: str
    url: str
    sha256: str
    size: int
    arch: str = "any"

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "url": self.url,
            "sha256": self.sha256,
            "size": self.size,
            "arch": self.arch,
        }


@dataclass(frozen=True, slots=True)
class CodexReleaseCandidate:
    """Paired ``openai-codex`` SDK and ``openai-codex-cli-bin`` release candidate."""

    version: str
    cli_version: str
    sdk_wheel: WheelAsset
    cli_wheels: dict[str, WheelAsset]

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "cli_version": self.cli_version,
            "sdk": {
                "package": "openai-codex",
                "version": self.version,
                **self.sdk_wheel.to_dict(),
            },
            "cli_bin": {
                "package": "openai-codex-cli-bin",
                "version": self.cli_version,
                "wheels": {arch: wheel.to_dict() for arch, wheel in sorted(self.cli_wheels.items())},
            },
        }


@dataclass(frozen=True, slots=True)
class ClaudeBinaryAsset:
    """Official Claude Code native Linux binary asset metadata."""

    platform: str
    arch: str
    file: str
    url: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "arch": self.arch,
            "file": self.file,
            "url": self.url,
            "sha256": self.sha256,
            "size": self.size,
        }


@dataclass(frozen=True, slots=True)
class ClaudeReleaseCandidate:
    """Official Claude Code ``stable`` release candidate."""

    version: str
    base_url: str
    assets: dict[str, ClaudeBinaryAsset]

    def to_manifest_dict(self) -> dict[str, Any]:
        platforms_map = {plat: asset.to_dict() for plat, asset in sorted(self.assets.items())}
        arch_assets = {
            asset.arch: {
                "file": asset.file,
                "url": asset.url,
                "sha256": asset.sha256,
                "size": asset.size,
            }
            for asset in self.assets.values()
        }
        return {
            "version": self.version,
            "base_url": self.base_url,
            "platforms": platforms_map,
            "assets": arch_assets,
        }


@dataclass(frozen=True, slots=True)
class ComponentCandidate:
    """Combined upstream Codex + Claude release candidate."""

    codex: CodexReleaseCandidate
    claude: ClaudeReleaseCandidate
    source: str = "upstream"


@dataclass(frozen=True, slots=True)
class VerificationCheck:
    """Single compatibility or integrity check result."""

    name: str
    passed: bool
    detail: str
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Aggregate result of all sandbox compatibility checks."""

    passed: bool
    checks: tuple[VerificationCheck, ...]
    summary: str

    def to_check_dicts(self) -> list[dict[str, Any]]:
        return [check.to_dict() for check in self.checks]


@dataclass(frozen=True, slots=True)
class SyncOutcome:
    """Structured outcome of a check, bootstrap, or rollback execution."""

    job_id: str
    action: str
    status: str
    release_id: str | None
    codex_version: str | None
    claude_version: str | None
    summary: str
    checks: tuple[VerificationCheck, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "action": self.action,
            "status": self.status,
            "release_id": self.release_id,
            "codex_version": self.codex_version,
            "claude_version": self.claude_version,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
            "error": self.error,
        }


class UpstreamFetcher(Protocol):
    """Protocol for querying upstream PyPI and Anthropic release metadata."""

    def fetch_latest(
        self,
        *,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> ComponentCandidate: ...


class SandboxVerifier(Protocol):
    """Protocol for running isolated zero-key compatibility verification."""

    def verify(self, candidate: ComponentCandidate) -> VerificationReport: ...


def _extract_wheel_asset(item: dict[str, Any], arch: str) -> WheelAsset | None:
    if item.get("packagetype") != "bdist_wheel" or bool(item.get("yanked", False)):
        return None
    filename = str(item.get("filename", ""))
    url = str(item.get("url", ""))
    digests = item.get("digests")
    sha256 = str(digests.get("sha256", "")).lower() if isinstance(digests, dict) else ""
    raw_size = item.get("size", 0)
    size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
    if not filename.endswith(".whl") or not _is_valid_https_url(url) or not SHA256_RE.fullmatch(sha256):
        return None
    return WheelAsset(filename=filename, url=url, sha256=sha256, size=size, arch=arch)


def _select_sdk_wheel(files: list[Any]) -> WheelAsset | None:
    fallback: WheelAsset | None = None
    for entry in files:
        if not isinstance(entry, dict):
            continue
        asset = _extract_wheel_asset(entry, "any")
        if asset is None:
            continue
        if "none-any.whl" in asset.filename:
            return asset
        if fallback is None:
            fallback = asset
    return fallback


def _select_cli_wheels(files: list[Any]) -> dict[str, WheelAsset]:
    selected: dict[str, WheelAsset] = {}
    for entry in files:
        if not isinstance(entry, dict):
            continue
        filename = str(entry.get("filename", ""))
        lower = filename.lower()
        if not lower.endswith(".whl") or "manylinux" not in lower or "musllinux" in lower:
            continue
        if "x86_64" in lower and "x86_64" not in selected:
            asset = _extract_wheel_asset(entry, "x86_64")
            if asset is not None:
                selected["x86_64"] = asset
        elif "aarch64" in lower and "aarch64" not in selected:
            asset = _extract_wheel_asset(entry, "aarch64")
            if asset is not None:
                selected["aarch64"] = asset
    return selected


class HttpUpstreamFetcher:
    """Official upstream metadata fetcher for PyPI (Codex) and Anthropic GCS (Claude)."""

    def __init__(
        self,
        *,
        pypi_base: str = DEFAULT_PYPI_BASE,
        claude_base: str = DEFAULT_CLAUDE_RELEASES_URL,
        timeout: float = 25.0,
        client: httpx.Client | None = None,
        max_codex_fallback_versions: int = 8,
    ) -> None:
        self.pypi_base = pypi_base.rstrip("/")
        self.claude_base = claude_base.rstrip("/")
        self.timeout = timeout
        self._client = client
        self.max_codex_fallback_versions = max_codex_fallback_versions

    @contextlib.contextmanager
    def _http_client(self) -> Iterator[httpx.Client]:
        if self._client is not None:
            yield self._client
            return
        with httpx.Client(
            timeout=httpx.Timeout(self.timeout, connect=10.0),
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": "codex-tg-deploy/3.0"},
        ) as client:
            yield client

    def _fetch_json(self, client: httpx.Client, url: str) -> dict[str, Any]:
        resp = client.get(url)
        resp.raise_for_status()
        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise RuntimeError(f"upstream response from {url} is not a JSON object")
        return parsed

    def _resolve_codex_version(
        self,
        client: httpx.Client,
        version: str,
        sdk_files: list[Any],
    ) -> CodexReleaseCandidate | None:
        sdk_wheel = _select_sdk_wheel(sdk_files)
        if sdk_wheel is None:
            return None
        cli_url = f"{self.pypi_base}/openai-codex-cli-bin/{version}/json"
        cli_resp = client.get(cli_url)
        if cli_resp.status_code == 404:
            return None
        cli_resp.raise_for_status()
        cli_data = cli_resp.json()
        if not isinstance(cli_data, dict):
            return None
        cli_files = cli_data.get("urls")
        if not isinstance(cli_files, list):
            return None
        cli_wheels = _select_cli_wheels(cli_files)
        if "x86_64" not in cli_wheels or "aarch64" not in cli_wheels:
            return None
        return CodexReleaseCandidate(
            version=version,
            cli_version=version,
            sdk_wheel=sdk_wheel,
            cli_wheels=cli_wheels,
        )

    def _fetch_codex(self, client: httpx.Client, pinned_version: str | None) -> CodexReleaseCandidate:
        if pinned_version is not None:
            if _parse_semver(pinned_version) is None:
                raise RuntimeError(f"invalid Codex version: {pinned_version}")
            sdk_data = self._fetch_json(client, f"{self.pypi_base}/openai-codex/{pinned_version}/json")
            sdk_files = sdk_data.get("urls")
            if not isinstance(sdk_files, list):
                raise RuntimeError(f"openai-codex {pinned_version} missing wheel metadata")
            candidate = self._resolve_codex_version(client, pinned_version, sdk_files)
            if candidate is None:
                raise RuntimeError(
                    f"openai-codex {pinned_version} does not have complete paired x86_64/aarch64 cli-bin wheels"
                )
            return candidate

        index_data = self._fetch_json(client, f"{self.pypi_base}/openai-codex/json")
        releases = index_data.get("releases")
        if not isinstance(releases, dict):
            raise RuntimeError("PyPI openai-codex metadata missing releases map")

        ranked: list[tuple[tuple[int, int, int], str, list[Any]]] = []
        for raw_ver, raw_files in releases.items():
            parsed = _parse_semver(str(raw_ver))
            if parsed is None or not isinstance(raw_files, list):
                continue
            if _select_sdk_wheel(raw_files) is None:
                continue
            ranked.append((parsed, str(raw_ver), raw_files))

        ranked.sort(key=lambda item: item[0], reverse=True)
        skipped: list[str] = []
        for _, version, sdk_files in ranked[: self.max_codex_fallback_versions]:
            candidate = self._resolve_codex_version(client, version, sdk_files)
            if candidate is not None:
                return candidate
            skipped.append(version)

        raise RuntimeError(
            "no stable openai-codex version found with complete paired x86_64 + aarch64 cli-bin wheels"
            + (f" (checked: {', '.join(skipped)})" if skipped else "")
        )

    def _fetch_claude(self, client: httpx.Client, pinned_version: str | None) -> ClaudeReleaseCandidate:
        if pinned_version is not None:
            version = pinned_version.strip()
        else:
            stable_resp = client.get(f"{self.claude_base}/stable")
            stable_resp.raise_for_status()
            version = stable_resp.text.strip()

        if _parse_semver(version) is None:
            raise RuntimeError(f"invalid Claude stable version: {version!r}")

        manifest_url = f"{self.claude_base}/{version}/manifest.json"
        manifest = self._fetch_json(client, manifest_url)
        platforms_raw = manifest.get("platforms")
        if not isinstance(platforms_raw, dict):
            raise RuntimeError(f"Claude manifest {version} missing platforms object")

        assets: dict[str, ClaudeBinaryAsset] = {}
        for plat_name, arch in (("linux-x64", "x86_64"), ("linux-arm64", "aarch64")):
            info = platforms_raw.get(plat_name)
            if not isinstance(info, dict):
                raise RuntimeError(f"Claude manifest {version} missing platform {plat_name}")
            checksum = str(info.get("checksum", "")).lower()
            raw_size = info.get("size", 0)
            size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
            if not SHA256_RE.fullmatch(checksum) or size <= 0:
                raise RuntimeError(f"Claude manifest {version} has invalid checksum or size for {plat_name}")
            rel_file = f"{plat_name}/claude"
            asset_url = f"{self.claude_base}/{version}/{rel_file}"
            if not _is_valid_https_url(asset_url):
                raise RuntimeError(f"Claude asset URL is not HTTPS: {asset_url}")
            assets[plat_name] = ClaudeBinaryAsset(
                platform=plat_name,
                arch=arch,
                file=rel_file,
                url=asset_url,
                sha256=checksum,
                size=size,
            )

        return ClaudeReleaseCandidate(
            version=version,
            base_url=f"{self.claude_base}/{version}",
            assets=assets,
        )

    def fetch_latest(
        self,
        *,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> ComponentCandidate:
        with self._http_client() as client:
            codex = self._fetch_codex(client, codex_version)
            claude = self._fetch_claude(client, claude_version)
        return ComponentCandidate(
            codex=codex,
            claude=claude,
            source="pinned" if (codex_version or claude_version) else "upstream",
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


class IsolatedSandboxVerifier:
    """Zero-API-key isolated temporary-environment compatibility verifier."""

    def __init__(
        self,
        *,
        python_executable: Path | None = None,
        allow_local_codex_shortcut: bool = True,
        claude_download_client: httpx.Client | None = None,
        claude_binary_override: Path | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        self.python_executable = python_executable or Path(sys.executable)
        self.allow_local_codex_shortcut = allow_local_codex_shortcut
        self._claude_client = claude_download_client
        self.claude_binary_override = claude_binary_override
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _check_codex_manifest(candidate: CodexReleaseCandidate) -> VerificationCheck:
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

    @staticmethod
    def _check_claude_manifest(candidate: ClaudeReleaseCandidate) -> VerificationCheck:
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

    @staticmethod
    def _check_claude_v3_settings() -> VerificationCheck:
        start = time.monotonic()
        config_defaults, _ = _import_gateway_config_modules()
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

    def _download_verified(self, url: str, target: Path, expected_sha256: str, expected_size: int | None = None) -> None:
        client = self._claude_client
        own_client = client is None
        if client is None:
            client = httpx.Client(
                timeout=httpx.Timeout(120.0, connect=15.0),
                follow_redirects=True,
                trust_env=False,
                headers={"User-Agent": "codex-tg-deploy/3.0"},
            )
        try:
            hasher = hashlib.sha256()
            total = 0
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with target.open("wb") as output:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError("downloaded artifact exceeds 512 MiB limit")
                        hasher.update(chunk)
                        output.write(chunk)
            if hasher.hexdigest() != expected_sha256.lower():
                raise RuntimeError(f"SHA-256 mismatch downloading {target.name}")
            if expected_size is not None and expected_size > 0 and total != expected_size:
                raise RuntimeError(f"size mismatch downloading {target.name}: {total} != {expected_size}")
        finally:
            if own_client:
                client.close()

    def _local_codex_matches(self, expected_version: str, env: dict[str, str]) -> bool:
        if not self.allow_local_codex_shortcut:
            return False
        code = (
            "import importlib.metadata as md, sys; "
            "raise SystemExit(0 if md.version('openai-codex') == sys.argv[1] "
            "and md.version('openai-codex-cli-bin') == sys.argv[1] else 1)"
        )
        try:
            proc = subprocess.run(
                [str(self.python_executable), "-c", code, expected_version],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _prepare_codex_sandbox_python(
        self,
        candidate: CodexReleaseCandidate,
        sandbox_dir: Path,
        env: dict[str, str],
    ) -> Path:
        if self._local_codex_matches(candidate.version, env):
            return self.python_executable

        venv_dir = sandbox_dir / "codex-venv"
        subprocess.run(
            [str(self.python_executable), "-m", "venv", str(venv_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            check=True,
        )
        venv_python = (
            venv_dir / "Scripts" / "python.exe"
            if os.name == "nt"
            else venv_dir / "bin" / "python"
        )
        wheels_dir = sandbox_dir / "wheels"
        wheels_dir.mkdir(parents=True, exist_ok=True)

        sdk_path = wheels_dir / Path(candidate.sdk_wheel.filename).name
        self._download_verified(
            candidate.sdk_wheel.url,
            sdk_path,
            candidate.sdk_wheel.sha256,
            candidate.sdk_wheel.size or None,
        )
        host_arch = _host_arch()
        cli_wheel = candidate.cli_wheels.get(host_arch)
        install_targets: list[str] = [str(sdk_path)]
        if cli_wheel is not None and os.name != "nt":
            cli_path = wheels_dir / Path(cli_wheel.filename).name
            self._download_verified(cli_wheel.url, cli_path, cli_wheel.sha256, cli_wheel.size or None)
            install_targets.append(str(cli_path))
        else:
            install_targets.append(f"openai-codex-cli-bin=={candidate.cli_version}")

        proc = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", *install_targets],
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            env=env,
        )
        if proc.returncode != 0:
            detail = redact((proc.stderr or proc.stdout).strip()[-600:])
            raise RuntimeError(f"隔离 venv 安装 Codex 失败：{detail}")
        return venv_python

    def _run_codex_sandbox_checks(
        self,
        candidate: CodexReleaseCandidate,
        sandbox_dir: Path,
        env: dict[str, str],
    ) -> list[VerificationCheck]:
        start_sym = time.monotonic()
        try:
            sandbox_python = self._prepare_codex_sandbox_python(candidate, sandbox_dir, env)
        except Exception as exc:
            elapsed = int((time.monotonic() - start_sym) * 1000)
            msg = redact(f"准备隔离 Codex 沙箱失败：{exc}")
            return [
                VerificationCheck("codex_sdk_protocol_symbols", False, msg, elapsed),
                VerificationCheck("codex_cli_and_config_smoke", False, "跳过：Codex 沙箱未就绪", 0),
            ]

        probe_script = build_codex_probe_script(candidate.version)
        try:
            probe_proc = subprocess.run(
                [str(sandbox_python), "-c", probe_script],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            elapsed_sym = int((time.monotonic() - start_sym) * 1000)
            if probe_proc.returncode == 0:
                sym_check = VerificationCheck(
                    "codex_sdk_protocol_symbols",
                    True,
                    f"openai-codex {candidate.version} 核心 SDK/Goal/Steer/Plan/SubAgent/Compact 符号齐全",
                    elapsed_sym,
                )
            else:
                detail = redact((probe_proc.stdout or probe_proc.stderr).strip()[-600:])
                sym_check = VerificationCheck(
                    "codex_sdk_protocol_symbols",
                    False,
                    f"Codex SDK 协议符号校验失败：{detail}",
                    elapsed_sym,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            elapsed_sym = int((time.monotonic() - start_sym) * 1000)
            sym_check = VerificationCheck(
                "codex_sdk_protocol_symbols",
                False,
                redact(f"Codex SDK 符号探测异常：{exc}"),
                elapsed_sym,
            )

        start_cli = time.monotonic()
        config_defaults, config_audit = _import_gateway_config_modules()
        try:
            path_proc = subprocess.run(
                [str(sandbox_python), "-c", "from codex_cli_bin import bundled_codex_path; print(bundled_codex_path())"],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            if path_proc.returncode != 0 or not path_proc.stdout.strip():
                raise RuntimeError(redact((path_proc.stderr or "bundled_codex_path() failed").strip()[-300:]))
            codex_bin = path_proc.stdout.strip().splitlines()[-1].strip()
            ver_proc = subprocess.run(
                [codex_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            ver_text = (ver_proc.stdout or ver_proc.stderr).strip()
            if ver_proc.returncode != 0 or candidate.cli_version not in ver_text:
                raise RuntimeError(f"codex --version 不匹配（期望 {candidate.cli_version}，输出 {ver_text!r}）")

            config_path = Path(env["CODEX_HOME"]) / "config.toml"
            config_path.write_text(str(config_defaults.render_codex_config()), encoding="utf-8")
            audit_result = config_audit.audit_codex(config_path, runtime=codex_bin)
            elapsed_cli = int((time.monotonic() - start_cli) * 1000)
            if str(audit_result.state) == "正常":
                cli_check = VerificationCheck(
                    "codex_cli_and_config_smoke",
                    True,
                    f"{ver_text} app-server 加载 v3.0 config.toml 冒烟通过",
                    elapsed_cli,
                )
            else:
                cli_check = VerificationCheck(
                    "codex_cli_and_config_smoke",
                    False,
                    redact(f"codex app-server 配置自检异常（{audit_result.state}）：{audit_result.detail}"),
                    elapsed_cli,
                )
        except Exception as exc:
            elapsed_cli = int((time.monotonic() - start_cli) * 1000)
            cli_check = VerificationCheck(
                "codex_cli_and_config_smoke",
                False,
                redact(f"Codex CLI 冒烟失败：{exc}"),
                elapsed_cli,
            )
        return [sym_check, cli_check]

    def _run_claude_cli_smoke(
        self,
        candidate: ClaudeReleaseCandidate,
        sandbox_dir: Path,
    ) -> VerificationCheck:
        if self.claude_binary_override is not None:
            return verify_claude_cli_binary(self.claude_binary_override, candidate.version)

        host_arch = _host_arch()
        plat_key = "linux-arm64" if host_arch == "aarch64" else "linux-x64"
        asset = candidate.assets.get(plat_key)
        if asset is None:
            return VerificationCheck(
                "claude_cli_smoke",
                False,
                f"Claude 候选缺少当前宿主机平台资产：{plat_key}",
                0,
            )
        start = time.monotonic()
        target = sandbox_dir / "claude"
        try:
            self._download_verified(asset.url, target, asset.sha256, asset.size)
            if os.name != "nt":
                os.chmod(target, 0o755)
        except Exception as exc:
            return VerificationCheck(
                "claude_cli_smoke",
                False,
                redact(f"下载或校验 Claude 二进制失败：{exc}"),
                int((time.monotonic() - start) * 1000),
            )
        return verify_claude_cli_binary(
            target,
            candidate.version,
            expected_sha256=asset.sha256,
            expected_size=asset.size,
        )

    def verify(self, candidate: ComponentCandidate) -> VerificationReport:
        with tempfile.TemporaryDirectory(prefix="codex-component-sandbox-") as tmp_str:
            sandbox_dir = Path(tmp_str)
            env = _isolated_subprocess_env(sandbox_dir)
            checks: list[VerificationCheck] = []

            codex_manifest_check = self._check_codex_manifest(candidate.codex)
            checks.append(codex_manifest_check)
            if codex_manifest_check.passed:
                checks.extend(self._run_codex_sandbox_checks(candidate.codex, sandbox_dir, env))
            else:
                checks.append(VerificationCheck("codex_sdk_protocol_symbols", False, "跳过：Codex 清单校验未通过"))
                checks.append(VerificationCheck("codex_cli_and_config_smoke", False, "跳过：Codex 清单校验未通过"))

            claude_manifest_check = self._check_claude_manifest(candidate.claude)
            checks.append(claude_manifest_check)
            if claude_manifest_check.passed:
                checks.append(self._run_claude_cli_smoke(candidate.claude, sandbox_dir))
            else:
                checks.append(VerificationCheck("claude_cli_smoke", False, "跳过：Claude 清单校验未通过"))

            checks.append(self._check_claude_v3_settings())

        passed = all(c.passed for c in checks)
        if passed:
            summary = (
                f"全部 {len(checks)} 项沙箱自检通过"
                f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
            )
        else:
            failed = [f"{c.name}: {c.detail}" for c in checks if not c.passed]
            summary = redact("沙箱自检未通过：" + "；".join(failed))[:900]
        return VerificationReport(passed=passed, checks=tuple(checks), summary=summary)


def _read_and_verify_manifest(release_dir: Path, public_key_path: Path) -> dict[str, Any]:
    manifest_path = release_dir / "components.json"
    sig_path = release_dir / "components.json.sig"
    if not manifest_path.is_file():
        return {"present": False, "signature_valid": False, "manifest": None, "sha256": None}

    raw_bytes = manifest_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    sig_valid = False
    if sig_path.is_file() and public_key_path.is_file():
        sig_valid = verify_ed25519_signature(public_key_path, raw_bytes, sig_path.read_bytes())

    manifest: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(parsed, dict):
            manifest = parsed
    except (UnicodeDecodeError, ValueError):
        manifest = None
        sig_valid = False

    return {
        "present": True,
        "signature_valid": sig_valid,
        "manifest": manifest,
        "sha256": sha256,
    }


class ComponentSyncFacade:
    """Unprivileged web-side facade for component status, check enqueue, and rollback enqueue.

    Strictly isolated from ``release-private.pem`` and never writes into ``releases/``.
    """

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def verify_live_components_manifest(self) -> dict[str, Any]:
        return _read_and_verify_manifest(self.settings.release_dir, self.settings.signing_public_key_path)

    def _touch_trigger(self, job_id: str, action: str) -> None:
        payload = json.dumps(
            {"job_id": job_id, "action": action, "at": int(time.time())},
            separators=(",", ":"),
        ).encode("utf-8")
        atomic_write_bytes(self.settings.trigger_path, payload, mode=0o660)

    def list_history(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.db.list_component_releases(limit=limit)
        return [
            {
                "id": str(item["id"]),
                "codex_version": str(item["codex_version"]),
                "codex_cli_version": str(item["codex_cli_version"]),
                "claude_version": str(item["claude_version"]),
                "manifest_sha256": str(item["manifest_sha256"]),
                "status": str(item["status"]),
                "source": str(item["source"]),
                "verification_summary": str(item.get("verification_summary") or ""),
                "created_at": int(item["created_at"]),
                "activated_at": int(item["activated_at"]) if item["activated_at"] is not None else None,
                "is_active": str(item["status"]) == "ACTIVE",
            }
            for item in rows
        ]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.db.get_component_sync_job(job_id)

    def get_status(self) -> dict[str, Any]:
        live = self.verify_live_components_manifest()
        active = self.db.active_component_release()
        history = self.list_history(limit=20)
        jobs = self.db.list_component_sync_jobs(limit=15)
        latest_job = jobs[0] if jobs else None

        manifest = live["manifest"]
        codex_node = manifest.get("codex") if isinstance(manifest, dict) else None
        claude_node = manifest.get("claude") if isinstance(manifest, dict) else None

        current_release_id = (
            str(manifest.get("release_id"))
            if isinstance(manifest, dict) and manifest.get("release_id")
            else (str(active["id"]) if active else None)
        )
        current_codex = (
            str(codex_node.get("version"))
            if isinstance(codex_node, dict) and codex_node.get("version")
            else (str(active["codex_version"]) if active else None)
        )
        current_codex_cli = (
            str(codex_node.get("cli_version"))
            if isinstance(codex_node, dict) and codex_node.get("cli_version")
            else (str(active["codex_cli_version"]) if active else current_codex)
        )
        current_claude = (
            str(claude_node.get("version"))
            if isinstance(claude_node, dict) and claude_node.get("version")
            else (str(active["claude_version"]) if active else None)
        )
        published_at = (
            str(manifest.get("published_at"))
            if isinstance(manifest, dict) and manifest.get("published_at")
            else None
        )

        alert: dict[str, Any] | None = None
        if live["present"] and not live["signature_valid"]:
            alert = {
                "level": "error",
                "status": "SIGNATURE_INVALID",
                "job_id": None,
                "action": "verify",
                "summary": "线上 releases/components.json Ed25519 签名校验失败，请检查文件完整性或回退至历史稳定快照。",
                "candidate_codex_version": None,
                "candidate_claude_version": None,
                "checks": [],
                "created_at": int(time.time()),
                "completed_at": None,
            }
        elif latest_job is not None and str(latest_job.get("status")) in {"BLOCKED", "FAILED"}:
            status_val = str(latest_job["status"])
            alert = {
                "level": "warning" if status_val == "BLOCKED" else "error",
                "status": status_val,
                "job_id": str(latest_job["id"]),
                "action": str(latest_job["action"]),
                "summary": redact(
                    str(latest_job.get("error_summary") or "组件更新检查未通过，线上稳定基线保持不变")
                ),
                "candidate_codex_version": latest_job.get("candidate_codex_version"),
                "candidate_claude_version": latest_job.get("candidate_claude_version"),
                "checks": latest_job.get("checks", []),
                "created_at": int(latest_job["created_at"]),
                "completed_at": (
                    int(latest_job["completed_at"]) if latest_job.get("completed_at") is not None else None
                ),
            }

        return {
            "current": {
                "release_id": current_release_id,
                "codex_version": current_codex,
                "codex_cli_version": current_codex_cli,
                "claude_version": current_claude,
                "published_at": published_at,
                "manifest_sha256": live["sha256"] or (str(active["manifest_sha256"]) if active else None),
                "manifest_present": bool(live["present"]),
                "signature_valid": bool(live["signature_valid"]),
                "source": str(active["source"]) if active else None,
                "activated_at": int(active["activated_at"]) if active and active["activated_at"] is not None else None,
            },
            "baseline": {
                "codex_version": CODEX_BASELINE_VERSION,
                "claude_version": CLAUDE_BASELINE_VERSION,
            },
            "latest_job": latest_job,
            "alert": alert,
            "history": history,
            "recent_jobs": jobs,
            "pending_jobs": sum(1 for item in jobs if str(item.get("status")) in {"PENDING", "RUNNING"}),
        }

    def request_check(self, requested_by: str = "web") -> dict[str, Any]:
        job = self.db.create_component_sync_job("check", requested_by=requested_by, status="PENDING")
        self._touch_trigger(str(job["id"]), "check")
        return job

    def request_rollback(self, release_id: str, requested_by: str = "web") -> dict[str, Any]:
        target_id = release_id.strip()
        if not target_id:
            raise ValueError("release_id 不能为空")
        record = self.db.get_component_release(target_id)
        if record is None:
            raise KeyError("目标组件版本不存在")
        if not str(record.get("archive_path") or "").strip():
            raise ValueError("目标组件版本缺少可回退的归档快照")
        job = self.db.create_component_sync_job(
            "rollback",
            requested_by=requested_by,
            target_release_id=target_id,
            status="PENDING",
        )
        self._touch_trigger(str(job["id"]), "rollback")
        return job


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name != "nt":
            fcntl = importlib.import_module("fcntl")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        else:
            msvcrt = importlib.import_module("msvcrt")
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _ensure_public_dir(path: Path) -> None:
    """Create ``path`` and force 0755 on POSIX so Nginx can serve static files under UMask=0007."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path, 0o755)


class ComponentSyncEngine:
    """Privileged component sync engine holding ``release-private.pem`` for signing."""

    def __init__(
        self,
        db: Database,
        release_dir: Path,
        private_key_path: Path,
        public_key_path: Path,
        *,
        upstream_fetcher: UpstreamFetcher | None = None,
        sandbox_verifier: SandboxVerifier | None = None,
        lock_path: Path | None = None,
    ) -> None:
        self.db = db
        self.release_dir = release_dir
        self.private_key_path = private_key_path
        self.public_key_path = public_key_path
        self.upstream_fetcher: UpstreamFetcher = upstream_fetcher or HttpUpstreamFetcher()
        self.sandbox_verifier: SandboxVerifier = sandbox_verifier or IsolatedSandboxVerifier()
        self.lock_path = lock_path or (self.db.path.parent / "component-sync.lock")

    @property
    def history_dir(self) -> Path:
        return self.release_dir / "history"

    def verify_release_files(self) -> dict[str, Any]:
        return _read_and_verify_manifest(self.release_dir, self.public_key_path)

    def _build_release_id(self, candidate: ComponentCandidate) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base_id = f"{stamp}-codex-{candidate.codex.version}-claude-{candidate.claude.version}"
        if (
            self.db.get_component_release(base_id) is None
            and not (self.history_dir / f"components-{base_id}.json").exists()
        ):
            return base_id
        return f"{base_id}-{uuid.uuid4().hex[:6]}"

    def _is_already_live(self, candidate: ComponentCandidate) -> str | None:
        live = _read_and_verify_manifest(self.release_dir, self.public_key_path)
        if not live["present"] or not live["signature_valid"]:
            return None
        manifest = live["manifest"]
        if not isinstance(manifest, dict):
            return None
        codex_node = manifest.get("codex")
        claude_node = manifest.get("claude")
        if not isinstance(codex_node, dict) or not isinstance(claude_node, dict):
            return None
        if (
            str(codex_node.get("version")) != candidate.codex.version
            or str(codex_node.get("cli_version")) != candidate.codex.cli_version
            or str(claude_node.get("version")) != candidate.claude.version
        ):
            return None

        sdk_node = codex_node.get("sdk")
        if not isinstance(sdk_node, dict) or str(sdk_node.get("sha256", "")).lower() != candidate.codex.sdk_wheel.sha256:
            return None

        cli_bin_node = codex_node.get("cli_bin")
        cli_wheels_node = cli_bin_node.get("wheels") if isinstance(cli_bin_node, dict) else None
        if not isinstance(cli_wheels_node, dict):
            return None
        for arch, wheel in candidate.codex.cli_wheels.items():
            live_wheel = cli_wheels_node.get(arch)
            if not isinstance(live_wheel, dict) or str(live_wheel.get("sha256", "")).lower() != wheel.sha256:
                return None

        claude_platforms_node = claude_node.get("platforms")
        if not isinstance(claude_platforms_node, dict):
            return None
        for plat, asset in candidate.claude.assets.items():
            live_asset = claude_platforms_node.get(plat)
            if not isinstance(live_asset, dict) or str(live_asset.get("sha256", "")).lower() != asset.sha256:
                return None

        active = self.db.active_component_release()
        manifest_rid = str(manifest.get("release_id") or "")
        if active is not None and str(active["id"]) == manifest_rid:
            return manifest_rid
        return None

    def run_check_job(
        self,
        job_id: str | None = None,
        *,
        requested_by: str = "cli",
        force: bool = False,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> SyncOutcome:
        if job_id is None:
            created = self.db.create_component_sync_job("check", requested_by=requested_by, status="RUNNING")
            jid = str(created["id"])
        else:
            jid = job_id
            self.db.mark_component_sync_job_running(jid)

        try:
            candidate = self.upstream_fetcher.fetch_latest(
                codex_version=codex_version,
                claude_version=claude_version,
            )
        except Exception as exc:
            safe_err = redact(f"上游组件巡检失败：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[],
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="FAILED",
                release_id=None,
                codex_version=codex_version,
                claude_version=claude_version,
                summary=safe_err,
                error=safe_err,
            )

        if not force:
            existing_id = self._is_already_live(candidate)
            if existing_id is not None:
                summary = (
                    f"已是最新稳定组件版本且全平台 SHA-256 与签名一致，跳过重复沙箱构建"
                    f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
                )
                short_check = VerificationCheck(
                    name="live_manifest_up_to_date",
                    passed=True,
                    detail=summary,
                )
                self.db.finish_component_sync_job(
                    jid,
                    "NO_UPDATE",
                    candidate_codex_version=candidate.codex.version,
                    candidate_claude_version=candidate.claude.version,
                    published_release_id=existing_id,
                    log_summary=summary,
                    checks=[short_check.to_dict()],
                )
                return SyncOutcome(
                    job_id=jid,
                    action="check",
                    status="NO_UPDATE",
                    release_id=existing_id,
                    codex_version=candidate.codex.version,
                    claude_version=candidate.claude.version,
                    summary=summary,
                    checks=(short_check,),
                )

        try:
            report = self.sandbox_verifier.verify(candidate)
        except Exception as exc:
            safe_err = redact(f"沙箱自检执行异常：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "BLOCKED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[],
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="BLOCKED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_err,
                error=safe_err,
            )

        check_dicts = report.to_check_dicts()
        if not report.passed:
            safe_summary = redact(report.summary)
            self.db.finish_component_sync_job(
                jid,
                "BLOCKED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_summary,
                log_summary=safe_summary,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="BLOCKED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_summary,
                checks=report.checks,
                error=safe_summary,
            )

        try:
            release_id = self._build_release_id(candidate)
            published_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            manifest_obj: dict[str, Any] = {
                "format": 1,
                "release_id": release_id,
                "published_at": published_at,
                "codex": candidate.codex.to_manifest_dict(),
                "claude": candidate.claude.to_manifest_dict(),
            }
            manifest_bytes = (
                json.dumps(manifest_obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            ).encode("utf-8")
            manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

            private_key = load_ed25519_private_key(self.private_key_path)
            signature = private_key.sign(manifest_bytes)
            if not verify_ed25519_signature(self.public_key_path, manifest_bytes, signature):
                raise RuntimeError("Ed25519 self-verification failed: release private/public key mismatch")

            _ensure_public_dir(self.release_dir)
            _ensure_public_dir(self.history_dir)

            archive_rel = f"history/components-{release_id}.json"
            archive_json = self.release_dir / archive_rel
            archive_sig = archive_json.with_name(archive_json.name + ".sig")
            atomic_write_bytes(archive_json, manifest_bytes, mode=0o644)
            atomic_write_bytes(archive_sig, signature, mode=0o644)

            atomic_write_bytes(self.release_dir / "components.json", manifest_bytes, mode=0o644)
            atomic_write_bytes(self.release_dir / "components.json.sig", signature, mode=0o644)

            now = int(time.time())
            self.db.upsert_component_release(
                release_id=release_id,
                codex_version=candidate.codex.version,
                codex_cli_version=candidate.codex.cli_version,
                claude_version=candidate.claude.version,
                manifest_json=manifest_bytes.decode("utf-8"),
                manifest_sha256=manifest_sha256,
                signature_b64=base64.b64encode(signature).decode("ascii"),
                archive_path=archive_rel,
                status="ACTIVE",
                source=candidate.source,
                verification_summary=report.summary,
                created_at=now,
                activated_at=now,
            )
            summary = (
                f"已自动签名发布组件快照 {release_id}"
                f"（Codex {candidate.codex.version} / Claude {candidate.claude.version}）"
            )
            self.db.finish_component_sync_job(
                jid,
                "SUCCEEDED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                published_release_id=release_id,
                log_summary=summary,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="SUCCEEDED",
                release_id=release_id,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=summary,
                checks=report.checks,
            )
        except Exception as exc:
            safe_err = redact(f"签名发布组件清单失败：{exc}")
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                candidate_codex_version=candidate.codex.version,
                candidate_claude_version=candidate.claude.version,
                error_summary=safe_err,
                log_summary=safe_err,
                checks=check_dicts,
            )
            return SyncOutcome(
                job_id=jid,
                action="check",
                status="FAILED",
                release_id=None,
                codex_version=candidate.codex.version,
                claude_version=candidate.claude.version,
                summary=safe_err,
                checks=report.checks,
                error=safe_err,
            )

    def run_rollback_job(
        self,
        release_id: str,
        *,
        job_id: str | None = None,
        requested_by: str = "cli",
    ) -> SyncOutcome:
        if job_id is None:
            created = self.db.create_component_sync_job(
                "rollback",
                requested_by=requested_by,
                target_release_id=release_id,
                status="RUNNING",
            )
            jid = str(created["id"])
        else:
            jid = job_id
            self.db.mark_component_sync_job_running(jid)

        record = self.db.get_component_release(release_id)
        if record is None:
            err = f"回退失败：未找到组件快照 {release_id}"
            self.db.finish_component_sync_job(jid, "FAILED", error_summary=err, log_summary=err)
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="FAILED",
                release_id=None,
                codex_version=None,
                claude_version=None,
                summary=err,
                error=err,
            )

        try:
            rel_root = self.release_dir.resolve()
            archive_json = (self.release_dir / str(record["archive_path"])).resolve()
            if rel_root not in archive_json.parents:
                raise RuntimeError("归档快照路径越界，已拒绝回退")
            archive_sig = archive_json.with_name(archive_json.name + ".sig")
            if not archive_json.is_file() or not archive_sig.is_file():
                raise RuntimeError(f"历史归档快照文件缺失：{record['archive_path']}")

            manifest_bytes = archive_json.read_bytes()
            sig_bytes = archive_sig.read_bytes()
            actual_sha = hashlib.sha256(manifest_bytes).hexdigest()
            if actual_sha != str(record["manifest_sha256"]):
                raise RuntimeError("历史归档快照 SHA-256 与数据库记录不匹配，已中止回退")
            if not verify_ed25519_signature(self.public_key_path, manifest_bytes, sig_bytes):
                raise RuntimeError("历史归档快照 Ed25519 签名校验失败，已中止回退")

            parsed = json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(parsed, dict) or str(parsed.get("release_id")) != release_id:
                raise RuntimeError("历史归档快照内容与目标 release_id 不一致")

            _ensure_public_dir(self.release_dir)
            atomic_write_bytes(self.release_dir / "components.json", manifest_bytes, mode=0o644)
            atomic_write_bytes(self.release_dir / "components.json.sig", sig_bytes, mode=0o644)
            self.db.activate_component_release(release_id)

            checks = [
                VerificationCheck(
                    name="rollback_signature_and_hash",
                    passed=True,
                    detail=f"归档快照 {release_id} Ed25519 验签与 SHA-256 校验通过并已原子切换",
                )
            ]
            summary = (
                f"已回退至组件快照 {release_id}"
                f"（Codex {record['codex_version']} / Claude {record['claude_version']}）"
            )
            self.db.finish_component_sync_job(
                jid,
                "SUCCEEDED",
                candidate_codex_version=str(record["codex_version"]),
                candidate_claude_version=str(record["claude_version"]),
                published_release_id=release_id,
                log_summary=summary,
                checks=[c.to_dict() for c in checks],
            )
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="SUCCEEDED",
                release_id=release_id,
                codex_version=str(record["codex_version"]),
                claude_version=str(record["claude_version"]),
                summary=summary,
                checks=tuple(checks),
            )
        except Exception as exc:
            safe_err = redact(f"回退组件快照失败：{exc}")
            checks = [VerificationCheck(name="rollback_signature_and_hash", passed=False, detail=safe_err)]
            self.db.finish_component_sync_job(
                jid,
                "FAILED",
                candidate_codex_version=str(record["codex_version"]),
                candidate_claude_version=str(record["claude_version"]),
                error_summary=safe_err,
                log_summary=safe_err,
                checks=[c.to_dict() for c in checks],
            )
            return SyncOutcome(
                job_id=jid,
                action="rollback",
                status="FAILED",
                release_id=None,
                codex_version=str(record["codex_version"]),
                claude_version=str(record["claude_version"]),
                summary=safe_err,
                checks=tuple(checks),
                error=safe_err,
            )

    def process_pending_jobs(
        self,
        *,
        check_if_empty: bool = False,
        requested_by: str = "timer",
    ) -> list[SyncOutcome]:
        outcomes: list[SyncOutcome] = []
        with _exclusive_file_lock(self.lock_path):
            while True:
                job = self.db.claim_next_pending_sync_job()
                if job is None:
                    break
                action = str(job["action"])
                jid = str(job["id"])
                req_by = str(job["requested_by"])
                if action == "rollback":
                    target_id = str(job.get("target_release_id") or "")
                    outcomes.append(self.run_rollback_job(target_id, job_id=jid, requested_by=req_by))
                else:
                    outcomes.append(self.run_check_job(job_id=jid, requested_by=req_by))

            if not outcomes and check_if_empty:
                outcomes.append(self.run_check_job(requested_by=requested_by))
        return outcomes
