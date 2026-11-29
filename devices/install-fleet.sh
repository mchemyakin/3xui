#!/usr/bin/env bash
set -Eeuo pipefail

umask 077

SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
INSTALL_DIR=${SOTA_DEVICE_INSTALL_DIR:-/opt/sota-device-pilot}
SOTA_CONNECT_DEB_URL=https://github.com/sotavpn/sotavpn-app/releases/download/v1.8.11/sotaconnect_amd64.deb
SOTA_CONNECT_DEB_SHA256=383b8e5dee3efeead68c69e1cc27d90601299689f764e73fda5ea14afb9fa765
temporary=

cleanup() {
    if [[ -n "$temporary" && -f "$temporary" ]]; then
        rm -f -- "$temporary"
    fi
}
trap cleanup EXIT

fail() {
    printf 'error=%s\n' "$1" >&2
    exit 1
}

[[ $EUID -eq 0 ]] || fail root_required
# shellcheck disable=SC1091
source /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || fail ubuntu_2404_required

source "$SOURCE_DIR/common.sh"
require_runtime_resources 128
install -d -m 0700 "$INSTALL_DIR"
INSTALL_DIR=$(cd -- "$INSTALL_DIR" && pwd)
disk_free_mb=$(df -Pm "$INSTALL_DIR" | awk 'NR == 2 {print $4}')
[[ "$disk_free_mb" =~ ^[0-9]+$ ]] || fail invalid_disk_space
((disk_free_mb >= 4096)) || fail insufficient_disk_space
printf 'resource_guard=ok\nmem_available_mb=%s\nswap_free_mb=%s\ndisk_free_mb=%s\n' \
    "$MEM_AVAILABLE_MB" "$SWAP_FREE_MB" "$disk_free_mb"

export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update
apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 \
    install -y --no-install-recommends \
    ca-certificates curl docker.io docker-compose-v2 gzip iproute2 tar util-linux
if [[ "$(systemctl is-active docker.service 2>/dev/null || true)" != active ]]; then
    systemctl enable --now docker.service
fi
require_docker
docker info >/dev/null 2>&1 || fail docker_daemon_unavailable

if [[ "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
    for file in provision.sh common.sh create.sh start.sh stop.sh status.sh recreate.sh fleet.sh device_action.sh device-idle.sh install-fleet.sh entrypoint.sh verify-image.sh; do
        install -m 0755 "$SOURCE_DIR/$file" "$INSTALL_DIR/$file"
    done
    for file in Dockerfile compose.yaml .dockerignore; do
        install -m 0644 "$SOURCE_DIR/$file" "$INSTALL_DIR/$file"
    done
fi

cd "$INSTALL_DIR"
package=sotaconnect_amd64.deb
if [[ -f "$package" ]]; then
    printf '%s  %s\n' "$SOTA_CONNECT_DEB_SHA256" "$package" | sha256sum -c -
else
    temporary=$(mktemp "$INSTALL_DIR/.sotaconnect.XXXXXX")
    chmod 0600 "$temporary"
    if ! curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
        --connect-timeout 15 --max-time 180 "$SOTA_CONNECT_DEB_URL" -o "$temporary"; then
        rm -f -- "$temporary"
        fail official_deb_download_failed
    fi
    if ! printf '%s  %s\n' "$SOTA_CONNECT_DEB_SHA256" "$temporary" | sha256sum -c -; then
        rm -f -- "$temporary"
        fail official_deb_checksum_failed
    fi
    ln "$temporary" "$package" 2>/dev/null || fail official_deb_commit_failed
    chmod 0600 "$package"
    rm -f -- "$temporary"
fi

docker build --network=host --platform linux/amd64 \
    --memory 512m --memory-swap 1024m --cpu-period 100000 --cpu-quota 50000 \
    -t sota-connect-device:1.8.11 "$INSTALL_DIR"
docker run --rm --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true --memory 64m --pids-limit 16 \
    --entrypoint /usr/local/bin/sota-device-verify sota-connect-device:1.8.11

for number in 1 2 3 4 5; do
    export SOTA_DEVICE_ID="group-$number"
    export SOTA_DEVICE_PROXY_PORT="$(device_proxy_port "$SOTA_DEVICE_ID")"
    export SOTA_DEVICE_DISPLAY="$(device_display "$SOTA_DEVICE_ID")"
    bash "$INSTALL_DIR/provision.sh"
    bash "$INSTALL_DIR/create.sh"
done

printf 'fleet_install=complete\ndevices=group-1,group-2,group-3,group-4,group-5\nproxy_map=group-1:2081,group-2:2082,group-3:2083,group-4:2080,group-5:2084\ncontainers_started=no\nsota_login_configured=no\n'
