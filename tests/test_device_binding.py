import copy
import json

from sota_3xui_gateway.helper_devices import proxy_port_for_group
from sota_3xui_gateway.helper_groups import node_index
from tests.test_helper_api import helper_setup, request


def provision(helper, group_id="group-4"):
    path = helper.state_root / "helper" / "devices" / group_id / "metadata.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "device_id": group_id,
        "provisioned": True,
        "connected": True,
        "proxy": f"127.0.0.1:{proxy_port_for_group(group_id)}",
    }), encoding="utf-8")


def test_device_bind_proxy_preserves_actual_route_other_groups_and_clients(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    provision(helper)
    original = copy.deepcopy(api.xray_template)
    original_inbounds = copy.deepcopy(api.inbounds)

    result = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4",
        "proxy_port": 2080,
        "device_id": "group-4",
        "country_id": "DE",
        "confirm": True,
        "operation_id": "bind-group4-local-v1",
    }))

    assert result["ok"] is True
    assert result["result"] == {
        "binding": {
            "device_id": "group-4",
            "group_id": "group-4",
            "country_id": "DE",
            "proxy": {"listen": "127.0.0.1", "port": 2080},
        },
        "changed": True,
        "backup_id": "backup-1",
    }
    template = api.template_update_calls[-1][0]
    bound = next(item for item in template["outbounds"] if item["tag"] == "sota-group-4-xray")
    assert bound["settings"]["servers"][0] == {
        "address": "127.0.0.1",
        "port": 2080,
        "users": [],
    }
    assert bound["settings"]["sockopt"] == {"domainStrategy": "UseIPv4"}
    for group in helper._layout("generation-1"):
        if group["group_id"] == "group-4":
            assert group["auto_select"] is False
            assert group["manual_override"] is True
    for outbound in original["outbounds"]:
        if outbound["tag"] != "sota-group-4-xray":
            assert outbound in template["outbounds"]
    assert template["routing"] == original["routing"]
    assert api.inbounds == original_inbounds
    assert deployment.restarts == []
    manifest = helper.device_proxies.path.read_text(encoding="utf-8")
    assert "hwid" not in manifest.lower()
    assert "hwid" not in json.dumps(result).lower()
    status = helper.handle(request("system.status"))
    assert status["result"]["device_binding"] == [result["result"]["binding"]]
    catalog = helper.handle(request("upstream.catalog"))
    assert catalog["result"]["device_binding"] == [result["result"]["binding"]]
    assert "hwid" not in json.dumps(status).lower()
    assert "hwid" not in json.dumps(catalog).lower()

    group = next(group for group in helper._layout("generation-1") if group["group_id"] == "group-4")
    other_node = next(node for node in group["node_ids"] if node != group["selected_node_id"])
    other_country = node_index(helper._snapshots("generation-1"))[other_node]["country_id"]
    rejected = helper.handle(request("selection.set", {
        "group_id": "group-4",
        "country_id": other_country,
        "node_id": other_node,
        "expected_active_id": "generation-1",
    }))
    assert rejected["error"]["code"] == "conflict"
    assert api.xray_template == template
    assert deployment.restarts == []

    enabled = helper.handle(request("group.auto_enable_all", {
        "expected_active_id": "generation-1",
    }))
    assert enabled["ok"] is True, enabled
    bound = next(group for group in helper._layout("generation-1") if group["group_id"] == "group-4")
    assert bound["auto_select"] is False
    assert bound["manual_override"] is True
    assert api.xray_template == template
    assert deployment.restarts == []

    noop = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4",
        "proxy_port": 2080,
        "device_id": "group-4",
        "country_id": "DE",
        "confirm": True,
    }))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None

    actual_bound = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-4-xray"
    )
    actual_bound["settings"].pop("sockopt")
    repaired = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4",
        "proxy_port": 2080,
        "device_id": "group-4",
        "country_id": "DE",
        "confirm": True,
    }))
    assert repaired["result"]["changed"] is True
    restored = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-4-xray"
    )
    assert restored["settings"]["sockopt"] == {"domainStrategy": "UseIPv4"}


def test_device_bind_requires_provisioned_metadata_and_static_failure_recovers(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    original = copy.deepcopy(api.xray_template)

    missing = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4", "proxy_port": 2080, "device_id": "group-4",
        "country_id": "DE", "confirm": True,
    }))
    assert missing["error"]["code"] == "conflict"
    assert backups.created == []

    provision(helper)
    helper.xray_test_runner = lambda arguments: (_ for _ in ()).throw(RuntimeError("fake invalid"))
    failed = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4", "proxy_port": 2080, "device_id": "group-4",
        "country_id": "DE", "confirm": True,
    }))
    assert failed["error"]["code"] == "xui_error"
    assert api.xray_template == original
    assert helper.device_proxies.current() is None
    assert not any(group["manual_override"] for group in helper._layout("generation-1"))
    assert len(backups.created) == 1
    assert deployment.restarts == []


def test_device_bind_preserves_other_sockopt_fields(helper_setup):
    helper, _, _, api, *_ = helper_setup
    provision(helper)
    bound = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-4-xray"
    )
    bound["settings"]["sockopt"] = {
        "domainStrategy": "UseIP",
        "tcpKeepAliveInterval": 15,
    }

    result = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4",
        "proxy_port": 2080,
        "device_id": "group-4",
        "country_id": "DE",
        "confirm": True,
    }))

    assert result["ok"] is True
    updated = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-4-xray"
    )
    assert updated["settings"]["sockopt"] == {
        "domainStrategy": "UseIPv4",
        "tcpKeepAliveInterval": 15,
    }


def test_fleet_bindings_have_independent_ports_and_no_duplicate_routes(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    ports = {
        "group-4": 2080,
        "group-1": 2081,
        "group-2": 2082,
        "group-3": 2083,
        "group-5": 2084,
    }
    original_inbounds = copy.deepcopy(api.inbounds)
    for group_id, port in ports.items():
        provision(helper, group_id)
        before = copy.deepcopy(api.xray_template)
        result = helper.handle(request("device.bind_proxy", {
            "group_id": group_id,
            "proxy_port": port,
            "device_id": group_id,
            "country_id": "DE",
            "confirm": True,
        }))
        assert result["ok"] is True
        template = api.xray_template
        for outbound in template["outbounds"]:
            if outbound["tag"] == f"sota-{group_id}-xray":
                assert outbound["settings"]["servers"][0]["port"] == port
                assert outbound["settings"]["sockopt"]["domainStrategy"] == "UseIPv4"
            else:
                previous = next(
                    item for item in before["outbounds"]
                    if item["tag"] == outbound["tag"]
                )
                assert outbound == previous
        assert api.inbounds == original_inbounds
        bound = next(group for group in helper._layout("generation-1") if group["group_id"] == group_id)
        assert bound["auto_select"] is False
        assert bound["manual_override"] is True

    bindings = helper.device_proxies.all()
    assert len(bindings) == 5
    assert len({binding["group_id"] for binding in bindings}) == 5
    assert len({binding["proxy_port"] for binding in bindings}) == 5
    status = helper.handle(request("system.status"))
    assert len(status["result"]["device_binding"]) == 5
    assert "hwid" not in json.dumps(status).lower()
    assert len(backups.created) == 5
    assert "x-ui" not in deployment.restarts

    mismatch = helper.handle(request("device.bind_proxy", {
        "group_id": "group-1", "proxy_port": 2080, "device_id": "group-1",
        "country_id": "DE", "confirm": True,
    }))
    assert mismatch["error"]["code"] == "invalid_request"
    assert len(backups.created) == 5
    assert len(helper.device_proxies.all()) == 5


def test_legacy_group4_manifest_is_reused_without_duplicate(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    provision(helper)
    binding = {
        "device_id": "group-4",
        "group_id": "group-4",
        "country_id": "DE",
        "listen": "127.0.0.1",
        "proxy_port": 2080,
    }
    helper.device_proxies.path.write_text(json.dumps({
        "schema_version": 1,
        "binding": binding,
    }), encoding="utf-8")
    bound = next(
        item for item in api.xray_template["outbounds"]
        if item["tag"] == "sota-group-4-xray"
    )
    bound["settings"]["servers"][0]["address"] = "127.0.0.1"
    bound["settings"]["servers"][0]["port"] = 2080
    bound["settings"]["sockopt"] = {"domainStrategy": "UseIPv4"}
    layout = helper._layout("generation-1")
    group = next(group for group in layout if group["group_id"] == "group-4")
    group["auto_select"] = False
    group["manual_override"] = True
    helper.group_layouts.save(
        "generation-1", helper._snapshots("generation-1"), layout
    )

    result = helper.handle(request("device.bind_proxy", {
        "group_id": "group-4", "proxy_port": 2080, "device_id": "group-4",
        "country_id": "DE", "confirm": True,
    }))

    assert result["result"]["changed"] is False
    assert helper.device_proxies.all() == [binding]
    assert backups.created == []
