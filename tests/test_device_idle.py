import subprocess
from pathlib import Path

import pytest

from tests.test_devices import BASH, assert_posix_mode, bash_environment, bash_path, write_executable

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "devices" / "device-idle.sh"


@pytest.fixture
def idle_env(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    counter = tmp_path / "id-counter"
    state_root = tmp_path / "state"
    device = state_root / "group-4"
    device.mkdir(parents=True)
    (device / "machine-id").write_text("offline-identity", encoding="utf-8")
    time_file = tmp_path / "time"
    time_file.write_text("100000\n", encoding="ascii")
    running = tmp_path / "running"
    running.write_text("1\n", encoding="ascii")
    started = tmp_path / "started"
    started.write_text("0\n", encoding="ascii")
    listener = tmp_path / "listener"
    listener.write_text("1\n", encoding="ascii")
    established = tmp_path / "established"
    established.write_text("0\n", encoding="ascii")
    docker_log = tmp_path / "docker.log"
    (tmp_path / "meminfo").write_text(
        "MemAvailable: 1048576 kB\nSwapFree: 2097152 kB\n", encoding="ascii"
    )

    write_executable(
        fake_bin / "systemd-id128",
        "#!/usr/bin/env bash\nprintf '00000000000000000000000000000001\\n'\n",
    )
    write_executable(
        fake_bin / "journalctl",
        "#!/usr/bin/env bash\nexit 0\n",
    )
    write_executable(
        fake_bin / "stat",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == -c && "${2:-}" == %a && "${3:-}" == */idle.conf ]]; then
    printf '600\n'
else
    exec /usr/bin/stat "$@"
fi
""",
    )
    write_executable(
        fake_bin / "ss",
        """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == -ltnpH ]]; then
    [[ "$(cat "$FAKE_LISTENER_FILE")" == 1 ]] || exit 0
    printf 'LISTEN 0 128 127.0.0.1:2080 *:* users:(("kittend",pid=12345,fd=64))\n'
elif [[ "${1:-}" == -tnpH ]]; then
    [[ "$(cat "$FAKE_ESTABLISHED_FILE")" == 1 ]] || exit 0
    printf 'ESTAB 0 0 127.0.0.1:2080 203.0.113.10:443 users:(("kittend",pid=12345,fd=65))\n'
fi
""",
    )
    write_executable(
        fake_bin / "docker",
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf 'docker %s\n' "$*" >> "$FAKE_DOCKER_LOG"
if [[ "${1:-}" == inspect ]]; then
    if [[ "$*" == *State.Running* ]]; then
        if [[ "$(cat "$FAKE_RUNNING_FILE")" == 1 ]]; then
            printf 'true\n'
        else
            printf 'false\n'
        fi
    elif [[ "$*" == *State.StartedAt* ]]; then
        printf '@%s\n' "$(cat "$FAKE_STARTED_FILE")"
    fi
elif [[ "${1:-}" == top ]]; then
    printf '12345 kittend\n'
elif [[ "${1:-}" == compose && "$*" == *" stop"* ]]; then
    printf '0\n' > "$FAKE_RUNNING_FILE"
elif [[ "${1:-}" == compose && "$*" == *" up "* ]]; then
    printf '1\n' > "$FAKE_RUNNING_FILE"
fi
""",
    )

    env = bash_environment(fake_bin, counter, state_root)
    env.update({
        "SOTA_DEVICE_ID": "group-4",
        "SOTA_DEVICE_IDLE_ONCE": "1",
        "SOTA_DEVICE_TIME_FILE": bash_path(time_file),
        "FAKE_DOCKER_LOG": bash_path(docker_log),
        "FAKE_RUNNING_FILE": bash_path(running),
        "FAKE_STARTED_FILE": bash_path(started),
        "FAKE_LISTENER_FILE": bash_path(listener),
        "FAKE_ESTABLISHED_FILE": bash_path(established),
    })
    return {
        "env": env,
        "root": tmp_path,
        "device": device,
        "time": time_file,
        "running": running,
        "started": started,
        "listener": listener,
        "established": established,
        "docker_log": docker_log,
    }


def write_config(fixture, auto_stop="true", idle_seconds=900):
    path = fixture["device"] / "idle.conf"
    path.write_text(f"auto_stop={auto_stop}\nidle_seconds={idle_seconds}\n", encoding="ascii")
    subprocess.run([BASH, "-c", 'chmod 0600 "$1"', "_", bash_path(path)], check=True)


def run_idle(fixture, expected=0):
    completed = subprocess.run(
        [BASH, str(SCRIPT)],
        env=fixture["env"],
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert completed.returncode == expected, completed.stderr
    combined = completed.stdout + completed.stderr
    assert "127.0.0.1" not in combined
    assert "203.0.113.10" not in combined
    assert "hwid" not in combined.lower()
    assert "machine-id" not in combined.lower()
    return completed


def stop_count(fixture):
    if not fixture["docker_log"].exists():
        return 0
    return fixture["docker_log"].read_text().count(" stop\n")


def test_active_connection_updates_activity_and_keeps_device(idle_env):
    write_config(idle_env, idle_seconds=60)
    idle_env["established"].write_text("1\n")
    result = run_idle(idle_env)
    assert "idle_check=active" in result.stdout
    assert stop_count(idle_env) == 0
    activity = idle_env["device"] / "runtime" / "idle-last-activity"
    assert activity.read_text().strip() == "100000"
    assert_posix_mode(activity, 0o600)


def test_idle_stops_at_900_and_only_once(idle_env):
    write_config(idle_env, idle_seconds=900)
    runtime = idle_env["device"] / "runtime"
    runtime.mkdir()
    (runtime / "idle-last-activity").write_text("99101\n", encoding="ascii")

    run_idle(idle_env)
    assert stop_count(idle_env) == 0
    idle_env["time"].write_text("100900\n", encoding="ascii")
    stopped = run_idle(idle_env)
    assert "idle_stop=requested" in stopped.stdout
    assert stop_count(idle_env) == 1
    assert (idle_env["device"] / "machine-id").read_text() == "offline-identity"

    run_idle(idle_env)
    assert stop_count(idle_env) == 1


def test_disabled_and_zero_idle_never_stop(idle_env):
    runtime = idle_env["device"] / "runtime"
    runtime.mkdir()
    (runtime / "idle-last-activity").write_text("0\n", encoding="ascii")
    write_config(idle_env, auto_stop="false", idle_seconds=60)
    run_idle(idle_env)
    write_config(idle_env, auto_stop="true", idle_seconds=0)
    run_idle(idle_env)
    assert stop_count(idle_env) == 0


def test_start_grace_prevents_early_stop(idle_env):
    write_config(idle_env, idle_seconds=900)
    runtime = idle_env["device"] / "runtime"
    runtime.mkdir()
    (runtime / "idle-last-activity").write_text("0\n", encoding="ascii")
    idle_env["started"].write_text("99100\n", encoding="ascii")
    idle_env["time"].write_text("99999\n", encoding="ascii")

    run_idle(idle_env)
    assert stop_count(idle_env) == 0
    idle_env["time"].write_text("100000\n", encoding="ascii")
    run_idle(idle_env)
    assert stop_count(idle_env) == 1


def test_missing_config_defaults_to_auto_stop(idle_env):
    runtime = idle_env["device"] / "runtime"
    runtime.mkdir()
    (runtime / "idle-last-activity").write_text("99100\n", encoding="ascii")
    run_idle(idle_env)
    assert stop_count(idle_env) == 1


def test_already_stopped_has_no_stop_or_auto_start(idle_env):
    idle_env["running"].write_text("0\n", encoding="ascii")
    write_config(idle_env, idle_seconds=60)
    run_idle(idle_env)
    log = idle_env["docker_log"].read_text() if idle_env["docker_log"].exists() else ""
    assert " stop\n" not in log
    assert " up " not in log
    assert stop_count(idle_env) == 0


def test_invalid_config_and_unknown_proxy_fail_closed(idle_env):
    write_config(idle_env, idle_seconds=59)
    invalid = run_idle(idle_env)
    assert "idle_error=invalid_config" in invalid.stdout
    assert stop_count(idle_env) == 0

    write_config(idle_env, idle_seconds=60)
    idle_env["listener"].write_text("0\n", encoding="ascii")
    unavailable = run_idle(idle_env)
    assert "idle_error=proxy_unavailable" in unavailable.stdout
    assert stop_count(idle_env) == 0


def test_unit_and_loop_are_offline_and_non_restarting():
    source = SCRIPT.read_text(encoding="utf-8")
    unit = (ROOT / "deploy" / "sota-device-idle.service").read_text(encoding="utf-8")
    assert "flock -n 9" in source
    assert "sleep 60" in source
    assert "Restart=no" in unit
    assert "MemoryMax=64M" in unit
    assert "CPUQuota=5%" in unit
    assert "TasksMax=32" in unit
    assert "RestrictAddressFamilies=AF_UNIX AF_NETLINK" in unit
    for forbidden in ("start.sh", "connect", "curl", "ping", "http://", "https://"):
        assert forbidden not in source
