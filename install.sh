#!/usr/bin/env bash
set -Eeuo pipefail
IFS=$'\n\t'
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
umask 077

XUI_VERSION="3.11.0"
XUI_ARCHIVE_SHA256="0ddfa4702f595442e2962acd81addc768fdacaa4ff2672c971a0463dae744916"
PACKAGE_TAG="v1.0.3"
PACKAGE_REPOSITORY="mchemyakin/3xui"
ADMIN_PORT="${XUI_ADMIN_PORT:-18443}"
SUBSCRIPTION_PORT="${XUI_SUBSCRIPTION_PORT:-18444}"
AUTO_PORT="${XUI_AUTO_PORT:-38443}"
RESET_ADMIN=0

log() { printf '\n==> %s\n' "$1"; }
die() { printf 'ERROR: %s\n' "$1" >&2; exit 1; }
usage() {
    cat <<'USAGE'
Usage: bash install_3xui.sh [--reset-admin]

Environment overrides:
  XUI_ADMIN_PORT          Admin HTTPS port (default: 18443)
  XUI_SUBSCRIPTION_PORT   Subscription HTTPS port (default: 18444)
  XUI_AUTO_PORT           Reserved future AUTO port (default: 38443)
  XUI_SERVER_IP           Public IPv4 for URLs and the certificate IP SAN

--reset-admin explicitly resets only the admin username/password on an existing
installation. It does not reset users, subscriptions, HWID, or inbounds.
USAGE
}

while (($#)); do
    case "$1" in
        --reset-admin) RESET_ADMIN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
    shift
done

[[ ${EUID:-$(id -u)} -eq 0 ]] || die "Run as root on Ubuntu 24.04"
[[ -r /etc/os-release ]] || die "Cannot determine the operating system"
. /etc/os-release
[[ ${ID:-} == ubuntu && ${VERSION_ID:-} == 24.04 ]] || die "Only Ubuntu 24.04 is supported"
[[ $(uname -m) == x86_64 ]] || die "The pinned release currently supports only x86_64/amd64"
if ! command -v wget >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q ca-certificates wget >/dev/null
fi
for command_name in wget sha256sum tar awk grep; do
    command -v "$command_name" >/dev/null 2>&1 || die "Missing required command: $command_name"
done

valid_port() {
    [[ $1 =~ ^[0-9]+$ ]] || return 1
    ((10#$1 >= 1 && 10#$1 <= 65535))
}
for port_value in "$ADMIN_PORT" "$SUBSCRIPTION_PORT" "$AUTO_PORT"; do
    valid_port "$port_value" || die "Invalid port: $port_value"
done
[[ $ADMIN_PORT != "$SUBSCRIPTION_PORT" && $ADMIN_PORT != "$AUTO_PORT" && $SUBSCRIPTION_PORT != "$AUTO_PORT" ]] || die "Admin, subscription, and AUTO ports must differ"

EXISTING=0
if [[ -e /usr/local/x-ui || -e /etc/x-ui/x-ui.db ]]; then
    if [[ -x /usr/local/x-ui/x-ui && -s /etc/x-ui/x-ui.db && -f /etc/systemd/system/x-ui.service ]]; then
        EXISTING=1
    else
        die "A partial or unrelated x-ui installation exists; refusing to overwrite it"
    fi
fi

WORK=$(mktemp -d /tmp/install-3xui.XXXXXX)
chmod 700 "$WORK"
trap 'rm -rf -- "$WORK"' EXIT

package_number=${PACKAGE_TAG#v}
SOURCE_PREFIX="3xui-${package_number}"
SOURCE_NAME="${SOURCE_PREFIX}-source.tar.gz"
log "Downloading and verifying the ${PACKAGE_TAG} source archive"
if [[ -n ${XUI_SOURCE_ARCHIVE:-} ]]; then
    [[ -f $XUI_SOURCE_ARCHIVE ]] || die "Local source archive does not exist"
    [[ ${XUI_SOURCE_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || die "XUI_SOURCE_SHA256 is required with XUI_SOURCE_ARCHIVE"
    SOURCE_FILE=$XUI_SOURCE_ARCHIVE
    printf '%s  %s\n' "$XUI_SOURCE_SHA256" "$SOURCE_FILE" | sha256sum -c - >/dev/null
else
    SOURCE_FILE="$WORK/$SOURCE_NAME"
    release_url="https://github.com/${PACKAGE_REPOSITORY}/releases/download/${PACKAGE_TAG}"
    wget -q --https-only -O "$SOURCE_FILE" "$release_url/$SOURCE_NAME"
    wget -q --https-only -O "$SOURCE_FILE.sha256" "$release_url/$SOURCE_NAME.sha256"
    (cd "$WORK" && sha256sum -c "$SOURCE_NAME.sha256" >/dev/null)
fi

tar -tzf "$SOURCE_FILE" > "$WORK/source-files"
awk -v prefix="$SOURCE_PREFIX" '
    $0 == prefix "/" { next }
    index($0, prefix "/") != 1 { exit 1 }
    /^\// || /(^|\/)\.\.($|\/)/ { exit 1 }
' "$WORK/source-files" || die "Source archive has unsafe or unexpected paths"
for required in install.sh pyproject.toml sota_3xui_gateway/cli.py sota_3xui_gateway/gateway.py sota_3xui_gateway/xray.py; do
    grep -Fxq "$SOURCE_PREFIX/$required" "$WORK/source-files" || die "Source archive is missing $required"
done
mkdir -p "$WORK/source"
tar -xzf "$SOURCE_FILE" -C "$WORK/source" --no-same-owner --no-same-permissions
SOURCE_DIR="$WORK/source/$SOURCE_PREFIX"

log "Installing Ubuntu dependencies"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q ca-certificates wget openssl python3 python3-venv python3-setuptools python3-wheel tar iproute2 >/dev/null

if [[ -z ${XUI_SERVER_IP:-} ]]; then
    XUI_SERVER_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i=="src") {print $(i+1); exit}}')
fi
[[ -n ${XUI_SERVER_IP:-} ]] || die "Cannot determine the server IPv4; set XUI_SERVER_IP"
python3 - "$XUI_SERVER_IP" <<'PY'
import ipaddress
import os
import sys
address = ipaddress.ip_address(sys.argv[1])
if address.version != 4:
    raise SystemExit("XUI_SERVER_IP must be IPv4")
if not address.is_global and os.environ.get("XUI_ALLOW_NON_PUBLIC_IP") != "1":
    raise SystemExit("XUI_SERVER_IP is not public; set XUI_ALLOW_NON_PUBLIC_IP=1 only for an isolated smoke test")
PY

log "Installing the independent converter into /opt/sota-3xui-gateway"
CONVERTER=/opt/sota-3xui-gateway
if [[ -x $CONVERTER/.venv/bin/sota-3xui-convert ]]; then
    log "Existing converter installation preserved"
else
    [[ ! -e $CONVERTER ]] || die "$CONVERTER exists but is incomplete; refusing to overwrite it"
    install -d -m 755 "$CONVERTER"
    cp -a "$SOURCE_DIR/pyproject.toml" "$SOURCE_DIR/README.md" "$SOURCE_DIR/sota_3xui_gateway" "$CONVERTER/"
    python3 -m venv --system-site-packages "$CONVERTER/.venv"
    "$CONVERTER/.venv/bin/python" -m pip install --no-deps --no-build-isolation "$CONVERTER" >/dev/null
fi
if [[ ! -e /usr/local/bin/sota-3xui-convert ]] || { [[ -L /usr/local/bin/sota-3xui-convert ]] && [[ $(readlink /usr/local/bin/sota-3xui-convert) == "$CONVERTER/.venv/bin/sota-3xui-convert" ]]; }; then
    ln -sfn "$CONVERTER/.venv/bin/sota-3xui-convert" /usr/local/bin/sota-3xui-convert
else
    die "/usr/local/bin/sota-3xui-convert already exists and belongs to another application"
fi
"$CONVERTER/.venv/bin/sota-3xui-convert" --help >/dev/null

read_settings() {
    /usr/local/x-ui/x-ui setting -show true > "$WORK/current-settings.txt"
    BASE_PATH=$(awk -F': ' '/^webBasePath:/ {print $2; exit}' "$WORK/current-settings.txt")
    ADMIN_PORT=$(awk -F': ' '/^port:/ {print $2; exit}' "$WORK/current-settings.txt")
    BASE_PATH="/${BASE_PATH#/}"
    BASE_PATH="${BASE_PATH%/}/"
    [[ -n $BASE_PATH && $ADMIN_PORT =~ ^[0-9]+$ ]] || die "Cannot read existing panel settings"
}

if ((EXISTING && !RESET_ADMIN)); then
    log "Existing 3x-ui installation preserved; no credentials, users, HWID, or inbounds changed"
    read_settings
    systemctl is-active --quiet x-ui || die "Existing x-ui.service is not active; no changes were made"
    python3 - "$ADMIN_PORT" "$BASE_PATH" <<'PY'
import ssl
import sys
import urllib.request
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
url = f"https://127.0.0.1:{sys.argv[1]}/{sys.argv[2].strip('/')}/"
with opener.open(url, timeout=15) as response:
    if response.status != 200:
        raise SystemExit("Existing admin HTTPS health check failed")
PY
    printf 'Admin URL: https://%s:%s%s\n' "$XUI_SERVER_IP" "$ADMIN_PORT" "$BASE_PATH"
    printf 'Existing credentials were not reset. See root-only /etc/x-ui/install-result.env when available.\n'
    printf 'Converter: /usr/local/bin/sota-3xui-convert\n'
    printf 'No AUTO inbound, upstream, or user route was created or changed.\n'
    exit 0
fi

if ((!EXISTING)); then
    log "Downloading pinned official 3x-ui v${XUI_VERSION}"
    XUI_FILE="$WORK/x-ui-linux-amd64.tar.gz"
    wget -q --https-only -O "$XUI_FILE" "https://github.com/MHSanaei/3x-ui/releases/download/v${XUI_VERSION}/x-ui-linux-amd64.tar.gz"
    printf '%s  %s\n' "$XUI_ARCHIVE_SHA256" "$XUI_FILE" | sha256sum -c - >/dev/null
    tar -tzf "$XUI_FILE" > "$WORK/xui-files"
    awk '
        $0 == "x-ui/" { next }
        index($0, "x-ui/") != 1 { exit 1 }
        /^\// || /(^|\/)\.\.($|\/)/ { exit 1 }
    ' "$WORK/xui-files" || die "3x-ui archive has unsafe paths"
    for required in x-ui/x-ui x-ui/x-ui.sh x-ui/x-ui.service.debian x-ui/bin/xray-linux-amd64; do
        grep -Fxq "$required" "$WORK/xui-files" || die "3x-ui archive is missing $required"
    done
    mkdir -p "$WORK/xui-release"
    tar -xzf "$XUI_FILE" -C "$WORK/xui-release" --no-same-owner --no-same-permissions

    log "Checking requested listeners before installation"
    for port_value in "$ADMIN_PORT" "$SUBSCRIPTION_PORT" "$AUTO_PORT"; do
        if ss -H -lntup "sport = :$port_value" | grep -q .; then
            die "Requested port $port_value is already in use"
        fi
    done

    install -d -m 755 /usr/local/x-ui
    cp -a "$WORK/xui-release/x-ui/." /usr/local/x-ui/
    chmod 755 /usr/local/x-ui/x-ui /usr/local/x-ui/x-ui.sh /usr/local/x-ui/bin/xray-linux-amd64
    install -m 755 /usr/local/x-ui/x-ui.sh /usr/bin/x-ui
    install -m 644 /usr/local/x-ui/x-ui.service.debian /etc/systemd/system/x-ui.service
    install -d -m 700 /etc/x-ui /etc/x-ui/tls
    install -d -m 700 /var/log/x-ui
    cat > /etc/default/x-ui <<'ENV'
XUI_ENABLE_FAIL2BAN=false
XUI_DB_FOLDER=/etc/x-ui
XUI_BIN_FOLDER=/usr/local/x-ui/bin
XUI_LOG_FOLDER=/var/log/x-ui
ENV
    chmod 600 /etc/default/x-ui

    log "Generating random credentials and an IP-SAN HTTPS certificate"
    ADMIN_USERNAME="xui_$(openssl rand -hex 12)"
    ADMIN_PASSWORD=$(openssl rand -hex 36)
    BASE_PATH="$(openssl rand -hex 18)"
    RAW_PATH="r$(openssl rand -hex 16)"
    JSON_PATH="j$(openssl rand -hex 16)"
    openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes \
        -subj "/CN=$XUI_SERVER_IP" \
        -addext "subjectAltName=IP:$XUI_SERVER_IP" \
        -addext "basicConstraints=critical,CA:FALSE" \
        -addext "keyUsage=critical,digitalSignature,keyEncipherment" \
        -addext "extendedKeyUsage=serverAuth" \
        -keyout /etc/x-ui/tls/panel.key -out /etc/x-ui/tls/panel.crt >/dev/null 2>&1
    chmod 600 /etc/x-ui/tls/panel.key
    chmod 644 /etc/x-ui/tls/panel.crt
    openssl x509 -in /etc/x-ui/tls/panel.crt -noout -checkip "$XUI_SERVER_IP" >/dev/null

    /usr/local/x-ui/x-ui setting \
        -username "$ADMIN_USERNAME" -password "$ADMIN_PASSWORD" \
        -port "$ADMIN_PORT" -webBasePath "$BASE_PATH" -listenIP "" \
        -webCert /etc/x-ui/tls/panel.crt -webCertKey /etc/x-ui/tls/panel.key \
        > "$WORK/panel-settings.log" 2>&1
    grep -Fxq "Port set successfully: $ADMIN_PORT" "$WORK/panel-settings.log" || die "Official CLI did not confirm the admin port"
    grep -Fxq "Username and password updated successfully" "$WORK/panel-settings.log" || die "Official CLI did not confirm admin credentials"
    grep -Fxq "Base URI path set successfully" "$WORK/panel-settings.log" || die "Official CLI did not confirm the random base path"
    /usr/local/x-ui/x-ui migrate >> "$WORK/panel-settings.log" 2>&1

    python3 - "$SUBSCRIPTION_PORT" "$RAW_PATH" "$JSON_PATH" <<'PY'
import os
import sqlite3
import sys
port, raw_path, json_path = sys.argv[1:]
values = {
    "subEnable": "true",
    "subPort": port,
    "subListen": "",
    "subPath": f"/{raw_path}/",
    "subJsonPath": f"/{json_path}/",
    "subJsonEnable": "true",
    "subClashEnable": "false",
    "subEncrypt": "true",
    "subDomain": "",
    "subProfileMode": "none",
    "subUpdates": "12",
    "subCertFile": "/etc/x-ui/tls/panel.crt",
    "subKeyFile": "/etc/x-ui/tls/panel.key",
}
connection = sqlite3.connect("/etc/x-ui/x-ui.db")
with connection:
    for key, value in values.items():
        cursor = connection.execute("update settings set value=? where key=?", (value, key))
        if cursor.rowcount == 0:
            connection.execute("insert into settings(key,value) values(?,?)", (key, value))
connection.close()
os.chmod("/etc/x-ui/x-ui.db", 0o600)
PY
else
    log "Explicitly resetting only the admin credentials"
    read_settings
    ADMIN_USERNAME="xui_$(openssl rand -hex 12)"
    ADMIN_PASSWORD=$(openssl rand -hex 36)
    /usr/local/x-ui/x-ui setting -username "$ADMIN_USERNAME" -password "$ADMIN_PASSWORD" > "$WORK/admin-reset.log" 2>&1
    grep -Fq "Username and password updated successfully" "$WORK/admin-reset.log" || die "The official CLI did not confirm the admin reset"
fi

CERT_FILE=/etc/x-ui/tls/panel.crt
if [[ -f $CERT_FILE ]]; then
    CERT_FINGERPRINT=$(openssl x509 -in "$CERT_FILE" -noout -fingerprint -sha256 | cut -d= -f2)
else
    CERT_FINGERPRINT="existing custom certificate; see panel settings"
fi

log "Starting and health-checking only x-ui.service"
systemctl daemon-reload
systemctl enable x-ui
systemctl is-active --quiet x-ui || systemctl start x-ui
for _ in $(seq 1 45); do
    systemctl is-active --quiet x-ui && break
    sleep 1
done
systemctl is-active --quiet x-ui || die "x-ui.service did not become active"
if [[ -f /usr/local/x-ui/bin/config.json ]]; then
    if ! /usr/local/x-ui/bin/xray-linux-amd64 run -test -c /usr/local/x-ui/bin/config.json > "$WORK/xray-config-test.log" 2>&1; then
        if [[ ${XUI_DEBUG_INSTALL:-0} == 1 ]]; then
            tail -n 50 "$WORK/xray-config-test.log" >&2
        fi
        die "Generated Xray configuration failed validation"
    fi
else
    log "No inbound exists yet; Xray validation is deferred until the first inbound is created"
fi

export PANEL_USERNAME="$ADMIN_USERNAME"
export PANEL_PASSWORD="$ADMIN_PASSWORD"
python3 - "$XUI_SERVER_IP" "$ADMIN_PORT" "$BASE_PATH" "$SUBSCRIPTION_PORT" "$AUTO_PORT" "$CERT_FINGERPRINT" "$EXISTING" <<'PY'
import http.cookiejar
import json
import os
import shlex
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

server_ip, admin_port, base_path, sub_port, auto_port, fingerprint, existing = sys.argv[1:]
username = os.environ["PANEL_USERNAME"]
password = os.environ["PANEL_PASSWORD"]
base_path = "/" + base_path.strip("/") + "/"
panel = f"https://127.0.0.1:{admin_port}{base_path}"
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ctx),
    urllib.request.HTTPCookieProcessor(jar),
)

def request(path, method="GET", payload=None, csrf=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    if csrf:
        headers["X-CSRF-Token"] = csrf
    with opener.open(urllib.request.Request(panel + path, data=data, headers=headers, method=method), timeout=20) as response:
        return response.status, response.read()

for _ in range(45):
    try:
        status, body = request("csrf-token")
        token = json.loads(body)["obj"]
        break
    except Exception:
        import time
        time.sleep(1)
else:
    raise SystemExit("Admin HTTPS did not become ready")
status, body = request("login", "POST", {"username": username, "password": password}, token)
if status != 200 or json.loads(body).get("success") is not True:
    raise SystemExit("New admin credentials failed the official login check")
status, body = request("csrf-token")
token = json.loads(body)["obj"]
status, body = request("panel/api/inbounds/list")
inbounds = json.loads(body)
if not inbounds.get("success"):
    raise SystemExit("Authenticated panel API health check failed")
if existing == "0" and inbounds.get("obj") not in ([], None):
    raise SystemExit("Fresh install unexpectedly contains an inbound")
status, body = request("panel/api/setting/all", "POST", {}, token)
settings = json.loads(body).get("obj")
if isinstance(settings, str):
    settings = json.loads(settings)
raw_path = "/" + settings["subPath"].strip("/") + "/"
json_path = "/" + settings["subJsonPath"].strip("/") + "/"
actual_sub_port = int(settings["subPort"])
if existing == "0" and (actual_sub_port != int(sub_port) or settings.get("subJsonEnable") not in (True, "true")):
    raise SystemExit("Subscription settings do not match the requested secure configuration")
status, _ = request("logout", "POST", {}, token)
if status != 200:
    raise SystemExit("Admin session cleanup failed")

anonymous = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
try:
    anonymous.open(urllib.request.Request(panel + "panel/api/inbounds/list", headers={"Authorization": "Bearer invalid", "X-Requested-With": "XMLHttpRequest"}), timeout=15)
    raise SystemExit("Invalid admin bearer unexpectedly succeeded")
except urllib.error.HTTPError as error:
    if error.code != 401:
        raise
for path in (raw_path, json_path):
    url = f"https://127.0.0.1:{actual_sub_port}{path}00000000000000000000000000000000"
    try:
        anonymous.open(urllib.request.Request(url, method="HEAD"), timeout=15)
        raise SystemExit("Invalid subscription ID unexpectedly succeeded")
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise

admin_url = f"https://{server_ip}:{admin_port}{base_path}"
values = {
    "XUI_VERSION": "3.11.0",
    "XUI_USERNAME": username,
    "XUI_PASSWORD": password,
    "XUI_PANEL_PORT": admin_port,
    "XUI_WEB_BASE_PATH": base_path,
    "XUI_ACCESS_URL": admin_url,
    "XUI_SERVER_IP": server_ip,
    "XUI_SUBSCRIPTION_PORT": str(actual_sub_port),
    "XUI_RAW_SUBSCRIPTION_PATH": raw_path,
    "XUI_JSON_SUBSCRIPTION_PATH": json_path,
    "XUI_RAW_SUBSCRIPTION_URL_PREFIX": f"https://{server_ip}:{actual_sub_port}{raw_path}",
    "XUI_JSON_SUBSCRIPTION_URL_PREFIX": f"https://{server_ip}:{actual_sub_port}{json_path}",
    "XUI_AUTO_PORT": auto_port,
    "XUI_AUTO_STATUS": "reserved; no inbound or upstream route configured" if existing == "0" else "existing AUTO state preserved",
    "XUI_CERT_SHA256": fingerprint,
}
result = "/etc/x-ui/install-result.env"
with open(result, "w") as handle:
    for key, value in values.items():
        handle.write(f"{key}={shlex.quote(str(value))}\n")
os.chmod(result, 0o600)
print("Health checks passed: admin login, authenticated API, invalid admin bearer rejection, and subscription token rejection.")
print(f"Admin URL: {admin_url}")
print(f"Username: {username}")
print(f"Password: {password}")
print(f"Certificate SHA-256: {fingerprint}")
print(f"Raw subscription prefix: https://{server_ip}:{actual_sub_port}{raw_path}<subscription-id>")
print(f"JSON subscription prefix: https://{server_ip}:{actual_sub_port}{json_path}<subscription-id>")
if existing == "0":
    print(f"AUTO port {auto_port} is reserved only; no AUTO inbound, upstream, or direct user route was created.")
else:
    print("Existing inbounds and AUTO routing were preserved; no new upstream was configured.")
print("Credentials saved root-only at /etc/x-ui/install-result.env (mode 600).")
print("The self-signed certificate must be explicitly trusted by the browser/client.")
PY
unset PANEL_USERNAME PANEL_PASSWORD
printf 'Converter CLI: sota-3xui-convert <existing-export.zip> --output-dir <directory>\n'
