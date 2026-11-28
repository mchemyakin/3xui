#!/bin/bash
set -euo pipefail
umask 077

if [[ $EUID -ne 0 ]]; then
    echo "Run as root." >&2
    exit 1
fi

APP_DIR=/opt/sota-export-web
CONFIG_DIR=/etc/sota-export-web
TLS_DIR=$CONFIG_DIR/tls
HASH_FILE=$CONFIG_DIR/admin-password.bcrypt
COMPOSE_FILE=$CONFIG_DIR/compose.yaml
RESULT_FILE=$CONFIG_DIR/install-result.env
PROXY_ENV=$CONFIG_DIR/proxy.env
DATA_DIR=/var/lib/sota-export-web
BACKEND_PORT=8000
PUBLIC_HOST=${SOTA_PUBLIC_HOST:-$(hostname -I | awk '{print $1}')}
HTTPS_PORT=${SOTA_HTTPS_PORT:-8444}

if [[ ! -f $APP_DIR/pyproject.toml ]]; then
    echo "Deploy the source tree to $APP_DIR first." >&2
    exit 1
fi
python3 - "$PUBLIC_HOST" <<'PY'
import ipaddress
import sys
ipaddress.ip_address(sys.argv[1])
PY
if [[ ! $HTTPS_PORT =~ ^[0-9]+$ ]] || (( HTTPS_PORT < 1024 || HTTPS_PORT > 65535 )); then
    echo "SOTA_HTTPS_PORT must be between 1024 and 65535." >&2
    exit 1
fi
if ss -ltn "sport = :$HTTPS_PORT" | tail -n +2 | grep -q .; then
    if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx sota-export-caddy; then
        echo "TCP port $HTTPS_PORT is already used by another service." >&2
        exit 1
    fi
fi
if ss -ltn "sport = :$BACKEND_PORT" | tail -n +2 | grep -q .; then
    if ! systemctl is-active --quiet sota-export-web.service; then
        echo "TCP port $BACKEND_PORT is already used by another service." >&2
        exit 1
    fi
fi
[[ ${SOTA_RESET_PASSWORD:-0} == 0 || ${SOTA_RESET_PASSWORD:-0} == 1 ]] || {
    echo "SOTA_RESET_PASSWORD must be 0 or 1." >&2
    exit 1
}
install -d -o root -g root -m 700 "$CONFIG_DIR" "$TLS_DIR"

export DEBIAN_FRONTEND=noninteractive
printf '\n[Sota Export] Checking dependencies and system configuration...\n'
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq docker.io docker-compose-v2
fi
if ! command -v openssl >/dev/null || ! command -v curl >/dev/null; then
    apt-get update -qq
    apt-get install -y -qq openssl curl ca-certificates
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import ensurepip' >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq python3 python3-venv
fi
if ! docker info >/dev/null 2>&1; then
    systemctl start containerd.service docker.service
fi
for attempt in {1..30}; do
    if docker info >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
docker info >/dev/null
getent group sotaexport >/dev/null || groupadd --system sotaexport
if ! id sotaexport >/dev/null 2>&1; then
    useradd --system --gid sotaexport --no-create-home --shell /usr/sbin/nologin sotaexport
fi
getent group control >/dev/null || groupadd --system control
usermod -a -G control sotaexport
install -d -o sotaexport -g sotaexport -m 700 "$DATA_DIR"
(
    umask 022
    if [[ ! -x $APP_DIR/.venv/bin/python ]]; then
        python3 -m venv "$APP_DIR/.venv"
    fi
    "$APP_DIR/.venv/bin/pip" install -q --disable-pip-version-check --no-cache-dir "$APP_DIR"
)

if [[ ! -s $PROXY_ENV ]]; then
    proxy_token=$(openssl rand -hex 32)
    printf 'SOTA_PROXY_TOKEN=%s\n' "$proxy_token" > "$PROXY_ENV"
else
    proxy_token=$(sed -n 's/^SOTA_PROXY_TOKEN=//p' "$PROXY_ENV")
fi
if [[ ! $proxy_token =~ ^[0-9a-f]{64}$ ]]; then
    echo "Invalid proxy token state in $PROXY_ENV." >&2
    exit 1
fi
chmod 600 "$PROXY_ENV"

install -o root -g root -m 0644 "$APP_DIR/deploy/sota-export-web.service" /etc/systemd/system/sota-export-web.service
systemd-analyze verify /etc/systemd/system/sota-export-web.service
systemctl daemon-reload
systemctl enable sota-export-web.service
systemctl restart sota-export-web.service

printf '[Sota Export] Configuring HTTPS and administrator access...\n'
chmod 700 "$CONFIG_DIR" "$TLS_DIR"
generated_password=0
admin_password=""
if [[ ${SOTA_RESET_PASSWORD:-0} == 1 || ! -s $HASH_FILE ]]; then
    admin_password=$(openssl rand -hex 18)
    password_hash=$(printf '%s\n' "$admin_password" | docker run --rm -i caddy:2-alpine caddy hash-password --algorithm bcrypt --bcrypt-cost 14 | tr -d '\r\n')
    if [[ -z $password_hash ]]; then
        echo "Failed to hash the generated password." >&2
        exit 1
    fi
    printf '%s\n' "$password_hash" > "$HASH_FILE"
    chmod 600 "$HASH_FILE"
    generated_password=1
else
    password_hash=$(<"$HASH_FILE")
fi
if [[ $generated_password == 0 && -s $RESULT_FILE ]]; then
    admin_password=$(sed -n 's/^ADMIN_PASSWORD=//p' "$RESULT_FILE")
fi
if [[ ! $admin_password =~ ^[0-9a-f]{36}$ ]]; then
    echo "Persistent administrator credentials cannot be verified; set SOTA_RESET_PASSWORD=1 explicitly." >&2
    exit 1
fi
if [[ $generated_password == 1 ]]; then
    cat > "$RESULT_FILE" <<EOF
ADMIN_URL=https://$PUBLIC_HOST:$HTTPS_PORT
ADMIN_USER=admin
ADMIN_PASSWORD=$admin_password
EOF
    chown root:root "$RESULT_FILE"
    chmod 600 "$RESULT_FILE"
fi

if [[ ! -s $TLS_DIR/sota-export.crt || ! -s $TLS_DIR/sota-export.key ]]; then
    openssl req -x509 -newkey rsa:4096 -sha256 -days 3650 -nodes \
        -keyout "$TLS_DIR/sota-export.key" \
        -out "$TLS_DIR/sota-export.crt" \
        -subj "/CN=$PUBLIC_HOST" \
        -addext "subjectAltName=IP:$PUBLIC_HOST" >/dev/null 2>&1
fi
chmod 600 "$TLS_DIR/sota-export.key"
chmod 644 "$TLS_DIR/sota-export.crt"

cat > "$CONFIG_DIR/Caddyfile" <<EOF
{
    auto_https off
}

https://$PUBLIC_HOST:$HTTPS_PORT {
    tls /certs/sota-export.crt /certs/sota-export.key
    header {
        X-Robots-Tag "noindex, nofollow, noarchive"
        Strict-Transport-Security "max-age=31536000"
        -Server
    }
    request_body {
        max_size 32KB
    }
    handle /api/broker/exports/* {
        reverse_proxy 127.0.0.1:8000
    }
    handle {
        basic_auth {
            admin $password_hash
        }
        reverse_proxy 127.0.0.1:8000 {
            header_up X-Sota-Proxy-Token "$proxy_token"
        }
    }
}
EOF
chmod 600 "$CONFIG_DIR/Caddyfile"

cat > "$COMPOSE_FILE" <<'EOF'
services:
  caddy:
    image: caddy:2-alpine
    container_name: sota-export-caddy
    restart: unless-stopped
    network_mode: host
    read_only: true
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    tmpfs:
      - /tmp
      - /data
      - /config
    volumes:
      - /etc/sota-export-web/Caddyfile:/etc/caddy/Caddyfile:ro
      - /etc/sota-export-web/tls:/certs:ro
    logging:
      driver: json-file
      options:
        max-size: 5m
        max-file: "2"
EOF

docker compose -f "$COMPOSE_FILE" up -d --force-recreate caddy
for attempt in {1..30}; do
    if curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
curl -fsS --noproxy '*' --max-time 10 http://127.0.0.1:8000/api/health >/dev/null
backend_direct_status=$(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 10 http://127.0.0.1:8000/api/session)
if [[ $backend_direct_status != 403 ]]; then
    echo "Backend proxy-token proof failed: $backend_direct_status" >&2
    exit 1
fi
proxy_status=""
for attempt in {1..30}; do
    proxy_status=$(curl -k -sS --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 5 "https://$PUBLIC_HOST:$HTTPS_PORT/api/session" || true)
    if [[ $proxy_status == 401 ]]; then
        break
    fi
    sleep 1
done
if [[ $proxy_status != 401 ]]; then
    echo "Unexpected unauthenticated proxy response: $proxy_status" >&2
    exit 1
fi
auth_status=""
for attempt in {1..30}; do
    auth_status=$(curl -k -sS --noproxy '*' -u "admin:$admin_password" -o /dev/null -w '%{http_code}' --max-time 15 "https://$PUBLIC_HOST:$HTTPS_PORT/api/session" || true)
    if [[ $auth_status == 200 ]]; then
        break
    fi
    sleep 1
done
if [[ $auth_status != 200 ]]; then
    echo "Authenticated Basic-auth/proxy-token proof failed: $auth_status" >&2
    exit 1
fi

certificate_fingerprint=$(openssl x509 -in "$TLS_DIR/sota-export.crt" -noout -fingerprint -sha256 | cut -d= -f2)
cat > "$RESULT_FILE" <<EOF
ADMIN_URL=https://$PUBLIC_HOST:$HTTPS_PORT
ADMIN_USER=admin
ADMIN_PASSWORD=$admin_password
CERT_SHA256=$certificate_fingerprint
EOF
chown root:root "$RESULT_FILE"
chmod 600 "$RESULT_FILE"
printf '\n[Sota Export] Installation and HTTPS Basic-auth/proxy-token checks completed.\n'
printf 'URL: https://%s:%s\n' "$PUBLIC_HOST" "$HTTPS_PORT"
printf 'Credentials and certificate fingerprint saved to %s (mode 600); no password is printed.\n' "$RESULT_FILE"
unset admin_password password_hash proxy_token
