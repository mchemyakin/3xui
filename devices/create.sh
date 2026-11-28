#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_options "$@"
require_docker
validate_proxy_settings
if [[ "$DEVICE_ID" == group-4 ]] && [[ "$(docker inspect --format '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null)" == true ]]; then
    printf 'device=group-4\ncontainer=already_running\nnetwork=host\ndisplay=%s\nlocal_proxy_expected=127.0.0.1:%s\n' "$DEVICE_DISPLAY" "$PROXY_PORT"
    exit 0
fi
require_proxy_port_available
docker image inspect "${SOTA_DEVICE_IMAGE:-sota-connect-device:1.8.11}" >/dev/null 2>&1 || fail image_missing
run_compose create
printf 'device=%s\ncompose_project=%s\ncontainer=created_or_present\nnetwork=host\ndisplay=%s\nlocal_proxy_expected=127.0.0.1:%s\n' \
    "$DEVICE_ID" "$COMPOSE_PROJECT" "$DEVICE_DISPLAY" "$PROXY_PORT"
