#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_options "$@"
require_docker
validate_proxy_settings
require_runtime_resources
require_proxy_port_available
bash "$DEVICES_DIR/provision.sh"
run_compose up -d --no-recreate --no-build
printf 'device=%s\ncontainer=start_requested\nnetwork=host\nlocal_proxy_expected=127.0.0.1:%s\n' "$DEVICE_ID" "$PROXY_PORT"
