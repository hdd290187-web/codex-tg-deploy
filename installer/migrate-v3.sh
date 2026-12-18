#!/usr/bin/env bash
set -Eeuo pipefail
set +x
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
unset PYTHONPATH PYTHONHOME CDPATH BASH_ENV
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
cd /
PUBLIC_BASE_URL='__PUBLIC_BASE_URL__'
CONFIG_PUBLIC_KEY_B64='__CONFIG_PUBLIC_KEY_B64__'
TELEGRAM_API_BASE=''
CLAUDE_CONFIGURED=no
PREPARED_CLAUDE_BIN=''

TMP_DIR=''
STAGING_RELEASE=''
RELEASE_BASE_URL=''
GATEWAY_VERSION=''
SYSTEM_CURL=''
RELEASE_MANIFEST_URL=''
COMPONENTS_MANIFEST_URL=''
WITH_CLAUDE=auto

msg() {
    case "${CODEX_TG_LANGUAGE:-${LC_ALL:-${LANG:-en}}}" in
        zh*|ZH*) printf '%s\n' "$2" ;;
        *) printf '%s\n' "$1" ;;
    esac
}

cleanup() {
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf -- "$TMP_DIR"
    fi
}

failure() {
    local status="$1" line="$2"
    trap - ERR
    set +e
    msg "Installation stopped at line $line (exit $status). Check the last step and the service journal." \
        "安装在第 $line 行停止（退出码 $status）。请检查上一步输出和服务日志。" >&2
    finish_error "$line"
    exit "$status"
}

die() {
    msg "$1" "${2:-$1}" >&2
    failure 1 "$LINENO"
}

release_curl() {
    local protocols='=https'
    if [ "${CODEX_TG_ALLOW_INSECURE_TEST_URLS:-0}" = 1 ]; then protocols='=https,http'; fi
    env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u NO_PROXY \
        -u http_proxy -u https_proxy -u all_proxy -u no_proxy \
        "$SYSTEM_CURL" -q --proto "$protocols" --connect-timeout 15 --max-time 180 --noproxy '*' "$@"
}

validate_url() {
    python3 -I - "$1" <<'PY'
import os, sys, urllib.parse
s = sys.argv[1]
u = urllib.parse.urlsplit(s)
test = os.getenv('CODEX_TG_ALLOW_INSECURE_TEST_URLS') == '1'
if (not u.hostname or '@' in u.netloc or '%' in u.netloc or u.netloc.endswith(':') or '"' in s
    or u.query or u.fragment or any(c.isspace() for c in s)
    or '\\' in s or u.port == 0 or any(ord(c) < 32 for c in s)
    or not (u.scheme == 'https' or (test and u.scheme == 'http' and u.hostname in ('127.0.0.1','localhost','::1')))):
    raise SystemExit('UNSAFE_DOWNLOAD_URL')
PY
}

platform_preflight() {
    if [ "$(uname -s)" != Linux ] || [ "${EUID:-$(id -u)}" -ne 0 ]; then
        die 'A Linux administrator must run this script.' '必须由 Linux 机主以 root 身份运行。'
    fi
    # shellcheck disable=SC1091
    . /etc/os-release
    case "$ID:$VERSION_ID" in
        ubuntu:22.04|ubuntu:24.04|debian:12|debian:13) ;;
        *) die 'Use Ubuntu 22.04/24.04 or Debian 12/13.' '仅支持 Ubuntu 22.04/24.04 或 Debian 12/13。' ;;
    esac
    case "$(uname -m)" in
        x86_64|aarch64|arm64) ;;
        *) die 'Use x86_64 or arm64.' '仅支持 x86_64 或 arm64。' ;;
    esac
}

preflight() {
    local cmd
    for cmd in python3 curl openssl systemctl sha256sum base64 git useradd setpriv; do
        command -v "$cmd" >/dev/null || die "Missing dependency: $cmd" "缺少系统依赖：$cmd"
    done
    python3 -I -c 'import ensurepip, sys, venv; sys.exit(sys.version_info < (3, 10))' \
        || die 'Install Python 3.10+ and python3-venv.' '请安装 Python 3.10 以上版本和 python3-venv。'
    systemctl --no-pager show --property=Version >/dev/null || die 'systemd is unavailable.' 'systemd 不可用。'
    SYSTEM_CURL=$(command -v curl)
    python3 -I - <<'PY'
import json, pathlib, stat
for name in ('/opt', '/opt/codex-tg', '/opt/codex-tg/releases', '/etc/systemd/system','/usr/local/bin'):
    path = pathlib.Path(name)
    if path.is_symlink() or (path.exists() and (not path.is_dir() or path.stat().st_uid or path.stat().st_mode & 0o022)):
        raise SystemExit('UNSAFE_DIRECTORY '+name)
root = pathlib.Path('/opt/codex-tg')
current = root / 'current'
retry = root / 'failed-install.json'
retryable = (retry.is_file() and not retry.is_symlink() and retry.stat().st_uid == 0 and
             not retry.stat().st_mode & 0o077 and not current.exists() and not pathlib.Path('/etc/codex-tg.env').exists())
if (root / 'pending.json').exists():
    raise SystemExit('PENDING_RECOVERY')
if root.exists() and not retryable and (not current.is_symlink() or current.resolve().parent != root / 'releases' or not (current / 'VERSION').is_file()):
    raise SystemExit('INSTALL_CONFLICT /opt/codex-tg')
receipt = root / 'installation.json'
if receipt.is_symlink() or (receipt.exists() and (not receipt.is_file() or receipt.stat().st_uid or receipt.stat().st_mode & 0o077)):
    raise SystemExit('UNSAFE_INSTALLATION_RECEIPT')
managed = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
for name in ('/etc/systemd/system/codex-tg-update-request.socket','/etc/systemd/system/codex-tg-update-request@.service',
             '/usr/local/bin/codex-tg-update-request'):
    path = pathlib.Path(name)
    if path.is_symlink() or (path.exists() and (managed.get('update_request') is not True or managed.get('uninstalled')
            or not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_uid or path.stat().st_mode & 0o022)):
        raise SystemExit('INSTALL_CONFLICT '+name)
for name in ('/etc/codex-tg.env','/etc/codex-tg-release.pub','/etc/codex-tg-config.pub','/etc/systemd/system/codex-tg.service',
             '/etc/systemd/system/codex-tg-update@.service','/usr/local/bin/codex-tg-updater','/usr/local/bin/codex-tg-codex'):
    path = pathlib.Path(name)
    if path.is_symlink() or (path.exists() and (not current.exists() or not stat.S_ISREG(path.stat().st_mode)
            or path.stat().st_nlink != 1 or path.stat().st_uid or path.stat().st_mode & (0o077 if name.endswith('.env') else 0o022))):
        raise SystemExit('INSTALL_CONFLICT '+name)
PY
}

prepare_tmp() {
    TMP_DIR=$(mktemp -d /tmp/codex-tg-install.XXXXXXXX)
    STAGING_RELEASE="$TMP_DIR/release"
    chmod 700 "$TMP_DIR"
}

verify_and_unpack() {
    msg 'Checking Ed25519 signatures and release digest.' '正在核对 Ed25519 签名及版本包摘要。'
    validate_url "$RELEASE_BASE_URL"
    validate_url "$RELEASE_MANIFEST_URL"
    validate_url "$COMPONENTS_MANIFEST_URL"
    local key="$TMP_DIR/release-public.pem" file url
    openssl pkey -pubin -in "$key" -outform DER | python3 -I -c '
import sys
key = sys.stdin.buffer.read()
if len(key) != 44 or not key.startswith(bytes.fromhex("302a300506032b6570032100")):
    raise SystemExit("ED25519_KEY_REQUIRED")'
    for file in manifest components; do
        if [ "$file" = manifest ]; then url="$RELEASE_MANIFEST_URL"; else url="$COMPONENTS_MANIFEST_URL"; fi
        release_curl -fsS --max-filesize 2097152 "$url" -o "$TMP_DIR/$file.json"
        release_curl -fsS --max-filesize 1024 "$url.sig" -o "$TMP_DIR/$file.json.sig"
        openssl pkeyutl -verify -pubin -inkey "$key" -rawin \
            -in "$TMP_DIR/$file.json" -sigfile "$TMP_DIR/$file.json.sig" >/dev/null \
            || die "Ed25519 signature verification failed ($file)." "Ed25519 签名验证失败（$file）。"
    done
    GATEWAY_VERSION=$(python3 -I - "$TMP_DIR/manifest.json" "$GATEWAY_VERSION" <<'PY'
import json, re, sys
m = json.load(open(sys.argv[1], encoding='utf-8'))
v = str(m['version'])
if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', v) or (sys.argv[2] and sys.argv[2]!=v):
    raise SystemExit('VERSION_MISMATCH')
if m['archive'] != f'codex-tg-{v}.tar.gz' or not re.fullmatch('[0-9a-f]{64}', m['sha256']):
    raise SystemExit('INVALID_MANIFEST')
print(v)
PY
    )
    release_curl -fsS --max-filesize 134217728 "$RELEASE_BASE_URL/codex-tg-$GATEWAY_VERSION.tar.gz" -o "$TMP_DIR/release.tar.gz"
    python3 -I - "$TMP_DIR" <<'PY'
import hashlib, json, pathlib, shutil, sys, tarfile
root = pathlib.Path(sys.argv[1])
m = json.loads((root / 'manifest.json').read_bytes())
archive = root / 'release.tar.gz'
if archive.stat().st_size != m['size'] or hashlib.sha256(archive.read_bytes()).hexdigest() != m['sha256']:
    raise SystemExit('SHA-256 mismatch / SHA-256 校验失败')
release = root / 'release'
release.mkdir()
seen, size = set(), 0
with tarfile.open(archive, 'r:gz') as bundle:
    for item in bundle:
        path = pathlib.Path(item.name)
        size += item.size
        if (not path.parts or path.is_absolute() or '..' in path.parts or '\\' in item.name or path in seen
            or not (item.isfile() or item.isdir()) or size > 134217728 or len(seen)>10000):
            raise SystemExit('UNSAFE_ARCHIVE')
        seen.add(path)
        output = release / path
        if item.isdir():
            output.mkdir(parents=True, exist_ok=True)
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(item) as src, output.open('xb') as out:
                shutil.copyfileobj(src,out)
            output.chmod(0o755 if path.parts[0]=='bin' else 0o644)
if (release / 'VERSION').read_text('ascii').strip() != m['version'] or not (release / 'bin/codex-tg-manage').is_file():
    raise SystemExit('UNSUPPORTED_RELEASE')
PY
}

# Only a fixed diagnostic is returned before the signed dependencies are available.
sanitize_log_file() {
    local raw="$1" output="$2" fallback="$3" length="$4"
    if [ -f "$TMP_DIR/claim.json" ] && PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper sanitize-log --claim "$TMP_DIR/claim.json" --raw "$raw" \
        --output "$output" --fallback "$fallback" --max-chars "$length" 2>/dev/null; then
        return 0
    fi
    printf '%s\n' "$fallback"
}

sanitize_codex_install_log() {
    sanitize_log_file "$TMP_DIR/codex-install.log" "$TMP_DIR/safe-codex.log" 'CODEX_INSTALL_FAILED' 220
}

sanitize_gateway_install_log() {
    sanitize_log_file "$TMP_DIR/gateway-pip.log" "$TMP_DIR/safe-pip.log" 'PYTHON_INSTALL_FAILED' 240
}
install_gateway_and_codex() {
    msg 'Installing and verifying Codex SDK and CLI.' '正在安装并验证 Codex SDK 和 CLI。'
    python3 -I -m venv "$STAGING_RELEASE/.venv"

    local pip_conf="$TMP_DIR/pip.conf"
    printf '[global]\ndisable-pip-version-check = true\n' >"$pip_conf"
    chmod 600 "$pip_conf"

    local pip_env=(
        env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy
        -u PIP_EXTRA_INDEX_URL -u PIP_TRUSTED_HOST -u PIP_FIND_LINKS -u PIP_NO_INDEX
        -u PIP_TARGET -u PIP_PREFIX -u PIP_USER -u PIP_REQUIREMENT -u PIP_CONSTRAINT -u PIP_BUILD_CONSTRAINT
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
                    || die "Loopback HTTP requires CODEX_TG_ALLOW_INSECURE_TEST_URLS=1." "明文回环测试 PyPI 源需要显式启用 CODEX_TG_ALLOW_INSECURE_TEST_URLS=1"
                local pip_authority="${CODEX_TG_TEST_PIP_INDEX_URL#http://}"
                pip_authority="${pip_authority%%/*}"
                pip_authority="${pip_authority%%\?*}"
                pip_authority="${pip_authority%%#*}"
                case "${pip_authority}" in
                    *@*)
                        die "Userinfo in the index URL is forbidden." "CODEX_TG_TEST_PIP_INDEX_URL 禁止包含 userinfo (@)"
                        ;;
                esac
                if [[ ! "${pip_authority}" =~ ^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?$ ]]; then
                    die "Use a loopback host and a numeric port." "CODEX_TG_TEST_PIP_INDEX_URL 仅允许标准回环主机名与数字端口"
                fi
                pip_env+=("PIP_INDEX_URL=${CODEX_TG_TEST_PIP_INDEX_URL}")
                case "${CODEX_TG_TEST_PIP_INDEX_URL}" in
                    http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*) pip_env+=("PIP_TRUSTED_HOST=127.0.0.1") ;;
                    http://localhost|http://localhost:*|http://localhost/*) pip_env+=("PIP_TRUSTED_HOST=localhost") ;;
                    http://\[::1\]|http://\[::1\]:*|http://\[::1\]/*) pip_env+=("PIP_TRUSTED_HOST=::1") ;;
                esac
                ;;
            *)
                die "Index URLs require HTTPS except for explicitly enabled loopback tests." "CODEX_TG_TEST_PIP_INDEX_URL 必须使用 HTTPS（仅测试回环地址允许明文 HTTP）"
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
        if "${pip_env[@]}" "$STAGING_RELEASE/.venv/bin/python" -m pip install --only-binary=:all: --no-deps -q \
            -r "$TMP_DIR/requirements-base.lock" >"$TMP_DIR/gateway-pip.log" 2>&1; then
            sanitize_gateway_install_log >/dev/null
        else
            local pip_summary
            pip_summary=$(sanitize_gateway_install_log)
            die "Gateway dependency install failed. $pip_summary" "Gateway Python 依赖安装失败：$pip_summary"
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
        die "Codex component check failed. $codex_summary" "Codex SDK / bundled Runtime 安装或校验失败：$codex_summary"
    fi

    "$STAGING_RELEASE/.venv/bin/python" -m compileall -q "$STAGING_RELEASE/codex_tg"
    PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" -c 'import codex_tg.app'
    report CODEX_CLI "official SHA-256 verified Codex SDK and bundled runtime ready"
}

install_claude_cli() {
    msg 'Verifying the optional Claude CLI.' '正在验证可选的 Claude CLI。'
    if PREPARED_CLAUDE_BIN=$(env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
        PYTHONPATH="$STAGING_RELEASE" "$STAGING_RELEASE/.venv/bin/python" \
        -m codex_tg.updater.install_helper install-claude \
        --claude-root "$TMP_DIR/claude" \
        --components-manifest "$TMP_DIR/components.json" \
        --components-sig "$TMP_DIR/components.json.sig" \
        --public-key "$TMP_DIR/release-public.pem" \
        --no-activate 2>"$TMP_DIR/claude-install.log"); then
        report CLAUDE_CLI "Claude CLI SHA-256 verified"
    else
        local claude_summary
        claude_summary=$(sanitize_log_file "$TMP_DIR/claude-install.log" "$TMP_DIR/claude-safe.log" \
            "official Claude Code CLI verification failed" 240)
        die "Claude verification failed. $claude_summary" "官方 Claude Code CLI 安装失败：$claude_summary"
    fi
}


activate() {
    local staged_env="$TMP_DIR/codex-tg.env.new"
    local options=("$@" --stage "$STAGING_RELEASE" --env-file "$staged_env" --public-key "$TMP_DIR/release-public.pem")
    if [ "$WITH_CLAUDE" = no ]; then options+=(--codex-only); fi
    if [ "$WITH_CLAUDE" = yes ]; then
        install_claude_cli
        local digest
        digest=$(sha256sum "$PREPARED_CLAUDE_BIN" | cut -d' ' -f1)
        options+=(--claude-bin "$PREPARED_CLAUDE_BIN" --claude-sha256 "$digest")
    fi
    # The signed manager calls codex_tg.updater.config_init on a private copy,
    # preserving codex-pre-instructions.txt and using codex_tg.components --exec-codex.
    "$STAGING_RELEASE/.venv/bin/python" -I -B "$STAGING_RELEASE/bin/codex-tg-manage" "${options[@]}"
}


finish_error() { :; }
report() { :; }

main() {
    local force=0
    for arg in "$@"; do
        case "$arg" in
            --help|-h) msg 'Usage: migrate-v3.sh [--force] [--with-claude|--codex-only]. Migrate v2.4 or v3 to the signed candidate.' \
                '用法：migrate-v3.sh [--force] [--with-claude|--codex-only]。将 v2.4 或 v3 迁移到已签名候选版。'; return ;;
            --force) force=1 ;;
            --with-claude) WITH_CLAUDE=yes ;;
            --codex-only) WITH_CLAUDE=no ;;
            *) die 'Unknown option.' '未知参数。' ;;
        esac
    done
    trap 'failure $? $LINENO' ERR
    trap cleanup EXIT
    platform_preflight
    preflight
    if [ ! -f /etc/codex-tg.env ] || [ ! -f /etc/codex-tg-release.pub ] || [ ! -L /opt/codex-tg/current ]; then
        die 'Missing installation or pinned release key.' '缺少旧安装或本机信任的发布公钥。'
    fi
    if [ -f /opt/codex-tg/installation.json ] && [ "$force" = 0 ]; then
        msg 'Already migrated. Use /update check, then run systemctl start codex-tg-update@normal.service locally.' \
            '已迁移。请用 /update check 检查版本，再在本机执行 systemctl start codex-tg-update@normal.service。'
        return
    fi
    local settings
    settings=$(python3 -I - "$PUBLIC_BASE_URL" <<'PY'
import os, pathlib, shlex, sys
values = {}
for row in pathlib.Path('/etc/codex-tg.env').read_text('utf-8-sig').splitlines():
    if '=' in row and not row.strip().startswith('#'):
        key, value = row.split('=',1)
        values[key.strip()] = ' '.join(shlex.split(value))
base = values.get('CODEX_TG_RELEASE_BASE_URL') or (sys.argv[1].rstrip('/')+'/releases')
api = os.getenv('CODEX_TG_TELEGRAM_API_BASE') or values.get('CODEX_TG_TELEGRAM_API_BASE') or 'https://api.telegram.org'
allow = os.getenv('CODEX_TG_ALLOW_INSECURE_TEST_URLS') or values.get('CODEX_TG_ALLOW_INSECURE_TEST_URLS','0')
if values.get('CODEX_TG_DATABASE','/opt/codex-tg/data/gateway.db') != '/opt/codex-tg/data/gateway.db':
    raise SystemExit('CUSTOM_DATABASE_REQUIRES_MANUAL_MIGRATION')
if values.get('CODEX_TG_UPLOAD_DIR','/opt/codex-tg/data/uploads') != '/opt/codex-tg/data/uploads':
    raise SystemExit('CUSTOM_UPLOAD_DIR_REQUIRES_MANUAL_MIGRATION: Check the upload directory and retained attachments before migrating. / 迁移前请核对自定义上传目录和现有附件。')
print('RELEASE_BASE_URL='+shlex.quote(base.rstrip('/')))
print('TELEGRAM_API_BASE='+shlex.quote(api.rstrip('/')))
print('export CODEX_TG_ALLOW_INSECURE_TEST_URLS='+shlex.quote(allow))
print('CLAUDE_CONFIGURED='+('yes' if values.get('ANTHROPIC_API_KEY') or values.get('ANTHROPIC_AUTH_TOKEN') or pathlib.Path('/opt/codex-tg/claude/current').exists() else 'no'))
PY
    )
    eval "$settings"
    if [ "$WITH_CLAUDE" = auto ]; then WITH_CLAUDE="$CLAUDE_CONFIGURED"; fi
    export CODEX_TG_TELEGRAM_API_BASE="$TELEGRAM_API_BASE"
    validate_url "$TELEGRAM_API_BASE"
    validate_url "$RELEASE_BASE_URL"
    RELEASE_MANIFEST_URL="$RELEASE_BASE_URL/latest.json"
    COMPONENTS_MANIFEST_URL="$RELEASE_BASE_URL/components.json"
    release_curl --connect-timeout 8 --max-time 12 -sS -o /dev/null "$TELEGRAM_API_BASE/" \
        || die 'Telegram is unreachable. No files changed.' '无法直连 Telegram，未修改文件。'
    release_curl --connect-timeout 8 --max-time 15 -fsS -o /dev/null "$RELEASE_MANIFEST_URL" \
        || die 'Release server is unreachable. No files changed.' '无法直连发布服务器，未修改文件。'
    prepare_tmp
    cp /etc/codex-tg-release.pub "$TMP_DIR/release-public.pem"
    verify_and_unpack
    install_gateway_and_codex
    local options=(migrate --release-base "$RELEASE_BASE_URL")
    case "$CONFIG_PUBLIC_KEY_B64" in
        ''|'__'*'__') ;;
        *)
            printf '%s' "$CONFIG_PUBLIC_KEY_B64" | base64 -d >"$TMP_DIR/config-public.pem"
            options+=(--config-key "$TMP_DIR/config-public.pem")
            ;;
    esac
    activate "${options[@]}"
    msg "Migration to $GATEWAY_VERSION complete. Check /status." "已完成迁移，当前版本 $GATEWAY_VERSION。请发送 /status。"
}

main "$@"
