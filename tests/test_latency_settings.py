import json
from datetime import datetime

from tests.test_custom import link
from sota_3xui_gateway.state import _atomic_write, _json_bytes

import pytest

from sota_3xui_gateway.helper_latency import LatencyManager
from sota_3xui_gateway.helper_socks5 import ProxyError
from sota_3xui_gateway.state import _atomic_write, _json_bytes
from tests.test_helper_api import FakeLatencySidecar, helper_setup, request
from tests.test_helper_latency import manager_with_targets


def seconds(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def test_settings_validation_swap_no_immediate_persistence_and_secret_sanitization(helper_setup):
    helper = helper_setup[0]
    now = [1_700_000_000.0]
    helper.latency.clock = lambda: now[0]
    helper.latency.rng = type("Rng", (), {"uniform": lambda self, minimum, maximum: minimum})()
    probes = []
    helper.latency.connector = lambda *args: probes.append(args) or 10.0
    helper.latency.proxy_connector = lambda *args: probes.append(args) or 10.0
    proxy_url = link("tcp")

    defaults = helper.handle(request("latency.settings_get"))
    assert defaults["result"] == {
        "scheduler_enabled": False,
        "interval_min_seconds": 3600,
        "interval_max_seconds": 10800,
        "direct_interval_min_seconds": 3600,
        "direct_interval_max_seconds": 10800,
        "proxy_interval_min_seconds": 3600,
        "proxy_interval_max_seconds": 10800,
        "proxy": {"configured": False, "scheme": None},
        "route_mode": "direct",
        "fallback_active": False,
        "last_proxy_error": None,
        "sidecar": None,
    }

    changed = helper.handle(request("latency.settings_set", {
        "enabled": True,
        "interval_min_seconds": 18000,
        "interval_max_seconds": 10800,
        "proxy_url": proxy_url,
        "operation_id": "proxy-settings-1",
    }))

    assert changed["ok"] is True
    assert changed["result"] == {
        "scheduler_enabled": True,
        "interval_min_seconds": 3600,
        "interval_max_seconds": 10800,
        "direct_interval_min_seconds": 10800,
        "direct_interval_max_seconds": 18000,
        "proxy_interval_min_seconds": 3600,
        "proxy_interval_max_seconds": 10800,
        "proxy": {"configured": True, "scheme": "vless"},
        "route_mode": "proxy",
        "fallback_active": False,
        "last_proxy_error": None,
        "sidecar": {"configured": True, "state": "running"},
    }
    assert probes == []
    status = helper.latency.status()
    assert seconds(status["next_run_at"]) - now[0] == 3600
    serialized = json.dumps(changed)
    assert "fake-user" not in serialized
    assert "fake-password" not in serialized
    assert "192.0.2.10" not in serialized
    manifest = helper.latency.settings_store.manifest_path.read_text(encoding="utf-8")
    assert "fake-user" not in manifest
    assert "fake-password" not in manifest
    assert "192.0.2.10" not in manifest
    operations = helper.operations.path.read_text(encoding="utf-8")
    assert "fake-user" not in operations
    assert "fake-password" not in operations
    assert "192.0.2.10" not in operations
    assert proxy_url in helper.latency.settings_store.secret_path.read_text(encoding="utf-8")

    replay = helper.handle(request("latency.settings_set", {
        "enabled": True,
        "interval_min_seconds": 18000,
        "interval_max_seconds": 10800,
        "proxy_url": proxy_url,
        "operation_id": "proxy-settings-1",
    }))
    assert replay == changed
    reopened = LatencyManager(helper.state_root, helper.generations)
    reopened.settings_store.sidecar = FakeLatencySidecar()
    assert reopened.settings_get() == changed["result"]
    assert probes == []

    cleared = helper.handle(request("latency.settings_set", {
        "enabled": False,
        "interval_min_seconds": 300,
        "interval_max_seconds": 300,
        "clear_proxy": True,
    }))
    assert cleared["result"]["route_mode"] == "direct"
    assert cleared["result"]["proxy"]["configured"] is False
    assert cleared["result"]["scheduler_enabled"] is False
    assert helper.latency.status()["next_run_at"] is None
    assert not helper.latency.settings_store.secret_path.exists()
    assert probes == []


@pytest.mark.parametrize("minimum,maximum", [
    (299, 3600),
    (3600, 604801),
    (3600, 300),
])
def test_settings_ranges_and_clear_validation(helper_setup, minimum, maximum):
    helper = helper_setup[0]
    response = helper.handle(request("latency.settings_set", {
        "enabled": True,
        "interval_min_seconds": minimum,
        "interval_max_seconds": maximum,
        "clear_proxy": True,
        "proxy_url": link("tcp"),
    }))
    assert response["error"]["code"] == "invalid_request"


def test_route_cache_isolation_and_streak_reset_without_layout_route_change(helper_setup):
    helper = helper_setup[0]
    snapshots = helper._snapshots("generation-1")
    layout = helper._layout("generation-1")
    layout[0]["bad_streak"] = 1
    quarantine = helper._quarantine("generation-1")
    node_id = layout[0]["selected_node_id"]
    quarantine[node_id]["bad_streak"] = 1
    helper.group_layouts.save("generation-1", snapshots, layout, quarantine=quarantine)
    cache = helper.latency._load()
    cache["nodes"]["generation-1"] = {
        node_id: {
            "last_success_ms": 100,
            "last_success_at": "2026-01-01T00:00:00Z",
            "last_tested": "2026-01-01T00:00:00Z",
            "last_attempt_status": "success",
            "last_error": None,
        }
    }
    _atomic_write(helper.latency.cache_path, _json_bytes(cache))
    before = helper._layout("generation-1")

    changed = helper.handle(request("latency.settings_set", {
        "enabled": False,
        "interval_min_seconds": 3600,
        "interval_max_seconds": 10800,
        "proxy_url": link("tcp"),
    }))

    assert changed["ok"] is True
    assert helper.latency.catalog("generation-1") == {}
    assert helper._layout("generation-1")[0]["bad_streak"] == 0
    assert helper._quarantine("generation-1")[node_id]["bad_streak"] == 0
    assert helper._layout("generation-1")[0]["node_ids"] == before[0]["node_ids"]
    assert helper._layout("generation-1")[0]["selected_node_id"] == before[0]["selected_node_id"]
    document = json.loads(helper.latency.cache_path.read_text(encoding="utf-8"))
    assert document["route_mode"] == "proxy"
    assert document["profile_fingerprint"] == helper.latency.settings_store.load()["profile_fingerprint"]
    assert document["nodes"] == {}
    listed = helper.handle(request("group.list"))
    assert listed["result"]["route_mode"] == "proxy"
    assert "socks5://" not in json.dumps(listed)

    cache = helper.latency._load()
    cache["nodes"]["generation-1"] = {"proxy-node": {"last_success_ms": 50}}
    _atomic_write(helper.latency.cache_path, _json_bytes(cache))
    helper.handle(request("latency.settings_set", {
        "enabled": False,
        "interval_min_seconds": 3600,
        "interval_max_seconds": 10800,
        "clear_proxy": True,
    }))
    assert helper.latency.catalog("generation-1") == {}


def test_scheduler_disable_still_allows_manual_direct_pass(tmp_path):
    manager, node_id = manager_with_targets(tmp_path, enabled=True)
    manager.settings_set(
        enabled=False, minimum=300, maximum=300, clear_proxy=True
    )

    result = manager.refresh()

    assert result["status"] == "success"
    assert manager.catalog("generation-1")[node_id]["last_success_ms"] == 25
    assert manager.status()["enabled"] is False
    assert manager.status()["next_run_at"] is None


def test_proxy_preflight_failure_runs_one_direct_pass_and_keeps_credentials(tmp_path):
    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    snapshots = manager.generations.load_snapshots("generation-1")
    node_ids = [first_node, "fake-node-2", "fake-node-3"]
    targets = {
        node_id: {
            "address": f"192.0.2.{index + 1}",
            "group_id": "group-1",
            "country_id": "LV",
        }
        for index, node_id in enumerate(node_ids)
    }
    _atomic_write(manager.targets.path("generation-1"), _json_bytes({
        "schema_version": 1,
        "generation_id": "generation-1",
        "nodes": node_ids,
        "targets": targets,
    }))
    direct_calls = []
    proxy_calls = []
    now = [1_700_000_000.0]
    manager.clock = lambda: now[0]
    manager.rng = type("Rng", (), {"uniform": lambda self, minimum, maximum: minimum})()
    manager.connector = lambda *args: direct_calls.append(args) or 10.0

    def failing_proxy(*args):
        proxy_calls.append(args)
        raise ProxyError

    manager.proxy_connector = failing_proxy
    manager.settings_set(
        enabled=True,
        minimum=3600,
        maximum=10800,
        proxy_url=link("tcp"),
        proxy_minimum=60,
        proxy_maximum=60,
    )

    result = manager.refresh()

    assert result["status"] == "success"
    assert result["tested"] == 3
    assert result["succeeded"] == 3
    assert result["fallback_from_proxy"] is True
    assert len(proxy_calls) == 2
    assert len(direct_calls) == 3
    assert manager.status()["last_run_status"] == "success"
    assert manager.status()["fallback_active"] is True
    assert manager.status()["last_proxy_error"] == "proxy_preflight_failed"
    assert manager.settings_get()["route_mode"] == "direct"
    assert manager.settings_get()["proxy"]["configured"] is True
    assert manager.settings_store.secret_path.exists()
    assert manager.status()["next_run_at"] is not None
    assert seconds(manager.status()["next_run_at"]) - now[0] == 3600
    assert "user" not in json.dumps(result)
    assert "pass" not in json.dumps(result)
    assert "192.0.2.99" not in json.dumps(result)

    manager.refresh()
    assert len(proxy_calls) == 2
    assert len(direct_calls) == 6
    reenabled = manager.settings_set(route_mode="proxy")
    assert reenabled["route_mode"] == "proxy"
    assert reenabled["fallback_active"] is False
    assert reenabled["last_proxy_error"] is None
    assert manager.settings_store.secret_path.exists()
    assert seconds(manager.status()["next_run_at"]) - now[0] == 60


@pytest.mark.parametrize("profile,minimum,valid", [
    ("direct", 299, False),
    ("direct", 300, True),
    ("proxy", 59, False),
    ("proxy", 60, True),
])
def test_route_specific_interval_bounds(helper_setup, profile, minimum, valid):
    helper = helper_setup[0]
    response = helper.handle(request("latency.settings_set", {
        f"{profile}_interval_min_seconds": minimum,
        f"{profile}_interval_max_seconds": minimum,
    }))
    if valid:
        assert response["ok"] is True
        assert response["result"][f"{profile}_interval_min_seconds"] == minimum
        assert response["result"][f"{profile}_interval_max_seconds"] == minimum
    else:
        assert response["error"]["code"] == "invalid_request"


def test_independent_intervals_inactive_edit_and_route_switch_rescheduling(helper_setup):
    helper = helper_setup[0]
    now = [1_700_000_000.0]
    helper.latency.clock = lambda: now[0]
    helper.latency.rng = type("Rng", (), {"uniform": lambda self, minimum, maximum: minimum})()
    probes = []
    helper.latency.connector = lambda *args: probes.append(args) or 10.0
    helper.latency.proxy_connector = lambda *args: probes.append(args) or 10.0

    helper.handle(request("latency.settings_set", {
        "enabled": True,
        "direct_interval_min_seconds": 3600,
        "direct_interval_max_seconds": 10800,
        "proxy_interval_min_seconds": 60,
        "proxy_interval_max_seconds": 120,
    }))
    initial_next = helper.latency.status()["next_run_at"]
    assert seconds(initial_next) - now[0] == 3600

    inactive = helper.handle(request("latency.settings_set", {
        "proxy_interval_min_seconds": 180,
        "proxy_interval_max_seconds": 120,
    }))
    assert inactive["result"]["proxy_interval_min_seconds"] == 120
    assert inactive["result"]["proxy_interval_max_seconds"] == 180
    assert inactive["result"]["interval_min_seconds"] == 3600
    assert helper.latency.status()["next_run_at"] == initial_next

    reopened = LatencyManager(helper.state_root, helper.generations)
    assert reopened.settings_get()["direct_interval_min_seconds"] == 3600
    assert reopened.settings_get()["proxy_interval_min_seconds"] == 120

    switched = helper.handle(request("latency.settings_set", {
        "proxy_url": link("tcp"),
    }))
    assert switched["result"]["route_mode"] == "proxy"
    assert switched["result"]["interval_min_seconds"] == 120
    assert switched["result"]["interval_max_seconds"] == 180
    proxy_next = helper.latency.status()["next_run_at"]
    assert proxy_next != initial_next
    assert seconds(proxy_next) - now[0] == 120

    helper.handle(request("latency.settings_set", {
        "direct_interval_min_seconds": 7200,
        "direct_interval_max_seconds": 7200,
    }))
    assert helper.latency.status()["next_run_at"] == proxy_next

    every_minute = helper.handle(request("latency.settings_set", {
        "proxy_interval_min_seconds": 60,
        "proxy_interval_max_seconds": 60,
    }))
    assert every_minute["result"]["interval_min_seconds"] == 60
    minute_next = helper.latency.status()["next_run_at"]
    assert seconds(minute_next) - now[0] == 60

    helper.handle(request("latency.settings_set", {"clear_proxy": True}))
    assert seconds(helper.latency.status()["next_run_at"]) - now[0] == 7200
    assert probes == []
    assert "fake-user" not in json.dumps(switched)
    assert "fake-pass" not in json.dumps(switched)
    assert "192.0.2.20" not in json.dumps(switched)


def test_legacy_manifest_migrates_ranges_without_changing_active_next_run(helper_setup):
    helper = helper_setup[0]
    now = [1_700_000_000.0]
    helper.latency.clock = lambda: now[0]
    helper.latency.rng = type("Rng", (), {"uniform": lambda self, minimum, maximum: minimum})()
    store = helper.latency.settings_store
    _atomic_write(store.manifest_path, _json_bytes({
        "schema_version": 1,
        "scheduler_enabled": True,
        "interval_min_seconds": 7200,
        "interval_max_seconds": 10800,
        "route_mode": "direct",
        "profile_fingerprint": helper.latency.settings_store._default()["profile_fingerprint"],
    }))
    cache = helper.latency._load()
    cache["scheduler"]["next_run_at"] = "2026-01-01T00:00:00Z"
    _atomic_write(helper.latency.cache_path, _json_bytes(cache))

    migrated = helper.handle(request("latency.settings_get"))

    assert migrated["result"]["interval_min_seconds"] == 7200
    assert migrated["result"]["interval_max_seconds"] == 10800
    assert migrated["result"]["direct_interval_min_seconds"] == 7200
    assert migrated["result"]["direct_interval_max_seconds"] == 10800
    assert migrated["result"]["proxy_interval_min_seconds"] == 3600
    assert migrated["result"]["proxy_interval_max_seconds"] == 10800
    assert helper.latency.status()["next_run_at"] == "2026-01-01T00:00:00Z"

    helper.handle(request("latency.settings_set", {
        "proxy_interval_min_seconds": 60,
    }))
    assert helper.latency.status()["next_run_at"] == "2026-01-01T00:00:00Z"
    persisted = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    assert persisted["direct_interval_min_seconds"] == 7200
    assert persisted["proxy_interval_min_seconds"] == 60


def three_proxy_targets(manager, first_node):
    node_ids = [first_node, "fake-node-2", "fake-node-3"]
    targets = {
        node_id: {
            "address": f"192.0.2.{index + 1}",
            "group_id": "group-1",
            "country_id": "LV",
        }
        for index, node_id in enumerate(node_ids)
    }
    _atomic_write(manager.targets.path("generation-1"), _json_bytes({
        "schema_version": 1,
        "generation_id": "generation-1",
        "nodes": node_ids,
        "targets": targets,
    }))


def test_midpass_proxy_circuit_persists_fallback_without_direct_duplicate(tmp_path):
    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)
    direct_calls = []
    proxy_calls = []
    manager.connector = lambda *args: direct_calls.append(args) or 10.0

    def connector(address, port, timeout):
        proxy_calls.append((address, port))
        if address == "192.0.2.3":
            raise ProxyError
        return 10.0

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url=link("tcp"),
    )

    result = manager.refresh()

    assert result["status"] == "proxy_error"
    assert result["fallback_from_proxy"] is False
    assert direct_calls == []
    assert manager.settings_get()["route_mode"] == "direct"
    assert manager.settings_get()["fallback_active"] is True
    assert manager.settings_get()["last_proxy_error"] == "proxy_circuit_failed"
    assert manager.settings_get()["proxy"]["configured"] is True
    assert manager.settings_store.secret_path.exists()
    assert manager.catalog("generation-1") == {}
    assert manager.status()["next_run_at"] is not None
    assert "user" not in json.dumps(result)
    assert "pass" not in json.dumps(result)


def test_high_proxy_latency_vpn_and_block_do_not_trigger_fallback(tmp_path):
    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)
    direct_calls = []
    proxy_calls = []
    manager.connector = lambda *args: direct_calls.append(args) or 10.0

    def slow_proxy(address, port, timeout):
        proxy_calls.append((address, port))
        return 500.0 if port == 443 else None

    manager.proxy_connector = slow_proxy
    manager.settings_set(
        enabled=True,
        proxy_url=link("tcp"),
    )
    slow = manager.refresh()
    assert slow["status"] == "success"
    assert slow["fallback_from_proxy"] is False
    assert manager.settings_get()["route_mode"] == "proxy"
    assert manager.settings_get()["fallback_active"] is False
    assert direct_calls == []

    manager.vpn_connected = lambda: True
    proxy_before = len(proxy_calls)
    skipped = manager.refresh()
    assert skipped["status"] == "skipped_vpn_connected"
    assert len(proxy_calls) == proxy_before
    assert direct_calls == []
    assert manager.settings_get()["route_mode"] == "proxy"

    manager.vpn_connected = lambda: False
    manager.generations.mark_provider_blocked("local-vless-v1")
    blocked = manager.refresh()
    assert blocked["status"] == "blocked_provider"
    assert len(proxy_calls) == proxy_before
    assert direct_calls == []
    assert manager.settings_get()["route_mode"] == "proxy"
    assert manager.settings_get()["fallback_active"] is False


def test_bracketed_ipv6_proxy_api_and_secret_roundtrip(helper_setup):
    helper = helper_setup[0]
    proxy_url = link("tcp", host="[2001:db8::1]")

    response = helper.handle(request("latency.settings_set", {
        "proxy_url": proxy_url,
        "operation_id": "ipv6-proxy-settings",
    }))

    assert response["ok"] is True
    assert response["result"]["proxy"] == {"configured": True, "scheme": "vless"}
    assert "2001:db8::1" not in json.dumps(response)
    assert "fake-user" not in json.dumps(response)
    assert "fake-pass" not in json.dumps(response)
    proxy = helper.latency.settings_store.proxy()
    assert (proxy.host, proxy.port) == ("127.0.0.1", 13080)
    assert proxy.username and proxy.password
    reopened = LatencyManager(helper.state_root, helper.generations)
    persisted = reopened.settings_store.proxy()
    assert (persisted.host, persisted.port) == ("127.0.0.1", 13080)
    assert persisted.username == proxy.username
    assert persisted.password == proxy.password
    assert proxy_url in helper.latency.settings_store.secret_path.read_text(encoding="utf-8")
    assert "2001:db8::1" not in helper.latency.settings_store.manifest_path.read_text(encoding="utf-8")
    assert "fake-user" not in helper.operations.path.read_text(encoding="utf-8")
    assert "fake-pass" not in helper.operations.path.read_text(encoding="utf-8")


def test_socks5_request_rejected_and_legacy_secret_migrates_to_direct(helper_setup):
    helper = helper_setup[0]
    rejected = helper.handle(request("latency.settings_set", {
        "proxy_url": "socks5://127.0.0.1:1080",
    }))
    assert rejected["error"]["code"] == "invalid_request"

    store = helper.latency.settings_store
    _atomic_write(store.manifest_path, _json_bytes({
        "schema_version": 1,
        "scheduler_enabled": True,
        "interval_min_seconds": 7200,
        "interval_max_seconds": 10800,
        "route_mode": "proxy",
        "profile_fingerprint": "a" * 64,
        "proxy_configured": True,
        "proxy_scheme": "socks5",
        "proxy_fingerprint": "a" * 64,
        "fallback_active": False,
        "last_proxy_error": None,
    }))
    _atomic_write(store.secret_path, _json_bytes({
        "schema_version": 1,
        "proxy_url": "socks5://127.0.0.1:1080",
    }))
    stops = []

    class MigratingSidecar:
        def stop(self, remove_config=False):
            stops.append("stop")

        def prepare(self, proxy_url, local_auth):
            return None

        def status(self, configured):
            return type("Status", (), {"dto": lambda self: {
                "configured": configured,
                "state": "running",
            }})()

    store.sidecar = MigratingSidecar()

    migrated = helper.handle(request("latency.settings_get"))

    assert migrated["result"]["route_mode"] == "direct"
    assert migrated["result"]["proxy"] == {"configured": False, "scheme": None}
    assert migrated["result"]["interval_min_seconds"] == 7200
    assert migrated["result"]["interval_max_seconds"] == 10800
    assert not store.secret_path.exists()
    assert stops == ["stop"]

    created = helper.handle(request("latency.settings_set", {
        "proxy_url": link("tcp"),
    }))
    assert created["ok"] is True
    assert created["result"]["proxy"]["scheme"] == "vless"
    assert store.secret_path.exists()
