import copy
import json
import os
import sqlite3
import time
import urllib.error
from pathlib import Path

import pytest

from sota_3xui_gateway.cli import main
from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.groups import GROUPS
from sota_3xui_gateway.state import GenerationStore
from sota_3xui_gateway.xui import (
    PUBLIC_PORTS,
    _SESSION_LIFETIME_SECONDS,
    AdditionalClientStore,
    BackupPaths,
    XuiApi,
    XuiConflictError,
    XuiConnection,
    XuiDriftError,
    XuiError,
    XuiStateStore,
    create_backups,
    desired_inbounds,
    ensure_additional_client,
    ensure_client_states,
    merge_xray_config,
    plan_xui_changes,
    reconcile_xui,
    remove_managed_xray_groups,
    rollback_created_inbounds,
)
from tests.conftest import make_snapshots


class FakeXuiApi:
    def __init__(self, inbounds=None):
        self.inbounds = copy.deepcopy(inbounds or [])
        self.list_calls = 0
        self.add_calls = []
        self.delete_calls = []
        self.client_add_calls = []
        self.client_delete_calls = []
        self.list_client_calls = 0

    def list_inbounds(self):
        self.list_calls += 1
        return copy.deepcopy(self.inbounds)

    def add_inbound(self, inbound):
        self.add_calls.append(copy.deepcopy(inbound))
        created = copy.deepcopy(inbound)
        created["id"] = 100 + len(self.inbounds)
        created["tag"] = f"inbound-{created['port']}"
        created["futureTopLevel"] = {"preserved": True}
        settings = json.loads(created["settings"])
        if settings["clients"]:
            settings["clients"][0]["futureClientField"] = "preserved"
        created["settings"] = json.dumps(settings)
        self.inbounds.append(created)

    def delete_inbound(self, inbound_id):
        self.delete_calls.append(inbound_id)
        self.inbounds = [item for item in self.inbounds if item.get("id") != inbound_id]

    def add_client(self, inbound_id, client):
        self.client_add_calls.append((inbound_id, copy.deepcopy(client)))
        inbound = next(item for item in self.inbounds if item["id"] == inbound_id)
        settings = json.loads(inbound["settings"])
        settings["clients"].append(copy.deepcopy(client))
        inbound["settings"] = json.dumps(settings)

    def list_clients(self):
        self.list_client_calls += 1
        result = []
        for inbound in self.inbounds:
            for client in json.loads(inbound["settings"])["clients"]:
                result.append({**copy.deepcopy(client), "inboundIds": [inbound["id"]]})
        return result

    def delete_client(self, email, inbound_id=None):
        self.client_delete_calls.append((email, inbound_id) if inbound_id is not None else email)
        for inbound in self.inbounds:
            if inbound_id is not None and inbound["id"] != inbound_id:
                continue
            settings = json.loads(inbound["settings"])
            settings["clients"] = [item for item in settings["clients"] if item["email"] != email]
            inbound["settings"] = json.dumps(settings)


class FakeKeyRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, arguments):
        self.calls.append(list(arguments))
        number = len(self.calls)
        return (
            f"Private key: fake-private-key-{number}\n"
            f"Public key: fake-public-key-{number}\n"
        )


def fake_connection():
    return XuiConnection(
        username="fake-panel-user",
        password="fake-panel-password",
        panel_port=18443,
        base_path="/fake-base/",
        subscription_port=18444,
        raw_subscription_prefix="https://192.0.2.1:18444/raw/",
        json_subscription_prefix="https://192.0.2.1:18444/json/",
    )


def original_config():
    return {
        "log": {"level": "warning", "unknownLogField": "preserved"},
        "outbounds": [
            {
                "tag": "foreign-direct",
                "protocol": "freedom",
                "settings": {"domainStrategy": "UseIP", "unknown": [1, 2]},
            }
        ],
        "routing": {
            "domainStrategy": "IPIfNonMatch",
            "rules": [
                {
                    "type": "field",
                    "domain": ["example.internal"],
                    "outboundTag": "foreign-direct",
                    "unknownRuleField": {"preserved": True},
                }
            ],
            "unknownRoutingField": [1, 2, 3],
        },
        "unknownTopLevel": {"preserved": True},
    }


def write_config(path, config=None):
    path.write_text(json.dumps(config or original_config()), encoding="utf-8")


def fake_backup(records, directory):
    def backup(database, config, root):
        records.append((database, config, root))
        return BackupPaths(directory, directory / "x-ui.db", directory / "config.json")

    return backup


def apply_with_fakes(
    api,
    integration,
    store,
    config_path,
    subscription_path,
    key_runner,
    xray_runner,
    backup_records,
    backup_dir,
):
    return reconcile_xui(
        api,
        integration,
        state_store=store,
        connection=fake_connection(),
        xray_config_path=config_path,
        database_path=config_path.parent / "fake.db",
        backup_root=config_path.parent / "backups",
        subscription_path=subscription_path,
        key_runner=key_runner,
        xray_test_runner=xray_runner,
        backup_creator=fake_backup(backup_records, backup_dir),
        dry_run=False,
    )


def state_secrets(states):
    secrets = []
    for state in states.values():
        secrets.extend([
            state.client_uuid,
            state.sub_id,
            state.private_key,
            state.public_key,
            state.short_id,
        ])
    return secrets


def test_plan_has_exactly_five_declarative_vless_reality_inbounds(fake_generation):
    _, integration = build_gateway(fake_generation)
    plan = plan_xui_changes(integration, [])

    assert len(plan) == 5
    assert [item["port"] for item in plan] == list(PUBLIC_PORTS) == [18501, 18502, 18503, 18504, 18505]
    assert [item["group_id"] for item in plan] == [group.group_id for group in GROUPS]
    assert all(item["action"] == "create" for item in plan)
    assert [item["remark"] for item in plan] == [group.group_id for group in GROUPS]


def test_public_port_conflict_stops_before_mutation(fake_generation):
    _, integration = build_gateway(fake_generation)
    foreign = {"id": 9, "remark": "other-service", "port": 18503, "protocol": "vless"}
    with pytest.raises(XuiConflictError, match="unmanaged"):
        plan_xui_changes(integration, [foreign])


def test_dry_run_has_zero_state_key_backup_config_or_api_mutation(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    state_root = tmp_path / "absent-state"

    def forbidden(*args, **kwargs):
        raise AssertionError("dry-run attempted a mutation or executable call")

    result = reconcile_xui(
        api,
        integration,
        state_store=XuiStateStore(state_root),
        connection=fake_connection(),
        xray_config_path=tmp_path / "absent-config.json",
        key_runner=forbidden,
        xray_test_runner=forbidden,
        backup_creator=forbidden,
    )

    assert result["applied"] is False
    assert result["changed"] is True
    assert len(result["actions"]) == 5
    assert api.list_calls == 1
    assert api.add_calls == []
    assert not state_root.exists()


def test_apply_add_then_noop_is_stable_after_reopen_and_provider_rebuild(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "state" / "xui")
    config_path = tmp_path / "config.json"
    subscription_path = tmp_path / "state" / "xui" / "subscriptions.json"
    write_config(config_path)
    key_runner = FakeKeyRunner()
    xray_calls = []
    backups = []

    first = apply_with_fakes(
        api,
        integration,
        store,
        config_path,
        subscription_path,
        key_runner,
        lambda arguments: xray_calls.append(list(arguments)) or "",
        backups,
        tmp_path / "backup-1",
    )

    assert first["created_groups"] == [group.group_id for group in GROUPS]
    assert len(api.add_calls) == 5
    assert len(backups) == 1
    assert len(key_runner.calls) == 5
    assert key_runner.calls == [["x25519"]] * 5
    assert len(xray_calls) == 1
    assert xray_calls[0][:3] == ["run", "-test", "-config"]
    original_states = store.load()
    original_state_bytes = store.path.read_bytes()
    original_subscription_bytes = subscription_path.read_bytes()
    for inbound in api.inbounds:
        settings = json.loads(inbound["settings"])
        stream = json.loads(inbound["streamSettings"])
        assert inbound["protocol"] == "vless"
        assert len(settings["clients"]) == 1
        assert settings["clients"][0]["flow"] == "xtls-rprx-vision"
        assert stream["network"] == "tcp"
        assert stream["security"] == "reality"
        assert stream["realitySettings"]["target"] == "www.google.com:443"
        assert stream["realitySettings"]["serverNames"] == ["www.google.com"]

    def forbidden_runner(*args):
        raise AssertionError("stable no-op must not regenerate keys or retest unchanged Xray")

    def forbidden_backup(*args):
        raise AssertionError("unchanged no-op must not make another backup")

    reopened = XuiStateStore(tmp_path / "state" / "xui")
    second = reconcile_xui(
        api,
        integration,
        state_store=reopened,
        connection=fake_connection(),
        xray_config_path=config_path,
        subscription_path=subscription_path,
        key_runner=forbidden_runner,
        xray_test_runner=forbidden_runner,
        backup_creator=forbidden_backup,
        dry_run=False,
    )

    assert second["changed"] is False
    assert second["created_groups"] == []
    assert len(api.add_calls) == 5
    assert reopened.path.read_bytes() == original_state_bytes
    assert subscription_path.read_bytes() == original_subscription_bytes
    assert reopened.load() == original_states
    assert all(item["futureTopLevel"] == {"preserved": True} for item in api.inbounds)
    assert all(
        json.loads(item["settings"])["clients"][0]["futureClientField"] == "preserved"
        for item in api.inbounds
    )

    switched = make_snapshots(revision="offline-r2", provider="sotaexport-cache")
    _, switched_integration = build_gateway(switched)
    rebuilt = desired_inbounds(switched_integration, reopened.load())
    assert rebuilt == desired_inbounds(integration, original_states)
    ensure_client_states(reopened, forbidden_runner)

    sanitized = json.dumps(first) + json.dumps(second) + json.dumps(switched_integration)
    for secret in state_secrets(original_states):
        assert secret not in sanitized


def test_api_object_fields_are_accepted_for_noop(tmp_path, fake_generation):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, store, config_path, tmp_path / "xui" / "subscriptions.json",
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    for inbound in api.inbounds:
        for key in ("settings", "streamSettings", "sniffing"):
            inbound[key] = json.loads(inbound[key])

    plan = plan_xui_changes(integration, api.inbounds, store.load())

    assert [item["action"] for item in plan] == ["no-op"] * 5


def test_additional_client_create_and_noop_preserves_existing_state(tmp_path, fake_generation):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    initial_store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    subscription_path = tmp_path / "xui" / "subscriptions.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, initial_store, config_path, subscription_path,
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    initial_clients = copy.deepcopy(api.inbounds)
    initial_state_bytes = initial_store.path.read_bytes()
    initial_subscription_bytes = subscription_path.read_bytes()
    store = AdditionalClientStore(tmp_path / "additional")

    state, created = ensure_additional_client(api, store, fake_connection(), "group-4", "macbook")
    state_bytes = store.path.read_bytes()
    subscription_bytes = (store.root / "additional-subscriptions.json").read_bytes()
    reopened, noop = ensure_additional_client(api, store, fake_connection(), "group-4", "macbook")

    assert created is True and noop is False
    assert reopened == state
    assert len(api.client_add_calls) == 1
    assert api.list_client_calls == 2
    assert store.path.read_bytes() == state_bytes
    assert (store.root / "additional-subscriptions.json").read_bytes() == subscription_bytes
    assert initial_store.path.read_bytes() == initial_state_bytes
    assert subscription_path.read_bytes() == initial_subscription_bytes
    for before, after in zip(initial_clients, api.inbounds, strict=True):
        before_settings = json.loads(before["settings"])
        after_settings = json.loads(after["settings"])
        if before["remark"] == "group-4":
            assert after_settings["clients"][0] == before_settings["clients"][0]
            assert [item["email"] for item in after_settings["clients"]] == [
                before_settings["clients"][0]["email"], "macbook"
            ]
        else:
            assert after_settings["clients"] == before_settings["clients"]
    assert "macbook" in repr(state)
    assert state.client_uuid not in repr(state)
    assert state.sub_id not in repr(state)


@pytest.mark.parametrize("expired_kind", ["http401", "http403", "http404", "json-session", "securecookie", "json-generic-read-only"])
def test_api_reauthenticates_expired_session_and_refreshes_csrf(expired_kind):
    api = XuiApi(fake_connection())
    api._logged_in = True
    api._csrf = "stale-csrf"
    calls = []

    class Response:
        def __init__(self, document):
            self.document = json.dumps(document).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return self.document

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(api._connection.panel_url)
            calls.append((path, request))
            panel_calls = [item for item in calls if item[0] == "panel/api/inbounds/list"]
            if path == "panel/api/inbounds/list" and len(panel_calls) == 1:
                if expired_kind.startswith("http"):
                    raise urllib.error.HTTPError(
                        request.full_url, int(expired_kind[-3:]), "expired", None, None
                    )
                return Response({"success": False, "msg": (
                    "Something went wrong (securecookie: the value is not valid\n)"
                    if expired_kind == "securecookie"
                    else "Something went wrong" if expired_kind == "json-generic-read-only"
                    else "Session expired"
                )})
            if path == "panel/api/inbounds/list":
                return Response({"success": True, "obj": []})
            if path == "csrf-token":
                login_count = sum(item[0] == "login" for item in calls)
                return Response({"success": True, "obj": f"fresh-csrf-{login_count + 1}"})
            if path == "login":
                return Response({"success": True})
            raise AssertionError(path)

    api._opener = Opener()

    assert api._request("panel/api/inbounds/list", csrf=api._csrf)["success"] is True
    assert [path for path, _ in calls] == [
        "panel/api/inbounds/list", "csrf-token", "login", "csrf-token",
        "panel/api/inbounds/list",
    ]
    assert calls[-1][1].get_header("X-csrf-token") == "fresh-csrf-2"
    assert api._logged_in is True


def test_api_keeps_reauthenticating_when_the_retry_also_fails():
    api = XuiApi(fake_connection())
    api._logged_in = True
    api._csrf = "stale-csrf"
    calls = []

    class Response:
        def __init__(self, document):
            self.document = json.dumps(document).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return self.document

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(api._connection.panel_url)
            calls.append(path)
            if path == "panel/api/inbounds/list":
                raise urllib.error.HTTPError(request.full_url, 404, "not found", None, None)
            if path == "csrf-token":
                return Response({"success": True, "obj": "fresh-csrf"})
            if path == "login":
                return Response({"success": True})
            raise AssertionError(path)

    api._opener = Opener()

    with pytest.raises(XuiError, match="HTTP 404"):
        api.list_inbounds()
    assert api._logged_in is False
    assert calls.count("login") == 1

    with pytest.raises(XuiError, match="HTTP 404"):
        api.list_inbounds()
    assert api._logged_in is False
    assert calls.count("login") > 1


def test_api_rotates_the_session_before_the_panel_ttl_expires():
    assert _SESSION_LIFETIME_SECONDS < 6 * 60 * 60
    api = XuiApi(fake_connection())
    api._logged_in = True
    api._csrf = "stale-csrf"
    api._auth_acquired_at = time.monotonic()
    calls = []

    class Response:
        def __init__(self, document):
            self.document = json.dumps(document).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return self.document

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(api._connection.panel_url)
            calls.append(path)
            if path == "csrf-token":
                return Response({"success": True, "obj": "fresh-csrf"})
            if path == "login":
                return Response({"success": True})
            raise AssertionError(path)

    api._opener = Opener()

    api._login()
    assert calls == []
    assert api._csrf == "stale-csrf"

    api._auth_acquired_at = time.monotonic() - _SESSION_LIFETIME_SECONDS
    api._login()
    assert calls == ["csrf-token", "login", "csrf-token"]
    assert api._csrf == "fresh-csrf"
    assert api._logged_in is True
    assert time.monotonic() - api._auth_acquired_at < 1


def test_api_does_not_reauthenticate_ordinary_api_validation_errors():
    api = XuiApi(fake_connection())
    api._logged_in = True
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return b'{"success":false,"msg":"Port already used"}'

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            return Response()

    api._opener = Opener()

    with pytest.raises(XuiError, match="unsuccessful"):
        api.add_inbound({"remark": "fake", "port": 18506})
    assert len(calls) == 1
    assert api._logged_in is True


@pytest.mark.parametrize("failure", ["http500", "network"])
def test_api_does_not_retry_network_or_server_failures(failure):
    api = XuiApi(fake_connection())
    api._logged_in = True
    api._csrf = "existing-csrf"
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            if failure == "http500":
                raise urllib.error.HTTPError(request.full_url, 500, "failed", None, None)
            raise OSError("offline")

    api._opener = Opener()

    with pytest.raises(XuiError):
        api.list_inbounds()
    assert len(calls) == 1
    assert api._logged_in is True


def test_client_api_methods_use_official_payloads(monkeypatch):
    calls = []

    def fake_request(self, path, *, method="GET", payload=None, form=None, csrf=None):
        calls.append((path, method, payload, form, csrf))
        return {"success": True, "obj": []}

    monkeypatch.setattr(XuiApi, "_request", fake_request)
    api = XuiApi.__new__(XuiApi)
    api._logged_in = True
    api._auth_acquired_at = time.monotonic()
    api._csrf = "fake-csrf"
    client = {"id": "fake-uuid", "email": "macbook", "subId": "fake-sub-id"}

    api.add_client(42, client)
    assert api.list_clients() == []
    api.update_client(42, client)
    api.delete_client("macbook")

    assert calls[0] == (
        "panel/api/clients/add", "POST",
        {"client": client, "inboundIds": [42]}, None, "fake-csrf",
    )
    assert calls[1][0] == "panel/api/clients/list"
    assert calls[2] == (
        "panel/api/clients/update/macbook?inboundIds=42", "POST",
        client, None, "fake-csrf",
    )
    assert calls[3] == (
        "panel/api/clients/del/macbook", "POST", {}, None, "fake-csrf",
    )
    with pytest.raises(XuiError, match="identity"):
        api.update_client(42, {})
    assert len(calls) == 4


def test_managed_drift_stops_without_finalizing_or_mutating(tmp_path, fake_generation):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    subscription_path = tmp_path / "xui" / "subscriptions.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, store, config_path, subscription_path,
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    original_config = config_path.read_bytes()
    original_state = store.path.read_bytes()
    original_subscription = subscription_path.read_bytes()
    drifted = json.loads(api.inbounds[2]["settings"])
    drifted["clients"][0]["flow"] = "unexpected-flow"
    api.inbounds[2]["settings"] = json.dumps(drifted)
    additions = len(api.add_calls)

    def forbidden(*args):
        raise AssertionError("drift must stop before backup, key generation, or Xray validation")

    with pytest.raises(XuiDriftError, match="group-3") as error:
        reconcile_xui(
            api,
            integration,
            state_store=store,
            connection=fake_connection(),
            xray_config_path=config_path,
            subscription_path=subscription_path,
            key_runner=forbidden,
            xray_test_runner=forbidden,
            backup_creator=forbidden,
            dry_run=False,
        )

    assert "unexpected-flow" not in str(error.value)
    assert len(api.add_calls) == additions
    assert config_path.read_bytes() == original_config
    assert store.path.read_bytes() == original_state
    assert subscription_path.read_bytes() == original_subscription


def test_merge_preserves_foreign_objects_order_and_is_idempotent(tmp_path, fake_generation):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, store, config_path, tmp_path / "xui" / "subscriptions.json",
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    merged = json.loads(config_path.read_text(encoding="utf-8"))

    assert merged["outbounds"][0] == original_config()["outbounds"][0]
    assert merged["routing"]["rules"][len(GROUPS)] == original_config()["routing"]["rules"][0]
    assert merged["routing"]["unknownRoutingField"] == [1, 2, 3]
    assert merged["unknownTopLevel"] == {"preserved": True}
    for group in GROUPS:
        outbound = next(item for item in merged["outbounds"] if item["tag"] == f"{group.tag}-xray")
        server = outbound["settings"]["servers"][0]
        assert outbound["protocol"] == "socks"
        assert server["address"] == "127.0.0.1"
        assert server["port"] == group.port
        rule = next(item for item in merged["routing"]["rules"] if item.get("outboundTag") == outbound["tag"])
        assert rule["inboundTag"] == [f"inbound-{18500 + int(group.group_id[-1])}"]
        assert all(item["protocol"] != "vless" for item in merged["outbounds"])

    assert merge_xray_config(merged, integration, api.inbounds) == merged


def test_merge_inserts_new_managed_rules_before_foreign_catch_all(fake_generation):
    _, integration = build_gateway(fake_generation)
    config = original_config()
    catch_all = {"type": "field", "network": "tcp", "outboundTag": "foreign-direct"}
    config["routing"]["rules"].append(catch_all)
    managed = [
        {
            "remark": f"sota-3xui-{group.group_id}",
            "tag": f"inbound-{18500 + int(group.group_id[-1])}",
        }
        for group in GROUPS
    ]

    merged = merge_xray_config(config, integration, managed)

    assert [rule["outboundTag"] for rule in merged["routing"]["rules"][:len(GROUPS)]] == [
        f"{group.tag}-xray" for group in GROUPS
    ]
    assert merged["routing"]["rules"][len(GROUPS):] == config["routing"]["rules"]


def test_xray_test_failure_does_not_finalize_config_or_subscriptions(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    subscription_path = tmp_path / "xui" / "subscriptions.json"
    write_config(config_path)
    before = config_path.read_bytes()
    backups = []

    def fail_test(arguments):
        states = store.load()
        secret = next(iter(states.values())).private_key
        raise RuntimeError(f"unsafe renderer output: {secret}")

    with pytest.raises(XuiError, match="not finalized") as error:
        apply_with_fakes(
            api, integration, store, config_path, subscription_path,
            FakeKeyRunner(), fail_test, backups, tmp_path / "backup",
        )

    assert len(api.add_calls) == 5
    assert len(backups) == 1
    assert config_path.read_bytes() == before
    assert not subscription_path.exists()
    assert len(store.load()) == 5
    for secret in state_secrets(store.load()):
        assert secret not in str(error.value)


def test_api_add_failure_is_sanitized_and_not_retried(tmp_path, fake_generation):
    _, integration = build_gateway(fake_generation)

    class FailingApi(FakeXuiApi):
        def add_inbound(self, inbound):
            self.add_calls.append(copy.deepcopy(inbound))
            raise RuntimeError(json.dumps(inbound))

    api = FailingApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    write_config(config_path)
    with pytest.raises(XuiError, match="no retry") as error:
        apply_with_fakes(
            api, integration, store, config_path, tmp_path / "xui" / "subscriptions.json",
            FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
        )
    assert len(api.add_calls) == 1
    assert config_path.read_bytes() == json.dumps(original_config()).encode()
    for secret in state_secrets(store.load()):
        assert secret not in str(error.value)


def test_real_sqlite_online_backup_and_permissions(tmp_path):
    database = tmp_path / "source.db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE fake (value TEXT)")
    connection.execute("INSERT INTO fake VALUES ('fake-value')")
    connection.commit()
    config = tmp_path / "config.json"
    write_config(config)

    backup = create_backups(database, config, tmp_path / "backups")
    copied = sqlite3.connect(backup.database)
    assert copied.execute("SELECT value FROM fake").fetchall() == [("fake-value",)]
    copied.close()
    connection.close()
    assert backup.config.read_bytes() == config.read_bytes()
    if os.name == "posix":
        assert backup.directory.stat().st_mode & 0o777 == 0o700
        assert backup.database.stat().st_mode & 0o777 == 0o600
        assert backup.config.stat().st_mode & 0o777 == 0o600


def test_subscription_and_state_permissions_and_secret_urls_not_returned(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "private" / "xui")
    config_path = tmp_path / "config.json"
    subscription_path = store.root / "subscriptions.json"
    write_config(config_path)
    result = apply_with_fakes(
        api, integration, store, config_path, subscription_path,
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    result_text = json.dumps(result)
    subscriptions = json.loads(subscription_path.read_text(encoding="utf-8"))
    assert len(subscriptions["subscriptions"]) == 5
    for entry in subscriptions["subscriptions"]:
        assert entry["raw_url"] not in result_text
        assert entry["json_url"] not in result_text
    if os.name == "posix":
        assert store.root.stat().st_mode & 0o777 == 0o700
        assert store.path.stat().st_mode & 0o777 == 0o600
        assert subscription_path.stat().st_mode & 0o777 == 0o600


def test_provider_switch_requires_zero_xui_calls(tmp_path, fake_generation, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("provider switch called XUI")

    monkeypatch.setattr(XuiApi, "list_inbounds", forbidden)
    monkeypatch.setattr(XuiApi, "add_inbound", forbidden)
    store = GenerationStore(tmp_path / "state")
    store.stage("local-1", fake_generation)
    assert main(["activate", "--state-root", str(store.root), "local-1"]) == 0
    switched = make_snapshots(revision="offline-r2", provider="sotaexport-cache")
    store.stage("cache-2", switched)
    assert main(["activate", "--state-root", str(store.root), "cache-2"]) == 0
    assert store.active_id() == "cache-2"
    assert not (store.root / "xui").exists()
    capsys.readouterr()


def test_rollback_deletes_only_selected_managed_inbounds_and_xray_namespaces(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    foreign = {
        "id": 1,
        "tag": "foreign-9000",
        "remark": "foreign",
        "port": 19000,
        "protocol": "vless",
    }
    api = FakeXuiApi([foreign])
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, store, config_path, store.root / "subscriptions.json",
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    merged = json.loads(config_path.read_text(encoding="utf-8"))

    result = rollback_created_inbounds(api, integration, store, ["group-2", "group-4"])
    reduced = remove_managed_xray_groups(merged, integration, ["group-2", "group-4"])

    assert result["deleted_groups"] == ["group-2", "group-4"]
    assert api.inbounds[0] == foreign
    assert {item["remark"] for item in api.inbounds[1:]} == {
        "group-1", "group-3", "group-5"
    }
    assert reduced["outbounds"][0] == original_config()["outbounds"][0]
    assert reduced["routing"]["rules"][-1] == original_config()["routing"]["rules"][0]
    assert not any(item.get("tag") in {"sota-group-2-xray", "sota-group-4-xray"} for item in reduced["outbounds"])


def test_cli_xui_plan_uses_fake_api_without_state_or_secret_output(
    tmp_path, fake_generation, monkeypatch, capsys
):
    _, integration = build_gateway(fake_generation)
    integration_path = tmp_path / "integration.json"
    integration_path.write_text(json.dumps(integration), encoding="utf-8")
    env_file = tmp_path / "fake.env"
    env_file.write_text(
        "XUI_USERNAME=fake-user\n"
        "XUI_PASSWORD=fake-password\n"
        "XUI_PANEL_PORT=18443\n"
        "XUI_WEB_BASE_PATH=/fake/\n"
        "XUI_SUBSCRIPTION_PORT=18444\n",
        encoding="utf-8",
    )
    api = FakeXuiApi()
    monkeypatch.setattr("sota_3xui_gateway.cli.XuiApi", lambda connection: api)
    state_root = tmp_path / "state"

    assert main([
        "xui-plan",
        "--state-root", str(state_root),
        "--integration", str(integration_path),
        "--env-file", str(env_file),
    ]) == 0

    result_text = capsys.readouterr().out
    result = json.loads(result_text)
    assert result["applied"] is False
    assert len(result["actions"]) == 5
    assert api.list_calls == 1
    assert api.add_calls == []
    assert not state_root.exists()
    assert "fake-user" not in result_text
    assert "fake-password" not in result_text


@pytest.mark.parametrize("public_key_label", ["Password", "Password (PublicKey)"])
def test_new_xray_password_output_is_accepted_as_public_key(tmp_path, public_key_label):
    store = XuiStateStore(tmp_path / "xui")
    calls = []

    def new_format_runner(arguments):
        calls.append(list(arguments))
        return (
            "PrivateKey: fake-private-new-format\n"
            f"{public_key_label}: fake-public-new-format\n"
            "Hash32: fake-ignored-hash\n"
        )

    states = ensure_client_states(store, new_format_runner)
    assert len(calls) == 5
    assert states["group-1"].public_key == "fake-public-new-format"
    assert states["group-1"].private_key == "fake-private-new-format"


def test_xray_template_api_accepts_string_envelope_and_preserves_test_url(monkeypatch):
    calls = []
    template = original_config()

    def fake_request(self, path, *, method="GET", payload=None, form=None, csrf=None):
        calls.append((path, method, payload, form, csrf))
        if path == "panel/api/xray/":
            return {"obj": json.dumps({
                "xraySetting": template,
                "outboundTestUrl": "https://example.test/generate_204",
            })}
        return {"success": True}

    monkeypatch.setattr(XuiApi, "_request", fake_request)
    api = XuiApi.__new__(XuiApi)
    api._logged_in = True
    api._auth_acquired_at = time.monotonic()
    api._csrf = "fake-csrf"

    loaded, test_url = api.get_xray_template()
    api.update_xray_template(loaded, test_url)

    assert loaded == template
    assert calls[0][:3] == ("panel/api/xray/", "POST", {})
    update = calls[1]
    assert update[:2] == ("panel/api/xray/update", "POST")
    assert json.loads(update[3]["xraySetting"]) == template
    assert update[3]["outboundTestUrl"] == "https://example.test/generate_204"
    assert update[4] == "fake-csrf"


def test_connection_rejects_non_loopback_and_does_not_expose_credentials(tmp_path):
    env_file = tmp_path / "fake.env"
    env_file.write_text(
        "XUI_USERNAME=fake-user\n"
        "XUI_PASSWORD='fake password'\n"
        "XUI_PANEL_PORT=18443\n"
        "XUI_WEB_BASE_PATH=/fake/\n"
        "XUI_SUBSCRIPTION_PORT=18444\n",
        encoding="utf-8",
    )
    connection = XuiConnection.from_env(env_file, environ={})
    assert connection.panel_url == "https://127.0.0.1:18443/fake/"
    assert "fake-user" not in repr(connection)
    assert "fake password" not in repr(connection)
    env_only = XuiConnection.from_env(None, environ={
        "XUI_USERNAME": "fake-env-user",
        "XUI_PASSWORD": "fake-env-password",
        "XUI_WEB_BASE_PATH": "/env-only/",
    })
    assert env_only.panel_url == "https://127.0.0.1:18443/env-only/"
    with pytest.raises(XuiError, match="loopback"):
        XuiConnection(username="fake", password="fake", host="192.0.2.1")


def test_legacy_display_remarks_keep_managed_mapping_and_core_emails(
    tmp_path, fake_generation
):
    _, integration = build_gateway(fake_generation)
    api = FakeXuiApi()
    store = XuiStateStore(tmp_path / "xui")
    config_path = tmp_path / "config.json"
    write_config(config_path)
    apply_with_fakes(
        api, integration, store, config_path, store.root / "subscriptions.json",
        FakeKeyRunner(), lambda arguments: "", [], tmp_path / "backup",
    )
    original_clients = [inbound["settings"] for inbound in api.inbounds]
    for inbound in api.inbounds:
        inbound["remark"] = f"sota-3xui-{inbound['remark']}"

    plan = plan_xui_changes(integration, api.inbounds, store.load())
    merged = merge_xray_config(original_config(), integration, api.inbounds)

    assert [item["action"] for item in plan] == ["no-op"] * 5
    assert [item["remark"] for item in plan] == [group.group_id for group in GROUPS]
    assert [inbound["settings"] for inbound in api.inbounds] == original_clients
    for group in GROUPS:
        outbound = next(
            item for item in merged["outbounds"]
            if item["tag"] == f"{group.tag}-xray"
        )
        assert outbound["settings"]["servers"][0]["port"] == group.port
