#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

if [[ $# -ne 2 ]]; then
    printf 'error=usage_fleet_command_group\n' >&2
    exit 1
fi

action=$1
device=$2
[[ "$device" =~ ^group-[1-9][0-9]*$ ]] || {
    printf 'error=invalid_device_id\n' >&2
    exit 1
}

case "$action" in
    create|start|stop|status|recreate) ;;
    *)
        printf 'error=invalid_fleet_action\n' >&2
        exit 1
        ;;
esac

export SOTA_DEVICE_ID="$device"
export SOTA_DEVICE_PROXY_PORT="$(device_proxy_port "$device")"
export SOTA_DEVICE_DISPLAY="$(device_display "$device")"
bash "$DEVICES_DIR/$action.sh"
