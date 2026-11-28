import json

from sota_3xui_gateway.xui import AdditionalClientState
from tests.test_helper_api import helper_setup, request
from tests.test_move_additional import prepare_duplicates


def test_multi_attachment_list_sync_reopen_and_subscription_preservation(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    canonical = prepare_duplicates(helper, target_present=True)
    states = helper.additional_state.load()
    old = states.pop(("group-4", "macbook"))
    states[("group-6", "macbook")] = AdditionalClientState(
        group_id="group-6",
        email="macbook",
        client_uuid=old.client_uuid,
        sub_id=old.sub_id,
    )
    helper.additional_state.save(states)
    subscription_path = helper.additional_state.root / "additional-subscriptions.json"
    document = json.loads(subscription_path.read_text())
    document["subscriptions"][0]["group_id"] = "group-6"
    subscription_path.write_text(json.dumps(document), encoding="utf-8")
    subscriptions_before = subscription_path.read_bytes()

    listed = helper.handle(request("client.list"))

    assert listed["ok"] is True
    assert len(listed["result"]["clients"]) == 6
    macbook = next(
        item for item in listed["result"]["clients"] if item["email"] == "macbook"
    )
    assert macbook["group_id"] == "group-6"
    assert macbook["group_ids"] == [
        "group-6", "group-1", "group-2", "group-3", "group-4", "group-5"
    ]
    assert macbook["client_id"] == "additional:group-6:macbook"
    assert "id" not in macbook
    assert "subId" not in macbook
    assert "uuid" not in macbook
    assert canonical["id"] not in json.dumps(listed)
    assert canonical["subId"] not in json.dumps(listed)

    attach_before = list(api.attach_calls)
    detach_before = list(api.detach_calls)
    update_before = list(api.inbound_update_calls)
    delete_before = list(api.client_delete_calls)
    add_before = list(api.client_add_calls)
    result = helper.handle(request("client.sync_additional_attachments", {
        "email": "macbook",
        "group_ids": ["group-1", "group-2", "group-3", "group-4", "group-5", "group-6"],
        "confirm": True,
        "operation_id": "sync-macbook-all-v1",
    }))

    assert result["ok"] is True
    assert result["result"] == {
        "email": "macbook",
        "group_id": "group-6",
        "group_ids": ["group-6", "group-1", "group-2", "group-3", "group-4", "group-5"],
        "changed": True,
        "backup_id": "backup-3",
    }
    assert api.attach_calls == attach_before
    assert api.detach_calls == detach_before
    assert api.inbound_update_calls == update_before
    assert api.client_delete_calls == delete_before
    assert api.client_add_calls == add_before
    assert subscription_path.read_bytes() == subscriptions_before
    persisted = helper.additional_state.load()[("group-6", "macbook")]
    assert persisted.group_id == "group-6"
    assert persisted.group_ids == (
        "group-6", "group-1", "group-2", "group-3", "group-4", "group-5"
    )
    assert persisted.client_uuid == old.client_uuid
    assert persisted.sub_id == old.sub_id

    revealed = helper.handle(request("subscription.reveal", {
        "client_id": "additional:group-6:macbook", "format": "raw",
    }))
    assert revealed["ok"] is True
    assert revealed["result"]["url"].endswith(old.sub_id)
    assert subscription_path.read_bytes() == subscriptions_before

    replay = helper.handle(request("client.sync_additional_attachments", {
        "email": "macbook",
        "group_ids": ["group-1", "group-2", "group-3", "group-4", "group-5", "group-6"],
        "confirm": True,
        "operation_id": "sync-macbook-all-v1",
    }))
    assert replay == result
    noop = helper.handle(request("client.sync_additional_attachments", {
        "email": "macbook",
        "group_ids": ["group-1", "group-2", "group-3", "group-4", "group-5", "group-6"],
        "confirm": True,
    }))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None
    assert len(backups.created) == 3


def test_sync_rejects_missing_requested_attachment_without_state_change(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    prepare_duplicates(helper, target_present=True)
    before = helper.additional_state.path.read_bytes()

    response = helper.handle(request("client.sync_additional_attachments", {
        "email": "macbook",
        "group_ids": ["group-4", "group-6"],
        "confirm": True,
    }))

    assert response["error"]["code"] == "conflict"
    assert helper.additional_state.path.read_bytes() == before
    assert len(backups.created) == 2
    assert api.attach_calls == []
    assert api.detach_calls == []
    assert api.inbound_update_calls == []
    assert api.client_delete_calls == []
