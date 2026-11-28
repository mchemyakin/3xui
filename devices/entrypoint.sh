#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

export HOME=/home/sota
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_DATA_HOME="$HOME/.local/share"
export XDG_CACHE_HOME="$HOME/.cache"
export XDG_RUNTIME_DIR=/run/user/10001
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
export DISPLAY="${DISPLAY:-:99}"
export XAUTHORITY="$XDG_RUNTIME_DIR/Xauthority"

fail() {
    printf 'error=%s\n' "$1" >&2
    exit 1
}

[[ -r /etc/machine-id && -s /etc/machine-id ]] || fail machine_id_not_provisioned
[[ -w /var/lib/sota-connect && -w "$HOME" ]] || fail state_not_writable

mkdir -p /run/sota-connect /tmp/.X11-unix "$XDG_RUNTIME_DIR" \
    "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME"
chmod 1777 /tmp/.X11-unix
chmod 0700 /run/sota-connect "$XDG_RUNTIME_DIR" \
    "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME"

pids=()

cleanup() {
    status=$?
    trap - EXIT INT TERM
    if ((${#pids[@]})); then
        kill "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 0' INT TERM

wait_for_socket() {
    local pid=$1
    local socket=$2
    local code=$3
    for _ in {1..100}; do
        [[ -S "$socket" ]] && return 0
        kill -0 "$pid" 2>/dev/null || fail "$code"
        sleep 0.1
    done
    fail "$code"
}

dbus-daemon --session --nofork --nopidfile \
    --address="$DBUS_SESSION_BUS_ADDRESS" &
pids+=("$!")
wait_for_socket "${pids[-1]}" "$XDG_RUNTIME_DIR/bus" dbus_start_failed

gnome-keyring-daemon --foreground --components=secrets &
pids+=("$!")

touch "$XAUTHORITY"
chmod 0600 "$XAUTHORITY"
xauth -f "$XAUTHORITY" add "$DISPLAY" MIT-MAGIC-COOKIE-1 "$(mcookie)" >/dev/null

Xvfb "$DISPLAY" -screen 0 "${SOTA_DEVICE_SCREEN:-1280x800x24}" \
    -auth "$XAUTHORITY" -nolisten tcp -noreset &
pids+=("$!")
wait_for_socket "${pids[-1]}" "/tmp/.X11-unix/X${DISPLAY#:}" xvfb_start_failed

openbox &
pids+=("$!")

/usr/libexec/sota-connect/kittend \
    --state-dir /var/lib/sota-connect \
    --endpoint /run/sota-connect/kittend.sock \
    --socket-group sota-connect &
pids+=("$!")
wait_for_socket "${pids[-1]}" /run/sota-connect/kittend.sock kittend_start_failed

/usr/bin/sotavpn &
pids+=("$!")

set +e
wait -n "${pids[@]}"
status=$?
set -e
exit "$status"
