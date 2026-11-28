import copy
import json
import time

import pytest

from sota_3xui_gateway.helper_groups import (
    evaluate_auto,
    evaluate_quarantine,
    node_index,
    render_dynamic_gateway,
)
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.state import _atomic_write, _json_bytes
from tests.conftest import make_snapshots, write_sotaexport
from tests.test_helper_api import SING_BOX_SERVICE, helper_setup, request


def cached(values):
    return {
        node_id: {
            "last_success_ms": value if isinstance(value, int) else None,
            "last_success_at": "2026-01-01T00:00:00Z" if isinstance(value, int) else None,
            "last_tested": "2026-01-01T00:00:00Z",
            "last_attempt_status": "success" if isinstance(value, int) else "error",
            "last_error": None if isinstance(value, int) else "tcp_connect_failed",
        }
        for node_id, value in values.items()
    }


def put_cache(helper, values, generation_id="generation-1"):
    document = helper.latency._load()
    document["nodes"][generation_id] = cached(values)
    _atomic_write(helper.latency.cache_path, _json_bytes(document))


def enable_auto(helper, group_ids=("group-1",)):
    snapshots = helper._snapshots("generation-1")
    layout = helper.group_layouts.get("generation-1", snapshots)
    for group in layout:
        if group["group_id"] in group_ids:
            group["auto_select"] = True
            group["manual_override"] = False
    helper.group_layouts.save("generation-1", snapshots, layout)
    return layout


def group_selector(helper, group_id="group-1"):
    config = json.loads(helper.deployment.read_sing_box())
    return next(
        outbound for outbound in config["outbounds"]
        if outbound.get("tag") == f"sota-{group_id}"
    )


def test_two_bad_error_400_two_good_250_and_intermediate_reset(helper_setup):
    helper = helper_setup[0]
    layout = helper._layout("generation-1")
    nodes = layout[0]["node_ids"]
    error_node, slow_node = nodes[:2]
    current = helper._quarantine("generation-1")
    values = {error_node: None, slow_node: 400}
    now = "2026-01-01T00:00:00Z"

    first = evaluate_quarantine(layout, cached(values), current, now=now)
    assert first[error_node]["bad_streak"] == 1
    assert first[slow_node]["bad_streak"] == 1
    assert first[error_node]["enabled"] is True
    second = evaluate_quarantine(layout, cached(values), first, now=now)
    assert second[error_node]["enabled"] is False
    assert second[slow_node]["enabled"] is False
    assert second[error_node]["disabled_since"] == now
    assert second[error_node]["last_change_reason"] == "bad_2_passes"

    recovered_once = evaluate_quarantine(
        layout, cached({error_node: 250, slow_node: 250}), second, now=now
    )
    assert recovered_once[error_node]["good_streak"] == 1
    assert recovered_once[error_node]["enabled"] is False
    recovered = evaluate_quarantine(
        layout, cached({error_node: 250, slow_node: 250}), recovered_once, now=now
    )
    assert recovered[error_node]["enabled"] is True
    assert recovered[error_node]["disabled_since"] is None
    assert recovered[error_node]["last_change_reason"] == "recovered_2_good_passes"

    bad_again = evaluate_quarantine(
        layout, cached({error_node: None}), recovered, now=now
    )
    intermediate = evaluate_quarantine(
        layout, cached({error_node: 300}), bad_again, now=now
    )
    assert intermediate[error_node]["bad_streak"] == 0
    assert intermediate[error_node]["good_streak"] == 0
    assert intermediate[error_node]["enabled"] is True

    disabled = recovered
    disabled[error_node].update({"enabled": False, "bad_streak": 2, "good_streak": 0})
    good_once = evaluate_quarantine(
        layout, cached({error_node: 250}), disabled, now=now
    )
    reset = evaluate_quarantine(
        layout, cached({error_node: 399}), good_once, now=now
    )
    assert reset[error_node]["good_streak"] == 0
    assert reset[error_node]["enabled"] is False


def test_last_node_and_selected_without_replacement_fail_safe(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    snapshots = helper._snapshots("generation-1")
    layout = helper.group_layouts.get("generation-1", snapshots)
    group = layout[0]
    selected = group["selected_node_id"]
    other = next(node_id for node_id in group["node_ids"] if node_id != selected)
    group["node_ids"] = [selected]
    quarantine = helper.group_layouts.quarantine("generation-1", snapshots)

    last = evaluate_quarantine(
        layout, cached({selected: None}), quarantine, now="2026-01-01T00:00:00Z"
    )
    last = evaluate_quarantine(
        layout, cached({selected: None}), last, now="2026-01-01T00:00:00Z"
    )
    assert last[selected]["enabled"] is True
    assert last[selected]["bad_streak"] == 2
    config = render_dynamic_gateway(snapshots, layout, quarantine=last)
    selector = next(item for item in config["outbounds"] if item.get("tag") == "sota-group-1")
    assert selector["default"] == selected
    assert selector["outbounds"] == [selected]

    group["node_ids"] = [selected, other]
    group["auto_select"] = True
    helper.group_layouts.save("generation-1", snapshots, layout)
    put_cache(helper, {selected: None, other: 300})
    helper._auto_evaluate("generation-1")
    helper._auto_evaluate("generation-1")

    persisted = helper._quarantine("generation-1")
    assert persisted[selected]["enabled"] is False
    assert helper._layout("generation-1")[0]["selected_node_id"] == selected
    assert group_selector(helper)["default"] == selected
    assert selected in group_selector(helper)["outbounds"]
    catalog = helper._generation_layout_catalog("generation-1")
    server = next(
        server for group in catalog["groups"] if group["group_id"] == "group-1"
        for country in group["countries"] for server in country["servers"]
        if server["node_id"] == selected
    )
    assert server["status"] == "degraded"
    assert server["disabled"] is True
    assert len(backups.created) == 1
    assert deployment.restarts == [SING_BOX_SERVICE]


def test_auto_replacements_precede_quarantine_with_one_deployment_and_manual_reject(helper_setup):
    helper, deployment, backups, api, override_path, poland_config = helper_setup
    layout = enable_auto(helper, ("group-1", "group-2"))
    selected = {
        group["group_id"]: group["selected_node_id"] for group in layout[:2]
    }
    replacements = {}
    values = {}
    for group in layout[:2]:
        replacement = next(node_id for node_id in group["node_ids"] if node_id != group["selected_node_id"])
        replacements[group["group_id"]] = replacement
        values[group["selected_node_id"]] = 500
        values[replacement] = 200
    put_cache(helper, values)
    probes = []
    helper.latency.connector = lambda *args: probes.append(args) or 10.0
    xray_before = helper.xray_config_path.read_bytes()
    poland_before = (override_path.exists(), poland_config.exists())
    assert poland_before == (False, False)

    helper._auto_evaluate("generation-1")
    result = helper._auto_evaluate("generation-1")

    assert len(result["switches"]) == 2
    assert set(result["quarantined"]) == set(selected.values())
    assert len(backups.created) == 1
    assert deployment.restarts == [SING_BOX_SERVICE]
    assert probes == []
    for group_id, replacement in replacements.items():
        selector = group_selector(helper, group_id)
        assert selector["default"] == replacement
        assert selected[group_id] not in selector["outbounds"]
    assert helper.xray_config_path.read_bytes() == xray_before
    assert (override_path.exists(), poland_config.exists()) == poland_before
    assert len(api.add_calls) == 5

    node_id = selected["group-1"]
    country_id = node_index(helper._snapshots("generation-1"))[node_id]["country_id"]
    rejected = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": country_id, "node_id": node_id,
        "expected_active_id": "generation-1",
    }))
    assert rejected["error"]["code"] == "conflict"
    assert len(backups.created) == 1
    catalog = helper.handle(request("upstream.catalog"))
    assert '"address": "192.0.2.10"' in json.dumps(catalog)
    assert "private_key" not in json.dumps(catalog)


def test_auto_candidate_filter_recovery_and_no_auto_return(helper_setup):
    helper = helper_setup[0]
    now = [time.time()]
    helper.latency.clock = lambda: now[0]
    layout = enable_auto(helper)
    group = layout[0]
    first, second = group["selected_node_id"], next(
        node_id for node_id in group["node_ids"] if node_id != group["selected_node_id"]
    )
    third = next(
        node_id for node_id in group["node_ids"] if node_id not in {first, second}
    )
    quarantine = helper._quarantine("generation-1")
    quarantine[second]["enabled"] = False
    layout[0]["bad_streak"] = 1
    candidate_layout, switches = evaluate_auto(
        layout,
        cached({first: 500, second: 100, third: 200}),
        now="2026-01-01T00:00:00Z",
        now_seconds=now[0],
        quarantine=quarantine,
    )
    assert switches[0]["to_node_id"] == third

    put_cache(helper, {first: 500, second: 200})
    helper._auto_evaluate("generation-1")
    helper._auto_evaluate("generation-1")
    assert helper._layout("generation-1")[0]["selected_node_id"] == second
    assert helper._quarantine("generation-1")[first]["enabled"] is False

    now[0] += 7 * 3600
    put_cache(helper, {first: 250, second: 200})
    helper._auto_evaluate("generation-1")
    assert helper._quarantine("generation-1")[first]["good_streak"] == 1
    helper._auto_evaluate("generation-1")
    assert helper._quarantine("generation-1")[first]["enabled"] is True
    assert helper._layout("generation-1")[0]["selected_node_id"] == second

    now[0] += 7 * 3600
    put_cache(helper, {first: 100, second: 500, third: 150})
    helper._auto_evaluate("generation-1")
    helper._auto_evaluate("generation-1")
    final = helper._layout("generation-1")[0]
    assert final["selected_node_id"] != first
    assert final["selected_node_id"] == third


def stable_documents_with_new_node(tmp_path):
    export = tmp_path / "cache"
    write_sotaexport(export, make_snapshots(revision="offline-r1"))
    records = json.loads((export / "connection-list.json").read_text())
    document = json.loads((export / "sing-box-outbounds.json").read_text())
    outbounds = document["outbounds"]
    for record, outbound in zip(records, outbounds, strict=True):
        record["gateways"] = [{"name": outbound["tag"], "address": record["listed_address"]}]
    new_node = copy.deepcopy(outbounds[0])
    new_node["tag"] = "quarantine-new-node"
    new_record = copy.deepcopy(records[0])
    new_record["listed_address"] = "192.0.2.251"
    new_record["gateways"] = [{"name": "quarantine-new-node", "address": "192.0.2.251"}]
    records.append(new_record)
    outbounds.append(new_node)
    return records, {"outbounds": outbounds}


def test_quarantine_persists_import_and_new_node_defaults(helper_setup, tmp_path):
    helper = helper_setup[0]
    snapshots = helper._snapshots("generation-1")
    layout = helper.group_layouts.get("generation-1", snapshots)
    disabled = next(
        node_id for node_id in layout[0]["node_ids"]
        if node_id != layout[0]["selected_node_id"]
    )
    quarantine = helper.group_layouts.quarantine("generation-1", snapshots)
    quarantine[disabled].update({
        "enabled": False,
        "bad_streak": 2,
        "disabled_since": "2026-01-01T00:00:00Z",
        "last_change_reason": "bad_2_passes",
    })
    helper.group_layouts.save("generation-1", snapshots, layout, quarantine=quarantine)
    records, outbounds = stable_documents_with_new_node(tmp_path)

    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": outbounds,
        "generation_id": "quarantine-import",
    }))

    assert imported["ok"] is True
    reopened = helper._quarantine("quarantine-import")
    assert reopened[disabled]["enabled"] is False
    assert reopened[disabled]["bad_streak"] == 2
    assert reopened["quarantine-new-node"] == {
        "enabled": True,
        "bad_streak": 0,
        "good_streak": 0,
        "disabled_since": None,
        "last_change_reason": None,
    }
    applied = helper.handle(request("generation.apply", {
        "generation_id": "quarantine-import", "expected_active_id": "generation-1",
    }))
    assert applied["ok"] is True
    selector = group_selector(helper)
    assert disabled not in selector["outbounds"]
    assert "192.0.2." not in json.dumps(imported)


def test_failed_quarantine_deployment_restores_config_layout_and_node_state(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    layout = enable_auto(helper)
    selected = layout[0]["selected_node_id"]
    replacement = next(node_id for node_id in layout[0]["node_ids"] if node_id != selected)
    put_cache(helper, {selected: 500, replacement: 200})
    helper._auto_evaluate("generation-1")
    original_config = deployment.read_sing_box()
    original_layout = helper._layout("generation-1")
    original_quarantine = helper._quarantine("generation-1")
    deployment.fail_verifies = 1

    with pytest.raises(HelperError) as error:
        helper._auto_evaluate("generation-1")

    assert error.value.code == "deployment_failed"
    assert deployment.read_sing_box() == original_config
    assert helper._layout("generation-1") == original_layout
    assert helper._quarantine("generation-1") == original_quarantine
    assert len(backups.created) == 1
    assert deployment.restarts == [SING_BOX_SERVICE, SING_BOX_SERVICE]
