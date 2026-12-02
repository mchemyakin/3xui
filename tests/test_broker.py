import json

from tests.test_helper_api import helper_setup, request


def create_server(helper, name="External EU"):
    result = helper.handle(request("broker.server.create", {"display_name": name}))
    assert result["ok"] is True
    return result["result"]["server"]["server_id"]


def create_client(helper, server_id, groups=None):
    return helper.handle(request("broker.client.create", {
        "server_id": server_id,
        "group_id": "group-1",
        "group_ids": groups or ["group-1", "group-4"],
        "traffic_limit_bytes": 2_500_000_000,
        "expiry_at": "2027-01-01T00:00:00Z",
        "limit_ip": 3,
        "operation_id": "broker-client-1",
    }))


def test_broker_client_can_be_created_directly_from_group_without_server(helper_setup):
    helper, _, _, api, *_ = helper_setup

    created = helper.handle(request("broker.client.create", {
        "group_id": "group-1",
        "group_ids": ["group-1"],
        "display_name": "Direct group key",
    }))

    assert created["ok"] is True
    assert created["result"]["client"]["server_id"] is None
    assert created["result"]["client"]["group_id"] == "group-1"
    assert api.client_add_calls[-1][1]["email"] == "client-1"


def test_broker_client_lifecycle_quota_attach_detach_and_render(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    server_id = create_server(helper)
    assert helper.handle(request("group.create", {"display_name": "Custom EU"}))["ok"] is True

    created = create_client(helper, server_id, ["group-1", "group-4", "group-6"])

    assert created["ok"] is True
    client = created["result"]["client"]
    assert client["client_id"] == "client-1"
    assert client["server_id"] == server_id
    assert client["group_id"] == "group-1"
    assert client["group_ids"] == ["group-1", "group-4", "group-6"]
    assert client["traffic_limit_bytes"] == 2_500_000_000
    assert client["limit_ip"] == 3
    assert client["enabled"] is True
    assert api.client_add_calls[-1][1]["totalGB"] == 3
    assert isinstance(api.client_add_calls[-1][1]["totalGB"], int)
    assert "total" not in api.client_add_calls[-1][1]
    assert api.client_add_calls[-1][1]["expiryTime"] == 1798761600000
    assert api.attach_calls[-2:] == [("client-1", api.inbounds[3]["id"]), ("client-1", api.inbounds[5]["id"])]
    listed = helper.handle(request("broker.client.list"))
    assert len(listed["result"]["clients"]) == 1
    assert listed["result"]["clients"][0]["traffic_limit_bytes"] == 2_500_000_000
    assert "client_uuid" not in json.dumps(listed)
    assert "sub_id" not in json.dumps(listed)

    attached = helper.handle(request("broker.client.attach", {
        "client_id": "client-1", "group_ids": ["group-1", "group-2", "group-4", "group-6"],
    }))
    assert attached["result"]["changed"] is True
    detached = helper.handle(request("broker.client.detach", {
        "client_id": "client-1", "group_ids": ["group-4"],
    }))
    assert detached["result"]["group_ids"] == ["group-1", "group-2", "group-6"]
    state = helper.additional_state.load()[("group-1", "client-1")]
    identity = (state.client_uuid, state.sub_id)
    updated = helper.handle(request("broker.client.update", {
        "client_id": "client-1",
        "traffic_limit_bytes": 1_000_000_000,
        "expiry_at": "2027-02-01T00:00:00Z",
        "limit_ip": 1,
        "enabled": False,
    }))
    assert updated["result"]["changed"] is True
    assert identity == (state.client_uuid, state.sub_id)

    raw = helper.handle(request("broker.render", {"client_id": "client-1", "format": "raw"}))
    xray = helper.handle(request("broker.render", {"client_id": "client-1", "format": "xray.json"}))
    sing = helper.handle(request("broker.render", {"client_id": "client-1", "format": "sing-box.json"}))
    assert raw["ok"] is True and xray["ok"] is True and sing["ok"] is True
    assert raw["result"]["group_ids"] == ["group-1", "group-2", "group-6"]
    assert raw["result"]["content"].count("vless://") == 3
    assert raw["result"]["content"].index("group-1") < raw["result"]["content"].index("group-2") < raw["result"]["content"].index("group-6")
    assert state.client_uuid in raw["result"]["content"]
    assert "fake-private" not in raw["result"]["content"]
    assert "hwid" not in raw["result"]["content"].lower()
    for document in (xray["result"]["content"], sing["result"]["content"]):
        assert "privateKey" not in document
        assert "private_key" not in document
        assert "urltest" not in document.lower()
        assert "observatory" not in document.lower()
        assert "selector" not in document
    assert raw["result"]["content"] == helper.handle(request("broker.render", {
        "client_id": "client-1", "format": "raw"
    }))["result"]["content"]

    token = helper.handle(request("broker.token.create", {
        "client_id": "client-1",
        "group_ids": ["group-1", "group-2", "group-6"],
        "formats": ["raw", "xray.json", "sing-box.json"],
        "digest": "a" * 64,
        "expires_at": "2027-03-01T00:00:00Z",
        "operation_id": "broker-token-1",
    }))
    assert token["ok"] is True
    assert token["result"]["token"]["token_id"] == "token-1"
    assert token["result"]["token"]["export_id"] == "export-1"
    assert "a" * 64 not in json.dumps(token)
    operations = helper.operations.path.read_text(encoding="utf-8")
    assert "a" * 64 not in operations

    rotated = helper.handle(request("broker.token.rotate", {
        "token_id": "token-1", "digest": "b" * 64, "expires_at": "2027-04-01T00:00:00Z",
    }))
    assert rotated["result"]["token"]["token_id"] == "token-2"
    tokens = helper.handle(request("broker.token.list"))
    assert tokens["result"]["tokens"][0]["digest_sha256"] == "a" * 64
    assert any(item["revoked_at"] for item in tokens["result"]["tokens"] if item["token_id"] == "token-1")
    assert "b" * 64 not in json.dumps(rotated)

    revoked = helper.handle(request("broker.client.revoke", {
        "client_id": "client-1", "confirm": True,
    }))
    assert revoked["result"]["changed"] is True
    assert revoked["result"]["revoked_tokens"] == 1
    current = helper.additional_state.load()[("group-1", "client-1")]
    assert current.client_uuid == state.client_uuid
    assert current.sub_id == state.sub_id
    clients = [
        client for inbound in api.inbounds
        for client in json.loads(inbound["settings"])["clients"]
        if client["email"] == "client-1"
    ]
    assert all(client["enable"] is False for client in clients)
    assert all(client["id"] == state.client_uuid for client in clients)
    assert all(client["subId"] == state.sub_id for client in clients)


def test_broker_delete_removes_actual_client_metadata_and_state(helper_setup):
    helper, _, _, api, *_ = helper_setup
    server_id = create_server(helper)
    created = create_client(helper, server_id)
    assert created["ok"] is True

    deleted = helper.handle(request("broker.client.delete", {
        "client_id": "client-1", "confirm": True,
    }))

    assert deleted["ok"] is True
    assert deleted["result"]["deleted"] is True
    assert helper.handle(request("broker.client.list"))["result"]["clients"] == []
    assert ("group-1", "client-1") not in helper.additional_state.load()
    assert not [
        client for inbound in api.inbounds
        for client in json.loads(inbound["settings"])["clients"]
        if client["email"] == "client-1"
    ]


def test_broker_revoke_after_primary_group_was_deleted(helper_setup):
    helper, _, _, api, *_ = helper_setup
    server_id = create_server(helper)
    created = create_client(helper, server_id)
    assert created["ok"] is True

    deleted = helper.handle(request("group.delete", {
        "group_id": "group-1", "expected_active_id": "generation-1", "confirm": True,
    }))
    assert deleted["ok"] is True
    revoked = helper.handle(request("broker.client.revoke", {
        "client_id": "client-1", "confirm": True,
    }))

    assert revoked["ok"] is True
    assert revoked["result"]["changed"] is True
    listed = helper.handle(request("broker.client.list"))
    assert listed["result"]["clients"][0]["enabled"] is False
    clients = [
        client for inbound in api.inbounds
        for client in json.loads(inbound["settings"])["clients"]
        if client["email"] == "client-1"
    ]
    assert clients
    assert all(client["enable"] is False for client in clients)


def test_broker_revoke_when_all_group_inbounds_are_gone(helper_setup):
    helper, _, _, api, *_ = helper_setup
    server_id = create_server(helper)
    created = create_client(helper, server_id)
    assert created["ok"] is True
    api.inbounds = []

    revoked = helper.handle(request("broker.client.revoke", {
        "client_id": "client-1", "confirm": True,
    }))

    assert revoked["ok"] is True
    assert api.client_update_calls == []
    listed = helper.handle(request("broker.client.list"))
    assert listed["result"]["clients"][0]["enabled"] is False


def test_broker_create_partial_resume_and_fail_closed_render(helper_setup):
    helper, _, _, api, *_ = helper_setup
    server_id = create_server(helper)
    original_attach = api.attach_client
    calls = []

    def fail_once(email, inbound_id):
        calls.append((email, inbound_id))
        if len(calls) == 1:
            raise RuntimeError("fake attach failure")
        return original_attach(email, inbound_id)

    api.attach_client = fail_once
    failed = create_client(helper, server_id)
    assert failed["error"]["code"] == "xui_error"

    api.attach_client = original_attach
    resumed = create_client(helper, server_id)
    assert resumed["ok"] is True
    assert resumed["result"]["client"]["client_id"] == "client-1"
    assert len(api.client_add_calls) == 1
    attached_groups = {
        group for group, _, _ in helper.broker.manager._occurrences("client-1")
    }
    assert attached_groups == {"group-1", "group-4"}

    api.inbounds[0]["settings"] = json.dumps({
        "clients": [],
        "decryption": "none",
        "fallbacks": [],
    })
    rendered = helper.handle(request("broker.render", {"client_id": "client-1", "format": "raw"}))
    assert rendered["error"]["code"] == "xui_error"


def test_broker_client_list_reads_the_panel_once_for_the_whole_list(helper_setup):
    helper, _, _, api, *_ = helper_setup
    server_id = create_server(helper)
    for index in range(3):
        created = helper.handle(request("broker.client.create", {
            "server_id": server_id,
            "group_id": "group-1",
            "group_ids": ["group-1"],
            "display_name": f"Key {index + 1}",
            "operation_id": f"broker-client-{index + 1}",
        }))
        assert created["ok"] is True

    before = api.list_calls
    listed = helper.handle(request("broker.client.list"))
    assert listed["ok"] is True
    assert len(listed["result"]["clients"]) == 3
    assert api.list_calls - before == 1
