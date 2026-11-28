import json
import os

import pytest

from sota_3xui_gateway.groups import GROUPS
from sota_3xui_gateway.state import (
    BlockedProviderError,
    DeviceStateStore,
    GenerationStore,
    StateError,
    StateLockedError,
)
from tests.conftest import TEST_VLESS_UUID, vless


def make_snapshot(group, provider, revision):
    countries = []
    for country in group.countries:
        outbound = vless(f"{group.group_id}-{country.country_id}-{revision}", "192.0.2.10")
        countries.append({"country_id": country.country_id, "outbounds": [outbound]})
    return {
        "schema_version": 1,
        "group_id": group.group_id,
        "provider": provider,
        "revision": revision,
        "countries": countries,
    }


def generation(provider, revision):
    return [make_snapshot(group, provider, revision) for group in GROUPS]


def test_device_state_reopens_without_generation_and_refreshes_only_explicitly(tmp_path):
    store = DeviceStateStore(tmp_path / "state")
    assert store.load("group-1") is None
    assert not store.device_path("group-1").exists()

    state = store.initialize("group-1", "external-test-hwid-1")
    assert state.group_id == "group-1"
    assert "external-test-hwid-1" not in repr(state)
    original = store.device_path("group-1").read_bytes()

    reopened = DeviceStateStore(tmp_path / "state")
    assert reopened.require_hwid("group-1") == "external-test-hwid-1"
    assert reopened.device_path("group-1").read_bytes() == original
    with pytest.raises(StateError, match="refresh is explicit"):
        reopened.initialize("group-1", "external-test-hwid-new")
    with pytest.raises(StateError, match="uninitialized"):
        reopened.refresh("group-2", "external-test-hwid-2")

    reopened.refresh("group-1", "external-test-hwid-refreshed")
    assert reopened.require_hwid("group-1") == "external-test-hwid-refreshed"
    assert store.load("group-2") is None


def test_device_hwids_are_unique_without_disclosing_values(tmp_path):
    store = DeviceStateStore(tmp_path)
    secret = "external-test-duplicate-hwid"
    store.initialize("group-1", secret)
    with pytest.raises(StateError, match="another group") as error:
        store.initialize("group-2", secret)
    assert secret not in str(error.value)
    assert store.load("group-2") is None

    store.initialize("group-2", "external-test-hwid-2")
    with pytest.raises(StateError, match="another group") as error:
        store.refresh("group-2", secret)
    assert secret not in str(error.value)
    store.assert_unique_hwids()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_device_and_generation_permissions(tmp_path):
    devices = DeviceStateStore(tmp_path)
    devices.initialize("group-1", "external-test-hwid-1")
    assert tmp_path.stat().st_mode & 0o777 == 0o700
    assert devices.groups_root.stat().st_mode & 0o777 == 0o700
    assert devices.device_dir("group-1").stat().st_mode & 0o777 == 0o700
    assert devices.device_path("group-1").stat().st_mode & 0o777 == 0o600

    generations = GenerationStore(tmp_path)
    generations.stage("local-1", generation("local-vless-v1", "r1"))
    generations.activate("local-1")
    generation_dir = tmp_path / "generations" / "local-1"
    assert generation_dir.stat().st_mode & 0o777 == 0o700
    assert (generation_dir / "snapshots").stat().st_mode & 0o777 == 0o700
    assert (generation_dir / "manifest.json").stat().st_mode & 0o777 == 0o600
    assert generations.pointer_path.stat().st_mode & 0o777 == 0o600
    for group in GROUPS:
        path = generation_dir / "snapshots" / f"{group.group_id}.json"
        assert path.stat().st_mode & 0o777 == 0o600


def test_generation_requires_all_groups_and_manifest_has_no_secrets(tmp_path):
    store = GenerationStore(tmp_path)
    snapshots = generation("local-vless-v1", "r1")
    with pytest.raises(ValueError, match="exactly one"):
        store.stage("incomplete", snapshots[:-1])
    with pytest.raises(ValueError, match="duplicate group"):
        store.stage("duplicate", [snapshots[0], *snapshots])

    manifest = store.stage("local-1", snapshots)
    manifest_text = json.dumps(manifest)
    assert TEST_VLESS_UUID not in manifest_text
    assert "test-public-key" not in manifest_text
    assert "192.0.2.10" not in manifest_text
    store.activate("local-1")
    assert store.active_id() == "local-1"
    loaded = store.load_snapshots()
    assert set(loaded) == {group.group_id for group in GROUPS}
    assert loaded["group-1"]["countries"][0]["outbounds"][0]["uuid"] == TEST_VLESS_UUID


def test_activation_failure_preserves_previous_generation(tmp_path, monkeypatch):
    store = GenerationStore(tmp_path)
    store.stage("local-1", generation("local-vless-v1", "r1"))
    store.activate("local-1")
    store.stage("local-2", generation("local-vless-v1", "r2"))

    import sota_3xui_gateway.state as state_module

    atomic_write = state_module._atomic_write

    def fail_pointer(path, content):
        if path == store.pointer_path:
            raise OSError("simulated pointer write failure")
        atomic_write(path, content)

    monkeypatch.setattr(state_module, "_atomic_write", fail_pointer)
    with pytest.raises(OSError, match="simulated"):
        store.activate("local-2")
    assert store.active_id() == "local-1"

    monkeypatch.setattr(state_module, "_atomic_write", atomic_write)
    store.activate("local-2")
    assert store.active_id() == "local-2"


def test_explicit_rollback_and_blocked_provider_are_fail_closed(tmp_path):
    store = GenerationStore(tmp_path)
    store.stage("local-1", generation("local-vless-v1", "r1"))
    store.activate("local-1")
    store.stage("sota-2", generation("sota", "r2"))
    store.activate("sota-2")
    store.mark_provider_blocked("sota")

    pointer = store.rollback()
    assert pointer == {"schema_version": 1, "active": "local-1", "previous": "sota-2"}
    with pytest.raises(BlockedProviderError, match="blocked provider"):
        store.rollback("sota-2")
    assert store.active_id() == "local-1"
    with pytest.raises(BlockedProviderError, match="blocked provider"):
        store.activate("sota-2")
    assert store.active_id() == "local-1"


def test_state_lock_excludes_concurrent_writers(tmp_path):
    store = GenerationStore(tmp_path)
    store.stage("local-1", generation("local-vless-v1", "r1"))
    other = GenerationStore(tmp_path)
    with store.lock():
        with pytest.raises(StateLockedError):
            other.activate("local-1")
        with pytest.raises(StateLockedError):
            other.mark_provider_blocked("sota")
        with pytest.raises(StateLockedError):
            other.stage("local-2", generation("local-vless-v1", "r2"))
    store.activate("local-1")
    assert other.active_id() == "local-1"
