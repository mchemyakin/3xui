#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
VERSION=$(awk -F'"' '/^PACKAGE_TAG=/{print $2}' "$ROOT/install.sh" | sed 's/^v//')
ARCHIVE="$ROOT/dist/3xui-${VERSION}-source.tar.gz"
ARCHIVE_NAME=$(basename "$ARCHIVE")
[[ -f $ARCHIVE && -f $ARCHIVE.sha256 ]] || { printf 'Run the CI source packaging step first.\n' >&2; exit 1; }
command -v docker >/dev/null 2>&1 || { printf 'Docker is required for the isolated Ubuntu smoke.\n' >&2; exit 1; }
DIGEST=$(awk '{print $1}' "$ARCHIVE.sha256")
IMAGE="3xui-ubuntu-smoke:local"
NAME="3xui-ubuntu-smoke-$$"

cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker build -q -f "$ROOT/tests/smoke_ubuntu.dockerfile" -t "$IMAGE" "$ROOT/tests" >/dev/null
docker run -d --name "$NAME" --privileged --cgroupns=host \
    --tmpfs /run --tmpfs /run/lock \
    -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -v "$ROOT":/src:ro "$IMAGE" >/dev/null

for _ in $(seq 1 60); do
    status=$(docker exec "$NAME" systemctl is-system-running 2>/dev/null || true)
    [[ $status == running || $status == degraded ]] && break
    sleep 1
done
[[ $status == running || $status == degraded ]] || { docker logs "$NAME"; exit 1; }

docker exec \
    -e XUI_SOURCE_ARCHIVE="/src/dist/$ARCHIVE_NAME" \
    -e XUI_SOURCE_SHA256="$DIGEST" \
    -e XUI_SERVER_IP=127.0.0.1 \
    -e XUI_ALLOW_NON_PUBLIC_IP=1 \
    -e XUI_DEBUG_INSTALL=1 \
    "$NAME" bash /src/install.sh

docker exec "$NAME" bash -c '
    set -e
    systemctl is-active --quiet x-ui
    systemctl is-enabled --quiet x-ui
    test "$(stat -c %a /etc/x-ui/install-result.env)" = 600
    ss -H -lnt "sport = :18443" | grep -q .
    ss -H -lnt "sport = :18444" | grep -q .
    test -z "$(ss -H -lnt "sport = :38443")"
    /opt/sota-3xui-gateway/.venv/bin/sota-3xui-convert --help >/dev/null
'
printf 'Clean Ubuntu 24.04 install smoke passed without VPN traffic.\n'
