import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = (ROOT / "install.sh").read_text(encoding="utf-8")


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
    assert 'sha256sum "$archive" > "$archive.sha256"' in release
