#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_options "$@"
require_docker
validate_proxy_settings
require_runtime_resources
bash "$DEVICES_DIR/provision.sh"
run_compose stop
backup_state
require_proxy_port_available
run_compose up -d --force-recreate --no-build
printf 'device=%s\ncontainer=recreated\nmachine_id=preserved\nnetwork=host\nlocal_proxy_expected=127.0.0.1:%s\n' "$DEVICE_ID" "$PROXY_PORT"
