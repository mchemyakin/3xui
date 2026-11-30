from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .helper_devices import proxy_port_for_group
from .helper_sanitize import HelperError
from .state import _atomic_write, _json_bytes, _private_dir


class DeviceLifecycleManager:
    def __init__(
        self,
        state_root: Path,
        scripts_root: Path,
        *,
        backup: Callable[[], dict[str, Any]],
        backup_state: Callable[[str], None],
        runner: Callable[..., Any] | None = None,
        binding_metadata_root: Path | None = None,
        connection_counter: Callable[[str], int] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_root = Path(state_root)
        self.binding_metadata_root = Path(binding_metadata_root) if binding_metadata_root else None
        self.scripts_root = Path(scripts_root)
        self.backup = backup
        self.backup_state = backup_state
        self.runner = runner or self._run
        self.connection_counter = connection_counter or self._established_count
        self.clock = clock
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None

    def _run(self, arguments: list[str], *, input_text: str | None = None, env=None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                arguments,
                input=input_text,
                text=True,
                capture_output=True,
                timeout=45,
                check=False,
                env=env or os.environ.copy(),
            )
        except (OSError, subprocess.SubprocessError):
            raise HelperError("xui_error") from None

    def _group(self, value: Any) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"group-[1-9][0-9]*", value):
            raise HelperError("invalid_request")
        try:
            proxy_port_for_group(value)
        except ValueError:
            raise HelperError("invalid_request") from None
        return value

    def _metadata(self, group_id: str) -> dict[str, Any]:
        path = self.state_root / group_id / "metadata.json"
        if not path.exists():
            return {}
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("internal_error") from None
        if not isinstance(document, dict):
            raise HelperError("internal_error")
        return document

    def _write_metadata(self, group_id: str, document: dict[str, Any]) -> None:
        path = self.state_root / group_id / "metadata.json"
        _private_dir(path.parent)
        _atomic_write(path, _json_bytes(document))
        if self.binding_metadata_root is not None:
            binding_path = self.binding_metadata_root / group_id / "metadata.json"
            _private_dir(binding_path.parent)
            _atomic_write(binding_path, _json_bytes(document))

    def _action(self, group_id: str, action: str, *arguments: str, input_text: str | None = None) -> dict[str, Any]:
        env = os.environ.copy()
        env.update({
            "SOTA_DEVICE_ID": group_id,
            "SOTA_DEVICE_STATE_ROOT": str(self.state_root),
            "SOTA_DEVICE_PROXY_PORT": str(proxy_port_for_group(group_id)),
        })
        script_actions = {
            "start": "device_action.sh",
            "stop": "device_action.sh",
            "login": "device_action.sh",
            "connect": "device_action.sh",
            "disconnect": "device_action.sh",
            "check": "device_action.sh",
            "status": "device_action.sh",
            "remove": "device_action.sh",
        }
        script = script_actions[action]
        completed = self.runner(
            [str(self.scripts_root / script), action, *arguments],
            input_text=input_text,
            env=env,
        )
        stdout = completed.stdout if isinstance(completed.stdout, str) else ""
        stderr = completed.stderr if isinstance(completed.stderr, str) else ""
        if completed.returncode != 0 and action != "check":
            raise HelperError("xui_error")
        return self._parse(stdout + "\n" + stderr)

    @staticmethod
    def _parse(output: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        allowed = {
            "device", "state", "running", "login", "connected", "proxy", "server",
            "check_ok", "http_status", "latency_ms", "stage", "action",
            "last_ok", "last_http_status", "last_latency_ms", "last_stage",
        }
        for line in output.splitlines():
            key, separator, value = line.partition("=")
            if separator and key in allowed and len(value) <= 256 and "\x00" not in value:
                result[key] = value
        return result

    def _idle_config(self, group_id: str) -> dict[str, Any]:
        path = self.state_root / group_id / "idle.json"
        if not path.exists():
            return {
                "auto_stop": True,
                "idle_seconds": 900,
                "started_at": None,
                "last_activity": None,
            }
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("internal_error") from None
        if (
            not isinstance(document, dict)
            or not isinstance(document.get("auto_stop"), bool)
            or not isinstance(document.get("idle_seconds"), int)
            or not 0 <= document["idle_seconds"] <= 604800
            or (document["idle_seconds"] != 0 and document["idle_seconds"] < 60)
        ):
            raise HelperError("internal_error")
        return document

    def _save_idle(self, group_id: str, document: dict[str, Any]) -> None:
        _atomic_write(
            self.state_root / group_id / "idle.json",
            _json_bytes(document),
        )

    @staticmethod
    def _timestamp(seconds: float) -> str:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")

    def set_idle(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("device_id"))
        auto_stop = params.get("auto_stop")
        idle_seconds = params.get("idle_seconds")
        if (
            not isinstance(auto_stop, bool)
            or isinstance(idle_seconds, bool)
            or not isinstance(idle_seconds, int)
            or not 0 <= idle_seconds <= 604800
            or (idle_seconds != 0 and idle_seconds < 60)
        ):
            raise HelperError("invalid_request")
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        config = self._idle_config(group_id)
        config["auto_stop"] = auto_stop
        config["idle_seconds"] = idle_seconds
        self._save_idle(group_id, config)
        return {
            "device_id": group_id,
            "auto_stop": auto_stop,
            "idle_seconds": idle_seconds,
            "last_activity": config.get("last_activity"),
            "backup_id": backup["backup_id"],
        }

    def _established_count(self, group_id: str) -> int:
        port = proxy_port_for_group(group_id)
        try:
            completed = subprocess.run(
                ["ss", "-tn", "state", "established"],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise HelperError("xui_error") from None
        if completed.returncode != 0:
            raise HelperError("xui_error")
        return sum(
            f":{port}" in line for line in completed.stdout.splitlines()
        )

    def watchdog_once(self) -> None:
        if not self.state_root.exists():
            return
        now = self.clock()
        for path in self.state_root.iterdir():
            if not path.is_dir() or not re.fullmatch(r"group-[1-9][0-9]*", path.name):
                continue
            group_id = path.name
            config = self._idle_config(group_id)
            if not config["auto_stop"] or config["idle_seconds"] == 0:
                continue
            status = self._status(group_id)
            if not status["running"] or not status["connected"]:
                continue
            established = self.connection_counter(group_id)
            if established > 0:
                config["last_activity"] = self._timestamp(now)
                self._save_idle(group_id, config)
                continue
            started_at = config.get("started_at")
            if started_at is None:
                continue
            started_seconds = datetime.fromisoformat(started_at.replace("Z", "+00:00")).timestamp()
            last_activity = config.get("last_activity") or started_at
            last_seconds = datetime.fromisoformat(last_activity.replace("Z", "+00:00")).timestamp()
            if now - started_seconds >= config["idle_seconds"] and now - last_seconds >= config["idle_seconds"]:
                self._action(group_id, "stop")

    def start_watchdog(self) -> None:
        if self._watchdog_thread is not None:
            return
        self._watchdog_stop.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="sota-device-idle-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(60):
            try:
                self.watchdog_once()
            except Exception:
                continue

    def stop_watchdog(self) -> None:
        self._watchdog_stop.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=2)
        self._watchdog_thread = None

    def _secret(self, group_id: str, params: dict[str, Any]) -> str | None:
        access_key = params.get("access_key")
        key_file = params.get("key_file")
        if access_key is not None and key_file is not None:
            raise HelperError("invalid_request")
        if key_file is not None:
            if not isinstance(key_file, str) or len(key_file) > 4096:
                raise HelperError("invalid_request")
            path = Path(key_file)
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o777 != 0o600:
                    raise HelperError("invalid_request")
                access_key = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise HelperError("invalid_request") from None
        if access_key is None:
            return None
        if (
            not isinstance(access_key, str)
            or not 8 <= len(access_key) <= 4096
            or not re.fullmatch(r"\S+", access_key)
        ):
            raise HelperError("invalid_request")
        destination = self.state_root / group_id / "secrets" / "access-key"
        existing = self.state_root / group_id / "secrets" / "access-key"
        if existing.exists():
            try:
                if existing.read_text(encoding="utf-8") != access_key:
                    raise HelperError("conflict")
            except OSError:
                raise HelperError("internal_error") from None
        else:
            _private_dir(destination.parent)
            _atomic_write(destination, access_key.encode("utf-8"))
        return str(destination)

    def provision(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        country = params.get("country_id")
        if not isinstance(country, str) or not country.strip() or len(country) > 64:
            raise HelperError("invalid_request")
        self._secret(group_id, params)
        metadata = self._metadata(group_id)
        if metadata.get("provisioned") is True:
            return {
                "device": self._status(group_id),
                "changed": False,
                "backup_id": None,
            }
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        self._run_script("provision.sh", group_id)
        self._run_script("create.sh", group_id)
        document = {
            "device_id": group_id,
            "provisioned": True,
            "country_id": country.strip(),
            "connected": False,
        }
        self._write_metadata(group_id, document)
        return {
            "device": self._status(group_id),
            "started": False,
            "logged_in": False,
            "connected": False,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _run_script(self, script: str, group_id: str, *arguments: str) -> dict[str, Any]:
        env = os.environ.copy()
        env.update({
            "SOTA_DEVICE_ID": group_id,
            "SOTA_DEVICE_STATE_ROOT": str(self.state_root),
            "SOTA_DEVICE_PROXY_PORT": str(proxy_port_for_group(group_id)),
        })
        completed = self.runner(
            [str(self.scripts_root / script), *arguments], env=env
        )
        if completed.returncode != 0:
            raise HelperError("xui_error")
        return self._parse(completed.stdout)

    def start(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        self._action(group_id, "start")
        config = self._idle_config(group_id)
        config["started_at"] = self._timestamp(self.clock())
        self._save_idle(group_id, config)
        return {"device": self._status(group_id), "backup_id": backup["backup_id"]}

    def stop(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        self._action(group_id, "stop")
        return {"device": self._status(group_id), "backup_id": backup["backup_id"]}

    def delete(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        if params.get("confirm") is not True:
            raise HelperError("invalid_request")
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        self._action(group_id, "remove")
        shutil.rmtree(self.state_root / group_id, ignore_errors=True)
        if self.binding_metadata_root is not None:
            shutil.rmtree(self.binding_metadata_root / group_id, ignore_errors=True)
        return {
            "device_id": group_id,
            "deleted": True,
            "backup_id": backup["backup_id"],
        }

    def login(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        key_path = self._secret(group_id, params)
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        if not self._status(group_id)["running"]:
            self._action(group_id, "start")
            config = self._idle_config(group_id)
            config["started_at"] = self._timestamp(self.clock())
            self._save_idle(group_id, config)
        self._action(group_id, "login", input_text="" if key_path is None else None)
        return {"device": self._status(group_id), "backup_id": backup["backup_id"]}

    def connect(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        server = params.get("server")
        if params.get("confirm") is not True or not isinstance(server, str):
            raise HelperError("invalid_request")
        if not server or len(server) > 128 or any(ord(character) < 32 or ord(character) == 127 for character in server):
            raise HelperError("invalid_request")
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        result = self._action(group_id, "connect", server)
        if result.get("connected") != "true":
            raise HelperError("xui_error")
        expected = f"127.0.0.1:{proxy_port_for_group(group_id)}"
        if result.get("proxy") != expected:
            raise HelperError("xui_error")
        metadata = self._metadata(group_id)
        metadata.update({
            "device_id": group_id,
            "provisioned": True,
            "connected": True,
            "server": server,
            "proxy": expected,
        })
        self._write_metadata(group_id, metadata)
        return {"device": self._status(group_id), "backup_id": backup["backup_id"]}

    def disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        backup = self.backup()
        self.backup_state(backup["backup_id"])
        self._action(group_id, "disconnect")
        metadata = self._metadata(group_id)
        metadata["connected"] = False
        self._write_metadata(group_id, metadata)
        return {"device": self._status(group_id), "backup_id": backup["backup_id"]}

    def check(self, params: dict[str, Any]) -> dict[str, Any]:
        group_id = self._group(params.get("group_id"))
        result = self._action(group_id, "check")
        return {
            "device_id": group_id,
            "ok": result.get("check_ok") == "true",
            "http_status": result.get("http_status"),
            "latency_ms": result.get("latency_ms"),
            "stage": result.get("stage", "network"),
        }

    def _status(self, group_id: str) -> dict[str, Any]:
        action = self._action(group_id, "status")
        metadata = self._metadata(group_id)
        last = {}
        for key in ("ok", "http_status", "latency_ms", "stage"):
            value = action.get(f"last_{key}")
            if value is not None:
                last[key] = value
        config = self._idle_config(group_id)
        return {
            "device_id": group_id,
            "running": action.get("running") == "true",
            "authenticated": action.get("login") == "authenticated",
            "connected": action.get("connected") == "true",
            "proxy": action.get("proxy"),
            "server": action.get("server", metadata.get("server")),
            "country_id": metadata.get("country_id"),
            "auto_stop": config["auto_stop"],
            "idle_seconds": config["idle_seconds"],
            "last_activity": config.get("last_activity"),
            "last_check": last or None,
        }

    def list(self) -> dict[str, Any]:
        devices = []
        if self.state_root.exists():
            for path in sorted(self.state_root.iterdir()):
                if path.is_dir() and re.fullmatch(r"group-[1-9][0-9]*", path.name):
                    devices.append(self._status(path.name))
        return {"devices": devices}
