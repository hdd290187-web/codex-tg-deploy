#!/usr/bin/env bash
set -Eeuo pipefail

SCENARIO="${1:-}"
if [ -z "$SCENARIO" ]; then
    printf 'Usage: %s <A|B|C|D>\n' "$0" >&2
    exit 2
fi

CENTER_HOST="127.0.0.1"
CENTER_PORT="${MATRIX_CENTER_PORT:-18080}"
CENTER_URL="http://${CENTER_HOST}:${CENTER_PORT}"
STATE_DIR="/tmp/matrix-center-state"
MOCK_CENTER_PID=""
LAST_DEPLOY_ID=""
LAST_CLAIM_TOKEN=""
LAST_INSTALL_URL=""

log() {
    printf '[scenario %s] %s\n' "$SCENARIO" "$*"
}

fail() {
    printf '[scenario %s] FAIL: %s\n' "$SCENARIO" "$*" >&2
    exit 1
}

cleanup() {
    local code=$?
    set +e
    if [ "$code" -ne 0 ]; then
        printf '\n===== DIAGNOSTICS (scenario %s exited %s) =====\n' "$SCENARIO" "$code" >&2
        if [ -f /run/fake-systemd/codex-tg.service.log ]; then
            printf -- '--- codex-tg.service.log (tail) ---\n' >&2
            tail -n 60 /run/fake-systemd/codex-tg.service.log >&2 || true
        fi
        if [ -f /tmp/mock-center.log ]; then
            printf -- '--- mock-center.log (tail) ---\n' >&2
            tail -n 40 /tmp/mock-center.log >&2 || true
        fi
        if [ -f /opt/codex-tg/data/update-status.json ]; then
            printf -- '--- update-status.json ---\n' >&2
            cat /opt/codex-tg/data/update-status.json >&2 || true
            printf '\n' >&2
        fi
        local extra_log
        for extra_log in /tmp/scenario-c4a.log /tmp/scenario-c4b.log /tmp/scenario-d1.log /tmp/scenario-d2.log; do
            if [ -f "$extra_log" ]; then
                printf -- '--- %s (tail) ---\n' "$extra_log" >&2
                tail -n 40 "$extra_log" >&2 || true
            fi
        done
    fi
    if command -v systemctl >/dev/null 2>&1; then
        systemctl stop codex-tg.service >/dev/null 2>&1 || true
        systemctl stop codex-tg-proxy.service >/dev/null 2>&1 || true
    fi
    if [ -n "$MOCK_CENTER_PID" ] && kill -0 "$MOCK_CENTER_PID" 2>/dev/null; then
        kill -TERM "$MOCK_CENTER_PID" 2>/dev/null || true
        wait "$MOCK_CENTER_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT

setup_environment() {
    export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    install -d -m 0755 /usr/local/bin /etc/systemd/system "$STATE_DIR"
    install -m 0755 /matrix-bin/fake-systemctl /usr/local/bin/systemctl
    local resolved_systemctl
    resolved_systemctl=$(command -v systemctl)
    [ "$resolved_systemctl" = "/usr/local/bin/systemctl" ] || fail "systemctl resolved to $resolved_systemctl"

    local comp_source="upstream"
    if [ "$SCENARIO" != "A" ] && [ "${MATRIX_DIRECT_UPSTREAM:-0}" != "1" ] \
        && [ -f /matrix-data/releases/components-cached.json ]; then
        comp_source="cache"
    fi
    log "Starting mock_center.py (port=$CENTER_PORT component_source=$comp_source)"

    local center_args=(
        /matrix-bin/mock_center.py
        --host "$CENTER_HOST"
        --port "$CENTER_PORT"
        --installer /matrix-src/install.sh
        --releases-dir /matrix-data/releases
        --fixtures-dir /matrix-data/fixtures
        --state-dir "$STATE_DIR"
        --initial-version 3.0.0
        --component-source "$comp_source"
    )
    if [ -d /matrix-data/cache ]; then
        center_args+=(--cache-dir /matrix-data/cache)
    fi

    python3 "${center_args[@]}" >/tmp/mock-center.log 2>&1 &
    MOCK_CENTER_PID=$!

    local i=0
    while [ "$i" -lt 50 ]; do
        if curl -fsS "${CENTER_URL}/_matrix/health" >/dev/null 2>&1; then
            break
        fi
        sleep 0.2
        i=$((i + 1))
    done
    curl -fsS "${CENTER_URL}/_matrix/health" >/dev/null 2>&1 || fail "mock_center.py failed to start"

    export CODEX_TG_TELEGRAM_API_BASE="$CENTER_URL"
    if [ "$SCENARIO" = "A" ]; then
        unset CODEX_TG_ALLOW_INSECURE_TEST_URLS || true
        export CODEX_TG_SKIP_APT=0
    else
        export CODEX_TG_ALLOW_INSECURE_TEST_URLS=1
        export CODEX_TG_SKIP_APT=1
    fi
}

set_center_control() {
    local active_version="$1" tamper_mode="$2"
    local payload
    payload=$(python3 - "$active_version" "$tamper_mode" <<'PY'
import json, sys
print(json.dumps({"active_version": sys.argv[1], "tamper_mode": sys.argv[2]}))
PY
    )
    curl -fsS --request POST -H 'Content-Type: application/json' \
        -d "$payload" "${CENTER_URL}/_matrix/control" >/dev/null
}

create_deployment() {
    local version="$1"
    local resp
    resp=$(curl -fsS --request POST -H 'Content-Type: application/json' \
        -d "{\"version\":\"${version}\"}" "${CENTER_URL}/_matrix/deployments")
    local exports
    exports=$(PAYLOAD="$resp" python3 - <<'PY'
import json, os, shlex
data = json.loads(os.environ["PAYLOAD"])
print("LAST_DEPLOY_ID=" + shlex.quote(str(data["deployment_id"])))
print("LAST_CLAIM_TOKEN=" + shlex.quote(str(data["claim_token"])))
print("LAST_INSTALL_URL=" + shlex.quote(str(data["install_url"])))
PY
    )
    eval "$exports"
}

assert_health() {
    local expected_version="$1"
    local body
    body=$(curl -fsS --noproxy '*' "http://127.0.0.1:17654/health")
    PAYLOAD="$body" python3 - "$expected_version" <<'PY'
import json, os, sys
expected = sys.argv[1]
data = json.loads(os.environ["PAYLOAD"])
assert data.get("gateway") == "ok", f"unexpected gateway status: {data}"
assert data.get("db") is True, f"db not healthy: {data}"
assert str(data.get("version")) == expected, f"version mismatch: {data.get('version')} != {expected}"
engines = data.get("engines")
assert isinstance(engines, dict), f"missing engines map: {data}"
for name in ("codex", "claude"):
    entry = engines.get(name)
    assert isinstance(entry, dict) and entry.get("healthy") is True, f"engine {name} unhealthy: {entry}"
PY
    log "Health check verified (version=$expected_version, gateway=ok, db=true, codex=healthy, claude=healthy)"
}

assert_config_audit_normal() {
    PYTHONPATH=/opt/codex-tg/current /opt/codex-tg/current/.venv/bin/python - <<'PY'
from pathlib import Path
from codex_cli_bin import bundled_codex_path
from codex_tg.config_audit import audit_claude, audit_codex

codex_res = audit_codex(Path("/root/.codex/config.toml"), runtime=str(bundled_codex_path()))
assert codex_res.state == "正常", f"audit_codex failed: {codex_res}"

claude_res = audit_claude(
    Path("/opt/codex-tg/data/claude/settings.json"),
    command="/opt/codex-tg/claude/current",
)
assert claude_res.state == "正常", f"audit_claude failed: {claude_res}"
print(f"audit_codex={codex_res.state}; audit_claude={claude_res.state}")
PY
    log "config_audit verified (audit_codex=正常, audit_claude=正常)"
}

run_real_selftest() {
    local output
    output=$(env -u CODEX_TG_FORCE_SELFTEST_FAIL \
        python3 - <<'PY'
import os, pathlib, shlex, subprocess, sys
env = dict(os.environ)
env.pop("CODEX_TG_FORCE_SELFTEST_FAIL", None)
for raw in pathlib.Path("/etc/codex-tg.env").read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    parts = shlex.split(value)
    env[key.strip()] = parts[0] if parts else ""
env["CODEX_HOME"] = "/root/.codex"
proc = subprocess.run(
    ["/opt/codex-tg/current/.venv/bin/python", "/opt/codex-tg/current/bin/codex-tg-selftest"],
    env=env,
    capture_output=True,
    text=True,
    timeout=180,
)
sys.stdout.write(proc.stdout)
sys.stderr.write(proc.stderr)
raise SystemExit(proc.returncode)
PY
    )
    printf '%s\n' "$output" | grep -q 'CODEX_TG_SELFTEST_OK' || fail "codex-tg-selftest missing CODEX_TG_SELFTEST_OK"
    log "Real codex-tg-selftest passed (Telegram enabled)"
}

assert_env_file_clean() {
    [ -f /etc/codex-tg.env ] || fail "/etc/codex-tg.env missing"
    local mode
    mode=$(stat -c %a /etc/codex-tg.env)
    [ "$mode" = "600" ] || fail "/etc/codex-tg.env mode expected 600, got $mode"
    if grep -Eiq '^(HTTP_PROXY|HTTPS_PROXY|ALL_PROXY)=' /etc/codex-tg.env; then
        fail "/etc/codex-tg.env contains proxy variables"
    fi
}

assert_no_secrets_leaked() {
    local deploy_id="$1" claim_token="$2"
    shift 2
    local dep_json
    dep_json=$(curl -fsS "${CENTER_URL}/_matrix/deployments/${deploy_id}")
    local health_json=""
    health_json=$(curl -fsS --noproxy '*' "http://127.0.0.1:17654/health" 2>/dev/null || true)

    DEP_JSON="$dep_json" HEALTH_JSON="$health_json" CLAIM_TOKEN="$claim_token" python3 - "$@" <<'PY'
import json, os, pathlib, sys

meta = json.loads(pathlib.Path("/matrix-data/fixtures/metadata.json").read_text(encoding="utf-8"))
dep = json.loads(os.environ["DEP_JSON"])
secrets = [
    str(meta.get("telegram_bot_token", "")),
    str(dep.get("installation_token") or ""),
    str(os.environ.get("CLAIM_TOKEN") or ""),
]
secrets = [s for s in secrets if len(s) >= 8]
assert secrets, "expected non-empty secrets list"

targets = []
for arg in sys.argv[1:]:
    p = pathlib.Path(arg)
    if p.is_file():
        targets.append((str(p), p.read_text(encoding="utf-8", errors="replace")))

log_dir = pathlib.Path("/opt/codex-tg/logs")
if log_dir.is_dir():
    for log_file in sorted(log_dir.rglob("*")):
        if log_file.is_file():
            targets.append((str(log_file), log_file.read_text(encoding="utf-8", errors="replace")))

service_log = pathlib.Path("/run/fake-systemd/codex-tg.service.log")
if service_log.is_file():
    targets.append((str(service_log), service_log.read_text(encoding="utf-8", errors="replace")))

health_text = os.environ.get("HEALTH_JSON", "")
if health_text:
    targets.append(("/health", health_text))

for label, content in targets:
    for secret in secrets:
        assert secret not in content, f"secret leaked in {label}"
PY
    log "Zero secret leakage verified across installer output, /opt/codex-tg/logs/*, service log, and /health"
}

snapshot_hashes() {
    local manifest_file="$1"
    shift
    python3 - "$manifest_file" "$@" <<'PY'
import hashlib, json, pathlib, sys

out_path = pathlib.Path(sys.argv[1])
records = {}
for raw_path in sys.argv[2:]:
    p = pathlib.Path(raw_path)
    assert p.exists(), f"snapshot path missing: {p}"
    records[raw_path] = hashlib.sha256(p.read_bytes()).hexdigest()
out_path.write_text(json.dumps(records, sort_keys=True, indent=2) + "\n", encoding="utf-8")
PY
}

verify_hashes() {
    local manifest_file="$1"
    python3 - "$manifest_file" <<'PY'
import hashlib, json, pathlib, sys

expected = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
for raw_path, want in expected.items():
    p = pathlib.Path(raw_path)
    assert p.exists(), f"expected preserved file missing: {p}"
    got = hashlib.sha256(p.read_bytes()).hexdigest()
    assert got == want, f"SHA-256 mismatch for {p}: {got} != {want}"
PY
}

install_from_center() {
    local version="$1" log_file="$2"
    create_deployment "$version"
    local script_file="/tmp/install-${LAST_DEPLOY_ID}.sh"
    curl -fsSL --noproxy '*' "$LAST_INSTALL_URL" -o "$script_file"
    bash "$script_file" >"$log_file" 2>&1
}

run_scenario_a() {
    log "Running Scenario A: Fresh install (direct upstream PyPI + Anthropic HTTPS)"
    install_from_center 3.0.0 /tmp/scenario-a-install.log || {
        cat /tmp/scenario-a-install.log >&2
        fail "Scenario A install.sh exited non-zero"
    }
    grep -q 'Codex TG 部署成功' /tmp/scenario-a-install.log || fail "missing success banner"

    # Verify Deployment Center recorded all required progress stages and finish(success=true)
    local dep_json
    dep_json=$(curl -fsS "${CENTER_URL}/_matrix/deployments/${LAST_DEPLOY_ID}")
    PAYLOAD="$dep_json" python3 - <<'PY'
import json, os
dep = json.loads(os.environ["PAYLOAD"])
stages = [entry["stage"] for entry in dep.get("progress", [])]
required = ["CLAIMED", "RELEASE", "COMPONENTS", "CONFIG", "SYSTEMD", "SUCCESS"]
missing = [s for s in required if s not in stages]
assert not missing, f"missing progress stages {missing}; recorded={stages}"
finish = dep.get("finish")
assert isinstance(finish, dict) and finish.get("success") is True, f"unexpected finish: {finish}"
PY
    log "Deployment Center progress stages & finish(success=true) verified"

    # Repeat claim must return 410
    local repeat_code
    repeat_code=$(curl -sS -o /dev/null -w '%{http_code}' --request POST \
        -H 'Content-Type: application/json' -d '{"hostname":"repeat"}' \
        "${CENTER_URL}/codex-deploy/api/install/claim/${LAST_CLAIM_TOKEN}")
    [ "$repeat_code" = "410" ] || fail "repeat claim expected HTTP 410, got $repeat_code"
    log "Repeat claim returned HTTP 410"

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] \
        || fail "current symlink does not point to 3.0.0"
    assert_env_file_clean
    /root/.local/bin/codex --version | grep -q '0\.173\.' || fail "managed codex wrapper version check failed"
    /opt/codex-tg/claude/current --version >/dev/null || fail "claude binary --version failed"
    assert_config_audit_normal
    run_real_selftest
    assert_health 3.0.0

    # Confirm Mock Telegram Bot API received real calls from selftest + Gateway startup
    local tg_json
    tg_json=$(curl -fsS "${CENTER_URL}/_matrix/telegram/calls")
    PAYLOAD="$tg_json" python3 - <<'PY'
import json, os
counts = json.loads(os.environ["PAYLOAD"]).get("counts", {})
for method in ("getMe", "deleteWebhook", "setMyCommands", "sendMessage"):
    assert counts.get(method, 0) >= 1, f"Telegram {method} was not called: {counts}"
PY
    log "Mock Telegram API interactions verified (getMe/deleteWebhook/setMyCommands/sendMessage)"
    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-a-install.log
    log "Scenario A PASSED"
}

run_scenario_b() {
    log "Running Scenario B: Reinstall over legacy v2.4.1, preserve user data, clean legacy proxy units"

    # 1. Seed legacy v2.4.1 Gateway and start it via fake-systemctl
    mkdir -p /opt/codex-tg/releases/2.4.1 /opt/codex-tg/data
    printf '2.4.1\n' >/opt/codex-tg/releases/2.4.1/VERSION
    cat >/opt/codex-tg/releases/2.4.1/legacy_gateway.py <<'PY'
import json, signal, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return
    def do_GET(self):
        body = json.dumps({"gateway": "ok", "db": True, "version": "2.4.1"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

srv = HTTPServer(("127.0.0.1", 17654), H)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
srv.serve_forever()
PY
    ln -sfn /opt/codex-tg/releases/2.4.1 /opt/codex-tg/current
    cat >/etc/systemd/system/codex-tg.service <<'UNIT'
[Unit]
Description=Legacy Codex Telegram Gateway 2.4.1

[Service]
Type=simple
WorkingDirectory=/
ExecStart=/usr/bin/python3 /opt/codex-tg/current/legacy_gateway.py
UNIT
    systemctl enable --now codex-tg.service
    systemctl is-active --quiet codex-tg.service || fail "legacy v2.4.1 service failed to start"

    # 2. Seed legacy proxy units & scripts (including an active proxy stub)
    cat >/etc/systemd/system/codex-tg-proxy.service <<'UNIT'
[Unit]
Description=Legacy Codex TG Proxy

[Service]
Type=simple
ExecStart=/bin/sleep 3600
UNIT
    cat >/etc/systemd/system/codex-tg-proxy-refresh.service <<'UNIT'
[Unit]
Description=Legacy Codex TG Proxy Refresh

[Service]
Type=oneshot
ExecStart=/bin/true
UNIT
    cat >/etc/systemd/system/codex-tg-proxy-refresh.timer <<'UNIT'
[Unit]
Description=Legacy Codex TG Proxy Refresh Timer

[Timer]
OnCalendar=hourly
UNIT
    cat >/usr/local/bin/codex-tg-proxy-setup <<'SH'
#!/bin/sh
exit 0
SH
    chmod 0755 /usr/local/bin/codex-tg-proxy-setup
    printf 'PROXY_OLD=1\n' >/etc/codex-tg-proxy.env
    chmod 0600 /etc/codex-tg-proxy.env
    systemctl enable --now codex-tg-proxy.service
    systemctl is-active --quiet codex-tg-proxy.service || fail "legacy proxy stub failed to start"

    # 3. Seed user Codex / Claude sessions, memories, auth, .env, and business files
    mkdir -p /root/.codex/sessions /root/.codex/memories /root/.claude/projects/demo /root/my-business-app
    printf '{"id":"legacy-001","prompt":"keep this exact session"}\n' >/root/.codex/sessions/legacy-session.jsonl
    printf '# User Memories\nDo not lose this memory note.\n' >/root/.codex/memories/notes.md
    printf '{"tokens":{"access":"preserved-oauth-token"}}\n' >/root/.codex/auth.json
    printf 'UNRELATED_CUSTOM=keep-me\nOTHER_USER_VAR=preserve-42\n' >/root/.codex/.env
    chmod 0600 /root/.codex/auth.json /root/.codex/.env
    printf '{"turn":1,"assistant":"claude history preserved"}\n' >/root/.claude/projects/demo/history.jsonl
    printf '{"customLocalFlag":true}\n' >/root/.claude/settings.local.json
    printf 'print("user business app intact")\n' >/root/my-business-app/main.py

    local preserved_files=(
        /root/.codex/sessions/legacy-session.jsonl
        /root/.codex/memories/notes.md
        /root/.codex/auth.json
        /root/.codex/.env
        /root/.claude/projects/demo/history.jsonl
        /root/.claude/settings.local.json
        /root/my-business-app/main.py
    )
    snapshot_hashes /tmp/scenario-b-preserved.json "${preserved_files[@]}"

    # 4. Run v3.0 install.sh over legacy installation
    install_from_center 3.0.0 /tmp/scenario-b-install.log || {
        cat /tmp/scenario-b-install.log >&2
        fail "Scenario B install.sh exited non-zero"
    }

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] \
        || fail "current symlink not upgraded to 3.0.0"
    assert_env_file_clean
    assert_config_audit_normal
    run_real_selftest
    assert_health 3.0.0

    # 5. Assert all legacy proxy units and scripts were removed
    local legacy_item
    for legacy_item in \
        /etc/systemd/system/codex-tg-proxy.service \
        /etc/systemd/system/codex-tg-proxy-refresh.service \
        /etc/systemd/system/codex-tg-proxy-refresh.timer \
        /usr/local/bin/codex-tg-proxy-setup \
        /etc/codex-tg-proxy.env; do
        if [ -e "$legacy_item" ] || [ -L "$legacy_item" ]; then
            fail "legacy proxy artifact still exists: $legacy_item"
        fi
    done
    if systemctl is-active --quiet codex-tg-proxy.service; then
        fail "legacy codex-tg-proxy.service is still active"
    fi
    log "All legacy proxy units and scripts cleaned up"

    # 6. Assert byte-level SHA-256 preservation of all user files & unrelated .env line
    verify_hashes /tmp/scenario-b-preserved.json
    grep -qx 'UNRELATED_CUSTOM=keep-me' /root/.codex/.env || fail "UNRELATED_CUSTOM=keep-me lost from .env"
    log "All 7 user Codex/Claude/business files SHA-256 byte-for-byte preserved"

    # 7. Assert backup snapshots exist under both /root/.codex/backups and /opt/codex-tg/backups
    local codex_backups opt_backups
    codex_backups=$(find /root/.codex/backups -mindepth 1 -maxdepth 1 -type d | wc -l)
    opt_backups=$(find /opt/codex-tg/backups -mindepth 1 -maxdepth 1 -type d | wc -l)
    [ "$codex_backups" -ge 1 ] || fail "missing backup snapshot in /root/.codex/backups"
    [ "$opt_backups" -ge 1 ] || fail "missing backup snapshot in /opt/codex-tg/backups"
    log "Backup snapshots verified (codex=$codex_backups, opt=$opt_backups)"

    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-b-install.log
    log "Scenario B PASSED"
}

run_scenario_c() {
    log "Running Scenario C: Tampered signatures / SHA-256 interception with zero damage to v3.0.0"

    install_from_center 3.0.0 /tmp/scenario-c-base.log || {
        cat /tmp/scenario-c-base.log >&2
        fail "Scenario C baseline 3.0.0 install failed"
    }
    assert_health 3.0.0
    run_real_selftest

    local managed_files=(
        /etc/codex-tg.env
        /root/.codex/config.toml
        /opt/codex-tg/data/claude/settings.json
        /etc/systemd/system/codex-tg.service
        /etc/systemd/system/codex-tg-update@.service
        /usr/local/bin/codex-tg-updater
        /etc/codex-tg-release.pub
        /root/.local/bin/codex
    )
    snapshot_hashes /tmp/scenario-c-baseline.json "${managed_files[@]}"

    # C1: Tampered codex-tg-3.0.1.json.sig
    log "C1: Testing tampered codex-tg-3.0.1.json.sig interception"
    set_center_control 3.0.1 bad-release-sig
    if install_from_center 3.0.1 /tmp/scenario-c1.log; then
        fail "C1 unexpectedly succeeded with tampered release manifest signature"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] || fail "C1 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health 3.0.0

    # C2: Tampered components.json.sig
    log "C2: Testing tampered components.json.sig interception"
    set_center_control 3.0.1 bad-components-sig
    if install_from_center 3.0.1 /tmp/scenario-c2.log; then
        fail "C2 unexpectedly succeeded with tampered components.json.sig"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] || fail "C2 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health 3.0.0

    # C3: Tampered codex-tg-3.0.1.tar.gz (broken SHA-256)
    log "C3: Testing tampered codex-tg-3.0.1.tar.gz SHA-256 interception"
    set_center_control 3.0.1 bad-tarball-sha256
    if install_from_center 3.0.1 /tmp/scenario-c3.log; then
        fail "C3 unexpectedly succeeded with tampered tarball SHA-256"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] || fail "C3 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health 3.0.0

    # C4a: Updater --mode normal against tampered latest.json.sig
    log "C4a: Testing codex-tg-updater --mode normal against tampered latest.json.sig"
    set_center_control 3.0.1 bad-latest-sig
    if /usr/local/bin/codex-tg-updater --mode normal >/tmp/scenario-c4a.log 2>&1; then
        fail "C4a updater unexpectedly succeeded with tampered latest.json.sig"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] || fail "C4a altered current symlink"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", f"expected FAILED update status, got {data}"
PY
    assert_health 3.0.0

    # C4b: Updater --mode codex against tampered components.json.sig
    log "C4b: Testing codex-tg-updater --mode codex against tampered components.json.sig"
    set_center_control 3.0.1 bad-components-sig
    if /usr/local/bin/codex-tg-updater --mode codex >/tmp/scenario-c4b.log 2>&1; then
        fail "C4b updater unexpectedly succeeded with tampered components.json.sig"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] || fail "C4b altered current symlink"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", f"expected FAILED update status, got {data}"
PY
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health 3.0.0
    run_real_selftest
    log "Scenario C PASSED"
}

run_scenario_d() {
    log "Running Scenario D: Simulated selftest failure -> automatic atomic rollback (installer + updater)"

    install_from_center 3.0.0 /tmp/scenario-d-base.log || {
        cat /tmp/scenario-d-base.log >&2
        fail "Scenario D baseline 3.0.0 install failed"
    }
    assert_health 3.0.0
    run_real_selftest

    local managed_files=(
        /etc/codex-tg.env
        /root/.codex/config.toml
        /opt/codex-tg/data/claude/settings.json
        /etc/systemd/system/codex-tg.service
        /etc/systemd/system/codex-tg-update@.service
        /usr/local/bin/codex-tg-updater
        /etc/codex-tg-release.pub
        /etc/codex-tg-config.pub
        /root/.local/bin/codex
    )
    snapshot_hashes /tmp/scenario-d-baseline.json "${managed_files[@]}"

    # D1: Installer upgrade 3.0.0 -> 3.0.1 with CODEX_TG_FORCE_SELFTEST_FAIL=1 must roll back atomically
    log "D1: Testing install.sh automatic atomic rollback on forced selftest failure"
    set_center_control 3.0.1 none
    create_deployment 3.0.1
    local d1_script="/tmp/install-d1.sh"
    curl -fsSL --noproxy '*' "$LAST_INSTALL_URL" -o "$d1_script"
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 bash "$d1_script" >/tmp/scenario-d1.log 2>&1; then
        fail "D1 install.sh unexpectedly succeeded despite CODEX_TG_FORCE_SELFTEST_FAIL=1"
    fi

    local d1_dep_json
    d1_dep_json=$(curl -fsS "${CENTER_URL}/_matrix/deployments/${LAST_DEPLOY_ID}")
    PAYLOAD="$d1_dep_json" python3 - <<'PY'
import json, os
dep = json.loads(os.environ["PAYLOAD"])
finish = dep.get("finish")
assert isinstance(finish, dict) and finish.get("success") is False, f"expected finish(success=false): {finish}"
PY
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] \
        || fail "D1 did not roll back /opt/codex-tg/current to 3.0.0"
    verify_hashes /tmp/scenario-d-baseline.json
    systemctl is-active --quiet codex-tg.service || fail "D1 rolled-back codex-tg.service is not active"
    assert_health 3.0.0
    run_real_selftest
    log "D1 installer atomic rollback verified"

    # D2: Updater --mode normal from 3.0.0 -> 3.0.1 with CODEX_TG_FORCE_SELFTEST_FAIL=1 must roll back cleanly
    log "D2: Testing codex-tg-updater --mode normal automatic rollback on forced selftest failure"
    set_center_control 3.0.1 none
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 /usr/local/bin/codex-tg-updater --mode normal \
        >/tmp/scenario-d2.log 2>&1; then
        fail "D2 updater unexpectedly succeeded despite CODEX_TG_FORCE_SELFTEST_FAIL=1"
    fi

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.0.0" ] \
        || fail "D2 did not preserve/roll back /opt/codex-tg/current to 3.0.0"
    verify_hashes /tmp/scenario-d-baseline.json
    [ -f /opt/codex-tg/data/update-status.json ] || fail "D2 missing update-status.json"
    [ "$(stat -c %a /opt/codex-tg/data/update-status.json)" = "600" ] \
        || fail "D2 update-status.json mode is not 600"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", f"D2 expected update-status FAILED, got {data}"
PY
    systemctl is-active --quiet codex-tg.service || fail "D2 codex-tg.service is not active"
    assert_health 3.0.0
    run_real_selftest
    log "D2 updater atomic rollback verified"
    log "Scenario D PASSED"
}

setup_environment

case "$SCENARIO" in
    A) run_scenario_a ;;
    B) run_scenario_b ;;
    C) run_scenario_c ;;
    D) run_scenario_d ;;
    *) fail "unsupported scenario: $SCENARIO (expected A, B, C, or D)" ;;
esac
