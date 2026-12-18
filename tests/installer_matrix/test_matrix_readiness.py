"""Check the disposable guest's exact readiness loop with fake time and no connections."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).with_name("run_scenario.sh").read_text("utf-8")
HEALTHY = {
    "version": "3.2.0",
    "gateway": "ok",
    "db": True,
    "engines": {"codex": {"healthy": True}, "claude": {"healthy": True}},
}


@pytest.fixture
def readiness_code() -> dict[str, Any]:
    source = SCRIPT.split("wait_gateway_ready() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    scope: dict[str, Any] = {"__name__": "readiness_test"}
    exec(compile(source, "run_scenario.sh:wait_gateway_ready", "exec"), scope)
    return scope


def test_post_install_guard_waits_for_the_host_commit(readiness_code: dict[str, Any]) -> None:
    ready = readiness_code["readiness"]
    proposed = dict(HEALTHY, version="4.0.0", activation_pending=True)
    assert ready(proposed, "4.0.0", "dual") is not None
    assert ready(dict(proposed, activation_pending=False), "4.0.0", "dual") is None
    assert ready(HEALTHY, "3.2.0", "dual") is None


class FakeClock:
    now = 0.0

    def sleep(self, seconds: float) -> None:
        assert 0 <= seconds <= 1
        self.now += seconds


def test_slow_recovery_retries_until_the_old_version_and_both_engines_are_ready(
    readiness_code: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()

    def delayed(remaining: float) -> dict[str, Any]:
        assert remaining == 90 - clock.now
        if clock.now < 12:
            raise subprocess.CalledProcessError(7, "curl")
        if clock.now < 20:
            raise ValueError("invalid JSON with sensitive detail")
        if clock.now < 23:
            return dict(HEALTHY, version="4.0.0")
        if clock.now < 26:
            return dict(HEALTHY, db=False)
        if clock.now < 30:
            return dict(HEALTHY, engines={"codex": {"healthy": True}})
        if clock.now < 32:
            return dict(HEALTHY, engines={"codex": {"healthy": True}, "claude": {"healthy": False}})
        return HEALTHY

    readiness_code["wait_ready"]("3.2.0", "dual", delayed, lambda: clock.now, clock.sleep)
    assert clock.now == 32
    assert "33 attempts, version=3.2.0, engines=dual" in capsys.readouterr().out


@pytest.mark.parametrize(("response", "reason"), [
    (None, "invalid response"),
    (dict(HEALTHY, version="sensitive-value"), "version=invalid"),
    (dict(HEALTHY, version="4.0.0"), "version=4.0.0"),
    (dict(HEALTHY, gateway="degraded"), "gateway not ready"),
    (dict(HEALTHY, db=1), "database not ready"),
    (dict(HEALTHY, engines={}), "engine set mismatch"),
    (dict(HEALTHY, engines={"codex": {"healthy": True}, "claude": {"healthy": 1}}), "claude not ready"),
])
def test_unready_service_times_out_with_only_safe_diagnostics(
    readiness_code: dict[str, Any], response: Any, reason: str
) -> None:
    clock = FakeClock()
    with pytest.raises(SystemExit) as exc:
        readiness_code["wait_ready"]("3.2.0", "dual", lambda _: response, lambda: clock.now, clock.sleep)
    assert clock.now == 90
    summary = str(exc.value)
    assert "90s" in summary and "expected=3.2.0" in summary and reason in summary
    assert "sensitive-value" not in summary and "healthy" not in summary


def test_only_the_241_fixture_omits_engine_health(readiness_code: dict[str, Any]) -> None:
    check = readiness_code["readiness"]
    assert check({"version": "2.4.1", "gateway": "ok", "db": True}, "2.4.1", "legacy") is None
    assert check({"version": "2.4.1", "gateway": "ok"}, "2.4.1", "legacy") == "database not ready"
    assert check(dict(HEALTHY, engines={}), "3.2.0", "legacy") == "engine set mismatch"
    codex = dict(HEALTHY, version="4.0.0", engines={"codex": {"healthy": True}})
    assert check(codex, "4.0.0", "codex") is None
    assert check(codex, "4.0.0", "dual") == "engine set mismatch"
    assert check(dict(HEALTHY, version="4.0.0"), "4.0.0", "codex") == "engine set mismatch"


def test_matrix_takes_diagnostics_before_stopping_and_checks_legacy_boot() -> None:
    assert SCRIPT.index("systemd state before cleanup") < SCRIPT.index("systemctl stop codex-tg.service")
    assert 'systemctl is-active --quiet codex-tg.service || fail "Gateway inactive after readiness' in SCRIPT
    assert "systemctl restart codex-tg.service\n    assert_legacy_health 3.2.0" in SCRIPT
    assert "assert_legacy_health 2.4.1" in SCRIPT.split("run_scenario_b() {", 1)[1].split("run_scenario_c() {", 1)[0]
    scenario_d = SCRIPT.split("run_scenario_d() {", 1)[1].split("run_scenario_e() {", 1)[0]
    assert scenario_d.count('assert_health "${CANDIDATE}"') == 4
    assert scenario_d.index("MATRIX_NEW_RELEASE_READY") < scenario_d.index("MATRIX_REJECT_AFTER_SWITCH") < scenario_d.index("MATRIX_OLD_RELEASE_READY")


def test_real_g_rotates_after_first_health_and_verifies_restart_before_rollback_baseline() -> None:
    assert 'export MATRIX_SCENARIO="$SCENARIO"' in SCRIPT
    g = SCRIPT.split("run_scenario_g() {", 1)[1].split("\n}", 1)[0]
    first = g.index('assert_health "$CANDIDATE" codex')
    snapshot = g.index("snapshot_hashes /tmp/g-before.json")
    block = [line.strip() for line in g[first:snapshot].splitlines()]
    assert block[:8] == [
        'assert_health "$CANDIDATE" codex', 'if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then',
        'systemctl stop codex-tg.service', 'python3 -I -B /matrix-bin/check_local_binding.py',
        'systemctl start codex-tg.service', 'assert_health "$CANDIDATE" codex',
        'python3 -I -B /matrix-bin/check_local_binding.py --verify-restart', 'fi',
    ]
    assert SCRIPT.count('/matrix-bin/check_local_binding.py') == 2
    assert snapshot < g.index('upgrade --manifest') < g.index('rollback --accept-rollback')
    assert 'verify_hashes /tmp/g-before.json' in g.split('rollback --accept-rollback')[1]


def test_failure_diagnostics_keep_reason_and_hide_fixture_secrets() -> None:
    import re

    code = SCRIPT.split("diagnostic_tail() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    scope: dict[str, Any] = {"re": re}
    exec(code[code.index("pattern = "):code.index("for raw in lines:")], scope)
    assert 'diagnostic_tail /opt/codex-tg/data/update-status.json' in SCRIPT
    assert not scope['pattern'].search('MATRIX_REJECT_AFTER_SWITCH (exit 1)')
    for marker in ('matrix-synthetic-official', 'matrix-rebound-synthetic-only', 'matrix-install-secret-abc',
                   'private-legacy-canary', 'Bearer abc', 'sk-' + 'x' * 22, f'{123456789}:' + 'x' * 32):
        assert scope['pattern'].search('failure: ' + marker)
