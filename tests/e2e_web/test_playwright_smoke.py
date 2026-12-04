"""Real Chromium headless E2E smoke test for Codex TG Deployment Center v3.0."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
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
from codex_deploy.telegram import TelegramAPI

sync_api = pytest.importorskip("playwright.sync_api")

E2E_PASSWORD = "playwright-smoke-passphrase"
_FAST_HASH = PasswordHasher(time_cost=1, memory_cost=16384, parallelism=1).hash(E2E_PASSWORD)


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
        # Prefer full chromium builds, then headless_shell builds (newest revision first).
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


@pytest.fixture
def live_center(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[LiveCenterHarness]:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}/codex-deploy"
    keys_dir = tmp_path / "keys"
    rel_priv, rel_pub = _write_ed25519(keys_dir, "release")
    cfg_priv, cfg_pub = _write_ed25519(keys_dir, "config-template")

    releases_dir = tmp_path / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    latest_bytes = json.dumps(
        {"version": "3.0.0", "archive": "codex-tg-3.0.0.tar.gz", "sha256": "c" * 64}
    ).encode("utf-8")
    (releases_dir / "latest.json").write_bytes(latest_bytes)
    (releases_dir / "codex-tg-3.0.0.json").write_bytes(latest_bytes)

    installer = tmp_path / "install.sh"
    installer.write_text(
        "#!/usr/bin/env bash\nBASE='__PUBLIC_BASE_URL__'\nTOKEN='__CLAIM_TOKEN__'\nKEY='__RELEASE_PUBLIC_KEY_B64__'\n",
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

    # Patch Telegram API for deterministic bot verification & binding.
    async def fake_prepare(_self: TelegramAPI) -> tuple[dict[str, Any], int, bool]:
        return {"id": 888001, "username": "e2e_ops_bot", "first_name": "E2E Ops Bot"}, 1, False

    async def fake_poll(_self: TelegramAPI, offset: int, challenge: str) -> tuple[int, int | None, int | None]:
        return offset + 1, 10001, 10001

    monkeypatch.setattr(TelegramAPI, "prepare_binding", fake_prepare)
    monkeypatch.setattr(TelegramAPI, "poll_start", fake_poll)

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

    # Lightweight privileged worker watching trigger_path to emulate systemd .path unit.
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
        yield LiveCenterHarness(base_url=base_url, r1_id=r1_id, r2_id=r2_id)
    finally:
        stop_worker.set()
        server.should_exit = True
        worker_thread.join(timeout=5.0)
        server_thread.join(timeout=5.0)


def _assert_responsive_and_clean(page: Any, viewport: dict[str, int], label: str) -> None:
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
            const legacySelectors = [
                '.network-fieldset',
                '.segmented-control',
                '.network-fields',
                '[name*="tavily" i]',
                '[id*="tavily" i]',
                '[id*="proxy" i]'
            ];
            const legacyFound = legacySelectors.filter((sel) => document.querySelector(sel) !== null);
            const bodyText = (document.body.innerText || '').toLowerCase();
            const legacyWords = ['tavily', 'wheelhouse', '代理订阅', '/configstatus', '/endpoint'].filter((w) => bodyText.includes(w));
            return {
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                overflow,
                smallButtons,
                legacyFound,
                legacyWords,
            };
        }"""
    )
    assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, f"{label} horizontal overflow: {metrics}"
    assert metrics["smallButtons"] == [], f"{label} buttons below 36px height: {metrics['smallButtons']}"
    assert metrics["legacyFound"] == [], f"{label} legacy DOM elements found: {metrics['legacyFound']}"
    assert metrics["legacyWords"] == [], f"{label} legacy text found: {metrics['legacyWords']}"


def test_deployment_center_full_browser_smoke(live_center: LiveCenterHarness) -> None:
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
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        try:
            # 1) Login page: responsive check, wrong password shows error, correct password logs in.
            tab1 = context.new_page()
            attach_listeners(tab1)
            tab1.goto(f"{live_center.base_url}/", wait_until="networkidle")
            sync_api.expect(tab1.locator("#login-form")).to_be_visible()
            _assert_responsive_and_clean(tab1, {"width": 390, "height": 844}, "login-mobile")
            _assert_responsive_and_clean(tab1, {"width": 1440, "height": 1000}, "login-desktop")

            allow_login_401[0] = True
            tab1.fill("#password", "wrong-password-123")
            tab1.click("#login-submit")
            sync_api.expect(tab1.locator("#login-error")).to_contain_text("密码错误")
            allow_login_401[0] = False

            tab1.fill("#password", E2E_PASSWORD)
            tab1.press("#password", "Enter")
            sync_api.expect(tab1.locator("#components-card")).to_be_visible(timeout=10000)
            sync_api.expect(tab1.locator("#deploy-form")).to_be_visible()
            sync_api.expect(tab1.locator("#recent-deployments")).to_be_visible()

            # 2) Concurrent dual-tab workflow: open /config in Tab 2 alongside Tab 1.
            tab2 = context.new_page()
            attach_listeners(tab2)
            tab2.goto(f"{live_center.base_url}/config", wait_until="networkidle")
            sync_api.expect(tab2.locator("#codex")).to_be_visible()
            sync_api.expect(tab2.locator("#claude")).to_be_visible()
            sync_api.expect(tab2.locator("#codex-valid")).to_contain_text("校验通过", timeout=5000)
            sync_api.expect(tab2.locator("#claude-valid")).to_contain_text("校验通过", timeout=5000)

            csrf_tab1 = tab1.locator('meta[name="csrf-token"]').get_attribute("content")
            csrf_tab2 = tab2.locator('meta[name="csrf-token"]').get_attribute("content")
            assert csrf_tab1 and csrf_tab1 == csrf_tab2

            # Trigger live validation failure in Codex editor (non-bool supports_websockets), then fix and save.
            original_codex = tab2.input_value("#codex")
            broken_codex = original_codex.rstrip() + '\nsupports_websockets = "yes"\n'
            tab2.fill("#codex", broken_codex)
            sync_api.expect(tab2.locator("#codex-valid")).to_contain_text("校验失败", timeout=5000)
            sync_api.expect(tab2.locator("#codex-valid-errors")).to_be_visible()
            sync_api.expect(tab2.locator("#codex-valid-errors")).to_contain_text("supports_websockets")

            updated_codex = original_codex.replace('model = "gpt-5.6-sol"', 'model = "gpt-5.6-sol-e2e"')
            tab2.fill("#codex", updated_codex)
            sync_api.expect(tab2.locator("#codex-valid")).to_contain_text("校验通过", timeout=5000)
            tab2.click("#save-codex")
            sync_api.expect(tab2.locator("#codex-version")).to_contain_text("v1", timeout=5000)
            sync_api.expect(tab2.locator("#config-error")).to_contain_text("codex 模板已保存为 v1")

            # Edit Claude template to effortLevel "max", validate, and save.
            original_claude = tab2.input_value("#claude")
            updated_claude = original_claude.replace('"effortLevel": "high"', '"effortLevel": "max"')
            tab2.fill("#claude", updated_claude)
            sync_api.expect(tab2.locator("#claude-valid")).to_contain_text("校验通过", timeout=5000)
            tab2.click("#save-claude")
            sync_api.expect(tab2.locator("#claude-version")).to_contain_text("v1", timeout=5000)

            # Inspect historical diff preview against v0 and execute inline-confirmed rollback.
            tab2.select_option("#codex-history", "0")
            sync_api.expect(tab2.locator("#codex-diff")).to_contain_text("gpt-5.6-sol-e2e", timeout=5000)
            assert tab2.locator("#codex-diff .diff-add").count() > 0
            assert tab2.locator("#codex-diff .diff-del").count() > 0

            tab2.click("#rollback-codex")
            sync_api.expect(tab2.locator("#codex-rollback-confirm")).to_be_visible()
            tab2.click("#codex-rollback-confirm-btn")
            sync_api.expect(tab2.locator("#codex-version")).to_contain_text("v2", timeout=5000)
            assert 'model = "gpt-5.6-sol"' in tab2.input_value("#codex")

            # WITHOUT reloading Tab 1, complete Telegram verify + bind + deployment command generation!
            tab1.fill("#base-url", "https://relay.example.invalid/v1")
            tab1.fill("#api-key", "sk-e2e-codex-12345")
            tab1.select_option("#effort", "max")
            tab1.check("#codex-prompt-enabled")
            tab1.fill("#codex-pre-instructions", "Playwright E2E pre-instruction")
            tab1.fill("#claude-base-url", "https://claude.example.invalid")
            tab1.fill("#claude-api-key", "sk-e2e-claude-12345")
            tab1.select_option("#claude-effort", "max")
            tab1.fill("#bot-token", "888001:" + "E" * 30)
            tab1.click("#verify-bot")

            sync_api.expect(tab1.locator("#bot-status")).to_contain_text("User ID 已识别", timeout=8000)
            sync_api.expect(tab1.locator("#generate")).to_be_enabled(timeout=5000)
            tab1.click("#generate")

            sync_api.expect(tab1.locator("#deployment")).to_be_visible(timeout=8000)
            sync_api.expect(tab1.locator("#command")).to_contain_text("curl -fsSL")
            assert tab1.input_value("#bot-token") == ""

            # 3) Components status card E2E: verify active versions -> trigger breaking check -> red alert -> rollback.
            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.174.0")
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.340")
            sync_api.expect(tab1.locator("#component-release-id")).to_contain_text(live_center.r2_id)
            sync_api.expect(tab1.locator("#component-sig-badge")).to_contain_text("Ed25519 已验签")
            sync_api.expect(tab1.locator("#component-alert")).to_be_hidden()

            # Click "立即检查": triggers breaking candidate -> worker marks BLOCKED -> red alert banner appears.
            tab1.click("#component-check-btn")
            sync_api.expect(tab1.locator("#component-alert")).to_be_visible(timeout=10000)
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("BLOCKED")
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("当前线上稳定基线未受影响")
            sync_api.expect(tab1.locator("#component-alert")).to_contain_text("--autocompact")
            # Active baseline remains untouched at 0.174.0 / 2.1.340.
            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.174.0")
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.340")

            # Select historical snapshot R1 (0.173.0 / 2.1.332) and perform inline-confirmed rollback.
            tab1.select_option("#component-history-select", live_center.r1_id)
            tab1.click("#component-rollback-btn")
            sync_api.expect(tab1.locator("#component-rollback-confirm")).to_be_visible()
            tab1.click("#component-rollback-confirm-btn")

            sync_api.expect(tab1.locator("#component-codex-version")).to_contain_text("0.173.0", timeout=10000)
            sync_api.expect(tab1.locator("#component-claude-version")).to_contain_text("2.1.332", timeout=10000)
            sync_api.expect(tab1.locator("#component-release-id")).to_contain_text(live_center.r1_id, timeout=10000)
            sync_api.expect(tab1.locator("#component-alert")).to_be_hidden(timeout=10000)

            # 4) Responsive zero-overflow, button height >= 36px, and zero legacy DOM checks (desktop & mobile).
            for vp_name, viewport in (("desktop", {"width": 1440, "height": 1000}), ("mobile", {"width": 390, "height": 844})):
                _assert_responsive_and_clean(tab1, viewport, f"home-{vp_name}")
                _assert_responsive_and_clean(tab2, viewport, f"config-{vp_name}")

            # Zero CSRF 403s, zero unexpected 4xx/5xx, zero page or console errors.
            assert [r for r in bad_responses if r[0] == 403] == [], f"Unexpected 403 CSRF errors: {bad_responses}"
            assert bad_responses == [], f"Unexpected HTTP errors: {bad_responses}"
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            assert console_errors == [], f"Browser console errors: {console_errors}"
        finally:
            context.close()
            browser.close()
