#!/usr/bin/env bash
set -Eeuo pipefail

PUBLIC_BASE_URL='__PUBLIC_BASE_URL__'
CONFIG_PUBLIC_KEY_B64='__CONFIG_PUBLIC_KEY_B64__'

INSTALL_ROOT='/opt/codex-tg'
CODEX_HOME_DIR="${CODEX_HOME:-/root/.codex}"

FORCE_MIGRATE=0
TMP_DIR=''
SYSTEM_CURL=''

RELEASE_BASE_URL=''
RELEASE_PUBLIC_KEY='/etc/codex-tg-release.pub'
HEALTH_PORT='17654'
TELEGRAM_API_BASE='https://api.telegram.org'
ALLOW_INSECURE_TEST_URLS='0'
DATABASE_PATH='/opt/codex-tg/data/gateway.db'

GATEWAY_VERSION=''
ARCHIVE_NAME=''
ARCHIVE_SHA256=''

STAMP=''
BACKUP_DIR=''
CODEX_BACKUP_DIR=''
OLD_CURRENT=''
OLD_VERSION=''
OLD_CLAUDE_CURRENT=''
OLD_SERVICE_ACTIVE=0
OLD_PROXY_ACTIVE=0
OLD_PROXY_TIMER_ACTIVE=0

STAGING_RELEASE=''
FINAL_RELEASE=''
DISPLACED_RELEASE=''
PREPARED_CLAUDE_BIN=''

ACTIVITY_LOCK_HELD=0
DB_HOT_BACKED_UP=0
DB_RAW_BACKED_UP=0
DB_MAY_BE_MODIFIED=0
SERVICE_STOPPED=0
PROMOTED_RELEASE=0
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

preflight_fail() {
    say "错误：$*" >&2
    exit 1
}

die() {
    say "错误：$*" >&2
    FAILURE_DETAIL="$*"
    on_error 1 "$LINENO"
}

usage() {
    cat <<'USAGE'
用法：migrate-v3.sh [--force] [-h|--help]

将现有 v2.4.x Codex TG Gateway 就地无损迁移到 v3.x（直连海外网络，保留所有凭据、历史会话、SQLite 数据与业务文件）。

选项：
  --force     即使当前版本已是 v3.x，也强制执行就地迁移流程
  -h, --help  显示此帮助信息
USAGE
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --force)
                FORCE_MIGRATE=1
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                say "未知参数：$1" >&2
                usage >&2
                exit 2
                ;;
        esac
        shift
    done
}

release_activity_lock() {
    if [ "$ACTIVITY_LOCK_HELD" -eq 1 ]; then
        exec 8>&- 2>/dev/null || true
        ACTIVITY_LOCK_HELD=0
    fi
}

cleanup() {
    release_activity_lock
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf -- "$TMP_DIR"
    fi
}

release_curl() {
    env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY \
        -u http_proxy -u https_proxy -u all_proxy -u no_proxy \
        "$SYSTEM_CURL" --noproxy '*' "$@"
}

sanitize_log_file() {
    local raw_log="$1" safe_log="$2" fallback="$3" max_chars="${4:-260}"
    RAW_LOG="$raw_log" SAFE_LOG="$safe_log" FALLBACK_MSG="$fallback" MAX_CHARS="$max_chars" \
        ENV_FILE="/etc/codex-tg.env" \
        BACKUP_ENV="${BACKUP_DIR:+$BACKUP_DIR/etc-env.file}" \
        BACKUP_ENV_REAL="${BACKUP_DIR:+$BACKUP_DIR/etc-env.real}" \
        CREDS_FILE="$INSTALL_ROOT/data/credentials.json" python3 - <<'PY'
import json, os, pathlib, re, shlex

raw_path = pathlib.Path(os.environ["RAW_LOG"])
raw = raw_path.read_text(encoding="utf-8", errors="replace") if raw_path.is_file() else ""
secrets = []
markers = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "SUBSCRIPTION", "MIHOMO", "PROXY")

for env_key in ("ENV_FILE", "BACKUP_ENV", "BACKUP_ENV_REAL"):
    env_raw = os.environ.get(env_key, "")
    if not env_raw:
        continue
    p = pathlib.Path(env_raw)
    if not p.is_file():
        continue
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if any(m in k.upper() for m in markers):
            try:
                parts = shlex.split(v.strip(), posix=True)
                val = " ".join(parts)
            except ValueError:
                val = v.strip().strip('"').strip("'")
            if len(val) >= 6:
                secrets.append(val)

creds_path = pathlib.Path(os.environ["CREDS_FILE"])
if creds_path.is_file():
    try:
        creds = json.loads(creds_path.read_text(encoding="utf-8"))
        versions = creds.get("versions", {}) if isinstance(creds, dict) else {}
        if isinstance(versions, dict):
            for entry in versions.values():
                if isinstance(entry, dict):
                    val = str(entry.get("api_key") or "")
                    if len(val) >= 6:
                        secrets.append(val)
    except ValueError:
        pass

for secret in secrets:
    raw = raw.replace(secret, "[REDACTED]")
raw = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", raw, flags=re.I)
raw = re.sub(r"\b\d{6,15}:[A-Za-z0-9_-]{20,}\b", "[REDACTED_BOT_TOKEN]", raw)
raw = re.sub(r"\bsk-(?:ant-)?[A-Za-z0-9._-]{12,}\b", "[REDACTED_API_KEY]", raw)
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
    release_activity_lock
    rm -f -- /etc/codex-tg.env.new 2>/dev/null || true
    if [ -n "$TMP_DIR" ]; then
        rm -f -- "$TMP_DIR/codex-tg.env.new" 2>/dev/null || true
    fi
    if [ "$SWITCHED_CURRENT" -eq 1 ] || [ "$SERVICE_STOPPED" -eq 1 ]; then
        systemctl stop codex-tg.service >/dev/null 2>&1 || true
    fi
    if [ "$CODEX_WRAPPER_WRITTEN" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        restore_managed_file /root/.local/bin/codex codex-wrapper
    fi
    if [ "$CLAUDE_SWITCHED" -eq 1 ]; then
        if [ -n "$OLD_CLAUDE_CURRENT" ] && [ -e "$OLD_CLAUDE_CURRENT" ]; then
            ln -sfn -- "$OLD_CLAUDE_CURRENT" "$INSTALL_ROOT/claude/current"
        else
            rm -f -- "$INSTALL_ROOT/claude/current"
        fi
    fi
    if [ -n "$STAGING_RELEASE" ] && [ -d "$STAGING_RELEASE" ]; then
        rm -rf -- "$STAGING_RELEASE"
    fi
    if [ "$DB_MAY_BE_MODIFIED" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        rm -f -- "${DATABASE_PATH}-wal" "${DATABASE_PATH}-shm" "${DATABASE_PATH}-journal"
        if [ "$DB_RAW_BACKED_UP" -eq 1 ] && [ -f "$BACKUP_DIR/gateway.db.raw" ]; then
            cp -a -- "$BACKUP_DIR/gateway.db.raw" "$DATABASE_PATH"
            chmod 600 "$DATABASE_PATH"
        elif [ "$DB_HOT_BACKED_UP" -eq 1 ] && [ -f "$BACKUP_DIR/gateway.db.hot" ]; then
            cp -a -- "$BACKUP_DIR/gateway.db.hot" "$DATABASE_PATH"
            chmod 600 "$DATABASE_PATH"
        fi
    fi
    if [ "$CONFIG_WRITTEN" -eq 1 ] && [ -n "$BACKUP_DIR" ]; then
        restore_managed_file /etc/codex-tg.env etc-env
        restore_managed_file "$CODEX_HOME_DIR/config.toml" config
        restore_managed_file "$INSTALL_ROOT/data/claude/settings.json" claude-settings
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
        if [ "$PROMOTED_RELEASE" -eq 1 ] && [ -d "$FINAL_RELEASE" ]; then
            mv -- "$FINAL_RELEASE" "${FINAL_RELEASE}.failed.$(date +%s)"
        fi
        mv -- "$DISPLACED_RELEASE" "$FINAL_RELEASE"
    elif [ "$PROMOTED_RELEASE" -eq 1 ] && [ -n "$FINAL_RELEASE" ] && [ -d "$FINAL_RELEASE" ] \
        && [ "$FINAL_RELEASE" != "$OLD_CURRENT" ]; then
        rm -rf -- "$FINAL_RELEASE"
    fi
    if [ -n "$OLD_CURRENT" ] && [ -d "$OLD_CURRENT" ]; then
        ln -sfn -- "$OLD_CURRENT" "$INSTALL_ROOT/.current-rollback"
        mv -Tf -- "$INSTALL_ROOT/.current-rollback" "$INSTALL_ROOT/current"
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
        if [ -n "$SYSTEM_CURL" ]; then
            local wait_i=0
            while [ "$wait_i" -lt 15 ]; do
                if release_curl --connect-timeout 1 --max-time 2 -fsS -o /dev/null \
                    "http://127.0.0.1:${HEALTH_PORT}/health" 2>/dev/null; then
                    break
                fi
                sleep 0.4
                wait_i=$((wait_i + 1))
            done
        fi
    fi
}

on_error() {
    local code="$1" line="$2"
    trap - ERR
    set +e
    say "迁移失败：步骤位于脚本第 $line 行（退出码 $code）" >&2
    if [ -n "$FAILURE_DETAIL" ]; then
        say "失败摘要：$FAILURE_DETAIL" >&2
    fi
    say "正在执行原子回滚，恢复原有版本与配置..." >&2
    rollback
    say "回滚已完成，原有环境（${OLD_VERSION:-unknown}）已尽量恢复。" >&2
    exit "$code"
}

preflight_checks() {
    say "[1/9] 执行前置安全与直连网络预检（只读，不修改磁盘）"
    [ "${EUID:-$(id -u)}" -eq 0 ] || preflight_fail "必须以 root 用户运行"
    case "$(uname -s)" in
        Linux) ;;
        *) preflight_fail "仅支持 Linux 服务器" ;;
    esac
    case "$(uname -m)" in
        x86_64|aarch64|arm64) ;;
        *) preflight_fail "仅支持 x86_64 与 arm64 架构" ;;
    esac

    local cmd
    for cmd in python3 curl openssl systemctl tar flock sha256sum base64; do
        command -v "$cmd" >/dev/null 2>&1 || preflight_fail "缺少系统依赖：$cmd"
    done
    SYSTEM_CURL=$(command -v curl)

    python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' \
        || preflight_fail "需要 Python 3.10 及以上版本"

    if [ ! -f /etc/codex-tg.env ] || [ ! -f /etc/codex-tg-release.pub ] || [ ! -d "$INSTALL_ROOT" ]; then
        preflight_fail "未检测到完整的旧版 Codex TG 安装（需存在 /etc/codex-tg.env、/etc/codex-tg-release.pub 与 $INSTALL_ROOT）；请使用部署中心 Web 首页一键全新安装。"
    fi

    # Normalize unrendered template placeholders without repeating literal tokens.
    case "$PUBLIC_BASE_URL" in
        ''|'__'*'__') PUBLIC_BASE_URL='' ;;
    esac
    case "$CONFIG_PUBLIC_KEY_B64" in
        ''|'__'*'__') CONFIG_PUBLIC_KEY_B64='' ;;
    esac

    local meta_exports
    meta_exports=$(PUBLIC_BASE_URL="$PUBLIC_BASE_URL" INSTALL_ROOT="$INSTALL_ROOT" python3 - <<'METAPY'
import os, pathlib, shlex

env_path = pathlib.Path("/etc/codex-tg.env")
allow = {
    "CODEX_TG_RELEASE_BASE_URL",
    "CODEX_TG_RELEASE_PUBLIC_KEY",
    "CODEX_TG_HEALTH_PORT",
    "CODEX_TG_TELEGRAM_API_BASE",
    "CODEX_TG_ALLOW_INSECURE_TEST_URLS",
    "CODEX_TG_DATABASE",
    "CODEX_TG_VERSION",
}
parsed = {}
for raw_line in env_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, raw_val = line.split("=", 1)
    key = key.strip()
    if key not in allow:
        continue
    raw_val = raw_val.strip()
    try:
        parts = shlex.split(raw_val, posix=True) if raw_val else []
        parsed[key] = " ".join(parts)
    except ValueError:
        parsed[key] = raw_val.strip('"').strip("'")

ver_file = pathlib.Path(os.environ["INSTALL_ROOT"]) / "current" / "VERSION"
old_version = ""
if ver_file.is_file():
    old_version = ver_file.read_text(encoding="utf-8", errors="replace").strip()
if not old_version:
    old_version = parsed.get("CODEX_TG_VERSION", "").strip()

pub_base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
release_base = parsed.get("CODEX_TG_RELEASE_BASE_URL", "").strip().rstrip("/")
if not release_base and pub_base:
    release_base = f"{pub_base}/releases"

release_pub = parsed.get("CODEX_TG_RELEASE_PUBLIC_KEY", "").strip() or "/etc/codex-tg-release.pub"
raw_port = parsed.get("CODEX_TG_HEALTH_PORT", "").strip()
health_port = raw_port if raw_port.isdigit() and 1 <= int(raw_port) <= 65535 else "17654"
tg_base = (
    os.environ.get("CODEX_TG_TELEGRAM_API_BASE", "").strip()
    or parsed.get("CODEX_TG_TELEGRAM_API_BASE", "").strip()
    or "https://api.telegram.org"
).rstrip("/")
allow_insecure = (
    os.environ.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "").strip()
    or parsed.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS", "").strip()
    or "0"
)
db_path = parsed.get("CODEX_TG_DATABASE", "").strip() or "/opt/codex-tg/data/gateway.db"

print("OLD_VERSION=" + shlex.quote(old_version))
print("RELEASE_BASE_URL=" + shlex.quote(release_base))
print("RELEASE_PUBLIC_KEY=" + shlex.quote(release_pub))
print("HEALTH_PORT=" + shlex.quote(health_port))
print("TELEGRAM_API_BASE=" + shlex.quote(tg_base))
print("ALLOW_INSECURE_TEST_URLS=" + shlex.quote(allow_insecure))
print("DATABASE_PATH=" + shlex.quote(db_path))
METAPY
    )
    eval "$meta_exports"

    case "$OLD_VERSION" in
        3.*)
            if [ "$FORCE_MIGRATE" -ne 1 ]; then
                say "当前已是 v3.x（$OLD_VERSION），请直接在 Telegram 使用 /update 升级（如需强制执行请附加 --force）"
                exit 0
            fi
            ;;
    esac

    [ -n "$RELEASE_BASE_URL" ] || preflight_fail "缺少 Release 源地址（/etc/codex-tg.env 未设置 CODEX_TG_RELEASE_BASE_URL）"
    [ -f "$RELEASE_PUBLIC_KEY" ] || preflight_fail "Release 公钥文件不存在：$RELEASE_PUBLIC_KEY"
    openssl pkey -pubin -in "$RELEASE_PUBLIC_KEY" -noout >/dev/null 2>&1 \
        || preflight_fail "Release 公钥格式无效：$RELEASE_PUBLIC_KEY"

    local tg_http_code
    tg_http_code=$(release_curl --connect-timeout 8 --max-time 12 -sS -o /dev/null -w '%{http_code}' "${TELEGRAM_API_BASE}/" 2>/dev/null || true)
    if [ -z "$tg_http_code" ] || [ "$tg_http_code" = "000" ]; then
        preflight_fail "直连 Telegram API（${TELEGRAM_API_BASE}）失败。v3 已移除内置代理/Mihomo，仅支持直连海外网络的服务器。本次未修改任何文件，原环境（${OLD_VERSION:-unknown}）完好运行。"
    fi

    if ! release_curl --connect-timeout 8 --max-time 15 -fsSL -o /dev/null "${RELEASE_BASE_URL}/latest.json" 2>/dev/null; then
        preflight_fail "直连 Release 源（${RELEASE_BASE_URL}/latest.json）失败。本次未修改任何文件，原环境（${OLD_VERSION:-unknown}）完好运行。"
    fi
}

acquire_locks_and_tmpdir() {
    say "[2/9] 获取迁移排他锁并创建私有临时工作目录"
    TMP_DIR=$(mktemp -d /tmp/codex-tg-migrate.XXXXXX)
    chmod 700 "$TMP_DIR"
    mkdir -p "$INSTALL_ROOT/data" "$INSTALL_ROOT/logs" "$INSTALL_ROOT/releases"
    chmod 700 "$INSTALL_ROOT/data"

    exec 9>"$INSTALL_ROOT/data/updater.lock"
    flock -n 9 || die "检测到另一更新或迁移进程正在运行（$INSTALL_ROOT/data/updater.lock 被占用）"

    if [ -e "$INSTALL_ROOT/data/activity.lock" ]; then
        exec 8<>"$INSTALL_ROOT/data/activity.lock"
        if ! flock -n 8; then
            exec 8>&- 2>/dev/null || true
            die "检测到 Gateway 当前存在活跃任务，请等待任务完成后重试迁移"
        fi
        ACTIVITY_LOCK_HELD=1
    fi
}

backup_before_migration() {
    say "[3/9] 变更前执行全量 0700 冷备与 SQLite 一致性热备（旧服务保持运行）"
    STAMP=$(date -u +%Y%m%dT%H%M%SZ)
    BACKUP_DIR="$INSTALL_ROOT/backups/migrate-$STAMP"
    CODEX_BACKUP_DIR="$CODEX_HOME_DIR/backups/migrate-$STAMP"
    mkdir -p "$BACKUP_DIR" "$CODEX_BACKUP_DIR"
    chmod 700 "$CODEX_HOME_DIR" "$CODEX_HOME_DIR/backups" "$CODEX_BACKUP_DIR" \
        "$INSTALL_ROOT/backups" "$BACKUP_DIR"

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

    backup_managed_file /etc/codex-tg.env etc-env "$BACKUP_DIR"
    backup_managed_file /etc/codex-tg-release.pub release-public-key "$BACKUP_DIR"
    backup_managed_file /etc/codex-tg-config.pub config-template-public-key "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg.service service-unit "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg-update@.service update-unit "$BACKUP_DIR"
    backup_managed_file /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf proxy-dropin "$BACKUP_DIR"
    backup_managed_file /usr/local/bin/codex-tg-updater updater-bin "$BACKUP_DIR"
    backup_managed_file /root/.local/bin/codex codex-wrapper "$BACKUP_DIR"
    backup_managed_file "$CODEX_HOME_DIR/config.toml" config "$CODEX_BACKUP_DIR"
    cp -a -- "$CODEX_BACKUP_DIR/config."* "$BACKUP_DIR/" 2>/dev/null || true
    backup_managed_file "$INSTALL_ROOT/data/claude/settings.json" claude-settings "$BACKUP_DIR"
    backup_legacy_proxy_artifacts

    if [ -f "$DATABASE_PATH" ]; then
        python3 - "$DATABASE_PATH" "$BACKUP_DIR/gateway.db.hot" <<'HOTBACKUPPY'
import contextlib, os, sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
with contextlib.closing(sqlite3.connect(src)) as src_conn, contextlib.closing(sqlite3.connect(dst)) as dst_conn:
    src_conn.backup(dst_conn)
os.chmod(dst, 0o600)
HOTBACKUPPY
        DB_HOT_BACKED_UP=1
    fi
}

verify_and_download_release() {
    say "[4/9] 使用本机 Release 公钥 Ed25519 验签并下载 v3 Release 与组件清单"
    release_curl -fsSL "${RELEASE_BASE_URL}/latest.json" -o "$TMP_DIR/latest.json"
    release_curl -fsSL "${RELEASE_BASE_URL}/latest.json.sig" -o "$TMP_DIR/latest.json.sig"
    openssl pkeyutl -verify -pubin -inkey "$RELEASE_PUBLIC_KEY" -rawin \
        -in "$TMP_DIR/latest.json" -sigfile "$TMP_DIR/latest.json.sig" >/dev/null \
        || die "latest.json Ed25519 签名验证失败"

    local manifest_exports
    manifest_exports=$(MANIFEST_FILE="$TMP_DIR/latest.json" python3 - <<'MANIFESTPY'
import json, os, re, shlex
data = json.load(open(os.environ["MANIFEST_FILE"], encoding="utf-8"))
version = str(data.get("version", "")).strip()
archive = str(data.get("archive", "")).strip()
digest = str(data.get("sha256", "")).strip().lower()
if not re.fullmatch(r"3\.\d+\.\d+", version):
    raise SystemExit(f"expected v3.x.y release version, got {version!r}")
if archive != os.path.basename(archive) or not archive.endswith(".tar.gz"):
    raise SystemExit("invalid archive name")
if not re.fullmatch(r"[0-9a-f]{64}", digest):
    raise SystemExit("invalid release digest")
print("GATEWAY_VERSION=" + shlex.quote(version))
print("ARCHIVE_NAME=" + shlex.quote(archive))
print("ARCHIVE_SHA256=" + shlex.quote(digest))
MANIFESTPY
    )
    eval "$manifest_exports"

    release_curl -fsSL "${RELEASE_BASE_URL}/components.json" -o "$TMP_DIR/components.json"
    release_curl -fsSL "${RELEASE_BASE_URL}/components.json.sig" -o "$TMP_DIR/components.json.sig"
    openssl pkeyutl -verify -pubin -inkey "$RELEASE_PUBLIC_KEY" -rawin \
        -in "$TMP_DIR/components.json" -sigfile "$TMP_DIR/components.json.sig" >/dev/null \
        || die "components.json Ed25519 签名验证失败"

    release_curl -fsSL "${RELEASE_BASE_URL}/${ARCHIVE_NAME}" -o "$TMP_DIR/$ARCHIVE_NAME"
    printf '%s  %s\n' "$ARCHIVE_SHA256" "$TMP_DIR/$ARCHIVE_NAME" | sha256sum -c - >/dev/null \
        || die "Gateway Release SHA-256 校验失败"

    STAGING_RELEASE="$INSTALL_ROOT/releases/.${GATEWAY_VERSION}.$$"
    FINAL_RELEASE="$INSTALL_ROOT/releases/$GATEWAY_VERSION"
    [ ! -e "$STAGING_RELEASE" ] || die "临时 Release 目录冲突：$STAGING_RELEASE"
    mkdir -p "$STAGING_RELEASE"
    STAGING="$STAGING_RELEASE" ARCHIVE="$TMP_DIR/$ARCHIVE_NAME" python3 - <<'EXTRACTPY'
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
EXTRACTPY
    [ "$(tr -d '\r\n' <"$STAGING_RELEASE/VERSION")" = "$GATEWAY_VERSION" ] \
        || die "Release 内部 VERSION 与签名清单不一致"
}

install_v3_runtime_and_components() {
    say "[5/9] 构建全新 v$GATEWAY_VERSION 隔离环境并校验安装 Codex 与 Claude 官方组件"
    python3 -m venv "$STAGING_RELEASE/.venv"

    local pip_conf="$TMP_DIR/pip.conf"
    printf '[global]\ndisable-pip-version-check = true\n' >"$pip_conf"
    chmod 600 "$pip_conf"

    local pip_env=(
        env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY
        -u http_proxy -u https_proxy -u all_proxy -u no_proxy
        -u PIP_EXTRA_INDEX_URL -u PIP_TRUSTED_HOST -u PIP_FIND_LINKS -u PIP_NO_INDEX
        "PIP_CONFIG_FILE=$pip_conf"
        "PIP_DISABLE_PIP_VERSION_CHECK=1"
        "CODEX_TG_ALLOW_INSECURE_TEST_URLS=$ALLOW_INSECURE_TEST_URLS"
    )
    if [ -n "${CODEX_TG_TEST_PIP_INDEX_URL:-}" ]; then
        case "${CODEX_TG_TEST_PIP_INDEX_URL}" in
            https://*)
                pip_env+=("PIP_INDEX_URL=${CODEX_TG_TEST_PIP_INDEX_URL}")
                ;;
            http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*|http://localhost|http://localhost:*|http://localhost/*|http://\[::1\]|http://\[::1\]:*|http://\[::1\]/*)
                [ "$ALLOW_INSECURE_TEST_URLS" = "1" ] \
                    || die "明文回环测试 PyPI 源需要显式启用 CODEX_TG_ALLOW_INSECURE_TEST_URLS=1"
                local pip_authority="${CODEX_TG_TEST_PIP_INDEX_URL#http://}"
                pip_authority="${pip_authority%%/*}"
                pip_authority="${pip_authority%%\?*}"
                pip_authority="${pip_authority%%#*}"
                case "$pip_authority" in
                    *@*) die "CODEX_TG_TEST_PIP_INDEX_URL 禁止包含 userinfo (@)" ;;
                esac
                if [[ ! "$pip_authority" =~ ^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?$ ]]; then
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
            sanitize_log_file "$TMP_DIR/gateway-pip.log" "$INSTALL_ROOT/logs/migrate-pip.log" \
                "pip exited without output" 260 >/dev/null
        else
            local pip_summary
            pip_summary=$(sanitize_log_file "$TMP_DIR/gateway-pip.log" "$INSTALL_ROOT/logs/migrate-pip.log" \
                "pip exited without output" 260)
            die "Gateway Python 依赖安装失败：$pip_summary"
        fi
    fi

    if "${pip_env[@]}" PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper install-codex \
        --release "$STAGING_RELEASE" \
        --components-manifest "$TMP_DIR/components.json" \
        --components-sig "$TMP_DIR/components.json.sig" \
        --public-key "$RELEASE_PUBLIC_KEY" \
        --work-dir "$TMP_DIR/codex-work" >"$TMP_DIR/codex-install.log" 2>&1; then
        sanitize_log_file "$TMP_DIR/codex-install.log" "$INSTALL_ROOT/logs/migrate-codex.log" \
            "official Codex installer exited without output" 240 >/dev/null
    else
        local codex_summary
        codex_summary=$(sanitize_log_file "$TMP_DIR/codex-install.log" "$INSTALL_ROOT/logs/migrate-codex.log" \
            "official Codex installer exited without output" 240)
        die "Codex SDK / bundled Runtime 安装或校验失败：$codex_summary"
    fi

    "$STAGING_RELEASE/.venv/bin/python" -m compileall -q "$STAGING_RELEASE/codex_tg"
    PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" -c 'import codex_tg.app'

    if ! PREPARED_CLAUDE_BIN=$(env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY \
        -u http_proxy -u https_proxy -u all_proxy -u no_proxy \
        "CODEX_TG_ALLOW_INSECURE_TEST_URLS=$ALLOW_INSECURE_TEST_URLS" \
        PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper install-claude \
        --claude-root "$INSTALL_ROOT/claude" \
        --components-manifest "$TMP_DIR/components.json" \
        --components-sig "$TMP_DIR/components.json.sig" \
        --public-key "$RELEASE_PUBLIC_KEY" \
        --no-activate 2>"$TMP_DIR/claude-install.log"); then
        local claude_summary
        claude_summary=$(sanitize_log_file "$TMP_DIR/claude-install.log" "$INSTALL_ROOT/logs/migrate-claude.log" \
            "official Claude Code CLI verification failed" 240)
        die "官方 Claude Code CLI 安装或校验失败：$claude_summary"
    fi
}

stop_old_and_promote_release() {
    say "[6/9] 停止旧服务、冻结数据库字节快照并原子晋升 v$GATEWAY_VERSION"
    if [ "$OLD_SERVICE_ACTIVE" -eq 1 ]; then
        systemctl stop codex-tg.service 2>/dev/null || true
        SERVICE_STOPPED=1
    fi
    release_activity_lock

    if [ -f "$DATABASE_PATH" ]; then
        if [ ! -e "${DATABASE_PATH}-wal" ] && [ ! -e "${DATABASE_PATH}-journal" ]; then
            cp -a -- "$DATABASE_PATH" "$BACKUP_DIR/gateway.db.raw"
            chmod 600 "$BACKUP_DIR/gateway.db.raw"
            DB_RAW_BACKED_UP=1
        else
            python3 - "$DATABASE_PATH" "$BACKUP_DIR/gateway.db.hot" <<'HOTBACKUP2PY'
import contextlib, os, sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
with contextlib.closing(sqlite3.connect(src)) as src_conn, contextlib.closing(sqlite3.connect(dst)) as dst_conn:
    src_conn.backup(dst_conn)
os.chmod(dst, 0o600)
HOTBACKUP2PY
            DB_HOT_BACKED_UP=1
        fi
    fi

    if [ -d "$FINAL_RELEASE" ]; then
        DISPLACED_RELEASE="$INSTALL_ROOT/releases/.${GATEWAY_VERSION}.previous.$STAMP"
        mv -- "$FINAL_RELEASE" "$DISPLACED_RELEASE"
    fi
    mv -- "$STAGING_RELEASE" "$FINAL_RELEASE"
    PROMOTED_RELEASE=1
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
}

upgrade_configs_and_systemd() {
    say "[7/9] 无损升级配置、安装 v3 systemd 单元与托管 CLI"
    INSTALL_FILES_WRITTEN=1
    if [ -n "$CONFIG_PUBLIC_KEY_B64" ]; then
        printf '%s' "$CONFIG_PUBLIC_KEY_B64" | base64 -d >"$TMP_DIR/config-public.pem" \
            || die "注入的配置模板公钥 Base64 解码失败"
        openssl pkey -pubin -in "$TMP_DIR/config-public.pem" -noout >/dev/null \
            || die "注入的配置模板公钥 PEM 格式无效"
        install -o root -g root -m 0644 "$TMP_DIR/config-public.pem" /etc/codex-tg-config.pub
    elif [ -f "$FINAL_RELEASE/config-template-public.pem" ]; then
        openssl pkey -pubin -in "$FINAL_RELEASE/config-template-public.pem" -noout >/dev/null \
            || die "Release 内置配置模板公钥 PEM 格式无效"
        install -o root -g root -m 0644 "$FINAL_RELEASE/config-template-public.pem" /etc/codex-tg-config.pub
    fi

    CONFIG_WRITTEN=1
    local staged_env="$TMP_DIR/codex-tg.env.new"
    if ! PYTHONPATH="$FINAL_RELEASE" "$FINAL_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.migrate_helper upgrade-configs \
        --root "$INSTALL_ROOT" \
        --codex-home "$CODEX_HOME_DIR" \
        --env-file /etc/codex-tg.env \
        --env-output "$staged_env" \
        --target-version "$GATEWAY_VERSION" \
        --config-public-key /etc/codex-tg-config.pub \
        --release-base-url "$RELEASE_BASE_URL" \
        --release-public-key "$RELEASE_PUBLIC_KEY" \
        >"$TMP_DIR/migrate-config.out" 2>"$TMP_DIR/migrate-config.err"; then
        rm -f -- "$staged_env"
        local cfg_summary
        cfg_summary=$(sanitize_log_file "$TMP_DIR/migrate-config.err" "$INSTALL_ROOT/logs/migrate-config.log" \
            "configuration migration exited without output" 260)
        die "配置无损升级失败：$cfg_summary"
    fi
    install -o root -g root -m 0600 "$staged_env" /etc/codex-tg.env
    rm -f -- "$staged_env"

    if [ -e /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ] \
        || [ -L /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf ]; then
        rm -f -- /etc/systemd/system/codex-tg.service.d/telegram-proxy.conf
        PROXY_DROPIN_REMOVED=1
        rmdir /etc/systemd/system/codex-tg.service.d 2>/dev/null || true
    fi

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

    systemctl daemon-reload
    systemctl enable codex-tg.service >/dev/null
}

run_selftest() {
    say "[8/9] 执行 v3 自检（导入、配置审计、Telegram 连通性、SQLite v1→v5 迁移与双引擎健康）"
    DB_MAY_BE_MODIFIED=1
    if python3 - "$FINAL_RELEASE" "$CODEX_HOME_DIR" >"$TMP_DIR/selftest.log" 2>&1 <<'SELFTESTPY'
import os, pathlib, shlex, sys
for line in pathlib.Path("/etc/codex-tg.env").read_text(encoding="utf-8-sig").splitlines():
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in stripped:
        key, value = stripped.split("=", 1)
        parts = shlex.split(value.strip(), posix=True) if value.strip() else []
        os.environ[key.strip()] = " ".join(parts)
os.environ["CODEX_HOME"] = sys.argv[2]
release = pathlib.Path(sys.argv[1])
python = str(release / ".venv/bin/python")
extra = shlex.split(os.environ.get("CODEX_TG_SELFTEST_ARGS", ""))
os.execve(python, [python, str(release / "bin/codex-tg-selftest"), *extra], os.environ)
SELFTESTPY
    then
        sanitize_log_file "$TMP_DIR/selftest.log" "$INSTALL_ROOT/logs/migrate-selftest.log" \
            "codex-tg-selftest passed" 260 >/dev/null
    else
        local selftest_summary
        selftest_summary=$(sanitize_log_file "$TMP_DIR/selftest.log" "$INSTALL_ROOT/logs/migrate-selftest.log" \
            "codex-tg-selftest exited with error" 260)
        die "v3 自检未通过：$selftest_summary"
    fi
}

start_and_finalize() {
    say "[9/9] 启动 v$GATEWAY_VERSION Gateway、校验健康端点并清理旧代理残留"
    DB_MAY_BE_MODIFIED=1
    systemctl restart codex-tg.service
    PYTHONPATH="$FINAL_RELEASE" "$FINAL_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper check-health \
        --expected-version "$GATEWAY_VERSION" \
        --port "$HEALTH_PORT" \
        --attempts 30 \
        --interval 2 >/dev/null || die "Gateway 启动后健康检查未通过"

    cleanup_legacy_proxy_units

    say ""
    say "================================"
    say "Codex TG 就地迁移至 v3 成功"
    say "================================"
    say "迁移版本：${OLD_VERSION:-legacy} -> $GATEWAY_VERSION"
    say "Gateway：正常（健康端口 $HEALTH_PORT）"
    say "Telegram：直连正常（已彻底移除旧代理/Mihomo 与 Tavily 残留）"
    say "配置与数据：凭据、历史会话、SQLite 数据库（已迁移至 v5）与业务文件均已保留"
    say "备份位置：$BACKUP_DIR"
    say "Codex 配置备份：$CODEX_BACKUP_DIR"
    say "================================"
}

main() {
    parse_args "$@"
    preflight_checks

    trap 'on_error $? $LINENO' ERR
    trap cleanup EXIT

    acquire_locks_and_tmpdir
    backup_before_migration
    verify_and_download_release
    install_v3_runtime_and_components
    stop_old_and_promote_release
    upgrade_configs_and_systemd
    run_selftest
    start_and_finalize
}

main "$@"
