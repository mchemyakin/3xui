import copy
import json
import threading
from pathlib import Path

import pytest

from sota_3xui_gateway.cli import load_staged_generation
from sota_3xui_gateway.gateway import build_gateway
from sota_3xui_gateway.helper_api import HelperAPI, SING_BOX_SERVICE
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.sources import SotaProvider
from sota_3xui_gateway.state import GenerationStore
from sota_3xui_gateway.xui import XuiStateStore
from tests.conftest import TEST_VLESS_UUID, make_snapshots, write_sotaexport
from tests.test_local_override import fake_override
from tests.test_xui import (
    FakeKeyRunner,
    FakeXuiApi,
    apply_with_fakes,
    fake_connection,
    write_config,
)


class FakeApi(FakeXuiApi):
    def __init__(self, inbounds=None):
        super().__init__(inbounds)
        self.client_update_calls = []
        self.inbound_update_calls = []
        self.xray_template = None
        self.xray_config_path = None
        self.template_update_calls = []
        self.attach_calls = []
        self.detach_calls = []
        self.migration_events = []

    def attach_client(self, email, inbound_id):
        self.attach_calls.append((email, inbound_id))
        self.migration_events.append(("attach", email, inbound_id))
        if any(
            client.get("email") == email
            for inbound in self.inbounds
            for client in json.loads(inbound["settings"])["clients"]
            if inbound["id"] == inbound_id
        ):
            return
        source_client = next(
            copy.deepcopy(client)
            for inbound in self.inbounds
            for client in json.loads(inbound["settings"])["clients"]
            if client.get("email") == email
        )
        target = next(item for item in self.inbounds if item["id"] == inbound_id)
        settings = json.loads(target["settings"])
        settings["clients"].append(source_client)
        target["settings"] = json.dumps(settings)

    def detach_client(self, email, inbound_ids):
        self.detach_calls.append((email, list(inbound_ids)))
        self.migration_events.append(("detach", email, list(inbound_ids)))
        for inbound in self.inbounds:
            if inbound["id"] not in inbound_ids:
                continue
            settings = json.loads(inbound["settings"])
            settings["clients"] = [
                client for client in settings["clients"]
                if client.get("email") != email
            ]
            inbound["settings"] = json.dumps(settings)

    def get_xray_template(self):
        return copy.deepcopy(self.xray_template), "https://example.test/generate_204"

    def update_xray_template(self, template, test_url):
        self.template_update_calls.append((copy.deepcopy(template), test_url))
        self.xray_template = copy.deepcopy(template)
        self.xray_config_path.write_text(json.dumps(template), encoding="utf-8")

    def update_inbound(self, inbound_id, inbound):
        self.inbound_update_calls.append((inbound_id, copy.deepcopy(inbound)))
        index = next(
            index for index, item in enumerate(self.inbounds)
            if item["id"] == inbound_id
        )
        updated = copy.deepcopy(inbound)
        updated["id"] = inbound_id
        updated["tag"] = self.inbounds[index].get("tag")
        self.inbounds[index] = updated

    def update_client(self, inbound_id, client):
        self.client_update_calls.append((inbound_id, copy.deepcopy(client)))
        for inbound in self.inbounds:
            settings = json.loads(inbound["settings"])
            clients = settings["clients"]
            index = next(
                (index for index, item in enumerate(clients) if item["email"] == client["email"]),
                None,
            )
            if index is not None:
                clients[index] = copy.deepcopy(client)
                inbound["settings"] = json.dumps(settings)


class FakeLatencySidecar:
    def prepare(self, proxy_url, local_auth):
        return None

    def ensure_running(self):
        return None

    def rollback(self):
        return None

    def stop(self, remove_config=False):
        return None

    def status(self, configured):
        return type("Status", (), {"dto": lambda self: {
            "configured": configured,
            "state": "running",
        }})()


class FakeDeployment:
    def __init__(self, path, initial):
        self.sing_box_config_path = path
        self.custom_xray_config_path = path.parent / "custom-xray.json"
        path.write_bytes(initial)
        self.restarts = []
        self.checks = []
        self.installs = 0
        self.fail_checks = 0
        self.fail_verifies = 0

    def check_sing_box(self, content):
        document = json.loads(content)
        assert "outbounds" in document
        self.checks.append(content)
        if self.fail_checks:
            self.fail_checks -= 1
            raise HelperError("validation_failed")

    def read_sing_box(self):
        return self.sing_box_config_path.read_bytes()

    def install_sing_box(self, content):
        self.installs += 1
        self.sing_box_config_path.write_bytes(content)

    def remove_sing_box(self):
        self.sing_box_config_path.unlink(missing_ok=True)

    def read_custom_xray(self):
        try:
            return self.custom_xray_config_path.read_bytes()
        except FileNotFoundError:
            return None

    def install_custom_xray(self, content):
        self.custom_xray_config_path.write_bytes(content)

    def remove_custom_xray(self):
        self.custom_xray_config_path.unlink(missing_ok=True)

    def restart(self, service):
        self.restarts.append(service)

    def status(self, service):
        return {"service": service, "active": True, "state": "active"}

    def verify(self, service):
        if self.fail_verifies:
            self.fail_verifies -= 1
            raise HelperError("deployment_failed")
        return self.status(service)


class FakeBackups:
    def __init__(self, root):
        self.root = root
        self.created = []

    def create(self):
        item = {
            "backup_id": f"backup-{len(self.created) + 1}",
            "created_at": "2026-01-01T00:00:00Z",
            "has_database": True,
            "has_xray_config": True,
            "has_sing_box_config": True,
            "size_bytes": 123,
        }
        self.created.append(item)
        return copy.deepcopy(item)

    def list(self):
        return copy.deepcopy(list(reversed(self.created)))

    def aggregate(self):
        return {
            "count": len(self.created),
            "size_bytes": 123 * len(self.created),
            "latest_backup_id": self.created[-1]["backup_id"] if self.created else None,
        }


def request(method, params=None, request_id="req-1"):
    return {"version": 1, "id": request_id, "method": method, "params": params or {}}


@pytest.fixture
def helper_setup(tmp_path, fake_generation):
    state_root = tmp_path / "state"
    store = GenerationStore(state_root)
    store.stage("generation-1", fake_generation)
    store.stage("generation-2", make_snapshots(revision="offline-r2"))
    store.activate("generation-1")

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
    override_path = state_root / "local-override.json"
    poland_config = tmp_path / "poland.json"
    initial = b'{"initial":true}\n'
    deployment = FakeDeployment(tmp_path / "sing-box.json", initial)
    backups = FakeBackups(tmp_path / "backups")
    helper = HelperAPI(
        state_root,
        deployment=deployment,
        backups=backups,
        xui_api=api,
        xui_connection=fake_connection(),
        poland_override_path=override_path,
        poland_config_path=poland_config,
        xray_config_path=config_path,
        xray_key_runner=FakeKeyRunner(),
        xray_test_runner=lambda arguments: "",
    )
    helper.latency.settings_store.sidecar = FakeLatencySidecar()
    return helper, deployment, backups, api, override_path, poland_config


def test_catalog_is_sanitized_and_has_stable_defaults(helper_setup):
    helper = helper_setup[0]

    response = helper.handle(request("upstream.catalog"))

    assert response["ok"] is True
    result = response["result"]
    assert result["active_generation_id"] == "generation-1"
    assert len(result["generations"]) == 2
    first_group = result["generations"][0]["groups"][0]
    selected = result["selections"][first_group["group_id"]]
    default_country = next(item for item in first_group["countries"] if item["default"])
    assert default_country["country_id"] == selected["country_id"]
    default_server = next(item for item in default_country["servers"] if item["default"])
    assert default_server["node_id"] == selected["node_id"] == default_server["tag"]
    assert {item["test_status"] for item in default_country["servers"]} == {"not_tested"}
    serialized = json.dumps(response)
    assert TEST_VLESS_UUID not in serialized
    assert default_server["address"] == "192.0.2.10"
    assert "test-public-key" not in serialized
    assert "server" not in default_server
    assert "uuid" not in default_server


def test_import_uses_documents_without_network_and_preserves_active(
    helper_setup, tmp_path, monkeypatch
):
    helper = helper_setup[0]
    export = tmp_path / "cache"
    snapshots = make_snapshots(revision="offline-import")
    write_sotaexport(export, snapshots)
    documents = {
        "connection_list": json.loads((export / "connection-list.json").read_text()),
        "sing_box_outbounds": json.loads((export / "sing-box-outbounds.json").read_text()),
        "generation_id": "imported-generation",
        "require_115": False,
        "operation_id": "completed-web-job-1",
    }
    monkeypatch.setattr(
        SotaProvider, "load",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network provider called")),
    )

    response = helper.handle(request("generation.import", documents))

    assert response["ok"] is True
    assert response["result"]["generation_id"] == "imported-generation"
    assert response["result"]["active_generation_id"] == "generation-1"
    assert helper.generations.active_id() == "generation-1"
    assert helper.generations.load_snapshots("imported-generation")
    replay = helper.handle(request("generation.import", documents))
    assert replay == response
    assert not list((helper.state_root / "tmp").glob("import-*"))
    assert TEST_VLESS_UUID not in json.dumps(response)
    assert "192.0.2." not in json.dumps(response)
    operations = helper.operations.path.read_text(encoding="utf-8")
    assert TEST_VLESS_UUID not in operations
    assert "192.0.2." not in operations
    assert "test-public-key" not in operations


def test_import_rejects_malformed_and_oversized_documents(helper_setup, monkeypatch):
    helper = helper_setup[0]
    malformed = helper.handle(request("generation.import", {
        "connection_list": [], "sing_box_outbounds": {},
    }))
    assert malformed["ok"] is False
    assert malformed["error"]["code"] == "validation_failed"
    monkeypatch.setattr("sota_3xui_gateway.helper_api.MAX_IMPORT_DOCUMENT_BYTES", 8)
    oversized = helper.handle(request("generation.import", {
        "connection_list": {"oversized": "x" * 100},
        "sing_box_outbounds": [],
    }))
    assert oversized["error"]["code"] == "request_too_large"
    assert helper.generations.active_id() == "generation-1"


def test_stale_apply_stops_before_check_backup_or_write(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]

    response = helper.handle(request("generation.apply", {
        "generation_id": "generation-2", "expected_active_id": "missing",
    }))

    assert response["error"]["code"] == "stale_conflict"
    assert deployment.checks == []
    assert deployment.restarts == []
    assert backups.created == []
    assert helper.generations.active_id() == "generation-1"


def test_apply_and_rollback_preserve_clients_with_absent_local_override(helper_setup):
    helper, deployment, backups, api, override_path, poland_config = helper_setup
    protected_paths = [
        helper.xui_state.path,
        helper.xui_state.root / "subscriptions.json",
    ]
    before = {path: path.read_bytes() for path in protected_paths}
    initial_add_calls = len(api.add_calls)

    applied = helper.handle(request("generation.apply", {
        "generation_id": "generation-2", "expected_active_id": "generation-1",
    }))
    assert applied["ok"] is True
    assert applied["result"]["active_generation_id"] == "generation-2"
    assert applied["result"]["previous_generation_id"] == "generation-1"
    assert deployment.restarts == [SING_BOX_SERVICE]
    assert len(backups.created) == 1
    assert all(path.read_bytes() == content for path, content in before.items())

    rolled_back = helper.handle(request("generation.rollback", {
        "expected_active_id": "generation-2",
    }))
    assert rolled_back["ok"] is True
    assert rolled_back["result"]["active_generation_id"] == "generation-1"
    assert deployment.restarts == [SING_BOX_SERVICE, SING_BOX_SERVICE]
    assert all(path.read_bytes() == content for path, content in before.items())
    assert len(api.add_calls) == initial_add_calls
    assert not override_path.exists()
    assert not poland_config.exists()


def test_validation_failure_does_not_backup_install_or_activate(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    original = deployment.read_sing_box()
    deployment.fail_checks = 1

    response = helper.handle(request("generation.apply", {
        "generation_id": "generation-2", "expected_active_id": "generation-1",
    }))

    assert response["error"]["code"] == "validation_failed"
    assert deployment.read_sing_box() == original
    assert deployment.restarts == []
    assert backups.created == []
    assert helper.generations.active_id() == "generation-1"


def test_failed_verify_recovers_previous_config_and_pointer(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    original = deployment.read_sing_box()
    deployment.fail_verifies = 1

    response = helper.handle(request("generation.apply", {
        "generation_id": "generation-2", "expected_active_id": "generation-1",
    }))

    assert response["error"]["code"] == "deployment_failed"
    assert deployment.read_sing_box() == original
    assert deployment.restarts == [SING_BOX_SERVICE, SING_BOX_SERVICE]
    assert deployment.installs == 2
    assert len(backups.created) == 1
    assert helper.generations.active_id() == "generation-1"


def test_selection_persists_reopens_and_noop_does_not_restart(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    snapshot = next(
        item for item in load_staged_generation(helper.generations, "generation-1")
        if item.group_id == "group-1"
    )
    default_country = helper._selections_for("generation-1")["group-1"]["country_id"]
    country = next(item for item in snapshot.countries if item.country_id != default_country)
    node_id = country.outbounds[0]["tag"]

    selected = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": country.country_id,
        "node_id": node_id, "expected_active_id": "generation-1",
    }))
    assert selected["ok"] is True and selected["result"]["changed"] is True
    assert deployment.restarts == [SING_BOX_SERVICE]
    persisted = type(helper.selections)(helper.selections.root).load()["generation-1"]["group-1"]
    assert persisted == {"country_id": country.country_id, "node_id": node_id}
    config = json.loads(deployment.read_sing_box())
    assert next(item for item in config["outbounds"] if item["tag"] == "sota-group-1")[
        "default"
    ] == node_id

    noop = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": country.country_id,
        "node_id": node_id, "expected_active_id": "generation-1",
    }))
    assert noop["result"]["changed"] is False
    assert len(deployment.restarts) == 1
    assert len(backups.created) == 1


def test_selection_rejects_cross_group_country_and_unknown_node(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    cross_group = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "DE", "node_id": "fake-node",
        "expected_active_id": "generation-1",
    }))
    unknown_node = helper.handle(request("selection.set", {
        "group_id": "group-1", "country_id": "LV", "node_id": "fake-node",
        "expected_active_id": "generation-1",
    }))
    assert cross_group["error"]["code"] == "invalid_request"
    assert unknown_node["error"]["code"] == "invalid_request"
    assert deployment.checks == [] and backups.created == []


def test_client_crud_core_protection_and_subscription_reveal(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    created = helper.handle(request("client.create", {
        "group_id": "group-4", "email": "laptop",
    }))
    assert created["ok"] is True
    client_id = "additional:group-4:laptop"
    assert created["result"]["client"]["client_id"] == client_id
    assert len(api.client_add_calls) == 1

    listed = helper.handle(request("client.list"))
    assert listed["ok"] is True
    assert len(listed["result"]["clients"]) == 6
    serialized = json.dumps(listed["result"])
    assert "subId" not in serialized and '"id"' not in serialized
    assert "client_uuid" not in serialized and "settings" not in serialized

    core_disable = helper.handle(request("client.set_enabled", {
        "client_id": "core:group-1", "enabled": False,
    }))
    core_delete = helper.handle(request("client.delete", {"client_id": "core:group-1"}))
    assert core_disable["error"]["code"] == "core_protected"
    assert core_delete["error"]["code"] == "core_protected"

    disabled = helper.handle(request("client.set_enabled", {
        "client_id": client_id, "enabled": False,
    }))
    assert disabled["result"]["client"]["enabled"] is False
    update = api.client_update_calls[0][1]
    original = api.client_add_calls[0][1]
    assert {key: value for key, value in update.items() if key != "enable"} == {
        key: value for key, value in original.items() if key != "enable"
    }
    noop = helper.handle(request("client.set_enabled", {
        "client_id": client_id, "enabled": False,
    }))
    assert noop["result"]["changed"] is False
    assert len(api.client_update_calls) == 1

    subscriptions = helper.handle(request("subscription.list"))
    assert subscriptions["ok"] is True
    assert "http" not in json.dumps(subscriptions)
    revealed = helper.handle(request("subscription.reveal", {
        "client_id": client_id, "format": "raw",
    }))
    assert revealed["result"]["url"].endswith(
        helper.additional_state.load()[("group-4", "laptop")].sub_id
    )
    assert revealed["result"]["format"] == "raw"

    deleted = helper.handle(request("client.delete", {"client_id": client_id}))
    assert deleted["result"]["deleted"] is True
    assert ("group-4", "laptop") not in helper.additional_state.load()
    remaining = helper.handle(request("subscription.list"))
    assert client_id not in json.dumps(remaining)
    assert helper.xui_state.load().keys() == {f"group-{index}" for index in range(1, 6)}
    assert len(backups.created) == 3


def test_create_requires_globally_unique_email(helper_setup):
    helper, _, backups, *_ = helper_setup[0:3]
    first = helper.handle(request("client.create", {
        "group_id": "group-1", "email": "shared-device",
    }))
    second = helper.handle(request("client.create", {
        "group_id": "group-2", "email": "shared-device",
    }))
    assert first["ok"] is True
    assert second["error"]["code"] == "conflict"
    assert len(backups.created) == 1


def test_backup_status_and_service_whitelist(helper_setup):
    helper, deployment, backups, *_ = helper_setup[0:3]
    created = helper.handle(request("backup.create"))
    assert created["result"]["backup"]["backup_id"] == "backup-1"
    listed = helper.handle(request("backup.list"))
    assert listed["result"]["backups"] == backups.list()
    status = helper.handle(request("system.status"))
    assert status["result"]["active_generation_id"] == "generation-1"
    assert status["result"]["previous_generation_id"] is None
    assert status["result"]["poland_override"] == {"enabled": False}
    assert status["result"]["backups"]["count"] == 1

    assert helper.handle(request("service.restart", {
        "service": "x-ui", "confirm": True,
    }))["error"]["code"] == "invalid_request"
    assert helper.handle(request("service.restart", {
        "service": "sota-sing-box;id", "confirm": True,
    }))["error"]["code"] == "invalid_request"
    assert helper.handle(request("service.restart", {
        "service": "sota-xray-poland", "confirm": False,
    }))["error"]["code"] == "invalid_request"
    restarted = helper.handle(request("service.restart", {
        "service": "sota-xray-poland", "confirm": True,
    }))
    assert restarted["ok"] is True
    assert deployment.restarts == ["sota-xray-poland"]
    assert helper.handle(request("node.test"))["error"]["code"] == "unsupported"


def test_idempotent_mutation_replay_and_payload_conflict(helper_setup):
    helper, _, backups, *_ = helper_setup[0:3]
    first = helper.handle(request("backup.create", {"operation_id": "web-job-1"}))
    second = helper.handle(request("backup.create", {"operation_id": "web-job-1"}))
    conflict = helper.handle(request("backup.create", {
        "operation_id": "web-job-1", "unexpected": True,
    }))
    assert first["result"] == second["result"]
    assert len(backups.created) == 1
    assert conflict["error"]["code"] == "conflict"


def test_concurrent_generation_mutations_are_serialized(helper_setup):
    helper = helper_setup[0]
    helper.generations.stage("generation-3", make_snapshots(revision="offline-r3"))
    barrier = threading.Barrier(3)
    responses = []

    def apply(target):
        barrier.wait()
        responses.append(helper.handle(request("generation.apply", {
            "generation_id": target, "expected_active_id": "generation-1",
        }, request_id=target)))

    threads = [threading.Thread(target=apply, args=(target,)) for target in ("generation-2", "generation-3")]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(response["ok"] for response in responses) == 1
    failure = next(response for response in responses if not response["ok"])
    assert failure["error"]["code"] == "stale_conflict"
    assert helper.generations.active_id() in {"generation-2", "generation-3"}


def test_unknown_methods_and_injection_shapes_have_sanitized_errors(helper_setup):
    helper = helper_setup[0]
    unknown = helper.handle(request("xui.apply", {"path": "/etc/passwd"}))
    injection = helper.handle(request("service.restart", {
        "service": "sota-sing-box$(id)", "confirm": True,
    }))
    assert unknown["error"]["code"] == "unknown_method"
    assert injection["error"]["code"] == "invalid_request"
    for response in (unknown, injection):
        assert "/etc/passwd" not in json.dumps(response)
        assert "$(id)" not in json.dumps(response)
        assert set(response["error"]) == {"code", "message"}


def test_local_override_is_optional_and_legacy_service_may_be_inactive(
    helper_setup, tmp_path
):
    helper, deployment, _, _, override_path, poland_config = helper_setup
    deployment.status = lambda service: {
        "service": service,
        "active": service != "sota-xray-poland",
        "state": "active" if service != "sota-xray-poland" else "inactive",
    }

    status = helper.handle(request("system.status"))

    assert status["ok"] is True
    assert status["result"]["poland_override"] == {"enabled": False}
    legacy = status["result"]["services"]["sota-xray-poland"]
    assert legacy["active"] is False
    assert legacy["state"] == "inactive"
    assert "degraded" not in legacy
    assert not override_path.exists()
    assert not poland_config.exists()

    override = fake_override(tmp_path)
    override_path.write_text(json.dumps(override.to_dict()), encoding="utf-8")
    enabled = helper.handle(request("system.status"))
    assert enabled["result"]["poland_override"] == {
        "enabled": True,
        "group_id": "group-3",
        "listen": "127.0.0.1",
        "port": 12120,
    }
    override_path.unlink()
    assert helper.handle(request("system.status"))["result"]["poland_override"] == {
        "enabled": False
    }
