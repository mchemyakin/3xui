import os
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEVICES = ROOT / "devices"
BASH = shutil.which("bash")
SHELL_SCRIPTS = sorted(DEVICES.glob("*.sh"))


def bash_path(path):
    path = str(path)
    if os.name == "nt":
        return subprocess.check_output(["cygpath", "-u", path], text=True).strip()
    return path


def bash_environment(fake_bin, counter, state_root):
    env = os.environ.copy()
    bash_path_value = subprocess.check_output(
        [BASH, "-c", 'printf "%s" "$PATH"'], text=True
    )
    env["PATH"] = f"{bash_path(fake_bin)}:{bash_path_value}"
    env["FAKE_ID_COUNTER"] = bash_path(counter)
    env["SOTA_DEVICE_STATE_ROOT"] = bash_path(state_root)
    env["SOTA_DEVICE_MEMINFO"] = bash_path(fake_bin.parent / "meminfo")
    for variable in ("SOTA_DEVICE_ID", "SOTA_DEVICE_PROXY_PORT", "SOTA_DEVICE_COMPOSE_PROJECT"):
        env.pop(variable, None)
    return env


def write_executable(path, source):
    path.write_text(source, encoding="utf-8", newline="\n")
    subprocess.run([BASH, "-c", 'chmod 0755 "$1"', "_", bash_path(path)], check=True)


@pytest.fixture
def fake_commands(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    counter = tmp_path / "id-counter"
    (tmp_path / "meminfo").write_text(
        "MemAvailable: 1048576 kB\nSwapFree: 2097152 kB\n", encoding="ascii"
    )
    write_executable(
        fake_bin / "systemd-id128",
        """#!/usr/bin/env bash
set -euo pipefail
[[ "${1:-}" == new ]]
count=0
if [[ -f "$FAKE_ID_COUNTER" ]]; then
    read -r count < "$FAKE_ID_COUNTER"
fi
count=$((count + 1))
printf '%s\n' "$count" > "$FAKE_ID_COUNTER"
if [[ "${FAKE_ID_DELAY:-0}" == 1 ]]; then
    sleep 2
fi
printf '%032x\n' "$count"
""",
    )
    write_executable(
        fake_bin / "docker",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${FAKE_DOCKER_RUNNING:-0}" == 1 && "${1:-}" == inspect ]]; then
    printf 'true\n'
fi
if [[ -n "${FAKE_DOCKER_LOG:-}" ]]; then
    printf 'device=%s proxy=%s project=%s args=%s\n' \
        "${SOTA_DEVICE_ID:-}" "${SOTA_DEVICE_PROXY_PORT:-}" \
        "${SOTA_DEVICE_COMPOSE_PROJECT:-}" "$*" >> "$FAKE_DOCKER_LOG"
fi
exit 0
""",
    )
    write_executable(
        fake_bin / "journalctl",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${FAKE_JOURNAL:-}" ]]; then
    printf '%s\n' "$FAKE_JOURNAL"
fi
""",
    )
    write_executable(
        fake_bin / "ss",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${FAKE_SS_OUTPUT:-}" ]]; then
    printf '%s\n' "$FAKE_SS_OUTPUT"
fi
""",
    )
    return fake_bin, counter


def run_script(script, env, expected=0, args=()):
    completed = subprocess.run(
        [BASH, str(DEVICES / script), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert completed.returncode == expected, completed.stderr
    return completed


def assert_posix_mode(path, expected):
    if os.name == "nt":
        return
    value = subprocess.check_output(
        [BASH, "-c", 'stat -c "%a" "$1"', "_", bash_path(path)], text=True
    ).strip()
    assert int(value, 8) == expected, path


def test_dockerfile_pins_and_safely_extracts_official_deb():
    dockerfile = (DEVICES / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM ubuntu:24.04" in dockerfile
    assert "SOTA_CONNECT_VERSION=1.8.11" in dockerfile
    assert (
        "https://github.com/sotavpn/sotavpn-app/releases/download/"
        "v1.8.11/sotaconnect_amd64.deb"
    ) in dockerfile
    assert "383b8e5dee3efeead68c69e1cc27d90601299689f764e73fda5ea14afb9fa765" in dockerfile
    assert "sha256sum -c -" in dockerfile
    assert "--connect-timeout 15 --max-time 180" in dockerfile
    assert "test -f /tmp/sota-device-context/sotaconnect_amd64.deb" in dockerfile
    assert "dpkg-deb --extract" in dockerfile
    assert "test -L /opt/sota-root/usr/bin/sotavpn" in dockerfile
    assert "test -x /opt/sota-root/usr/lib/sota-connect/sotavpn" in dockerfile
    assert 'Version)" = "${SOTA_CONNECT_VERSION}+1892"' in dockerfile
    assert 'test "$TARGETARCH" = "amd64"' in dockerfile
    for dependency in (
        "libgtk-3-0t64",
        "libegl1",
        "libgles2",
        "dbus",
        "gnome-keyring",
        "openbox",
        "scrot",
        "tesseract-ocr",
        "tesseract-ocr-eng",
        "tesseract-ocr-rus",
        "xdotool",
        "xvfb",
    ):
        assert dependency in dockerfile


def test_default_mode_has_no_relay_or_package_staging():
    assert not (DEVICES / "Dockerfile.relay").exists()
    assert not (DEVICES / "compose.local-proxy.yaml").exists()
    for name in (
        "Dockerfile",
        "entrypoint.sh",
        "verify-image.sh",
        "compose.yaml",
        "common.sh",
    ):
        source = (DEVICES / name).read_text(encoding="utf-8")
        assert "socat" not in source, name
        assert "SOTA_DEVICE_LOCAL_PROXY_RELAY" not in source, name
    dockerfile = (DEVICES / "Dockerfile").read_text(encoding="utf-8")
    assert "EXPOSE" not in dockerfile
    assert "COPY packages/" not in dockerfile


def test_fleet_installer_is_ubuntu_guarded_and_create_only():
    installer = (DEVICES / "install-fleet.sh").read_text(encoding="utf-8")
    dockerfile = (DEVICES / "Dockerfile").read_text(encoding="utf-8")

    assert '[[ $EUID -eq 0 ]]' in installer
    assert '[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]]' in installer
    assert "require_runtime_resources" in installer
    assert "df -Pm" in installer
    assert "docker.io docker-compose-v2" in installer
    assert "docker build --network=host" in installer
    assert "--memory 512m --memory-swap 1024m" in installer
    assert "sota-connect-device:1.8.11" in installer
    assert "383b8e5dee3efeead68c69e1cc27d90601299689f764e73fda5ea14afb9fa765" in installer
    assert "383b8e5dee3efeead68c69e1cc27d90601299689f764e73fda5ea14afb9fa765" in dockerfile
    assert "sha256sum -c" in installer
    assert "/usr/local/bin/sota-device-verify" in installer
    assert "for number in 1 2 3 4 5" in installer
    assert 'export SOTA_DEVICE_ID="group-$number"' in installer
    assert 'export SOTA_DEVICE_PROXY_PORT="$(device_proxy_port "$SOTA_DEVICE_ID")"' in installer
    assert 'bash "$INSTALL_DIR/provision.sh"' in installer
    assert 'bash "$INSTALL_DIR/create.sh"' in installer
    assert "containers_started=no" in installer
    assert "sota_login_configured=no" in installer
    for forbidden in (
        "run_compose up",
        "docker start",
        'bash "$INSTALL_DIR/start.sh"',
        'bash "$INSTALL_DIR/recreate.sh"',
        "SOTA_ACCESS_KEY",
        "iptables",
        "nft ",
        "x-ui",
    ):
        assert forbidden not in installer


def test_build_cannot_initialize_identity_or_start_sota():
    dockerfile = (DEVICES / "Dockerfile").read_text(encoding="utf-8")

    assert ": > /etc/machine-id" in dockerfile
    assert "test ! -s /etc/machine-id" in dockerfile
    assert "test ! -s /var/lib/dbus/machine-id" in dockerfile
    assert "HEALTHCHECK NONE" in dockerfile
    assert "USER 10001:10001" in dockerfile
    assert 'org.opencontainers.image.version="1.8.11+1892"' in dockerfile
    assert 'org.opencontainers.image.base.name="ubuntu:24.04"' in dockerfile
    for forbidden in (
        "dpkg -i",
        "dpkg --install",
        "systemctl",
        "postinst",
        "systemd-id128 new",
        "systemd-machine-id-setup",
        "dbus-uuidgen",
        "service sota",
        "sotavpn &",
        "kittend \\",
    ):
        assert forbidden not in dockerfile


def test_entrypoint_orchestrates_local_runtime_without_auto_actions():
    entrypoint = (DEVICES / "entrypoint.sh").read_text(encoding="utf-8")
    assert "dbus-daemon --session" in entrypoint
    assert "gnome-keyring-daemon --foreground --components=secrets" in entrypoint
    assert "-nolisten tcp" in entrypoint
    assert 'export DISPLAY="${DISPLAY:-:99}"' in entrypoint
    assert '"/tmp/.X11-unix/X${DISPLAY#:}"' in entrypoint
    assert "mkdir -p /run/sota-connect /tmp/.X11-unix" in entrypoint
    assert "chmod 1777 /tmp/.X11-unix" in entrypoint
    assert "-auth \"$XAUTHORITY\"" in entrypoint
    assert "openbox &" in entrypoint
    assert "/usr/libexec/sota-connect/kittend" in entrypoint
    assert "--state-dir /var/lib/sota-connect" in entrypoint
    assert entrypoint.count("/usr/bin/sotavpn") == 1
    assert "/usr/bin/sotavpn &" in entrypoint
    assert "[[ -r /etc/machine-id && -s /etc/machine-id ]]" in entrypoint
    for forbidden in (
        "curl ",
        "wget ",
        "http://",
        "https://",
        "login",
        "urltest",
        "observatory",
        "xdotool",
        "scrot",
        "SOTA_ACCESS_KEY",
        "systemctl",
        "docker ",
    ):
        assert forbidden not in entrypoint


def test_compose_is_hardened_and_resource_limited():
    compose = (DEVICES / "compose.yaml").read_text(encoding="utf-8")

    assert "network_mode: host" in compose
    assert "driver: bridge" not in compose
    assert "networks:" not in compose
    assert "privileged: false" in compose
    assert "- ALL" in compose
    assert "no-new-privileges:true" in compose
    assert "user: \"10001:10001\"" in compose
    assert "read_only: true" in compose
    assert "mem_limit: 512m" in compose
    assert "cpus: 0.50" in compose
    assert "pids_limit: 256" in compose
    assert 'restart: "no"' in compose
    assert "max-size: 10m" in compose
    assert 'max-file: "3"' in compose
    assert "/run:rw,noexec,nosuid,nodev" in compose
    assert "/etc/machine-id:ro" in compose
    assert "pull_policy: never" in compose
    assert "ports:" not in compose
    assert 'SOTA_DEVICE_PROXY_PORT: "${SOTA_DEVICE_PROXY_PORT:-2080}"' in compose
    assert 'SOTA_DEVICE_ID: "${SOTA_DEVICE_ID:-group-4}"' in compose
    assert 'name: "${SOTA_DEVICE_COMPOSE_PROJECT:-sota-device-group-4}"' in compose
    assert 'container_name: "sota-device-${SOTA_DEVICE_ID:-group-4}"' in compose
    assert '${SOTA_DEVICE_ID:-group-4}/machine-id:/etc/machine-id:ro' in compose
    assert '/group-4/machine-id' not in compose
    for forbidden in (
        "/dev/net/tun",
        "NET_ADMIN",
        "SYS_ADMIN",
        "0.0.0.0:",
        "5900:",
        "6000:",
    ):
        assert forbidden not in compose


def test_packaging_has_no_embedded_credentials_or_private_keys():
    uuid = re.compile(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    )
    for path in DEVICES.iterdir():
        if not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        assert "SOTA_ACCESS_KEY" not in source
        assert "BEGIN PRIVATE KEY" not in source
        assert "BEGIN OPENSSH PRIVATE KEY" not in source
        assert not uuid.search(source), path.name


def test_device_shell_syntax_and_line_endings():
    assert BASH is not None
    for path in [*SHELL_SCRIPTS, DEVICES / "Dockerfile"]:
        assert b"\r\n" not in path.read_bytes(), path.name
    subprocess.run([BASH, "-n", *(str(path) for path in SHELL_SCRIPTS)], check=True)


def test_provisioning_is_unique_persistent_and_private(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_env = bash_environment(fake_bin, counter, first_root)
    second_env = bash_environment(fake_bin, counter, second_root)

    first = run_script("provision.sh", first_env)
    first_id_path = first_root / "group-4" / "machine-id"
    first_id = first_id_path.read_text(encoding="ascii")
    assert first_id.strip() == "0" * 31 + "1"
    assert first_id not in first.stdout
    assert first_id not in first.stderr

    run_script("provision.sh", first_env)
    assert first_id_path.read_text(encoding="ascii") == first_id
    assert counter.read_text(encoding="ascii").strip() == "1"

    second = run_script("provision.sh", second_env)
    second_id = (second_root / "group-4" / "machine-id").read_text(encoding="ascii")
    assert second_id.strip() == "0" * 31 + "2"
    assert second_id != first_id
    assert second_id not in second.stdout
    assert second_id not in second.stderr

    for state_root in (first_root, second_root):
        device = state_root / "group-4"
        for directory in (
            state_root,
            device,
            device / "home",
            device / "sota-connect",
            device / "backups",
            device / "home" / ".local" / "share" / "keyrings",
        ):
            assert_posix_mode(directory, 0o700)
        assert_posix_mode(device / "machine-id", 0o600)


def test_recreate_backs_up_state_and_preserves_identity(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    state_root = tmp_path / "state"
    env = bash_environment(fake_bin, counter, state_root)
    run_script("provision.sh", env)
    device = state_root / "group-4"
    identity = device / "machine-id"
    original = identity.read_bytes()

    completed = run_script("fleet.sh", env, args=("recreate", "group-4"))

    assert identity.read_bytes() == original
    assert counter.read_text(encoding="ascii").strip() == "1"
    assert "machine_id=preserved" in completed.stdout
    backups = list((device / "backups").glob("*.tar.gz"))
    assert len(backups) == 1
    assert_posix_mode(backups[0], 0o600)
    with tarfile.open(backups[0], "r:gz") as archive:
        assert "./machine-id" in archive.getnames()
    assert original.decode("ascii") not in completed.stdout
    assert original.decode("ascii") not in completed.stderr


def test_proxy_port_collision_and_unique_future_port(tmp_path, fake_commands):
    fake_bin, counter = fake_commands

    collision_root = tmp_path / "collision"
    collision_env = bash_environment(fake_bin, counter, collision_root)
    collision_env["FAKE_SS_OUTPUT"] = "LISTEN 0 4096 127.0.0.1:2080 *"
    collision = run_script("start.sh", collision_env, expected=1)
    assert "error=local_proxy_port_in_use" in collision.stderr
    assert not (collision_root / "group-4" / "machine-id").exists()

    future_root = tmp_path / "future"
    future_env = bash_environment(fake_bin, counter, future_root)
    future_env["SOTA_DEVICE_ID"] = "group-2"
    future_env["SOTA_DEVICE_PROXY_PORT"] = "2082"
    future = run_script("start.sh", future_env)
    assert "network=host" in future.stdout
    assert "local_proxy_expected=127.0.0.1:2082" in future.stdout
    assert (future_root / "group-2" / "machine-id").is_file()


def test_five_devices_are_unique_preserved_and_project_isolated(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    state_root = tmp_path / "fleet-state"
    base_env = bash_environment(fake_bin, counter, state_root)
    identities = {}
    ports = {1: 2081, 2: 2082, 3: 2083, 4: 2080, 5: 2084}
    displays = {1: ":100", 2: ":101", 3: ":102", 4: ":99", 5: ":103"}

    for number in range(1, 6):
        device = f"group-{number}"
        env = base_env.copy()
        env["SOTA_DEVICE_ID"] = device
        completed = run_script("provision.sh", env)
        assert f"device={device}" in completed.stdout
        identity = state_root / device / "machine-id"
        identities[device] = identity.read_bytes()
        assert identities[device].decode("ascii").strip() == f"{number:032x}"
        assert_posix_mode(state_root / device, 0o700)
        assert_posix_mode(state_root / device / "home", 0o700)
        assert_posix_mode(state_root / device / "sota-connect", 0o700)
        assert_posix_mode(identity, 0o600)

    assert len(set(identities.values())) == 5
    group4 = state_root / "group-4" / "machine-id"
    group4_env = base_env.copy()
    group4_env["SOTA_DEVICE_ID"] = "group-4"
    run_script("provision.sh", group4_env)
    assert group4.read_bytes() == identities["group-4"]
    assert counter.read_text(encoding="ascii").strip() == "5"

    docker_log = tmp_path / "docker.log"
    for number in range(1, 6):
        env = base_env.copy()
        env["FAKE_DOCKER_LOG"] = bash_path(docker_log)
        created = run_script(
            "fleet.sh", env, args=("create", f"group-{number}")
        )
        assert f"compose_project=sota-device-group-{number}" in created.stdout
        assert f"local_proxy_expected=127.0.0.1:{ports[number]}" in created.stdout
        assert f"display={displays[number]}" in created.stdout

    create_calls = [
        line for line in docker_log.read_text(encoding="utf-8").splitlines()
        if line.endswith(" create")
    ]
    assert len(create_calls) == 5
    for number, line in enumerate(create_calls, start=1):
        assert f"device=group-{number}" in line
        assert f"proxy={ports[number]}" in line
        assert f"project=sota-device-group-{number}" in line


def test_create_preserves_running_group4(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    env = bash_environment(fake_bin, counter, tmp_path / "state")
    env["SOTA_DEVICE_ID"] = "group-4"
    env["SOTA_DEVICE_PROXY_PORT"] = "2080"
    env["FAKE_DOCKER_RUNNING"] = "1"
    env["FAKE_SS_OUTPUT"] = "LISTEN 0 128 127.0.0.1:2080"
    env["FAKE_DOCKER_LOG"] = bash_path(tmp_path / "docker.log")

    completed = run_script("create.sh", env)

    assert "container=already_running" in completed.stdout
    assert "local_proxy_expected=127.0.0.1:2080" in completed.stdout
    docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    assert docker_calls
    assert not any(line.endswith(" create") for line in docker_calls)


def test_fleet_supports_dynamic_group6(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    env = bash_environment(fake_bin, counter, tmp_path / "state")
    env["FAKE_DOCKER_LOG"] = bash_path(tmp_path / "docker.log")

    completed = run_script("fleet.sh", env, args=("create", "group-6"))

    assert "device=group-6" in completed.stdout
    assert "local_proxy_expected=127.0.0.1:2085" in completed.stdout
    assert "display=:104" in completed.stdout


def test_resource_guards_reject_low_memory_and_oom(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    env = bash_environment(fake_bin, counter, tmp_path / "state")
    meminfo = fake_bin.parent / "meminfo"

    meminfo.write_text("MemAvailable: 65536 kB\nSwapFree: 65536 kB\n", encoding="ascii")
    low = run_script("start.sh", env, expected=1)
    assert "error=insufficient_runtime_resources" in low.stderr

    meminfo.write_text("MemAvailable: 1048576 kB\nSwapFree: 2097152 kB\n", encoding="ascii")
    env["FAKE_JOURNAL"] = "kernel: out of memory in an offline fixture"
    oom = run_script("start.sh", env, expected=1)
    assert "error=oom_detected" in oom.stderr
    assert not (tmp_path / "state" / "group-4" / "machine-id").exists()


def test_min_available_override_preserves_other_resource_guards(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    state_root = tmp_path / "state"
    env = bash_environment(fake_bin, counter, state_root)
    env["SOTA_DEVICE_ID"] = "group-6"
    meminfo = fake_bin.parent / "meminfo"
    sufficient = "MemAvailable: 102400 kB\nSwapFree: 2097152 kB\n"

    meminfo.write_text(sufficient, encoding="ascii")
    default_rejected = run_script("start.sh", env, expected=1)
    assert "error=insufficient_runtime_resources" in default_rejected.stderr

    env["SOTA_DEVICE_MIN_AVAILABLE_MB"] = "80"
    accepted = run_script("start.sh", env)
    assert "device=group-6" in accepted.stdout

    invalid_root = tmp_path / "invalid"
    invalid_env = bash_environment(fake_bin, counter, invalid_root)
    invalid_env["SOTA_DEVICE_MIN_AVAILABLE_MB"] = "79"
    meminfo.write_text(sufficient, encoding="ascii")
    invalid = run_script("start.sh", invalid_env, expected=1)
    assert "error=invalid_min_available_mb" in invalid.stderr
    assert not (invalid_root / "group-4" / "machine-id").exists()

    low_swap_env = env.copy()
    meminfo.write_text("MemAvailable: 102400 kB\nSwapFree: 1048576 kB\n", encoding="ascii")
    low_swap = run_script("start.sh", low_swap_env, expected=1)
    assert "error=insufficient_runtime_resources" in low_swap.stderr

    meminfo.write_text(sufficient, encoding="ascii")
    env["FAKE_JOURNAL"] = "kernel: out of memory in an offline fixture"
    oom = run_script("start.sh", env, expected=1)
    assert "error=oom_detected" in oom.stderr


def test_parallel_initialization_is_rejected(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    state_root = tmp_path / "state"
    env = bash_environment(fake_bin, counter, state_root)
    env["FAKE_ID_DELAY"] = "1"

    first = subprocess.Popen(
        [BASH, str(DEVICES / "provision.sh")],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 5
    while not counter.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert counter.exists()
    second = run_script("provision.sh", env, expected=1)
    assert "error=initialization_locked" in second.stderr
    stdout, stderr = first.communicate(timeout=10)
    assert first.returncode == 0, stderr
    assert "state=ready" in stdout


def test_lifecycle_never_deletes_identity_or_changes_host_network():
    for name in ("common.sh", "create.sh", "start.sh", "stop.sh", "recreate.sh", "status.sh", "fleet.sh"):
        source = (DEVICES / name).read_text(encoding="utf-8")
        assert not re.search(r"rm[^\n]*(?:machine-id|machine_id)", source), name
        for forbidden in (
            "iptables",
            "nft ",
            "sysctl",
            "ip route",
            "systemctl",
            "SOTA_ACCESS_KEY",
            "urltest",
            "observatory",
        ):
            assert forbidden not in source, (name, forbidden)


def test_group6_provision_uses_dynamic_port_and_preserves_identity(tmp_path, fake_commands):
    fake_bin, counter = fake_commands
    state_root = tmp_path / "group6-state"
    env = bash_environment(fake_bin, counter, state_root)
    env["SOTA_DEVICE_ID"] = "group-6"

    first = run_script("provision.sh", env)
    identity = state_root / "group-6" / "machine-id"
    original = identity.read_bytes()
    assert "device=group-6" in first.stdout
    assert original.decode("ascii").strip() == f"{1:032x}"

    run_script("provision.sh", env)
    assert identity.read_bytes() == original
    assert counter.read_text(encoding="ascii").strip() == "1"
    created = run_script("create.sh", env)
    assert "container=created_or_present" in created.stdout
    assert "local_proxy_expected=127.0.0.1:2085" in created.stdout
    assert "display=:104" in created.stdout
