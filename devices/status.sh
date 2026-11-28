#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_options "$@"
require_docker
validate_proxy_settings

printf 'network=host\nlocal_proxy_expected=127.0.0.1:%s\n' "$PROXY_PORT"

if [[ -d "$DEVICE_DIR" && ! -L "$DEVICE_DIR" ]]; then
    printf 'device=%s\nstate=present\n' "$DEVICE_ID"
    printf 'state_mode=%s\n' "$(stat -c '%a' "$DEVICE_DIR")"
    printf 'home_mode=%s\n' "$(stat -c '%a' "$DEVICE_DIR/home")"
    printf 'sota_state_mode=%s\n' "$(stat -c '%a' "$DEVICE_DIR/sota-connect")"
    if [[ -f "$DEVICE_DIR/machine-id" && ! -L "$DEVICE_DIR/machine-id" && -s "$DEVICE_DIR/machine-id" ]]; then
        printf 'machine_id=present\nmachine_id_mode=%s\n' "$(stat -c '%a' "$DEVICE_DIR/machine-id")"
    else
        printf 'machine_id=missing_or_invalid\n'
    fi
else
    printf 'device=%s\nstate=missing\nmachine_id=missing\n' "$DEVICE_ID"
fi

listeners=$(proxy_listeners)
if [[ -z "$listeners" ]]; then
    printf 'local_proxy_listener=absent\n'
else
    listener_scope=loopback
    while IFS= read -r address; do
        [[ "$address" == "127.0.0.1:$PROXY_PORT" ]] || listener_scope=unsafe
    done <<< "$listeners"
    printf 'local_proxy_listener=%s\n' "$listener_scope"
fi

if docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
    docker inspect --format 'container={{.State.Status}} oom_killed={{.State.OOMKilled}} exit_code={{.State.ExitCode}}' "$CONTAINER_NAME"
else
    printf 'container=absent\n'
fi
