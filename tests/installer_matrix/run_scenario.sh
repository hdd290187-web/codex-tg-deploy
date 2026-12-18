#!/usr/bin/env bash
set -Eeuo pipefail

SCENARIO="${1:-}"
if ! [[ "$SCENARIO" =~ ^[A-H]$ ]]; then
    printf 'Usage: %s <A|B|C|D|E|F|G|H>\n' "$0" >&2
    exit 2
fi

if [ "${MATRIX_ISOLATED:-0}" != 1 ] || [ "$(uname -s)" != Linux ] || [ "${EUID:-1}" != 0 ] ||
    [ ! -f /matrix-data/fixtures/candidate ] || [ ! -d /matrix-src/gateway ] || [ -e /opt/codex-tg ] ||
    [ -e /etc/codex-tg.env ] || [ -e /var/lib/codex-tg ] || [ -e /root/.codex ] || [ -e /root/.claude ] ||
    [ -e /etc/systemd/system/codex-tg.service ] || [ -e /usr/local/bin/codex-tg-updater ] ||
    [ -e /etc/systemd/system/codex-tg-update-request.socket ] || [ -e /usr/local/bin/codex-tg-update-request ] ||
    [ -e /etc/systemd/system/codex-tg-update-request@.service ] || [ -e /run/codex-tg-update.sock ]; then
    printf 'Refusing to run outside a clean, disposable Linux guest with MATRIX_ISOLATED=1.\n' >&2
    exit 2
fi
CANDIDATE=$(cat /matrix-data/fixtures/candidate)
PATCH_VERSION=$(cat /matrix-data/fixtures/patch)
[[ "$CANDIDATE" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && [[ "$PATCH_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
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

diagnostic_tail() {
    # Keep exit codes and failure context without echoing synthetic credentials into CI logs.
    python3 -I -B - "$1" "${2:-40}" <<'PY'
import collections, os, re, stat, sys

flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
with os.fdopen(os.open(sys.argv[1], flags), 'rb') as file:
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SystemExit('Unsafe log file type')
    if info.st_size > 128 * 1024:
        file.seek(-128 * 1024, os.SEEK_END)
        file.readline()  # Skip a potentially truncated secret at the beginning of the excerpt.
    lines = collections.deque(file, maxlen=int(sys.argv[2]))
pattern = re.compile(r'\d{5,16}:[a-zA-Z0-9_-]{20,}|(?:sk-|tvly-)[\w.-]{8,}|matrix-(?:claim|install)-secret-'
                     r'|matrix-(?:synthetic|rebound)|private-legacy-canary|preserved-oauth-token|owner-only-matrix-v320'
                     r'|sub\.example\.com/secret|bearer\s+|(?:api_key|bot_token|auth_token|password)\W*[:=]', re.I)
for raw in lines:
    line = raw.decode('utf8', errors='replace').rstrip()
    print('[redacted]' if pattern.search(line) else ''.join(c for c in line[:2048] if c.isprintable()))
PY
}

cleanup() {
    local code=$?
    set +e
    if [ "$code" -ne 0 ]; then
        printf '\n===== DIAGNOSTICS (scenario %s exited %s) =====\n' "$SCENARIO" "$code" >&2
        if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then
            printf '%s\n' '--- systemd state before cleanup ---' >&2
            systemctl show --no-pager --property=ActiveState,SubState,Result,MainPID,ExecMainCode,ExecMainStatus,NRestarts \
                codex-tg.service codex-tg-update-request.socket codex-tg-update@normal.service >&2 || true
        fi
        if [ -f /run/fake-systemd/codex-tg.service.log ]; then
            printf -- '--- codex-tg.service.log (tail) ---\n' >&2
            diagnostic_tail /run/fake-systemd/codex-tg.service.log 60 >&2 || true
        fi
        if [ -f /tmp/mock-center.log ]; then
            printf -- '--- mock-center.log (tail) ---\n' >&2
            diagnostic_tail /tmp/mock-center.log 40 >&2 || true
        fi
        if [ -f /opt/codex-tg/data/update-status.json ]; then
            printf -- '--- update-status.json ---\n' >&2
            diagnostic_tail /opt/codex-tg/data/update-status.json >&2 || true
            printf '\n' >&2
        fi
        local extra_log
        for extra_log in \
            /tmp/scenario-c4a.log /tmp/scenario-c4b.log /tmp/scenario-d1.log /tmp/scenario-d2.log /tmp/scenario-d2b.log \
            /tmp/scenario-e3.log /tmp/scenario-e2.log /tmp/scenario-e1.log \
            /tmp/scenario-e1-updater.log /tmp/scenario-e1-repeat.log; do
            if [ -f "$extra_log" ]; then
                printf -- '--- %s (tail) ---\n' "$extra_log" >&2
                diagnostic_tail "$extra_log" 40 >&2 || true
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

real_check() {
    if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then
        python3 -I -B /matrix-bin/systemd_checks.py "$1"
    fi
}

assert_no_request_files() {
    local file
    for file in /run/codex-tg-update.sock /usr/local/bin/codex-tg-update-request \
        /etc/systemd/system/codex-tg-update-request.socket /etc/systemd/system/codex-tg-update-request@.service \
        /etc/systemd/system/codex-tg.service.wants/codex-tg-update-request.socket; do
        if [ -e "$file" ] || [ -L "$file" ]; then fail "Unexpected update trigger: $file"; fi
    done
}

setup_environment() {
    export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    install -d -m 0755 /usr/local/bin /etc/systemd/system
    install -d -m 0700 "$STATE_DIR"
    if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then
        [ "$(cat /proc/1/comm)" = systemd ] || fail "Expected systemd as PID 1"
        [ ! -e /usr/local/bin/systemctl ] || fail "Unexpected systemctl override"
        log "Real systemd: $(systemctl --version | head -n 1)"
    else
        [ -e /.dockerenv ] || fail "Enable MATRIX_REAL_SYSTEMD=1 on a disposable systemd guest"
        install -m 0755 /matrix-bin/fake-systemctl /usr/local/bin/systemctl
        [ "$(command -v systemctl)" = "/usr/local/bin/systemctl" ] || fail "fake-systemctl not found"
        log 'Mock systemd, real service UID/GID'
    fi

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
        --installer /matrix-src/installer/install.sh
        --migrate-script /matrix-src/installer/migrate-v3.sh
        --releases-dir /matrix-data/releases
        --fixtures-dir /matrix-data/fixtures
        --state-dir "$STATE_DIR"
        --initial-version "${CANDIDATE}"
        --component-source "$comp_source"
    )
    if [ -d /matrix-data/cache ]; then
        center_args+=(--cache-dir /matrix-data/cache)
    fi

    python3 "${center_args[@]}" >/tmp/mock-center.log 2>&1 &
    MOCK_CENTER_PID=$!

    local i=0
    while [ "$i" -lt 50 ]; do
        if curl -q --noproxy '*' --max-time 2 -fsS "${CENTER_URL}/_matrix/health" >/dev/null 2>&1; then
            break
        fi
        sleep 0.2
        i=$((i + 1))
    done
    curl -q --noproxy '*' --max-time 2 -fsS "${CENTER_URL}/_matrix/health" >/dev/null 2>&1 || fail "mock_center.py failed to start"

    export MATRIX_SCENARIO="$SCENARIO"
    export CODEX_TG_TELEGRAM_API_BASE="$CENTER_URL"
    export CODEX_TG_LANGUAGE=zh-CN
    unset CODEX_TG_BOT_LANGUAGE CODEX_HOME CODEX_TG_FORCE_SELFTEST_FAIL
    if [ "$SCENARIO" = "A" ]; then
        export CODEX_TG_ALLOW_INSECURE_TEST_URLS=1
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

wait_gateway_ready() {
    # Type=simple may be active long before Python, SQLite and the engines are ready.
    python3 -I - "$1" "$2" <<'PY'
import json, re, subprocess, sys, time


def readiness(data, version, mode):
    # Never include raw health responses, operator input or exception messages in logs.
    if not isinstance(data, dict):
        return 'invalid response'
    actual = str(data.get('version', ''))
    if actual != version:
        return 'version=' + (actual if re.fullmatch(r'[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}', actual) else 'invalid')
    if data.get('gateway') != 'ok':
        return 'gateway not ready'
    if data.get('activation_pending') is True:
        return 'waiting for host commit'
    if data.get('db') is not True:
        return 'database not ready'
    if version == '2.4.1' and mode == 'legacy':
        return None  # Only this historical fixture predates per-engine health.
    engines = data.get('engines')
    expected = {'codex'} if mode == 'codex' else {'codex', 'claude'}
    if not isinstance(engines, dict) or set(engines) != expected:
        return 'engine set mismatch'
    for name in sorted(expected):
        if not isinstance(engines[name], dict) or engines[name].get('healthy') is not True:
            return name + ' not ready'
    return None


def probe(remaining):
    # Bound the entire request, including response reads. Never follow redirects or inherit proxies.
    result = subprocess.run(['curl', '-q', '--noproxy', '*', '-fsS', '--max-time', str(min(15, remaining)),
                             '--max-filesize', '65536', 'http://127.0.0.1:17654/health'],
                            capture_output=True, timeout=remaining, check=True)
    return json.loads(result.stdout)


def wait_ready(version, mode, fetch=probe, clock=time.monotonic, sleep=time.sleep):
    start = clock()
    deadline = start + 90
    attempts = 0
    last = 'no response'
    while (remaining := deadline - clock()) > 0:
        attempts += 1
        try:
            last = readiness(fetch(remaining), version, mode)
        except subprocess.CalledProcessError as exc:
            last = f'curl exit {exc.returncode}'
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            last = type(exc).__name__
        if last is None:
            print(f'Gateway ready after {clock() - start:.1f}s ({attempts} attempts, version={version}, engines={mode})')
            return
        sleep(max(0, min(1, deadline - clock())))
    raise SystemExit(f'Gateway readiness timed out after 90s ({attempts} attempts, expected={version}, engines={mode}, last={last})')


if __name__ == '__main__':
    wait_ready(*sys.argv[1:])
PY
    systemctl is-active --quiet codex-tg.service || fail "Gateway inactive after readiness check ($1)"
}

assert_health() {
    local expected_version="$1"
    wait_gateway_ready "$expected_version" "${2:-dual}"
    if [ "$expected_version" != 3.2.0 ]; then assert_service_boundaries; fi
    log "Health check verified (version=$expected_version, gateway=ok, db=true, engines=${2:-dual})"
}

assert_legacy_health() {
    local mode=dual
    if [ "$1" = 2.4.1 ]; then mode=legacy; fi
    wait_gateway_ready "$1" "$mode"
    log "Legacy health check verified (version=$1, gateway=ok, db=true, engines=$mode)"
}

assert_config_audit_normal() {
    PYTHONPATH=/opt/codex-tg/current /opt/codex-tg/current/.venv/bin/python - <<'PY'
from pathlib import Path
from codex_cli_bin import bundled_codex_path
from codex_tg.config_audit import audit_claude, audit_codex

codex_res = audit_codex(Path("/var/lib/codex-tg/.codex/config.toml"), runtime=str(bundled_codex_path()))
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
import pwd
identity = pwd.getpwnam("codex-tg")
env["CODEX_HOME"] = "/var/lib/codex-tg/.codex"
env["HOME"] = "/var/lib/codex-tg"
proc = subprocess.run(
    ["/opt/codex-tg/current/.venv/bin/python", "-I", "-B", "/opt/codex-tg/current/bin/codex-tg-selftest"],
    user=identity.pw_uid, group=identity.pw_gid, extra_groups=[], umask=0o077,
    cwd="/var/lib/codex-tg/workspaces",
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
    grep -q 'CODEX_TG_SELFTEST_OK' <<<"$output" || fail "codex-tg-selftest missing CODEX_TG_SELFTEST_OK"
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
import json, os, pathlib, shlex, sys

fixtures = pathlib.Path("/matrix-data/fixtures")
previous = dict(line.split("=", 1) for line in (fixtures / "overwrite.env").read_text().splitlines())
meta = json.loads((fixtures / "metadata.json").read_text(encoding="utf-8"))
dep = json.loads(os.environ["DEP_JSON"])
secrets = [
    str(meta.get("telegram_bot_token", "")),
    shlex.split(previous["TELEGRAM_BOT_TOKEN"])[0],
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
    if [ "$version" = 3.2.0 ]; then
        CODEX_TG_SELFTEST_ARGS='--only-engine codex' bash "$script_file" >"$log_file" 2>&1
    else
        bash "$script_file" --auth login --with-claude >"$log_file" 2>&1
    fi
}

run_scenario_a() {
    log "Running Scenario A: Fresh install (direct upstream PyPI + Anthropic HTTPS)"
    install_from_center "${CANDIDATE}" /tmp/scenario-a-install.log || {
        diagnostic_tail /tmp/scenario-a-install.log >&2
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

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] \
        || fail "current symlink does not point to ${CANDIDATE}"
    assert_env_file_clean
    grep -qx 'CODEX_TG_AUTH="login"' /etc/codex-tg.env || fail 'A did not persist CLI login'
    if grep -Eq '^CODEX_TG_(BOT_)?LANGUAGE=' /etc/codex-tg.env; then fail 'A terminal locale leaked into Telegram'; fi
    grep -Fq "$(python3 -c 'import json; print(json.load(open("/matrix-data/fixtures/metadata.json"))["codex_version"])')" <<<"$(/usr/local/bin/codex-tg-codex --version)" || fail "managed codex wrapper version check failed"
    /opt/codex-tg/claude/current --version >/dev/null || fail "claude binary --version failed"
    assert_config_audit_normal
    run_real_selftest
    assert_health "${CANDIDATE}"

    # Confirm Mock Telegram Bot API received real calls from selftest + Gateway startup
    local tg_json
    tg_json=$(curl -fsS "${CENTER_URL}/_matrix/telegram/calls")
    PAYLOAD="$tg_json" python3 - <<'PY'
import json, os
counts = json.loads(os.environ["PAYLOAD"]).get("counts", {})
assert counts.get("deleteWebhook", 0) == 0, "unconfirmed webhook takeover"
for method in ("getMe", "getWebhookInfo", "setMyCommands", "sendMessage"):
    assert counts.get(method, 0) >= 1, f"Telegram {method} was not called: {counts}"
PY
    log "Mock Telegram API interactions verified (getMe/getWebhookInfo/setMyCommands/sendMessage)"
    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-a-install.log
    # A second one-time installer omits both modes and keys. It must preserve
    # the installed runtime and login without fetching Claude a second time.
    local old_claude
    old_claude=$(readlink -f /opt/codex-tg/claude/current)
    create_deployment "$CANDIDATE"
    curl -fsSL --noproxy '*' "$LAST_INSTALL_URL" -o /tmp/a-reinstall.sh
    if ! bash /tmp/a-reinstall.sh >/tmp/scenario-a-reinstall.log 2>&1; then
        diagnostic_tail /tmp/scenario-a-reinstall.log >&2
        fail 'A could not reinstall without explicit authentication fields'
    fi
    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-a-reinstall.log
    grep -qx 'CODEX_TG_AUTH="login"' /etc/codex-tg.env || fail 'A lost the retained login'
    grep -qx 'CODEX_TG_ENABLE_CLAUDE="1"' /etc/codex-tg.env || fail 'A disabled the retained engine'
    [ "$(readlink -f /opt/codex-tg/claude/current)" = "$old_claude" ] || fail 'A replaced the retained Claude CLI'
    assert_health "$CANDIDATE"
    log 'A preserved both engines and the CLI login during an unattended reinstall'
    real_check request
    snapshot_hashes /tmp/a-retained.json /etc/codex-tg.env /opt/codex-tg/data/credentials.json \
        /var/lib/codex-tg/.codex/config.toml /etc/codex-tg-release.pub
    python3 -I /matrix-src/installer/self_host.py uninstall
    assert_no_request_files
    if systemctl is-active --quiet codex-tg.service; then fail 'A service still active after uninstall'; fi
    python3 -I /matrix-src/installer/self_host.py install
    verify_hashes /tmp/a-retained.json
    assert_health "$CANDIDATE"
    real_check listener
    real_check journal
    log "Scenario A PASSED"
}

run_scenario_b() {
    log "Running Scenario B: Reinstall over legacy v2.4.1, preserve user data, clean legacy proxy units"

    # 1. Make the existing Bot identity explicit before starting the legacy Gateway.
    install -m 0600 /matrix-data/fixtures/overwrite.env /etc/codex-tg.env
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
EnvironmentFile=/etc/codex-tg.env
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
    systemctl daemon-reload
    systemctl enable --now codex-tg-proxy.service
    systemctl is-active --quiet codex-tg-proxy.service || fail "legacy proxy stub failed to start"
    systemctl enable --now codex-tg.service
    assert_legacy_health 2.4.1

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

    cat >/root/.codex/config.toml <<'TOML'
sandbox_mode = "read-only"
[mcp_servers.private]
command = "private-legacy-canary"
TOML
    mkdir -p /opt/codex-tg/data/claude /opt/codex-tg/data/permission-backups /opt/codex-tg/data/config-template-state
    printf '%s\n' '{"permissions":{"deny":["Read(/private/**)"]},"env":{"PRIVATE":"private-legacy-canary"}}' \
        >/opt/codex-tg/data/claude/settings.json
    printf '%s\n' 'private-legacy-canary' >/opt/codex-tg/data/permission-backups/legacy.toml
    printf '%s\n' 'private-legacy-canary' >/opt/codex-tg/data/config-template-state/codex.toml
    local preserved_files=(
        /root/.codex/config.toml
        /root/.codex/sessions/legacy-session.jsonl
        /root/.codex/memories/notes.md
        /root/.codex/auth.json
        /root/.codex/.env
        /root/.claude/projects/demo/history.jsonl
        /root/.claude/settings.local.json
        /root/my-business-app/main.py
    )
    snapshot_hashes /tmp/scenario-b-preserved.json "${preserved_files[@]}"

    # 4. Overwrite with a rotated token for the same Bot.
    install_from_center "${CANDIDATE}" /tmp/scenario-b-install.log || {
        diagnostic_tail /tmp/scenario-b-install.log >&2
        fail "Scenario B install.sh exited non-zero"
    }

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] \
        || fail "current symlink not upgraded to ${CANDIDATE}"
    assert_env_file_clean
    assert_config_audit_normal
    run_real_selftest
    assert_health "${CANDIDATE}"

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
    /opt/codex-tg/current/.venv/bin/python -I -B - <<'PY'
import json, pathlib, shlex, tomlkit
root = pathlib.Path('/opt/codex-tg')
config = pathlib.Path('/var/lib/codex-tg/.codex/config.toml')
assert tomlkit.loads(config.read_text())['sandbox_mode'] == 'read-only'
assert 'Read(/private/**)' in json.loads((root / 'data/claude/settings.json').read_bytes())['permissions']['deny']
for path in [config, *(root / 'data').rglob('*')]:
    if path.is_file():
        assert b'private-legacy-canary' not in path.read_bytes(), 'B exposed a private legacy file'
receipt = json.loads((root / 'installation.json').read_bytes())
saved = root / 'backups' / receipt['previous']
fixtures = pathlib.Path('/matrix-data/fixtures')
assert (saved / 'environment').read_bytes() == (fixtures / 'overwrite.env').read_bytes()
claim = json.loads((fixtures / 'claim-template.json').read_bytes())
active = dict(line.split('=', 1) for line in pathlib.Path('/etc/codex-tg.env').read_text().splitlines() if '=' in line)
assert shlex.split(active['TELEGRAM_BOT_TOKEN']) == [claim['telegram_bot_token']]
assert shlex.split(active['ALLOWED_USER_ID']) == [str(claim['allowed_user_id'])]
assert shlex.split(active['ALLOWED_CHAT_ID']) == [str(claim['allowed_chat_id'])]
assert (saved / 'legacy-config.toml').read_bytes() == pathlib.Path('/root/.codex/config.toml').read_bytes()
assert (saved / 'data/permission-backups/legacy.toml').read_text().strip() == 'private-legacy-canary'
PY
    log "B rotated the same Bot token, retained its owner and backed up the prior environment"
    log "B preserved 8 personal files, read-only and deny rules, without copying private configuration"

    # 7. Administrator snapshots live outside both the personal and service home.
    local codex_backups opt_backups
    codex_backups=$(find /opt/codex-tg/backups -name legacy-auth.json -type f | wc -l)
    opt_backups=$(find /opt/codex-tg/backups -mindepth 1 -maxdepth 1 -type d | wc -l)
    [ "$codex_backups" -ge 1 ] || fail "missing protected backup of old auth.json"
    [ "$opt_backups" -ge 1 ] || fail "missing backup snapshot in /opt/codex-tg/backups"
    log "Backup snapshots verified (codex=$codex_backups, opt=$opt_backups)"

    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-b-install.log
    real_check journal
    log "Scenario B PASSED"
}

run_scenario_c() {
    log "Running Scenario C: Tampered signatures / SHA-256 interception with zero damage to v${CANDIDATE}"

    install_from_center "${CANDIDATE}" /tmp/scenario-c-base.log || {
        diagnostic_tail /tmp/scenario-c-base.log >&2
        fail "Scenario C baseline ${CANDIDATE} install failed"
    }
    assert_health "${CANDIDATE}"
    run_real_selftest

    local managed_files=(
        /etc/codex-tg.env
        /var/lib/codex-tg/.codex/config.toml
        /opt/codex-tg/data/claude/settings.json
        /etc/systemd/system/codex-tg.service
        /etc/systemd/system/codex-tg-update@.service
        /etc/systemd/system/codex-tg-update-request.socket
        /etc/systemd/system/codex-tg-update-request@.service
        /usr/local/bin/codex-tg-update-request
        /opt/codex-tg/installation.json
        /usr/local/bin/codex-tg-updater
        /etc/codex-tg-release.pub
        /usr/local/bin/codex-tg-codex
    )
    snapshot_hashes /tmp/scenario-c-baseline.json "${managed_files[@]}"

    # C1: Tampered codex-tg-${PATCH_VERSION}.json.sig
    log "C1: Testing tampered codex-tg-${PATCH_VERSION}.json.sig interception"
    set_center_control "${PATCH_VERSION}" bad-release-sig
    if install_from_center "${PATCH_VERSION}" /tmp/scenario-c1.log; then
        fail "C1 unexpectedly succeeded with tampered release manifest signature"
    fi
    grep -Eq 'Ed25519 .*manifest' /tmp/scenario-c1.log || fail 'c1 failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "C1 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health "${CANDIDATE}"

    # C2: Tampered components.json.sig
    log "C2: Testing tampered components.json.sig interception"
    set_center_control "${PATCH_VERSION}" bad-components-sig
    if install_from_center "${PATCH_VERSION}" /tmp/scenario-c2.log; then
        fail "C2 unexpectedly succeeded with tampered components.json.sig"
    fi
    grep -Eq 'Ed25519 .*components' /tmp/scenario-c2.log || fail 'c2 failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "C2 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health "${CANDIDATE}"

    # C3: Tampered codex-tg-${PATCH_VERSION}.tar.gz (broken SHA-256)
    log "C3: Testing tampered codex-tg-${PATCH_VERSION}.tar.gz SHA-256 interception"
    set_center_control "${PATCH_VERSION}" bad-tarball-sha256
    if install_from_center "${PATCH_VERSION}" /tmp/scenario-c3.log; then
        fail "C3 unexpectedly succeeded with tampered tarball SHA-256"
    fi
    grep -Eq 'SHA-256 .*校验|SHA-256 mismatch' /tmp/scenario-c3.log || fail 'c3 failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "C3 altered current symlink"
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health "${CANDIDATE}"

    # C4a: Updater --mode normal against tampered latest.json.sig
    log "C4a: Testing codex-tg-updater --mode normal against tampered latest.json.sig"
    set_center_control "${PATCH_VERSION}" bad-latest-sig
    real_check tamper
    if /usr/local/bin/codex-tg-updater --mode normal >/tmp/scenario-c4a.log 2>&1; then
        fail "C4a updater unexpectedly succeeded with tampered latest.json.sig"
    fi
    grep -Eq 'signature verification failed' /tmp/scenario-c4a.log || fail 'c4a failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "C4a altered current symlink"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", "expected FAILED update status"
PY
    assert_health "${CANDIDATE}"

    # C4b: Updater --mode codex against tampered components.json.sig
    log "C4b: Testing codex-tg-updater --mode codex against tampered components.json.sig"
    set_center_control "${PATCH_VERSION}" bad-components-sig
    if /usr/local/bin/codex-tg-updater --mode codex >/tmp/scenario-c4b.log 2>&1; then
        fail "C4b updater unexpectedly succeeded with tampered components.json.sig"
    fi
    grep -Eq 'signature verification failed' /tmp/scenario-c4b.log || fail 'c4b failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "C4b altered current symlink"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", "expected FAILED update status"
PY
    verify_hashes /tmp/scenario-c-baseline.json
    assert_health "${CANDIDATE}"
    run_real_selftest
    real_check journal
    log "Scenario C PASSED"
}

run_scenario_d() {
    log "Running Scenario D: Simulated selftest failure -> automatic atomic rollback (installer + updater)"

    install_from_center "${CANDIDATE}" /tmp/scenario-d-base.log || {
        diagnostic_tail /tmp/scenario-d-base.log >&2
        fail "Scenario D baseline ${CANDIDATE} install failed"
    }
    assert_health "${CANDIDATE}"
    run_real_selftest

    local managed_files=(
        /etc/codex-tg.env
        /var/lib/codex-tg/.codex/config.toml
        /opt/codex-tg/data/claude/settings.json
        /etc/systemd/system/codex-tg.service
        /etc/systemd/system/codex-tg-update@.service
        /etc/systemd/system/codex-tg-update-request.socket
        /etc/systemd/system/codex-tg-update-request@.service
        /usr/local/bin/codex-tg-update-request
        /opt/codex-tg/installation.json
        /usr/local/bin/codex-tg-updater
        /etc/codex-tg-release.pub
        /etc/codex-tg-config.pub
        /usr/local/bin/codex-tg-codex
    )
    snapshot_hashes /tmp/scenario-d-baseline.json "${managed_files[@]}"

    # D1: Installer upgrade ${CANDIDATE} -> ${PATCH_VERSION} with CODEX_TG_FORCE_SELFTEST_FAIL=1 must roll back atomically
    log "D1: Testing install.sh automatic atomic rollback on forced selftest failure"
    set_center_control "${PATCH_VERSION}" none
    create_deployment "${PATCH_VERSION}"
    local d1_script="/tmp/install-d1.sh"
    curl -fsSL --noproxy '*' "$LAST_INSTALL_URL" -o "$d1_script"
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 bash "$d1_script" --auth login --with-claude >/tmp/scenario-d1.log 2>&1; then
        fail "D1 install.sh unexpectedly succeeded despite CODEX_TG_FORCE_SELFTEST_FAIL=1"
    fi
    grep -Eq 'CODEX_TG_FORCE_SELFTEST_FAIL' /tmp/scenario-d1.log || fail 'd1 failed before the intended check'

    local d1_dep_json
    d1_dep_json=$(curl -fsS "${CENTER_URL}/_matrix/deployments/${LAST_DEPLOY_ID}")
    PAYLOAD="$d1_dep_json" python3 - <<'PY'
import json, os
dep = json.loads(os.environ["PAYLOAD"])
finish = dep.get("finish")
assert isinstance(finish, dict) and finish.get("success") is False, f"expected finish(success=false): {finish}"
PY
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] \
        || fail "D1 did not roll back /opt/codex-tg/current to ${CANDIDATE}"
    verify_hashes /tmp/scenario-d-baseline.json
    assert_health "${CANDIDATE}"
    run_real_selftest
    log "D1 installer atomic rollback verified"

    # D2: Updater --mode normal from ${CANDIDATE} -> ${PATCH_VERSION} with CODEX_TG_FORCE_SELFTEST_FAIL=1 must roll back cleanly
    log "D2: Testing codex-tg-updater --mode normal automatic rollback on forced selftest failure"
    set_center_control "${PATCH_VERSION}" none
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 /usr/local/bin/codex-tg-updater --mode normal \
        >/tmp/scenario-d2.log 2>&1; then
        fail "D2 updater unexpectedly succeeded despite CODEX_TG_FORCE_SELFTEST_FAIL=1"
    fi
    grep -Eq 'CODEX_TG_FORCE_SELFTEST_FAIL' /tmp/scenario-d2.log || fail 'd2 failed before the intended check'

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] \
        || fail "D2 did not preserve/roll back /opt/codex-tg/current to ${CANDIDATE}"
    verify_hashes /tmp/scenario-d-baseline.json
    [ -f /opt/codex-tg/data/update-status.json ] || fail "D2 missing update-status.json"
    [ "$(stat -c %a /opt/codex-tg/data/update-status.json)" = "600" ] \
        || fail "D2 update-status.json mode is not 600"
    python3 - <<'PY'
import json, pathlib
data = json.loads(pathlib.Path("/opt/codex-tg/data/update-status.json").read_text(encoding="utf-8"))
assert data.get("state") == "FAILED", "D2 expected update-status FAILED"
PY
    assert_health "${CANDIDATE}"
    run_real_selftest
    log 'D2a verified rejection before switching. D2b will reject a ready candidate after switching.'
    if /opt/codex-tg/current/.venv/bin/python -I -B - "$PATCH_VERSION" "$CANDIDATE" "$CENTER_PORT" >/tmp/scenario-d2b.log 2>&1 <<'PY'
import http.client, json, sqlite3, sys, time
from contextlib import closing
from pathlib import Path
base = Path('/opt/codex-tg')
sys.path.insert(0, str((base / 'current').resolve()))
from codex_tg.updater.cli import main
from codex_tg.updater.workflows import UpdaterService
original = UpdaterService._default_wait_healthy
poll_count = None


def matrix(action=None):
    with closing(http.client.HTTPConnection('127.0.0.1', int(sys.argv[3]), timeout=10)) as client:
        if action:
            client.request('POST', '/_matrix/telegram/update', json.dumps({'action': action}),
                           {'Content-Type': 'application/json'})
        else:
            client.request('GET', '/_matrix/telegram/calls')
        response = client.getresponse()
        assert response.status == 200
        return json.loads(response.read())


def probe(self, version):
    global poll_count
    payload = original(self, version)
    assert (base / 'current/VERSION').read_text().strip() == version == payload['version']
    assert (base / 'pending.json').is_file()
    assert payload.get('activation_pending') is True
    if version == sys.argv[1]:
        print('MATRIX_NEW_RELEASE_READY', flush=True)
        poll_count = matrix()['counts'].get('getUpdates', 0)
        assert matrix('status')['ok'] is True
        # More than two mock long-poll windows. Neither generation can confirm
        # the message until the manager has finished restoring the snapshot.
        time.sleep(1.5)
        assert matrix()['counts'].get('getUpdates', 0) == poll_count
        with closing(sqlite3.connect('file:/opt/codex-tg/data/gateway.db?mode=ro', uri=True)) as db:
            assert db.execute('SELECT count(*) FROM inbound_updates WHERE update_id=100001').fetchone() == (0,)
        print('MATRIX_INBOX_DEFERRED', flush=True)
        raise RuntimeError('MATRIX_REJECT_AFTER_SWITCH')
    assert version == sys.argv[2] and poll_count is not None
    assert matrix()['counts'].get('getUpdates', 0) == poll_count
    print('MATRIX_OLD_RELEASE_READY', flush=True)
    return payload

UpdaterService._default_wait_healthy = probe
raise SystemExit(main(['--mode', 'normal']))
PY
    then
        fail 'D2b accepted a forced post-switch probe failure'
    fi
    grep -qx MATRIX_NEW_RELEASE_READY /tmp/scenario-d2b.log || fail 'D2b never reached the ready patch'
    grep -qx MATRIX_INBOX_DEFERRED /tmp/scenario-d2b.log || fail 'D2b consumed input before commit'
    grep -qx MATRIX_OLD_RELEASE_READY /tmp/scenario-d2b.log || fail 'D2b never verified the recovered release'
    [ ! -e /opt/codex-tg/pending.json ] || fail 'D2b recovery still pending'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] || fail 'D2b pointer changed'
    python3 -I - <<'PY'
import json, pathlib, sqlite3, time
from contextlib import closing
status = json.loads(pathlib.Path('/opt/codex-tg/data/update-status.json').read_bytes())
assert status['state'] == 'FAILED' and 'MATRIX_REJECT_AFTER_SWITCH' in status['detail']
deadline = time.monotonic() + 90
with closing(sqlite3.connect('file:/opt/codex-tg/data/gateway.db?mode=ro', uri=True)) as db:
    while time.monotonic() < deadline:
        item = db.execute('SELECT state FROM inbound_updates WHERE update_id=100001').fetchall()
        if item == [('DONE',)]:
            assert db.execute("SELECT value FROM meta WHERE key='telegram_offset'").fetchone() == ('100002',)
            assert db.execute('SELECT count(*) FROM tasks').fetchone() == (0,)
            print('Restored service handled the pending /status with offset 100002 and zero tasks')
            break
        time.sleep(.25)
    else:
        raise RuntimeError('Restored service did not finish the pending status command')
PY
    verify_hashes /tmp/scenario-d-baseline.json
    assert_health "${CANDIDATE}"
    real_check listener
    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-d*.log
    log 'D2b verified rollback after a real switch and both health probes'
    real_check journal
    log "Scenario D PASSED"
}

run_scenario_e() {
    log "Running Scenario E: Realistic v2.4.1 in-place migration via migrate-v3.sh (E3 preflight -> E2 rollback -> E1 migrate)"

    local bot_token codex_key claude_key
    # Generate fixed synthetic credentials for both the historical inputs and all comparisons.
    printf -v codex_key 'sk-%s-secret-%d' legacy-codex 999
    printf -v claude_key 'sk-ant-%s-secret-%d' legacy 888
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
CODEX_TG_API_KEY=${codex_key}
CODEX_TG_BASE_URL=https://relay.example.com/v1
ANTHROPIC_BASE_URL=https://claude-relay.example.com
ANTHROPIC_API_KEY=${claude_key}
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

    cat >/opt/codex-tg/data/credentials.json <<JSON
{
  "active": {
    "codex": "rev-legacy-codex",
    "claude": "rev-legacy-claude"
  },
  "versions": {
    "rev-legacy-codex": {
      "engine": "codex",
      "base_url": "https://relay.example.com/v1",
      "api_key": "${codex_key}",
      "auth": "api_key"
    },
    "rev-legacy-claude": {
      "engine": "claude",
      "base_url": "https://claude-relay.example.com",
      "api_key": "${claude_key}",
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

    systemctl daemon-reload
    systemctl enable --now codex-tg-proxy.service
    systemctl is-active --quiet codex-tg-proxy.service || fail "E seed: codex-tg-proxy.service failed to start"
    systemctl enable --now codex-tg.service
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

    # Switch mock center release to ${CANDIDATE} and fetch public migrate-v3.sh
    set_center_control "${CANDIDATE}" none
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
    [ ! -e "/opt/codex-tg/releases/${CANDIDATE}" ] || fail "E3 unexpectedly created /opt/codex-tg/releases/${CANDIDATE}"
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
    grep -Eq 'CODEX_TG_FORCE_SELFTEST_FAIL' /tmp/scenario-e2.log || fail 'e2 failed before the intended check'
    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/2.4.1" ] \
        || fail "E2 did not roll back /opt/codex-tg/current to 2.4.1"
    verify_hashes /tmp/scenario-e-full.json
    [ ! -e /etc/codex-tg-config.pub ] || fail "E2 left /etc/codex-tg-config.pub behind after rollback"
    systemctl is-active --quiet codex-tg-proxy.service \
        || fail "E2 did not restore active codex-tg-proxy.service"
    assert_legacy_health 2.4.1
    log "E2 byte-for-byte atomic rollback to v2.4.1 verified"

    # E1: Full in-place migration v2.4.1 -> v${CANDIDATE}
    log "E1: Running normal v2.4.1 -> v${CANDIDATE} in-place migration"
    bash /tmp/migrate-v3.sh >/tmp/scenario-e1.log 2>&1 || {
        diagnostic_tail /tmp/scenario-e1.log >&2
        fail "E1 migrate-v3.sh exited non-zero"
    }

    [ "$(readlink -f /opt/codex-tg/current)" = "/opt/codex-tg/releases/${CANDIDATE}" ] \
        || fail "E1 current symlink does not point to ${CANDIDATE}"
    assert_health "${CANDIDATE}"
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
    FIXTURE_CODEX="$codex_key" FIXTURE_CLAUDE="$claude_key" BOT_TOKEN="$bot_token" python3 - <<'PY'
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
    "CODEX_TG_API_KEY": os.environ["FIXTURE_CODEX"],
    "CODEX_TG_BASE_URL": "https://relay.example.com/v1",
    "ANTHROPIC_BASE_URL": "https://claude-relay.example.com",
    "ANTHROPIC_API_KEY": os.environ["FIXTURE_CLAUDE"],
    "CODEX_TG_CONFIG_PUBLIC_KEY": "/etc/codex-tg-config.pub",
    "CODEX_TG_BOT_LANGUAGE": "zh-CN",
    "CODEX_TG_EXECUTION_MODE": "workspace",
    "CODEX_TG_TIMEZONE": "Asia/Shanghai",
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

    # Verify the migrated service config restored real relay base_url and stripped all legacy keys
    /opt/codex-tg/current/.venv/bin/python - <<'PY'
import pathlib
import tomlkit

text = pathlib.Path("/var/lib/codex-tg/.codex/config.toml").read_text(encoding="utf-8")
doc = tomlkit.parse(text)
base_url = doc["model_providers"]["codex_tg"]["base_url"]
assert base_url == "https://relay.example.com/v1", f"unexpected codex base_url: {base_url!r}"
for forbidden in ("127.0.0.1", "multi_agent =", "supports_websockets = false", "1050000"):
    assert forbidden not in text, f"legacy codex config remnant found: {forbidden}"
assert "tavily" not in text.lower(), "legacy tavily remnant found in config.toml"
PY
    log "E1 service config.toml verified (real relay base_url restored, zero legacy remnants)"

    # Verify byte-level SHA-256 preservation of all user data files
    verify_hashes /tmp/scenario-e-user.json
    log "E1 user credentials, auth.json, Codex/Claude sessions, and uploads SHA-256 preserved"

    # Verify gateway.db schema v6 migration + workspace & dm_cwd_sessions backfill
    python3 - <<'PY'
import sqlite3

conn = sqlite3.connect("/opt/codex-tg/data/gateway.db")
try:
    ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert int(ver) == 6, f"expected gateway.db schema 6, got {ver}"
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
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
        diagnostic_tail /tmp/scenario-e1-updater.log >&2
        fail "E1 new codex-tg-updater --mode normal failed"
    }
    log "E1 new /usr/local/bin/codex-tg-updater --mode normal passed"

    # Verify idempotent repeat invocation without --force exits 0 and points user to /update
    bash /tmp/migrate-v3.sh >/tmp/scenario-e1-repeat.log 2>&1 || {
        diagnostic_tail /tmp/scenario-e1-repeat.log >&2
        fail "E1 repeat migrate-v3.sh without --force exited non-zero"
    }
    grep -q '/update check' /tmp/scenario-e1-repeat.log \
        || fail "E1 repeat migrate-v3.sh did not advise using /update"
    log "E1 repeat migrate-v3.sh idempotency guard verified"

    # Strict zero-secret-leakage verification across all Scenario E logs, gateway logs, service log, and /health
    local e_health_json=""
    e_health_json=$(curl -fsS --noproxy '*' "http://127.0.0.1:17654/health" 2>/dev/null || true)
    FIXTURE_CODEX="$codex_key" FIXTURE_CLAUDE="$claude_key" BOT_TOKEN="$bot_token" HEALTH_JSON="$e_health_json" python3 - \
        /tmp/scenario-e3.log /tmp/scenario-e2.log /tmp/scenario-e1.log \
        /tmp/scenario-e1-updater.log /tmp/scenario-e1-repeat.log <<'PY'
import os, pathlib, sys

secrets = [
    os.environ["BOT_TOKEN"],
    os.environ["FIXTURE_CODEX"],
    os.environ["FIXTURE_CLAUDE"],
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
    real_check journal
    log "Scenario E PASSED"
}


assert_service_boundaries() {
    local pid
    if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then
        pid=$(systemctl show --value --property=MainPID codex-tg.service)
        [ "$(systemctl show --value --property=User codex-tg.service)" = codex-tg ] || fail 'wrong effective unit User'
        [ "$(systemctl show --value --property=NoNewPrivileges codex-tg.service)" = yes ] || fail 'NoNewPrivileges inactive'
    else
        pid=$(cat /run/fake-systemd/codex-tg.service.pid)
    fi
    python3 - "$pid" <<'PY'
import os, pathlib, pwd, sys
pid = int(sys.argv[1])
assert pid > 1
uid = pwd.getpwnam('codex-tg').pw_uid
proc = pathlib.Path('/proc') / str(pid)
assert proc.stat().st_uid == uid != 0
status = (proc / 'status').read_text()
assert next(x for x in status.splitlines() if x.startswith('Uid:')).split()[1:] == [str(uid)] * 4
assert int(next(x for x in status.splitlines() if x.startswith('CapEff:')).split()[1],16) == 0
if os.environ.get('MATRIX_REAL_SYSTEMD') == '1':
    assert next(x for x in status.splitlines() if x.startswith('NoNewPrivs:')).split()[1] == '1'
# Read the process environment as the same user in unprivileged Docker containers.
for name in ('/opt/codex-tg','/opt/codex-tg/current','/opt/codex-tg/current/.venv',
             '/etc/codex-tg.env','/usr/local/bin/codex-tg-updater','/usr/local/bin/codex-tg-codex',
             '/etc/systemd/system/codex-tg.service','/etc/systemd/system/codex-tg-update@.service'):
    st = pathlib.Path(name).stat()
    assert not st.st_uid and not st.st_mode & 0o022, name
for name in ('/var/lib/codex-tg', '/var/lib/codex-tg/.codex', '/var/lib/codex-tg/workspaces',
             '/opt/codex-tg/data', '/opt/codex-tg/data/gateway.db', '/opt/codex-tg/logs'):
    st = pathlib.Path(name).stat()
    assert st.st_uid == uid and not st.st_mode & 0o077, name
PY
    setpriv --reuid=codex-tg --regid=codex-tg --clear-groups python3 - "$pid" <<'PY'
import os, pathlib, sys
for path in ('/opt/codex-tg', '/opt/codex-tg/current', '/opt/codex-tg/current/.venv',
             '/usr/local/bin/codex-tg-updater', '/etc/systemd/system/codex-tg.service', '/etc/codex-tg.env'):
    assert not os.access(path, os.W_OK), path
assert not os.access('/etc/codex-tg.env', os.R_OK)
assert not os.access('/opt/codex-tg/backups', os.R_OK)
root = pathlib.Path('/var/lib/codex-tg/workspaces')
assert os.access(root, os.W_OK)
proc = pathlib.Path('/proc') / sys.argv[1]
env = dict(line.split(b'=',1) for line in (proc / 'environ').read_bytes().split(b'\0') if b'=' in line)
assert env[b'HOME'] == b'/var/lib/codex-tg'
assert env[b'CODEX_HOME'] == b'/var/lib/codex-tg/.codex'
assert env[b'CODEX_TG_EXECUTION_MODE'] == b'workspace'
assert env[b'CODEX_TG_WORKSPACE_ROOT'] == bytes(root)
assert (proc / 'cwd').resolve() == root
PY
    log "Verified process UID, capabilities, HOME, workspace and file ownership"
}

run_scenario_f() {
    log "Scenario F: actual 3.2.0 Gateway and installer -> $CANDIDATE"
    install_from_center 3.2.0 /tmp/scenario-f-legacy.log || { diagnostic_tail /tmp/scenario-f-legacy.log 30 >&2; fail 'F historical install failed'; }
    assert_health 3.2.0
    systemctl stop codex-tg.service
    /opt/codex-tg/current/.venv/bin/python -I -B - <<'PY'
import sys, time
from pathlib import Path
sys.path.insert(0, '/opt/codex-tg/current')
import codex_tg
from codex_tg.backups import Backups
from codex_tg.credentials import Credentials
from codex_tg.storage import UnifiedStorage, make_topic_workspace_key
assert codex_tg.__version__ == '3.2.0'
root = Path('/opt/codex-tg/data')
now = int(time.time())
project = Path('/srv/v320-maintainer')
project.mkdir()
(project / 'previous').mkdir()
(project / 'topic').mkdir()
(project / 'README.md').write_text('legacy worktree\n')
with UnifiedStorage(root / 'gateway.db') as storage:
    sessions = storage.sessions
    sessions.upsert_workspace('dm:10001', chat_id=10001, cwd=str(project), session_id='thread-v320')
    sessions.set_dm_cwd_session(10001, 'codex', str(project), 'thread-v320')
    sessions.set_dm_cwd_session(10001, 'codex', str(project / 'previous'), 'previous-v320')
    sessions.bind_group(-10007, 10001, 'Matrix group')
    sessions.upsert_workspace(make_topic_workspace_key(-10007, 12), chat_id=-10007, topic_id=12,
                              engine='claude', cwd=str(project / 'topic'), session_id='topic-v320')
    with storage.db.transaction() as conn:
        assert conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] == 6
        conn.execute("INSERT INTO tasks(chat_id,user_id,workspace_key,text,status,created_at,completed_at,final_response,cwd) VALUES(10001,10001,'dm:10001','legacy task','DONE',?,?,'preserved output',?)",(now,now,str(project)))
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('matrix-v320','retained')")
vault = Credentials(root / 'credentials.json')
previous = vault.save('codex', 'https://previous.example.invalid/v1', 'matrix-synthetic-v320-previous')
active = vault.save('codex', 'https://api.example.invalid/v1', 'matrix-synthetic-v320')
assert previous != active and set(vault.data['versions']) == {previous, active}
assert vault.current_ref('codex') == active and not vault.current_ref('claude')
(root / 'uploads').mkdir(exist_ok=True)
(root / 'uploads/v320.txt').write_text('legacy upload\n')
Path('/root/.codex/auth.json').write_text('{"test":"owner-only-matrix-v320"}')
old = Backups(root, codex_home=Path('/root/.codex'))
item = old.create('matrix-before-migration')
assert old.read(item.name)['files']['environment']
Path('/tmp/f-old-backup').write_text(item.name)
Path('/tmp/f-old-backup').chmod(0o644)
PY
    snapshot_hashes /tmp/f-user.json /root/.codex/auth.json /root/.codex/config.toml /srv/v320-maintainer/README.md \
        /opt/codex-tg/data/uploads/v320.txt /opt/codex-tg/data/inbox.key /opt/codex-tg/data/codex-pre-instructions.txt
    snapshot_hashes /tmp/f-credentials.json /opt/codex-tg/data/credentials.json
    snapshot_hashes /tmp/f-before.json /etc/codex-tg.env /opt/codex-tg/data/gateway.db \
        /opt/codex-tg/data/backup.key "/opt/codex-tg/data/backups/$(cat /tmp/f-old-backup)" \
        /etc/systemd/system/codex-tg.service /etc/systemd/system/codex-tg-update@.service /usr/local/bin/codex-tg-updater
    set_center_control "$CANDIDATE" none
    curl -fsS "$CENTER_URL/codex-deploy/migrate-v3.sh" -o /tmp/f-migrate.sh
    if CODEX_TG_FORCE_SELFTEST_FAIL=1 bash /tmp/f-migrate.sh >/tmp/scenario-f-fail.log 2>&1; then
        fail 'F forced self-test failure committed a release'
    fi
    grep -q 'CODEX_TG_FORCE_SELFTEST_FAIL' /tmp/scenario-f-fail.log || fail 'F did not reach injected failure'
    verify_hashes /tmp/f-user.json
    verify_hashes /tmp/f-credentials.json
    verify_hashes /tmp/f-before.json
    [ "$(readlink -f /opt/codex-tg/current)" = /opt/codex-tg/releases/3.2.0 ] || fail 'F rollback target mismatch'
    if systemctl is-active --quiet codex-tg.service; then fail 'F rollback enabled an inactive service'; fi
    assert_no_request_files
    bash /tmp/f-migrate.sh >/tmp/scenario-f-upgrade.log 2>&1 || { diagnostic_tail /tmp/scenario-f-upgrade.log 40 >&2; fail 'F migration failed'; }
    assert_health "$CANDIDATE"
    verify_hashes /tmp/f-user.json
    verify_hashes /tmp/f-credentials.json
    [ ! -e /var/lib/codex-tg/.codex/auth.json ] || fail 'Personal root login was copied to the service'
    python3 -I -B - <<'PY'
import pathlib, shlex, sqlite3, sys
sys.path.insert(0, '/matrix-bin')
from check_legacy_restore import verify_history
config = dict(shlex.split(line)[0].split('=',1) for line in pathlib.Path('/etc/codex-tg.env').read_text().splitlines() if '=' in line)
for name, expected in [('CODEX_TG_BOT_LANGUAGE','zh-CN'), ('CODEX_TG_TIMEZONE','Asia/Shanghai'),
                       ('CODEX_TG_EXECUTION_MODE','workspace'),('ALLOWED_USER_ID','10001'),('ALLOWED_CHAT_ID','10001')]:
    assert config.get(name) == expected, name
assert 'danger-full-access' not in pathlib.Path('/var/lib/codex-tg/.codex/config.toml').read_text()
assert 'bypassPermissions' not in pathlib.Path('/opt/codex-tg/data/claude/settings.json').read_text()
with sqlite3.connect('/opt/codex-tg/data/gateway.db') as db:
    verify_history(db, pathlib.Path('/srv/v320-maintainer'))
PY
    real_check listener
    systemctl stop codex-tg.service
    verify_hashes /tmp/f-credentials.json
    snapshot_hashes /tmp/f-admin.json /etc/codex-tg.env /opt/codex-tg/data/inbox.key \
        /var/lib/codex-tg/.codex/config.toml /opt/codex-tg/data/claude/settings.json
    setpriv --reuid=codex-tg --regid=codex-tg --clear-groups env HOME=/var/lib/codex-tg \
        CODEX_HOME=/var/lib/codex-tg/.codex /opt/codex-tg/current/.venv/bin/python -I -B - <<'PY'
import base64, json, os, pwd, sqlite3, sys
from pathlib import Path
sys.path[:0] = ['/opt/codex-tg/current', '/matrix-bin']
from check_legacy_restore import verify_history, verify_restored_credentials
from codex_tg.backups import Backups
from codex_tg.credentials import Credentials
assert os.geteuid() == pwd.getpwnam('codex-tg').pw_uid != 0
assert not os.access('/etc/codex-tg.env', os.R_OK) and not os.access('/opt/codex-tg/backups', os.R_OK)
data = Path('/opt/codex-tg/data')
home = Path('/var/lib/codex-tg')
backup = Backups(data, codex_home=home / '.codex', workspace_root=home / 'workspaces', managed_environment=True)
assert not (data / 'backups' / Path('/tmp/f-old-backup').read_text()).exists()
credentials = data / 'credentials.json'
old = credentials.read_bytes()
item = backup.create('matrix-managed')
assert item.stat().st_uid == os.geteuid() and not item.stat().st_mode & 0o077
files = backup.read(item.name)['files']
assert 'environment' not in files and 'inbox-key' not in files
assert base64.b64decode(files['credentials'], validate=True) == old
with sqlite3.connect(data / 'gateway.db') as db:
    db.execute("UPDATE meta SET value='en' WHERE key LIKE 'locale:%'")
    db.execute("UPDATE meta SET value='UTC' WHERE key LIKE 'timezone:%'")
    db.execute("DELETE FROM dm_cwd_sessions WHERE chat_id=10001")
    db.execute("UPDATE authorized_groups SET active=0 WHERE chat_id=-10007")
credentials.write_bytes(b'{"versions":{},"active":{}}')
before = backup.restore(item.name, 10001, 10001)
assert before.is_file() and before != item
verify_restored_credentials(old, credentials.read_bytes())
assert Credentials(credentials).get('claude') == {}
assert json.loads((data / 'restore-status.json').read_bytes())['state'] == 'RESTORED'
with sqlite3.connect(data / 'gateway.db') as db:
    verify_history(db, Path('/srv/v320-maintainer'))
PY
    python3 -I - <<'PY'
import json, pathlib
root = pathlib.Path('/opt/codex-tg')
private = root / 'backups' / json.loads((root / 'installation.json').read_bytes())['previous']
assert (private / 'data/backups' / pathlib.Path('/tmp/f-old-backup').read_text()).is_file()
assert (private / 'data/backup.key').read_bytes() != (root / 'data/backup.key').read_bytes()
PY
    verify_hashes /tmp/f-admin.json
    verify_hashes /tmp/f-user.json
    snapshot_hashes /tmp/f-restored.json /opt/codex-tg/data/credentials.json
    log 'F managed restore verified Codex history, disabled Claude, DM, Topic, preferences, environment and inbox key'
    systemctl restart codex-tg.service
    assert_health "$CANDIDATE"
    verify_hashes /tmp/f-restored.json
    verify_hashes /tmp/f-admin.json
    verify_hashes /tmp/f-user.json
    python3 -I /matrix-src/installer/self_host.py rollback --accept-rollback
    assert_no_request_files
    verify_hashes /tmp/f-user.json
    verify_hashes /tmp/f-credentials.json
    verify_hashes /tmp/f-before.json
    [ "$(readlink -f /opt/codex-tg/current)" = /opt/codex-tg/releases/3.2.0 ] || fail 'F explicit rollback target mismatch'
    if systemctl is-active --quiet codex-tg.service; then fail 'F explicit rollback started an inactive service'; fi
    systemctl restart codex-tg.service
    assert_legacy_health 3.2.0
    assert_no_secrets_leaked "$LAST_DEPLOY_ID" "$LAST_CLAIM_TOKEN" /tmp/scenario-f-*.log
    real_check journal
    log 'Scenario F PASSED (including explicit rollback to the legacy service)'
}

run_scenario_g() {
    log 'Scenario G: reviewed source, Codex only, no Deployment Center or release keys'
    local entry=/matrix-src/installer/self_host.py
    export CODEX_TG_LANGUAGE=en
    python3 -I "$entry" preflight
    python3 - <<'PY'
import json, pathlib
secret = json.loads(pathlib.Path('/matrix-data/fixtures/claim-template.json').read_bytes())['telegram_bot_token']
p = pathlib.Path('/tmp/matrix-local.json')
p.write_text(json.dumps({'telegram_bot_token':secret,'owner_id':10001,'api_key':'matrix-synthetic-official'}))
p.chmod(0o600)
PY
    curl -fsS -H 'Content-Type: application/json' -d '{"webhook_active":true}' "$CENTER_URL/_matrix/control" >/dev/null
    python3 -I "$entry" verify-bot --config /tmp/matrix-local.json
    if python3 -I "$entry" install --auth api --config /tmp/matrix-local.json >/tmp/scenario-g-webhook.log 2>&1; then
        fail 'G installed over an active webhook'
    fi
    grep -q WEBHOOK_PRESENT /tmp/scenario-g-webhook.log || fail 'G did not report an existing webhook'
    if python3 -I "$entry" takeover --config /tmp/matrix-local.json --confirm-bot wrong_bot; then
        fail 'G accepted the wrong confirmation'
    fi
    [ ! -e /opt/codex-tg ] || fail 'G webhook conflict mutated installation'
    curl -fsS "$CENTER_URL/_matrix/telegram/calls" | python3 -c '
import json, sys
state = json.load(sys.stdin)
assert state["webhook_active"] and not state["counts"].get("deleteWebhook")
'
    python3 -I "$entry" takeover --config /tmp/matrix-local.json --confirm-bot codex_tg_matrix_bot
    python3 -I "$entry" install --auth api --config /tmp/matrix-local.json
    curl -fsS "$CENTER_URL/_matrix/telegram/calls" | python3 -c '
import json, sys
state = json.load(sys.stdin)
assert not state["webhook_active"] and state["kept_pending_updates"] == [True]
assert state["counts"]["getWebhookInfo"] >= 6 and state["counts"]["deleteWebhook"] == 1
'
    python3 - <<'PY'
import json, pathlib, shlex, sqlite3
settings = dict(shlex.split(line)[0].split('=', 1) for line in pathlib.Path('/etc/codex-tg.env').read_text().splitlines())
assert 'CODEX_TG_BOT_LANGUAGE' not in settings and 'CODEX_TG_LANGUAGE' not in settings
assert settings['CODEX_TG_AUTH'] == 'api_key' and settings['CODEX_TG_ENABLE_CLAUDE'] == '0'
assert settings['CODEX_TG_BASE_URL'] == 'https://api.openai.com/v1'
vault = json.loads(pathlib.Path('/opt/codex-tg/data/credentials.json').read_bytes())
assert vault['versions'][vault['active']['codex']]['base_url'] == settings['CODEX_TG_BASE_URL']
with sqlite3.connect('/opt/codex-tg/data/gateway.db') as db:
    assert db.execute("SELECT value FROM meta WHERE key='locale:dm:10001'").fetchone() is None
PY
    assert_health "$CANDIDATE" codex
    if [ "${MATRIX_REAL_SYSTEMD:-0}" = 1 ]; then
        systemctl stop codex-tg.service
        python3 -I -B /matrix-bin/check_local_binding.py
        systemctl start codex-tg.service
        assert_health "$CANDIDATE" codex
        python3 -I -B /matrix-bin/check_local_binding.py --verify-restart
    fi
    if [ -e /etc/codex-tg-release.pub ] || [ -e /opt/codex-tg/claude/current ]; then
        fail 'unexpected remote source or Claude installation'
    fi
    snapshot_hashes /tmp/g-before.json /etc/codex-tg.env /opt/codex-tg/data/credentials.json /var/lib/codex-tg/.codex/config.toml
    python3 -I "$entry" install --auth api --config /tmp/matrix-local.json
    verify_hashes /tmp/g-before.json
    python3 -I "$entry" check
    if python3 -I "$entry" mode full; then fail 'G granted full access without confirmation'; fi
    local activity=/opt/codex-tg/data/activity.lock
    [ -f "$activity" ] || fail 'Missing activity lock'
    if flock --shared "$activity" python3 -I "$entry" mode full --accept-full-access >/tmp/g-grant.log 2>&1; then
        fail 'G granted access during an active turn'
    fi
    grep -q 'GATEWAY_BUSY' /tmp/g-grant.log || fail 'Unexpected reason for rejecting the grant'
    if flock --shared "$activity" python3 -I "$entry" uninstall >/tmp/g-uninstall.log 2>&1; then
        fail 'G removed the service during an active turn'
    fi
    grep -q 'GATEWAY_BUSY' /tmp/g-uninstall.log || fail 'Unexpected reason for rejecting uninstall'
    verify_hashes /tmp/g-before.json
    assert_health "$CANDIDATE" codex
    python3 -I "$entry" mode full --accept-full-access
    grep -q 'CODEX_TG_EXECUTION_MODE="full"' /etc/codex-tg.env || fail 'G local opt-in did not persist'
    python3 -I "$entry" mode workspace
    assert_health "$CANDIDATE" codex
    verify_hashes /tmp/g-before.json
    assert_no_request_files
    install -m 0600 /matrix-data/fixtures/release-public.pem /root/matrix-trusted.pem
    python3 -I "$entry" upgrade --manifest "/matrix-data/releases/codex-tg-${PATCH_VERSION}.json" \
        --public-key /root/matrix-trusted.pem
    assert_health "$PATCH_VERSION" codex
    cmp -s /etc/codex-tg-release.pub /root/matrix-trusted.pem || fail 'G signing key was not pinned'
    assert_no_request_files
    python3 -I "$entry" rollback --accept-rollback
    assert_health "$CANDIDATE" codex
    verify_hashes /tmp/g-before.json
    [ ! -e /etc/codex-tg-release.pub ] || fail 'G rollback left the new signing key installed'
    assert_no_request_files
    python3 -I "$entry" uninstall
    if systemctl is-active --quiet codex-tg.service; then fail 'G service still active'; fi
    assert_no_request_files
    verify_hashes /tmp/g-before.json
    python3 -I "$entry" install
    assert_health "$CANDIDATE" codex
    assert_no_request_files
    verify_hashes /tmp/g-before.json
    python3 -I "$entry" uninstall
    if systemctl is-active --quiet codex-tg.service; then fail 'G resumed service still active'; fi
    verify_hashes /tmp/g-before.json
    [ -s /opt/codex-tg/data/gateway.db ] || fail 'G database not retained'
    real_check journal
    log 'Scenario G PASSED'
}

run_scenario_h() {
    log 'Scenario H: interactive first installation with a dedicated Bot and service-user login mode'
    export CODEX_TG_LANGUAGE=en
    python3 -I /matrix-src/installer/self_host.py preflight
    python3 -I -B /matrix-bin/check_source_binding.py
    assert_health "$CANDIDATE" codex
    assert_no_request_files
    local old_pid new_pid
    old_pid=$(systemctl show --value --property=MainPID codex-tg.service)
    # Stop first so a final poll from the old process cannot consume update 504.
    systemctl stop codex-tg.service
    if systemctl is-active --quiet codex-tg.service; then fail 'H old gateway still active'; fi
    python3 -I -B /matrix-bin/check_source_binding.py --arm-restart
    systemctl start codex-tg.service
    assert_health "$CANDIDATE" codex
    new_pid=$(systemctl show --value --property=MainPID codex-tg.service)
    [[ "$old_pid" -gt 1 && "$new_pid" -gt 1 && "$new_pid" != "$old_pid" ]] || fail 'H gateway did not restart'
    python3 -I -B /matrix-bin/check_source_binding.py --verify-restart
    python3 -I /matrix-src/installer/self_host.py check
    python3 -I /matrix-src/installer/self_host.py uninstall
    if systemctl is-active --quiet codex-tg.service; then fail 'H service still active'; fi
    # Recheck the closed window to catch late duplicates after the first successful observation.
    python3 -I -B /matrix-bin/check_source_binding.py --verify-restart
    real_check journal
    log 'Scenario H PASSED'
}

setup_environment

case "$SCENARIO" in
    A) run_scenario_a ;;
    B) run_scenario_b ;;
    C) run_scenario_c ;;
    D) run_scenario_d ;;
    E) run_scenario_e ;;
    F) run_scenario_f ;;
    G) run_scenario_g ;;
    H) run_scenario_h ;;
    *) fail "unsupported scenario: $SCENARIO (expected A through H)" ;;
esac
