import copy
import json

from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.xui import (
    desired_inbounds,
    plan_xui_changes,
    reconcile_xui,
)
from tests.test_helper_api import helper_setup, request
from tests.test_xui import fake_connection


def test_remove_legacy_core_preserves_macbook_keypairs_and_prevents_recreate(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    created = helper.handle(request("client.create", {
        "group_id": "group-4", "email": "macbook",
    }))
    assert created["ok"] is True
    states_before = helper.xui_state.load()
    additional_before = helper.additional_state.path.read_bytes()
    additional_subscriptions_before = (
        helper.additional_state.root / "additional-subscriptions.json"
    ).read_bytes()
    inbounds_before = copy.deepcopy(api.inbounds)

    result = helper.handle(request("client.remove_legacy_core", {
        "confirm": True,
        "operation_id": "remove-legacy-core-1",
    }))

    assert result["ok"] is True
    assert result["result"] == {
        "removed": ["group-1", "group-2", "group-3", "group-4", "group-5"],
        "already_absent": [],
        "changed": True,
        "backup_id": "backup-2",
    }
    assert api.client_delete_calls == [
        f"sota-3xui-group-{index}-client" for index in range(1, 6)
    ]
    assert len(api.inbounds) == len(inbounds_before)
    for before, after in zip(inbounds_before, api.inbounds, strict=True):
        assert before["id"] == after["id"]
        assert before["remark"] == after["remark"]
        assert before["port"] == after["port"]
        clients = json.loads(after["settings"])["clients"]
        if before["remark"] == "group-4":
            assert len(clients) == 1
            assert clients[0]["email"] == "macbook"
        else:
            assert clients == []
    states_after = helper.xui_state.load()
    assert all(state.client_removed for state in states_after.values())
    for group_id, before in states_before.items():
        after = states_after[group_id]
        assert after.client_uuid == before.client_uuid
        assert after.sub_id == before.sub_id
        assert after.private_key == before.private_key
        assert after.public_key == before.public_key
        assert after.short_id == before.short_id
    assert helper.additional_state.path.read_bytes() == additional_before
    assert (
        helper.additional_state.root / "additional-subscriptions.json"
    ).read_bytes() == additional_subscriptions_before
    subscriptions = json.loads(
        (helper.xui_state.root / "subscriptions.json").read_text()
    )
    assert subscriptions["subscriptions"] == []
    assert (backups.root / "backup-2" / "state-clients.json").exists()
    assert (backups.root / "backup-2" / "state-subscriptions.json").exists()

    clients = helper.handle(request("client.list"))
    assert clients["ok"] is True
    assert [item["client_id"] for item in clients["result"]["clients"]] == [
        "additional:group-4:macbook"
    ]
    listed_subscriptions = helper.handle(request("subscription.list"))
    assert [item["client_id"] for item in listed_subscriptions["result"]["subscriptions"]] == [
        "additional:group-4:macbook"
    ]
    assert helper.handle(request("inbound.rename_display"))["ok"] is True

    _, integration = build_gateway(helper._snapshots("generation-1"))
    plan = plan_xui_changes(integration, api.inbounds, states_after)
    assert [item["action"] for item in plan] == ["no-op"] * 5
    desired = desired_inbounds(integration, states_after)
    assert all(
        json.loads(inbound["settings"])["clients"] == []
        for inbound in desired.values()
    )

    original_add_calls = len(api.add_calls)

    def forbidden(*args, **kwargs):
        raise AssertionError("removed core must not trigger key generation, backup, or validation")

    reconciled = reconcile_xui(
        api,
        integration,
        state_store=helper.xui_state,
        connection=fake_connection(),
        xray_config_path=helper.xray_config_path,
        database_path=helper.xray_config_path.parent / "fake.db",
        backup_root=helper.xray_config_path.parent / "unused-backups",
        subscription_path=helper.xui_state.root / "subscriptions.json",
        key_runner=forbidden,
        xray_test_runner=forbidden,
        backup_creator=forbidden,
        dry_run=False,
    )
    assert reconciled["changed"] is False
    assert len(api.add_calls) == original_add_calls
    assert json.loads(api.inbounds[3]["settings"])["clients"][0]["email"] == "macbook"

    serialized = json.dumps(result)
    for state in states_before.values():
        for secret in (state.client_uuid, state.sub_id, state.private_key, state.public_key, state.short_id):
            assert secret not in serialized

    replay = helper.handle(request("client.remove_legacy_core", {
        "confirm": True,
        "operation_id": "remove-legacy-core-1",
    }))
    assert replay == result
    noop = helper.handle(request("client.remove_legacy_core", {"confirm": True}))
    assert noop["result"] == {
        "removed": [],
        "already_absent": ["group-1", "group-2", "group-3", "group-4", "group-5"],
        "changed": False,
        "backup_id": None,
    }
    assert len(backups.created) == 2


def test_remove_legacy_core_partial_progress_can_resume_without_retry(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    original_delete = api.delete_client
    calls = []

    def fail_once(email):
        calls.append(email)
        if email == "sota-3xui-group-3-client":
            raise RuntimeError("ambiguous fake API failure")
        return original_delete(email)

    api.delete_client = fail_once
    failed = helper.handle(request("client.remove_legacy_core", {"confirm": True}))
    assert failed["error"]["code"] == "xui_error"
    assert calls == [
        "sota-3xui-group-1-client",
        "sota-3xui-group-2-client",
        "sota-3xui-group-3-client",
    ]
    assert helper.xui_state.load()["group-1"].client_removed is True
    assert helper.xui_state.load()["group-2"].client_removed is True
    assert helper.xui_state.load()["group-3"].client_removed is False

    api.delete_client = original_delete
    resumed = helper.handle(request("client.remove_legacy_core", {"confirm": True}))
    assert resumed["ok"] is True
    assert resumed["result"]["removed"] == ["group-3", "group-4", "group-5"]
    assert resumed["result"]["already_absent"] == ["group-1", "group-2"]
    assert all(state.client_removed for state in helper.xui_state.load().values())
    assert len(backups.created) == 2
