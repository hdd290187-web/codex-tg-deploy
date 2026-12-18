#!/usr/bin/env python3
"""Build signed Gateway candidate, synthetic patch and real v3.2.0 releases, upstream components.json, and claim fixtures for Docker matrix."""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPI_BASE = "https://pypi.org/pypi"
CLAUDE_RELEASES_BASE = "https://downloads.claude.ai/claude-code-releases"
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_GATEWAY_ARCHIVE_BYTES = 500 * 1024
USER_AGENT = "codex-tg-installer-matrix"
LEGACY_COMMIT = "0e8b348df6c3b473a9ebfacafff5da464fa5e906"
LEGACY_GATEWAY_TREE = "ea9ac54de00260a5d85528424f8d61fcc058aa20"


def export_legacy(repo: Path, destination: Path) -> None:
    """Require the real historical tree. Never stamp today's source with a historical tag."""
    from codex_tg.updater.crypto import safe_extract

    tree = subprocess.check_output(["git", "rev-parse", f"{LEGACY_COMMIT}:gateway"], cwd=repo, text=True).strip()
    if tree != LEGACY_GATEWAY_TREE:
        raise RuntimeError("The checkout must contain the v3.2.0 history (fetch-depth: 0)")
    archive = destination.with_suffix(".tar.gz")
    subprocess.run(["git", "archive", "--format=tar.gz", "--output", str(archive), LEGACY_COMMIT, "--",
                    "gateway", "installer/install.sh", "release-tools/release.py", "VERSION", "CHANGELOG.md"], cwd=repo, check=True)
    safe_extract(archive, destination)
    archive.unlink()
    if (destination / "VERSION").read_text("ascii").strip() != "3.2.0":
        raise RuntimeError("legacy source version mismatch")


def build_releases(repo: Path, output: Path, keys: Path, fixtures: Path) -> tuple[str, str, dict[str, Any]]:
    release = _load_release_module(repo)
    version = (repo / "VERSION").read_text("ascii").strip()
    if not SEMVER_RE.fullmatch(version) or int(version.split(".")[0]) < 4:
        raise RuntimeError("Set VERSION to the actual 4.x candidate before preparing the matrix")
    patch = release.bump(version, "patch")
    releases = {}
    for number in (version, patch):
        releases[number] = release.publish(number, project_root=repo, release_dir=output, keys_dir=keys)
    with tempfile.TemporaryDirectory(prefix="legacy-source-") as name:
        legacy = Path(name) / "legacy"
        export_legacy(repo, legacy)
        releases["3.2.0"] = _load_release_module(legacy).publish("3.2.0", project_root=legacy, release_dir=output, keys_dir=keys)
        shutil.copyfile(legacy / "installer/install.sh", fixtures / "install-3.2.0.sh")
        old_templates = subprocess.check_output([
            sys.executable, "-I", "-B", "-c",
            "import json,sys; sys.path.insert(0,sys.argv[1]); "
            "from codex_tg.config_defaults import render_codex_config,render_claude_settings; "
            "print(json.dumps([render_codex_config(),render_claude_settings()]))", str(legacy / "gateway"),
        ])
        (fixtures / "templates-3.2.0.json").write_bytes(old_templates)
    for number, manifest in releases.items():
        if int(manifest["size"]) > MAX_GATEWAY_ARCHIVE_BYTES:
            raise RuntimeError(f"Gateway release {number} exceeds 500 KiB limit")
    for suffix in (".json", ".json.sig"):
        shutil.copy2(output / f"codex-tg-{version}{suffix}", output / f"latest{suffix}")
    return version, patch, releases


def _direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_bytes(url: str, *, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with _direct_opener().open(req, timeout=timeout) as resp:
        return bytes(resp.read())


def _fetch_json(url: str, *, timeout: float = 30.0) -> dict[str, Any]:
    parsed = json.loads(_fetch_bytes(url, timeout=timeout).decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError(f"upstream response from {url} is not a JSON object")
    return parsed


def _sha256_and_size(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _download_verified(url: str, target: Path, expected_sha256: str, expected_size: int) -> None:
    expected_lower = expected_sha256.lower()
    if target.is_file():
        actual_sha, actual_size = _sha256_and_size(target)
        if actual_sha == expected_lower and (expected_size <= 0 or actual_size == expected_size):
            return

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    total = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with os.fdopen(fd, "wb") as out, _direct_opener().open(req, timeout=180.0) as resp:
            while chunk := resp.read(1024 * 1024):
                hasher.update(chunk)
                total += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if expected_size > 0 and total != expected_size:
            raise RuntimeError(f"cached asset size mismatch for {target.name}: {total} != {expected_size}")
        if hasher.hexdigest() != expected_lower:
            raise RuntimeError(f"cached asset SHA-256 mismatch for {target.name}")
        if os.name != "nt":
            tmp_path.chmod(0o644)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _is_https_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username and not parsed.password


def _host_arch() -> str:
    raw = platform.machine().lower()
    if raw in {"x86_64", "amd64"}:
        return "x86_64"
    if raw in {"aarch64", "arm64"}:
        return "aarch64"
    raise RuntimeError(f"unsupported host architecture: {raw}")


def _read_pinned_codex_version(repo_root: Path) -> str:
    req_lock = repo_root / "gateway" / "requirements.lock"
    for line in req_lock.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("openai-codex=="):
            version = stripped.split("==", 1)[1].strip()
            if SEMVER_RE.fullmatch(version):
                return version
    raise RuntimeError(f"could not determine pinned openai-codex version from {req_lock}")


def _extract_wheel(entry: dict[str, Any], arch: str) -> dict[str, Any] | None:
    if entry.get("packagetype") != "bdist_wheel" or bool(entry.get("yanked", False)):
        return None
    filename = str(entry.get("filename", ""))
    url = str(entry.get("url", ""))
    digests = entry.get("digests")
    sha256 = str(digests.get("sha256", "")).lower() if isinstance(digests, dict) else ""
    raw_size = entry.get("size", 0)
    size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
    if not filename.endswith(".whl") or not _is_https_url(url) or not SHA256_RE.fullmatch(sha256):
        return None
    return {
        "filename": filename,
        "url": url,
        "sha256": sha256,
        "size": size,
        "arch": arch,
    }


def _fetch_codex_section(version: str) -> dict[str, Any]:
    if not SEMVER_RE.fullmatch(version):
        raise RuntimeError(f"invalid codex version: {version}")
    sdk_data = _fetch_json(f"{PYPI_BASE}/openai-codex/{version}/json")
    sdk_files = sdk_data.get("urls")
    if not isinstance(sdk_files, list):
        raise RuntimeError(f"PyPI openai-codex {version} missing urls list")

    sdk_wheel: dict[str, Any] | None = None
    for item in sdk_files:
        if not isinstance(item, dict):
            continue
        candidate = _extract_wheel(item, "any")
        if candidate is None:
            continue
        if "none-any.whl" in candidate["filename"]:
            sdk_wheel = candidate
            break
        if sdk_wheel is None:
            sdk_wheel = candidate
    if sdk_wheel is None:
        raise RuntimeError(f"PyPI openai-codex {version} missing universal wheel")

    cli_data = _fetch_json(f"{PYPI_BASE}/openai-codex-cli-bin/{version}/json")
    cli_files = cli_data.get("urls")
    if not isinstance(cli_files, list):
        raise RuntimeError(f"PyPI openai-codex-cli-bin {version} missing urls list")

    cli_wheels: dict[str, dict[str, Any]] = {}
    for item in cli_files:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename", ""))
        lower = filename.lower()
        if not lower.endswith(".whl") or "manylinux" not in lower or "musllinux" in lower:
            continue
        if "x86_64" in lower and "x86_64" not in cli_wheels:
            wheel = _extract_wheel(item, "x86_64")
            if wheel is not None:
                cli_wheels["x86_64"] = wheel
        elif "aarch64" in lower and "aarch64" not in cli_wheels:
            wheel = _extract_wheel(item, "aarch64")
            if wheel is not None:
                cli_wheels["aarch64"] = wheel

    for required_arch in ("x86_64", "aarch64"):
        if required_arch not in cli_wheels:
            raise RuntimeError(f"PyPI openai-codex-cli-bin {version} missing {required_arch} manylinux wheel")

    return {
        "version": version,
        "cli_version": version,
        "sdk": {
            "package": "openai-codex",
            "version": version,
            **sdk_wheel,
        },
        "cli_bin": {
            "package": "openai-codex-cli-bin",
            "version": version,
            "wheels": {arch: cli_wheels[arch] for arch in sorted(cli_wheels)},
        },
    }


def _fetch_claude_section(pinned_version: str | None = None) -> dict[str, Any]:
    if pinned_version:
        version = pinned_version.strip()
    else:
        version = _fetch_bytes(f"{CLAUDE_RELEASES_BASE}/stable").decode("utf-8").strip()
    if not SEMVER_RE.fullmatch(version):
        raise RuntimeError(f"invalid Claude stable version: {version!r}")

    manifest = _fetch_json(f"{CLAUDE_RELEASES_BASE}/{version}/manifest.json")
    platforms_raw = manifest.get("platforms")
    if not isinstance(platforms_raw, dict):
        raise RuntimeError(f"Claude manifest {version} missing platforms object")

    platforms_map: dict[str, dict[str, Any]] = {}
    arch_assets: dict[str, dict[str, Any]] = {}
    for plat_name, arch in (("linux-arm64", "aarch64"), ("linux-x64", "x86_64")):
        info = platforms_raw.get(plat_name)
        if not isinstance(info, dict):
            raise RuntimeError(f"Claude manifest {version} missing platform {plat_name}")
        checksum = str(info.get("checksum", "")).lower()
        raw_size = info.get("size", 0)
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
        if not SHA256_RE.fullmatch(checksum) or size <= 0:
            raise RuntimeError(f"Claude manifest {version} has invalid checksum or size for {plat_name}")
        rel_file = f"{plat_name}/claude"
        asset_url = f"{CLAUDE_RELEASES_BASE}/{version}/{rel_file}"
        if not _is_https_url(asset_url):
            raise RuntimeError(f"Claude asset URL is not HTTPS: {asset_url}")
        platforms_map[plat_name] = {
            "platform": plat_name,
            "arch": arch,
            "file": rel_file,
            "url": asset_url,
            "sha256": checksum,
            "size": size,
        }
        arch_assets[arch] = {
            "file": rel_file,
            "url": asset_url,
            "sha256": checksum,
            "size": size,
        }

    return {
        "version": version,
        "base_url": f"{CLAUDE_RELEASES_BASE}/{version}",
        "platforms": platforms_map,
        "assets": arch_assets,
    }


def _load_release_module(repo_root: Path) -> Any:
    release_script = repo_root / "release-tools" / "release.py"
    spec = importlib.util.spec_from_file_location("codex_tg_release_tool", release_script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"failed to load release tool from {release_script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _generate_signing_keys(keys_dir: Path, repo_root: Path) -> tuple[Ed25519PrivateKey, Ed25519PublicKey, bytes]:
    keys_dir.mkdir(parents=True, exist_ok=True)
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_pem = public_key.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    priv_path = keys_dir / "release-private.pem"
    pub_path = keys_dir / "release-public.pem"
    priv_path.write_bytes(private_pem)
    pub_path.write_bytes(public_pem)
    if os.name != "nt":
        priv_path.chmod(0o600)
        pub_path.chmod(0o644)

    cfg_pub_pem = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    (keys_dir / "config-template-public.pem").write_bytes(cfg_pub_pem)
    return private_key, public_key, public_pem


def _write_signed_json(
    target: Path,
    payload: dict[str, Any],
    private_key: Ed25519PrivateKey,
    public_key: Ed25519PublicKey,
) -> bytes:
    raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    sig = private_key.sign(raw)
    public_key.verify(sig, raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    sig_path = target.with_name(target.name + ".sig")
    sig_path.write_bytes(sig)
    if os.name != "nt":
        target.chmod(0o644)
        sig_path.chmod(0o644)
    return raw


def _build_cached_components(
    upstream_manifest: dict[str, Any],
    cache_dir: Path,
    cache_port: int,
    arch: str,
) -> dict[str, Any]:
    cached = copy.deepcopy(upstream_manifest)
    cache_base = f"http://127.0.0.1:{cache_port}/codex-deploy/cache"

    sdk = cached["codex"]["sdk"]
    sdk_rel = f"codex/{sdk['filename']}"
    _download_verified(sdk["url"], cache_dir / sdk_rel, sdk["sha256"], int(sdk["size"]))
    sdk["url"] = f"{cache_base}/{sdk_rel}"

    cli_wheel = cached["codex"]["cli_bin"]["wheels"][arch]
    cli_rel = f"codex/{cli_wheel['filename']}"
    _download_verified(cli_wheel["url"], cache_dir / cli_rel, cli_wheel["sha256"], int(cli_wheel["size"]))
    cli_wheel["url"] = f"{cache_base}/{cli_rel}"

    claude_ver = cached["claude"]["version"]
    plat_name = "linux-x64" if arch == "x86_64" else "linux-arm64"
    plat_entry = cached["claude"]["platforms"][plat_name]
    claude_rel = f"claude/{claude_ver}/{plat_entry['file']}"
    _download_verified(
        plat_entry["url"],
        cache_dir / claude_rel,
        plat_entry["sha256"],
        int(plat_entry["size"]),
    )
    local_claude_url = f"{cache_base}/{claude_rel}"
    plat_entry["url"] = local_claude_url
    cached["claude"]["assets"][arch]["url"] = local_claude_url
    return cached


def write_claim_fixtures(fixtures_dir: Path, claim_template: dict[str, Any]) -> None:
    """Use a different token for the same synthetic Bot in the 2.4.1 overwrite case."""
    bot_id = claim_template["telegram_bot_token"].split(":", 1)[0]
    if not re.fullmatch(r"[1-9][0-9]{0,15}", bot_id):
        raise ValueError("Invalid fixture Bot ID")
    previous = (
        f'TELEGRAM_BOT_TOKEN="{bot_id}:matrix-legacy-overwrite"\n'
        f'ALLOWED_USER_ID={int(claim_template["allowed_user_id"])}\n'
        f'ALLOWED_CHAT_ID={int(claim_template["allowed_chat_id"])}\n'
    )
    (fixtures_dir / "overwrite.env").write_text(previous, encoding="ascii", newline="\n")
    claim_path = fixtures_dir / "claim-template.json"
    claim_path.write_text(json.dumps(claim_template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def prepare_matrix(
    output_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
    codex_version: str | None = None,
    claude_version: str | None = None,
    cache_assets: bool = True,
    cache_port: int = 18080,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    gateway_dir = str(repo_root / "gateway")
    if gateway_dir not in sys.path:
        sys.path.insert(0, gateway_dir)

    from codex_tg.config_defaults import (
        DEFAULT_CLAUDE_EFFORT,
        DEFAULT_CLAUDE_MODEL,
        DEFAULT_CODEX_EFFORT,
        DEFAULT_CODEX_MODEL,
        render_claude_settings,
        render_codex_config,
    )
    from codex_tg.updater.crypto import parse_components_manifest

    output_dir = output_dir.resolve()
    releases_dir = output_dir / "releases"
    fixtures_dir = output_dir / "fixtures"
    cache_dir = output_dir / "cache"

    if any(path.exists() for path in (releases_dir, output_dir / "keys", fixtures_dir)):
        raise RuntimeError("Choose a new matrix output directory")
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    releases_dir.mkdir(parents=True, exist_ok=True)

    # Never put even the temporary signing key on a VM/container mount.
    with tempfile.TemporaryDirectory(prefix="matrix-signing-") as name:
        keys_dir = Path(name)
        private_key, public_key, public_pem = _generate_signing_keys(keys_dir, repo_root)
        pub_fixture = fixtures_dir / "release-public.pem"
        pub_fixture.write_bytes(public_pem)
        cfg_pub_fixture = fixtures_dir / "config-template-public.pem"
        shutil.copy2(keys_dir / "config-template-public.pem", cfg_pub_fixture)
        if os.name != "nt":
            pub_fixture.chmod(0o644)
            cfg_pub_fixture.chmod(0o644)

        version, patch, manifests = build_releases(repo_root, releases_dir, keys_dir, fixtures_dir)
    resolved_codex = codex_version or _read_pinned_codex_version(repo_root)
    codex_section = _fetch_codex_section(resolved_codex)
    claude_section = _fetch_claude_section(claude_version)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    release_id = f"{stamp}-codex-{codex_section['version']}-claude-{claude_section['version']}"
    upstream_components: dict[str, Any] = {
        "format": 1,
        "release_id": release_id,
        "published_at": now.isoformat(),
        "codex": codex_section,
        "claude": claude_section,
    }

    upstream_bytes = _write_signed_json(
        releases_dir / "components-upstream.json",
        upstream_components,
        private_key,
        public_key,
    )
    shutil.copy2(releases_dir / "components-upstream.json", releases_dir / "components.json")
    shutil.copy2(releases_dir / "components-upstream.json.sig", releases_dir / "components.json.sig")
    parse_components_manifest(upstream_bytes, allow_insecure=False)

    cached_enabled = False
    if cache_assets:
        arch = _host_arch()
        cached_components = _build_cached_components(upstream_components, cache_dir, cache_port, arch)
        cached_bytes = _write_signed_json(
            releases_dir / "components-cached.json",
            cached_components,
            private_key,
            public_key,
        )
        parse_components_manifest(cached_bytes, allow_insecure=True)
        cached_enabled = True

    claim_template: dict[str, Any] = {
        "base_url": "",
        "api_key": "",
        "claude_base_url": "",
        "claude_api_key": "",
        "model": DEFAULT_CODEX_MODEL,
        "reasoning_effort": DEFAULT_CODEX_EFFORT,
        "plan_reasoning_effort": DEFAULT_CODEX_EFFORT,
        "claude_model": DEFAULT_CLAUDE_MODEL,
        "claude_effort": DEFAULT_CLAUDE_EFFORT,
        "codex_pre_instructions_enabled": True,
        "codex_pre_instructions": "Matrix test pre-instructions line 1\nMatrix test pre-instructions line 2",
        "telegram_bot_token": f"{123456789}:MATRIX_SECRET_BOT_TOKEN_9876543210",
        "allowed_user_id": 10001,
        "allowed_chat_id": 10001,
        "codex_config_template": render_codex_config(),
        "codex_config_template_version": 1,
        "claude_config_template": render_claude_settings(),
        "claude_config_template_version": 1,
    }
    write_claim_fixtures(fixtures_dir, claim_template)

    metadata: dict[str, Any] = {
        "candidate_version": version,
        "patch_version": patch,
        "legacy_commit": LEGACY_COMMIT,
        "gateway_releases": {number: {k: value[k] for k in ("size", "sha256")} for number, value in manifests.items()},
        "codex_version": codex_section["version"],
        "claude_version": claude_section["version"],
        "components_release_id": release_id,
        "cache_enabled": cached_enabled,
        "cache_port": cache_port,
        "telegram_bot_token": claim_template["telegram_bot_token"],
    }
    (fixtures_dir / "candidate").write_text(version + "\n", encoding="ascii")
    (fixtures_dir / "patch").write_text(patch + "\n", encoding="ascii")
    (fixtures_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return metadata


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare the signed candidate and the historical v3.2.0 matrix fixtures.")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for matrix fixtures.")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--codex-version", default=None)
    parser.add_argument("--claude-version", default=None)
    parser.add_argument("--cache-port", type=int, default=18080)
    parser.add_argument(
        "--direct-upstream",
        action="store_true",
        help="Skip populating local verified asset cache; all scenarios pull directly from upstream HTTPS.",
    )
    args = parser.parse_args()

    meta = prepare_matrix(
        args.output,
        repo_root=args.repo_root,
        codex_version=args.codex_version,
        claude_version=args.claude_version,
        cache_assets=not args.direct_upstream,
        cache_port=args.cache_port,
    )
    print(json.dumps({k: v for k, v in meta.items() if k != "telegram_bot_token"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
