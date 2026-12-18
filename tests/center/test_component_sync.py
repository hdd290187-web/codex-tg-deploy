"""Component auto-tracking, sandbox verification, blocking alerts, rollback, and isolation tests."""
from __future__ import annotations

import hashlib
import importlib.metadata as importlib_metadata
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from codex_deploy.config import Settings
from codex_deploy.services import component_sync as cs_mod
from codex_deploy.services.component_sync import (
    CLAUDE_BASELINE_VERSION,
    CLAUDE_REQUIRED_HELP_FLAGS,
    CODEX_BASELINE_VERSION,
    ComponentSyncEngine,
    HttpUpstreamFetcher,
    IsolatedSandboxVerifier,
    VerificationCheck,
    VerificationReport,
    _ensure_public_dir,
    verify_claude_cli_binary,
)
from codex_deploy.services.component_sync import (
    signing as cs_signing,
)

from .conftest import (
    ROOT,
    KeyMaterial,
    OsProxy,
    StaticSandboxVerifier,
    StaticUpstreamFetcher,
    create_fake_claude_cli,
    login_and_get_csrf,
    make_component_candidate,
)


def _make_engine(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    fetcher: StaticUpstreamFetcher,
    verifier: object,
) -> ComponentSyncEngine:
    return ComponentSyncEngine(
        db=center_client.app.state.db,
        release_dir=center_settings.release_dir,
        private_key_path=key_material.release_private,
        public_key_path=key_material.release_public,
        upstream_fetcher=fetcher,
        sandbox_verifier=verifier,  # type: ignore[arg-type]
    )


def test_path_a_real_local_codex_sandbox_and_auto_publish_and_no_update(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    tmp_path: Path,
) -> None:
    """Path A: real local openai-codex + bundled codex smoke, auto-sign, and NO_UPDATE."""
    local_codex_version = importlib_metadata.version("openai-codex")
    fake_claude = create_fake_claude_cli(tmp_path / "bin", CLAUDE_BASELINE_VERSION)
    baseline_candidate = make_component_candidate(local_codex_version, CLAUDE_BASELINE_VERSION)

    # Real IsolatedSandboxVerifier executes local openai-codex probe + bundled codex + config_audit.
    real_verifier = IsolatedSandboxVerifier(
        allow_local_codex_shortcut=True,
        claude_binary_override=fake_claude,
    )
    report = real_verifier.verify(baseline_candidate)
    assert report.passed is True, report.summary
    check_names = {c.name for c in report.checks}
    assert {
        "codex_manifest_pairing",
        "codex_sdk_protocol_symbols",
        "codex_cli_and_config_smoke",
        "claude_manifest_integrity",
        "claude_cli_smoke",
        "claude_v3_settings_validation",
    }.issubset(check_names)

    # Publish baseline release via ComponentSyncEngine.
    fetcher = StaticUpstreamFetcher(baseline_candidate)
    engine = _make_engine(center_client, center_settings, key_material, fetcher, real_verifier)
    outcome_boot = engine.run_check_job(requested_by="bootstrap")
    assert outcome_boot.status == "SUCCEEDED"
    assert outcome_boot.release_id is not None

    live_json = center_settings.release_dir / "components.json"
    live_sig = center_settings.release_dir / "components.json.sig"
    hist_json = center_settings.release_dir / "history" / f"components-{outcome_boot.release_id}.json"
    hist_sig = hist_json.with_name(hist_json.name + ".sig")
    assert live_json.is_file() and live_sig.is_file()
    assert hist_json.is_file() and hist_sig.is_file()
    assert live_json.read_bytes() == hist_json.read_bytes()
    assert live_sig.read_bytes() == hist_sig.read_bytes()

    pub_key = serialization.load_pem_public_key(key_material.release_public.read_bytes())
    pub_key.verify(live_sig.read_bytes(), live_json.read_bytes())

    # Repeating check with same version returns NO_UPDATE without changing files.
    snap_before = live_json.read_bytes()
    outcome_noop = engine.run_check_job(requested_by="timer")
    assert outcome_noop.status == "NO_UPDATE"
    assert outcome_noop.release_id == outcome_boot.release_id
    assert live_json.read_bytes() == snap_before

    # Simulate a passing newer upstream release (0.175.0 / 2.1.340) -> auto-signs & archives.
    newer_candidate = make_component_candidate("0.175.0", "2.1.340")
    fetcher.candidate = newer_candidate
    engine.sandbox_verifier = StaticSandboxVerifier()
    outcome_new = engine.run_check_job(requested_by="timer")
    assert outcome_new.status == "SUCCEEDED"
    assert outcome_new.release_id != outcome_boot.release_id
    pub_key.verify(live_sig.read_bytes(), live_json.read_bytes())
    manifest = json.loads(live_json.read_text(encoding="utf-8"))
    assert manifest["codex"]["version"] == "0.175.0"
    assert manifest["claude"]["version"] == "2.1.340"

    login_and_get_csrf(center_client)
    status = center_client.get("/codex-deploy/api/components/status").json()
    assert status["current"]["codex_version"] == "0.175.0"
    assert status["current"]["claude_version"] == "2.1.340"
    assert status["current"]["signature_valid"] is True
    assert status["alert"] is None
    assert len(status["history"]) == 2


def test_path_b_breaking_codex_and_claude_blocked_with_red_alert_and_untouched_baseline(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    tmp_path: Path,
) -> None:
    """Path B: breaking Codex or Claude candidate is BLOCKED, baseline untouched, red alert shown."""
    # Establish initial stable baseline first.
    baseline = make_component_candidate(CODEX_BASELINE_VERSION, CLAUDE_BASELINE_VERSION)
    fetcher = StaticUpstreamFetcher(baseline)
    verifier = StaticSandboxVerifier()
    engine = _make_engine(center_client, center_settings, key_material, fetcher, verifier)
    first = engine.run_check_job(requested_by="bootstrap")
    assert first.status == "SUCCEEDED"

    live_json = center_settings.release_dir / "components.json"
    live_sig = center_settings.release_dir / "components.json.sig"
    baseline_json_bytes = live_json.read_bytes()
    baseline_sig_bytes = live_sig.read_bytes()

    # 1) Breaking Codex candidate (missing protocol symbols + embedded secret redacted).
    fetcher.candidate = make_component_candidate("0.175.0", CLAUDE_BASELINE_VERSION)
    verifier.report = VerificationReport(
        passed=False,
        checks=(
            VerificationCheck(
                "codex_sdk_protocol_symbols",
                False,
                "missing AsyncTurnHandle.steer (leak sk-blocked-demo-12345)",
                10,
            ),
            VerificationCheck("codex_cli_and_config_smoke", False, "config audit rejected unknown key", 12),
        ),
        summary="沙箱自检未通过：missing AsyncTurnHandle.steer (leak sk-blocked-demo-12345)",
    )
    blocked_codex = engine.run_check_job(requested_by="timer")
    assert blocked_codex.status == "BLOCKED"
    assert live_json.read_bytes() == baseline_json_bytes
    assert live_sig.read_bytes() == baseline_sig_bytes

    login_and_get_csrf(center_client)
    status = center_client.get("/codex-deploy/api/components/status").json()
    assert status["current"]["codex_version"] == CODEX_BASELINE_VERSION
    assert status["alert"] is not None
    assert status["alert"]["status"] == "BLOCKED"
    assert status["alert"]["candidate_codex_version"] == "0.175.0"
    assert "sk-blocked-demo-12345" not in status["alert"]["summary"]
    assert len(status["alert"]["checks"]) == 2

    # 2) Breaking Claude CLI binary: missing --autocompact & --forward-subagent-text flags.
    stripped_flags = tuple(
        f for f in CLAUDE_REQUIRED_HELP_FLAGS if f not in {"--autocompact", "--forward-subagent-text"}
    )
    broken_claude_bin = create_fake_claude_cli(
        tmp_path / "broken-claude",
        "2.2.0",
        flags=stripped_flags,
        name="broken-claude",
    )
    flag_check = verify_claude_cli_binary(broken_claude_bin, "2.2.0")
    assert flag_check.passed is False
    assert "--autocompact" in flag_check.detail
    assert "--forward-subagent-text" in flag_check.detail

    # 3) Breaking Claude CLI binary: SHA-256 mismatch.
    bad_sha_check = verify_claude_cli_binary(
        broken_claude_bin,
        "2.2.0",
        expected_sha256="0" * 64,
        expected_size=broken_claude_bin.stat().st_size,
    )
    assert bad_sha_check.passed is False
    assert "SHA-256" in bad_sha_check.detail

    # End-to-end blocking via IsolatedSandboxVerifier with broken Claude binary.
    fetcher.candidate = make_component_candidate(importlib_metadata.version("openai-codex"), "2.2.0")
    engine.sandbox_verifier = IsolatedSandboxVerifier(
        allow_local_codex_shortcut=True,
        claude_binary_override=broken_claude_bin,
    )
    blocked_claude = engine.run_check_job(requested_by="timer")
    assert blocked_claude.status == "BLOCKED"
    assert live_json.read_bytes() == baseline_json_bytes
    assert live_sig.read_bytes() == baseline_sig_bytes

    status2 = center_client.get("/codex-deploy/api/components/status").json()
    assert status2["alert"] is not None
    assert status2["alert"]["status"] == "BLOCKED"
    assert status2["alert"]["candidate_claude_version"] == "2.2.0"
    assert any(
        not c["passed"] and c["name"] == "claude_cli_smoke" for c in status2["alert"]["checks"]
    )


def test_path_c_private_key_isolation_rollback_and_tamper_rejection(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Path C: Web only enqueues + touches trigger; worker verifies & rolls back; tampering rejected."""
    r1_cand = make_component_candidate("0.173.0", "2.1.332")
    r2_cand = make_component_candidate("0.174.0", "2.1.340")
    fetcher = StaticUpstreamFetcher(r1_cand)
    engine = _make_engine(center_client, center_settings, key_material, fetcher, StaticSandboxVerifier())

    out1 = engine.run_check_job(requested_by="bootstrap")
    assert out1.status == "SUCCEEDED" and out1.release_id is not None
    r1_id = out1.release_id

    fetcher.candidate = r2_cand
    out2 = engine.run_check_job(requested_by="timer")
    assert out2.status == "SUCCEEDED" and out2.release_id is not None
    r2_id = out2.release_id

    live_json = center_settings.release_dir / "components.json"
    live_sig = center_settings.release_dir / "components.json.sig"
    r2_live_bytes = live_json.read_bytes()
    r2_sig_bytes = live_sig.read_bytes()

    # Settings must never expose release-private.pem to the web process.
    assert not hasattr(center_settings, "release_private_key_path")

    # Web side POST /api/components/check and /rollback must never load private key or mutate releases/.
    def forbid_private_key(_path: object) -> object:
        raise AssertionError("Web process must NEVER access release-private.pem")

    monkeypatch.setattr(cs_mod, "load_ed25519_private_key", forbid_private_key)

    csrf = login_and_get_csrf(center_client)
    headers = {"X-CSRF-Token": csrf}

    trigger = center_settings.trigger_path
    assert not trigger.exists()
    rb_resp = center_client.post(
        "/codex-deploy/api/components/rollback",
        json={"release_id": r1_id},
        headers=headers,
    )
    assert rb_resp.status_code == 200
    rb_job = rb_resp.json()["job"]
    assert rb_job["status"] == "PENDING"
    assert rb_job["action"] == "rollback"
    assert rb_job["target_release_id"] == r1_id
    assert trigger.is_file()
    assert json.loads(trigger.read_text(encoding="utf-8"))["job_id"] == rb_job["id"]
    # Live files are completely untouched until privileged worker runs.
    assert live_json.read_bytes() == r2_live_bytes
    assert live_sig.read_bytes() == r2_sig_bytes

    # Unknown release_id returns 404.
    assert (
        center_client.post(
            "/codex-deploy/api/components/rollback",
            json={"release_id": "nonexistent-release-id"},
            headers=headers,
        ).status_code
        == 404
    )

    # Restore load_ed25519_private_key for privileged worker and execute queued rollback job.
    monkeypatch.undo()
    outcomes = engine.process_pending_jobs()
    assert len(outcomes) == 1
    assert outcomes[0].status == "SUCCEEDED"
    assert outcomes[0].release_id == r1_id

    job_after = center_client.get(f"/codex-deploy/api/components/jobs/{rb_job['id']}").json()
    assert job_after["status"] == "SUCCEEDED"
    status_after = center_client.get("/codex-deploy/api/components/status").json()
    assert status_after["current"]["release_id"] == r1_id
    assert status_after["current"]["codex_version"] == "0.173.0"
    assert status_after["current"]["claude_version"] == "2.1.332"
    assert status_after["current"]["signature_valid"] is True

    r1_live_bytes = live_json.read_bytes()
    r1_sig_bytes = live_sig.read_bytes()

    # Tamper test 1: corrupt archived JSON of R2 -> rollback strictly rejected, R1 stays live.
    r2_archive_json = center_settings.release_dir / "history" / f"components-{r2_id}.json"
    r2_archive_sig = r2_archive_json.with_name(r2_archive_json.name + ".sig")
    orig_r2_json = r2_archive_json.read_bytes()
    orig_r2_sig = r2_archive_sig.read_bytes()

    r2_archive_json.write_bytes(orig_r2_json + b" ")
    tampered_json_out = engine.run_rollback_job(r2_id, requested_by="cli")
    assert tampered_json_out.status == "FAILED"
    assert "SHA-256" in (tampered_json_out.error or "")
    assert live_json.read_bytes() == r1_live_bytes
    assert live_sig.read_bytes() == r1_sig_bytes

    # Tamper test 2: restore JSON but corrupt archived signature of R2 -> rejected, R1 stays live.
    r2_archive_json.write_bytes(orig_r2_json)
    r2_archive_sig.write_bytes(bytes([orig_r2_sig[0] ^ 0xFF]) + orig_r2_sig[1:])
    tampered_sig_out = engine.run_rollback_job(r2_id, requested_by="cli")
    assert tampered_sig_out.status == "FAILED"
    assert "签名" in (tampered_sig_out.error or "")
    assert live_json.read_bytes() == r1_live_bytes
    assert live_sig.read_bytes() == r1_sig_bytes

    # Tamper test 3: corrupt live components.json.sig -> status raises SIGNATURE_INVALID alert.
    # First finish a clean check so latest_job isn't FAILED from tamper test 2.
    fetcher.candidate = r1_cand
    assert engine.run_check_job(requested_by="timer").status == "NO_UPDATE"
    live_sig.write_bytes(bytes([r1_sig_bytes[0] ^ 0xFF]) + r1_sig_bytes[1:])
    sig_status = center_client.get("/codex-deploy/api/components/status").json()
    assert sig_status["current"]["signature_valid"] is False
    assert sig_status["alert"] is not None
    assert sig_status["alert"]["status"] == "SIGNATURE_INVALID"
    assert hashlib.sha256(r1_live_bytes).hexdigest() == sig_status["current"]["manifest_sha256"]


def test_nginx_and_systemd_privilege_isolation_static_regression() -> None:
    """Static regression checks for Nginx static releases serving and systemd unit isolation."""
    nginx_conf = (ROOT / "deployment-center" / "nginx-location.conf").read_text(encoding="utf-8")
    match = re.search(
        r"location\s+\^~\s+/codex-deploy/releases/\s*\{(?P<body>.*?)\n\}",
        nginx_conf,
        flags=re.DOTALL,
    )
    assert match is not None, "/codex-deploy/releases/ location block missing"
    releases_block = match.group("body")
    assert "alias /opt/codex-deploy/releases/;" in releases_block
    assert "sendfile on;" in releases_block
    assert "autoindex off;" in releases_block
    assert "proxy_pass" not in releases_block

    systemd_dir = ROOT / "deployment-center" / "systemd"
    expected_units = (
        "codex-deploy.service",
        "codex-deploy-component-sync.service",
        "codex-deploy-component-scheduled.service",
        "codex-deploy-component-sync.timer",
        "codex-deploy-component-sync.path",
    )
    for unit_name in expected_units:
        assert (systemd_dir / unit_name).is_file(), f"missing systemd unit: {unit_name}"

    web_unit = (systemd_dir / "codex-deploy.service").read_text(encoding="utf-8")
    root_unit_path = ROOT / "deployment-center" / "codex-deploy.service"
    assert not root_unit_path.exists(), "duplicate root deployment-center/codex-deploy.service must be removed"

    assert "User=codex-deploy" in web_unit
    assert "ProtectSystem=strict" in web_unit
    assert "UMask=0007" in web_unit
    assert "InaccessiblePaths=/opt/codex-deploy/keys/release-private.pem" in web_unit
    rw_line = next((line for line in web_unit.splitlines() if line.startswith("ReadWritePaths=")), "")
    assert "/opt/codex-deploy/data" in rw_line
    assert "/opt/codex-deploy/releases" not in rw_line

    sync_unit = (systemd_dir / "codex-deploy-component-sync.service").read_text(encoding="utf-8")
    assert "Type=oneshot" in sync_unit
    assert "release-private.pem" in sync_unit
    assert "/opt/codex-deploy/releases" in sync_unit
    assert "component_sync_cli.py sync --no-empty-check\n" in sync_unit

    path_unit = (systemd_dir / "codex-deploy-component-sync.path").read_text(encoding="utf-8")
    assert "PathModified=/opt/codex-deploy/data/component-sync.trigger" in path_unit
    assert "Unit=codex-deploy-component-sync.service" in path_unit

    timer_unit = (systemd_dir / "codex-deploy-component-sync.timer").read_text(encoding="utf-8")
    assert "OnCalendar=" in timer_unit
    assert "Unit=codex-deploy-component-scheduled.service\n" in timer_unit
    assert "Unit=codex-deploy-component-sync.service" not in timer_unit
    scheduled = (systemd_dir / "codex-deploy-component-scheduled.service").read_text(encoding="utf-8")
    assert "RefuseManualStart=yes" in scheduled and "[Install]" not in scheduled
    for condition in ("is-enabled", "is-active"):
        assert f"ExecCondition=/usr/bin/systemctl --quiet {condition} codex-deploy-component-sync.timer\n" in scheduled
    assert "component_sync_cli.py scheduled\n" in scheduled
    for unit in (sync_unit, scheduled):
        assert unit.count("ExecStart=") == 1
    assert "scheduled" not in path_unit and "scheduled" not in sync_unit


def _whl_entry(filename: str, seed: str, *, yanked: bool = False, packagetype: str = "bdist_wheel") -> dict[str, Any]:
    return {
        "filename": filename,
        "packagetype": packagetype,
        "yanked": yanked,
        "url": f"https://files.pythonhosted.org/packages/{filename}",
        "digests": {"sha256": hashlib.sha256(seed.encode()).hexdigest()},
        "size": 123456,
    }


def test_http_upstream_fetcher_skips_musllinux_yanked_prerelease_and_validates_claude() -> None:
    """Blocker #2: HttpUpstreamFetcher must skip musllinux/yanked/prerelease and validate Claude manifests."""
    claude_x64_sha = hashlib.sha256(b"claude-x64-2.1.340").hexdigest()
    claude_arm_sha = hashlib.sha256(b"claude-arm-2.1.340").hexdigest()

    def happy_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/pypi/openai-codex/json"):
            return httpx.Response(
                200,
                json={
                    "releases": {
                        "0.176.0rc1": [_whl_entry("openai_codex-0.176.0rc1-py3-none-any.whl", "rc1")],
                        "0.175.0": [_whl_entry("openai_codex-0.175.0-py3-none-any.whl", "yanked", yanked=True)],
                        "0.174.9": [_whl_entry("openai_codex-0.174.9-py3-none-any.whl", "sdk-1749")],
                        "0.174.8": [_whl_entry("openai_codex-0.174.8-py3-none-any.whl", "sdk-1748")],
                        "0.174.7": [_whl_entry("openai_codex-0.174.7-py3-none-any.whl", "sdk-1747")],
                        "0.174.0": [_whl_entry("openai_codex-0.174.0-py3-none-any.whl", "sdk-1740")],
                    }
                },
            )
        if url.endswith("/pypi/openai-codex/0.174.0/json"):
            return httpx.Response(
                200,
                json={"urls": [_whl_entry("openai_codex-0.174.0-py3-none-any.whl", "sdk-1740")]},
            )
        if url.endswith("/pypi/openai-codex-cli-bin/0.174.9/json"):
            # Only musllinux wheels -> MUST be skipped!
            return httpx.Response(
                200,
                json={
                    "urls": [
                        _whl_entry("openai_codex_cli_bin-0.174.9-py3-none-musllinux_1_2_x86_64.whl", "musl-x64"),
                        _whl_entry("openai_codex_cli_bin-0.174.9-py3-none-musllinux_1_2_aarch64.whl", "musl-arm"),
                    ]
                },
            )
        if url.endswith("/pypi/openai-codex-cli-bin/0.174.8/json"):
            # Missing aarch64 -> MUST be skipped!
            return httpx.Response(
                200,
                json={
                    "urls": [
                        _whl_entry("openai_codex_cli_bin-0.174.8-py3-none-manylinux_2_17_x86_64.whl", "only-x64"),
                    ]
                },
            )
        if url.endswith("/pypi/openai-codex-cli-bin/0.174.7/json"):
            # 404 -> MUST fall back cleanly!
            return httpx.Response(404)
        if url.endswith("/pypi/openai-codex-cli-bin/0.174.0/json"):
            # musllinux listed BEFORE manylinux -> MUST skip musllinux and select manylinux!
            return httpx.Response(
                200,
                json={
                    "urls": [
                        _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-musllinux_1_2_x86_64.whl", "bad-musl-x64"),
                        _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-musllinux_1_2_aarch64.whl", "bad-musl-arm"),
                        _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-manylinux_2_17_x86_64.whl", "good-many-x64"),
                        _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-manylinux_2_17_aarch64.whl", "good-many-arm"),
                    ]
                },
            )
        if url.endswith("/claude-code-releases/stable"):
            return httpx.Response(200, text="2.1.340\n")
        if url.endswith("/claude-code-releases/2.1.340/manifest.json"):
            return httpx.Response(
                200,
                json={
                    "platforms": {
                        "linux-x64": {"checksum": claude_x64_sha, "size": 9001},
                        "linux-arm64": {"checksum": claude_arm_sha, "size": 9002},
                    }
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(happy_handler)) as mock_client:
        fetcher = HttpUpstreamFetcher(client=mock_client)
        cand = fetcher.fetch_latest()
        assert cand.codex.version == "0.174.0"
        assert "manylinux" in cand.codex.cli_wheels["x86_64"].filename
        assert "musllinux" not in cand.codex.cli_wheels["x86_64"].filename
        assert "manylinux" in cand.codex.cli_wheels["aarch64"].filename
        assert "musllinux" not in cand.codex.cli_wheels["aarch64"].filename
        assert cand.claude.version == "2.1.340"
        assert cand.claude.assets["linux-x64"].sha256 == claude_x64_sha
        assert cand.claude.assets["linux-arm64"].sha256 == claude_arm_sha

        # Pinned version works and marks source="pinned".
        pinned = fetcher.fetch_latest(codex_version="0.174.0", claude_version="2.1.340")
        assert pinned.source == "pinned"
        assert pinned.codex.version == "0.174.0"

        # Invalid pinned semver raises RuntimeError.
        with pytest.raises(RuntimeError, match="invalid Codex version"):
            fetcher.fetch_latest(codex_version="not-semver")

    # Claude error cases: bad version, bad checksum, missing linux-arm64.
    def make_claude_error_client(stable_text: str, manifest_payload: dict[str, Any]) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/pypi/openai-codex/0.174.0/json"):
                return httpx.Response(
                    200,
                    json={"urls": [_whl_entry("openai_codex-0.174.0-py3-none-any.whl", "sdk-1740")]},
                )
            if url.endswith("/pypi/openai-codex-cli-bin/0.174.0/json"):
                return httpx.Response(
                    200,
                    json={
                        "urls": [
                            _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-manylinux_2_17_x86_64.whl", "x64"),
                            _whl_entry("openai_codex_cli_bin-0.174.0-py3-none-manylinux_2_17_aarch64.whl", "arm"),
                        ]
                    },
                )
            if url.endswith("/claude-code-releases/stable"):
                return httpx.Response(200, text=stable_text)
            if url.endswith("/manifest.json"):
                return httpx.Response(200, json=manifest_payload)
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(handler))

    with (
        make_claude_error_client("bad-ver", {}) as bad_ver_client,
        pytest.raises(RuntimeError, match="invalid Claude stable version"),
    ):
        HttpUpstreamFetcher(client=bad_ver_client).fetch_latest(codex_version="0.174.0")

    with (
        make_claude_error_client(
            "2.1.340",
            {
                "platforms": {
                    "linux-x64": {"checksum": "not-64-hex", "size": 100},
                    "linux-arm64": {"checksum": claude_arm_sha, "size": 100},
                }
            },
        ) as bad_sha_client,
        pytest.raises(RuntimeError, match="invalid checksum or size"),
    ):
        HttpUpstreamFetcher(client=bad_sha_client).fetch_latest(codex_version="0.174.0")

    with (
        make_claude_error_client(
            "2.1.340",
            {"platforms": {"linux-x64": {"checksum": claude_x64_sha, "size": 100}}},
        ) as missing_arm_client,
        pytest.raises(RuntimeError, match="missing platform linux-arm64"),
    ):
        HttpUpstreamFetcher(client=missing_arm_client).fetch_latest(codex_version="0.174.0")


def test_ensure_public_dir_sets_0755_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blocker #3: _ensure_public_dir creates directory and enforces 0o755 on POSIX."""
    target = tmp_path / "public-releases" / "history"
    chmod_calls: list[tuple[str, int]] = []

    monkeypatch.setattr(
        cs_signing,
        "os",
        OsProxy(name="posix", chmod=lambda path, mode: chmod_calls.append((str(path), mode))),
    )

    _ensure_public_dir(target)
    assert target.is_dir()
    assert chmod_calls == [(str(target), 0o755)]


def test_signature_invalid_alert_takes_priority_over_blocked_job(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
) -> None:
    """Major #8: SIGNATURE_INVALID must outrank latest BLOCKED job in GET /api/components/status."""
    baseline = make_component_candidate(CODEX_BASELINE_VERSION, CLAUDE_BASELINE_VERSION)
    fetcher = StaticUpstreamFetcher(baseline)
    verifier = StaticSandboxVerifier()
    engine = _make_engine(center_client, center_settings, key_material, fetcher, verifier)
    assert engine.run_check_job(requested_by="bootstrap").status == "SUCCEEDED"

    # Trigger a BLOCKED check so latest_job.status == "BLOCKED".
    fetcher.candidate = make_component_candidate("0.176.0", CLAUDE_BASELINE_VERSION)
    verifier.report = VerificationReport(
        passed=False,
        checks=(VerificationCheck("codex_sdk_protocol_symbols", False, "missing symbol", 5),),
        summary="sandbox blocked",
    )
    assert engine.run_check_job(requested_by="timer").status == "BLOCKED"

    # Simultaneously corrupt live components.json.sig.
    sig_path = center_settings.release_dir / "components.json.sig"
    raw_sig = sig_path.read_bytes()
    sig_path.write_bytes(bytes([raw_sig[0] ^ 0xFF]) + raw_sig[1:])

    login_and_get_csrf(center_client)
    status = center_client.get("/codex-deploy/api/components/status").json()
    assert status["latest_job"]["status"] == "BLOCKED"
    assert status["alert"] is not None
    assert status["alert"]["status"] == "SIGNATURE_INVALID"
    assert status["alert"]["level"] == "error"


def test_no_update_short_circuits_sandbox_only_when_all_sha256_match(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
) -> None:
    """Minor #2: matching versions + all SHA-256 skips sandbox; force=True or SHA drift runs sandbox."""
    cand = make_component_candidate(CODEX_BASELINE_VERSION, CLAUDE_BASELINE_VERSION)
    fetcher = StaticUpstreamFetcher(cand)
    verifier = StaticSandboxVerifier()
    engine = _make_engine(center_client, center_settings, key_material, fetcher, verifier)

    first = engine.run_check_job(requested_by="bootstrap")
    assert first.status == "SUCCEEDED"
    verifier.calls.clear()

    # Identical versions + all platform SHA-256s -> NO_UPDATE with ZERO sandbox calls!
    noop = engine.run_check_job(requested_by="timer", force=False)
    assert noop.status == "NO_UPDATE"
    assert len(verifier.calls) == 0

    # force=True bypasses short-circuit and runs sandbox.
    forced = engine.run_check_job(requested_by="cli", force=True)
    assert forced.status == "SUCCEEDED"
    assert len(verifier.calls) == 1

    # Single-platform SHA-256 change with identical version MUST run sandbox & republish.
    mutated = make_component_candidate(
        CODEX_BASELINE_VERSION,
        CLAUDE_BASELINE_VERSION,
        claude_sha_x64=hashlib.sha256(b"rebuilt-claude-binary").hexdigest(),
    )
    fetcher.candidate = mutated
    rebuilt = engine.run_check_job(requested_by="timer", force=False)
    assert rebuilt.status == "SUCCEEDED"
    assert len(verifier.calls) == 2


def test_component_sync_error_paths_and_download_verification(
    center_client: TestClient,
    center_settings: Settings,
    key_material: KeyMaterial,
    tmp_path: Path,
) -> None:
    """Cover history route, 404 job, fetch/verifier exceptions, and verified artifact download."""
    login_and_get_csrf(center_client)
    assert center_client.get("/codex-deploy/api/components/history").status_code == 200
    assert center_client.get("/codex-deploy/api/components/jobs/no-such-job").status_code == 404

    class FailingFetcher:
        def fetch_latest(
            self,
            *,
            codex_version: str | None = None,
            claude_version: str | None = None,
        ) -> Any:
            raise RuntimeError("pypi unreachable with sk-fetch-secret-12345")

    engine_fail_fetch = ComponentSyncEngine(
        db=center_client.app.state.db,
        release_dir=center_settings.release_dir,
        private_key_path=key_material.release_private,
        public_key_path=key_material.release_public,
        upstream_fetcher=FailingFetcher(),
        sandbox_verifier=StaticSandboxVerifier(),
    )
    fetch_out = engine_fail_fetch.run_check_job(requested_by="timer")
    assert fetch_out.status == "FAILED"
    assert "sk-fetch-secret-12345" not in (fetch_out.error or "")

    class CrashingVerifier:
        def verify(self, candidate: Any) -> VerificationReport:
            raise RuntimeError("sandbox crashed")

    engine_crash_verify = ComponentSyncEngine(
        db=center_client.app.state.db,
        release_dir=center_settings.release_dir,
        private_key_path=key_material.release_private,
        public_key_path=key_material.release_public,
        upstream_fetcher=StaticUpstreamFetcher(make_component_candidate()),
        sandbox_verifier=CrashingVerifier(),
    )
    crash_out = engine_crash_verify.run_check_job(requested_by="timer")
    assert crash_out.status == "BLOCKED"

    # IsolatedSandboxVerifier._download_verified positive + SHA/size mismatch checks.
    payload = b"verified-binary-bytes"
    expected_sha = hashlib.sha256(payload).hexdigest()

    def dl_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    with httpx.Client(transport=httpx.MockTransport(dl_handler)) as dl_client:
        verifier = IsolatedSandboxVerifier(claude_download_client=dl_client)
        ok_target = tmp_path / "dl-ok"
        verifier._download_verified("https://downloads.claude.ai/claude-code-releases/2.1.332/linux-x64/claude", ok_target, expected_sha, len(payload))
        assert ok_target.read_bytes() == payload

        with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
            verifier._download_verified("https://downloads.claude.ai/claude-code-releases/2.1.332/linux-x64/claude", tmp_path / "dl-bad-sha", "0" * 64, len(payload))

        with pytest.raises(RuntimeError, match="size mismatch"):
            verifier._download_verified(
                "https://downloads.claude.ai/claude-code-releases/2.1.332/linux-x64/claude",
                tmp_path / "dl-bad-size",
                expected_sha,
                len(payload) + 10,
            )
