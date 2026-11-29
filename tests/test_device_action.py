import os
import subprocess
from pathlib import Path

import pytest

from tests.test_devices import BASH, assert_posix_mode, bash_environment, bash_path, run_script, write_executable

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "devices" / "device_action.sh"
SECRET = "fake-offline-secret"


@pytest.fixture
def action_env(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    counter = tmp_path / "id-counter"
    state_root = tmp_path / "state"
    docker_log = tmp_path / "docker.log"
    curl_log = tmp_path / "curl.log"
    gui_state = tmp_path / "gui-state"
    running = tmp_path / "running"
    listener = tmp_path / "listener"
    key_capture = tmp_path / "key-capture"
    gui_state.write_text("unauthenticated\n", encoding="utf-8")
    running.write_text("1\n", encoding="utf-8")
    listener.write_text("1\n", encoding="utf-8")
    (tmp_path / "meminfo").write_text(
        "MemAvailable: 1048576 kB\nSwapFree: 2097152 kB\n", encoding="ascii"
    )

    write_executable(
        fake_bin / "systemd-id128",
        """#!/usr/bin/env bash
set -euo pipefail
[[ "${1:-}" == new ]]
count=0
if [[ -f "$FAKE_ID_COUNTER" ]]; then read -r count < "$FAKE_ID_COUNTER"; fi
count=$((count + 1))
printf '%s\n' "$count" > "$FAKE_ID_COUNTER"
printf '%032x\n' "$count"
""",
    )
    write_executable(
        fake_bin / "journalctl",
        "#!/usr/bin/env bash\nexit 0\n",
    )
    write_executable(
        fake_bin / "ss",
        """#!/usr/bin/env bash
set -euo pipefail
[[ "$(cat "$FAKE_LISTENER_FILE")" == 1 ]] || exit 0
if [[ "${1:-}" == -ltnpH ]]; then
    printf 'LISTEN 0 128 127.0.0.1:%s *:* users:(("kittend",pid=12345,fd=64))\n' "${FAKE_LISTENER_PORT:-2080}"
else
    printf 'LISTEN 0 128 127.0.0.1:%s *:*\n' "${FAKE_LISTENER_PORT:-2080}"
fi
""",
    )
    write_executable(
        fake_bin / "curl",
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$FAKE_CURL_LOG"
if [[ "${FAKE_CURL_RC:-0}" != 0 ]]; then
    exit "$FAKE_CURL_RC"
fi
if [[ "$*" == *api.ipify.org* ]]; then
    printf '203.0.113.10\n'
else
    printf '204'
fi
""",
    )
    write_executable(
        fake_bin / "docker",
        r"""#!/usr/bin/env bash
set -Eeuo pipefail
printf 'docker %s\n' "$*" >> "$FAKE_DOCKER_LOG"
state_get() { cat "$FAKE_GUI_STATE"; }
state_set() { printf '%s\n' "$1" > "$FAKE_GUI_STATE"; }
if [[ "${1:-}" == inspect ]]; then
    if [[ "$(cat "$FAKE_RUNNING_FILE")" == 1 ]]; then
        printf 'true\n'
    else
        printf 'false\n'
    fi
    exit 0
fi
if [[ "${1:-}" == top ]]; then
    printf '12345 kittend\n'
    exit 0
fi
if [[ "${1:-}" == compose && "$*" == *" up "* ]]; then
    printf '1\n' > "$FAKE_RUNNING_FILE"
    exit 0
fi
if [[ "${1:-}" == compose && "$*" == *" stop"* ]]; then
    printf '0\n' > "$FAKE_RUNNING_FILE"
    exit 0
fi
if [[ "${1:-}" != exec ]]; then
    exit 0
fi
shift
while (($#)); do
    case "$1" in
        -i) shift ;;
        -e) shift 2 ;;
        *) break ;;
    esac
done
container=$1
shift
command=$1
shift
case "$command" in
    cp)
        mkdir -p "$(dirname "$3")"
        cp "$2" "$3"
        ;;
    scrot)
        mkdir -p "$SOTA_DEVICE_STATE_ROOT/$SOTA_DEVICE_ID/home/.device-action"
        touch "$SOTA_DEVICE_STATE_ROOT/$SOTA_DEVICE_ID/home/.device-action/capture.png"
        ;;
    tesseract)
        if [[ "${@: -1}" == tsv ]]; then
            printf '5 1 1 1 1 1 100 100 50 20 100 Login\n'
            printf '5 1 1 1 1 1 100 200 50 20 100 Connect\n'
            printf '5 1 1 1 1 1 100 300 50 20 100 Disconnect\n'
        else
            case "$(state_get)" in
                authenticated)
                    printf 'Best server\n'
                    ;;
                login_failed)
                    printf 'Login failed\n'
                    ;;
                search_results)
                    printf '%s\n%s\n%s\n%s\nConnect\n' \
                        "$FAKE_EXPECT_SERVER" \
                        "${FAKE_BEST_OFF:-Best server: off}" \
                        "${FAKE_AUTO_OFF:-Auto-connect: off}" \
                        "${FAKE_PROXY_ON:-Local proxy: on}"
                    ;;
                connected)
                    printf 'Connected\nDisconnect\n%s\nBest server: off\nAuto-connect: off\nLocal proxy: on\n' \
                        "$FAKE_EXPECT_SERVER"
                    ;;
                search_empty)
                    printf 'No servers\nBest server: off\nAuto-connect: off\nLocal proxy: on\nConnect\n'
                    ;;
                *)
                    printf 'Login\n'
                    ;;
            esac
        fi
        ;;
    xdotool)
        if [[ "${1:-}" == type ]]; then
            if [[ "${2:-}" == --file && "${3:-}" == - ]]; then
                data=$(cat)
            elif [[ "${2:-}" == --file ]]; then
                input_path=$3
                if [[ "$input_path" == /home/sota/* ]]; then
                    input_path="$SOTA_DEVICE_STATE_ROOT/$SOTA_DEVICE_ID/home/${input_path#/home/sota/}"
                fi
                data=$(cat "$input_path")
            else
                data=$(cat)
            fi
            if [[ "$(state_get)" == unauthenticated || "$(state_get)" == login_form ]]; then
                printf '%s' "$data" > "$FAKE_KEY_CAPTURE"
                state_set login_typed
            elif [[ "$data" == "$FAKE_EXPECT_SERVER" ]]; then
                state_set search_results
            else
                state_set search_empty
            fi
        elif [[ "${1:-}" == key && "${2:-}" == ctrl+l ]]; then
            state_set login_form
        elif [[ "${1:-}" == mousemove ]]; then
            case "$3" in
                380)
                    state_set login_form
                    ;;
                712)
                    if [[ "$(cat "$FAKE_KEY_CAPTURE")" == fake-offline-secret ]]; then
                        state_set authenticated
                    else
                        state_set login_failed
                    fi
                    ;;
                210)
                    state_set connected
                    ;;
                310)
                    state_set search_results
                    ;;
            esac
        fi
        ;;
esac
""",
    )

    env = bash_environment(fake_bin, counter, state_root)
    env.update({
        "FAKE_DOCKER_LOG": bash_path(docker_log),
        "FAKE_CURL_LOG": bash_path(curl_log),
        "FAKE_GUI_STATE": bash_path(gui_state),
        "FAKE_RUNNING_FILE": bash_path(running),
        "FAKE_LISTENER_FILE": bash_path(listener),
        "FAKE_KEY_CAPTURE": bash_path(key_capture),
        "FAKE_EXPECT_SERVER": "Finland",
        "SOTA_DEVICE_ID": "group-4",
    })
    return {
        "env": env,
        "root": tmp_path,
        "state": state_root / "group-4",
        "docker_log": docker_log,
        "curl_log": curl_log,
        "gui_state": gui_state,
        "running": running,
        "listener": listener,
        "counter": counter,
    }


def run_action(fixture, action, *args, input_text=None, expected=0):
    env = fixture["env"].copy()
    completed = subprocess.run(
        [BASH, str(SCRIPT), action, *args],
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert completed.returncode == expected, completed.stderr + "\n" + fixture["docker_log"].read_text()
    assert "fake-offline-secret" not in completed.stdout
    assert "fake-offline-secret" not in completed.stderr
    return completed


def login(fixture):
    if not (fixture["state"] / "machine-id").exists():
        run_script("provision.sh", fixture["env"])
    return run_action(fixture, "login", input_text=SECRET + "\n")


def connect(fixture):
    login(fixture)
    return run_action(fixture, "connect", "Finland")


def test_action_locks_and_has_no_background_or_identity_mutation():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "flock -n 9" in source
    assert 'mkdir -- "$fallback_lock"' in source
    assert "--retry" not in source
    assert "systemd-id128" not in source
    assert "systemd-machine-id-setup" not in source
    assert "while true" not in source
    assert "watch " not in source
    assert "crontab" not in source
    assert "SOTA_ACCESS_KEY" not in source


def test_start_stop_have_no_gui_or_network_actions(action_env):
    action_env["listener"].write_text("0\n")
    action_env["running"].write_text("0\n")
    identity = action_env["state"] / "machine-id"
    started = run_action(action_env, "start")
    assert "action=start_complete" in started.stdout
    log = action_env["docker_log"].read_text(encoding="utf-8")
    assert " exec " not in log
    assert not action_env["curl_log"].exists()
    original = identity.read_bytes()
    run_action(action_env, "stop")
    assert identity.read_bytes() == original
    assert (action_env["state"] / "runtime" / "connection-state").read_text().strip() == "false"


def test_login_secret_is_private_and_reused_without_second_gui_login(action_env):
    identity = action_env["state"] / "machine-id"
    login(action_env)
    secret_file = action_env["state"] / "secrets" / "access-key"
    assert_posix_mode(secret_file, 0o600)
    assert secret_file.read_text() == SECRET
    log = action_env["docker_log"].read_text(encoding="utf-8")
    assert SECRET not in log
    assert "xdotool type --file /home/sota/.device-action/access-key" in log
    assert "xdotool type --file /var/lib/" not in log
    assert log.count("mousemove 640 712 click 1") == 1
    assert not list((action_env["state"] / "home" / ".device-action").glob("*.png"))
    original = identity.read_bytes()

    repeated = run_action(action_env, "login", input_text="")
    assert "login=already_authenticated" in repeated.stdout
    assert action_env["docker_log"].read_text().count("mousemove 640 712 click 1") == 1
    assert identity.read_bytes() == original


def test_login_reconciles_existing_gui_authentication_without_resending_key(action_env):
    run_script("provision.sh", action_env["env"])
    action_env["gui_state"].write_text("authenticated\n", encoding="utf-8")

    result = run_action(action_env, "login", input_text="")

    assert "login=already_authenticated" in result.stdout
    log = action_env["docker_log"].read_text(encoding="utf-8")
    assert "xdotool type" not in log
    assert "mousemove 640 712" not in log
    assert (action_env["state"] / "runtime" / "login-state").read_text().strip() == "authenticated"


def test_exact_server_and_actual_loopback_port_are_verified(action_env):
    login(action_env)
    wrong = run_action(action_env, "connect", "Germany", expected=1)
    assert "error=exact_server_not_found" in wrong.stderr
    assert "mousemove 125 210 click 1" not in action_env["docker_log"].read_text()

    connected = run_action(action_env, "connect", "Finland")
    assert "connected=true" in connected.stdout
    assert "proxy=127.0.0.1:2080" in connected.stdout
    log = action_env["docker_log"].read_text()
    assert log.count("mousemove 125 210 click 1") == 1
    assert "/dev/net/tun" not in log
    runtime = action_env["state"] / "runtime"
    assert (runtime / "proxy-endpoint").read_text().strip() == "127.0.0.1:2080"
    assert (runtime / "server").read_text().strip() == "Finland"
    for name in ("login-state", "connection-state", "proxy-endpoint", "server"):
        assert_posix_mode(runtime / name, 0o600)
        content = (runtime / name).read_text()
        assert SECRET not in content
        assert "hwid" not in content.lower()
    status = run_action(action_env, "status")
    assert "login=authenticated" in status.stdout
    assert "connected=true" in status.stdout
    assert "proxy=127.0.0.1:2080" in status.stdout


@pytest.mark.parametrize(
    ("variable", "value", "error"),
    [
        ("FAKE_BEST_OFF", "Best server: on", "best_server_not_disabled"),
        ("FAKE_AUTO_OFF", "Auto-connect: on", "autoconnect_not_disabled"),
        ("FAKE_PROXY_ON", "Local proxy: off", "local_proxy_not_enabled"),
    ],
)
def test_connect_fails_closed_when_visual_guards_are_not_met(action_env, variable, value, error):
    login(action_env)
    action_env["env"][variable] = value
    failed = run_action(action_env, "connect", "Finland", expected=1)
    assert f"error={error}" in failed.stderr
    assert "mousemove 125 210 click 1" not in action_env["docker_log"].read_text()


def test_connect_rejects_unexpected_actual_proxy_port(action_env):
    login(action_env)
    action_env["env"]["FAKE_LISTENER_PORT"] = "2081"
    failed = run_action(action_env, "connect", "Finland", expected=1)
    assert "error=proxy_port_mismatch" in failed.stderr
    assert "mousemove 125 210 click 1" not in action_env["docker_log"].read_text()
    assert not (action_env["state"] / "runtime" / "proxy-endpoint").exists()


def test_disconnect_check_once_and_optional_ip_echo(action_env):
    connect(action_env)
    disconnected = run_action(action_env, "disconnect")
    assert "connected=false" in disconnected.stdout
    assert action_env["docker_log"].read_text().count("mousemove 125 310 click 1") == 1

    run_action(action_env, "connect", "Finland")
    checked = run_action(action_env, "check")
    assert "check_ok=true" in checked.stdout
    assert "http_status=204" in checked.stdout
    calls = action_env["curl_log"].read_text().splitlines()
    assert len(calls) == 1
    assert "https://www.gstatic.com/generate_204" in calls[0]
    assert "--retry" not in calls[0]
    assert "socks5h://127.0.0.1:2080" in calls[0]

    echoed = run_action(action_env, "check", "--ip-echo")
    assert "egress_ip=203.0.113.10" in echoed.stdout
    calls = action_env["curl_log"].read_text().splitlines()
    assert len(calls) == 3
    assert sum("generate_204" in line for line in calls) == 2
    assert sum("api.ipify.org" in line for line in calls) == 1
    status = run_action(action_env, "status")
    assert "last_ok=true" in status.stdout
    assert "last_http_status=204" in status.stdout
    assert "last_ip_echo=present" in status.stdout
    assert "203.0.113.10" not in status.stdout


def test_check_requires_listener_and_returns_sanitized_error(action_env):
    connect(action_env)
    action_env["listener"].write_text("0\n")
    missing = run_action(action_env, "check", expected=1)
    assert "error=proxy_listener_missing_or_ambiguous" in missing.stderr
    assert not action_env["curl_log"].exists()

    action_env["listener"].write_text("1\n")
    action_env["env"]["FAKE_CURL_RC"] = "7"
    failed = run_action(action_env, "check", expected=1)
    assert "check_ok=false" in failed.stdout
    assert "stage=proxy_connect" in failed.stdout
    assert len(action_env["curl_log"].read_text().splitlines()) == 1
    assert not list((action_env["state"] / "runtime").glob(".curl-error.*"))
