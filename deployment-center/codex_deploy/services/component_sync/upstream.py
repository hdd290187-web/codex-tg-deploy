"""Upstream metadata fetchers for PyPI Codex wheels and Anthropic GCS Claude releases."""
from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from typing import Any

import httpx

from .models import (
    DEFAULT_CLAUDE_RELEASES_URL,
    DEFAULT_PYPI_BASE,
    SHA256_RE,
    ClaudeBinaryAsset,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    WheelAsset,
    _is_valid_https_url,
    _parse_semver,
)


def _extract_wheel_asset(item: dict[str, Any], arch: str) -> WheelAsset | None:
    if item.get("packagetype") != "bdist_wheel" or bool(item.get("yanked", False)):
        return None
    filename = str(item.get("filename", ""))
    url = str(item.get("url", ""))
    digests = item.get("digests")
    sha256 = str(digests.get("sha256", "")).lower() if isinstance(digests, dict) else ""
    raw_size = item.get("size", 0)
    size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]*\.whl", filename)
            or not url.startswith("https://files.pythonhosted.org/packages/") or not _is_valid_https_url(url)
            or not url.endswith("/" + filename) or not SHA256_RE.fullmatch(sha256)):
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
        if not _is_valid_https_url(self.pypi_base) or not _is_valid_https_url(self.claude_base):
            raise RuntimeError("Component origin is not HTTPS or is a local address")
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
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": "codex-tg-deploy/3.0"},
        ) as client:
            yield client

    def _fetch_json(self, client: httpx.Client, url: str) -> dict[str, Any]:
        resp = client.get(url, follow_redirects=False)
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
        cli_resp = client.get(cli_url, follow_redirects=False)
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
            stable_resp = client.get(f"{self.claude_base}/stable", follow_redirects=False)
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
