import copy
import json

from tests.test_custom import link
from tests.test_helper_api import helper_setup, request


def test_group6_actual_tag_rule_hot_apply_selection_and_repair(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    original_add = api.add_inbound

    def add_with_actual_tag(inbound):
        original_add(inbound)
        if inbound["port"] == 18506:
            api.inbounds[-1]["tag"] = "in-18506-tcp"

    api.add_inbound = add_with_actual_tag
    catch_all = {
        "type": "field",
        "network": "tcp",
        "outboundTag": "foreign-direct",
    }
    api.xray_template["routing"]["rules"].append(catch_all)
    foreign_before = copy.deepcopy(api.xray_template["routing"]["rules"])
    clients_before = copy.deepcopy(api.inbounds)

    created = helper.handle(request("group.create", {"display_name": "Custom EU"}))

    assert created["ok"] is True
    assert api.template_update_calls
    template = api.template_update_calls[-1][0]
    outbound = next(
        item for item in template["outbounds"]
        if item["tag"] == "sota-group-6-xray"
    )
    assert outbound["settings"]["servers"][0]["port"] == 12106
    rule = template["routing"]["rules"][0]
    assert rule == {
        "type": "field",
        "inboundTag": ["in-18506-tcp"],
        "outboundTag": "sota-group-6-xray",
    }
    assert template["routing"]["rules"][1:] == foreign_before
    assert rule["outboundTag"] != "foreign-direct"

    imported = helper.handle(request("custom.import", {"vless": link("tcp")}))
    node_id = imported["result"]["node"]["node_id"]
    assigned = helper.handle(request("group.update", {
        "group_id": "group-6",
        "node_ids": [node_id],
        "expected_active_id": "generation-1",
    }))
    assert assigned["ok"] is True
    api.xray_template["routing"]["rules"] = [
        rule for rule in api.xray_template["routing"]["rules"]
        if rule.get("outboundTag") != "sota-group-6-xray"
    ]

    selected = helper.handle(request("selection.set", {
        "group_id": "group-6",
        "country_id": "LV",
        "node_id": node_id,
        "expected_active_id": "generation-1",
    }))
    assert selected["ok"] is True
    template = api.template_update_calls[-1][0]
    rule = template["routing"]["rules"][0]
    assert rule["inboundTag"] == ["in-18506-tcp"]
    assert rule["outboundTag"] == "sota-group-6-xray"
    outbound = next(
        item for item in template["outbounds"]
        if item["tag"] == "sota-group-6-xray"
    )
    assert outbound["settings"]["servers"][0]["port"] == 12201
    assert template["routing"]["rules"][1:] == foreign_before

    sota = helper._layout("generation-1")[0]["selected_node_id"]
    group1_nodes = helper._layout("generation-1")[0]["node_ids"]
    removed = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [node for node in group1_nodes if node != sota],
        "expected_active_id": "generation-1",
    }))
    assert removed["ok"] is True
    helper.handle(request("group.update", {
        "group_id": "group-6",
        "node_ids": [node_id, sota],
        "expected_active_id": "generation-1",
    }))
    sota_country = next(
        country for group in helper._snapshots("generation-1")
        for country in group.countries
        for outbound in country.outbounds if outbound["tag"] == sota
    )
    returned = helper.handle(request("selection.set", {
        "group_id": "group-6",
        "country_id": sota_country.country_id,
        "node_id": sota,
        "expected_active_id": "generation-1",
    }))
    assert returned["ok"] is True, returned
    template = api.template_update_calls[-1][0]
    rule = template["routing"]["rules"][0]
    assert rule["inboundTag"] == ["in-18506-tcp"]
    assert rule["outboundTag"] == "sota-group-6-xray"
    outbound = next(
        item for item in template["outbounds"]
        if item["tag"] == "sota-group-6-xray"
    )
    assert outbound["settings"]["servers"][0]["port"] == 12106
    assert template["routing"]["rules"][1:] == foreign_before

    api.xray_template["routing"]["rules"] = [
        rule for rule in api.xray_template["routing"]["rules"]
        if rule.get("outboundTag") != "sota-group-6-xray"
    ]
    repaired = helper.handle(request("inbound.sync_dynamic_routes", {
        "expected_active_id": "generation-1",
        "operation_id": "sync-group6-route-v1",
    }))
    assert repaired["ok"] is True
    assert repaired["result"]["changed"] is True
    assert "group-6" in repaired["result"]["synced"]
    rule = api.template_update_calls[-1][0]["routing"]["rules"][0]
    assert rule["inboundTag"] == ["in-18506-tcp"]
    assert rule["outboundTag"] == "sota-group-6-xray"
    noop = helper.handle(request("inbound.sync_dynamic_routes", {
        "expected_active_id": "generation-1",
    }))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None
    assert api.inbounds == clients_before + [api.inbounds[-1]]
    assert "x-ui" not in deployment.restarts


def test_dynamic_sync_ignores_api_rule_hoisting(helper_setup):
    helper, deployment, backups, api, *_ = helper_setup
    helper.handle(request("group.create", {"display_name": "Custom EU"}))
    api.xray_template["routing"]["rules"].append({
        "type": "field", "inboundTag": ["api"], "outboundTag": "api",
    })
    api.xray_template["routing"]["rules"] = [
        rule for rule in api.xray_template["routing"]["rules"]
        if rule.get("outboundTag") != "sota-group-6-xray"
    ]
    original_update = api.update_xray_template

    def update_with_hoisting(template, test_url):
        original_update(template, test_url)
        rules = api.xray_template["routing"]["rules"]
        api.xray_template["routing"]["rules"] = sorted(
            rules, key=lambda rule: rule.get("outboundTag") != "api"
        )

    api.update_xray_template = update_with_hoisting
    result = helper.handle(request("inbound.sync_dynamic_routes", {
        "expected_active_id": "generation-1",
        "operation_id": "sync-group6-route-hoist",
    }))
    assert result["ok"] is True, result
    assert result["result"]["changed"] is True
    assert "group-6" in result["result"]["synced"]
    assert "x-ui" not in deployment.restarts
