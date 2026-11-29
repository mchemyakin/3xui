#!/usr/bin/env bash
set -Eeuo pipefail

umask 077
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

ACTION=${1:-status}
if (($#)); then
    shift
fi
[[ "$DEVICE_ID" =~ ^group-[1-9][0-9]*$ ]] || fail invalid_device_id

SERVER=
IP_ECHO=0
case "$ACTION" in
    start|stop|login|disconnect|status|remove)
        (($# == 0)) || fail usage
        ;;
    connect)
        (($# <= 1)) || fail usage
        SERVER=${1:-${SOTA_DEVICE_SERVER:-}}
        [[ -n "$SERVER" ]] || fail server_required
        [[ ${#SERVER} -le 128 && "$SERVER" =~ ^[[:print:]]+$ ]] || fail invalid_server
        ;;
    check)
        (($# <= 1)) || fail usage
        if (($# == 1)); then
            [[ "$1" == --ip-echo ]] || fail usage
            IP_ECHO=1
        fi
        ;;
    *) fail invalid_action ;;
esac

require_docker
validate_proxy_settings

RUNTIME_DIR="$DEVICE_DIR/runtime"
SECRETS_DIR="$DEVICE_DIR/secrets"
LOGIN_STATE="$RUNTIME_DIR/login-state"
CONNECTION_STATE="$RUNTIME_DIR/connection-state"
PROXY_STATE="$RUNTIME_DIR/proxy-endpoint"
SERVER_STATE="$RUNTIME_DIR/server"
LAST_CHECK_STATE="$RUNTIME_DIR/last-check"
ACCESS_KEY_FILE="$SECRETS_DIR/access-key"
SCREENSHOT_DIR="$DEVICE_DIR/home/.device-action"
SCREENSHOT="$SCREENSHOT_DIR/capture.png"
LOCK_PATH="$STATE_ROOT/.$DEVICE_ID.action.lock"
fallback_lock=
key_temporary=
curl_error=

cleanup() {
    if [[ -n "$key_temporary" && -f "$key_temporary" ]]; then
        rm -f -- "$key_temporary"
    fi
    if [[ -n "$curl_error" && -f "$curl_error" ]]; then
        rm -f -- "$curl_error"
    fi
    if [[ -f "$SCREENSHOT" ]]; then
        rm -f -- "$SCREENSHOT"
    fi
    rm -f -- "$SCREENSHOT_DIR/access-key"
    if [[ -n "$fallback_lock" && -d "$fallback_lock" ]]; then
        rmdir -- "$fallback_lock" 2>/dev/null || true
    fi
}
trap cleanup EXIT

acquire_action_lock() {
    mkdir -p "$STATE_ROOT"
    chmod 0700 "$STATE_ROOT"
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$LOCK_PATH"
        chmod 0600 "$LOCK_PATH"
        flock -n 9 || fail action_locked
    else
        fallback_lock="$LOCK_PATH.d"
        mkdir -- "$fallback_lock" 2>/dev/null || fail action_locked
    fi
}

prepare_runtime() {
    mkdir -p "$RUNTIME_DIR" "$SECRETS_DIR" "$SCREENSHOT_DIR"
    chmod 0700 "$RUNTIME_DIR" "$SECRETS_DIR" "$SCREENSHOT_DIR"
    if [[ $EUID -eq 0 ]]; then
        chown 10001:10001 "$RUNTIME_DIR" "$SECRETS_DIR" "$SCREENSHOT_DIR"
    fi
}

write_state() {
    local path=$1
    local value=$2
    local temporary
    temporary=$(mktemp "$RUNTIME_DIR/.state.XXXXXX")
    printf '%s\n' "$value" > "$temporary"
    chmod 0600 "$temporary"
    if [[ $EUID -eq 0 ]]; then
        chown 10001:10001 "$temporary"
    fi
    mv -f -- "$temporary" "$path"
}

read_state() {
    local path=$1
    local default=$2
    if [[ -f "$path" ]]; then
        local value
        IFS= read -r value < "$path" || true
        printf '%s\n' "${value:-$default}"
    else
        printf '%s\n' "$default"
    fi
}

require_running() {
    [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)" == true ]] || fail container_not_running
}

gui_exec() {
    docker exec -e DISPLAY="$DEVICE_DISPLAY" -e XAUTHORITY=/run/user/10001/Xauthority \
        "$CONTAINER_NAME" "$@"
}

gui_exec_stdin() {
    docker exec -i -e DISPLAY="$DEVICE_DISPLAY" -e XAUTHORITY=/run/user/10001/Xauthority \
        "$CONTAINER_NAME" "$@"
}

capture_text() {
    local text
    gui_exec scrot -o -F /home/sota/.device-action/capture.png
    text=$(gui_exec tesseract /home/sota/.device-action/capture.png stdout --psm 11)
    rm -f -- "$SCREENSHOT"
    printf '%s\n' "$text"
}

gui_click_text() {
    local target=$1
    local tsv coordinates
    gui_exec scrot -o -F /home/sota/.device-action/capture.png
    tsv=$(gui_exec tesseract /home/sota/.device-action/capture.png stdout --psm 11 tsv)
    rm -f -- "$SCREENSHOT"
    local x y
    coordinates=$(printf '%s\n' "$tsv" | awk -v target="$target" '
        $12 == target {
            count++
            if (count == 1) {
                x = int($7 + $9 / 2)
                y = int($8 + $10 / 2)
            }
        }
        END {
            if (count != 1) exit 1
            print x, y
        }
    ') || fail "gui_target_missing_$target"
    read -r x y <<< "$coordinates"
    gui_exec xdotool mousemove "$x" "$y" click 1
}

gui_type_file() {
    local staged="$SCREENSHOT_DIR/access-key"
    cp "$1" "$staged"
    chmod 0600 "$staged"
    chown 10001:10001 "$staged"
    gui_exec xdotool type --file "/home/sota/.device-action/access-key"
}

gui_type_text() {
    printf '%s' "$1" | gui_exec_stdin xdotool type --file -
}

marker_present() {
    local text=$1
    local marker=$2
    printf '%s\n' "$text" | awk -v marker="$marker" '
        BEGIN {
            marker = tolower(marker)
        }
        index(tolower($0), marker) {found = 1}
        END {exit !found}
    '
}

exact_line_present() {
    local text=$1
    local expected=$2
    printf '%s\n' "$text" | awk -v expected="$expected" '
        BEGIN {
            expected = tolower(expected)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", expected)
            gsub(/[[:space:]]+/, " ", expected)
        }
        {
            line = tolower($0)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
            gsub(/[[:space:]]+/, " ", line)
            if (line == expected) found = 1
        }
        END {exit !found}
    '
}

validate_key_file() {
    local size key
    size=$(stat -c '%s' "$1")
    [[ "$size" =~ ^[0-9]+$ ]] || fail invalid_key_size
    ((size >= 8 && size <= 4096)) || fail invalid_key_size
    key=$(<"$1")
    [[ "$key" =~ ^[[:graph:]]+$ ]] || fail invalid_key_charset
}

validate_ip_echo() {
    local address=$1
    if [[ "$address" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        local IFS=.
        local octets=($address)
        local octet
        for octet in "${octets[@]}"; do
            ((10#$octet <= 255)) || fail invalid_ip_echo
        done
    else
        [[ ${#address} -ge 2 && ${#address} -le 45 && "$address" == *:* && "$address" =~ ^[0-9A-Fa-f:]+$ ]] || fail invalid_ip_echo
    fi
}

prepare_key() {
    local candidate=${SOTA_DEVICE_ACCESS_KEY_FILE:-}
    if [[ -n "$candidate" ]]; then
        [[ -f "$candidate" && ! -L "$candidate" ]] || fail invalid_key_file
        [[ "$(stat -c '%a' "$candidate")" == 600 ]] || fail invalid_key_permissions
    elif [[ -f "$ACCESS_KEY_FILE" && -t 0 ]]; then
        candidate=$ACCESS_KEY_FILE
    elif [[ -f "$ACCESS_KEY_FILE" ]]; then
        local supplied
        if IFS= read -r supplied; then
            supplied=${supplied%$'\r'}
            key_temporary=$(mktemp "$RUNTIME_DIR/.key-input.XXXXXX")
            printf '%s' "$supplied" > "$key_temporary"
            chmod 0600 "$key_temporary"
            candidate=$key_temporary
            if IFS= read -r supplied; then
                fail multiline_key
            fi
        else
            candidate=$ACCESS_KEY_FILE
        fi
    else
        local supplied
        IFS= read -r supplied || fail key_required
        supplied=${supplied%$'\r'}
        key_temporary=$(mktemp "$RUNTIME_DIR/.key-input.XXXXXX")
        printf '%s' "$supplied" > "$key_temporary"
        chmod 0600 "$key_temporary"
        candidate=$key_temporary
        if [[ ! -t 0 ]] && IFS= read -r supplied; then
            fail multiline_key
        fi
    fi
    chmod 0600 "$candidate"
    validate_key_file "$candidate"
    if [[ -f "$ACCESS_KEY_FILE" ]]; then
        cmp -s "$candidate" "$ACCESS_KEY_FILE" || fail different_access_key
    else
        local committed
        committed=$(mktemp "$SECRETS_DIR/.access-key.XXXXXX")
        cat "$candidate" > "$committed"
        chmod 0600 "$committed"
        if [[ $EUID -eq 0 ]]; then
            chown 10001:10001 "$committed"
        fi
        if ! ln "$committed" "$ACCESS_KEY_FILE" 2>/dev/null; then
            rm -f -- "$committed"
            fail access_key_commit_failed
        fi
        chmod 0600 "$ACCESS_KEY_FILE"
        rm -f -- "$committed"
    fi
    KEY_SOURCE=$ACCESS_KEY_FILE
}

login_action() {
    prepare_runtime
    require_running
    if [[ "$(read_state "$LOGIN_STATE" unauthenticated)" == authenticated ]]; then
        printf 'login=already_authenticated\n'
        return 0
    fi
    gui_exec xdotool search --name '^sotavpn$' windowmove 425 0 windowactivate --sync
    local text
    text=$(capture_text)
    if marker_present "$text" "${SOTA_DEVICE_AUTH_TEXT:-Best server}"; then
        write_state "$LOGIN_STATE" authenticated
        write_state "$CONNECTION_STATE" false
        printf 'login=already_authenticated\n'
        return 0
    fi
    prepare_key
    gui_exec xdotool mousemove 640 380 click 1 key ctrl+a
    gui_type_file "$KEY_SOURCE"
    sleep 1
    gui_exec xdotool mousemove 640 712 click 1
    sleep 20
    text=$(capture_text)
    if marker_present "$text" "invalid key" || marker_present "$text" "login failed"; then
        fail login_rejected
    fi
    marker_present "$text" "${SOTA_DEVICE_AUTH_TEXT:-Best server}" || fail login_unverified
    write_state "$LOGIN_STATE" authenticated
    write_state "$CONNECTION_STATE" false
    printf 'login=authenticated\n'
}

discover_proxy() {
    local pids line address port pid
    local ports=()
    pids=$(docker top "$CONTAINER_NAME" -eo pid=,comm= | awk '$2 ~ /^(kittend|sotavpn)$/ {print $1}')
    [[ -n "$pids" ]] || fail official_process_missing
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
    local unique
    unique=$(printf '%s\n' "${ports[@]}" | awk 'NF && !seen[$1]++ {print $1}')
    [[ "$(printf '%s\n' "$unique" | awk 'NF {count++} END {print count+0}')" == 1 ]] || fail proxy_listener_missing_or_ambiguous
    [[ "$unique" == "$PROXY_PORT" ]] || fail proxy_port_mismatch
    printf '127.0.0.1:%s\n' "$unique"
}

connect_action() {
    prepare_runtime
    require_running
    [[ "$(read_state "$LOGIN_STATE" unauthenticated)" == authenticated ]] || fail login_required
    gui_exec xdotool key ctrl+f
    gui_type_text "$SERVER"
    gui_exec xdotool key Return
    sleep 1
    local text
    text=$(capture_text)
    exact_line_present "$text" "$SERVER" || fail exact_server_not_found
    marker_present "$text" "${SOTA_DEVICE_BEST_OFF_TEXT:-Best server: off}" || fail best_server_not_disabled
    marker_present "$text" "${SOTA_DEVICE_AUTOCONNECT_OFF_TEXT:-Auto-connect: off}" || fail autoconnect_not_disabled
    marker_present "$text" "${SOTA_DEVICE_LOCAL_PROXY_ON_TEXT:-Local proxy: on}" || fail local_proxy_not_enabled
    local endpoint
    endpoint=$(discover_proxy)
    gui_click_text Connect
    sleep 1
    text=$(capture_text)
    if ! marker_present "$text" "${SOTA_DEVICE_CONNECTED_TEXT:-Connected}" && ! marker_present "$text" Disconnect; then
        fail connect_unverified
    fi
    [[ "$(discover_proxy)" == "$endpoint" ]] || fail proxy_listener_changed
    write_state "$PROXY_STATE" "$endpoint"
    write_state "$SERVER_STATE" "$SERVER"
    write_state "$CONNECTION_STATE" true
    printf 'connected=true\nserver=%s\nproxy=%s\n' "$SERVER" "$endpoint"
}

disconnect_action() {
    prepare_runtime
    require_running
    if [[ "$(read_state "$CONNECTION_STATE" false)" != true ]]; then
        printf 'connected=false\n'
        return 0
    fi
    gui_click_text Disconnect
    sleep 1
    local text
    text=$(capture_text)
    marker_present "$text" Connect || fail disconnect_unverified
    write_state "$CONNECTION_STATE" false
    printf 'connected=false\n'
}

check_action() {
    prepare_runtime
    require_running
    [[ "$(read_state "$CONNECTION_STATE" false)" == true ]] || fail not_connected
    local endpoint port started http_code rc elapsed stage
    endpoint=$(discover_proxy)
    port=${endpoint##*:}
    curl_error=$(mktemp "$RUNTIME_DIR/.curl-error.XXXXXX")
    chmod 0600 "$curl_error"
    started=$(date +%s%3N)
    set +e
    http_code=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' \
        --connect-timeout 5 --max-time 10 \
        --proxy "socks5h://$endpoint" https://www.gstatic.com/generate_204 2>"$curl_error")
    rc=$?
    set -e
    elapsed=$(( $(date +%s%3N) - started ))
    if [[ "$rc" -eq 0 && "$http_code" == 204 ]]; then
        stage=ok
    elif [[ "$rc" -eq 28 ]]; then
        stage=proxy_timeout
    elif [[ "$rc" -eq 7 ]]; then
        stage=proxy_connect
    elif [[ "$rc" -eq 5 || "$rc" -eq 6 ]]; then
        stage=dns
    elif [[ "$rc" -eq 35 || "$rc" -eq 51 || "$rc" -eq 58 || "$rc" -eq 60 ]]; then
        stage=tls
    elif [[ "$rc" -eq 0 ]]; then
        stage=upstream_http
    else
        stage=network
    fi
    write_state "$LAST_CHECK_STATE" "ok=$([[ "$stage" == ok ]] && printf true || printf false)
http_status=$http_code
latency_ms=$elapsed
stage=$stage
ip_echo=absent"
    printf 'check_ok=%s\nhttp_status=%s\nlatency_ms=%s\nstage=%s\n' \
        "$([[ "$stage" == ok ]] && printf true || printf false)" "$http_code" "$elapsed" "$stage"
    [[ "$stage" == ok ]] || return 1
    if [[ "$IP_ECHO" -eq 1 ]]; then
        local ip
        ip=$(curl --silent --show-error --connect-timeout 5 --max-time 10 \
            --proxy "socks5h://$endpoint" https://api.ipify.org 2>"$curl_error") || fail ip_echo_failed
        validate_ip_echo "$ip"
        write_state "$LAST_CHECK_STATE" "ok=true
http_status=$http_code
latency_ms=$elapsed
stage=ok
ip_echo=present"
        printf 'egress_ip=%s\n' "$ip"
    fi
}

status_action() {
    local running
    running=$(docker inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || printf false)
    printf 'running=%s\nlogin=%s\nconnected=%s\n' \
        "$running" \
        "$(read_state "$LOGIN_STATE" unauthenticated)" \
        "$(read_state "$CONNECTION_STATE" false)"
    if [[ -f "$PROXY_STATE" ]]; then
        printf 'proxy=%s\n' "$(read_state "$PROXY_STATE" absent)"
    else
        printf 'proxy=absent\n'
    fi
    if [[ -f "$SERVER_STATE" ]]; then
        printf 'server=%s\n' "$(read_state "$SERVER_STATE" unknown)"
    fi
    if [[ -f "$LAST_CHECK_STATE" ]]; then
        awk -F= '/^(ok|http_status|latency_ms|stage|ip_echo)=/ {print "last_" $0}' "$LAST_CHECK_STATE"
    fi
}

case "$ACTION" in
    start)
        acquire_action_lock
        prepare_runtime
        write_state "$CONNECTION_STATE" false
        bash "$DEVICES_DIR/start.sh"
        printf 'action=start_complete\n'
        ;;
    stop)
        acquire_action_lock
        prepare_runtime
        bash "$DEVICES_DIR/stop.sh"
        write_state "$CONNECTION_STATE" false
        printf 'action=stop_complete\n'
        ;;
    login)
        acquire_action_lock
        login_action
        ;;
    connect)
        acquire_action_lock
        connect_action
        ;;
    disconnect)
        acquire_action_lock
        disconnect_action
        ;;
    remove)
        acquire_action_lock
        prepare_runtime
        if [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)" == true ]]; then
            run_compose stop
        fi
        run_compose down
        write_state "$CONNECTION_STATE" false
        printf 'action=remove_complete\n'
        ;;
    check)
        acquire_action_lock
        check_action
        ;;
    status)
        status_action
        ;;
esac
