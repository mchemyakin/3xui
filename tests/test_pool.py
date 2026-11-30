import json
import shutil

from sota_3xui_gateway.sources import SotaProvider
from tests.conftest import make_snapshots, write_sotaexport
from tests.test_helper_api import helper_setup, request


def test_import_pool_is_unassigned_and_group_update_can_assign(helper_setup, tmp_path, monkeypatch):
    helper, deployment, backups, api, *_ = helper_setup
    export = tmp_path / "pool-export"
    write_sotaexport(export, make_snapshots(revision="pool-r1"))
    monkeypatch.setattr(
        SotaProvider,
        "load",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected network")),
    )

    imported = helper.handle(request("generation.import_pool", {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
        "pool_id": "pool-main",
        "operation_id": "pool-import-1",
    }))

    assert imported["ok"] is True
    assert imported["result"] == {
        "pool_id": "pool-main",
        "active_pool_id": "pool-main",
        "active_generation_id": "generation-1",
        "generation_id": None,
        "counts": {"nodes": 20, "countries": 20, "providers": ["sotaexport-cache"]},
        "groups_created": 0,
        "inbounds_created": 0,
        "staged": True,
    }
    assert len(api.add_calls) == 5
    assert deployment.restarts == []
    listed = helper.handle(request("group.list"))
    assert listed["result"]["pool"]["pool_id"] == "pool-main"
    assert listed["result"]["pool"]["counts"]["nodes"] == 20
    assert len(listed["result"]["unassigned"]) == 20
    assert len(listed["result"]["groups"]) == 5
    pool_node = listed["result"]["unassigned"][0]["node_id"]
    assert listed["result"]["unassigned"][0]["address"].startswith("192.0.2.")
    assert listed["result"]["unassigned"][0]["display_name"] == listed["result"]["unassigned"][0]["node_id"]
    assert listed["result"]["unassigned"][0]["country_display_name"]
    latency_document = helper.latency._load()
    latency_document["nodes"]["generation-1"] = {pool_node: {"address": "203.0.113.10"}}
    helper.latency.cache_path.write_text(json.dumps(latency_document), encoding="utf-8")
    listed_with_ip = helper.handle(request("group.list"))
    assert listed_with_ip["result"]["unassigned"][0]["address"] == "203.0.113.10"

    assigned = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [pool_node],
        "expected_active_id": "generation-1",
    }))
    assert assigned["ok"] is True
    assert assigned["result"]["group"]["selected_node_id"] == pool_node
    assert listed["result"]["pool"]["counts"]["nodes"] == 20
    assert helper.pool.latency_targets()[pool_node]["address"].startswith("192.0.2.")


def test_pool_clear_requires_unassigned_nodes_and_removes_credentials(helper_setup, tmp_path):
    helper, _, _, _, *_ = helper_setup
    export = tmp_path / "pool-export"
    write_sotaexport(export, make_snapshots(revision="pool-r1"))
    imported = helper.handle(request("generation.import_pool", {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
        "pool_id": "pool-main",
    }))
    assert imported["ok"] is True
    pool_node = imported["result"]["pool_id"]
    listed = helper.handle(request("group.list"))
    node_id = listed["result"]["unassigned"][0]["node_id"]
    helper.handle(request("group.update", {
        "group_id": "group-1", "node_ids": [node_id], "expected_active_id": "generation-1",
    }))
    pool_nodes = set(helper.pool.node_index())

    blocked = helper.handle(request("pool.clear", {
        "confirm": True, "expected_active_id": "generation-1",
    }))
    assert blocked["error"]["code"] == "conflict"
    assert helper.pool.active_id() == pool_node

    helper.handle(request("group.update", {
        "group_id": "group-1", "node_ids": [], "expected_active_id": "generation-1",
    }))
    cleared = helper.handle(request("pool.clear", {
        "confirm": True, "expected_active_id": "generation-1",
    }))
    assert cleared["ok"] is True
    assert cleared["result"]["cleared_nodes"] == 20
    assert helper.pool.active_id() is None
    assert not list(helper.pool.root.glob("*.json"))
    assert helper.handle(request("group.list"))["ok"] is True
    assert helper.handle(request("custom.list"))["ok"] is True
    stored = helper.group_layouts._document()["generations"]["generation-1"]["quarantine"]
    assert not set(stored).intersection(pool_nodes)


def test_first_pool_import_creates_empty_active_shell_and_allows_group_create(helper_setup, tmp_path):
    helper, _, _, api, *_ = helper_setup
    api.inbounds = []
    helper.generations.pointer_path.unlink()
    shutil.rmtree(helper.generations.generations_root / "generation-1")
    shutil.rmtree(helper.generations.generations_root / "generation-2")
    export = tmp_path / "pool-export"
    write_sotaexport(export, make_snapshots(revision="pool-r1"))

    imported = helper.handle(request("generation.import_pool", {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
        "pool_id": "pool-first",
    }))

    assert imported["ok"] is True, imported
    generation_id = imported["result"]["generation_id"]
    assert generation_id is not None
    assert imported["result"]["active_generation_id"] == generation_id
    listed = helper.handle(request("group.list"))
    assert listed["result"]["groups"] == []
    assert len(listed["result"]["unassigned"]) == 20
    created = helper.handle(request("group.create", {"display_name": "First group"}))
    assert created["ok"] is True
    assert len(api.inbounds) == 1
    assert created["result"]["group"]["node_ids"] == []


def test_sequential_country_assignments_ignore_stale_custom_listeners(helper_setup, tmp_path):
    helper, _, _, api, *_ = helper_setup
    export = tmp_path / "pool-export"
    write_sotaexport(export, make_snapshots(revision="pool-r1"))
    imported = helper.handle(request("generation.import_pool", {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
        "pool_id": "pool-main",
    }))
    assert imported["ok"] is True
    helper.custom_upstreams.save_listeners({"group-99": 12299})
    api.template_update_calls = []
    nodes = helper.pool.node_index()

    first = helper.handle(request("group.update", {
        "group_id": "group-1",
        "node_ids": [node_id for node_id, node in nodes.items() if node["country_id"] == "FI"],
        "expected_active_id": "generation-1",
    }))
    second = helper.handle(request("group.update", {
        "group_id": "group-2",
        "node_ids": [node_id for node_id, node in nodes.items() if node["country_id"] == "SE"],
        "expected_active_id": "generation-1",
    }))

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert api.template_update_calls == []


def test_import_pool_rejects_require_115_and_duplicate_tags(helper_setup, tmp_path):
    helper = helper_setup[0]
    export = tmp_path / "pool-export"
    write_sotaexport(export, make_snapshots(revision="pool-r1"))
    documents = {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
    }

    rejected = helper.handle(request("generation.import_pool", {
        **documents,
        "require_115": True,
    }))
    assert rejected["error"]["code"] == "invalid_request"

    documents["sing_box_outbounds"]["outbounds"].append(
        documents["sing_box_outbounds"]["outbounds"][0]
    )
    duplicate = helper.handle(request("generation.import_pool", documents))
    assert duplicate["error"]["code"] == "validation_failed"
    assert helper.pool.active_id() is None
    assert helper.handle(request("group.list"))["result"]["pool"] is None
