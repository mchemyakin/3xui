#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
VERSION=$(awk -F'"' '/^PACKAGE_TAG=/{print $2}' "$ROOT/install.sh" | sed 's/^v//')
ARCHIVE="$ROOT/dist/3xui-${VERSION}-source.tar.gz"
ARCHIVE_NAME=$(basename "$ARCHIVE")
command -v docker >/dev/null 2>&1 || { printf 'Docker is required for the isolated Ubuntu smoke.\n' >&2; exit 1; }
[[ -f $ARCHIVE && -f $ARCHIVE.sha256 ]] || { printf 'Run the CI source packaging step first.\n' >&2; exit 1; }
DIGEST=$(awk '{print $1}' "$ARCHIVE.sha256")
IMAGE="3xui-ubuntu-smoke:local"
NAME="3xui-ubuntu-smoke-$$"
PROXY_BUILD_ARGS=()
PROXY_ENV_ARGS=()
if [[ -n ${SMOKE_HTTP_PROXY:-} ]]; then
    PROXY_BUILD_ARGS=(
        --build-arg "http_proxy=$SMOKE_HTTP_PROXY"
        --build-arg "https_proxy=$SMOKE_HTTP_PROXY"
    )
    PROXY_ENV_ARGS=(
        -e "http_proxy=$SMOKE_HTTP_PROXY"
        -e "https_proxy=$SMOKE_HTTP_PROXY"
        -e "HTTP_PROXY=$SMOKE_HTTP_PROXY"
        -e "HTTPS_PROXY=$SMOKE_HTTP_PROXY"
        -e "NO_PROXY=127.0.0.1,localhost"
        -e "no_proxy=127.0.0.1,localhost"
        -e "SMOKE_HTTP_PROXY=$SMOKE_HTTP_PROXY"
    )
fi

cleanup() {
    status=$?
    if [[ $status -ne 0 && ${SMOKE_KEEP_CONTAINER_ON_FAILURE:-0} == 1 ]]; then
        printf 'Smoke container retained for diagnosis: %s\n' "$NAME" >&2
        return "$status"
    fi
    docker rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker build -q -f "$ROOT/tests/smoke_ubuntu.dockerfile" -t "$IMAGE" "${PROXY_BUILD_ARGS[@]}" "$ROOT/tests" >/dev/null
docker run -d --name "$NAME" --privileged --cgroupns=host "${PROXY_ENV_ARGS[@]}" \
    --tmpfs /run --tmpfs /run/lock \
    -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -v "$ROOT":/src:ro "$IMAGE" >/dev/null

for _ in $(seq 1 60); do
    status=$(docker exec "$NAME" systemctl is-system-running 2>/dev/null || true)
    [[ $status == running || $status == degraded ]] && break
    sleep 1
done
[[ $status == running || $status == degraded ]] || { docker logs "$NAME"; exit 1; }

docker exec "$NAME" bash -c '
    set -e
    umask 077
    install -d -m 700 /etc/docker
    printf "%s\n" "{\"storage-driver\":\"vfs\"}" > /etc/docker/daemon.json
    chmod 600 /etc/docker/daemon.json
    systemctl daemon-reload
    if systemctl is-active --quiet docker; then
        systemctl restart docker
    fi
'

if [[ -n ${SMOKE_HTTP_PROXY:-} ]]; then
    docker exec "${PROXY_ENV_ARGS[@]}" "$NAME" bash -c '
        set -e
        umask 077
        install -d -m 700 /etc/systemd/system/docker.service.d
        printf "%s\n" \
            "[Service]" \
            "Environment=\"HTTP_PROXY=$SMOKE_HTTP_PROXY\"" \
            "Environment=\"HTTPS_PROXY=$SMOKE_HTTP_PROXY\"" \
            "Environment=\"NO_PROXY=127.0.0.1,localhost\"" \
            > /etc/systemd/system/docker.service.d/proxy.conf
        chmod 600 /etc/systemd/system/docker.service.d/proxy.conf
        systemctl daemon-reload
        if systemctl is-active --quiet docker; then
            systemctl restart docker
        fi
    '
fi

docker exec "${PROXY_ENV_ARGS[@]}" \
    -e XUI_SOURCE_ARCHIVE="/src/dist/$ARCHIVE_NAME" \
    -e XUI_SOURCE_SHA256="$DIGEST" \
    -e XUI_SERVER_IP=127.0.0.1 \
    -e XUI_ALLOW_NON_PUBLIC_IP=1 \
    -e XUI_DEBUG_INSTALL=1 \
    "$NAME" bash -c 'umask 077; bash /src/install.sh > /tmp/install-first.stdout 2>&1'

docker exec "$NAME" bash -c '
    set -e
    systemctl is-active --quiet x-ui
    systemctl is-enabled --quiet x-ui
    systemctl is-active --quiet sota-3xui-helper.socket
    systemctl is-active --quiet sota-3xui-helper.service
    systemctl is-active --quiet sota-export-web.service
    systemctl is-enabled --quiet sota-export-web.service
    test "$(systemctl is-active sota-sing-box 2>/dev/null || true)" = inactive
    test "$(systemctl is-active sota-xray-custom 2>/dev/null || true)" = inactive
    test "$(systemctl is-active sota-xray-latency 2>/dev/null || true)" = inactive
    test "$(stat -c %a /etc/x-ui/install-result.env)" = 600
    test "$(stat -c %a /etc/sota-export-web/install-result.env)" = 600
    test "$(stat -c %a /etc/sota-export-web/admin-password.bcrypt)" = 600
    test "$(stat -c %a /etc/sota-export-web/proxy.env)" = 600
    test "$(stat -c %a /var/lib/sota-export-web/device_id)" = 600
    test "$(stat -c %a /var/lib/sota-3xui-gateway)" = 700
    test "$(stat -c %U:%G:%a /run/sota-3xui-helper/control.sock)" = root:control:660
    test "$(stat -c %U:%G:%a /run/sota-3xui-helper)" = root:control:750
    id -nG sotaexport | grep -qw control
    runuser -u sotaexport -- test -r /opt/sota-export-web/app/main.py
    runuser -u sotaexport -- test -x /opt/sota-export-web/.venv/bin/uvicorn
    ss -H -lnt "sport = :18443" | grep -q .
    ss -H -lnt "sport = :18444" | grep -q .
    ss -H -lnt "sport = :8000" | grep -q 127.0.0.1:8000
    ! ss -H -lnt "sport = :8000" | grep -Eq "0.0.0.0:8000|\*:8000|\[::\]:8000"
    ss -H -lnt "sport = :8444" | grep -q .
    test -z "$(ss -H -lnt "sport = :38443")"
    /opt/sota-3xui-gateway/.venv/bin/sota-3xui-convert --help >/dev/null
    /opt/sota-sing-box/sing-box version | grep -q "sing-box version 1.12.12"
    /opt/sota-xray-custom/xray version >/dev/null
    /opt/sota-xray-latency/xray version >/dev/null
    test "$(stat -c %U:%G:%a /opt/sota-xray-latency)" = sotalatency:sotalatency:700
    test "$(stat -c %U:%G:%a /etc/sota-xray-latency)" = sotalatency:sotalatency:700
    test "$(stat -c %U:%G:%a /var/lib/sota-xray-latency)" = sotalatency:sotalatency:700
    systemd-analyze verify \
        /etc/systemd/system/sota-3xui-helper.service \
        /etc/systemd/system/sota-3xui-helper.socket \
        /etc/systemd/system/sota-sing-box.service \
        /etc/systemd/system/sota-xray-custom.service \
        /etc/systemd/system/sota-xray-latency.service \
        /etc/systemd/system/sota-export-web.service
    admin_password=$(sed -n "s/^ADMIN_PASSWORD=//p" /etc/sota-export-web/install-result.env)
    test "$(curl -sS --noproxy "*" --max-time 15 -o /dev/null -w "%{http_code}" http://127.0.0.1:8000/api/session)" = 403
    test "$(curl -k -sS --noproxy "*" --max-time 15 -o /dev/null -w "%{http_code}" https://127.0.0.1:8444/api/session)" = 401
    test "$(curl -k -sS --noproxy "*" --max-time 15 -u "admin:$admin_password" -o /dev/null -w "%{http_code}" https://127.0.0.1:8444/api/session)" = 200
    test "$(curl -k -sS --noproxy "*" --max-time 15 -o /dev/null -w "%{http_code}" https://127.0.0.1:8444/api/broker/exports/export-1/raw)" = 401
    umask 077
    sha256sum \
        /etc/x-ui/x-ui.db \
        /etc/x-ui/install-result.env \
        /etc/sota-export-web/install-result.env \
        /etc/sota-export-web/admin-password.bcrypt \
        /etc/sota-export-web/proxy.env \
        /var/lib/sota-export-web/device_id \
        > /tmp/persistence.before
'

docker exec "${PROXY_ENV_ARGS[@]}" \
    -e XUI_SOURCE_ARCHIVE="/src/dist/$ARCHIVE_NAME" \
    -e XUI_SOURCE_SHA256="$DIGEST" \
    -e XUI_SERVER_IP=127.0.0.1 \
    -e XUI_ALLOW_NON_PUBLIC_IP=1 \
    "$NAME" bash -c 'umask 077; bash /src/install.sh > /tmp/install-rerun.stdout 2>&1'

docker exec "$NAME" bash -c '
    set -e
    sha256sum -c --quiet /tmp/persistence.before
    systemctl is-active --quiet x-ui
    systemctl is-active --quiet sota-3xui-helper.service
    systemctl is-active --quiet sota-export-web.service
    test "$(systemctl is-active sota-sing-box 2>/dev/null || true)" = inactive
    test "$(systemctl is-active sota-xray-custom 2>/dev/null || true)" = inactive
    test "$(systemctl is-active sota-xray-latency 2>/dev/null || true)" = inactive
'

docker exec -i "$NAME" python3 - <<'PY'
import sqlite3
from pathlib import Path

connection = sqlite3.connect("file:/etc/x-ui/x-ui.db?mode=ro", uri=True)
for table in ("inbounds", "client_traffics"):
    if connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != 0:
        raise SystemExit(f"Install/rerun created an unexpected {table} entry")
output = "".join(
    Path(path).read_text(encoding="utf-8")
    for path in ("/tmp/install-first.stdout", "/tmp/install-rerun.stdout")
)
secrets = []
for path, keys in (
    ("/etc/x-ui/install-result.env", ("XUI_PASSWORD", "XUI_WEB_BASE_PATH")),
    ("/etc/sota-export-web/install-result.env", ("ADMIN_PASSWORD",)),
    ("/etc/sota-export-web/proxy.env", ("SOTA_PROXY_TOKEN",)),
):
    values = dict(
        line.split("=", 1)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    secrets.extend(values[key] for key in keys)
secrets.append(Path("/var/lib/sota-export-web/device_id").read_text(encoding="ascii").strip())
if any(value and value in output for value in secrets):
    raise SystemExit("Installer stdout contains a persistent secret")
print("Install/rerun security, persistence, empty-state, and stdout checks passed")
PY
printf 'Clean Ubuntu 24.04 official/helper/admin install and persistent rerun smoke passed without Sota exports or VPN traffic.\n'
