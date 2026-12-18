#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)

OS_CSV="ubuntu:22.04,ubuntu:24.04,debian:12"
SCENARIOS_CSV="A,B,C,D,E,F,G,H"
WORK_DIR=""
DIRECT_UPSTREAM=0
KEEP_WORK_DIR=0
RUN_ID="$$-$(date -u +%s)"

BUILT_IMAGES=()
ACTIVE_CONTAINER=""

usage() {
    cat <<'USAGE'
Usage: run_matrix.sh [options]

Options:
  --os <csv>            Comma-separated base OS images (default: ubuntu:22.04,ubuntu:24.04,debian:12)
  --scenarios <csv>     Comma-separated scenarios from A,B,C,D,E,F,G,H (default: A,B,C,D,E,F,G,H)
  --work-dir <path>     Temporary working directory (default: /tmp/codex-tg-v3-matrix-XXXXXX)
  --direct-upstream     Disable shared asset cache; download upstream HTTPS in all scenarios
  --keep-work-dir       Do not delete the working directory on exit (debugging only)
  -h, --help            Show this help message
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --os)
            [ $# -ge 2 ] || { printf 'Missing value for --os\n' >&2; exit 2; }
            OS_CSV="$2"
            shift 2
            ;;
        --scenarios)
            [ $# -ge 2 ] || { printf 'Missing value for --scenarios\n' >&2; exit 2; }
            SCENARIOS_CSV="$2"
            shift 2
            ;;
        --work-dir)
            [ $# -ge 2 ] || { printf 'Missing value for --work-dir\n' >&2; exit 2; }
            WORK_DIR="$2"
            shift 2
            ;;
        --direct-upstream)
            DIRECT_UPSTREAM=1
            shift
            ;;
        --keep-work-dir)
            KEEP_WORK_DIR=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

cleanup() {
    set +e
    if [ -n "$ACTIVE_CONTAINER" ]; then
        docker rm -f "$ACTIVE_CONTAINER" >/dev/null 2>&1 || true
    fi
    local img
    for img in "${BUILT_IMAGES[@]}"; do
        docker rmi -f "$img" >/dev/null 2>&1 || true
    done
    if [ "$KEEP_WORK_DIR" -eq 0 ] && [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        rm -rf -- "$WORK_DIR"
    fi
}


command -v docker >/dev/null 2>&1 || { printf 'ERROR: docker is required\n' >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { printf 'ERROR: python3 is required\n' >&2; exit 1; }

if [ -z "$WORK_DIR" ]; then
    WORK_DIR=$(mktemp -d /tmp/codex-tg-v3-matrix-XXXXXX)
else
    mkdir -p -- "$WORK_DIR"
    WORK_DIR=$(mktemp -d "${WORK_DIR%/}/codex-tg-matrix-XXXXXXXX")
fi
trap cleanup EXIT
chmod 755 "$WORK_DIR"
mkdir -p "$WORK_DIR/matrix" "$WORK_DIR/pip-cache" "$WORK_DIR/logs"

prepare_host_python() {
    if python3 -c 'import cryptography, httpx, sys, tomlkit
if sys.version_info < (3, 11):
    import tomli
else:
    import tomllib' >/dev/null 2>&1; then
        printf 'python3'
        return 0
    fi
    local venv_dir="$WORK_DIR/host-venv"
    printf '[matrix] Creating temporary host venv for prepare_matrix.py...\n' >&2
    python3 -m venv "$venv_dir" >&2
    PIP_CACHE_DIR="$WORK_DIR/pip-cache" PIP_DISABLE_PIP_VERSION_CHECK=1 \
        "$venv_dir/bin/python" -m pip install -q cryptography httpx tomlkit tomli >&2
    printf '%s' "$venv_dir/bin/python"
}

slugify() {
    printf '%s' "$1" | tr ':/.' '---' | tr -cd 'a-zA-Z0-9-'
}

HOST_PYTHON=$(prepare_host_python)
PREPARE_ARGS=(
    "$SCRIPT_DIR/prepare_matrix.py"
    --output "$WORK_DIR/matrix"
    --repo-root "$REPO_ROOT"
    --cache-port 18080
)
if [ "$DIRECT_UPSTREAM" -eq 1 ]; then
    PREPARE_ARGS+=(--direct-upstream)
fi

printf '[matrix] Preparing signed candidate, synthetic patch and historical v3.2.0 releases and upstream components.json...\n'
"$HOST_PYTHON" "${PREPARE_ARGS[@]}"

IFS=',' read -r -a OS_LIST <<<"$OS_CSV"
IFS=',' read -r -a SCENARIO_LIST <<<"$SCENARIOS_CSV"

RESULT_OS=()
RESULT_SCENARIO=()
RESULT_STATUS=()
RESULT_SECONDS=()
PASSED_COUNT=0
FAILED_COUNT=0

for os_image in "${OS_LIST[@]}"; do
    os_image=$(printf '%s' "$os_image" | tr -d '[:space:]')
    [ -n "$os_image" ] || continue
    slug=$(slugify "$os_image")
    base_tag="codex-tg-v3-matrix-base-${slug}-${RUN_ID}"
    ctx_dir="$WORK_DIR/docker-${slug}"
    mkdir -p "$ctx_dir"
    cat >"$ctx_dir/Dockerfile" <<EOF
FROM ${os_image}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -qq \
    && apt-get install -y -qq ca-certificates curl git iproute2 openssl python3 python3-venv tar passwd util-linux >/dev/null \
    && rm -rf /var/lib/apt/lists/*
EOF

    printf '[matrix] Building thin base image %s (from %s)...\n' "$base_tag" "$os_image"
    BUILT_IMAGES+=("$base_tag")
    docker build -q -t "$base_tag" "$ctx_dir" >/dev/null

    for scenario in "${SCENARIO_LIST[@]}"; do
        scenario=$(printf '%s' "$scenario" | tr -d '[:space:]')
        [ -n "$scenario" ] || continue

        container_name="codex-tg-v3-matrix-run-${RUN_ID}-${slug}-${scenario}"
        case_log="$WORK_DIR/logs/${slug}-${scenario}.log"
        start_ts=$(date +%s)
        printf '[matrix] Running %-14s Scenario %s ...\n' "$os_image" "$scenario"

        ACTIVE_CONTAINER="$container_name"
        set +e
        docker run --rm \
            --name "$container_name" \
            -e PIP_CACHE_DIR=/pip-cache \
            -e MATRIX_ISOLATED=1 \
            -e MATRIX_OS="$os_image" \
            -e MATRIX_SCENARIO="$scenario" \
            -e MATRIX_DIRECT_UPSTREAM="$DIRECT_UPSTREAM" \
            -v "$REPO_ROOT/installer:/matrix-src/installer:ro" \
            -v "$REPO_ROOT/gateway:/matrix-src/gateway:ro" \
            -v "$REPO_ROOT/VERSION:/matrix-src/VERSION:ro" \
            -v "$SCRIPT_DIR:/matrix-bin:ro" \
            -v "$WORK_DIR/matrix:/matrix-data:ro" \
            -v "$WORK_DIR/pip-cache:/pip-cache" \
            "$base_tag" \
            bash /matrix-bin/run_scenario.sh "$scenario" >"$case_log" 2>&1
        rc=$?
        set -e
        ACTIVE_CONTAINER=""

        end_ts=$(date +%s)
        elapsed=$((end_ts - start_ts))
        RESULT_OS+=("$os_image")
        RESULT_SCENARIO+=("$scenario")
        RESULT_SECONDS+=("$elapsed")

        if [ "$rc" -eq 0 ]; then
            RESULT_STATUS+=("PASS")
            PASSED_COUNT=$((PASSED_COUNT + 1))
            printf '[matrix] PASS  %-14s Scenario %s (%ss)\n' "$os_image" "$scenario" "$elapsed"
        else
            RESULT_STATUS+=("FAIL")
            FAILED_COUNT=$((FAILED_COUNT + 1))
            printf '[matrix] FAIL  %-14s Scenario %s (%ss, exit=%s)\n' "$os_image" "$scenario" "$elapsed" "$rc" >&2
            printf -- '----- Tail of %s -----\n' "$case_log" >&2
            tail -n 120 "$case_log" >&2 || true
            printf -- '----- End tail -----\n' >&2
        fi
    done
done

TOTAL_COUNT=$((PASSED_COUNT + FAILED_COUNT))
printf '\n================ Installer Matrix Summary ================\n'
printf '%-16s | %-10s | %-6s | %s\n' "OS Image" "Scenario" "Result" "Duration"
printf -- '%-16s-+-%-10s-+-%-6s-+-%s\n' "----------------" "----------" "------" "--------"
idx=0
while [ "$idx" -lt "$TOTAL_COUNT" ]; do
    printf '%-16s | %-10s | %-6s | %ss\n' \
        "${RESULT_OS[$idx]}" \
        "${RESULT_SCENARIO[$idx]}" \
        "${RESULT_STATUS[$idx]}" \
        "${RESULT_SECONDS[$idx]}"
    idx=$((idx + 1))
done
printf '==========================================================\n'
printf 'Total: %s | Passed: %s | Failed: %s\n' "$TOTAL_COUNT" "$PASSED_COUNT" "$FAILED_COUNT"

[ "$FAILED_COUNT" -eq 0 ]
