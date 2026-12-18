"""On-demand update preview using the same signed manifests as the installer."""
from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path

import httpx

from ..config import Config
from ..i18n import current_locale, t
from ..updater._workflow_helpers import fetch_signed_components_manifest, fetch_signed_gateway_manifest
from ..updater.io_ops import download_file
from ..updater.models import parse_semver
from .context import RouterContext


def manual_update_text(cfg: Config) -> str:
    """The standalone installer only accepts a locally verified signed release."""
    return t("update.manual", version=cfg.version)


def _read_release(cfg: Config) -> tuple[dict[str, str], str]:
    versions: dict[str, str] = {}
    notes = ""
    base = cfg.release_base_url.strip().rstrip("/")
    key = cfg.release_public_key_path
    if not base or not key.is_file():
        return versions, notes
    with tempfile.TemporaryDirectory() as temp, httpx.Client(timeout=4, trust_env=False, follow_redirects=True) as client:
        def download(url: str, path: Path, limit: int) -> int:
            return download_file(url, path, max_bytes=limit, client=client)

        try:
            release = fetch_signed_gateway_manifest(base, key, Path(temp), download)
            versions["gateway"] = release.version
            notes = release.notes
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            pass
        try:
            components = fetch_signed_components_manifest(
                f"{base}/components.json", key, Path(temp), download, allow_insecure=False,
            )
            if components:
                versions.update(codex=components.codex.version, claude=components.claude.version)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            pass
    return versions, notes


async def update_preview(ctx: RouterContext) -> str:
    if not ctx.config.release_base_url.strip().rstrip("/"):
        return manual_update_text(ctx.config)

    async def local_versions() -> dict[str, str]:
        installed = {"gateway": ctx.config.version}
        try:
            checks = await asyncio.wait_for(ctx.registry.health_check_all(), timeout=5)
            for key, health in checks.items():
                if health.healthy and health.version:
                    version = health.version.strip()
                    if key == "claude":
                        version = version.removesuffix(" (Claude Code)")
                    installed[key] = version
        except Exception:
            pass
        return installed

    async def remote_versions() -> tuple[dict[str, str], str]:
        try:
            return await asyncio.wait_for(asyncio.to_thread(_read_release, ctx.config), timeout=10)
        except Exception:
            return {}, ""

    local, (available, notes) = await asyncio.gather(local_versions(), remote_versions())
    lines = [t("update.title"), t("update.columns")]
    for key, label in (("gateway", "Gateway"), ("codex", "Codex"), ("claude", "Claude")):
        current = local.get(key, t("common.unknown"))
        latest = available.get(key, t("common.unverified"))
        old, new = parse_semver(current), parse_semver(latest)
        suffix = ""
        if old and new:
            suffix = t("update.available") if new > old else (t("update.current") if new == old else t("update.ahead"))
        lines.append(f"{label} · {current} → {latest}{suffix}")
    if len(available) < 3:
        lines.append(t("update.unavailable"))
    if notes:
        # Only split the exact bilingual format. Earlier signed releases used free text.
        pair = re.fullmatch(r"\[en\] (\S[^\r\n]*)\n\[zh-CN\] (\S[^\r\n]*)", notes)
        if pair:
            notes = pair[2] if current_locale() == "zh-CN" else pair[1]
        lines.extend(["", t("update.notes"), notes])
    lines.extend(["", t("update.help")])
    return ctx.sanitizer.sanitize("\n".join(lines))
