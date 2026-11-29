#!/usr/bin/env bash

device_proxy_port() {
    [[ "$1" =~ ^group-[1-9][0-9]*$ ]] || return 1
    local number=${1#group-}
    if [[ "$1" == group-4 ]]; then
        printf '2080\n'
    elif ((10#$number <= 3)); then
        printf '%s\n' "$((2080 + 10#$number))"
    else
        ((10#$number >= 5 && 10#$number <= 63456)) || return 1
        printf '%s\n' "$((2079 + 10#$number))"
    fi
}

DEVICE_ID=${SOTA_DEVICE_ID:-group-4}
DEVICES_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
STATE_ROOT=${SOTA_DEVICE_STATE_ROOT:-/var/lib/sota-devices}
DEVICE_DIR="$STATE_ROOT/$DEVICE_ID"
if [[ "$DEVICE_ID" =~ ^group-[1-9][0-9]*$ ]]; then
    DEFAULT_PROXY_PORT=$(device_proxy_port "$DEVICE_ID")
else
    DEFAULT_PROXY_PORT=2080
fi
PROXY_PORT=${SOTA_DEVICE_PROXY_PORT:-$DEFAULT_PROXY_PORT}
device_display() {
    case "$1" in
        group-1) printf ':100\n' ;;
        group-2) printf ':101\n' ;;
        group-3) printf ':102\n' ;;
        group-4) printf ':99\n' ;;
        group-5) printf ':103\n' ;;
        group-*) printf ':%s\n' "$((98 + ${1#group-}))" ;;
        *) return 1 ;;
    esac
}

DEVICE_DISPLAY=${SOTA_DEVICE_DISPLAY:-$(device_display "$DEVICE_ID")}
CONTAINER_NAME="sota-device-$DEVICE_ID"
COMPOSE_PROJECT="sota-device-$DEVICE_ID"
MEMINFO=${SOTA_DEVICE_MEMINFO:-/proc/meminfo}
export SOTA_DEVICE_ID="$DEVICE_ID"
export SOTA_DEVICE_STATE_ROOT="$STATE_ROOT"
export SOTA_DEVICE_PROXY_PORT="$PROXY_PORT"
export SOTA_DEVICE_COMPOSE_PROJECT="$COMPOSE_PROJECT"
export SOTA_DEVICE_DISPLAY="$DEVICE_DISPLAY"

fail() {
    printf 'error=%s\n' "$1" >&2
    exit 1
}

parse_options() {
    (($# == 0)) || fail usage
    [[ "$DEVICE_ID" =~ ^group-[1-9][0-9]*$ ]] || fail invalid_device_id
}

validate_proxy_settings() {
    [[ "$PROXY_PORT" =~ ^[1-9][0-9]{3,4}$ ]] || fail invalid_proxy_port
    ((10#$PROXY_PORT >= 1024 && 10#$PROXY_PORT <= 65535)) || fail invalid_proxy_port
}

proxy_listeners() {
    command -v ss >/dev/null 2>&1 || fail ss_unavailable
    ss -ltnH | awk -v port="$PROXY_PORT" '$4 ~ (":" port "$") {print $4}'
}

require_proxy_port_available() {
    if proxy_listeners | awk 'NF {found=1} END {exit !found}'; then
        fail local_proxy_port_in_use
    fi
}

require_runtime_resources() {
    local minimum_mb=${1:-${SOTA_DEVICE_MIN_AVAILABLE_MB:-128}}
    [[ "$minimum_mb" =~ ^[0-9]+$ ]] || fail invalid_min_available_mb
    ((10#$minimum_mb >= 80)) || fail invalid_min_available_mb
    command -v journalctl >/dev/null 2>&1 || fail journal_unavailable
    [[ -r "$MEMINFO" ]] || fail meminfo_unavailable
    MEM_AVAILABLE_MB=$(awk '/MemAvailable/ {print int($2/1024)}' "$MEMINFO")
    SWAP_FREE_MB=$(awk '/SwapFree/ {print int($2/1024)}' "$MEMINFO")
    [[ "$MEM_AVAILABLE_MB" =~ ^[0-9]+$ && "$SWAP_FREE_MB" =~ ^[0-9]+$ ]] || fail invalid_resources
    ((MEM_AVAILABLE_MB >= 10#$minimum_mb && MEM_AVAILABLE_MB + SWAP_FREE_MB >= 2048)) || fail insufficient_runtime_resources
    if journalctl -k -b --no-pager -o cat 2>/dev/null | awk \
        'tolower($0) ~ /out of memory|oom-kill|oom_reaper|killed process/ {found=1} END {exit !found}'; then
        fail oom_detected
    fi
}

require_docker() {
    if [[ "$STATE_ROOT" == /var/lib/sota-devices && $EUID -ne 0 ]]; then
        fail root_required
    fi
    command -v docker >/dev/null 2>&1 || fail docker_unavailable
    docker compose version >/dev/null 2>&1 || fail compose_unavailable
}

run_compose() {
    docker compose -f "$DEVICES_DIR/compose.yaml" "$@"
}

backup_state() {
    [[ -d "$DEVICE_DIR" && ! -L "$DEVICE_DIR" ]] || fail state_missing
    local backup_dir="$DEVICE_DIR/backups"
    mkdir -p -- "$backup_dir"
    chmod 0700 "$backup_dir"
    local temporary
    temporary=$(mktemp "$backup_dir/.recreate-backup.XXXXXX")
    chmod 0600 "$temporary"
    if ! tar --exclude='./backups' -C "$DEVICE_DIR" -czf "$temporary" .; then
        rm -f -- "$temporary"
        fail backup_failed
    fi
    local backup_path="$backup_dir/$DEVICE_ID-before-recreate-$(date -u +%Y%m%dT%H%M%SZ)-$$.tar.gz"
    if ! ln -- "$temporary" "$backup_path" 2>/dev/null; then
        rm -f -- "$temporary"
        fail backup_commit_failed
    fi
    chmod 0600 "$backup_path"
    rm -f -- "$temporary"
    printf 'backup=created\n'
}
