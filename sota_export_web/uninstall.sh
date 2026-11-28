#!/bin/bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run as root." >&2
    exit 1
fi

printf '[Sota Export] Stopping the web application and HTTPS proxy...\n'
systemctl disable --now sota-export-web.service 2>/dev/null || true
docker compose -f /etc/sota-export-web/compose.yaml down 2>/dev/null || true
rm -f /etc/systemd/system/sota-export-web.service
systemctl daemon-reload

printf '[Sota Export] Removing application code and proxy configuration...\n'
rm -rf /opt/sota-export-web
rm -f /etc/sota-export-web/compose.yaml /etc/sota-export-web/Caddyfile
rm -rf /etc/sota-export-web/tls

if [[ ${1:-} == --purge ]]; then
    printf '[Sota Export] Purging persistent state, password and device ID...\n'
    rm -rf /var/lib/sota-export-web /etc/sota-export-web
else
    printf '[Sota Export] Persistent HWID and administrator credentials are preserved.\n'
fi

printf '[Sota Export] Uninstall complete. The sotaexport system user is retained.\n'
