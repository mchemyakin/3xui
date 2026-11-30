import json
import subprocess
from types import SimpleNamespace

from tests.test_helper_api import helper_setup, request
from sota_3xui_gateway.xui import managed_group_for_remark
from sota_3xui_gateway.helper_device_lifecycle import DeviceLifecycleManager


def test_default_device_runner_accepts_env(tmp_path, monkeypatch):
    seen = {}
    def run(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    manager = DeviceLifecycleManager(
        tmp_path, tmp_path,
        backup=lambda: {"backup_id": "test"}, backup_state=lambda _: None,
    )
    manager._run(["true"], env={"SOTA_DEVICE_ID": "group-6"})
    assert seen["env"] == {"SOTA_DEVICE_ID": "group-6"}


def test_dynamic_managed_remark_is_accepted():
    assert managed_group_for_remark("sota-3xui-group-6") == "group-6"
    assert managed_group_for_remark("sota-3xui-group-6-client") is None


class FakeDeviceRunner:
    def __init__(self):
        self.calls = []
        self.connected = False
        self.running = False
        self.authenticated = False
        self.fail_proxy = False

    def __call__(self, arguments, input_text=None, env=None):
        self.calls.append((arguments, env, input_text))
        action = arguments[1] if len(arguments) > 1 else "provision"
        if action in {"provision", "provision.sh"}:
            return SimpleNamespace(returncode=0, stdout="device=group-6\nstate=ready\nmachine_id=present\n", stderr="")
        if action == "create.sh":
            return SimpleNamespace(returncode=0, stdout="container=created_or_present\n", stderr="")
        if action == "start":
            self.running = True
            return SimpleNamespace(returncode=0, stdout="action=start_complete\n", stderr="")
        if action == "stop":
            self.running = False
            return SimpleNamespace(returncode=0, stdout="action=stop_complete\n", stderr="")
        if action == "login":
            self.authenticated = True
            return SimpleNamespace(returncode=0, stdout="login=authenticated\n", stderr="")
        if action == "connect":
            self.connected = True
            proxy = "127.0.0.1:2080" if self.fail_proxy else "127.0.0.1:2085"
            return SimpleNamespace(
                returncode=0,
                stdout=f"connected=true\nserver=Finland\nproxy={proxy}\n",
                stderr="",
            )
        if action == "disconnect":
            self.connected = False
            return SimpleNamespace(returncode=0, stdout="connected=false\n", stderr="")
        if action == "remove":
            self.running = False
            self.connected = False
            return SimpleNamespace(returncode=0, stdout="action=remove_complete\n", stderr="")
        if action == "check":
            return SimpleNamespace(
                returncode=0,
                stdout="check_ok=true\nhttp_status=204\nlatency_ms=42\nstage=ok\n",
                stderr="",
            )
        if action == "status":
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    f"running={'true' if self.running else 'false'}\n"
                    f"login={'authenticated' if self.authenticated else 'unauthenticated'}\n"
                    f"connected={'true' if self.connected else 'false'}\n"
                    "proxy=127.0.0.1:2085\nserver=Finland\n"
                    "last_ok=true\nlast_http_status=204\nlast_latency_ms=42\nlast_stage=ok\n"
                ),
                stderr="",
            )
        raise AssertionError(action)


def test_login_starts_created_device_without_auto_connect(helper_setup):
    helper, _, _, _, *_ = helper_setup
    runner = FakeDeviceRunner()
    helper.device_lifecycle.runner = runner
    helper.device_lifecycle.state_root = helper.state_root / "device-state"
    created = helper.handle(request("group.create", {
        "display_name": "Custom EU", "create_device": True, "country_id": "DE",
    }))
    assert created["ok"] is True
    assert runner.running is False
    runner.calls.clear()

    logged_in = helper.handle(request("device.login", {"group_id": "group-6"}))

    assert logged_in["ok"] is True, logged_in
    assert logged_in["result"]["device"]["running"] is True
    assert logged_in["result"]["device"]["authenticated"] is True
    assert logged_in["result"]["device"]["connected"] is False
    actions = [call[0][1] for call in runner.calls if len(call[0]) > 1]
    assert actions == ["status", "start", "login", "status"]
    assert not any(action == "connect" for action in actions)


def test_dynamic_provision_start_login_connect_bind_and_check(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    runner = FakeDeviceRunner()
    helper.device_lifecycle.runner = runner
    helper.device_lifecycle.state_root = helper.state_root / "device-state"
    secret = "fake-device-secret"

    created = helper.handle(request("group.create", {
        "display_name": "Custom EU",
        "create_device": True,
        "country_id": "DE",
    }))
    assert created["ok"] is True, created
    assert created["result"]["device"]["device_id"] == "group-6"
    assert [call[0][0].endswith("provision.sh") for call in runner.calls[:2]] == [True, False]

    provisioned = helper.handle(request("device.provision", {
        "group_id": "group-6", "country_id": "DE", "access_key": secret,
        "operation_id": "device-provision-6",
    }))
    assert provisioned["result"]["changed"] is False
    assert secret not in json.dumps(provisioned)
    operations = helper.operations.path.read_text(encoding="utf-8")
    assert secret not in operations
    secret_path = helper.device_lifecycle.state_root / "group-6" / "secrets" / "access-key"
    assert secret_path.read_text() == secret

    started = helper.handle(request("device.start", {"group_id": "group-6"}))
    assert started["result"]["device"]["running"] is True
    assert runner.calls[-2][0][1] == "start"
    assert not any((len(call[0]) > 1 and call[0][1] == "login") for call in runner.calls)

    logged_in = helper.handle(request("device.login", {"group_id": "group-6"}))
    assert logged_in["result"]["device"]["authenticated"] is True
    assert secret not in json.dumps(logged_in)
    connected = helper.handle(request("device.connect", {
        "group_id": "group-6", "server": "Finland", "confirm": True,
    }))
    assert connected["result"]["device"]["connected"] is True
    assert sum((len(call[0]) > 1 and call[0][1] == "connect") for call in runner.calls) == 1

    bound = helper.handle(request("device.bind_proxy", {
        "group_id": "group-6",
        "proxy_port": 2085,
        "device_id": "group-6",
        "country_id": "DE",
        "confirm": True,
    }))
    assert bound["ok"] is True
    outbound = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-6-xray"
    )
    assert outbound["settings"]["servers"][0]["port"] == 2085
    assert outbound["settings"]["sockopt"]["domainStrategy"] == "UseIPv4"
    assert outbound["settings"]["servers"][0]["address"] == "127.0.0.1"
    group = next(group for group in helper._layout("generation-1") if group["group_id"] == "group-6")
    assert group["auto_select"] is False
    assert group["manual_override"] is True

    checked = helper.handle(request("device.check", {"group_id": "group-6"}))
    assert checked["result"] == {
        "device_id": "group-6",
        "ok": True,
        "http_status": "204",
        "latency_ms": "42",
        "stage": "ok",
    }
    assert sum((len(call[0]) > 1 and call[0][1] == "check") for call in runner.calls) == 1
    listed = helper.handle(request("device.list"))
    assert "fake-device-secret" not in json.dumps(listed)
    assert "hwid" not in json.dumps(listed).lower()
    assert listed["ok"] is True, listed
    assert listed["result"]["devices"][0]["last_check"]["stage"] == "ok"

    disconnected = helper.handle(request("device.disconnect", {"group_id": "group-6"}))
    assert disconnected["result"]["device"]["connected"] is False
    stopped = helper.handle(request("device.stop", {"group_id": "group-6"}))
    assert stopped["result"]["device"]["running"] is False
    assert (helper.device_lifecycle.state_root / "group-6" / "secrets" / "access-key").exists()


def test_group_create_tolerates_panel_builtin_api_rule(helper_setup):
    helper, _, _, api, *_ = helper_setup
    original_update = api.update_xray_template

    def update_with_builtin_rule(template, test_url):
        original_update(template, test_url)
        api.xray_template["routing"]["rules"].insert(0, {
            "type": "field", "inboundTag": ["api"], "outboundTag": "api",
        })

    api.update_xray_template = update_with_builtin_rule
    created = helper.handle(request("group.create", {
        "display_name": "Custom EU", "create_device": False, "country_id": "RO",
    }))
    assert created["ok"] is True, created


def test_connect_port_mismatch_does_not_write_connected_metadata(helper_setup):
    helper, deployment, _, api, *_ = helper_setup
    runner = FakeDeviceRunner()
    runner.fail_proxy = True
    helper.device_lifecycle.runner = runner
    helper.device_lifecycle.state_root = helper.state_root / "device-state"
    created = helper.handle(request("group.create", {
        "display_name": "Custom EU", "create_device": True,
    }))
    assert created["ok"] is True
    helper.handle(request("device.start", {"group_id": "group-6"}))
    helper.handle(request("device.login", {"group_id": "group-6"}))

    failed = helper.handle(request("device.connect", {
        "group_id": "group-6", "server": "Finland", "confirm": True,
    }))

    assert failed["error"]["code"] == "xui_error"
    metadata = helper.device_lifecycle._metadata("group-6")
    assert metadata.get("connected") is False
    assert not any(
        item["tag"] == "sota-group-6-xray"
        and item["settings"]["servers"][0]["port"] == 2085
        for item in api.xray_template["outbounds"]
    )
    assert deployment.restarts == []


def test_group_delete_removes_inbound_xray_layout_and_device(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    runner = FakeDeviceRunner()
    helper.device_lifecycle.runner = runner
    helper.device_lifecycle.state_root = helper.state_root / "device-state"

    created = helper.handle(request("group.create", {
        "display_name": "Custom EU",
        "create_device": True,
        "country_id": "DE",
    }))
    assert created["ok"] is True
    inbound = next(
        item for item in api.inbounds
        if managed_group_for_remark(item["remark"]) == "group-6"
    )
    config_before = json.loads(helper.xray_config_path.read_text())
    assert any(item["tag"] == "sota-group-6-xray" for item in config_before["outbounds"])
    assert any(
        rule.get("outboundTag") == "sota-group-6-xray"
        for rule in config_before["routing"]["rules"]
    )

    deleted = helper.handle(request("group.delete", {
        "group_id": "group-6",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))
    assert deleted["ok"] is True, deleted
    assert deleted["result"]["group_id"] == "group-6"
    assert deleted["result"]["device"]["deleted"] is True
    assert inbound["id"] in api.delete_calls
    assert not any(
        managed_group_for_remark(item.get("remark")) == "group-6"
        for item in api.inbounds
    )
    config_after = json.loads(helper.xray_config_path.read_text())
    assert not any(item["tag"] == "sota-group-6-xray" for item in config_after["outbounds"])
    assert not any(
        rule.get("outboundTag") == "sota-group-6-xray"
        for rule in config_after["routing"]["rules"]
    )
    layout = helper._layout("generation-1")
    assert not any(group["group_id"] == "group-6" for group in layout)
    assert not (helper.device_lifecycle.state_root / "group-6").exists()
    assert helper.device_proxies.binding_for("group-6") is None
    assert any(len(call[0]) > 1 and call[0][1] == "remove" for call in runner.calls)

    missing = helper.handle(request("group.delete", {
        "group_id": "group-6",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))
    assert missing["error"]["code"] == "not_found"
