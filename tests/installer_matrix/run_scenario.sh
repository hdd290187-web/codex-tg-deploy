#!/usr/bin/env bash
set -Eeuo pipefail

SCENARIO="${1:-}"
if [ -z "$SCENARIO" ]; then
    printf 'Usage: %s <A|B|C|D|E>\n' "$0" >&2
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
        for extra_log in \
            /tmp/scenario-c4a.log /tmp/scenario-c4b.log /tmp/scenario-d1.log /tmp/scenario-d2.log \
            /tmp/scenario-e3.log /tmp/scenario-e2.log /tmp/scenario-e1.log \
            /tmp/scenario-e1-updater.log /tmp/scenario-e1-repeat.log; do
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
        --migrate-script /matrix-src/migrate-v3.sh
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

assert_legacy_health() {
    local expected_version="$1"
    local i=0 body=""
    while [ "$i" -lt 25 ]; do
        if body=$(curl -fsS --noproxy '*' "http://127.0.0.1:17654/health" 2>/dev/null); then
            break
        fi
        sleep 0.2
        i=$((i + 1))
    done
    [ -n "$body" ] || fail "legacy /health unreachable (expected version=$expected_version)"
    PAYLOAD="$body" python3 - "$expected_version" <<'PY'
import json, os, sys
expected = sys.argv[1]
data = json.loads(os.environ["PAYLOAD"])
assert data.get("gateway") == "ok", f"unexpected legacy gateway status: {data}"
assert str(data.get("version")) == expected, f"legacy version mismatch: {data.get('version')} != {expected}"
PY
    log "Legacy health check verified (version=$expected_version)"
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

    # 1. Seed legacy v2.4.1 Gateway and proxy units/drop-in, then start via fake-systemctl
    mkdir -p /opt/codex-tg/releases/2.4.1 /opt/codex-tg/data /etc/systemd/system/codex-tg.service.d /opt/codex-tg-proxy
    printf '2.4.1\n' >/opt/codex-tg/releases/2.4.1/VERSION
    cat >/opt/codex-tg/releases/2.4.1/legacy_gateway.py <<'PY'
import json, signal, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True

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

srv = ReusableHTTPServer(("127.0.0.1", 17654), H)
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

    # 2. Seed legacy proxy units, drop-in, binary & scripts (including an active proxy stub)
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
    cat >/etc/systemd/system/codex-tg.service.d/telegram-proxy.conf <<'DROPIN'
[Unit]
Requires=codex-tg-proxy.service

[Service]
Environment=HTTP_PROXY=http://127.0.0.1:17890
DROPIN
    cat >/usr/local/bin/codex-tg-proxy-setup <<'SH'
#!/bin/sh
exit 0
SH
    chmod 0755 /usr/local/bin/codex-tg-proxy-setup
    cat >/opt/codex-tg-proxy/mihomo <<'SH'
#!/bin/sh
exit 0
SH
    chmod 0755 /opt/codex-tg-proxy/mihomo
    printf 'PROXY_OLD=1\n' >/etc/codex-tg-proxy.env
    chmod 0600 /etc/codex-tg-proxy.env
    systemctl enable --now codex-tg-proxy.service
    systemctl is-active --quiet codex-tg-proxy.service || fail "legacy proxy stub failed to start"
    systemctl enable --now codex-tg.service
    systemctl is-active --quiet codex-tg.service || fail "legacy v2.4.1 service failed to start"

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

    # 5. Assert all legacy proxy units, drop-ins, binaries, and scripts were removed
    local legacy_item
    for legacy_item in \
        /etc/systemd/system/codex-tg-proxy.service \
        /etc/systemd/system/codex-tg-proxy-refresh.service \
        /etc/systemd/system/codex-tg-proxy-refresh.timer \
        /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf \
        /etc/systemd/system/codex-tg.service.d \
        /usr/local/bin/codex-tg-proxy-setup \
        /etc/codex-tg-proxy.env \
        /opt/codex-tg-proxy/mihomo \
        /opt/codex-tg-proxy; do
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

run_scenario_e() {
    log "Running Scenario E: Realistic v2.4.1 in-place migration via migrate-v3.sh (E3 preflight -> E2 rollback -> E1 migrate)"

    local bot_token
    bot_token=$(python3 - <<'PY'
import json, pathlib
meta = json.loads(pathlib.Path("/matrix-data/fixtures/metadata.json").read_text(encoding="utf-8"))
print(meta["telegram_bot_token"])
PY
    )
    [ -n "$bot_token" ] || fail "failed to read telegram_bot_token from metadata.json"

    # 1. Seed full realistic v2.4.1 Gateway, proxy units/drop-in, DB, configs, credentials, and user files
    mkdir -p \
        /opt/codex-tg/releases/2.4.1 \
        /opt/codex-tg/data/claude \
        /opt/codex-tg/data/uploads \
        /opt/codex-tg-proxy \
        /etc/systemd/system/codex-tg.service.d \
        /root/.codex/sessions \
        /root/.claude/projects/demo \
        /srv/legacy-demo \
        /srv/legacy-claude

    printf '2.4.1\n' >/opt/codex-tg/releases/2.4.1/VERSION
    cat >/opt/codex-tg/releases/2.4.1/legacy_gateway.py <<'PY'
import json, signal, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True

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

srv = ReusableHTTPServer(("127.0.0.1", 17654), H)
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
EnvironmentFile=-/etc/codex-tg.env
ExecStart=/usr/bin/python3 /opt/codex-tg/current/legacy_gateway.py
UNIT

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
    cat >/etc/systemd/system/codex-tg.service.d/telegram-proxy.conf <<'DROPIN'
[Unit]
Requires=codex-tg-proxy.service

[Service]
Environment=HTTP_PROXY=http://127.0.0.1:17890
DROPIN
    cat >/usr/local/bin/codex-tg-proxy-setup <<'SH'
#!/bin/sh
exit 0
SH
    chmod 0755 /usr/local/bin/codex-tg-proxy-setup
    cat >/opt/codex-tg-proxy/mihomo <<'SH'
#!/bin/sh
exit 0
SH
    chmod 0755 /opt/codex-tg-proxy/mihomo
    printf 'MIHOMO_SUB_URL=https://sub.example.com/secret\n' >/etc/codex-tg-proxy.env
    chmod 0600 /etc/codex-tg-proxy.env

    cat >/usr/local/bin/codex-tg-updater <<'SH'
#!/bin/sh
echo "legacy-v241-updater"
exit 0
SH
    chmod 0755 /usr/local/bin/codex-tg-updater

    # Seed realistic v2.4.1 10-table + inbound_updates SQLite database
    python3 - <<'PY'
import sqlite3

conn = sqlite3.connect("/opt/codex-tg/data/gateway.db")
try:
    conn.executescript(
        """
        CREATE TABLE chats (
            chat_id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            thread_id TEXT,
            model TEXT,
            reasoning_effort TEXT,
            plan_reasoning_effort TEXT,
            model_verified INTEGER NOT NULL DEFAULT 0,
            active_engine TEXT NOT NULL DEFAULT 'codex',
            claude_session_id TEXT,
            claude_conversation_key TEXT,
            claude_model TEXT,
            claude_effort TEXT,
            claude_verified INTEGER NOT NULL DEFAULT 0,
            codex_cwd TEXT NOT NULL DEFAULT '/',
            claude_cwd TEXT NOT NULL DEFAULT '/',
            tavily_enabled INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_active_at INTEGER NOT NULL
        );
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            thread_id TEXT,
            thread_task_number INTEGER,
            model TEXT,
            reasoning_effort TEXT,
            plan_reasoning_effort TEXT,
            engine TEXT NOT NULL DEFAULT 'codex',
            session_id TEXT,
            effort TEXT,
            endpoint_ref TEXT,
            codex_prompt_ref TEXT,
            text TEXT NOT NULL,
            attachments_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            error TEXT,
            final_response TEXT,
            cwd TEXT NOT NULL DEFAULT '/',
            output_dir TEXT,
            files_collected INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'task',
            source_ref TEXT,
            FOREIGN KEY(chat_id) REFERENCES chats(chat_id)
        );
        CREATE TABLE thread_counters (
            thread_id TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            last_task_number INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            last_selected_at INTEGER NOT NULL
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER,
            kind TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE codex_prompt_state (
            id INTEGER PRIMARY KEY CHECK(id=1),
            enabled INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER,
            length INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER REFERENCES tasks(id),
            chat_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            source_path TEXT NOT NULL,
            stored_path TEXT NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'READY',
            error TEXT,
            created_at INTEGER NOT NULL,
            delivered_at INTEGER,
            UNIQUE(task_id, source_path, sha256)
        );
        CREATE TABLE artifact_parts (
            artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
            number INTEGER NOT NULL,
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            message_id INTEGER,
            file_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(artifact_id, number)
        );
        CREATE TABLE upload_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER UNIQUE REFERENCES tasks(id),
            chat_id INTEGER NOT NULL,
            mode TEXT NOT NULL,
            group_id TEXT,
            state TEXT NOT NULL DEFAULT 'OPEN',
            updated_at REAL NOT NULL,
            progress_id INTEGER
        );
        CREATE TABLE upload_members (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL REFERENCES upload_batches(id),
            message_json TEXT NOT NULL,
            attachments_json TEXT,
            error TEXT,
            state TEXT NOT NULL DEFAULT 'PENDING',
            PRIMARY KEY(chat_id, message_id)
        );
        CREATE TABLE inbound_updates (
            update_id INTEGER PRIMARY KEY,
            payload BLOB,
            state TEXT NOT NULL,
            replayable INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            error TEXT
        );

        INSERT INTO chats(
            chat_id, user_id, thread_id, model, reasoning_effort, plan_reasoning_effort,
            model_verified, active_engine, claude_session_id, claude_conversation_key,
            claude_model, claude_effort, claude_verified, codex_cwd, claude_cwd,
            tavily_enabled, created_at, last_active_at
        ) VALUES(
            10001, 10001, 'thr_legacy_001', 'gpt-5.4', 'high', 'high',
            1, 'codex', 'cl_legacy_002', 'conv_legacy_002',
            'sonnet', 'high', 1, '/srv/legacy-demo', '/srv/legacy-claude',
            1, 1700000000, 1700000100
        );
        INSERT INTO thread_counters(thread_id, chat_id, last_task_number, created_at, last_selected_at)
            VALUES('thr_legacy_001', 10001, 2, 1700000000, 1700000050);
        INSERT INTO tasks(
            chat_id, user_id, thread_id, thread_task_number, model, reasoning_effort,
            plan_reasoning_effort, engine, session_id, text, status, created_at,
            completed_at, final_response, cwd
        ) VALUES(
            10001, 10001, 'thr_legacy_001', 1, 'gpt-5.4', 'high',
            'high', 'codex', 'thr_legacy_001', 'legacy task prompt', 'DONE', 1700000010,
            1700000040, 'legacy task done', '/srv/legacy-demo'
        );
        INSERT INTO events(task_id, kind, summary, created_at)
            VALUES(1, 'START', 'v2.4.1 legacy startup', 1700000000);
        INSERT INTO meta(key, value) VALUES('telegram_offset', '420');
        INSERT INTO codex_prompt_state(id, enabled, updated_at, length, sha256)
            VALUES(1, 0, 1700000000, 0, '');
        INSERT INTO inbound_updates(update_id, payload, state, replayable, created_at, error)
            VALUES(419, NULL, 'DONE', 0, 1700000005, NULL);
        """
    )
    conn.commit()
finally:
    conn.close()
PY

    cat >/etc/codex-tg.env <<EOF
TELEGRAM_BOT_TOKEN="${bot_token}"
ALLOWED_USER_ID=10001
ALLOWED_CHAT_ID=10001
CODEX_TG_API_KEY=sk-legacy-codex-secret-999
CODEX_TG_BASE_URL=https://relay.example.com/v1
ANTHROPIC_BASE_URL=https://claude-relay.example.com
ANTHROPIC_API_KEY=sk-ant-legacy-secret-888
CODEX_TG_NETWORK_MODE=proxy
CODEX_TG_TELEGRAM_NETWORK=PROXY
MIHOMO_SUB_URL=https://sub.example.com/secret
TAVILY_API_KEY=tvly-legacy-12345
TAVILY_ENABLED=1
HTTP_PROXY=http://127.0.0.1:17890
CODEX_TG_ADAPTER_PORT=0
CODEX_TG_RELEASE_BASE_URL="${CENTER_URL}/codex-deploy/releases"
CODEX_TG_RELEASE_PUBLIC_KEY=/etc/codex-tg-release.pub
CODEX_TG_VERSION=2.4.1
EOF
    chmod 0600 /etc/codex-tg.env

    install -m 0644 /matrix-data/fixtures/release-public.pem /etc/codex-tg-release.pub
    rm -f -- /etc/codex-tg-config.pub

    cat >/root/.codex/config.toml <<'TOML'
model_provider = "codex_tg"
model = "gpt-5.4"
model_reasoning_effort = "high"
plan_mode_reasoning_effort = "high"
model_context_window = 1050000
model_auto_compact_token_limit = 850000

[features]
multi_agent = true

[model_providers.codex_tg]
name = "Legacy Local Adapter"
base_url = "http://127.0.0.1:41234/v1"
env_key = "CODEX_TG_API_KEY"
wire_api = "responses"
supports_websockets = false

[mcp_servers.tavily]
command = "npx"
args = ["-y", "tavily-mcp@latest"]
TOML
    chmod 0600 /root/.codex/config.toml

    cat >/opt/codex-tg/data/credentials.json <<'JSON'
{
  "active": {
    "codex": "rev-legacy-codex",
    "claude": "rev-legacy-claude"
  },
  "versions": {
    "rev-legacy-codex": {
      "engine": "codex",
      "base_url": "https://relay.example.com/v1",
      "api_key": "sk-legacy-codex-secret-999",
      "auth": "api_key"
    },
    "rev-legacy-claude": {
      "engine": "claude",
      "base_url": "https://claude-relay.example.com",
      "api_key": "sk-ant-legacy-secret-888",
      "auth": "api_key"
    }
  }
}
JSON
    chmod 0600 /opt/codex-tg/data/credentials.json

    cat >/opt/codex-tg/data/claude/settings.json <<'JSON'
{
  "model": "sonnet",
  "modelSettings": {
    "effortLevel": "high"
  },
  "mcpServers": {
    "tavily": {
      "command": "npx",
      "args": ["-y", "tavily-mcp@latest"]
    }
  }
}
JSON
    chmod 0600 /opt/codex-tg/data/claude/settings.json

    printf '{"session":"thr_legacy_001","note":"preserve-codex-session"}\n' >/root/.codex/sessions/keep.jsonl
    printf '{"tokens":{"access":"preserve-codex-auth-json"}}\n' >/root/.codex/auth.json
    chmod 0600 /root/.codex/auth.json
    printf '{"session":"cl_legacy_002","note":"preserve-claude-session"}\n' >/root/.claude/projects/demo/keep.jsonl
    printf 'preserved-upload-payload-v241\n' >/opt/codex-tg/data/uploads/keep.txt

    systemctl enable --now codex-tg-proxy.service
    systemctl is-active --quiet codex-tg-proxy.service || fail "E seed: codex-tg-proxy.service failed to start"
    systemctl enable --now codex-tg.service
    systemctl is-active --quiet codex-tg.service || fail "E seed: codex-tg.service failed to start"
    assert_legacy_health 2.4.1

    local full_snapshot_files=(
        /etc/systemd/system/codex-tg.service
        /etc/systemd/system/codex-tg-proxy.service
        /etc/systemd/system/codex-tg-proxy-refresh.service
        /etc/systemd/system/codex-tg-proxy-refresh.timer
        /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf
        /usr/local/bin/codex-tg-proxy-setup
        /etc/codex-tg-proxy.env
        /opt/codex-tg-proxy/mihomo
        /etc/codex-tg.env
        /etc/codex-tg-release.pub
        /root/.codex/config.toml
        /opt/codex-tg/data/gateway.db
        /opt/codex-tg/data/credentials.json
        /opt/codex-tg/data/claude/settings.json
        /root/.codex/sessions/keep.jsonl
        /root/.codex/auth.json
        /root/.claude/projects/demo/keep.jsonl
        /opt/codex-tg/data/uploads/keep.txt
        /usr/local/bin/codex-tg-updater
    )
    local user_preserved_files=(
        /opt/codex-tg/data/credentials.json
        /root/.codex/auth.json
        /root/.codex/sessions/keep.jsonl
        /root/.claude/projects/demo/keep.jsonl
        /opt/codex-tg/data/uploads/keep.txt
    )
    snapshot_hashes /tmp/scenario-e-full.json "${full_snapshot_files[@]}"
    snapshot_hashes /tmp/scenario-e-user.json "${user_preserved_files[@]}"

    # Switch mock center release to 3.1.1 and fetch public migrate-v3.sh
    set_center_control 3.1.1 none
    curl -fsSL --noproxy '*' "${CENTER_URL}/codex-deploy/migrate-v3.sh" -o /tmp/migrate-v3.sh
    bash -n /tmp/migrate-v3.sh || fail "fetched migrate-v3.sh failed bash -n"

    # E3: Unreachable Telegram API must abort pre-flight with zero mutations
    log "E3: Testing pre-flight abort when Telegram API cannot be reached directly"
    if CODEX_TG_TELEGRAM_API_BASE="http://127.0.0.1:1" bash /tmp/migrate-v3.sh >/tmp/scenario-e3.log 2>&1; then
        fail "E3 migrate-v3.sh unexpectedly succeeded with unreachable Telegram API"
    fi
    grep -Eq '直连|中止|无法连接|不可达|连通' /tmp/scenario-e3.log \
        || fail "E3 missing Chinese direct-connection abort explanation"
    grep -q 'Telegram' /tmp/scenario-e3.log \
        || fail "E3 missing Telegram reference in abort message"
    verify_hashes /tmp/scenario-e-full.json
    [ ! -e /etc/codex-tg-config.pub ] || fail "E3 unexpectedly created /etc/codex-tg-config.pub"
    [ ! -e /opt/codex-tg/releases/3.1.1 ] || fail "E3 unexpectedly created /opt/codex-tg/releases/3.1.1"
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/2.4.1" ] \
        || fail "E3 altered /opt/codex-tg/current"
    systemctl is-active --quiet codex-tg-proxy.service || fail "E3 stopped codex-tg-proxy.service"
    systemctl is-active --quiet codex-tg.service || fail "E3 stopped codex-tg.service"
    assert_legacy_health 2.4.1
    log "E3 pre-flight zero-mutation interception verified"

    # E2: Forced selftest failure must perform 100% byte-for-byte atomic rollback to v2.4.1
    log "E2: Testing 100% atomic rollback on CODEX_TG_FORCE_SELFTEST_FAIL=1"
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 bash /tmp/migrate-v3.sh >/tmp/scenario-e2.log 2>&1; then
        fail "E2 migrate-v3.sh unexpectedly succeeded despite CODEX_TG_FORCE_SELFTEST_FAIL=1"
    fi
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/2.4.1" ] \
        || fail "E2 did not roll back /opt/codex-tg/current to 2.4.1"
    verify_hashes /tmp/scenario-e-full.json
    [ ! -e /etc/codex-tg-config.pub ] || fail "E2 left /etc/codex-tg-config.pub behind after rollback"
    systemctl is-active --quiet codex-tg-proxy.service \
        || fail "E2 did not restore active codex-tg-proxy.service"
    systemctl is-active --quiet codex-tg.service \
        || fail "E2 did not restore active codex-tg.service"
    assert_legacy_health 2.4.1
    log "E2 byte-for-byte atomic rollback to v2.4.1 verified"

    # E1: Full in-place migration v2.4.1 -> v3.1.1
    log "E1: Running normal v2.4.1 -> v3.1.1 in-place migration"
    bash /tmp/migrate-v3.sh >/tmp/scenario-e1.log 2>&1 || {
        cat /tmp/scenario-e1.log >&2
        fail "E1 migrate-v3.sh exited non-zero"
    }

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/3.1.1" ] \
        || fail "E1 current symlink does not point to 3.1.1"
    assert_health 3.1.1
    assert_config_audit_normal
    run_real_selftest

    # Verify all legacy proxy artifacts & drop-in directory are completely removed
    local legacy_item
    for legacy_item in \
        /etc/systemd/system/codex-tg-proxy.service \
        /etc/systemd/system/codex-tg-proxy-refresh.service \
        /etc/systemd/system/codex-tg-proxy-refresh.timer \
        /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf \
        /etc/systemd/system/codex-tg.service.d \
        /usr/local/bin/codex-tg-proxy-setup \
        /etc/codex-tg-proxy.env \
        /opt/codex-tg-proxy/mihomo \
        /opt/codex-tg-proxy; do
        if [ -e "$legacy_item" ] || [ -L "$legacy_item" ]; then
            fail "E1 legacy proxy artifact still exists: $legacy_item"
        fi
    done
    if systemctl is-active --quiet codex-tg-proxy.service; then
        fail "E1 codex-tg-proxy.service is still active"
    fi
    log "E1 legacy proxy units, binaries, and drop-in cleanly removed"

    # Verify /etc/codex-tg.env permissions, retained credentials, new config key, and stripped legacy vars
    assert_env_file_clean
    BOT_TOKEN="$bot_token" python3 - <<'PY'
import os, pathlib, shlex

env_map = {}
raw_lines = pathlib.Path("/etc/codex-tg.env").read_text(encoding="utf-8").splitlines()
for raw in raw_lines:
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    parts = shlex.split(v)
    env_map[k.strip()] = parts[0] if parts else ""

expected_exact = {
    "TELEGRAM_BOT_TOKEN": os.environ["BOT_TOKEN"],
    "ALLOWED_USER_ID": "10001",
    "ALLOWED_CHAT_ID": "10001",
    "CODEX_TG_API_KEY": "sk-legacy-codex-secret-999",
    "CODEX_TG_BASE_URL": "https://relay.example.com/v1",
    "ANTHROPIC_BASE_URL": "https://claude-relay.example.com",
    "ANTHROPIC_API_KEY": "sk-ant-legacy-secret-888",
    "CODEX_TG_CONFIG_PUBLIC_KEY": "/etc/codex-tg-config.pub",
}
for key, want in expected_exact.items():
    got = env_map.get(key)
    assert got == want, f"/etc/codex-tg.env {key} mismatch"

forbidden_exact = {
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "CODEX_TG_NETWORK_MODE",
    "CODEX_TG_TELEGRAM_NETWORK",
    "CODEX_TG_ADAPTER_PORT",
}
for key in env_map:
    upper = key.upper()
    assert upper not in forbidden_exact, f"legacy env key not stripped: {key}"
    assert not upper.startswith("MIHOMO_"), f"legacy MIHOMO key not stripped: {key}"
    assert not upper.startswith("TAVILY_"), f"legacy TAVILY key not stripped: {key}"
PY
    log "E1 /etc/codex-tg.env verified (mode 600, credentials preserved, legacy keys removed)"

    # Verify /etc/codex-tg-config.pub installed with 0644 and exact fixture public key bytes
    [ -f /etc/codex-tg-config.pub ] || fail "E1 missing /etc/codex-tg-config.pub"
    local cfg_pub_mode
    cfg_pub_mode=$(stat -c %a /etc/codex-tg-config.pub)
    [ "$cfg_pub_mode" = "644" ] || fail "E1 /etc/codex-tg-config.pub mode expected 644, got $cfg_pub_mode"
    cmp -s /etc/codex-tg-config.pub /matrix-data/fixtures/config-template-public.pem \
        || fail "E1 /etc/codex-tg-config.pub content does not match fixture public key"
    log "E1 /etc/codex-tg-config.pub verified (mode 644, exact public key match)"

    # Verify /root/.codex/config.toml restored real relay base_url and stripped all legacy keys
    /opt/codex-tg/current/.venv/bin/python - <<'PY'
import pathlib
import tomlkit

text = pathlib.Path("/root/.codex/config.toml").read_text(encoding="utf-8")
doc = tomlkit.parse(text)
base_url = doc["model_providers"]["codex_tg"]["base_url"]
assert base_url == "https://relay.example.com/v1", f"unexpected codex base_url: {base_url!r}"
for forbidden in ("127.0.0.1", "multi_agent =", "supports_websockets = false", "1050000"):
    assert forbidden not in text, f"legacy codex config remnant found: {forbidden}"
assert "tavily" not in text.lower(), "legacy tavily remnant found in config.toml"
PY
    log "E1 /root/.codex/config.toml verified (real relay base_url restored, zero legacy remnants)"

    # Verify byte-level SHA-256 preservation of all user data files
    verify_hashes /tmp/scenario-e-user.json
    log "E1 user credentials, auth.json, Codex/Claude sessions, and uploads SHA-256 preserved"

    # Verify gateway.db schema v6 migration + workspace & dm_cwd_sessions backfill
    python3 - <<'PY'
import sqlite3

conn = sqlite3.connect("/opt/codex-tg/data/gateway.db")
try:
    ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert int(ver) == 6, f"expected gateway.db schema version 6, got {ver}"
    assert {"goal_spec_json", "reply_pending"} <= {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}

    ws = conn.execute(
        "SELECT cwd, engine, session_id FROM workspaces WHERE workspace_key = 'dm:10001'"
    ).fetchone()
    assert ws is not None, "workspaces missing dm:10001 backfill"
    assert ws[0] == "/srv/legacy-demo", f"unexpected dm:10001 cwd: {ws[0]!r}"
    assert ws[1] == "codex", f"unexpected dm:10001 engine: {ws[1]!r}"
    assert ws[2] == "thr_legacy_001", f"unexpected dm:10001 session_id: {ws[2]!r}"

    dm_rows = {
        (row[0], row[1]): row[2]
        for row in conn.execute(
            "SELECT engine, cwd, session_id FROM dm_cwd_sessions WHERE chat_id = 10001"
        ).fetchall()
    }
    assert dm_rows.get(("codex", "/srv/legacy-demo")) == "thr_legacy_001", f"missing codex dm_cwd_sessions: {dm_rows}"
    assert dm_rows.get(("claude", "/srv/legacy-claude")) == "cl_legacy_002", f"missing claude dm_cwd_sessions: {dm_rows}"
finally:
    conn.close()
PY
    log "E1 gateway.db schema v6 + dm:10001 workspace & dual-engine dm_cwd_sessions backfill verified"

    # Verify new codex-tg-updater works cleanly
    /usr/local/bin/codex-tg-updater --mode normal >/tmp/scenario-e1-updater.log 2>&1 || {
        cat /tmp/scenario-e1-updater.log >&2
        fail "E1 new codex-tg-updater --mode normal failed"
    }
    log "E1 new /usr/local/bin/codex-tg-updater --mode normal passed"

    # Verify idempotent repeat invocation without --force exits 0 and points user to /update
    bash /tmp/migrate-v3.sh >/tmp/scenario-e1-repeat.log 2>&1 || {
        cat /tmp/scenario-e1-repeat.log >&2
        fail "E1 repeat migrate-v3.sh without --force exited non-zero"
    }
    grep -q '/update' /tmp/scenario-e1-repeat.log \
        || fail "E1 repeat migrate-v3.sh did not advise using /update"
    log "E1 repeat migrate-v3.sh idempotency guard verified"

    # Strict zero-secret-leakage verification across all Scenario E logs, gateway logs, service log, and /health
    local e_health_json=""
    e_health_json=$(curl -fsS --noproxy '*' "http://127.0.0.1:17654/health" 2>/dev/null || true)
    BOT_TOKEN="$bot_token" HEALTH_JSON="$e_health_json" python3 - \
        /tmp/scenario-e3.log /tmp/scenario-e2.log /tmp/scenario-e1.log \
        /tmp/scenario-e1-updater.log /tmp/scenario-e1-repeat.log <<'PY'
import os, pathlib, sys

secrets = [
    os.environ["BOT_TOKEN"],
    "sk-legacy-codex-secret-999",
    "sk-ant-legacy-secret-888",
    "tvly-legacy-12345",
    "https://sub.example.com/secret",
]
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
    log "E1 zero secret leakage verified across all migration logs, /opt/codex-tg/logs/*, service log, and /health"
    log "Scenario E PASSED"
}

setup_environment

case "$SCENARIO" in
    A) run_scenario_a ;;
    B) run_scenario_b ;;
    C) run_scenario_c ;;
    D) run_scenario_d ;;
    E) run_scenario_e ;;
    *) fail "unsupported scenario: $SCENARIO (expected A, B, C, D, or E)" ;;
esac
