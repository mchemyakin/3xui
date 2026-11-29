import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = (ROOT / "install.sh").read_text(encoding="utf-8")
ADMIN_INSTALLER = (ROOT / "sota_export_web/deploy/install_public.sh").read_text(encoding="utf-8")


def test_installer_pins_and_verifies_official_release():
    assert 'XUI_VERSION="3.11.0"' in INSTALLER
    assert 'XUI_ARCHIVE_SHA256="0ddfa4702f595442e2962acd81addc768fdacaa4ff2672c971a0463dae744916"' in INSTALLER
    assert "https://github.com/MHSanaei/3x-ui/releases/download/v${XUI_VERSION}/x-ui-linux-amd64.tar.gz" in INSTALLER
    assert "sha256sum -c" in INSTALLER
    assert 'wget -q --https-only -O "$SOURCE_FILE.sha256" "$release_url/$SOURCE_NAME.sha256"' in INSTALLER
    assert "curl |" not in INSTALLER
    assert "wget -qO-" not in INSTALLER


def test_installer_has_secure_fresh_state_and_no_user_route():
    assert "openssl rand -hex 36" in INSTALLER
    assert "openssl rand -hex 18" in INSTALLER
    assert "subjectAltName=IP:$XUI_SERVER_IP" in INSTALLER
    assert '-webCert /etc/x-ui/tls/panel.crt' in INSTALLER
    assert '"subJsonEnable": "true"' in INSTALLER
    assert '"subClashEnable": "false"' in INSTALLER
    assert 'os.chmod(result, 0o600)' in INSTALLER
    assert "panel/api/inbounds/add" not in INSTALLER
    assert "panel/api/clients/add" not in INSTALLER
    assert "megabit-auto" not in INSTALLER
    assert "XUI_ENABLE_FAIL2BAN=false" in INSTALLER


def test_installer_preserves_existing_state_and_checks_conflicts():
    assert "Existing 3x-ui installation preserved" in INSTALLER
    assert "--reset-admin" in INSTALLER
    assert "Requested port $port_value is already in use" in INSTALLER
    assert "XUI_ADMIN_PORT:-18443" in INSTALLER
    assert "XUI_SUBSCRIPTION_PORT:-18444" in INSTALLER
    assert "XUI_AUTO_PORT:-38443" in INSTALLER
    assert "system xray" not in INSTALLER.lower()


def test_shell_syntax_and_line_endings():
    assert b"\r\n" not in (ROOT / "install.sh").read_bytes()
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run([bash, "-n", str(ROOT / "install.sh")], check=True)


def test_cli_entrypoint_and_workflows_are_present():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'sota-3xui-convert = "sota_3xui_gateway.cli:main"' in pyproject
    assert (ROOT / ".github/workflows/ci.yml").is_file()
    assert (ROOT / ".github/workflows/release.yml").is_file()
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "git archive" in release
    assert 'tar -tzf "$archive" "3xui-${version}/sota_export_web/deploy/install_public.sh" >/dev/null' in release
    assert 'sha256sum "$archive" > "$archive.sha256"' in release


def test_clean_install_order_is_official_then_helper_then_admin():
    official = INSTALLER.index('log "Starting and health-checking only x-ui.service"')
    helper = INSTALLER.index('log "Installing the independent converter into /opt/sota-3xui-gateway"')
    sing_box = INSTALLER.index('log "Installing pinned sing-box v${SING_BOX_VERSION}"')
    custom_xray = INSTALLER.index('log "Installing custom Xray without starting it"')
    admin = INSTALLER.index('log "Installing Sota Control from the checked source/install_public.sh"')
    assert official < helper < sing_box < custom_xray < admin
    existing_branch = INSTALLER[
        INSTALLER.index("if ((EXISTING && !RESET_ADMIN)); then"):INSTALLER.index("elif ((!EXISTING)); then")
    ]
    assert "exit 0" not in existing_branch
    assert INSTALLER.index("if ((!EXISTING || RESET_ADMIN)); then") < helper


def test_future_release_and_source_archive_contain_control_and_helper():
    assert 'PACKAGE_TAG="v1.0.14"' in INSTALLER
    for required in (
        "sota_export_web/deploy/install_public.sh",
        "sota_export_web/app/main.py",
        "sota_export_web/app/admin.py",
        "sota_export_web/app/static/index.html",
        "sota_3xui_gateway/helper_server.py",
        "sota_3xui_gateway/helper_vless_latency.py",
        "sota_3xui_gateway/broker.py",
        "sota_3xui_gateway/broker_render.py",
        "sota_3xui_gateway/helper_broker.py",
        "sota_3xui_gateway/helper_pool.py",
        "sota_3xui_gateway/helper_device_lifecycle.py",
        "sota_export_web/app/broker.py",
        "sota_export_web/app/devices.py",
        "deploy/sota-device-idle.service",
        "devices/device_action.sh",
        "devices/device-idle.sh",
        "deploy/sota-3xui-helper.service",
        "deploy/sota-sing-box.service",
        "deploy/sota-xray-custom.service",
        "deploy/sota-xray-latency.service",
    ):
        assert required in INSTALLER
    assert 'bash -n "$ADMIN_INSTALLER"' in INSTALLER
    assert "DEPLOYED_ADMIN_SUM" in INSTALLER
    assert "ADMIN_INSTALLER_SUM" in INSTALLER


def test_admin_opt_out_defaults_on_and_skips_only_control():
    assert 'SOTA_ADMIN_INSTALL="${SOTA_ADMIN_INSTALL:-1}"' in INSTALLER
    assert '[[ $SOTA_ADMIN_INSTALL == 0 || $SOTA_ADMIN_INSTALL == 1 ]]' in INSTALLER
    assert "if [[ $SOTA_ADMIN_INSTALL == 1 ]]; then" in INSTALLER
    assert "Sota Control installation skipped by SOTA_ADMIN_INSTALL=0" in INSTALLER
    admin_block = INSTALLER[INSTALLER.index("if [[ $SOTA_ADMIN_INSTALL == 1 ]]; then"):]
    assert "bash /opt/sota-export-web/deploy/install_public.sh" in admin_block
    assert "SOTA_PUBLIC_HOST" in admin_block
    assert "SOTA_HTTPS_PORT" in admin_block
    assert INSTALLER.index("/opt/sota-export-web") > INSTALLER.index("if [[ $SOTA_ADMIN_INSTALL == 1 ]]; then")


def test_helper_sidecars_and_state_are_installed_without_vpn_activation():
    assert 'SING_BOX_VERSION="1.12.12"' in INSTALLER
    assert 'SING_BOX_ARCHIVE_SHA256="7c103cb2f9a7dc54cb82962043596718ed27989a478d6405f0939a9b775f889f"' in INSTALLER
    assert "https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/${SING_BOX_PREFIX}.tar.gz" in INSTALLER
    assert "CUSTOM_XRAY_SOURCE=/usr/local/x-ui/bin/xray-linux-amd64" in INSTALLER
    assert 'install -m 755 "$CUSTOM_XRAY_SOURCE" /opt/sota-xray-custom/xray' in INSTALLER
    assert 'cmp -s "$CUSTOM_XRAY_SOURCE" /opt/sota-xray-custom/xray' in INSTALLER
    assert 'install -m 755 "$SOURCE_DIR/devices/$file" "/opt/sota-device-pilot/$file"' in INSTALLER
    assert 'bash "$INSTALL_DIR/provision.sh"' not in INSTALLER
    assert "install -d -o root -g root -m 700 /var/lib/sota-3xui-gateway /var/lib/sota-devices" in INSTALLER
    assert "install -d -o sotagateway -g sotagateway -m 700 /var/lib/sota-sing-box /var/lib/sota-xray-custom" in INSTALLER
    assert "usermod -a -G control sotaexport" in INSTALLER
    assert "root:control:660" in INSTALLER
    assert "root:control:750" in INSTALLER
    assert "systemd-analyze verify" in INSTALLER
    for line in INSTALLER.splitlines():
        if "systemctl" in line:
            assert "sota-sing-box" not in line
            assert "sota-xray-custom" not in line
            assert "sota-xray-latency" not in line
    helper_unit = (ROOT / "deploy/sota-3xui-helper.service").read_text(encoding="utf-8")
    assert "Environment=SOTA_HELPER_LATENCY_ENABLED=1" in helper_unit
    assert "Environment=SOTA_HELPER_LATENCY_DEFAULT_ENABLED=0" in helper_unit
    assert "ExecStartPre=/bin/chown root:control /run/sota-3xui-helper" in helper_unit
    assert not list((ROOT / "deploy").glob("*.timer"))


def test_install_has_no_auto_sota_mutation_or_network_firewall_changes():
    for forbidden in (
        "refresh-sota",
        "xui-apply",
        "latency.refresh",
        "panel/api/inbounds/add",
        "panel/api/clients/add",
        "group.create",
        "ufw ",
        "iptables ",
        "nft ",
        "swapoff ",
        "mkswap ",
        "ip rule ",
        "ip route replace",
    ):
        assert forbidden not in INSTALLER


def test_passwords_and_proxy_token_are_persistent_but_never_printed():
    assert 'print(f"Username:' not in INSTALLER
    assert 'print(f"Password:' not in INSTALLER
    assert "printf 'Password:" not in ADMIN_INSTALLER
    for line in ADMIN_INSTALLER.splitlines():
        if "printf" in line and "proxy_token" in line:
            assert '> "$PROXY_ENV"' in line
    assert 'os.chmod(result, 0o600)' in INSTALLER
    assert 'HASH_FILE=$CONFIG_DIR/admin-password.bcrypt' in ADMIN_INSTALLER
    assert 'RESULT_FILE=$CONFIG_DIR/install-result.env' in ADMIN_INSTALLER
    assert 'admin_password=$(sed -n' in ADMIN_INSTALLER
    assert 'chmod 600 "$RESULT_FILE"' in ADMIN_INSTALLER
    assert 'chmod 600 "$PROXY_ENV"' in ADMIN_INSTALLER
    assert 'DATA_DIR=/var/lib/sota-export-web' in ADMIN_INSTALLER
    assert 'install -d -o sotaexport -g sotaexport -m 700 "$DATA_DIR"' in ADMIN_INSTALLER


def test_control_backend_and_caddy_security_proofs():
    unit = (ROOT / "sota_export_web/deploy/sota-export-web.service").read_text(encoding="utf-8")
    assert "User=sotaexport" in unit
    assert "SupplementaryGroups=control" in unit
    assert "--host 127.0.0.1 --port 8000" in unit
    assert "umask 022" in INSTALLER
    assert "umask 022" in ADMIN_INSTALLER
    assert "chmod -R u=rwX,go=rX /opt/sota-export-web/app /opt/sota-export-web/deploy" in INSTALLER
    assert "basic_auth" in ADMIN_INSTALLER
    assert 'header_up X-Sota-Proxy-Token "$proxy_token"' in ADMIN_INSTALLER
    assert "https://$PUBLIC_HOST:$HTTPS_PORT/api/session" in ADMIN_INSTALLER
    assert "http://127.0.0.1:8000/api/session" in ADMIN_INSTALLER
    assert '[[ $backend_direct_status != 403 ]]' in ADMIN_INSTALLER
    assert '[[ $proxy_status != 401 ]]' in ADMIN_INSTALLER
    assert '[[ $auth_status != 200 ]]' in ADMIN_INSTALLER


def test_all_install_shell_scripts_have_unix_syntax():
    bash = shutil.which("bash")
    assert bash is not None
    for relative in (
        "install.sh",
        "tests/smoke_ubuntu.sh",
        "sota_export_web/install.sh",
        "sota_export_web/deploy/install_public.sh",
        "sota_export_web/uninstall.sh",
    ):
        path = ROOT / relative
        assert b"\r\n" not in path.read_bytes()
        subprocess.run([bash, "-n", str(path)], check=True)


def test_deployed_units_pass_systemd_verify_when_available(tmp_path):
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        pytest.skip("systemd-analyze is available in the Ubuntu smoke/CI environment")
    units = []
    for source in (
        ROOT / "deploy/sota-3xui-helper.service",
        ROOT / "deploy/sota-3xui-helper.socket",
        ROOT / "deploy/sota-sing-box.service",
        ROOT / "deploy/sota-xray-custom.service",
        ROOT / "deploy/sota-xray-latency.service",
        ROOT / "deploy/sota-device-idle.service",
        ROOT / "sota_export_web/deploy/sota-export-web.service",
    ):
        lines = []
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.startswith(("ExecStart=", "ExecStartPre=")):
                line = line.split("=", 1)[0] + "=/bin/true"
            lines.append(line)
        target = tmp_path / source.name
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        target.chmod(0o644)
        units.append(target)
    subprocess.run([analyzer, "verify", *map(str, units)], check=True)


def test_smoke_proxy_is_opt_in_and_preserves_loopback_and_network_isolation():
    smoke = (ROOT / "tests/smoke_ubuntu.sh").read_text(encoding="utf-8")
    assert "if [[ -n ${SMOKE_HTTP_PROXY:-} ]]; then" in smoke
    assert "NO_PROXY=127.0.0.1,localhost" in smoke
    assert "docker.service.d/proxy.conf" in smoke
    assert "storage-driver" in smoke
    assert "vfs" in smoke
    assert "SMOKE_KEEP_CONTAINER_ON_FAILURE:-0" in smoke
    assert "--network=host" not in smoke
