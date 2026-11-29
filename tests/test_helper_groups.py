import copy
import json
import time

import pytest

from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.helper_api import HelperAPI
from sota_3xui_gateway.helper_groups import evaluate_auto, node_index
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.state import GenerationStore, _atomic_write, _json_bytes
from sota_3xui_gateway.xui import XuiStateStore
from tests.conftest import make_snapshots, write_sotaexport
from tests.test_helper_api import (
    SING_BOX_SERVICE,
    FakeApi,
    FakeBackups,
    FakeDeployment,
    FakeLatencySidecar,
    helper_setup,
    request,
)
from tests.test_xui import FakeKeyRunner, apply_with_fakes, fake_connection, write_config


def test_group_create_empty_inbound_ports_backup_and_client_preservation(helper_setup):
    helper, deployment, backups, api, override_path, poland_config = helper_setup
    protected = [
        helper.xui_state.path,
        helper.xui_state.root / "subscriptions.json",
    ]
    before = {path: path.read_bytes() for path in protected}
    original_inbounds = copy.deepcopy(api.inbounds)
    original_config = json.loads(helper.xray_config_path.read_text())
    xray_tests = []
    helper.xray_test_runner = lambda arguments: xray_tests.append(arguments) or ""

    created = helper.handle(request("group.create", {
        "display_name": "Custom upstream",
        "operation_id": "create-custom-group",
    }))

    assert created["ok"] is True
    group = created["result"]["group"]
    assert group["group_id"] == "group-6"
    assert group["display_name"] == "Custom upstream"
    assert group["listen"] == "127.0.0.1"
    assert group["port"] == 12106
    assert group["public_port"] == 18506
    assert group["node_ids"] == []
    assert group["selected_node_id"] is None
    assert group["auto_select"] is True
    assert created["result"]["backup_id"] == "backup-1"
    assert len(backups.created) == 1
    assert len(api.add_calls) == 6
    payload = api.add_calls[-1]
    settings = json.loads(payload["settings"])
    assert settings["clients"] == []
    assert "sota-3xui-group-6-client" not in json.dumps(payload)
    assert "subId" not in json.dumps(settings["clients"])
    assert "fake-private-key" not in json.dumps(created)
    assert "fake-public-key" not in json.dumps(created)
    assert len(xray_tests) == 1
    assert deployment.restarts == []

    updated_config = json.loads(helper.xray_config_path.read_text())
    outbound = next(
        item for item in updated_config["outbounds"]
        if item["tag"] == "sota-group-6-xray"
    )
    assert outbound["settings"]["servers"][0] == {
        "address": "127.0.0.1", "port": 12106, "users": [],
    }
    actual = next(item for item in api.inbounds if item["remark"] == "group-6")
    route = next(
        item for item in updated_config["routing"]["rules"]
        if item.get("outboundTag") == "sota-group-6-xray"
    )
    assert route["inboundTag"] == [actual["tag"]]
    assert json.loads(actual["settings"])["clients"] == []
    for previous in original_inbounds:
        current = next(item for item in api.inbounds if item["id"] == previous["id"])
        assert current == previous
    assert all(path.read_bytes() == content for path, content in before.items())
    for outbound in original_config["outbounds"]:
        assert outbound in updated_config["outbounds"]
    group3_outbound = next(
        item for item in updated_config["outbounds"]
        if item.get("tag") == "sota-group-3-xray"
    )
    assert group3_outbound["settings"]["servers"][0]["port"] == 12103
    assert not override_path.exists()
    assert not poland_config.exists()

    listed = helper.handle(request("group.list"))
    assert listed["ok"] is True
    assert any(item["group_id"] == "group-6" for item in listed["result"]["groups"])
    assert "reality" not in json.dumps(listed)
    assert "private_key" not in json.dumps(listed)


def test_group_create_accepts_panel_stripping_empty_fallbacks(helper_setup):
    helper, _, _, api, *_ = helper_setup
    original_add = api.add_inbound

    def strip_empty_fallbacks(inbound):
        inbound = copy.deepcopy(inbound)
        settings = json.loads(inbound["settings"])
        settings.pop("fallbacks", None)
        inbound["settings"] = json.dumps(settings)
        return original_add(inbound)

    api.add_inbound = strip_empty_fallbacks
    created = helper.handle(request("group.create", {"display_name": "Panel normalization"}))

    assert created["ok"] is True, created
    actual = next(item for item in api.inbounds if item["remark"] == "group-6")
    assert "fallbacks" not in json.loads(actual["settings"])


def test_group_create_skips_existing_public_port_and_rolls_back_failed_xray(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    foreign = {
        "id": 999,
        "tag": "foreign-18506",
        "remark": "foreign",
        "port": 18506,
        "protocol": "vless",
        "settings": '{"clients":[]}',
    }
    api.inbounds.append(foreign)

    created = helper.handle(request("group.create", {"display_name": "Ports"}))

    assert created["result"]["group"]["port"] == 12106
    assert created["result"]["group"]["public_port"] == 18507
    assert foreign in api.inbounds

    original_config = helper.xray_config_path.read_bytes()
    additions = len(api.add_calls)

    def fail_test(arguments):
        raise RuntimeError("fake invalid candidate")

    helper.xray_test_runner = fail_test
    failed = helper.handle(request("group.create", {"display_name": "Must roll back"}))
    assert failed["ok"] is False
    assert len(api.add_calls) == additions + 1
    assert not any(item.get("remark") == "group-7" for item in api.inbounds)
    assert helper.xray_config_path.read_bytes() == original_config
    assert all(
        group["group_id"] != "group-7"
        for group in helper.group_layouts.get(
            helper.generations.active_id(), helper._snapshots(helper.generations.active_id())
        )
    )
    assert len(backups.created) == 2


def test_group_sni_update_preserves_clients_and_changes_rendered_keys(helper_setup):
    helper, _, _, api, *_ = helper_setup
    helper.handle(request("broker.server.create", {"display_name": "External"}))
    created = helper.handle(request("broker.client.create", {
        "group_id": "group-1", "group_ids": ["group-1"], "display_name": "SNI client",
    }))
    assert created["ok"] is True
    before = next(item for item in api.inbounds if item["remark"] == "group-1")
    other = next(item for item in api.inbounds if item["remark"] == "group-2")

    updated = helper.handle(request("inbound.set_sni", {
        "group_id": "group-1", "sni": "example.com", "expected_active_id": "generation-1",
    }))

    assert updated["ok"] is True, updated
    assert updated["result"]["group"]["sni"] == "example.com"
    current = next(item for item in api.inbounds if item["remark"] == "group-1")
    stream = current["streamSettings"] if isinstance(current["streamSettings"], dict) else json.loads(current["streamSettings"])
    reality = stream["realitySettings"]
    assert reality["serverNames"] == ["example.com"]
    assert reality["dest"] == reality["target"] == "example.com:443"
    assert json.loads(current["settings"])["clients"] == json.loads(before["settings"])["clients"]
    assert next(item for item in api.inbounds if item["remark"] == "group-2") == other
    rendered = helper.handle(request("broker.render", {"client_id": "client-1", "format": "raw"}))
    assert "sni=example.com" in rendered["result"]["content"]
    assert "private_key" not in json.dumps(updated)
    rejected = helper.handle(request("inbound.set_sni", {
        "group_id": "group-1", "sni": "192.0.2.1", "expected_active_id": "generation-1",
    }))
    assert rejected["error"]["code"] == "invalid_request"


def test_static_group_delete_returns_nodes_and_preserves_other_inbounds(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    layout = helper._layout("generation-1")
    group = next(item for item in layout if item["group_id"] == "group-2")
    inbound = next(item for item in api.inbounds if item["remark"] == "group-2")
    other_inbounds = [
        copy.deepcopy(item) for item in api.inbounds if item["id"] != inbound["id"]
    ]

    deleted = helper.handle(request("group.delete", {
        "group_id": "group-2",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))

    assert deleted["ok"] is True, deleted
    assert deleted["result"]["group_id"] == "group-2"
    assert deleted["result"]["unassigned_node_ids"] == sorted(group["node_ids"])
    assert deleted["result"]["changed"] is True
    assert deleted["result"]["device"] is None
    assert inbound["id"] in api.delete_calls
    assert not any(item["remark"] == "group-2" for item in api.inbounds)
    assert [
        item for item in api.inbounds if item["id"] != inbound["id"]
    ] == other_inbounds
    assert not any(
        item["group_id"] == "group-2" for item in helper._layout("generation-1")
    )
    assert not any(
        item.get("tag") == "sota-group-2-xray"
        for item in api.xray_template["outbounds"]
    )
    assert not any(
        item.get("outboundTag") == "sota-group-2-xray"
        for item in api.xray_template["routing"]["rules"]
    )
    assert deployment.restarts == [SING_BOX_SERVICE]
    assert len(backups.created) == 1


def test_static_group_delete_failure_restores_exact_inbound_without_layout_reality(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    original_layout = copy.deepcopy(helper._layout("generation-1"))
    original_inbounds = copy.deepcopy(api.inbounds)
    original_inbound = next(item for item in original_inbounds if item["remark"] == "group-5")
    original_template = copy.deepcopy(api.xray_template)
    original_sing_box = deployment.read_sing_box()
    additions = len(api.add_calls)
    deployment.fail_verifies = 1

    failed = helper.handle(request("group.delete", {
        "group_id": "group-5",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))

    assert failed["ok"] is False
    assert failed["error"]["code"] == "xui_error"
    assert original_inbound["id"] in api.delete_calls
    assert len(api.add_calls) == additions + 1
    restore = api.add_calls[-1]
    assert "id" not in restore and "tag" not in restore
    assert restore["settings"] == original_inbound["settings"]
    assert restore["streamSettings"] == original_inbound["streamSettings"]
    assert json.loads(restore["settings"])["clients"]
    assert api.inbounds == original_inbounds
    assert api.xray_template == original_template
    assert deployment.read_sing_box() == original_sing_box
    assert helper._layout("generation-1") == original_layout
    assert len(backups.created) == 1


def test_staged_generation_delete_preserves_active_and_removes_layout(helper_setup):
    helper, _, _, api, *_ = helper_setup
    original = copy.deepcopy(api.inbounds)

    deleted = helper.handle(request("generation.delete", {
        "generation_id": "generation-2",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))

    assert deleted["ok"] is True, deleted
    assert deleted["result"]["active_generation_id"] == "generation-1"
    assert helper.generations.active_id() == "generation-1"
    assert not (helper.generations.generations_root / "generation-2").exists()
    assert api.inbounds == original


def test_active_generation_delete_removes_groups_inbounds_and_cached_snapshots(helper_setup):
    helper, _, _, api, *_ = helper_setup

    deleted = helper.handle(request("generation.delete", {
        "generation_id": "generation-1",
        "expected_active_id": "generation-1",
        "confirm": True,
    }))

    assert deleted["ok"] is True, deleted
    assert deleted["result"]["active_generation_id"] is None
    assert helper.generations.active_id() is None
    assert not (helper.generations.generations_root / "generation-1").exists()
    assert api.inbounds == []
    assert not any(
        item.get("tag", "").startswith("sota-group-")
        for item in api.xray_template["outbounds"]
    )
    assert not any(
        item.get("outboundTag", "").startswith("sota-group-")
        for item in api.xray_template["routing"]["rules"]
    )


def test_arbitrary_reassignment_no_duplicates_unassigned_and_edit_stability(helper_setup):
    helper, deployment, backups, api, override_path, poland_config = helper_setup
    nodes = helper._snapshots("generation-1")
    node_map = node_index(nodes)
    de_node = next(node_id for node_id, node in node_map.items() if node["country_id"] == "DE")
    lv_node = next(node_id for node_id, node in node_map.items() if node["country_id"] == "LV")
    original_layout = helper._layout("generation-1")
    group1 = next(group for group in original_layout if group["group_id"] == "group-1")
    group4 = next(group for group in original_layout if group["group_id"] == "group-4")

    updated = helper.handle(request("group.update", {
        "group_id": "group-1",
        "display_name": "Mixed countries",
        "node_ids": [de_node, lv_node],
        "auto_select": True,
        "expected_active_id": "generation-1",
    }))
    assert updated["ok"] is False  # DE is still assigned to group-4.

    removed = helper.handle(request("group.update", {
        "group_id": "group-4",
        "node_ids": [node_id for node_id in group4["node_ids"] if node_id != de_node],
        "expected_active_id": "generation-1",
    }))
    assert removed["ok"] is True
    moved = helper.handle(request("group.update", {
        "group_id": "group-1",
        "display_name": "Mixed countries",
        "node_ids": [de_node, lv_node],
        "auto_select": True,
        "expected_active_id": "generation-1",
    }))
    assert moved["ok"] is True
    result = moved["result"]
    assert result["group"]["display_name"] == "Mixed countries"
    assert result["group"]["node_ids"] == sorted([de_node, lv_node])
    assert result["group"]["auto_select"] is True
    assert result["group"]["port"] == group1["port"]
    assert result["group"]["public_port"] == group1["public_port"]
    assert lv_node in result["unassigned_node_ids"] or de_node not in result["unassigned_node_ids"]
    assert any(
        country["country_id"] == "DE"
        for group in helper.handle(request("group.list"))["result"]["groups"]
        if group["group_id"] == "group-1"
        for country in group["countries"]
    )

    duplicate = helper.handle(request("group.update", {
        "group_id": "group-2",
        "node_ids": [de_node],
        "expected_active_id": "generation-1",
    }))
    port_edit = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [de_node, lv_node],
        "port": 13000,
        "expected_active_id": "generation-1",
    }))
    assert duplicate["error"]["code"] == "invalid_request"
    assert port_edit["error"]["code"] == "invalid_request"
    assert not override_path.exists()
    assert not poland_config.exists()
    assert deployment.restarts == [SING_BOX_SERVICE, SING_BOX_SERVICE]
    assert len(backups.created) == 2
    assert len(api.add_calls) == 5


def test_import_preserves_custom_membership_and_new_nodes_are_unassigned(helper_setup, tmp_path):
    helper = helper_setup[0]
    layout = helper._layout("generation-1")
    group1 = next(group for group in layout if group["group_id"] == "group-1")
    selected = next(
        node_id for node_id in group1["node_ids"]
        if node_index(helper._snapshots("generation-1"))[node_id]["country_id"] == "LV"
    )
    changed = helper.handle(request("group.update", {
        "group_id": "group-1",
        "display_name": "Keep me",
        "node_ids": [selected],
        "expected_active_id": "generation-1",
    }))
    assert changed["ok"] is True

    export = tmp_path / "cache"
    snapshots = make_snapshots(revision="offline-r1")
    write_sotaexport(export, snapshots)
    records = json.loads((export / "connection-list.json").read_text())
    document = json.loads((export / "sing-box-outbounds.json").read_text())
    outbounds = document["outbounds"]
    for record, outbound in zip(records, outbounds, strict=True):
        record["gateways"] = [{"name": outbound["tag"], "address": record["listed_address"]}]
    new_node = copy.deepcopy(outbounds[0])
    new_node["tag"] = "brand-new-node"
    new_node["server"] = "192.0.2.250"
    new_record = copy.deepcopy(records[0])
    new_record["listed_address"] = "192.0.2.250"
    new_record["gateways"] = [{"name": "brand-new-node", "address": "192.0.2.250"}]
    records.append(new_record)
    outbounds.append(new_node)

    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": {"outbounds": outbounds},
        "generation_id": "with-new-node",
    }))

    assert imported["ok"] is True
    assert imported["result"]["unassigned_count"] >= 1
    catalog = helper._generation_layout_catalog("with-new-node")
    imported_group = next(group for group in catalog["groups"] if group["group_id"] == "group-1")
    assert imported_group["display_name"] == "Keep me"
    assert imported_group["node_ids"] == [selected]
    assert "brand-new-node" in {node["node_id"] for node in catalog["unassigned"]}
    assert next(
        node["address"] for node in catalog["unassigned"]
        if node["node_id"] == "brand-new-node"
    ) == "192.0.2.250"

    applied = helper.handle(request("generation.apply", {
        "generation_id": "with-new-node", "expected_active_id": "generation-1",
    }))
    assert applied["ok"] is True
    imported_layout = helper._layout("with-new-node")
    group2 = next(group for group in imported_layout if group["group_id"] == "group-2")
    reassigned = helper.handle(request("group.update", {
        "group_id": "group-2",
        "node_ids": [*group2["node_ids"], "brand-new-node"],
        "expected_active_id": "with-new-node",
    }))
    assert reassigned["ok"] is True
    final_layout = helper._layout("with-new-node")
    assert "brand-new-node" in next(
        group["node_ids"] for group in final_layout if group["group_id"] == "group-2"
    )
    assert selected in next(
        group["node_ids"] for group in final_layout if group["group_id"] == "group-1"
    )
    nodes = node_index(helper._snapshots("with-new-node"))
    assert nodes["brand-new-node"]["country_id"] == nodes[selected]["country_id"]


def auto_layout(helper):
    snapshots = helper._snapshots("generation-1")
    layout = helper.group_layouts.get("generation-1", snapshots)
    group = next(group for group in layout if group["group_id"] == "group-1")
    group["auto_select"] = True
    group["manual_override"] = False
    helper.group_layouts.save("generation-1", snapshots, layout)
    return group


def write_latency(helper, values):
    document = helper.latency._load()
    document["nodes"]["generation-1"] = {
        node_id: {
            "last_success_ms": value if isinstance(value, int) else None,
            "last_success_at": "2026-01-01T00:00:00Z" if isinstance(value, int) else None,
            "last_tested": "2026-01-01T00:00:00Z",
            "last_attempt_status": "success" if isinstance(value, int) else "error",
            "last_error": None if isinstance(value, int) else "tcp_connect_failed",
        }
        for node_id, value in values.items()
    }
    _atomic_write(helper.latency.cache_path, _json_bytes(document))


def test_auto_threshold_two_passes_candidate_cooldown_no_return_and_manual_override(helper_setup):
    helper = helper_setup[0]
    group = auto_layout(helper)
    current = group["selected_node_id"]
    candidates = [node_id for node_id in group["node_ids"] if node_id != current]
    first_candidate, second_candidate = candidates[:2]
    now = "2026-01-01T00:00:00Z"
    now_seconds = 1_767_225_600.0
    values = {current: 400, first_candidate: 250, second_candidate: 200}

    first, switches = evaluate_auto(
        helper._layout("generation-1"), write_latency_values(values), now=now, now_seconds=now_seconds
    )
    assert switches == []
    assert first[0]["bad_streak"] == 1
    second, switches = evaluate_auto(
        first, write_latency_values(values), now=now, now_seconds=now_seconds
    )
    assert len(switches) == 1
    selected_group = next(group for group in second if group["group_id"] == "group-1")
    assert selected_group["selected_node_id"] == second_candidate
    assert selected_group["previous_node_id"] == current
    assert selected_group["last_switch_reason"] == "current_bad_2_passes_latency_candidate"

    values = {current: 100, first_candidate: 150, second_candidate: 500}
    cooled, switches = evaluate_auto(
        second, write_latency_values(values), now=now, now_seconds=now_seconds + 100
    )
    assert switches == []
    assert next(group for group in cooled if group["group_id"] == "group-1")["selected_node_id"] == second_candidate

    later, switches = evaluate_auto(
        cooled, write_latency_values(values), now="2026-01-01T07:00:00Z",
        now_seconds=now_seconds + 7 * 3600,
    )
    assert len(switches) == 1
    switched = next(group for group in later if group["group_id"] == "group-1")
    assert switched["selected_node_id"] == first_candidate
    assert switched["selected_node_id"] != current

    switched["manual_override"] = True
    manual, switches = evaluate_auto(
        later, write_latency_values(values), now="2026-01-02T00:00:00Z",
        now_seconds=now_seconds + 24 * 3600,
    )
    assert switches == []
    assert manual == later


def write_latency_values(values):
    return {
        node_id: {
            "last_success_ms": value,
            "last_attempt_status": "success" if isinstance(value, int) else "error",
        }
        for node_id, value in values.items()
    }


def test_auto_deploys_after_two_cached_passes_and_failure_restores_config(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    now = [time.time()]
    helper.latency.clock = lambda: now[0]
    group = auto_layout(helper)
    current = group["selected_node_id"]
    candidate = next(node_id for node_id in group["node_ids"] if node_id != current)
    values = {current: 500, candidate: 200}
    write_latency(helper, values)

    first = helper._auto_evaluate("generation-1")
    assert first["switches"] == []
    assert deployment.restarts == [] and backups.created == []
    second = helper._auto_evaluate("generation-1")
    assert second["switches"][0]["to_node_id"] == candidate
    assert deployment.restarts == [SING_BOX_SERVICE]
    assert len(backups.created) == 1
    assert helper._layout("generation-1")[0]["selected_node_id"] == candidate

    now[0] += 7 * 3600
    helper2_group = auto_layout(helper)
    current2 = helper2_group["selected_node_id"]
    other = next(
        node_id for node_id in helper2_group["node_ids"]
        if node_id not in {current2, helper2_group["previous_node_id"]}
    )
    values = {current2: 500, other: 200}
    write_latency(helper, values)
    helper._auto_evaluate("generation-1")
    original_config = deployment.read_sing_box()
    original_layout = helper._layout("generation-1")
    deployment.fail_verifies = 1
    with pytest.raises(HelperError) as error:
        helper._auto_evaluate("generation-1")
    assert error.value.code == "deployment_failed"
    assert deployment.read_sing_box() == original_config
    assert helper._layout("generation-1") == original_layout
    assert deployment.restarts[-2:] == [SING_BOX_SERVICE, SING_BOX_SERVICE]


def test_manual_selection_disables_auto_until_explicitly_reenabled(helper_setup):
    helper = helper_setup[0]
    group = auto_layout(helper)
    current = group["selected_node_id"]
    node_id = next(item for item in group["node_ids"] if item != current)
    nodes = node_index(helper._snapshots("generation-1"))

    selected = helper.handle(request("selection.set", {
        "group_id": "group-1",
        "country_id": nodes[node_id]["country_id"],
        "node_id": node_id,
        "expected_active_id": "generation-1",
    }))

    assert selected["ok"] is True
    manual = next(group for group in helper._layout("generation-1") if group["group_id"] == "group-1")
    assert manual["auto_select"] is False
    assert manual["manual_override"] is True
    remaining = [item for item in manual["node_ids"]]
    enabled = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": remaining,
        "auto_select": True,
        "expected_active_id": "generation-1",
    }))
    assert enabled["ok"] is True
    assert enabled["result"]["group"]["auto_select"] is True
    assert enabled["result"]["group"]["auto"]["manual_override"] is False


def test_auto_error_also_requires_two_consecutive_passes(helper_setup):
    helper = helper_setup[0]
    group = auto_layout(helper)
    current = group["selected_node_id"]
    candidate = next(node_id for node_id in group["node_ids"] if node_id != current)
    cached = write_latency_values({current: None, candidate: 200})
    now = "2026-01-01T00:00:00Z"

    first, switches = evaluate_auto(
        helper._layout("generation-1"), cached, now=now, now_seconds=1_767_225_600.0
    )
    assert switches == []
    second, switches = evaluate_auto(
        first, cached, now=now, now_seconds=1_767_225_600.0
    )
    assert len(switches) == 1
    assert switches[0]["to_node_id"] == candidate
    assert next(group for group in second if group["group_id"] == "group-1")["bad_streak"] == 0


def test_auto_enable_all_persists_only_flags_without_restart_and_is_idempotent(helper_setup):
    helper, deployment, backups, api, override_path, poland_config = helper_setup
    initial_layout = helper._layout("generation-1")
    initial_layout[0]["manual_override"] = True
    helper.group_layouts.save("generation-1", helper._snapshots("generation-1"), initial_layout)
    layout_before = helper._layout("generation-1")
    sing_box_before = deployment.read_sing_box()
    xray_before = helper.xray_config_path.read_bytes()
    core_before = helper.xui_state.path.read_bytes()
    poland_before = (override_path.exists(), poland_config.exists())
    assert poland_before == (False, False)
    checks_before = len(deployment.checks)

    enabled = helper.handle(request("group.auto_enable_all", {
        "expected_active_id": "generation-1",
        "operation_id": "enable-all-auto-v1",
    }))

    assert enabled["ok"] is True
    assert enabled["result"] == {
        "active_generation_id": "generation-1",
        "group_ids": ["group-1", "group-2", "group-3", "group-4", "group-5"],
        "changed": True,
        "backup_id": "backup-1",
    }
    layout_after = helper._layout("generation-1")
    assert all(group["auto_select"] for group in layout_after)
    assert all(not group["manual_override"] for group in layout_after)
    for before, after in zip(layout_before, layout_after, strict=True):
        for key in ("group_id", "display_name", "listen", "port", "public_port", "node_ids", "selected_node_id"):
            assert after[key] == before[key]
    assert deployment.read_sing_box() == sing_box_before
    assert helper.xray_config_path.read_bytes() == xray_before
    assert helper.xui_state.path.read_bytes() == core_before
    assert (override_path.exists(), poland_config.exists()) == poland_before
    assert deployment.restarts == []
    assert len(deployment.checks) == checks_before
    assert len(api.add_calls) == 5
    assert len(backups.created) == 1
    assert "private" not in json.dumps(enabled)
    assert "192.0.2." not in json.dumps(enabled)

    replay = helper.handle(request("group.auto_enable_all", {
        "expected_active_id": "generation-1",
        "operation_id": "enable-all-auto-v1",
    }))
    assert replay == enabled
    noop = helper.handle(request("group.auto_enable_all", {
        "expected_active_id": "generation-1",
    }))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None
    assert len(backups.created) == 1
    assert deployment.restarts == []

    stale = helper.handle(request("group.auto_enable_all", {
        "expected_active_id": "stale-generation",
    }))
    assert stale["error"]["code"] == "stale_conflict"
    assert len(backups.created) == 1


def test_first_import_without_active_leaves_all_nodes_unassigned(tmp_path, fake_generation):
    state_root = tmp_path / "state"
    GenerationStore(state_root)
    api = FakeApi()
    config_path = tmp_path / "xray.json"
    write_config(config_path)
    _, integration = build_gateway(fake_generation)
    apply_with_fakes(
        api,
        integration,
        XuiStateStore(state_root / "xui"),
        config_path,
        state_root / "xui" / "subscriptions.json",
        FakeKeyRunner(),
        lambda arguments: "",
        [],
        tmp_path / "initial-backup",
    )
    api.xray_template = json.loads(config_path.read_text(encoding="utf-8"))
    api.xray_config_path = config_path
    deployment = FakeDeployment(tmp_path / "sing-box.json", b'{"initial":true}\n')
    backups = FakeBackups(tmp_path / "backups")
    helper = HelperAPI(
        state_root,
        deployment=deployment,
        backups=backups,
        xui_api=api,
        xui_connection=fake_connection(),
        poland_override_path=state_root / "local-override.json",
        poland_config_path=tmp_path / "poland.json",
        xray_config_path=config_path,
        xray_key_runner=FakeKeyRunner(),
        xray_test_runner=lambda arguments: "",
    )
    helper.latency.settings_store.sidecar = FakeLatencySidecar()

    export = tmp_path / "cache"
    write_sotaexport(export, fake_generation)
    records = json.loads((export / "connection-list.json").read_text())
    document = json.loads((export / "sing-box-outbounds.json").read_text())
    for record, outbound in zip(records, document["outbounds"], strict=True):
        record["gateways"] = [{"name": outbound["tag"], "address": record["listed_address"]}]

    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": document,
        "generation_id": "fresh-import",
    }))

    assert imported["ok"] is True
    nodes = node_index(helper._snapshots("fresh-import"))
    assert imported["result"]["unassigned_count"] == len(nodes)
    catalog = helper._generation_layout_catalog("fresh-import")
    assert [group["group_id"] for group in catalog["groups"]] == [
        f"group-{index}" for index in range(1, 6)
    ]
    assert all(group["node_ids"] == [] for group in catalog["groups"])
    assert all(group["selected_node_id"] is None for group in catalog["groups"])
    assert {node["node_id"] for node in catalog["unassigned"]} == set(nodes)

    applied = helper.handle(request("generation.apply", {
        "generation_id": "fresh-import",
        "expected_active_id": None,
    }))
    assert applied["ok"] is True
    reassigned = helper.handle(request("group.update", {
        "group_id": "group-2",
        "node_ids": sorted(nodes)[:1],
        "expected_active_id": "fresh-import",
    }))
    assert reassigned["ok"] is True
    assert reassigned["result"]["group"]["node_ids"] == sorted(nodes)[:1]
