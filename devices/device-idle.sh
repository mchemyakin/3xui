#!/usr/bin/env bash
set -Eeuo pipefail

umask 077
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

ONLY_DEVICE=${SOTA_DEVICE_ID:-}
IDLE_ONCE=${SOTA_DEVICE_IDLE_ONCE:-0}
LOCK_PATH="$STATE_ROOT/.device-idle.lock"
fallback_lock=

cleanup() {
    if [[ -n "$fallback_lock" && -d "$fallback_lock" ]]; then
        rmdir -- "$fallback_lock" 2>/dev/null || true
    fi
}
trap cleanup EXIT

[[ "$IDLE_ONCE" =~ ^[01]$ ]] || fail invalid_idle_once
if [[ -n "$ONLY_DEVICE" ]]; then
    [[ "$ONLY_DEVICE" =~ ^group-[1-9][0-9]*$ ]] || fail invalid_device_id
fi

if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK_PATH"
    chmod 0600 "$LOCK_PATH"
    flock -n 9 || fail idle_watchdog_locked
else
    fallback_lock="$LOCK_PATH.d"
    mkdir -- "$fallback_lock" 2>/dev/null || fail idle_watchdog_locked
fi

now_seconds() {
    if [[ -n "${SOTA_DEVICE_TIME_FILE:-}" ]]; then
        local value
        IFS= read -r value < "$SOTA_DEVICE_TIME_FILE"
        value=${value%$'\r'}
        [[ "$value" =~ ^[0-9]+$ ]] || return 1
        printf '%s\n' "$value"
    else
        date +%s
    fi
}

load_idle_config() {
    local path=$1 line key value
    AUTO_STOP=true
    IDLE_SECONDS=900
    if [[ ! -e "$path" ]]; then
        return 0
    fi
    [[ -f "$path" && ! -L "$path" && "$(stat -c '%a' "$path")" == 600 ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ -z "$line" || "$line" == \#* ]] && continue
        [[ "$line" == *=* ]] || return 1
        key=${line%%=*}
        value=${line#*=}
        case "$key" in
            auto_stop)
                [[ "$value" == true || "$value" == false ]] || return 1
                AUTO_STOP=$value
                ;;
            idle_seconds)
                [[ "$value" =~ ^[0-9]+$ ]] || return 1
                IDLE_SECONDS=$value
                ;;
            *) return 1 ;;
        esac
    done < "$path"
    ((IDLE_SECONDS == 0 || (IDLE_SECONDS >= 60 && IDLE_SECONDS <= 2147483647))) || return 1
}

docker_running() {
    [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)" == true ]]
}

started_seconds() {
    local started
    started=$(docker inspect --format '{{.State.StartedAt}}' "$CONTAINER_NAME" 2>/dev/null)
    [[ -n "$started" ]] || return 1
    date -d "$started" +%s
}

official_pids() {
    docker top "$CONTAINER_NAME" -eo pid=,comm= | awk '$2 ~ /^(kittend|sotavpn)$/ {print $1}'
}

actual_proxy_port() {
    local pids line address port pid
    local ports=()
    pids=$(official_pids)
    [[ -n "$pids" ]] || return 1
    while IFS= read -r line; do
        address=$(printf '%s\n' "$line" | awk '{print $4}')
        for pid in $pids; do
            if [[ "$line" == *"pid=$pid,"* && "$address" =~ ^127\.0\.0\.1:([0-9]+)$ ]]; then
                port=${address##*:}
                ((10#$port >= 1024 && 10#$port <= 65535)) || continue
                ports+=("$port")
            fi
        done
    done < <(ss -ltnpH)
    local unique count
    unique=$(printf '%s\n' "${ports[@]}" | awk 'NF && !seen[$1]++ {print $1}')
    count=$(printf '%s\n' "$unique" | awk 'NF {count++} END {print count+0}')
    [[ "$count" == 1 && "$unique" == "$PROXY_PORT" ]] || return 1
    printf '%s\n' "$unique"
}

has_established() {
    local expected_port=$1
    local pids line address pid
    pids=$(official_pids)
    [[ -n "$pids" ]] || return 1
    while IFS= read -r line; do
        address=$(printf '%s\n' "$line" | awk '{print $4}')
        [[ "$address" == "127.0.0.1:$expected_port" ]] || continue
        for pid in $pids; do
            [[ "$line" == *"pid=$pid,"* ]] && return 0
        done
    done < <(ss -tnpH state established)
    return 1
}

write_last_activity() {
    local value=$1 temporary
    mkdir -p "$DEVICE_DIR/runtime"
    chmod 0700 "$DEVICE_DIR/runtime"
    temporary=$(mktemp "$DEVICE_DIR/runtime/.idle-activity.XXXXXX")
    printf '%s\n' "$value" > "$temporary"
    chmod 0600 "$temporary"
    if [[ $EUID -eq 0 ]]; then
        chown 10001:10001 "$temporary"
    fi
    mv -f -- "$temporary" "$DEVICE_DIR/runtime/idle-last-activity"
}

check_device() {
    load_idle_config "$DEVICE_DIR/idle.conf" || {
        printf 'device=%s idle_error=invalid_config\n' "$DEVICE_ID"
        return 0
    }
    [[ "$AUTO_STOP" == true && "$IDLE_SECONDS" -ne 0 ]] || return 0
    docker_running || return 0

    local now start last actual_port idle_for grace_for
    now=$(now_seconds) || {
        printf 'device=%s idle_error=invalid_time\n' "$DEVICE_ID"
        return 0
    }
    start=$(started_seconds) || {
        printf 'device=%s idle_error=start_time_unavailable\n' "$DEVICE_ID"
        return 0
    }
    actual_port=$(actual_proxy_port) || {
        printf 'device=%s idle_error=proxy_unavailable\n' "$DEVICE_ID"
        return 0
    }
    if has_established "$actual_port"; then
        write_last_activity "$now"
        printf 'device=%s idle_check=active\n' "$DEVICE_ID"
        return 0
    fi

    last=$start
    if [[ -f "$DEVICE_DIR/runtime/idle-last-activity" ]]; then
        IFS= read -r last < "$DEVICE_DIR/runtime/idle-last-activity"
        last=${last%$'\r'}
        [[ "$last" =~ ^[0-9]+$ ]] || last=$start
    fi
    ((last < start)) && last=$start
    ((last > now)) && last=$now
    if [[ ! -f "$DEVICE_DIR/runtime/idle-last-activity" ]]; then
        write_last_activity "$last"
    fi

    idle_for=$((now - last))
    grace_for=$((now - start))
    if ((idle_for >= IDLE_SECONDS && grace_for >= IDLE_SECONDS)); then
        docker_running || return 0
        printf 'device=%s idle_stop=requested idle_seconds=%s\n' "$DEVICE_ID" "$IDLE_SECONDS"
        bash "$DEVICES_DIR/device_action.sh" stop
    fi
}

run_checks() {
    local device directory
    if [[ -n "$ONLY_DEVICE" ]]; then
        device=$ONLY_DEVICE
        DEVICE_ID=$device
        DEVICE_DIR="$STATE_ROOT/$device"
        CONTAINER_NAME="sota-device-$device"
        PROXY_PORT=$(device_proxy_port "$device")
        export SOTA_DEVICE_ID="$device" SOTA_DEVICE_PROXY_PORT="$PROXY_PORT"
        check_device
        return 0
    fi
    for directory in "$STATE_ROOT"/group-*; do
        [[ -d "$directory" ]] || continue
        device=${directory##*/}
        [[ "$device" =~ ^group-[1-9][0-9]*$ ]] || continue
        DEVICE_ID=$device
        DEVICE_DIR="$STATE_ROOT/$device"
        CONTAINER_NAME="sota-device-$device"
        PROXY_PORT=$(device_proxy_port "$device")
        export SOTA_DEVICE_ID="$device" SOTA_DEVICE_PROXY_PORT="$PROXY_PORT"
        check_device
    done
}

while true; do
    run_checks
    [[ "$IDLE_ONCE" == 1 ]] && break
    sleep 60
done
