import copy
import json

import pytest

from sota_3xui_gateway.helper_latency import LatencyManager
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.helper_socks5 import ProxyError, TargetConnectError
from sota_3xui_gateway.helper_vless_latency import (
    VlessLatencySidecar,
    render_vless_latency_config,
)
from tests.test_custom import UUID, link
from tests.test_helper_api import helper_setup, request
from tests.test_helper_latency import manager_with_targets


AUTH = {"username": "fake-local-user", "password": "fake-local-pass"}


def test_render_three_transports_isolated_authenticated_socks_and_no_freedom():
    for transport in ("tcp", "xhttp", "grpc"):
        config = render_vless_latency_config(link(transport), AUTH)
        assert config["inbounds"] == [{
            "tag": "latency-socks-in",
            "listen": "127.0.0.1",
            "port": 13080,
            "protocol": "socks",
            "settings": {
                "auth": "password",
                "accounts": [{"user": "fake-local-user", "pass": "fake-local-pass"}],
                "udp": False,
            },
        }]
        assert len(config["outbounds"]) == 1
        stream = config["outbounds"][0]["streamSettings"]
        assert stream["network"] == transport
        assert config["routing"]["rules"] == [{
            "type": "field",
            "inboundTag": ["latency-socks-in"],
            "outboundTag": "latency-vless-out",
        }]
        serialized = json.dumps(config)
        assert "freedom" not in serialized
        assert "tun" not in serialized
        assert "urltest" not in serialized.lower()
        assert "observatory" not in serialized.lower()


class FakeController:
    def __init__(self):
        self.active_state = False
        self.events = []

    def active(self):
        return self.active_state

    def start_or_restart(self, restart):
        self.events.append("restart" if restart else "start")
        self.active_state = True

    def stop(self):
        self.events.append("stop")
        self.active_state = False


def test_sidecar_lifecycle_static_install_readback_restart_and_failure_recovery(tmp_path):
    controller = FakeController()
    tests = []
    config_path = tmp_path / "config.json"
    runner = lambda arguments: tests.append(arguments) or ""
    sidecar = VlessLatencySidecar(config_path, controller=controller, xray_runner=runner)

    sidecar.prepare(link("tcp"), AUTH)

    assert tests
    assert json.loads(config_path.read_text())["inbounds"][0]["settings"]["accounts"] == [
        {"user": "fake-local-user", "pass": "fake-local-pass"}
    ]
    assert controller.events == ["start"]
    first = config_path.read_bytes()
    sidecar.prepare(link("tcp"), AUTH)
    assert controller.events == ["start"]
    sidecar.prepare(link("xhttp"), AUTH)
    assert controller.events == ["start", "restart"]

    previous = config_path.read_bytes()
    controller.active_state = False
    sidecar.xray_runner = lambda arguments: (_ for _ in ()).throw(RuntimeError("fake invalid"))
    with pytest.raises(Exception):
        sidecar.prepare(link("grpc"), AUTH)
    assert config_path.read_bytes() == previous
    sidecar.rollback()
    assert controller.active_state is False


class FakeSidecar:
    def __init__(self):
        self.events = []
        self.active_state = True
        self.fail_prepare = False

    def prepare(self, proxy_url, local_auth):
        self.events.append(("prepare", proxy_url, local_auth))
        if self.fail_prepare:
            raise RuntimeError("fake prepare failure")

    def ensure_running(self):
        self.events.append(("ensure",))

    def rollback(self):
        self.events.append(("rollback",))

    def stop(self, remove_config=False):
        self.events.append(("stop", remove_config))

    def status(self, configured):
        active = self.active_state
        return type("Status", (), {"dto": lambda self: {
            "configured": configured,
            "state": "running" if active else "stopped",
        }})()


def test_vless_schema2_roundtrip_connector_and_clear(helper_setup):
    helper = helper_setup[0]
    fake = FakeSidecar()
    helper.latency.settings_store.sidecar = fake

    result = helper.handle(request("latency.settings_set", {
        "proxy_url": link("xhttp"),
        "operation_id": "vless-latency-1",
    }))

    assert result["ok"] is True
    assert result["result"]["proxy"] == {"configured": True, "scheme": "vless"}
    assert result["result"]["sidecar"] == {"configured": True, "state": "running"}
    secret = json.loads(helper.latency.settings_store.secret_path.read_text())
    assert secret["schema_version"] == 2
    assert secret["scheme"] == "vless"
    assert secret["local_auth"]["username"] != UUID
    assert secret["local_auth"]["password"] != UUID
    proxy = helper.latency.settings_store.proxy()
    assert (proxy.host, proxy.port) == ("127.0.0.1", 13080)
    assert proxy.username == secret["local_auth"]["username"]
    assert proxy.password == secret["local_auth"]["password"]
    assert fake.events[0][0] == "prepare"
    assert "vless://" not in json.dumps(result)
    assert "fake-public-key" not in json.dumps(result)

    reopened = LatencyManager(helper.state_root, helper.generations)
    reopened.settings_store.sidecar = fake
    assert reopened.settings_store.proxy().username == proxy.username
    cleared = helper.handle(request("latency.settings_set", {"clear_proxy": True}))
    assert cleared["result"]["route_mode"] == "direct"
    assert not helper.latency.settings_store.secret_path.exists()
    assert fake.events[-1] == ("stop", True)


def test_vless_prepare_failure_does_not_commit_settings_or_secret(helper_setup):
    helper = helper_setup[0]
    fake = FakeSidecar()
    fake.fail_prepare = True
    helper.latency.settings_store.sidecar = fake

    result = helper.handle(request("latency.settings_set", {"proxy_url": link("tcp")}))

    assert result["error"]["code"] == "deployment_failed"
    assert helper.latency.settings_store.load()["route_mode"] == "direct"
    assert not helper.latency.settings_store.secret_path.exists()
    assert fake.events[-1] == ("rollback",)


def test_vless_all_target_failures_do_not_commit_cache_or_auto(tmp_path):
    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    committed = []
    manager.after_commit = lambda generation_id: committed.append(generation_id)
    manager.proxy_connector = lambda *args: (_ for _ in ()).throw(TargetConnectError)
    manager.settings_store.sidecar = FakeSidecar()
    manager.settings_set(
        enabled=True,
        proxy_url=link("tcp"),
    )

    result = manager.refresh()

    assert result["status"] == "completed_with_errors"
    assert result["fallback_from_proxy"] is False
    assert manager.catalog("generation-1") == {}
    assert committed == []
    assert manager.settings_get()["route_mode"] == "proxy"


def test_vless_midpass_circuit_keeps_no_duplicate_direct_and_stage(tmp_path):
    from tests.test_latency_settings import three_proxy_targets

    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)
    direct_calls = []
    manager.connector = lambda *args: direct_calls.append(args) or 10.0

    def connector(address, port, timeout):
        if address == "192.0.2.3":
            raise ProxyError("proxy_protocol")
        return 10.0

    manager.proxy_connector = connector
    manager.settings_store.sidecar = FakeSidecar()
    manager.settings_set(
        enabled=True,
        proxy_url=link("tcp"),
    )

    result = manager.refresh()

    assert result["status"] == "proxy_error"
    assert result["proxy_error_stage"] == "proxy_protocol"
    assert result["fallback_from_proxy"] is False
    assert direct_calls == []
    assert manager.settings_get()["route_mode"] == "direct"
    assert manager.settings_get()["fallback_active"] is True
    assert manager.settings_get()["proxy"]["scheme"] == "vless"


def test_latency_unit_and_installer_are_disabled_by_default():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy" / "sota-xray-latency.service").read_text()
    installer = (root / "install.sh").read_text()
    assert "User=sotalatency" in unit
    assert "Group=sotalatency" in unit
    assert "Restart=no" in unit
    assert "ProtectSystem=strict" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "useradd --system --no-create-home --shell /usr/sbin/nologin sotalatency" in installer
    assert "deploy/sota-xray-latency.service" in installer
    assert "The latency unit is installed disabled" in installer
    assert "systemctl enable sota-xray-latency" not in installer
    assert "systemctl start sota-xray-latency" not in installer


def test_vless_sidecar_start_failure_runs_one_direct_fallback(tmp_path):
    manager, node_id = manager_with_targets(tmp_path, enabled=True)

    class FailingSidecar(FakeSidecar):
        def ensure_running(self):
            raise HelperError("deployment_failed")

    manager.settings_store.sidecar = FailingSidecar()
    manager.settings_set(
        enabled=True,
        proxy_url=link("tcp"),
    )

    result = manager.refresh()

    assert result["status"] == "success"
    assert result["fallback_from_proxy"] is True
    assert result["tested"] == 1
    assert manager.catalog("generation-1")[node_id]["last_success_ms"] == 25
    assert manager.settings_get()["route_mode"] == "direct"
    assert manager.settings_get()["proxy"]["scheme"] == "vless"
    assert manager.settings_get()["fallback_active"] is True
