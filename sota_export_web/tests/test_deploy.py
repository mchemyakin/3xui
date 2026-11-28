from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_public_installer_configures_tls_password_and_reload():
    script = (ROOT / "deploy" / "install_public.sh").read_text(encoding="utf-8")
    assert "auto_https off" in script
    assert "tls /certs/sota-export.crt /certs/sota-export.key" in script
    assert "openssl rand -hex 18" in script
    assert "caddy hash-password --algorithm bcrypt --bcrypt-cost 14" in script
    assert "basic_auth" in script
    assert "PROXY_ENV=$CONFIG_DIR/proxy.env" in script
    assert "openssl rand -hex 32" in script
    assert "printf 'SOTA_PROXY_TOKEN=%s\\n'" in script
    assert '> "$PROXY_ENV"' in script
    assert 'header_up X-Sota-Proxy-Token "$proxy_token"' in script
    assert 'chmod 600 "$PROXY_ENV"' in script
    assert "printf 'Password:" not in script
    assert "no password is printed" in script
    assert "up -d --force-recreate caddy" in script
    assert "systemctl start containerd.service docker.service" in script
    assert "docker info >/dev/null" in script
    assert 'https://$PUBLIC_HOST:$HTTPS_PORT/api/session' in script
    assert "http://127.0.0.1:8000/api/session" in script
    assert '[[ $backend_direct_status != 403 ]]' in script
    assert '[[ $proxy_status != 401 ]]' in script
    assert '[[ $auth_status != 200 ]]' in script
    assert 'chmod 600 "$RESULT_FILE"' in script
    assert 'admin_password=$(sed -n' in script
    assert 'install -d -o sotaexport -g sotaexport -m 700 "$DATA_DIR"' in script
    assert "umask 022" in script


def test_backend_stays_loopback_only():
    unit = (ROOT / "deploy" / "sota-export-web.service").read_text(encoding="utf-8")
    assert "--host 127.0.0.1" in unit
    assert "--proxy-headers --forwarded-allow-ips 127.0.0.1" in unit
    assert "User=sotaexport" in unit
    assert "SupplementaryGroups=control" in unit
    assert "EnvironmentFile=/etc/sota-export-web/proxy.env" in unit
    assert "ProtectSystem=strict" in unit
    assert "CapabilityBoundingSet=\n" in unit


def test_sing_box_sidecar_service_is_loopback_compatible_and_hardened():
    unit = (ROOT / "deploy" / "sota-sing-box.service").read_text(encoding="utf-8")
    assert "User=sotagateway" in unit
    assert "/opt/sota-sing-box/sing-box run" in unit
    assert "ProtectSystem=strict" in unit
    assert "CapabilityBoundingSet=\n" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "ReadWritePaths=/var/lib/sota-sing-box" in unit
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK" in unit


def test_one_command_release_installer():
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "mchemyakin/sota-export-web-installer" in script
    assert "SOTA_RELEASE_VERSION:-v1.0.0" in script
    assert "sha256sum -c" in script
    assert "releases/download" in script
    assert "SOTA_SOURCE_DIR" in script


def test_uninstall_preserves_state_by_default():
    script = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
    assert "disable --now sota-export-web.service" in script
    assert "compose.yaml down" in script
    assert '--purge' in script
    assert "Persistent HWID" in script
