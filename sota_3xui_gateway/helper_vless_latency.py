from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .helper_custom import custom_vless_to_xray, parse_custom_vless
from .helper_sanitize import HelperError
from .helper_socks5 import Socks5Proxy
from .state import _atomic_write, _json_bytes, _private_dir
from .xui import XrayRunner, _test_xray_config

LATENCY_LOOPBACK = "127.0.0.1"
LATENCY_SOCKS_PORT = 13080
LATENCY_CONFIG_PATH = Path("/etc/sota-xray-latency/config.json")
LATENCY_SERVICE = "sota-xray-latency"


def render_vless_latency_config(
    proxy_url: str, local_auth: Mapping[str, str]
) -> dict[str, Any]:
    document = parse_custom_vless(proxy_url)
    username = local_auth.get("username")
    password = local_auth.get("password")
    if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
        raise HelperError("invalid_request")
    return {
        "log": {"access": "none", "error": "", "loglevel": "warning"},
        "inbounds": [{
            "tag": "latency-socks-in",
            "listen": LATENCY_LOOPBACK,
            "port": LATENCY_SOCKS_PORT,
            "protocol": "socks",
            "settings": {
                "auth": "password",
                "accounts": [{"user": username, "pass": password}],
                "udp": False,
            },
        }],
        "outbounds": [custom_vless_to_xray(document, "latency-vless-out")],
        "routing": {
            "rules": [{
                "type": "field",
                "inboundTag": ["latency-socks-in"],
                "outboundTag": "latency-vless-out",
            }]
        },
    }


@dataclass(frozen=True, slots=True)
class SidecarStatus:
    configured: bool
    active: bool

    def dto(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "state": "running" if self.active else "stopped",
        }


class SystemdLatencyController:
    def __init__(self, timeout: int = 30) -> None:
        self.timeout = timeout

    def _run(self, action: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["systemctl", action, LATENCY_SERVICE],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise HelperError("deployment_failed") from None

    def active(self) -> bool:
        completed = self._run("is-active")
        return completed.returncode == 0 and completed.stdout.strip() == "active"

    def start_or_restart(self, restart: bool) -> None:
        completed = self._run("restart" if restart else "start")
        if completed.returncode != 0 or not self.active():
            raise HelperError("deployment_failed")

    def stop(self) -> None:
        if self.active():
            completed = self._run("stop")
            if completed.returncode != 0:
                raise HelperError("deployment_failed")


class VlessLatencySidecar:
    def __init__(
        self,
        config_path: Path = LATENCY_CONFIG_PATH,
        *,
        controller: Any | None = None,
        xray_runner: Callable[..., str] | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.controller = controller or SystemdLatencyController()
        self.xray_runner = xray_runner or XrayRunner()
        self._previous_config: bytes | None = None
        self._had_previous = False
        self._previous_active = False

    def status(self, proxy_configured: bool) -> SidecarStatus:
        return SidecarStatus(proxy_configured, self.controller.active())

    def prepare(self, proxy_url: str, local_auth: Mapping[str, str]) -> None:
        candidate = _json_bytes(render_vless_latency_config(proxy_url, local_auth))
        try:
            current = self.config_path.read_bytes() if self.config_path.exists() else None
        except OSError:
            raise HelperError("deployment_failed") from None
        self._had_previous = current is not None
        self._previous_config = current
        self._previous_active = self.controller.active()
        if current == candidate and self._previous_active:
            return
        _test_xray_config(json.loads(candidate), self.xray_runner)
        _private_dir(self.config_path.parent)
        _atomic_write(self.config_path, candidate)
        os.chmod(self.config_path, 0o600)
        if self.config_path.read_bytes() != candidate:
            raise HelperError("deployment_failed")
        self.controller.start_or_restart(self._previous_active)
        if not self.controller.active():
            raise HelperError("deployment_failed")

    def ensure_running(self) -> None:
        if not self.config_path.is_file():
            raise HelperError("deployment_failed")
        if not self.controller.active():
            self.controller.start_or_restart(False)

    def rollback(self) -> None:
        if self._had_previous and self._previous_config is not None:
            _atomic_write(self.config_path, self._previous_config)
        else:
            self.config_path.unlink(missing_ok=True)
        if self._previous_active:
            self.controller.start_or_restart(True)
        else:
            self.controller.stop()

    def stop(self, *, remove_config: bool = False) -> None:
        self.controller.stop()
        if remove_config:
            self.config_path.unlink(missing_ok=True)


def local_socks_proxy(local_auth: Mapping[str, str]) -> Socks5Proxy:
    return Socks5Proxy(
        LATENCY_LOOPBACK,
        LATENCY_SOCKS_PORT,
        local_auth["username"],
        local_auth["password"],
    )
