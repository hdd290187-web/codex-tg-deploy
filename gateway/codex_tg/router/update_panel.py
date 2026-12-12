"""On-demand update preview using the same signed manifests as the installer."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import httpx

from ..config import Config
from ..updater._workflow_helpers import fetch_signed_components_manifest, fetch_signed_gateway_manifest
from ..updater.io_ops import download_file
from ..updater.models import parse_semver
from .context import RouterContext


def _read_release(cfg: Config) -> tuple[dict[str, str], str]:
    versions: dict[str, str] = {}
    notes = ""
    base = cfg.release_base_url.rstrip("/")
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
    lines = ["组件升级中心", "组件 · 当前版本 → 已验签版本"]
    for key, label in (("gateway", "Gateway"), ("codex", "Codex"), ("claude", "Claude")):
        current = local.get(key, "未知")
        latest = available.get(key, "未验证")
        old, new = parse_semver(current), parse_semver(latest)
        suffix = ""
        if old and new:
            suffix = " · 可更新" if new > old else (" · 已是最新" if new == old else " · 本机较新")
        lines.append(f"{label} · {current} → {latest}{suffix}")
    if len(available) < 3:
        lines.append("部分清单不可用，请检查网络与发布公钥，或运行 /diagnose。")
    if notes:
        lines.extend(["", "Gateway 更新说明", notes])
    lines.extend(["", "一键升级依次更新三个组件，各自备份和回滚。配置模板另用 /syncconfig。"])
    return ctx.sanitizer.sanitize("\n".join(lines))
