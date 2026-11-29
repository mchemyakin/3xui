import copy
import json
import shutil
import subprocess

import pytest

from sota_3xui_gateway.helper_api import CUSTOM_XRAY_SERVICE, RootDeploymentAdapter
from sota_3xui_gateway.helper_custom import custom_vless_to_xray, parse_custom_vless
from sota_3xui_gateway.helper_groups import node_index
from sota_3xui_gateway.helper_sanitize import HelperError
from tests.test_helper_api import SING_BOX_SERVICE, helper_setup, request
from tests.test_quarantine import put_cache, stable_documents_with_new_node


UUID = "00000000-0000-4000-8000-000000000001"


def link(transport="tcp", host="192.0.2.10", fragment="Custom%20Node%7CLV"):
    common = (
        f"vless://{UUID}@{host}:443?security=reality"
        "&sni=example.test&pbk=fake-public-key&sid=abcd&fp=chrome"
    )
    if transport == "tcp":
        return common + "&type=tcp&flow=xtls-rprx-vision#" + fragment
    if transport == "xhttp":
        return common + "&type=xhttp&host=cdn.example.test&path=%2Fws&mode=auto#" + fragment
    if transport == "grpc":
        return common + "&type=grpc&serviceName=FakeService#" + fragment
    raise ValueError(transport)


def test_parse_and_render_three_transports_without_secret_dto():
    expected = {
        "tcp": ("tcpSettings", None),
        "xhttp": ("xhttpSettings", {"path": "/ws", "host": "cdn.example.test", "mode": "auto"}),
        "grpc": ("grpcSettings", {"serviceName": "FakeService"}),
    }
    for transport, (settings_name, settings_value) in expected.items():
        document = parse_custom_vless(link(transport))
        outbound = custom_vless_to_xray(document, f"custom-{transport}")
        assert document["transport"] == transport
        assert outbound["protocol"] == "vless"
        assert outbound["settings"]["vnext"][0]["users"][0]["id"] == UUID
        stream = outbound["streamSettings"]
        assert stream["security"] == "reality"
        assert stream["realitySettings"]["publicKey"] == "fake-public-key"
        assert stream["realitySettings"]["shortId"] == "abcd"
        if transport == "tcp":
            assert stream["network"] == "tcp"
        else:
            assert stream["network"] == transport
            assert stream[settings_name] == settings_value


def test_custom_crud_duplicates_delete_guards_and_secret_sanitization(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    created = helper.handle(request("custom.import", {
        "vless": link("tcp"),
        "display_name": "My TCP",
        "operation_id": "custom-import-1",
    }))
    assert created["ok"] is True
    assert created["result"]["created"] is True
    node = created["result"]["node"]
    assert node == {
        "node_id": "custom-1",
        "custom": True,
        "display_name": "My TCP",
        "country_id": "LV",
        "transport": "tcp",
        "tag": "custom-node-1",
        "address": "192.0.2.10",
    }
    duplicate = helper.handle(request("custom.import", {"vless": link("tcp")}))
    assert duplicate["result"]["created"] is False
    assert duplicate["result"]["node"]["node_id"] == "custom-1"
    assert helper.handle(request("custom.import", {
        "vless": link("xhttp"), "display_name": "HTTP",
    }))["result"]["created"] is True
    assert helper.handle(request("custom.import", {
        "vless": link("grpc"), "display_name": "GRPC",
    }))["result"]["created"] is True

    listed = helper.handle(request("custom.list"))
    serialized = json.dumps(listed)
    assert listed["ok"] is True
    assert len(listed["result"]["upstreams"]) == 3
    for secret in (UUID, "fake-public-key", "abcd", "example.test", "vless://"):
        assert secret not in serialized
    assert len(api.add_calls) == 5
    assert backups.created == []
    operations = helper.operations.path.read_text(encoding="utf-8")
    assert "vless://" not in operations
    assert "fake-public-key" not in operations

    updated = helper.handle(request("custom.update", {
        "node_id": "custom-1", "display_name": "Renamed", "country_id": "DE",
    }))
    assert updated["result"]["node"]["display_name"] == "Renamed"
    assert updated["result"]["node"]["country_id"] == "DE"
    deleted = helper.handle(request("custom.delete", {"node_id": "custom-3"}))
    assert deleted["result"]["deleted"] is True
    assert helper.handle(request("custom.delete", {
        "node_id": "custom-3"
    }))["error"]["code"] == "not_found"


def import_three(helper):
    nodes = {}
    for index, transport in enumerate(("tcp", "xhttp", "grpc"), start=1):
        response = helper.handle(request("custom.import", {
            "vless": link(transport, host=f"192.0.2.{10 + index}"),
            "display_name": f"Custom {transport}",
        }))
        assert response["ok"] is True
        nodes[transport] = response["result"]["node"]["node_id"]
    return nodes


def test_group_create_and_custom_assignment_without_any_generation(helper_setup):
    helper, _, _, api, *_ = helper_setup
    api.inbounds = []
    helper.generations.pointer_path.unlink()
    for generation_id in ("generation-1", "generation-2"):
        shutil.rmtree(helper.generations.generations_root / generation_id)
    created_custom = helper.handle(request("custom.import", {"vless": link("tcp")}))
    assert created_custom["ok"] is True

    created = helper.handle(request("group.create", {"display_name": "Custom only"}))

    assert created["ok"] is True, created
    assert created["result"]["group"]["group_id"] == "group-6"
    assert helper.generations.active_id() == "pool-empty"
    assigned = helper.handle(request("group.update", {
        "group_id": "group-6",
        "node_ids": ["custom-1"],
        "expected_active_id": "pool-empty",
    }))
    assert assigned["ok"] is True, assigned
    assert assigned["result"]["group"]["selected_node_id"] == "custom-1"


def test_custom_sidecar_status_is_allowed_during_deployment(tmp_path):
    deployment = RootDeploymentAdapter(
        sing_box_config_path=tmp_path / "sing-box.json",
        custom_xray_config_path=tmp_path / "custom.json",
        temporary_root=tmp_path,
    )
    deployment._run = lambda arguments: subprocess.CompletedProcess(
        arguments, 0, stdout="active\n", stderr=""
    )

    assert deployment.status(CUSTOM_XRAY_SERVICE) == {
        "service": CUSTOM_XRAY_SERVICE, "active": True, "state": "active",
    }


def test_mixed_group_custom_selection_switch_and_return_to_sing_box(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    nodes = import_three(helper)
    layout = helper._layout("generation-1")
    sota = layout[0]["selected_node_id"]
    assigned = [*layout[0]["node_ids"], nodes["tcp"], nodes["xhttp"]]
    updated = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": assigned,
        "expected_active_id": "generation-1",
    }))
    assert updated["ok"] is True
    assert api.template_update_calls == []
    country = node_index(helper._snapshots("generation-1"))[sota]["country_id"]

    selected = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": nodes["tcp"],
        "expected_active_id": "generation-1",
    }))
    assert selected["ok"] is True
    template = api.template_update_calls[-1][0]
    group1 = next(item for item in template["outbounds"] if item["tag"] == "sota-group-1-xray")
    assert group1["settings"]["servers"][0]["port"] == 12201
    group2 = next(item for item in template["outbounds"] if item["tag"] == "sota-group-2-xray")
    assert group2["settings"]["servers"][0]["port"] == 12102
    sidecar = json.loads(deployment.custom_xray_config_path.read_text())
    assert sidecar["inbounds"][0]["port"] == 12201
    assert sidecar["outbounds"][0]["streamSettings"]["network"] == "tcp"
    assert deployment.restarts[-2:] == ["sota-xray-custom", SING_BOX_SERVICE]

    switched = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": nodes["xhttp"],
        "expected_active_id": "generation-1",
    }))
    assert switched["ok"] is True
    sidecar = json.loads(deployment.custom_xray_config_path.read_text())
    stream = sidecar["outbounds"][0]["streamSettings"]
    assert stream["network"] == "xhttp"
    assert stream["xhttpSettings"]["host"] == "cdn.example.test"
    assert sidecar["inbounds"][0]["port"] == 12201

    returned = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": country, "node_id": sota,
        "expected_active_id": "generation-1",
    }))
    assert returned["ok"] is True
    template = api.template_update_calls[-1][0]
    group1 = next(item for item in template["outbounds"] if item["tag"] == "sota-group-1-xray")
    assert group1["settings"]["servers"][0]["port"] == 12101
    assert deployment.restarts[-1] == SING_BOX_SERVICE
    assert len(api.add_calls) == 5
    assert len(backups.created) == 4


def test_grpc_custom_sidecar_and_failure_rollback(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    nodes = import_three(helper)
    layout = helper._layout("generation-1")
    assigned = [*layout[0]["node_ids"], nodes["grpc"]]
    helper.handle(request("group.update", {
        "group_id": "group-1", "node_ids": assigned,
        "expected_active_id": "generation-1",
    }))
    original_template = copy.deepcopy(api.xray_template)
    original_sing_box = deployment.read_sing_box()
    original_custom = deployment.read_custom_xray()
    deployment.fail_verifies = 1

    failed = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": nodes["grpc"],
        "expected_active_id": "generation-1",
    }))

    assert failed["error"]["code"] == "deployment_failed"
    assert api.xray_template == original_template
    assert deployment.read_sing_box() == original_sing_box
    assert deployment.read_custom_xray() == original_custom
    assert helper._layout("generation-1")[0]["selected_node_id"] != nodes["grpc"]
    assert len(backups.created) == 2

    deployment.fail_verifies = 0
    selected = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": nodes["grpc"],
        "expected_active_id": "generation-1",
    }))
    assert selected["ok"] is True
    sidecar = json.loads(deployment.custom_xray_config_path.read_text())
    assert sidecar["outbounds"][0]["streamSettings"]["grpcSettings"] == {
        "serviceName": "FakeService"
    }


def test_custom_latency_auto_quarantine_and_generation_preservation(helper_setup, tmp_path):
    helper, deployment, _, api, *_ = helper_setup
    nodes = import_three(helper)
    layout = helper._layout("generation-1")
    sota = layout[0]["selected_node_id"]
    helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [sota, nodes["tcp"]],
        "auto_select": True,
        "expected_active_id": "generation-1",
    }))
    helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": nodes["tcp"],
        "expected_active_id": "generation-1",
    }))
    helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [sota, nodes["tcp"]],
        "auto_select": True,
        "expected_active_id": "generation-1",
    }))
    targets = helper.latency.custom_targets()
    assert targets[nodes["tcp"]]["address"] == "192.0.2.11"
    assert "vless" not in json.dumps(targets)

    put_cache(helper, {nodes["tcp"]: 500, sota: 200})
    helper._auto_evaluate("generation-1")
    helper._auto_evaluate("generation-1")

    assert helper._layout("generation-1")[0]["selected_node_id"] == sota
    assert helper._quarantine("generation-1")[nodes["tcp"]]["enabled"] is False
    template = api.template_update_calls[-1][0]
    group1 = next(item for item in template["outbounds"] if item["tag"] == "sota-group-1-xray")
    assert group1["settings"]["servers"][0]["port"] == 12101

    records, outbounds = stable_documents_with_new_node(tmp_path)
    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": outbounds,
        "generation_id": "custom-import-generation",
    }))
    assert imported["ok"] is True
    assert imported["result"]["counts"]["vless"] == 21
    catalog = helper._generation_layout_catalog("custom-import-generation")
    group1 = next(group for group in catalog["groups"] if group["group_id"] == "group-1")
    assert nodes["tcp"] in group1["node_ids"]
    custom_server = next(
        server for country in group1["countries"] for server in country["servers"]
        if server["node_id"] == nodes["tcp"]
    )
    assert custom_server["custom"] is True
    assert custom_server["transport"] == "tcp"
    assert custom_server["disabled"] is True

    assert helper.handle(request("custom.delete", {
        "node_id": nodes["tcp"]
    }))["error"]["code"] == "conflict"
    assert helper.handle(request("custom.delete", {
        "node_id": nodes["grpc"]
    }))["ok"] is True


def test_custom_nodes_join_latency_full_pass(helper_setup):
    helper = helper_setup[0]
    nodes = import_three(helper)
    calls = []
    helper.latency.connector = lambda address, port, timeout: calls.append((address, port)) or 25.0
    helper.latency.vpn_connected = lambda: False

    result = helper.handle(request("latency.refresh", {"confirm": True}))

    assert result["ok"] is True
    assert result["result"]["tested"] == 3
    assert result["result"]["succeeded"] == 3
    assert {address for address, _ in calls} == {"192.0.2.11", "192.0.2.12", "192.0.2.13"}
    listed = helper.handle(request("custom.list"))
    assert {entry["ms"] for entry in listed["result"]["upstreams"]} == {25}
    assert {entry["address"] for entry in listed["result"]["upstreams"]} == {
        "192.0.2.11", "192.0.2.12", "192.0.2.13"
    }


def test_custom_sidecar_unit_is_hardened_and_never_restarts():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy" / "sota-xray-custom.service").read_text(encoding="utf-8")
    assert "User=sotagateway" in unit
    assert "Group=sotagateway" in unit
    assert "Restart=no" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "ProtectSystem=strict" in unit
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK" in unit
    assert "urltest" not in unit.lower()


@pytest.mark.parametrize("value", [
    "vless://not-a-uuid@192.0.2.1:443?type=tcp&security=reality&sni=x&pbk=x&sid=x&fp=chrome",
    "vless://00000000-0000-4000-8000-000000000001@192.0.2.1:443?type=ws&security=reality&sni=x&pbk=x&sid=x&fp=chrome",
    "vless://00000000-0000-4000-8000-000000000001@192.0.2.1:443?type=xhttp&security=reality&sni=x&pbk=x&sid=x&fp=chrome",
    "vless://00000000-0000-4000-8000-000000000001@192.0.2.1:443?type=grpc&security=reality&sni=x&pbk=x&sid=x&fp=chrome",
])
def test_custom_vless_rejects_invalid_or_unsupported_links(value):
    with pytest.raises(HelperError) as error:
        parse_custom_vless(value)
    assert value not in str(error.value)
