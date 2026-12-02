import copy
import json
import time

from tests.test_helper_api import helper_setup, request


def prepare_duplicates(helper, target_present):
    created_group = helper.handle(request("group.create", {"display_name": "Custom EU"}))
    assert created_group["ok"] is True
    created = helper.handle(request("client.create", {
        "group_id": "group-4", "email": "macbook",
    }))
    assert created["ok"] is True
    source = next(
        inbound for inbound in helper._api().inbounds
        if inbound["remark"] == "group-4"
    )
    canonical = next(
        client for client in json.loads(source["settings"])["clients"]
        if client["email"] == "macbook"
    )
    for inbound in helper._api().inbounds:
        settings = json.loads(inbound["settings"])
        clients = settings["clients"]
        if not any(client["email"] == "macbook" for client in clients):
            if inbound["remark"] == "group-6" and not target_present:
                continue
            clients.append(copy.deepcopy(canonical))
        inbound["settings"] = json.dumps(settings)
    return canonical


def other_clients(api):
    return [
        (inbound["id"], client)
        for inbound in api.inbounds
        for client in json.loads(inbound["settings"])["clients"]
        if client["email"] != "macbook"
    ]


def occurrences(api, email="macbook"):
    return [
        (inbound["remark"], inbound, client)
        for inbound in api.inbounds
        for client in json.loads(inbound["settings"])["clients"]
        if client["email"] == email
    ]


def test_move_additional_to_custom_group_absent_preserves_identity_and_public_params(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    canonical = prepare_duplicates(helper, target_present=False)
    state_before = helper.additional_state.load()[("group-4", "macbook")]
    subscriptions_before = json.loads(
        (helper.additional_state.root / "additional-subscriptions.json").read_text()
    )["subscriptions"][0]
    reality_before = copy.deepcopy(
        next(group for group in helper._layout("generation-1") if group["group_id"] == "group-6")["reality"]
    )
    other_before = other_clients(api)

    result = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook",
        "target_group_id": "group-6",
        "confirm": True,
        "operation_id": "move-macbook-eu-1",
    }))

    assert result["ok"] is True
    assert result["result"] == {
        "email": "macbook",
        "target_group_id": "group-6",
        "added_to_target": True,
        "removed_from": ["group-1", "group-2", "group-3", "group-4", "group-5"],
        "changed": True,
        "backup_id": "backup-3",
    }
    target_id = next(inbound["id"] for inbound in api.inbounds if inbound["remark"] == "group-6")
    assert api.attach_calls == [("macbook", target_id)]
    assert [event[0] for event in api.migration_events] == ["attach", "detach"]
    assert len(api.detach_calls) == 1
    detach_email, detach_ids = api.detach_calls[0]
    assert detach_email == "macbook"
    assert set(detach_ids) == {
        inbound["id"] for inbound in api.inbounds if inbound["remark"] != "group-6"
    }
    assert api.client_delete_calls == []
    assert api.inbound_update_calls == []
    assert len(api.client_add_calls) == 1
    final = occurrences(api)
    assert len(final) == 1
    assert final[0][0] == "group-6"
    moved = final[0][2]
    assert moved["id"] == canonical["id"]
    assert moved["subId"] == canonical["subId"]
    assert moved["enable"] == canonical["enable"]
    for key, value in canonical.items():
        assert moved[key] == value
    state = helper.additional_state.load()
    assert ("group-4", "macbook") not in state
    moved_state = state[("group-6", "macbook")]
    assert moved_state.client_uuid == state_before.client_uuid
    assert moved_state.sub_id == state_before.sub_id
    document = json.loads(
        (helper.additional_state.root / "additional-subscriptions.json").read_text()
    )
    assert len(document["subscriptions"]) == 1
    subscription = document["subscriptions"][0]
    assert subscription["group_id"] == "group-6"
    assert subscription["raw_url"] == subscriptions_before["raw_url"]
    assert subscription["json_url"] == subscriptions_before["json_url"]
    assert subscription["raw_url"].endswith(state_before.sub_id)
    assert subscription["json_url"].endswith(state_before.sub_id)
    assert subscription["public"] == {
        "domain": "192.0.2.1",
        "subscription_port": 18444,
        "vless_port": 18506,
        "public_key": reality_before["public_key"],
        "short_id": reality_before["short_id"],
        "sni": "www.google.com",
    }
    current_reality = next(
        group for group in helper._layout("generation-1") if group["group_id"] == "group-6"
    )["reality"]
    assert current_reality == reality_before
    assert other_clients(api) == other_before
    serialized = json.dumps(result)
    for secret in (canonical["id"], canonical["subId"], reality_before["private_key"], reality_before["public_key"], reality_before["short_id"]):
        assert secret not in serialized

    replay = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook",
        "target_group_id": "group-6",
        "confirm": True,
        "operation_id": "move-macbook-eu-1",
    }))
    assert replay == result
    noop = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook", "target_group_id": "group-6", "confirm": True,
    }))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None
    assert len(backups.created) == 3


def test_move_to_existing_target_preserves_target_object_and_other_clients(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    canonical = prepare_duplicates(helper, target_present=True)
    target = next(inbound for inbound in api.inbounds if inbound["remark"] == "group-6")
    settings = json.loads(target["settings"])
    target_client = next(client for client in settings["clients"] if client["email"] == "macbook")
    target_client["enable"] = False
    target_client["limitIp"] = 7
    target["settings"] = json.dumps(settings)
    target_before = copy.deepcopy(target)
    add_calls = len(api.client_add_calls)

    result = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook", "target_group_id": "group-6", "confirm": True,
    }))

    assert result["ok"] is True
    assert result["result"]["added_to_target"] is False
    assert result["result"]["removed_from"] == ["group-1", "group-2", "group-3", "group-4", "group-5"]
    assert len(api.client_add_calls) == add_calls
    assert api.attach_calls == []
    assert len(api.detach_calls) == 1
    assert api.client_delete_calls == []
    assert api.inbound_update_calls == []
    final_target = next(inbound for inbound in api.inbounds if inbound["id"] == target["id"])
    assert final_target == target_before
    assert len(occurrences(api)) == 1
    assert len(backups.created) == 3
    for inbound in api.inbounds:
        if inbound["remark"] != "group-6":
            assert "macbook" not in json.loads(inbound["settings"])["clients"]


def test_move_rejects_identity_drift_before_backup(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    prepare_duplicates(helper, target_present=False)
    source = next(inbound for inbound in api.inbounds if inbound["remark"] == "group-2")
    settings = json.loads(source["settings"])
    for client in settings["clients"]:
        if client["email"] == "macbook":
            client["id"] = "00000000-0000-4000-8000-000000000099"
    source["settings"] = json.dumps(settings)

    result = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook", "target_group_id": "group-6", "confirm": True,
    }))

    assert result["error"]["code"] == "xui_error"
    assert len(backups.created) == 2
    assert len(occurrences(api)) == 5


def test_move_partial_resume_keeps_identity_and_does_not_blind_retry(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    prepare_duplicates(helper, target_present=False)
    original_detach = api.detach_client
    calls = []

    def fail_once(email, inbound_ids):
        calls.append((email, list(inbound_ids)))
        original_detach(email, inbound_ids[:2])
        raise RuntimeError("ambiguous partial detach response")

    api.detach_client = fail_once
    failed = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook", "target_group_id": "group-6", "confirm": True,
    }))
    assert failed["error"]["code"] == "xui_error"
    assert len(calls) == 1
    assert ("group-4", "macbook") in helper.additional_state.load()

    api.detach_client = original_detach
    assert api.client_delete_calls == []
    assert api.inbound_update_calls == []
    resumed = helper.handle(request("client.move_additional_to_group", {
        "email": "macbook", "target_group_id": "group-6", "confirm": True,
    }))
    assert resumed["ok"] is True
    assert resumed["result"]["added_to_target"] is False
    assert resumed["result"]["removed_from"] == ["group-3", "group-4", "group-5"]
    assert len(occurrences(api)) == 1
    assert occurrences(api)[0][0] == "group-6"
    assert ("group-6", "macbook") in helper.additional_state.load()
    assert len(backups.created) == 4


def test_attach_detach_official_routes_and_payloads(monkeypatch):
    from sota_3xui_gateway.xui import XuiApi

    calls = []

    def fake_request(self, path, *, method="GET", payload=None, form=None, csrf=None):
        calls.append((path, method, payload, csrf))
        return {"success": True}

    monkeypatch.setattr(XuiApi, "_request", fake_request)
    api = XuiApi.__new__(XuiApi)
    api._logged_in = True
    api._auth_acquired_at = time.monotonic()
    api._csrf = "fake-csrf"

    api.attach_client("macbook@example.com", 42)
    api.detach_client("macbook@example.com", [1, 2, 3])

    assert calls == [
        ("panel/api/clients/macbook%40example.com/attach", "POST", {"inboundIds": [42]}, "fake-csrf"),
        ("panel/api/clients/macbook%40example.com/detach", "POST", {"inboundIds": [1, 2, 3]}, "fake-csrf"),
    ]
