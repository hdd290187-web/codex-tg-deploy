"""Shared constants, data models, protocols, and environment helpers for component sync."""
from __future__ import annotations

import logging
import os
import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar, cast
from urllib.parse import urlsplit

from ...config import validated_base_url

LOG = logging.getLogger("codex_deploy.component_sync")


def _import_gateway_config_modules() -> tuple[Any, Any]:
    try:
        from codex_tg import config_audit, config_defaults
    except ModuleNotFoundError:  # pragma: no cover - fallback when PYTHONPATH omits gateway/
        for parent in Path(__file__).resolve().parents:
            candidate = parent / "gateway"
            if (candidate / "codex_tg" / "config_defaults.py").is_file():
                gateway_dir = str(candidate)
                if gateway_dir not in sys.path:
                    sys.path.insert(0, gateway_dir)
                break
        from codex_tg import config_audit, config_defaults
    return config_defaults, config_audit


_CONFIG_DEFAULTS, _ = _import_gateway_config_modules()
CODEX_BASELINE_VERSION: Final[str] = str(_CONFIG_DEFAULTS.CODEX_BASELINE_VERSION)
CLAUDE_BASELINE_VERSION: Final[str] = str(_CONFIG_DEFAULTS.CLAUDE_BASELINE_VERSION)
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
)
_WINDOWS_ENV_ALLOWLIST: Final[tuple[str, ...]] = (
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
)

_T = TypeVar("_T")


def resolve_package_attr(name: str, fallback: _T) -> _T:
    """Resolve an attribute on the parent package so monkeypatching package symbols works."""
    pkg = sys.modules.get(__package__ or "")
    if pkg is None:
        return fallback
    return cast(_T, getattr(pkg, name, fallback))


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    match = SEMVER_RE.fullmatch(version.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _is_valid_https_url(url: str) -> bool:
    try:
        parsed = urlsplit(validated_base_url(url))
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (parsed.scheme == "https" and "." in host and not host.startswith("127.")
            and not host.endswith((".local", ".localhost", ".internal")))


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
