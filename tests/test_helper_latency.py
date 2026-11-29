import copy
import errno
import json
import os
import threading
import time
from pathlib import Path

import pytest

from sota_3xui_gateway.helper_latency import (
    ATTEMPTS,
    CONCURRENCY,
    CONNECT_TIMEOUT_SECONDS,
    MAX_SCHEDULE_SECONDS,
    MIN_SCHEDULE_SECONDS,
    LatencyManager,
    ping_attempt,
    tcp_connect_ms,
    ping_gateway,
    refresh_cached_gateways,
)
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.state import GenerationStore, _atomic_write, _json_bytes
from tests.conftest import make_snapshots, write_sotaexport
from tests.test_helper_api import FakeLatencySidecar, helper_setup, request


def test_fast_49_9_uses_only_443_and_exits_series_early():
    calls = []

    def connector(address, port, timeout):
        calls.append((address, port, timeout))
        return 49.9

    assert ping_gateway("192.0.2.1", connector) == 50
    assert calls == [("192.0.2.1", 443, 0.600)]


def test_50_ms_is_not_fast_and_uses_port_80_and_three_attempts():
    calls = []

    def connector(address, port, timeout):
        calls.append((port, timeout))
        return 50.0 if port == 443 else None

    assert ping_gateway("192.0.2.1", connector) == 50
    assert calls == [(443, 0.600), (80, 0.600)] * ATTEMPTS


def test_each_connect_has_600ms_timeout_and_no_sleep_or_payload():
    calls = []

    def connector(address, port, timeout):
        calls.append((address, port, timeout))
        return None

    started = time.perf_counter()
    assert ping_attempt("192.0.2.2", connector) is None
    assert time.perf_counter() - started < 0.2
    assert calls == [
        ("192.0.2.2", 443, CONNECT_TIMEOUT_SECONDS),
        ("192.0.2.2", 80, CONNECT_TIMEOUT_SECONDS),
    ]


def test_median_not_average_and_fast_second_attempt_stops_series():
    samples = iter([76.25, 57.46, 55.97])

    def slow_connector(address, port, timeout):
        return next(samples) if port == 443 else None

    assert ping_gateway("192.0.2.3", slow_connector) == 57

    attempts = iter([60.0, 49.8, 70.0])

    def early_connector(address, port, timeout):
        return next(attempts) if port == 443 else None

    assert ping_gateway("192.0.2.4", early_connector) == 50
    assert next(attempts) == 70.0


def test_both_successful_ports_uses_available_minimum():
    assert ping_attempt(
        "192.0.2.5", lambda address, port, timeout: 80.0 if port == 443 else 60.0
    ) == 60.0
    assert ping_gateway("192.0.2.5", lambda address, port, timeout: None) is None


def test_nonblocking_socket_connect_sends_no_payload_and_closes(monkeypatch):
    events = []

    class FakeSocket:
        def __init__(self, family, kind):
            events.append(("create", family, kind))

        def setblocking(self, value):
            events.append(("blocking", value))

        def connect_ex(self, endpoint):
            events.append(("connect", endpoint))
            return errno.EINPROGRESS

        def getsockopt(self, level, option):
            return 0

        def close(self):
            events.append(("close",))

    monkeypatch.setattr("sota_3xui_gateway.helper_latency.socket.socket", FakeSocket)
    monkeypatch.setattr(
        "sota_3xui_gateway.helper_latency.select.select",
        lambda read, write, error, timeout: ([], write, []),
    )

    result = tcp_connect_ms("192.0.2.8", 443)

    assert result is not None
    assert events[1] == ("blocking", False)
    assert events[2] == ("connect", ("192.0.2.8", 443))
    assert events[-1] == ("close",)
    assert not any(event[0] in {"send", "sendall", "recv"} for event in events)


def test_full_pass_concurrency_is_exactly_bounded_to_16():
    active = 0
    maximum = 0
    lock = threading.Lock()

    def connector(address, port, timeout):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.015)
        with lock:
            active -= 1
        return 10.0

    gateways = [
        {"node_id": f"node-{index}", "address": f"192.0.2.{index + 1}"}
        for index in range(40)
    ]
    result = refresh_cached_gateways(gateways, connector=connector)

    assert len(result) == 40
    assert set(result.values()) == {10}
    assert 1 < maximum <= CONCURRENCY == 16


def manager_with_targets(tmp_path, *, enabled=False, connector=None, clock=None, rng=None, vpn=None):
    store = GenerationStore(tmp_path / "state")
    snapshots = make_snapshots()
    store.stage("generation-1", snapshots)
    store.activate("generation-1")
    node_id = snapshots[0].countries[0].outbounds[0]["tag"]
    manager = LatencyManager(
        store.root,
        store,
        enabled=enabled,
        connector=connector or (lambda address, port, timeout: 25.0),
        clock=clock or (lambda: 1_700_000_000.0),
        rng=rng,
        vpn_connected=vpn,
    )
    manager.settings_store.sidecar = FakeLatencySidecar()
    document = {
        "schema_version": 1,
        "generation_id": "generation-1",
        "nodes": [node_id],
        "targets": {
            node_id: {
                "address": "192.0.2.44",
                "group_id": "group-1",
                "country_id": "LV",
            }
        },
    }
    _atomic_write(manager.targets.path("generation-1"), _json_bytes(document))
    return manager, node_id


def test_failed_attempt_preserves_last_success_and_cache_survives_restart(tmp_path):
    manager, node_id = manager_with_targets(tmp_path)
    assert manager.refresh()["status"] == "success"
    first = manager.catalog("generation-1")[node_id]
    assert first["last_success_ms"] == 25

    manager.connector = lambda address, port, timeout: None
    result = manager.refresh()
    assert result["status"] == "completed_with_errors"
    failed = manager.catalog("generation-1")[node_id]
    assert failed["last_success_ms"] == 25
    assert failed["last_success_at"] == first["last_success_at"]
    assert failed["last_attempt_status"] == "error"
    assert failed["last_error"] == "tcp_connect_failed"
    assert failed["last_tested"] is not None

    reopened = LatencyManager(manager.state_root, manager.generations)
    persisted = reopened.catalog("generation-1")[node_id]
    assert persisted["last_success_ms"] == 25
    assert persisted["last_attempt_status"] == "error"
    assert "192.0.2.44" not in reopened.cache_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert reopened.cache_path.stat().st_mode & 0o777 == 0o600
        assert reopened.targets.path("generation-1").stat().st_mode & 0o777 == 0o600


class FakeRng:
    def __init__(self, value=5000.0):
        self.value = value
        self.calls = []

    def uniform(self, minimum, maximum):
        self.calls.append((minimum, maximum))
        return self.value


def test_scheduler_no_immediate_pass_persistent_range_and_no_overlap(tmp_path):
    now = [1_700_000_000.0]
    rng = FakeRng()
    calls = []

    def connector(address, port, timeout):
        calls.append((address, port))
        return 20.0

    manager, _ = manager_with_targets(
        tmp_path, enabled=True, connector=connector, clock=lambda: now[0], rng=rng
    )
    manager.prepare_scheduler()
    initial = manager.status()
    assert calls == []
    assert initial["in_progress"] is False
    next_seconds = initial["next_run_at"]
    assert MIN_SCHEDULE_SECONDS <= 5000 <= MAX_SCHEDULE_SECONDS
    assert rng.calls == [(MIN_SCHEDULE_SECONDS, MAX_SCHEDULE_SECONDS)]
    assert manager.run_due() is None

    reopened = LatencyManager(
        manager.state_root,
        manager.generations,
        enabled=True,
        clock=lambda: now[0],
        rng=FakeRng(9000),
    )
    reopened.prepare_scheduler()
    assert reopened.status()["next_run_at"] == next_seconds
    assert calls == []

    manager._job_lock.acquire()
    try:
        with pytest.raises(HelperError) as error:
            manager.refresh()
        assert error.value.code == "conflict"
    finally:
        manager._job_lock.release()
    assert calls == []

    now[0] += 5001
    completed = manager.run_due()
    assert completed["status"] == "success"
    assert len(calls) == 1
    assert manager.status()["next_run_at"] != next_seconds


def test_scheduler_vpn_skip_reschedules_and_block_stops(tmp_path):
    now = [1_700_000_000.0]
    calls = []
    manager, _ = manager_with_targets(
        tmp_path,
        enabled=True,
        connector=lambda *args: calls.append(args) or 20.0,
        clock=lambda: now[0],
        rng=FakeRng(4000),
        vpn=lambda: True,
    )
    manager.prepare_scheduler()
    now[0] += 4001
    skipped = manager.run_due()
    assert skipped["status"] == "skipped_vpn_connected"
    assert skipped["tested"] == 0 and calls == []
    assert manager.status()["next_run_at"] is not None

    manager.vpn_connected = lambda: False
    manager.generations.mark_provider_blocked("local-vless-v1")
    blocked = manager.refresh()
    assert blocked["status"] == "blocked_provider"
    assert manager.status()["enabled"] is False
    assert manager.status()["next_run_at"] is None
    assert calls == []


def test_constructing_manager_does_not_start_background_threads(tmp_path):
    before = {thread.ident for thread in threading.enumerate()}
    manager, _ = manager_with_targets(tmp_path, enabled=True)
    after = {thread.ident for thread in threading.enumerate()}
    assert before == after
    assert manager.status()["in_progress"] is False


def test_scheduler_support_can_default_disabled_and_be_explicitly_enabled(tmp_path):
    calls = []
    root = tmp_path / "state"
    manager = LatencyManager(
        root,
        GenerationStore(root),
        enabled=True,
        default_enabled=False,
        connector=lambda *args: calls.append(args) or 20.0,
        clock=lambda: 1_700_000_000.0,
        rng=FakeRng(4000),
    )
    manager.prepare_scheduler()
    assert manager.status()["enabled"] is False
    assert manager.status()["next_run_at"] is None
    manager.settings_set(enabled=True)
    manager.start_scheduler()
    try:
        assert manager.status()["enabled"] is True
        assert manager.status()["next_run_at"] is not None
        assert calls == []
    finally:
        manager.stop_scheduler()


def cached_documents_with_gateway_targets(tmp_path):
    export = tmp_path / "cache"
    snapshots = make_snapshots(revision="latency-import")
    write_sotaexport(export, snapshots)
    records = json.loads((export / "connection-list.json").read_text())
    outbounds = json.loads((export / "sing-box-outbounds.json").read_text())["outbounds"]
    for index, (record, outbound) in enumerate(zip(records, outbounds, strict=True), start=1):
        record["gateways"] = [{
            "name": outbound["tag"],
            "address": record["listed_address"],
        }]
        outbound["server"] = f"198.51.100.{index}"
    return records, {"outbounds": outbounds}


def test_import_targets_apply_rollback_refresh_and_catalog_are_sanitized(helper_setup, tmp_path):
    helper = helper_setup[0]
    records, outbounds = cached_documents_with_gateway_targets(tmp_path)
    imported = helper.handle(request("generation.import", {
        "connection_list": records,
        "sing_box_outbounds": outbounds,
        "generation_id": "latency-generation",
    }))
    assert imported["ok"] is True
    assert imported["result"]["latency_target_count"] == 20
    assert "192.0.2." not in json.dumps(imported)
    assert "198.51.100." not in json.dumps(imported)
    targets = helper.latency.targets.load("latency-generation")
    assert targets is not None
    for node_id, target in targets["targets"].items():
        assert target["address"].startswith("192.0.2.")
        assert node_id in targets["nodes"]

    helper.latency.connector = lambda address, port, timeout: 30.0
    helper.latency.vpn_connected = lambda: False
    applied = helper.handle(request("generation.apply", {
        "generation_id": "latency-generation",
        "expected_active_id": "generation-1",
    }))
    assert applied["ok"] is True
    assert helper.generations.active_id() == "latency-generation"
    assert helper.latency.targets.load(helper.generations.active_id())["targets"] == targets["targets"]

    refreshed = helper.handle(request("latency.refresh", {
        "confirm": True, "operation_id": "latency-web-1",
    }))
    assert refreshed["ok"] is True
    assert refreshed["result"]["tested"] == 20
    replay = helper.handle(request("latency.refresh", {
        "confirm": True, "operation_id": "latency-web-1",
    }))
    assert replay == refreshed
    status = helper.handle(request("latency.status"))
    assert status["result"]["cache"]["active_target_count"] == 20
    assert status["result"]["in_progress"] is False
    assert "192.0.2." not in json.dumps(status)

    catalog = helper.handle(request("upstream.catalog"))
    active = next(
        generation for generation in catalog["result"]["generations"]
        if generation["generation_id"] == "latency-generation"
    )
    servers = [
        server for group in active["groups"] for country in group["countries"]
        for server in country["servers"]
    ] + active["unassigned"]
    assert {server["ms"] for server in servers} == {30}
    assert {server["status"] for server in servers} == {"success"}
    assert all(server["last_tested"] for server in servers)
    assert all(server["address"].startswith("198.51.100.") for server in servers)
    assert "192.0.2." not in json.dumps(active)

    rolled_back = helper.handle(request("generation.rollback", {
        "expected_active_id": "latency-generation",
    }))
    assert rolled_back["ok"] is True
    assert helper.latency.targets.load(helper.generations.active_id()) is None
    assert helper.handle(request("latency.refresh", {"confirm": False}))["error"]["code"] == "invalid_request"


def test_inbound_rename_mixed_legacy_new_is_idempotent_and_preserves_clients(helper_setup):
    helper, _, backups, api, *_ = helper_setup
    original = copy.deepcopy(api.inbounds)
    for inbound in api.inbounds[1:]:
        inbound["remark"] = f"sota-3xui-{inbound['remark']}"

    migrated = helper.handle(request("inbound.rename_display", {
        "operation_id": "rename-display-1",
    }))

    assert migrated["ok"] is True
    assert migrated["result"]["renamed"] == ["group-2", "group-3", "group-4", "group-5"]
    assert migrated["result"]["already_new"] == ["group-1"]
    assert len(backups.created) == 1
    for before, after in zip(original, api.inbounds, strict=True):
        assert after["remark"] == before["remark"]
        assert after["settings"] == before["settings"]
        assert after["streamSettings"] == before["streamSettings"]
        assert after["port"] == before["port"]
        assert after["tag"] == before["tag"]
        core_email = json.loads(after["settings"])["clients"][0]["email"]
        assert core_email.startswith("sota-3xui-")
    listed = helper.handle(request("client.list"))
    assert listed["ok"] is True
    assert len(listed["result"]["clients"]) == 5

    replay = helper.handle(request("inbound.rename_display", {
        "operation_id": "rename-display-1",
    }))
    assert replay == migrated
    noop = helper.handle(request("inbound.rename_display"))
    assert noop["result"]["changed"] is False
    assert noop["result"]["backup_id"] is None
    assert len(backups.created) == 1


def test_after_commit_callback_reads_persisted_success_before_return(tmp_path):
    manager, node_id = manager_with_targets(tmp_path)
    observed = []

    def after_commit(generation_id):
        persisted = json.loads(manager.cache_path.read_text(encoding="utf-8"))
        observed.append((
            generation_id,
            persisted["nodes"][generation_id][node_id]["last_success_ms"],
        ))

    manager.after_commit = after_commit
    result = manager.refresh()

    assert result["status"] == "success"
    assert observed == [("generation-1", 25)]
