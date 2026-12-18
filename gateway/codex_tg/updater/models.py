"""Data models, injectable filesystem paths, and manifest schemas for the updater."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

SUPPORTED_UPDATE_MODES: Final[frozenset[str]] = frozenset(
    {"normal", "gateway", "force", "codex", "claude", "all"}
)
SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

CLAUDE_REQUIRED_HELP_FLAGS: Final[tuple[str, ...]] = (
    "--autocompact",
    "--forward-subagent-text",
    "--effort",
    "--output-format",
    "stream-json",
    "--permission-mode",
    "--permission-prompts",
    "--strict-mcp-config",
    "--restricted",
    "--tools",
    "dontAsk",
)

ARCH_TO_CLAUDE_PLATFORM: Final[dict[str, str]] = {
    "x86_64": "linux-x64",
    "aarch64": "linux-arm64",
}
CLAUDE_PLATFORM_TO_ARCH: Final[dict[str, str]] = {
    "linux-x64": "x86_64",
    "linux-arm64": "aarch64",
}


def parse_semver(version: str) -> tuple[int, int, int] | None:
    """Parse strict ``X.Y.Z`` semantic version into a comparable integer tuple."""
    match = SEMVER_RE.fullmatch(version.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _default_codex_home(env: Mapping[str, str] | None = None) -> Path:
    source = env if env is not None else os.environ
    raw = source.get("CODEX_HOME", "").strip()
    if raw:
        return Path(raw)
    return Path("/var/lib/codex-tg/.codex")


@dataclass(frozen=True, slots=True)
class UpdaterPaths:
    """Injectable filesystem layout defaulting to standard production paths."""

    root: Path = Path("/opt/codex-tg")
    release_public_key: Path = Path("/etc/codex-tg-release.pub")
    config_public_key: Path = Path("/etc/codex-tg-config.pub")
    service_unit: Path = Path("/etc/systemd/system/codex-tg.service")
    update_unit: Path = Path("/etc/systemd/system/codex-tg-update@.service")
    updater_bin: Path = Path("/usr/local/bin/codex-tg-updater")
    cli_wrapper: Path = Path("/usr/local/bin/codex-tg-codex")
    env_file: Path = Path("/etc/codex-tg.env")
    codex_home: Path = field(default_factory=_default_codex_home)
    claude_root: Path | None = None
    update_status: Path | None = None
    updater_lock: Path | None = None

    @property
    def request_socket_unit(self) -> Path:
        return self.service_unit.with_name("codex-tg-update-request.socket")

    @property
    def request_handler_unit(self) -> Path:
        return self.service_unit.with_name("codex-tg-update-request@.service")

    @property
    def request_helper(self) -> Path:
        return self.updater_bin.with_name("codex-tg-update-request")

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def claude_dir(self) -> Path:
        return self.claude_root if self.claude_root is not None else (self.root / "claude")

    @property
    def update_status_path(self) -> Path:
        return self.update_status if self.update_status is not None else (self.data_dir / "update-status.json")

    @property
    def updater_lock_path(self) -> Path:
        return self.updater_lock if self.updater_lock is not None else (self.data_dir / "updater.lock")

    @property
    def credentials_path(self) -> Path:
        return self.data_dir / "credentials.json"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "gateway.db"

    @property
    def claude_settings_path(self) -> Path:
        return self.data_dir / "claude" / "settings.json"

    @property
    def config_state_dir(self) -> Path:
        return self.data_dir / "config-template-state"

    @property
    def pre_instructions_path(self) -> Path:
        return self.data_dir / "codex-pre-instructions.txt"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> UpdaterPaths:
        """Build paths from standard environment overrides with production defaults."""
        source = env if env is not None else os.environ
        root = Path(source.get("CODEX_TG_ROOT", "/opt/codex-tg") or "/opt/codex-tg")
        release_pub = Path(
            source.get("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip()
            or "/etc/codex-tg-release.pub"
        )
        config_pub = Path(
            source.get("CODEX_TG_CONFIG_PUBLIC_KEY", "").strip()
            or str(release_pub.parent / "codex-tg-config.pub")
        )
        service_unit = Path(
            source.get("CODEX_TG_SERVICE_UNIT", "/etc/systemd/system/codex-tg.service")
            or "/etc/systemd/system/codex-tg.service"
        )
        update_unit = Path(
            source.get("CODEX_TG_UPDATE_UNIT", "/etc/systemd/system/codex-tg-update@.service")
            or "/etc/systemd/system/codex-tg-update@.service"
        )
        updater_bin = Path(
            source.get("CODEX_TG_UPDATER_BIN", "/usr/local/bin/codex-tg-updater")
            or "/usr/local/bin/codex-tg-updater"
        )
        cli_wrapper = Path(
            source.get("CODEX_TG_CLI_WRAPPER", "/usr/local/bin/codex-tg-codex")
            or "/usr/local/bin/codex-tg-codex"
        )
        env_file = Path(source.get("CODEX_TG_ENV_FILE", "/etc/codex-tg.env") or "/etc/codex-tg.env")
        claude_root_raw = source.get("CODEX_TG_CLAUDE_ROOT", "").strip()
        update_status_raw = source.get("CODEX_TG_UPDATE_STATUS", "").strip()
        updater_lock_raw = source.get("CODEX_TG_UPDATER_LOCK", "").strip()
        return cls(
            root=root,
            release_public_key=release_pub,
            config_public_key=config_pub,
            service_unit=service_unit,
            update_unit=update_unit,
            updater_bin=updater_bin,
            cli_wrapper=cli_wrapper,
            env_file=env_file,
            codex_home=_default_codex_home(source),
            claude_root=Path(claude_root_raw) if claude_root_raw else None,
            update_status=Path(update_status_raw) if update_status_raw else None,
            updater_lock=Path(updater_lock_raw) if updater_lock_raw else None,
        )


@dataclass(frozen=True, slots=True)
class GatewayManifest:
    """Signed ``latest.json`` / ``codex-tg-<version>.json`` release manifest."""

    version: str
    archive: str
    sha256: str
    size: int | None = None
    sdk: str | None = None
    published_at: str | None = None
    notes: str = ""


@dataclass(frozen=True, slots=True)
class WheelSpec:
    """Verified Python wheel specification from signed ``components.json``."""

    filename: str
    url: str
    sha256: str
    size: int
    arch: str = "any"


@dataclass(frozen=True, slots=True)
class CodexComponentManifest:
    """Paired ``openai-codex`` SDK and ``openai-codex-cli-bin`` wheel manifest."""

    version: str
    cli_version: str
    sdk: WheelSpec
    cli_wheels: dict[str, WheelSpec]

    def wheel_for_arch(self, arch: str) -> WheelSpec:
        wheel = self.cli_wheels.get(arch)
        if wheel is None:
            raise RuntimeError(f"components manifest missing Codex CLI wheel for architecture {arch}")
        return wheel


@dataclass(frozen=True, slots=True)
class ClaudeAssetSpec:
    """Verified official Claude Code binary asset specification."""

    platform: str
    arch: str
    file: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class ClaudeComponentManifest:
    """Official Claude Code component specification from signed ``components.json``."""

    version: str
    base_url: str
    platforms: dict[str, ClaudeAssetSpec]
    assets: dict[str, ClaudeAssetSpec]

    def asset_for_arch(self, arch: str) -> ClaudeAssetSpec:
        asset = self.assets.get(arch)
        if asset is not None:
            return asset
        platform_name = ARCH_TO_CLAUDE_PLATFORM.get(arch)
        if platform_name and platform_name in self.platforms:
            return self.platforms[platform_name]
        raise RuntimeError(f"components manifest missing Claude asset for architecture {arch}")

    def asset_for_platform(self, platform_name: str) -> ClaudeAssetSpec:
        asset = self.platforms.get(platform_name)
        if asset is not None:
            return asset
        arch = CLAUDE_PLATFORM_TO_ARCH.get(platform_name)
        if arch and arch in self.assets:
            return self.assets[arch]
        raise RuntimeError(f"components manifest missing Claude asset for platform {platform_name}")


@dataclass(frozen=True, slots=True)
class ComponentsManifest:
    """Signed ``components.json`` (format 1) manifest pinning Codex + Claude artifacts."""

    format_version: int
    release_id: str
    published_at: str
    codex: CodexComponentManifest
    claude: ClaudeComponentManifest


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    """Structured result returned by :class:`UpdaterService` workflows."""

    mode: str
    state: str
    detail: str
    notified: bool = False
    version: str | None = None
