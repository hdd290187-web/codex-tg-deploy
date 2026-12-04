#!/usr/bin/env bash
set -Eeuo pipefail

PUBLIC_BASE_URL='__PUBLIC_BASE_URL__'
CLAIM_TOKEN='__CLAIM_TOKEN__'
RELEASE_PUBLIC_KEY_B64='__RELEASE_PUBLIC_KEY_B64__'

INSTALL_ROOT='/opt/codex-tg'
CODEX_HOME_DIR="${CODEX_HOME:-/root/.codex}"

TMP_DIR=''
SYSTEM_CURL=''
DEPLOYMENT_ID=''
INSTALL_TOKEN=''
GATEWAY_VERSION=''
RELEASE_MANIFEST_URL=''
COMPONENTS_MANIFEST_URL=''
RELEASE_BASE_URL=''
ARCHIVE_NAME=''
ARCHIVE_SHA256=''

STAMP=''
BACKUP_DIR=''
CODEX_BACKUP_DIR=''
OLD_CURRENT=''
OLD_VERSION=''
OLD_SERVICE_ACTIVE=0
OLD_PROXY_ACTIVE=0
OLD_PROXY_TIMER_ACTIVE=0
OLD_CLAUDE_CURRENT=''

STAGING_RELEASE=''
FINAL_RELEASE=''
DISPLACED_RELEASE=''
PREPARED_CLAUDE_BIN=''

SERVICE_STOPPED=0
CLAUDE_SWITCHED=0
CONFIG_WRITTEN=0
INSTALL_FILES_WRITTEN=0
SWITCHED_CURRENT=0
CODEX_WRAPPER_WRITTEN=0
PROXY_DROPIN_REMOVED=0
LEGACY_PROXY_CLEANED=0
FAILURE_DETAIL=''

umask 077

say() {
    printf '%s\n' "$*"
}

die() {
    say "错误：$*" >&2
    FAILURE_DETAIL="$*"
    on_error 1 "$LINENO"
}

cleanup() {
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf -- "$TMP_DIR"
    fi
}

release_curl() {
    env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY \
        -u http_proxy -u https_proxy -u all_proxy -u no_proxy \
        "$SYSTEM_CURL" --noproxy '*' "$@"
}

write_json() {
    local target="$1" stage="$2" detail="${3:-}"
    STAGE="$stage" DETAIL="$detail" TARGET="$target" python3 - <<'PY'
import json, os
with open(os.environ["TARGET"], "w", encoding="utf-8") as output:
    json.dump({"stage": os.environ["STAGE"], "detail": os.environ["DETAIL"][:240]}, output)
PY
}

report() {
    [ -n "$DEPLOYMENT_ID" ] && [ -n "$INSTALL_TOKEN" ] || return 0
    local stage="$1" detail="${2:-}" body="$TMP_DIR/progress.json"
    write_json "$body" "$stage" "$detail"
    release_curl --config "$TMP_DIR/auth.curl" --request POST --data-binary "@$body" \
        "$PUBLIC_BASE_URL/api/install/$DEPLOYMENT_ID/progress" >/dev/null 2>&1 || true
}

finish_report() {
    [ -n "$DEPLOYMENT_ID" ] && [ -n "$INSTALL_TOKEN" ] || return 0
    local ok="$1" error="${2:-}" body="$TMP_DIR/finish.json"
    SUCCESS_VALUE="$ok" ERROR_VALUE="$error" TARGET="$body" python3 - <<'PY'
import json, os
with open(os.environ["TARGET"], "w", encoding="utf-8") as output:
    json.dump({"success": os.environ["SUCCESS_VALUE"] == "true", "error": os.environ["ERROR_VALUE"] or None}, output)
PY
    release_curl --config "$TMP_DIR/auth.curl" --request POST --data-binary "@$body" \
        "$PUBLIC_BASE_URL/api/install/$DEPLOYMENT_ID/finish" >/dev/null 2>&1 || true
}

sanitize_log_file() {
    local raw_log="$1" safe_log="$2" fallback="$3" max_chars="${4:-260}"
    local helper_root="${FINAL_RELEASE:-$STAGING_RELEASE}"
    if [ -n "$helper_root" ] && [ -x "$helper_root/.venv/bin/python" ] \
        && [ -f "$helper_root/codex_tg/updater/install_helper.py" ] \
        && PYTHONPATH="$helper_root" "$helper_root/.venv/bin/python" -m codex_tg.updater.install_helper sanitize-log \
            --claim "$TMP_DIR/claim.json" \
            --raw "$raw_log" \
            --output "$safe_log" \
            --fallback "$fallback" \
            --max-chars "$max_chars" 2>/dev/null; then
        return 0
    fi
    CLAIM_FILE="$TMP_DIR/claim.json" RAW_LOG="$raw_log" SAFE_LOG="$safe_log" \
        FALLBACK_MSG="$fallback" MAX_CHARS="$max_chars" python3 - <<'PY'
import json, os, pathlib, re

raw_path = pathlib.Path(os.environ["RAW_LOG"])
raw = raw_path.read_text(encoding="utf-8", errors="replace") if raw_path.is_file() else ""
claim_path = pathlib.Path(os.environ["CLAIM_FILE"])
if claim_path.is_file():
    claim = json.loads(claim_path.read_text(encoding="utf-8"))
    for key in ("api_key", "claude_api_key", "telegram_bot_token", "installation_token"):
        secret = str(claim.get(key, ""))
        if len(secret) >= 6:
            raw = raw.replace(secret, "[REDACTED]")
raw = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", raw, flags=re.I)
raw = re.sub(r"\b\d{6,15}:[A-Za-z0-9_-]{20,}\b", "[REDACTED_BOT_TOKEN]", raw)
raw = re.sub(r"(?i)(https?://)[^\s/@:]+:[^\s/@]+@", r"\1[REDACTED]@", raw)
raw = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw).replace("\x00", "")[-65536:]
safe_path = pathlib.Path(os.environ["SAFE_LOG"])
safe_path.parent.mkdir(parents=True, exist_ok=True)
safe_path.write_text(raw, encoding="utf-8")
os.chmod(safe_path, 0o600)
lines = [re.sub(r"\s+", " ", line).strip() for line in raw.splitlines() if line.strip()]
summary = " | ".join(lines[-4:]) if lines else os.environ["FALLBACK_MSG"]
print(summary[-int(os.environ["MAX_CHARS"]):])
PY
}

sanitize_codex_install_log() {
    sanitize_log_file "$TMP_DIR/codex-install.log" "$INSTALL_ROOT/logs/codex-cli-install.log" \
        "official Codex installer exited without output" 220
}

sanitize_gateway_install_log() {
    sanitize_log_file "$TMP_DIR/gateway-pip.log" "$INSTALL_ROOT/logs/gateway-pip-install.log" \
        "pip exited without output" 260
}

sanitize_config_install_log() {
    sanitize_log_file "$TMP_DIR/config-install.log" "$INSTALL_ROOT/logs/config-install.log" \
        "configuration transaction exited without output" 260
}

backup_managed_file() {
    local path="$1" name="$2" destination="$3"
    if [ -L "$path" ]; then
        cp -a -- "$path" "$destination/$name.link"
        local resolved
        resolved=$(readlink -f -- "$path")
        [ -f "$resolved" ] || die "符号链接目标不是普通文件：$path"
        cp -a -- "$resolved" "$destination/$name.real"
    elif [ -e "$path" ]; then
        [ -f "$path" ] || die "配置路径不是普通文件：$path"
        cp -a -- "$path" "$destination/$name.file"
    else
        : >"$destination/$name.absent"
    fi
}

restore_managed_file() {
    local path="$1" backup_name="$2"
    if [ -L "$BACKUP_DIR/$backup_name.link" ]; then
        mkdir -p -- "$(dirname -- "$path")"
        if [ ! -L "$path" ]; then
            cp -a -- "$BACKUP_DIR/$backup_name.link" "$path"
        fi
        local real_target
        real_target=$(readlink -f -- "$path" 2>/dev/null || true)
        if [ -n "$real_target" ] && [ -f "$BACKUP_DIR/$backup_name.real" ]; then
            cp -a -- "$BACKUP_DIR/$backup_name.real" "$real_target"
        fi
    elif [ -e "$BACKUP_DIR/$backup_name.file" ]; then
        mkdir -p -- "$(dirname -- "$path")"
        cp -a -- "$BACKUP_DIR/$backup_name.file" "$path"
    elif [ -e "$BACKUP_DIR/$backup_name.absent" ]; then
        rm -f -- "$path"
    fi
}

backup_legacy_proxy_artifacts() {
    local dest="$BACKUP_DIR/legacy-proxy"
    mkdir -p "$dest"
    local path
    for path in \
        /etc/systemd/system/codex-tg-proxy* \
        /usr/local/bin/codex-tg-proxy* \
        /etc/codex-tg-proxy* \
        /opt/codex-tg-proxy; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            local rel="${path#/}"
            mkdir -p -- "$dest/$(dirname -- "$rel")"
            cp -a -- "$path" "$dest/$rel"
        fi
    done
}

restore_legacy_proxy_artifacts() {
    local src="$BACKUP_DIR/legacy-proxy"
    [ -d "$src" ] || return 0
    local item rel target
    for item in \
        "$src"/etc/systemd/system/codex-tg-proxy* \
        "$src"/usr/local/bin/codex-tg-proxy* \
        "$src"/etc/codex-tg-proxy* \
        "$src"/opt/codex-tg-proxy; do
        if [ -e "$item" ] || [ -L "$item" ]; then
            rel="${item#"$src/"}"
            target="/$rel"
            mkdir -p -- "$(dirname -- "$target")"
            if [ -d "$item" ] && [ ! -L "$item" ]; then
                rm -rf -- "$target"
            fi
            cp -a -- "$item" "$target"
        fi
    done
}

cleanup_legacy_proxy_units() {
    local found=0 unit unit_name path
    for unit in /etc/systemd/system/codex-tg-proxy*.service /etc/systemd/system/codex-tg-proxy*.timer; do
        if [ -e "$unit" ] || [ -L "$unit" ]; then
            found=1
            unit_name=$(basename -- "$unit")
            systemctl disable --now "$unit_name" >/dev/null 2>&1 || true
            rm -f -- "$unit"
        fi
    done
    for path in /usr/local/bin/codex-tg-proxy* /etc/codex-tg-proxy* /opt/codex-tg-proxy; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            found=1
            rm -rf -- "$path"
        fi
    done
    if [ -e /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ] \
        || [ -L /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ]; then
        found=1
        rm -f -- /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf
        PROXY_DROPIN_REMOVED=1
    fi
    if [ -d /etc/systemd/system/codex-tg.service.d ]; then
        rmdir /etc/systemd/system/codex-tg.service.d 2>/dev/null || true
    fi
    if [ "$found" -eq 1 ]; then
        LEGACY_PROXY_CLEANED=1
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
}

rollback() {
    set +e
    rm -f -- /etc/codex-tg.env.new 2>/dev/null || true
    if [ -n "$TMP_DIR" ]; then
        rm -f -- "$TMP_DIR/codex-tg.env.new" 2>/dev/null || true
    fi
    if [ "$CODEX_WRAPPER_WRITTEN" -eq 1 ]; then
        restore_managed_file /root/.local/bin/codex codex-wrapper
    fi
    if [ "$CLAUDE_SWITCHED" -eq 1 ]; then
        if [ -n "$OLD_CLAUDE_CURRENT" ] && [ -e "$OLD_CLAUDE_CURRENT" ]; then
            ln -sfn -- "$OLD_CLAUDE_CURRENT" "$INSTALL_ROOT/claude/current"
        else
            rm -f -- "$INSTALL_ROOT/claude/current"
        fi
    fi
    if [ "$SWITCHED_CURRENT" -eq 1 ]; then
        systemctl stop codex-tg.service >/dev/null 2>&1 || true
    fi
    if [ -n "$STAGING_RELEASE" ] && [ -d "$STAGING_RELEASE" ]; then
        rm -rf -- "$STAGING_RELEASE"
    fi
    if [ "$CONFIG_WRITTEN" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        restore_managed_file "$INSTALL_ROOT/data/credentials.json" credentials
        restore_managed_file "$INSTALL_ROOT/data/inbox.key" inbox-key
        restore_managed_file "$INSTALL_ROOT/data/config-template-state/state.json" config-state
        restore_managed_file "$INSTALL_ROOT/data/config-template-state/codex.toml" config-state-codex
        restore_managed_file "$INSTALL_ROOT/data/config-template-state/claude.json" config-state-claude
        restore_managed_file "$INSTALL_ROOT/data/codex-pre-instructions.txt" codex-pre-instructions
        if [ -f "$BACKUP_DIR/codex-prompt-state.json" ] && [ -f "$INSTALL_ROOT/data/gateway.db" ]; then
            python3 - "$INSTALL_ROOT/data/gateway.db" "$BACKUP_DIR/codex-prompt-state.json" <<'RESTOREPROMPT'
import json, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as conn:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='codex_prompt_state'").fetchone():
        old = json.load(open(sys.argv[2], encoding="utf-8"))
        conn.execute("DELETE FROM codex_prompt_state WHERE id=1")
        if old is not None:
            conn.execute(
                "INSERT INTO codex_prompt_state(id,enabled,updated_at,length,sha256) VALUES(1,?,?,?,?)",
                old,
            )
RESTOREPROMPT
        fi
        restore_managed_file /etc/codex-tg.env etc-env
        restore_managed_file "$CODEX_HOME_DIR/config.toml" config
        restore_managed_file "$INSTALL_ROOT/data/claude/settings.json" claude-settings
        restore_managed_file "$CODEX_HOME_DIR/.env" dot-env
    fi
    if [ "$INSTALL_FILES_WRITTEN" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        restore_managed_file /etc/codex-tg-release.pub release-public-key
        restore_managed_file /etc/codex-tg-config.pub config-template-public-key
        restore_managed_file /etc/systemd/system/codex-tg.service service-unit
        restore_managed_file /etc/systemd/system/codex-tg-update@.service update-unit
        restore_managed_file /usr/local/bin/codex-tg-updater updater-bin
    fi
    if { [ "$PROXY_DROPIN_REMOVED" -eq 1 ] || [ "$INSTALL_FILES_WRITTEN" -eq 1 ]; } && [ -n "$BACKUP_DIR" ]; then
        restore_managed_file /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf proxy-dropin
    fi
    if [ "$LEGACY_PROXY_CLEANED" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        restore_legacy_proxy_artifacts
    fi
    if [ -n "$DISPLACED_RELEASE" ] && [ -d "$DISPLACED_RELEASE" ] && [ -n "$FINAL_RELEASE" ]; then
        if [ -d "$FINAL_RELEASE" ]; then
            mv -- "$FINAL_RELEASE" "${FINAL_RELEASE}.failed.$(date +%s)"
        fi
        mv -- "$DISPLACED_RELEASE" "$FINAL_RELEASE"
    fi
    if [ -n "$OLD_CURRENT" ] && [ -d "$OLD_CURRENT" ]; then
        ln -sfn -- "$OLD_CURRENT" "$INSTALL_ROOT/.current-rollback"
        mv -Tf -- "$INSTALL_ROOT/.current-rollback" "$INSTALL_ROOT/current"
    elif [ "$SWITCHED_CURRENT" -eq 1 ]; then
        rm -f -- "$INSTALL_ROOT/current"
    fi
    if [ "$INSTALL_FILES_WRITTEN" -eq 1 ] || [ "$PROXY_DROPIN_REMOVED" -eq 1 ] \
        || [ "$LEGACY_PROXY_CLEANED" -eq 1 ] || [ "$SWITCHED_CURRENT" -eq 1 ]; then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    if [ "$OLD_PROXY_ACTIVE" -eq 1 ] \
        && { [ "$LEGACY_PROXY_CLEANED" -eq 1 ] || ! systemctl is-active --quiet codex-tg-proxy.service 2>/dev/null; }; then
        if [ "$LEGACY_PROXY_CLEANED" -eq 1 ]; then
            systemctl enable codex-tg-proxy.service >/dev/null 2>&1 || true
        fi
        systemctl restart codex-tg-proxy.service >/dev/null 2>&1 || true
    fi
    if [ "$OLD_PROXY_TIMER_ACTIVE" -eq 1 ] \
        && { [ "$LEGACY_PROXY_CLEANED" -eq 1 ] || ! systemctl is-active --quiet codex-tg-proxy-refresh.timer 2>/dev/null; }; then
        if [ "$LEGACY_PROXY_CLEANED" -eq 1 ]; then
            systemctl enable codex-tg-proxy-refresh.timer >/dev/null 2>&1 || true
        fi
        systemctl start codex-tg-proxy-refresh.timer >/dev/null 2>&1 || true
    fi
    if [ "$OLD_SERVICE_ACTIVE" -eq 1 ] && [ "$SERVICE_STOPPED" -eq 1 ]; then
        systemctl restart codex-tg.service >/dev/null 2>&1 || true
        if [ -n "$OLD_VERSION" ] && [ -n "$OLD_CURRENT" ] && [ -x "$OLD_CURRENT/.venv/bin/python" ] \
            && [ -f "$OLD_CURRENT/codex_tg/updater/install_helper.py" ]; then
            PYTHONPATH="$OLD_CURRENT" "$OLD_CURRENT/.venv/bin/python" -m codex_tg.updater.install_helper \
                check-health --expected-version "$OLD_VERSION" --attempts 10 --interval 2 >/dev/null 2>&1 || true
        fi
    fi
}

on_error() {
    local code="$1" line="$2"
    trap - ERR
    set +e
    say "部署失败：步骤位于脚本第 $line 行（退出码 $code）" >&2
    local summary="${FAILURE_DETAIL:-installer step failed at line $line}"
    report FAILED "$summary"
    rollback
    finish_report false "$summary"
    exit "$code"
}

check_environment() {
    [ "${EUID:-$(id -u)}" -eq 0 ] || die "必须以 root 用户运行"
    [ -r /etc/os-release ] || die "无法识别操作系统"
    # shellcheck disable=SC1091
    . /etc/os-release
    case "${ID:-}:${VERSION_ID:-}" in
        ubuntu:22.04|ubuntu:24.04|debian:12|debian:13) ;;
        *) die "仅支持 Ubuntu 22.04/24.04 与 Debian 12/13（当前 ${ID:-unknown} ${VERSION_ID:-unknown}）" ;;
    esac
    case "$(uname -m)" in
        x86_64|aarch64|arm64) ;;
        *) die "仅支持 x86_64 与 arm64" ;;
    esac
    TMP_DIR=$(mktemp -d /tmp/codex-tg-install.XXXXXX)
    chmod 700 "$TMP_DIR"
}

install_system_dependencies() {
    say "[1/12] 安装系统依赖"
    if [ "${CODEX_TG_SKIP_APT:-0}" != "1" ]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y -qq ca-certificates curl git iproute2 openssl python3 python3-venv tar >/dev/null
    fi
    SYSTEM_CURL=$(command -v curl || true)
    [ -n "$SYSTEM_CURL" ] || die "缺少系统依赖 curl"
    command -v openssl >/dev/null || die "缺少系统依赖 openssl"
    command -v python3 >/dev/null || die "缺少系统依赖 python3"
}

claim_deployment() {
    say "[2/12] 领取一次性部署配置"
    TARGET="$TMP_DIR/claim-request.json" OS_ID="${ID:-unknown}" OS_VERSION="${VERSION_ID:-unknown}" python3 - <<'PY'
import json, os, platform
with open(os.environ["TARGET"], "w", encoding="utf-8") as output:
    json.dump(
        {
            "hostname": platform.node()[:255],
            "os_id": os.environ["OS_ID"][:64],
            "os_version": os.environ["OS_VERSION"][:64],
            "architecture": platform.machine()[:64],
        },
        output,
    )
PY
    release_curl -fsSL --request POST --header 'Content-Type: application/json' \
        --data-binary "@$TMP_DIR/claim-request.json" \
        "$PUBLIC_BASE_URL/api/install/claim/$CLAIM_TOKEN" >"$TMP_DIR/claim.json"
    chmod 600 "$TMP_DIR/claim.json"
    CLAIM_TOKEN=''

    local parsed_exports
    parsed_exports=$(CLAIM_FILE="$TMP_DIR/claim.json" python3 - <<'PY'
import json, os, shlex
data = json.load(open(os.environ["CLAIM_FILE"], encoding="utf-8"))
for key in ("deployment_id", "installation_token", "gateway_version", "release_manifest_url"):
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise SystemExit(f"claim response missing {key}")
release_manifest_url = data["release_manifest_url"]
release_base = str(data.get("release_base_url") or release_manifest_url.rsplit("/", 1)[0]).rstrip("/")
components_url = str(data.get("components_manifest_url") or f"{release_base}/components.json")
print("DEPLOYMENT_ID=" + shlex.quote(data["deployment_id"]))
print("INSTALL_TOKEN=" + shlex.quote(data["installation_token"]))
print("GATEWAY_VERSION=" + shlex.quote(data["gateway_version"]))
print("RELEASE_MANIFEST_URL=" + shlex.quote(release_manifest_url))
print("RELEASE_BASE_URL=" + shlex.quote(release_base))
print("COMPONENTS_MANIFEST_URL=" + shlex.quote(components_url))
PY
    )
    eval "$parsed_exports"

    AUTH_TOKEN="$INSTALL_TOKEN" TARGET="$TMP_DIR/auth.curl" python3 - <<'PY'
import os
token = os.environ["AUTH_TOKEN"]
with open(os.environ["TARGET"], "w", encoding="ascii") as output:
    output.write("silent\nshow-error\nfail\n")
    output.write(f'header = "Authorization: Bearer {token}"\n')
    output.write('header = "Content-Type: application/json"\n')
PY
    chmod 600 "$TMP_DIR/auth.curl"
    report CLAIMED "configuration claimed"
}

backup_existing_installation() {
    say "[3/12] 备份现有 Codex、Claude 与 Gateway 受管配置（旧服务继续运行）"
    STAMP=$(date -u +%Y%m%dT%H%M%SZ)
    mkdir -p "$CODEX_HOME_DIR/backups/$STAMP" "$INSTALL_ROOT/backups/$STAMP" \
        "$INSTALL_ROOT/releases" "$INSTALL_ROOT/data/uploads" "$INSTALL_ROOT/logs"
    chmod 700 "$CODEX_HOME_DIR" "$CODEX_HOME_DIR/backups" "$CODEX_HOME_DIR/backups/$STAMP" \
        "$INSTALL_ROOT/backups/$STAMP" "$INSTALL_ROOT/data"
    CODEX_BACKUP_DIR="$CODEX_HOME_DIR/backups/$STAMP"
    BACKUP_DIR="$INSTALL_ROOT/backups/$STAMP"

    backup_managed_file "$CODEX_HOME_DIR/config.toml" config "$CODEX_BACKUP_DIR"
    backup_managed_file "$CODEX_HOME_DIR/.env" dot-env "$CODEX_BACKUP_DIR"
    if [ -e "$CODEX_HOME_DIR/auth.json" ] || [ -L "$CODEX_HOME_DIR/auth.json" ]; then
        cp -a -- "$CODEX_HOME_DIR/auth.json" "$CODEX_BACKUP_DIR/auth.json"
    fi
    backup_managed_file "$INSTALL_ROOT/data/claude/settings.json" claude-settings "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/credentials.json" credentials "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/inbox.key" inbox-key "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/config-template-state/state.json" config-state "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/config-template-state/codex.toml" config-state-codex "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/config-template-state/claude.json" config-state-claude "$BACKUP_DIR"
    backup_managed_file /root/.local/bin/codex codex-wrapper "$BACKUP_DIR"
    backup_managed_file "$INSTALL_ROOT/data/codex-pre-instructions.txt" codex-pre-instructions "$BACKUP_DIR"
    python3 - "$INSTALL_ROOT/data/gateway.db" "$BACKUP_DIR/codex-prompt-state.json" <<'BACKUPPROMPT'
import json, pathlib, sqlite3, sys
old = None
if pathlib.Path(sys.argv[1]).exists():
    with sqlite3.connect(sys.argv[1]) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='codex_prompt_state'").fetchone():
            old = conn.execute("SELECT enabled,updated_at,length,sha256 FROM codex_prompt_state WHERE id=1").fetchone()
pathlib.Path(sys.argv[2]).write_text(json.dumps(old), encoding="utf-8")
BACKUPPROMPT
    backup_managed_file /etc/codex-tg.env etc-env "$BACKUP_DIR"
    backup_managed_file /etc/codex-tg-release.pub release-public-key "$BACKUP_DIR"
    backup_managed_file /etc/codex-tg-config.pub config-template-public-key "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg.service service-unit "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg-update@.service update-unit "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf proxy-dropin "$BACKUP_DIR"
    backup_managed_file /usr/local/bin/codex-tg-updater updater-bin "$BACKUP_DIR"
    cp -a -- "$CODEX_BACKUP_DIR/config."* "$BACKUP_DIR/" 2>/dev/null || true
    cp -a -- "$CODEX_BACKUP_DIR/dot-env."* "$BACKUP_DIR/" 2>/dev/null || true
    backup_legacy_proxy_artifacts

    if [ -L "$INSTALL_ROOT/current" ]; then
        OLD_CURRENT=$(readlink -f -- "$INSTALL_ROOT/current" || true)
        if [ -n "$OLD_CURRENT" ] && [ -f "$OLD_CURRENT/VERSION" ]; then
            OLD_VERSION=$(tr -d '\r\n' <"$OLD_CURRENT/VERSION")
        fi
    fi
    if [ -L "$INSTALL_ROOT/claude/current" ]; then
        OLD_CLAUDE_CURRENT=$(readlink -f -- "$INSTALL_ROOT/claude/current" || true)
    fi
    if systemctl is-active --quiet codex-tg.service 2>/dev/null; then
        OLD_SERVICE_ACTIVE=1
    fi
    if systemctl is-active --quiet codex-tg-proxy.service 2>/dev/null; then
        OLD_PROXY_ACTIVE=1
    fi
    if systemctl is-active --quiet codex-tg-proxy-refresh.timer 2>/dev/null; then
        OLD_PROXY_TIMER_ACTIVE=1
    fi
    report CODEX_BACKUP "existing configuration backed up"
}

verify_and_download_manifests() {
    say "[4/12] Ed25519 验签并下载 Gateway Release v$GATEWAY_VERSION 与组件清单"
    printf '%s' "$RELEASE_PUBLIC_KEY_B64" | base64 -d >"$TMP_DIR/release-public.pem"
    openssl pkey -pubin -in "$TMP_DIR/release-public.pem" -noout >/dev/null

    release_curl -fsSL "$RELEASE_MANIFEST_URL" -o "$TMP_DIR/manifest.json"
    release_curl -fsSL "${RELEASE_MANIFEST_URL}.sig" -o "$TMP_DIR/manifest.json.sig"
    openssl pkeyutl -verify -pubin -inkey "$TMP_DIR/release-public.pem" -rawin \
        -in "$TMP_DIR/manifest.json" -sigfile "$TMP_DIR/manifest.json.sig" >/dev/null \
        || die "Gateway Release Ed25519 签名验证失败"

    local manifest_exports
    manifest_exports=$(MANIFEST_FILE="$TMP_DIR/manifest.json" EXPECTED_VERSION="$GATEWAY_VERSION" python3 - <<'PY'
import json, os, re, shlex
data = json.load(open(os.environ["MANIFEST_FILE"], encoding="utf-8"))
version = str(data.get("version", ""))
archive = str(data.get("archive", ""))
digest = str(data.get("sha256", "")).lower()
if version != os.environ["EXPECTED_VERSION"] or not re.fullmatch(r"\d+\.\d+\.\d+", version):
    raise SystemExit("release version mismatch")
if archive != os.path.basename(archive) or not archive.endswith(".tar.gz"):
    raise SystemExit("invalid archive name")
if not re.fullmatch(r"[0-9a-f]{64}", digest):
    raise SystemExit("invalid release digest")
print("ARCHIVE_NAME=" + shlex.quote(archive))
print("ARCHIVE_SHA256=" + shlex.quote(digest))
PY
    )
    eval "$manifest_exports"

    release_curl -fsSL "$RELEASE_BASE_URL/$ARCHIVE_NAME" -o "$TMP_DIR/$ARCHIVE_NAME"
    printf '%s  %s\n' "$ARCHIVE_SHA256" "$TMP_DIR/$ARCHIVE_NAME" | sha256sum -c - >/dev/null \
        || die "Gateway Release SHA-256 校验失败"
    report RELEASE "signature and SHA-256 verified"

    release_curl -fsSL "$COMPONENTS_MANIFEST_URL" -o "$TMP_DIR/components.json"
    release_curl -fsSL "${COMPONENTS_MANIFEST_URL}.sig" -o "$TMP_DIR/components.json.sig"
    openssl pkeyutl -verify -pubin -inkey "$TMP_DIR/release-public.pem" -rawin \
        -in "$TMP_DIR/components.json" -sigfile "$TMP_DIR/components.json.sig" >/dev/null \
        || die "组件清单 components.json Ed25519 签名验证失败"
    report COMPONENTS "signed components manifest verified"
}

extract_gateway_release() {
    say "[5/12] 安全解压 Gateway Release 到隔离暂存目录"
    STAGING_RELEASE="$INSTALL_ROOT/releases/.${GATEWAY_VERSION}.$$"
    FINAL_RELEASE="$INSTALL_ROOT/releases/$GATEWAY_VERSION"
    [ ! -e "$STAGING_RELEASE" ] || die "临时 Release 目录冲突"
    mkdir -p "$STAGING_RELEASE"
    STAGING="$STAGING_RELEASE" ARCHIVE="$TMP_DIR/$ARCHIVE_NAME" python3 - <<'PY'
import os, pathlib, sys, tarfile
root = pathlib.Path(os.environ["STAGING"]).resolve()
with tarfile.open(os.environ["ARCHIVE"], "r:gz") as archive:
    members = archive.getmembers()
    for member in members:
        if not member.name or member.name.startswith("/") or ".." in pathlib.Path(member.name).parts:
            raise SystemExit("unsafe release archive path")
        target = (root / member.name).resolve()
        if target != root and root not in target.parents:
            raise SystemExit("unsafe release archive path")
        if not (member.isfile() or member.isdir()):
            raise SystemExit("unsupported release archive entry")
    if sys.version_info >= (3, 12):
        archive.extractall(root, members=members, filter="tar")
    else:
        archive.extractall(root, members=members)
PY
    [ "$(tr -d '\r\n' <"$STAGING_RELEASE/VERSION")" = "$GATEWAY_VERSION" ] || die "Release 内部版本不匹配"
}

install_gateway_and_codex() {
    say "[6/12] 直连官方源构建隔离环境并校验安装 Codex SDK / Runtime"
    python3 -m venv "$STAGING_RELEASE/.venv"

    local pip_conf="$TMP_DIR/pip.conf"
    printf '[global]\ndisable-pip-version-check = true\n' >"$pip_conf"
    chmod 600 "$pip_conf"

    local pip_env=(
        env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy
        -u PIP_EXTRA_INDEX_URL -u PIP_TRUSTED_HOST -u PIP_FIND_LINKS -u PIP_NO_INDEX
        "PIP_CONFIG_FILE=$pip_conf"
        "PIP_DISABLE_PIP_VERSION_CHECK=1"
    )
    if [ -n "${CODEX_TG_TEST_PIP_INDEX_URL:-}" ]; then
        case "${CODEX_TG_TEST_PIP_INDEX_URL}" in
            https://*)
                pip_env+=("PIP_INDEX_URL=${CODEX_TG_TEST_PIP_INDEX_URL}")
                ;;
            http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*|http://localhost|http://localhost:*|http://localhost/*|http://\[::1\]|http://\[::1\]:*|http://\[::1\]/*)
                [ "${CODEX_TG_ALLOW_INSECURE_TEST_URLS:-0}" = "1" ] \
                    || die "明文回环测试 PyPI 源需要显式启用 CODEX_TG_ALLOW_INSECURE_TEST_URLS=1"
                local pip_authority="${CODEX_TG_TEST_PIP_INDEX_URL#http://}"
                pip_authority="${pip_authority%%/*}"
                pip_authority="${pip_authority%%\?*}"
                pip_authority="${pip_authority%%#*}"
                case "${pip_authority}" in
                    *@*)
                        die "CODEX_TG_TEST_PIP_INDEX_URL 禁止包含 userinfo (@)"
                        ;;
                esac
                if [[ ! "${pip_authority}" =~ ^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?$ ]]; then
                    die "CODEX_TG_TEST_PIP_INDEX_URL 仅允许标准回环主机名与数字端口"
                fi
                pip_env+=("PIP_INDEX_URL=${CODEX_TG_TEST_PIP_INDEX_URL}")
                case "${CODEX_TG_TEST_PIP_INDEX_URL}" in
                    http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*) pip_env+=("PIP_TRUSTED_HOST=127.0.0.1") ;;
                    http://localhost|http://localhost:*|http://localhost/*) pip_env+=("PIP_TRUSTED_HOST=localhost") ;;
                    http://\[::1\]|http://\[::1\]:*|http://\[::1\]/*) pip_env+=("PIP_TRUSTED_HOST=::1") ;;
                esac
                ;;
            *)
                die "CODEX_TG_TEST_PIP_INDEX_URL 必须使用 HTTPS（仅测试回环地址允许明文 HTTP）"
                ;;
        esac
    else
        pip_env+=("PIP_INDEX_URL=https://pypi.org/simple")
    fi
    if [ -n "${CODEX_TG_TEST_PIP_FIND_LINKS:-}" ]; then
        pip_env+=("PIP_FIND_LINKS=${CODEX_TG_TEST_PIP_FIND_LINKS}")
    fi
    if [ "${CODEX_TG_TEST_NO_INDEX:-0}" = "1" ]; then
        pip_env+=("PIP_NO_INDEX=1")
    fi

    # Filter out openai-codex / openai-codex-cli-bin before installing base deps so
    # those two packages are installed exclusively from SHA-256-verified wheels in components.json.
    REQ_IN="$STAGING_RELEASE/requirements.lock" REQ_OUT="$TMP_DIR/requirements-base.lock" python3 - <<'FILTERPY'
import os, pathlib, re
skip = {"openai-codex", "openai-codex-cli-bin"}
lines = pathlib.Path(os.environ["REQ_IN"]).read_text(encoding="utf-8").splitlines()
kept = []
for line in lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        kept.append(line)
        continue
    m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", stripped)
    if m and m.group(1).lower().replace("_", "-") in skip:
        continue
    kept.append(line)
pathlib.Path(os.environ["REQ_OUT"]).write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
FILTERPY

    if grep -Eq '^[[:space:]]*[^#[:space:]]' "$TMP_DIR/requirements-base.lock"; then
        if "${pip_env[@]}" "$STAGING_RELEASE/.venv/bin/python" -m pip install -q \
            -r "$TMP_DIR/requirements-base.lock" >"$TMP_DIR/gateway-pip.log" 2>&1; then
            sanitize_gateway_install_log >/dev/null
        else
            local pip_summary
            pip_summary=$(sanitize_gateway_install_log)
            die "Gateway Python 依赖安装失败：$pip_summary"
        fi
    fi

    if "${pip_env[@]}" PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper install-codex \
        --release "$STAGING_RELEASE" \
        --components-manifest "$TMP_DIR/components.json" \
        --components-sig "$TMP_DIR/components.json.sig" \
        --public-key "$TMP_DIR/release-public.pem" \
        --work-dir "$TMP_DIR/codex-work" >"$TMP_DIR/codex-install.log" 2>&1; then
        sanitize_codex_install_log >/dev/null
    else
        local codex_summary
        codex_summary=$(sanitize_codex_install_log)
        die "Codex SDK / bundled Runtime 安装或校验失败：$codex_summary"
    fi

    "$STAGING_RELEASE/.venv/bin/python" -m compileall -q "$STAGING_RELEASE/codex_tg"
    PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" -c 'import codex_tg.app'
    report CODEX_CLI "official SHA-256 verified Codex SDK and bundled runtime ready"
}

install_claude_cli() {
    say "[7/12] 按签名组件清单校验并准备官方 Claude Code CLI"
    if PREPARED_CLAUDE_BIN=$(env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
        PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper install-claude \
        --claude-root "$INSTALL_ROOT/claude" \
        --components-manifest "$TMP_DIR/components.json" \
        --components-sig "$TMP_DIR/components.json.sig" \
        --public-key "$TMP_DIR/release-public.pem" \
        --no-activate 2>"$TMP_DIR/claude-install.log"); then
        report CLAUDE_CLI "official Claude Code CLI SHA-256 and v3.0 flags verified"
    else
        local claude_summary
        claude_summary=$(sanitize_log_file "$TMP_DIR/claude-install.log" "$INSTALL_ROOT/logs/claude-cli-install.log" \
            "official Claude Code CLI verification failed" 240)
        die "官方 Claude Code CLI 安装失败：$claude_summary"
    fi
}

promote_staging_release() {
    say "[8/12] 原子切换新版本 Release 与 Claude Code CLI"
    if [ "$OLD_SERVICE_ACTIVE" -eq 1 ]; then
        systemctl stop codex-tg.service 2>/dev/null || true
        SERVICE_STOPPED=1
    fi
    if [ -d "$FINAL_RELEASE" ]; then
        DISPLACED_RELEASE="$INSTALL_ROOT/releases/.${GATEWAY_VERSION}.previous.$STAMP"
        mv -- "$FINAL_RELEASE" "$DISPLACED_RELEASE"
    fi
    mv -- "$STAGING_RELEASE" "$FINAL_RELEASE"
    python3 - "$STAGING_RELEASE/.venv" "$FINAL_RELEASE/.venv" <<'RELOCATEPY'
import pathlib, sys
old, new = sys.argv[1:]
for script in (pathlib.Path(new) / "bin").glob("*"):
    if script.is_file() and not script.is_symlink() and script.stat().st_size < 1024 * 1024:
        raw = script.read_bytes()
        if raw.startswith(b"#!") and old.encode() in raw:
            script.write_bytes(raw.replace(old.encode(), new.encode()))
RELOCATEPY
    STAGING_RELEASE=''

    PYTHONPATH="$FINAL_RELEASE" "$FINAL_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper activate-claude \
        --target "$PREPARED_CLAUDE_BIN" \
        --claude-root "$INSTALL_ROOT/claude"
    CLAUDE_SWITCHED=1
    report GATEWAY "Gateway release and Claude CLI promoted"
}

write_configurations() {
    say "[9/12] 使用权威默认模板原子写入 Codex、Claude 与 Gateway 配置"
    CONFIG_WRITTEN=1
    local staged_env="$TMP_DIR/codex-tg.env.new"
    if ! PYTHONPATH="$FINAL_RELEASE" "$FINAL_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.config_init \
        --claim "$TMP_DIR/claim.json" \
        --root "$INSTALL_ROOT" \
        --codex-home "$CODEX_HOME_DIR" \
        --env-file "$staged_env" \
        --release-public-key /etc/codex-tg-release.pub \
        --config-public-key /etc/codex-tg-config.pub \
        >"$TMP_DIR/config-init.out" 2>"$TMP_DIR/config-install.log"; then
        rm -f -- "$staged_env"
        local config_summary
        config_summary=$(sanitize_config_install_log)
        die "Gateway 配置写入失败：$config_summary"
    fi
    install -o root -g root -m 0600 "$staged_env" /etc/codex-tg.env
    rm -f -- "$staged_env"
    INSTALL_FILES_WRITTEN=1
    install -o root -g root -m 0644 "$TMP_DIR/release-public.pem" /etc/codex-tg-release.pub
    if [ -f "$FINAL_RELEASE/config-template-public.pem" ]; then
        install -o root -g root -m 0644 "$FINAL_RELEASE/config-template-public.pem" /etc/codex-tg-config.pub
    fi
    report CONFIG "configuration validated and written atomically"
}

install_systemd_and_cli() {
    say "[10/12] 安装 systemd 单元、独立 Updater 与受管 Codex CLI 入口"
    INSTALL_FILES_WRITTEN=1
    install -o root -g root -m 0644 "$FINAL_RELEASE/systemd/codex-tg.service" /etc/systemd/system/codex-tg.service
    install -o root -g root -m 0644 "$FINAL_RELEASE/systemd/codex-tg-update@.service" /etc/systemd/system/codex-tg-update@.service
    install -o root -g root -m 0755 "$FINAL_RELEASE/bin/codex-tg-updater" /usr/local/bin/codex-tg-updater

    ln -sfn -- "$FINAL_RELEASE" "$INSTALL_ROOT/.current-new"
    mv -Tf -- "$INSTALL_ROOT/.current-new" "$INSTALL_ROOT/current"
    SWITCHED_CURRENT=1

    install -d -m 0755 /root/.local/bin
    cat >"$TMP_DIR/codex-cli-wrapper" <<'CODEXWRAPPER'
#!/bin/sh
# Codex TG managed: CLI and Gateway use the same bundled runtime.
export PYTHONPATH=/opt/codex-tg/current
exec /opt/codex-tg/current/.venv/bin/python -m codex_tg.components --exec-codex "$@"
CODEXWRAPPER
    CODEX_WRAPPER_WRITTEN=1
    install -o root -g root -m 0755 "$TMP_DIR/codex-cli-wrapper" /root/.local/bin/codex
    /root/.local/bin/codex --version >/dev/null

    if [ -e /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ] \
        || [ -L /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ]; then
        rm -f -- /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf
        PROXY_DROPIN_REMOVED=1
        rmdir /etc/systemd/system/codex-tg.service.d 2>/dev/null || true
    fi
    systemctl daemon-reload
    systemctl enable codex-tg.service >/dev/null
    report SYSTEMD "service files installed"
}

run_selftest() {
    say "[11/12] 执行 Telegram、配置审计与双引擎自检"
    python3 - "$FINAL_RELEASE" "$CODEX_HOME_DIR" <<'SELFTESTPY'
import os, pathlib, shlex, sys
for line in pathlib.Path("/etc/codex-tg.env").read_text(encoding="utf-8").splitlines():
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        parts = shlex.split(value)
        os.environ[key] = parts[0] if parts else ""
os.environ["CODEX_HOME"] = sys.argv[2]
release = pathlib.Path(sys.argv[1])
python = str(release / ".venv/bin/python")
extra = shlex.split(os.environ.get("CODEX_TG_SELFTEST_ARGS", "--model-call"))
os.execve(python, [python, str(release / "bin/codex-tg-selftest"), *extra], os.environ)
SELFTESTPY
    report TELEGRAM "getMe passed"
    report CODEX "installed; configured endpoint tested, otherwise UNCONFIGURED"
    report CLAUDE "installed; configured endpoint tested, otherwise UNCONFIGURED"
}

start_and_verify_service() {
    say "[12/12] 启动 Gateway 并校验 v3.0 健康端点"
    systemctl restart codex-tg.service
    PYTHONPATH="$FINAL_RELEASE" "$FINAL_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper check-health \
        --expected-version "$GATEWAY_VERSION" \
        --attempts 30 \
        --interval 2 >/dev/null || die "Gateway 启动后健康检查未通过"
    cleanup_legacy_proxy_units
    report SUCCESS "all checks passed"
    finish_report true

    say "部署完成"
    say ""
    say "========================"
    say "Codex TG 部署成功"
    say "========================"
    say "Gateway：正常"
    say "Telegram：正常（DIRECT）"
    say "Codex / Claude：已安装（未填写 API 的引擎为 UNCONFIGURED）"
    say "当前引擎：Codex（已有部署保留选择）"
    say "systemd：正常"
    say "当前版本：$GATEWAY_VERSION"
    say "========================"
}

main() {
    trap 'on_error $? $LINENO' ERR
    trap cleanup EXIT

    check_environment
    install_system_dependencies
    claim_deployment
    backup_existing_installation
    verify_and_download_manifests
    extract_gateway_release
    install_gateway_and_codex
    install_claude_cli
    promote_staging_release
    write_configurations
    install_systemd_and_cli
    run_selftest
    start_and_verify_service
}

main "$@"
