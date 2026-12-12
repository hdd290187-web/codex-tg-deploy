"""Real Chromium headless E2E test for Codex TG Deployment Center UI and interactions."""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from codex_deploy.app import create_app
from codex_deploy.config import Settings
from codex_deploy.db import Database
from codex_deploy.services.component_sync import (
    ClaudeBinaryAsset,
    ClaudeReleaseCandidate,
    CodexReleaseCandidate,
    ComponentCandidate,
    ComponentSyncEngine,
    VerificationCheck,
    VerificationReport,
    WheelAsset,
)
from codex_deploy.services.provider_service import ProviderModelsRequest, ProviderModelsService
from codex_deploy.telegram import TelegramAPI

sync_api = pytest.importorskip("playwright.sync_api")

E2E_PASSWORD = "playwright-smoke-passphrase"
_FAST_HASH = PasswordHasher(time_cost=1, memory_cost=16384, parallelism=1).hash(E2E_PASSWORD)
_RAW_ENGLISH_STATUS_RE = re.compile(
    r"\b(?:IDLE|NO_UPDATE|CLAIMED|BLOCKED|WAITING|PENDING|RUNNING|SUCCEEDED|EXPIRED)\b"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_ed25519(directory: Path, prefix: str) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    priv = directory / f"{prefix}-private.pem"
    pub = directory / f"{prefix}-public.pem"
    priv.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pub.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return priv, pub


def _make_candidate(codex_ver: str, claude_ver: str) -> ComponentCandidate:
    codex = CodexReleaseCandidate(
        version=codex_ver,
        cli_version=codex_ver,
        sdk_wheel=WheelAsset(
            filename=f"openai_codex-{codex_ver}-py3-none-any.whl",
            url=f"https://files.pythonhosted.org/packages/openai_codex-{codex_ver}-py3-none-any.whl",
            sha256=hashlib.sha256(f"sdk-{codex_ver}".encode()).hexdigest(),
            size=65536,
            arch="any",
        ),
        cli_wheels={
            "x86_64": WheelAsset(
                filename=f"openai_codex_cli_bin-{codex_ver}-x86_64.whl",
                url=f"https://files.pythonhosted.org/packages/openai_codex_cli_bin-{codex_ver}-x86_64.whl",
                sha256=hashlib.sha256(f"x64-{codex_ver}".encode()).hexdigest(),
                size=1024000,
                arch="x86_64",
            ),
            "aarch64": WheelAsset(
                filename=f"openai_codex_cli_bin-{codex_ver}-aarch64.whl",
                url=f"https://files.pythonhosted.org/packages/openai_codex_cli_bin-{codex_ver}-aarch64.whl",
                sha256=hashlib.sha256(f"arm64-{codex_ver}".encode()).hexdigest(),
                size=1024000,
                arch="aarch64",
            ),
        },
    )
    claude = ClaudeReleaseCandidate(
        version=claude_ver,
        base_url=f"https://downloads.claude.ai/claude-code-releases/{claude_ver}",
        assets={
            "linux-x64": ClaudeBinaryAsset(
                platform="linux-x64",
                arch="x86_64",
                file="linux-x64/claude",
                url=f"https://downloads.claude.ai/claude-code-releases/{claude_ver}/linux-x64/claude",
                sha256=hashlib.sha256(f"claude-x64-{claude_ver}".encode()).hexdigest(),
                size=4096,
            ),
            "linux-arm64": ClaudeBinaryAsset(
                platform="linux-arm64",
                arch="aarch64",
                file="linux-arm64/claude",
                url=f"https://downloads.claude.ai/claude-code-releases/{claude_ver}/linux-arm64/claude",
                sha256=hashlib.sha256(f"claude-arm64-{claude_ver}".encode()).hexdigest(),
                size=4096,
            ),
        },
    )
    return ComponentCandidate(codex=codex, claude=claude)


class _ScriptedFetcher:
    def __init__(self, candidate: ComponentCandidate) -> None:
        self.candidate = candidate

    def fetch_latest(
        self,
        *,
        codex_version: str | None = None,
        claude_version: str | None = None,
    ) -> ComponentCandidate:
        return self.candidate


class _ScriptedVerifier:
    def __init__(self, report: VerificationReport | None = None) -> None:
        self.report = report

    def verify(self, candidate: ComponentCandidate) -> VerificationReport:
        if self.report is not None:
            return self.report
        checks = (
            VerificationCheck("codex_sdk_protocol_symbols", True, "Codex SDK symbols verified", 5),
            VerificationCheck("claude_cli_smoke", True, "Claude CLI smoke verified", 5),
        )
        return VerificationReport(
            passed=True,
            checks=checks,
            summary=f"沙箱自检通过（Codex {candidate.codex.version} / Claude {candidate.claude.version}）",
        )


def _discover_local_chromium_executables() -> list[Path]:
    candidates: list[Path] = []
    env_path = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", "").strip()
    if env_path and Path(env_path).is_file():
        candidates.append(Path(env_path))

    roots: list[Path] = []
    if os.name == "nt":
        local_app = os.getenv("LOCALAPPDATA", "")
        if local_app:
            roots.append(Path(local_app) / "ms-playwright")
    else:
        roots.append(Path.home() / ".cache" / "ms-playwright")

    for root in roots:
        if not root.is_dir():
            continue
        for pattern in (
            "chromium-*/chrome-win*/chrome.exe",
            "chromium-*/chrome-linux*/chrome",
            "chromium_headless_shell-*/chrome-headless-shell-win*/chrome-headless-shell.exe",
            "chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell",
        ):
            for match in sorted(root.glob(pattern), reverse=True):
                if match.is_file() and match not in candidates:
                    candidates.append(match)
    return candidates


def _launch_chromium(playwright: Any) -> Any:
    last_exc: Exception | None = None
    try:
        return playwright.chromium.launch(headless=True)
    except Exception as exc:
        last_exc = exc

    for exe in _discover_local_chromium_executables():
        try:
            return playwright.chromium.launch(headless=True, executable_path=str(exe))
        except Exception as exc:
            last_exc = exc

    raise RuntimeError(f"Unable to launch headless Chromium via Playwright: {last_exc}") from last_exc


@dataclass(slots=True)
class LiveCenterHarness:
    base_url: str
    r1_id: str
    r2_id: str
    allow_bind: list[bool] = field(default_factory=lambda: [False])


@pytest.fixture
def live_center(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LiveCenterHarness]:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}/codex-deploy"
    keys_dir = tmp_path / "keys"
    rel_priv, rel_pub = _write_ed25519(keys_dir, "release")
    cfg_priv, cfg_pub = _write_ed25519(keys_dir, "config-template")

    releases_dir = tmp_path / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    version = (Path(__file__).resolve().parents[2] / "VERSION").read_text(encoding="ascii").strip()
    latest_bytes = json.dumps(
        {"version": version, "archive": f"codex-tg-{version}.tar.gz", "sha256": "c" * 64}
    ).encode("utf-8")
    (releases_dir / "latest.json").write_bytes(latest_bytes)
    (releases_dir / f"codex-tg-{version}.json").write_bytes(latest_bytes)

    installer = tmp_path / "install.sh"
    installer.write_text(
        "#!/usr/bin/env bash\nBASE='__PUBLIC_BASE_URL__'\nTOKEN='__CLAIM_TOKEN__'\nKEY='__RELEASE_PUBLIC_KEY_B64__'\n",
        encoding="utf-8",
    )
    migrate_script = tmp_path / "migrate-v3.sh"
    migrate_script.write_text(
        "#!/usr/bin/env bash\nPUBLIC_BASE_URL='__PUBLIC_BASE_URL__'\nCONFIG_PUBLIC_KEY_B64='__CONFIG_PUBLIC_KEY_B64__'\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "deploy.db"
    trigger_path = data_dir / "component-sync.trigger"

    # Seed two signed historical component releases (R1 = 0.173.0/2.1.332, R2 = 0.174.0/2.1.340).
    db = Database(db_path)
    fetcher = _ScriptedFetcher(_make_candidate("0.173.0", "2.1.332"))
    verifier = _ScriptedVerifier()
    engine = ComponentSyncEngine(
        db=db,
        release_dir=releases_dir,
        private_key_path=rel_priv,
        public_key_path=rel_pub,
        upstream_fetcher=fetcher,
        sandbox_verifier=verifier,
    )
    out1 = engine.run_check_job(requested_by="bootstrap")
    assert out1.status == "SUCCEEDED" and out1.release_id is not None
    r1_id = out1.release_id

    fetcher.candidate = _make_candidate("0.174.0", "2.1.340")
    out2 = engine.run_check_job(requested_by="bootstrap")
    assert out2.status == "SUCCEEDED" and out2.release_id is not None
    r2_id = out2.release_id

    # Next manual check from Web UI will encounter a breaking upstream candidate and be BLOCKED.
    fetcher.candidate = _make_candidate("0.175.0", "2.2.0")
    verifier.report = VerificationReport(
        passed=False,
        checks=(
            VerificationCheck(
                "claude_cli_smoke",
                False,
                "Claude CLI 缺少 Gateway 必需参数：--autocompact, --forward-subagent-text",
                12,
            ),
        ),
        summary="沙箱自检未通过：Claude CLI 2.2.0 缺少 --autocompact / --forward-subagent-text",
    )

    # Deterministic, controllable Telegram verification & binding.
    allow_bind = [False]

    async def fake_prepare(_self: TelegramAPI) -> tuple[dict[str, Any], int, bool]:
        return {"id": 888001, "username": "e2e_ops_bot", "first_name": "E2E Ops Bot"}, 1, False

    async def fake_poll(_self: TelegramAPI, offset: int, challenge: str) -> tuple[int, int | None, int | None]:
        if allow_bind[0]:
            return offset + 1, 10001, 10001
        return offset, None, None

    monkeypatch.setattr(TelegramAPI, "prepare_binding", fake_prepare)
    monkeypatch.setattr(TelegramAPI, "poll_start", fake_poll)

    # Deterministic ProviderModelsService.fetch_models mock for Codex & Claude probes.
    async def fake_fetch_models(_self: ProviderModelsService, req: ProviderModelsRequest) -> dict[str, Any]:
        models = ["gpt-6.2-relay-pro", "gpt-6.2-sol"] if req.engine == "codex" else ["claude-opus-4-6[1m]", "sonnet"]
        return {
            "ok": True,
            "engine": req.engine,
            "latency_ms": 42,
            "count": len(models),
            "models": models,
            "items": [
                {"id": m, "display_name": m, "capability_summary": "上下文 872,000 · 识图 支持 · 生图 未知 · 工具 不支持"}
                for m in models
            ],
            "endpoint": f"{req.base_url.rstrip('/')}/models",
        }

    monkeypatch.setattr(ProviderModelsService, "fetch_models", fake_fetch_models)

    settings = Settings(
        password_hash=_FAST_HASH,
        master_key=b"E" * 32,
        token_pepper=b"T" * 32,
        public_base_url=base_url,
        database_path=db_path,
        release_dir=releases_dir,
        installer_template=installer,
        signing_public_key_path=rel_pub,
        session_seconds=3600,
        deployment_seconds=600,
        install_session_seconds=1800,
        secure_cookie=False,
        config_signing_private_key_path=cfg_priv,
        config_public_key_path=cfg_pub,
        component_trigger_path=trigger_path,
    )
    app = create_app(settings)

    stop_worker = threading.Event()

    def trigger_worker() -> None:
        last_seen: bytes | None = None
        while not stop_worker.is_set():
            if trigger_path.is_file():
                try:
                    raw = trigger_path.read_bytes()
                except OSError:
                    raw = None
                if raw and raw != last_seen:
                    last_seen = raw
                    engine.process_pending_jobs()
            stop_worker.wait(0.08)

    worker_thread = threading.Thread(target=trigger_worker, name="e2e-component-worker", daemon=True)
    worker_thread.start()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="e2e-uvicorn", daemon=True)
    server_thread.start()

    deadline = time.monotonic() + 15.0
    ready = False
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.0, trust_env=False)
            if resp.status_code == 200:
                ready = True
                break
        except Exception:
            time.sleep(0.1)
    if not ready:
        server.should_exit = True
        stop_worker.set()
        raise RuntimeError("Local Uvicorn Deployment Center did not become ready in time")

    try:
        yield LiveCenterHarness(
            base_url=base_url,
            r1_id=r1_id,
            r2_id=r2_id,
            allow_bind=allow_bind,
        )
    finally:
        stop_worker.set()
        server.should_exit = True
        worker_thread.join(timeout=5.0)
        server_thread.join(timeout=5.0)


def _assert_responsive_csp_and_clean(page: Any, viewport: dict[str, int], label: str) -> None:
    page.set_viewport_size(viewport)
    page.wait_for_timeout(120)
    metrics = page.evaluate(
        """() => {
            const doc = document.documentElement;
            const overflow = doc.scrollWidth - doc.clientWidth;
            const smallButtons = [];
            for (const btn of document.querySelectorAll('button')) {
                const style = window.getComputedStyle(btn);
                const rect = btn.getBoundingClientRect();
                if (style.display === 'none' || style.visibility === 'hidden' || rect.width === 0 || rect.height === 0) {
                    continue;
                }
                if (rect.height < 35.5) {
                    smallButtons.push({ id: btn.id || btn.textContent.trim(), height: rect.height });
                }
            }
            const inlineStyleNodes = document.querySelectorAll('[style]').length;
            const inlineScriptNodes = document.querySelectorAll('script:not([src])').length;
            const inlineStyleTags = document.querySelectorAll('style').length;
            const externalAssets = [];
            for (const node of document.querySelectorAll('link[href], script[src], img[src]')) {
                const url = node.getAttribute('href') || node.getAttribute('src') || '';
                if (/^https?:\\/\\//i.test(url) && !url.startsWith(window.location.origin)) {
                    externalAssets.push(url);
                }
            }
            const legacySelectors = [
                '.network-fieldset',
                '.segmented-control',
                '.network-fields',
                '[name*="tavily" i]',
                '[id*="tavily" i]',
                '[id*="proxy" i]'
            ];
            const legacyFound = legacySelectors.filter((sel) => document.querySelector(sel) !== null);
            const bodyText = document.body.innerText || '';
            const lowerBody = bodyText.toLowerCase();
            const legacyWords = ['tavily', 'wheelhouse', '代理订阅', '/configstatus', '/endpoint'].filter(
                (w) => lowerBody.includes(w)
            );
            return {
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                overflow,
                smallButtons,
                inlineStyleNodes,
                inlineScriptNodes,
                inlineStyleTags,
                externalAssets,
                legacyFound,
                legacyWords,
                bodyText,
            };
        }"""
    )
    assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, f"{label} horizontal overflow: {metrics}"
    assert metrics["smallButtons"] == [], f"{label} buttons below 36px height: {metrics['smallButtons']}"
    assert metrics["inlineStyleNodes"] == 0, f"{label} found inline style= attributes"
    assert metrics["inlineScriptNodes"] == 0, f"{label} found inline <script> tags"
    assert metrics["inlineStyleTags"] == 0, f"{label} found inline <style> tags"
    assert metrics["externalAssets"] == [], f"{label} found external CDN assets: {metrics['externalAssets']}"
    assert metrics["legacyFound"] == [], f"{label} legacy DOM elements found: {metrics['legacyFound']}"
    assert metrics["legacyWords"] == [], f"{label} legacy text found: {metrics['legacyWords']}"
    if label.startswith("home-"):
        raw_hits = _RAW_ENGLISH_STATUS_RE.findall(metrics["bodyText"])
        assert raw_hits == [], f"{label} exposed raw English status words: {raw_hits}"


def test_deployment_center_full_browser_smoke(live_center: LiveCenterHarness, tmp_path: Path) -> None:
    console_errors: list[str] = []
    page_errors: list[str] = []
    bad_responses: list[tuple[int, str]] = []
    allow_login_401 = [False]

    def attach_listeners(page: Any) -> None:
        def on_console(msg: Any) -> None:
            if msg.type != "error":
                return
            if allow_login_401[0] and "401" in msg.text:
                return
            console_errors.append(msg.text)

        def on_page_error(err: Any) -> None:
            page_errors.append(str(err))

        def on_response(resp: Any) -> None:
            if resp.status >= 400:
                if allow_login_401[0] and resp.status == 401 and resp.url.endswith("/api/login"):
                    return
                bad_responses.append((resp.status, resp.url))

        page.on("console", on_console)
        page.on("pageerror", on_page_error)
        page.on("response", on_response)

    with sync_api.sync_playwright() as p:
        browser = _launch_chromium(p)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            # 1) Login page: zero empty error hole, password visibility toggle, error handling, login.
            tab1 = context.new_page()
            attach_listeners(tab1)
            tab1.goto(f"{live_center.base_url}/", wait_until="networkidle")
            sync_api.expect(tab1.locator("#login-form")).to_be_visible()
            sync_api.expect(tab1.locator(".auth-brand-meta p")).to_have_text("运维控制台 · 管理员登录")
            sync_api.expect(tab1.locator("#login-error")).to_be_hidden()
            assert tab1.locator("#login-error").bounding_box() is None

            # Password eye toggle switches type & aria-pressed cleanly.
            assert tab1.locator("#password").get_attribute("type") == "password"
            assert tab1.locator("#toggle-password").get_attribute("aria-pressed") == "false"
            tab1.click("#toggle-password")
            assert tab1.locator("#password").get_attribute("type") == "text"
            assert tab1.locator("#toggle-password").get_attribute("aria-pressed") == "true"
            tab1.click("#toggle-password")
            assert tab1.locator("#password").get_attribute("type") == "password"
            assert tab1.locator("#toggle-password").get_attribute("aria-pressed") == "false"

            _assert_responsive_csp_and_clean(tab1, {"width": 390, "height": 844}, "login-mobile")
            _assert_responsive_csp_and_clean(tab1, {"width": 1440, "height": 900}, "login-desktop")

            allow_login_401[0] = True
            tab1.fill("#password", "wrong-password-123")
            tab1.click("#login-submit")
            sync_api.expect(tab1.locator("#login-error")).to_be_visible()
            sync_api.expect(tab1.locator("#login-error")).to_contain_text("密码错误")
            allow_login_401[0] = False

            tab1.fill("#password", E2E_PASSWORD)
            tab1.press("#password", "Enter")
            sync_api.expect(tab1.locator("#step-1-card")).to_be_visible(timeout=10000)
            sync_api.expect(tab1.locator("#components-card")).to_be_visible()
            sync_api.expect(tab1.locator("#recent-deployments")).to_be_visible()
            sync_api.expect(tab1.locator("#legacy-migrate-card")).to_be_visible()

            # 2) Home layout order & collapsible optional cards defaults.
            step1_box = tab1.locator("#step-1-card").bounding_box()
            step2_box = tab1.locator("#step-2-card").bounding_box()
            assert step1_box is not None and step2_box is not None
            assert step1_box["y"] < step2_box["y"], "Step 1 Telegram card must appear above Step 2"

            # Optional cards collapsed by default with authoritative template summaries.
            for step_num in (2, 3, 4):
                assert tab1.locator(f"#toggle-step-{step_num}").get_attribute("aria-expanded") == "false"
                sync_api.expect(tab1.locator(f"#panel-step-{step_num}")).to_be_hidden()
            assert tab1.locator("#toggle-legacy-migrate").get_attribute("aria-expanded") == "false"
            sync_api.expect(tab1.locator("#panel-legacy-migrate")).to_be_hidden()

            sync_api.expect(tab1.locator("#step-2-summary")).to_contain_text("gpt-6.3-astra")
            assert tab1.input_value("#effort") == "xhigh"
            sync_api.expect(tab1.locator("#step-3-summary")).to_contain_text("sonnet")
            sync_api.expect(tab1.locator("#generate")).to_be_disabled()
            sync_api.expect(tab1.locator("#generate-hint")).to_contain_text("请先完成步骤 1")

            # Verify no raw English status words anywhere on Home page.
            _assert_responsive_csp_and_clean(tab1, {"width": 1440, "height": 900}, "home-initial-desktop")

            # Expand collapsible legacy v2.x migration card: verify command, copy interaction & zero overflow on desktop + mobile.
            expected_migrate_cmd = f"curl -fsSL {live_center.base_url}/migrate-v3.sh | bash"
            tab1.click("#toggle-legacy-migrate")
            assert tab1.locator("#toggle-legacy-migrate").get_attribute("aria-expanded") == "true"
            sync_api.expect(tab1.locator("#panel-legacy-migrate")).to_be_visible()
            sync_api.expect(tab1.locator("#migrate-command")).to_have_text(expected_migrate_cmd)
            tab1.click("#copy-migrate-command")
            sync_api.expect(tab1.locator("#copy-migrate-command")).to_contain_text("已复制", timeout=3000)
            _assert_responsive_csp_and_clean(tab1, {"width": 1440, "height": 900}, "home-migrate-expanded-desktop")
            _assert_responsive_csp_and_clean(tab1, {"width": 390, "height": 844}, "home-migrate-expanded-mobile")
            tab1.set_viewport_size({"width": 1440, "height": 900})
            tab1.click("#toggle-legacy-migrate")
            assert tab1.locator("#toggle-legacy-migrate").get_attribute("aria-expanded") == "false"
            sync_api.expect(tab1.locator("#panel-legacy-migrate")).to_be_hidden()

            # 3) Step 1 Telegram verification -> pending start_url + copy -> reload preserves pending -> bind -> reload restores bound!
            tab1.fill("#bot-token", "888001:" + "E" * 30)
            tab1.click("#verify-bot")
            sync_api.expect(tab1.locator("#bot-start-link")).to_be_visible(timeout=5000)
            start_href = tab1.locator("#bot-start-link").get_attribute("href")
            assert start_href and start_href.startswith("https://t.me/e2e_ops_bot?start=")
            sync_api.expect(tab1.locator("#copy-start-cmd")).to_be_visible()

            # Reload while still waiting: GET /api/telegram/bind must restore pending state & start_url!
            tab1.reload(wait_until="networkidle")
            sync_api.expect(tab1.locator("#bot-start-link")).to_be_visible(timeout=5000)
            reloaded_href = tab1.locator("#bot-start-link").get_attribute("href")
            assert reloaded_href == start_href

            # Allow Telegram bind to succeed; poll switches UI to emerald bound state & enables Generate.
            live_center.allow_bind[0] = True
            sync_api.expect(tab1.locator("#bot-status")).to_contain_text("User ID 已识别", timeout=8000)
            sync_api.expect(tab1.locator("#generate")).to_be_enabled(timeout=5000)
            sync_api.expect(tab1.locator("#generate-hint")).to_be_hidden()

            # Reload after bound: GET /api/telegram/bind auto-restores bound card & enabled Generate!
            tab1.reload(wait_until="networkidle")
            sync_api.expect(tab1.locator("#bot-status")).to_contain_text("User ID 已识别", timeout=8000)
            sync_api.expect(tab1.locator("#generate")).to_be_enabled(timeout=5000)

            # 4) Open Tab 2 (/config) concurrently with Tab 1 to test unified config workbench & dual-tab CSRF.
            tab2 = context.new_page()
            attach_listeners(tab2)
            tab2.goto(f"{live_center.base_url}/config", wait_until="networkidle")
            sync_api.expect(tab2.locator("#codex")).to_be_visible()
            sync_api.expect(tab2.locator("#codex-valid")).to_have_text("校验通过", timeout=5000)
            for engine in ("codex", "claude"):
                sync_api.expect(tab2.locator(f"#reset-default-{engine}")).to_have_text("载入默认模板")
            sync_api.expect(tab2.locator("#codex-cursor")).to_have_text("行 1, 列 1")
            sync_api.expect(tab2.locator("#codex-gutter")).to_contain_text("1")
            assert tab2.locator("#codex-highlight .tok-key, #codex-highlight .tok-section").count() > 0

            # Dual-tab CSRF tokens must match identically.
            csrf_tab1 = tab1.locator('meta[name="csrf-token"]').get_attribute("content")
            csrf_tab2 = tab2.locator('meta[name="csrf-token"]').get_attribute("content")
            assert csrf_tab1 and csrf_tab1 == csrf_tab2

            # Initially zero changes -> LCS Diff panel hidden (no wasted space).
            sync_api.expect(tab2.locator("#codex-diff-panel")).to_be_hidden()
            sync_api.expect(tab2.locator("#codex-dirty-dot")).to_be_hidden()

            # Press Tab inside editor -> inserts 2 spaces & triggers amber dirty dot.
            original_codex = tab2.input_value("#codex")
            tab2.locator("#codex").click()
            tab2.evaluate("() => { const el = document.getElementById('codex'); el.setSelectionRange(0, 0); }")
            tab2.keyboard.press("Tab")
            assert tab2.input_value("#codex").startswith("  ")
            sync_api.expect(tab2.locator("#codex-dirty-dot")).to_be_visible()

            # Live validation failure on invalid supports_websockets, then clean single-line edit.
            broken_codex = original_codex.rstrip() + '\nsupports_websockets = "yes"\n'
            tab2.fill("#codex", broken_codex)
            sync_api.expect(tab2.locator("#codex-valid")).to_contain_text("校验失败", timeout=5000)
            sync_api.expect(tab2.locator("#codex-valid-errors")).to_contain_text("supports_websockets")

            assert 'review_model = "gpt-6.2-sol"' in original_codex
            assert "model_context_window = 872000" in original_codex
            updated_codex = original_codex.replace('model = "gpt-6.3-astra"', 'model = "gpt-6.3-astra-e2e"')
            tab2.fill("#codex", updated_codex)
            sync_api.expect(tab2.locator("#codex-valid")).to_contain_text("校验通过", timeout=5000)

            # True minimal LCS Diff: single-line edit must show EXACTLY 1 deleted row and 1 added row!
            sync_api.expect(tab2.locator("#codex-diff-panel")).to_be_visible()
            assert tab2.locator("#codex-diff .diff-del").count() == 1
            assert tab2.locator("#codex-diff .diff-add").count() == 1
            sync_api.expect(tab2.locator("#codex-diff-stats")).to_contain_text("+1")
            sync_api.expect(tab2.locator("#codex-diff-stats")).to_contain_text("-1")

            # Save with change note -> floating fixed top-right toast, note visible in history dropdown,
            # and history select syncs to newly active v1 with rollback button smartly disabled.
            tab2.fill("#codex-note", "调整默认模型为 e2e")
            tab2.click("#save-codex")
            sync_api.expect(tab2.locator("#codex-version")).to_contain_text("v1", timeout=5000)
            sync_api.expect(tab2.locator("#codex-history")).to_have_value("1")
            sync_api.expect(tab2.locator("#rollback-codex")).to_be_disabled()
            sync_api.expect(tab2.locator("#codex-cursor")).to_have_text("行 1, 列 1")
            sync_api.expect(tab2.locator("#config-error")).to_be_visible()
            sync_api.expect(tab2.locator("#config-error-text")).to_contain_text("codex 模板已保存为 v1")
            toast_pos = tab2.evaluate("() => window.getComputedStyle(document.getElementById('config-error')).position")
            assert toast_pos == "fixed", f"Toast must use position: fixed, got {toast_pos}"
            sync_api.expect(tab2.locator("#codex-dirty-dot")).to_be_hidden()
            history_labels = tab2.locator("#codex-history option").all_text_contents()
            assert any("调整默认模型为 e2e" in lbl for lbl in history_labels), history_labels

            # Reset to official default, reset cursor and open a 1-line diff vs v1.
            tab2.click("#reset-default-codex")
            sync_api.expect(tab2.locator("#config-error-text")).to_contain_text("已载入默认模板")
            sync_api.expect(tab2.locator("#codex-version")).to_have_text("v1")
            sync_api.expect(tab2.locator("#codex-dirty-dot")).to_be_visible(timeout=5000)
            sync_api.expect(tab2.locator("#codex-cursor")).to_have_text("行 1, 列 1")
            assert 'model = "gpt-6.3-astra"' in tab2.input_value("#codex")
            assert tab2.locator("#codex-diff .diff-del").count() == 1
            assert tab2.locator("#codex-diff .diff-add").count() == 1

            # Select v0 in history -> rollback enabled -> inline confirm -> publishes v2 & syncs history select to v2.
            tab2.select_option("#codex-history", "0")
            sync_api.expect(tab2.locator("#rollback-codex")).to_be_enabled()
            tab2.click("#rollback-codex")
            sync_api.expect(tab2.locator("#codex-rollback-confirm")).to_be_visible()
            tab2.click("#codex-rollback-confirm-btn")
            sync_api.expect(tab2.locator("#codex-version")).to_contain_text("v2", timeout=5000)
            sync_api.expect(tab2.locator("#codex-history")).to_have_value("2")
            sync_api.expect(tab2.locator("#rollback-codex")).to_be_disabled()
            assert 'model = "gpt-6.3-astra"' in tab2.input_value("#codex")

            # Switch to Claude Code tab -> verify cursor at 行 1, 列 1, Gateway CLI managed flags callout, edit & save.
            tab2.click("#tab-claude")
            sync_api.expect(tab2.locator("#pane-claude")).to_be_visible()
            sync_api.expect(tab2.locator("#pane-codex")).to_be_hidden()
            sync_api.expect(tab2.locator("#claude-cursor")).to_have_text("行 1, 列 1")
            sync_api.expect(tab2.locator("#pane-claude")).to_contain_text("--autocompact")
            sync_api.expect(tab2.locator("#pane-claude")).to_contain_text("--forward-subagent-text")
            original_claude = tab2.input_value("#claude")
            updated_claude = original_claude.replace('"effortLevel": "high"', '"effortLevel": "max"')
            tab2.fill("#claude", updated_claude)
            sync_api.expect(tab2.locator("#claude-valid")).to_contain_text("校验通过", timeout=5000)
            assert tab2.locator("#claude-diff .diff-del").count() == 1
            assert tab2.locator("#claude-diff .diff-add").count() == 1
            tab2.fill("#claude-note", "升级推理强度至 max")
            tab2.click("#save-claude")
            sync_api.expect(tab2.locator("#claude-version")).to_contain_text("v1", timeout=5000)
            sync_api.expect(tab2.locator("#claude-history")).to_have_value("1")
            sync_api.expect(tab2.locator("#rollback-claude")).to_be_disabled()

            # 5) Back on Tab 1 WITHOUT reloading: test Step 2 pair validation, Provider probe, Step 3, Step 4 upload, Deploy & Reset!
            tab1.click("#toggle-step-2")
            sync_api.expect(tab1.locator("#panel-step-2")).to_be_visible()

            # Half-paired credentials show immediate inline error & block submit cleanly.
            tab1.fill("#base-url", "https://relay.example.invalid/v1")
            sync_api.expect(tab1.locator("#codex-pair-error")).to_be_visible()
            sync_api.expect(tab1.locator("#codex-pair-error")).to_contain_text("API Key")
            tab1.fill("#api-key", "sk-e2e-codex-12345")
            sync_api.expect(tab1.locator("#codex-pair-error")).to_be_hidden()

            # Test connection & fetch models (mocked ProviderModelsService.fetch_models).
            tab1.click("#codex-test-models")
            sync_api.expect(tab1.locator("#codex-probe-result")).to_be_visible(timeout=5000)
            sync_api.expect(tab1.locator("#codex-probe-result")).to_contain_text("42 ms")
            sync_api.expect(tab1.locator("#codex-probe-result")).to_contain_text("2 个模型")
            sync_api.expect(tab1.locator("#codex-capabilities")).to_contain_text("能力未知")
            codex_select_opts = tab1.locator("#codex-model-select option").all_text_contents()
            assert any("gpt-6.2-relay-pro" in o for o in codex_select_opts), codex_select_opts
            assert any("gpt-6.2-astra" in o for o in codex_select_opts), codex_select_opts
            tab1.select_option("#codex-model-select", "gpt-6.2-relay-pro")
            assert tab1.input_value("#model") == "gpt-6.2-relay-pro"
            sync_api.expect(tab1.locator("#codex-capabilities")).to_contain_text("上下文 872,000")
            tab1.fill("#base-url", "https://another.example.invalid/v1")
            sync_api.expect(tab1.locator("#codex-capabilities")).to_be_hidden()
            assert "gpt-6.2-relay-pro" not in tab1.locator("#codex-model-select").inner_text()
            tab1.fill("#base-url", "https://relay.example.invalid/v1")
            tab1.select_option("#effort", "max")

            # Expand Step 3: verify Chinese labels & Claude probe.
            tab1.click("#toggle-step-3")
            sync_api.expect(tab1.locator("#panel-step-3")).to_be_visible()
            sync_api.expect(tab1.locator("#panel-step-3")).to_contain_text("默认模型")
            sync_api.expect(tab1.locator("#panel-step-3")).to_contain_text("推理强度")
            tab1.fill("#claude-base-url", "https://claude.example.invalid")
            tab1.fill("#claude-api-key", "sk-e2e-claude-12345")
            tab1.click("#claude-test-models")
            sync_api.expect(tab1.locator("#claude-probe-result")).to_contain_text("42 ms", timeout=5000)
            sync_api.expect(tab1.locator("#claude-capabilities")).to_contain_text("工具 不支持")
            tab1.select_option("#claude-effort", "max")

            # Expand Step 4: upload oversized/invalid file -> local inline error inside Step 4 (not bottom #form-error)!
            tab1.click("#toggle-step-4")
            sync_api.expect(tab1.locator("#panel-step-4")).to_be_visible()
            bad_file = tmp_path / "oversized.txt"
            bad_file.write_bytes(b"A" * (131072 + 10))
            tab1.set_input_files("#codex-prompt-file", str(bad_file))
            sync_api.expect(tab1.locator("#codex-prompt-error")).to_be_visible()
            sync_api.expect(tab1.locator("#codex-prompt-error")).to_contain_text("128 KiB")
            sync_api.expect(tab1.locator("#form-error")).to_be_hidden()

            good_file = tmp_path / "AGENTS.md"
            good_file.write_text("# Team Guidelines\nAlways write tests.\n", encoding="utf-8")
            tab1.set_input_files("#codex-prompt-file", str(good_file))
            sync_api.expect(tab1.locator("#codex-prompt-error")).to_be_hidden()
            sync_api.expect(tab1.locator("#codex-prompt-file-status")).to_contain_text("AGENTS.md")
            assert "Always write tests." in tab1.input_value("#codex-pre-instructions")
            assert tab1.locator("#codex-prompt-enabled").is_checked()

            # Generate deployment command -> live progress + Start New Deployment reset!
            tab1.click("#generate")
            sync_api.expect(tab1.locator("#deployment")).to_be_visible(timeout=8000)
            sync_api.expect(tab1.locator("#command")).to_contain_text("curl -fsSL")
            sync_api.expect(tab1.locator("#deployment-state")).to_contain_text("待领取")
            sync_api.expect(tab1.locator("#deploy-progress")).to_be_visible()
            assert tab1.input_value("#bot-token") == ""
            assert tab1.input_value("#api-key") == ""
            assert tab1.input_value("#claude-api-key") == ""

            tab1.click("#new-deployment-btn")
            sync_api.expect(tab1.locator("#deployment")).to_be_hidden(timeout=5000)
            sync_api.expect(tab1.locator("#generate")).to_be_enabled(timeout=5000)

            # 6) Sidebar Components card: smart disabled rollback on active -> breaking check Chinese alert -> rollback to R1.
            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.174.0")
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.340")
            sync_api.expect(tab1.locator("#component-release-id")).to_contain_text(live_center.r2_id)
            sync_api.expect(tab1.locator("#component-sig-badge")).to_contain_text("Ed25519 已验签")
            sync_api.expect(tab1.locator("#component-alert")).to_be_hidden()
            # Initially active version R2 is selected -> rollback button smartly disabled with hint!
            sync_api.expect(tab1.locator("#component-rollback-btn")).to_be_disabled()
            sync_api.expect(tab1.locator("#component-rollback-hint")).to_contain_text("当前已运行该版本")

            # Click "立即检查": breaking candidate -> Chinese "自检已拦截" alert (NO raw English BLOCKED!).
            tab1.click("#component-check-btn")
            sync_api.expect(tab1.locator("#component-alert")).to_be_visible(timeout=10000)
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("自检已拦截")
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("当前线上稳定基线未受影响")
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("--autocompact")
            sync_api.expect(tab1.locator("#component-job-status")).to_contain_text("已拦截")
            assert "BLOCKED" not in tab1.locator("#component-alert").inner_text()
            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.174.0")
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.340")

            # Select historical R1 -> rollback button enables -> inline confirm -> rolls back to 0.173.0 / 2.1.332!
            tab1.select_option("#component-history-select", live_center.r1_id)
            sync_api.expect(tab1.locator("#component-rollback-btn")).to_be_enabled()
            tab1.click("#component-rollback-btn")
            sync_api.expect(tab1.locator("#component-rollback-confirm")).to_be_visible()
            tab1.click("#component-rollback-confirm-btn")

            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.173.0", timeout=10000)
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.332", timeout=10000)
            sync_api.expect(tab1.locator("#component-release-id")).to_contain_text(live_center.r1_id, timeout=10000)
            sync_api.expect(tab1.locator("#component-alert")).to_be_hidden(timeout=10000)
            sync_api.expect(tab1.locator("#component-history-select")).to_have_value(live_center.r1_id, timeout=5000)
            sync_api.expect(tab1.locator("#component-rollback-btn")).to_be_disabled(timeout=5000)

            # 7) Full desktop (1440x900) & mobile (390x844) responsive, CSP, button-height & zero-English-status verification.
            for vp_name, viewport in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                _assert_responsive_csp_and_clean(tab1, viewport, f"home-{vp_name}")
                _assert_responsive_csp_and_clean(tab2, viewport, f"config-{vp_name}")

            # Zero CSRF 403s, zero unexpected HTTP errors, zero console/page errors.
            assert [r for r in bad_responses if r[0] == 403] == [], f"Unexpected 403 CSRF errors: {bad_responses}"
            assert bad_responses == [], f"Unexpected HTTP errors: {bad_responses}"
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            assert console_errors == [], f"Browser console errors: {console_errors}"
        finally:
            context.close()
            browser.close()
