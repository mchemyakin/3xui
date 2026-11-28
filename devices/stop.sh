#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
parse_options "$@"
require_docker
run_compose stop
printf 'device=%s\ncontainer=stop_requested\nnetwork=host\n' "$DEVICE_ID"
