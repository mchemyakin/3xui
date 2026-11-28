import copy
import json

import pytest

from sota_3xui_gateway.groups import EXPECTED_VLESS_COUNTS, GROUPS, require_country
from sota_3xui_gateway.sources import (
    LOCAL_VLESS_FORMAT,
    LocalVlessProvider,
    SotaExportProvider,
    SotaProvider,
    SourceError,
    snapshot_from_dict,
    validate_generation,
)
from sota_3xui_gateway.state import DeviceStateStore, GenerationStore, StateError
from tests.conftest import hysteria, vless


def local_document():
    groups = []
    for group in GROUPS:
        countries = []
        for country in group.countries:
            outbound = vless(f"{group.group_id}-{country.country_id}", "192.0.2.10")
            outbound["transport"] = {"type": "raw"}
            countries.append({"country_id": country.country_id, "outbounds": [outbound]})
        groups.append({"group_id": group.group_id, "countries": countries})
    return {"format": LOCAL_VLESS_FORMAT, "revision": "offline-r1", "groups": groups}


def write_local(path, document):
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def exporter_sources(group):
    sources = []
    for index, country in enumerate(group.countries):
        outbound = vless(
            f"external-{group.group_id}-{country.country_id}", f"192.0.2.{20 + index}"
        )
        sources.append({
            "record": {
                "country_id": 1000 + index,
                "country": country.display_name,
                "shortname": country.country_id,
                "listed_address": outbound["server"],
            },
            "outbounds": [outbound, hysteria(f"external-{country.country_id}", "198.51.100.10")],
        })
    return sources


class FakeResult:
    def __init__(self, sources, revision="external-r1", errors=None):
        self.sources = sources
        self.revision = revision
        self.errors = errors or []


class FakeExporter:
    def __init__(self, group):
        self.group = group
        self.calls = []

    def export_group(self, *, group_id, hwid, state_dir):
        self.calls.append((group_id, hwid, state_dir))
        return FakeResult(exporter_sources(self.group))


def test_local_vless_import_is_complete_offline_and_does_not_need_hwid(tmp_path):
    path = tmp_path / "local.json"
    write_local(path, local_document())
    devices = DeviceStateStore(tmp_path / "device-state")
    exporter = FakeExporter(GROUPS[0])

    provider = LocalVlessProvider(path)
    snapshots = provider.load_all()

    assert devices.initialized_groups() == ()
    assert exporter.calls == []
    assert [snapshot.group_id for snapshot in snapshots] == [f"group-{index}" for index in range(1, 6)]
    assert sum(len(snapshot.countries) for snapshot in snapshots) == 20
    assert sum(snapshot.vless_count for snapshot in snapshots) == 20
    assert all(snapshot.provider == LOCAL_VLESS_FORMAT for snapshot in snapshots)
    assert all(snapshot.revision == "offline-r1" for snapshot in snapshots)
    assert all(
        outbound["type"] == "vless"
        for snapshot in snapshots
        for country in snapshot.countries
        for outbound in country.outbounds
    )
    restored = snapshot_from_dict(snapshots[0].to_dict())
    assert restored == snapshots[0]
    assert validate_generation(snapshots) == snapshots


def test_expected_115_vless_cache_profile_is_explicitly_verifiable(tmp_path):
    document = local_document()
    for group in document["groups"]:
        group_id = group["group_id"]
        count = sum(len(country["outbounds"]) for country in group["countries"])
        index = 0
        while count < EXPECTED_VLESS_COUNTS[group_id]:
            country = group["countries"][index % len(group["countries"])]
            country["outbounds"].append(
                vless(f"{group_id}-extra-{count}", "192.0.2.10")
            )
            count += 1
            index += 1
    path = tmp_path / "profile.json"
    write_local(path, document)
    snapshots = LocalVlessProvider(path).load_all()

    assert sum(snapshot.vless_count for snapshot in snapshots) == 115
    assert validate_generation(snapshots, expected_vless_profile=True) == snapshots

    minimal_path = tmp_path / "minimal.json"
    write_local(minimal_path, local_document())
    minimal = LocalVlessProvider(minimal_path).load_all()
    with pytest.raises(SourceError, match="115-VLESS"):
        validate_generation(minimal, expected_vless_profile=True)


def test_local_snapshots_activate_as_a_complete_offline_generation(tmp_path):
    path = tmp_path / "local.json"
    write_local(path, local_document())
    provider = LocalVlessProvider(path)
    store = GenerationStore(tmp_path / "state")

    store.stage("offline-1", provider.load_all())
    store.activate("offline-1")
    restored = [
        snapshot_from_dict(document)
        for document in store.load_snapshots().values()
    ]

    assert store.active_id() == "offline-1"
    assert validate_generation(restored) == provider.load_all()


def test_local_import_rejects_wrong_version_and_revision(tmp_path):
    document = local_document()
    document["format"] = "local-vless-v0"
    path = tmp_path / "wrong-version.json"
    write_local(path, document)
    with pytest.raises(SourceError, match="local-vless-v1"):
        LocalVlessProvider(path)

    path = tmp_path / "valid.json"
    write_local(path, local_document())
    provider = LocalVlessProvider(path)
    with pytest.raises(SourceError, match="revision"):
        provider.load("group-1", revision="another-revision")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda outbound: outbound.update({"type": "hysteria2"}),
        lambda outbound: outbound.update({"transport": {"type": "ws"}}),
        lambda outbound: outbound.update({"server_port": 0}),
        lambda outbound: outbound.update({"uuid": "not-a-uuid"}),
        lambda outbound: outbound["tls"].update({"enabled": False}),
        lambda outbound: outbound["tls"].update({"server_name": ""}),
        lambda outbound: outbound["tls"]["reality"].update({"enabled": False}),
        lambda outbound: outbound["tls"]["reality"].update({"public_key": ""}),
        lambda outbound: outbound["tls"]["reality"].pop("short_id"),
        lambda outbound: outbound.pop("server"),
    ],
)
def test_local_import_rejects_malformed_or_non_vless(tmp_path, mutate):
    document = local_document()
    outbound = document["groups"][0]["countries"][0]["outbounds"][0]
    mutate(outbound)
    path = tmp_path / "malformed.json"
    write_local(path, document)
    with pytest.raises(SourceError):
        LocalVlessProvider(path)


def test_local_import_fails_closed_on_missing_overlap_and_duplicate_countries(tmp_path):
    missing = local_document()
    missing["groups"][0]["countries"].pop()
    path = tmp_path / "missing.json"
    write_local(path, missing)
    with pytest.raises(SourceError, match="every country"):
        LocalVlessProvider(path)

    overlap = local_document()
    overlap["groups"][0]["countries"].append(
        copy.deepcopy(overlap["groups"][1]["countries"][0])
    )
    path = tmp_path / "overlap.json"
    write_local(path, overlap)
    with pytest.raises(SourceError, match="another device group"):
        LocalVlessProvider(path)

    duplicate = local_document()
    duplicate["groups"][0]["countries"].append(
        copy.deepcopy(duplicate["groups"][0]["countries"][0])
    )
    path = tmp_path / "duplicate-country.json"
    write_local(path, duplicate)
    with pytest.raises(SourceError, match="duplicate country"):
        LocalVlessProvider(path)

    excluded = local_document()
    excluded["groups"][0]["countries"][0]["country_id"] = "RU"
    path = tmp_path / "excluded.json"
    write_local(path, excluded)
    with pytest.raises(SourceError, match="unknown or excluded"):
        LocalVlessProvider(path)

    missing_group = local_document()
    missing_group["groups"].pop()
    path = tmp_path / "missing-group.json"
    write_local(path, missing_group)
    with pytest.raises(SourceError, match="every device group"):
        LocalVlessProvider(path)


def test_local_import_rejects_duplicate_outbound_tags_across_groups(tmp_path):
    document = local_document()
    first = document["groups"][0]["countries"][0]["outbounds"][0]
    second = document["groups"][1]["countries"][0]["outbounds"][0]
    second["tag"] = first["tag"]
    path = tmp_path / "duplicate-tag.json"
    write_local(path, document)
    with pytest.raises(SourceError, match="unique within a generation"):
        LocalVlessProvider(path)


def test_sota_adapter_uses_only_existing_external_hwid(tmp_path):
    devices = DeviceStateStore(tmp_path)
    exporter = FakeExporter(GROUPS[0])
    provider = SotaProvider(exporter, devices)

    with pytest.raises(StateError, match="no externally initialized HWID"):
        provider.load("group-1")
    assert exporter.calls == []
    assert devices.load("group-1") is None

    devices.initialize("group-1", "external-test-hwid-group-1")
    state_bytes = devices.device_path("group-1").read_bytes()
    first = provider.load("group-1")
    second = provider.load("group-1")

    assert first == second
    assert first.vless_count == len(GROUPS[0].countries)
    assert all(
        outbound["type"] == "vless"
        for country in first.countries
        for outbound in country.outbounds
    )
    assert [call[0] for call in exporter.calls] == ["group-1", "group-1"]
    assert {call[1] for call in exporter.calls} == {"external-test-hwid-group-1"}
    assert all(call[2] == devices.device_dir("group-1") for call in exporter.calls)
    assert devices.device_path("group-1").read_bytes() == state_bytes


def test_sota_adapter_rejects_partial_exporter_results(tmp_path):
    devices = DeviceStateStore(tmp_path)
    devices.initialize("group-1", "external-test-hwid-group-1")

    class PartialExporter(FakeExporter):
        def export_group(self, *, group_id, hwid, state_dir):
            return FakeResult(exporter_sources(self.group), errors=["partial"])

    provider = SotaProvider(PartialExporter(GROUPS[0]), devices)
    with pytest.raises(SourceError, match="partial snapshots are rejected"):
        provider.load("group-1")


def test_existing_sotaexport_pair_is_an_offline_filtered_adapter(tmp_path):
    records = []
    outbounds = []
    index = 1
    for group in GROUPS:
        for country in group.countries:
            address = f"192.0.2.{index}"
            index += 1
            records.append({
                "country_id": 5000 + index,
                "country": country.display_name,
                "shortname": country.country_id,
                "listed_address": address,
            })
            outbounds.append(vless(f"cache-{country.country_id}", address))
    for code in ("RU", "LT", "TR", "US", "BST"):
        records.append({
            "country_id": 9000 + index,
            "country": "Excluded",
            "shortname": code,
            "listed_address": f"198.51.100.{index}",
        })
        index += 1
    records.append({
        "country_id": 9999,
        "country": "Bridge",
        "shortname": "DE",
        "listed_address": "203.0.113.9",
        "is_bridge": True,
    })
    outbounds.append(vless("bridge-de", "203.0.113.9"))
    outbounds.append(hysteria("cache-hysteria", "192.0.2.1"))
    (tmp_path / "connection-list.json").write_text(json.dumps(records), encoding="utf-8")
    (tmp_path / "sing-box-outbounds.json").write_text(
        json.dumps({"outbounds": outbounds}), encoding="utf-8"
    )

    provider = SotaExportProvider(tmp_path, revision="cache-r1")
    snapshots = [provider.load(group.group_id) for group in GROUPS]

    assert validate_generation(snapshots) == tuple(snapshots)
    assert sum(snapshot.vless_count for snapshot in snapshots) == 20
    assert all(snapshot.provider == "sotaexport-cache" for snapshot in snapshots)
    assert all(
        outbound["type"] == "vless"
        for snapshot in snapshots
        for country in snapshot.countries
        for outbound in country.outbounds
    )
    assert all(
        outbound["server"] != "203.0.113.9"
        for snapshot in snapshots
        for country in snapshot.countries
        for outbound in country.outbounds
    )
    group, country = require_country("SE")
    sweden = next(item for item in snapshots[4].countries if item.country_id == "SE")
    assert group.group_id == "group-5"
    assert country.display_name == "Швеция"
    assert sweden.display_name == "Швеция"


def test_cached_gateway_names_join_real_export_shape_without_best_duplicates(tmp_path):
    records = []
    outbounds = []
    for index, country in enumerate(
        (country for group in GROUPS for country in group.countries), start=1
    ):
        name = f"fake-node-{index:02d}"
        gateway_address = f"198.51.100.{index}"
        records.append({
            "shortname": country.country_id,
            "gateways": [{"name": name, "address": gateway_address}],
        })
        outbounds.append(vless(f"{name} (VLESS)", f"192.0.2.{index}"))
    records.append({
        "shortname": "BST",
        "gateways": [{"name": "fake-best-only", "address": "198.51.100.1"}],
    })
    outbounds.append(vless("fake-best-only (VLESS)", "198.51.100.1"))
    (tmp_path / "connection-list.json").write_text(json.dumps(records), encoding="utf-8")
    (tmp_path / "sing-box-outbounds.json").write_text(
        json.dumps(outbounds), encoding="utf-8"
    )

    provider = SotaExportProvider(tmp_path, revision="cache-r1")
    snapshots = [provider.load(group.group_id) for group in GROUPS]

    assert validate_generation(snapshots) == tuple(snapshots)
    assert sum(snapshot.vless_count for snapshot in snapshots) == 20
    tags = {
        outbound["tag"]
        for snapshot in snapshots
        for country in snapshot.countries
        for outbound in country.outbounds
    }
    assert "fake-best-only (VLESS)-vless-test" not in tags


def test_cached_malformed_vless_is_not_silently_accepted(tmp_path):
    record = {
        "country_id": 1,
        "country": "Латвия",
        "shortname": "LV",
        "listed_address": "192.0.2.1",
    }
    outbound = vless("broken", "192.0.2.1")
    outbound["tls"]["reality"]["public_key"] = ""
    (tmp_path / "connection-list.json").write_text(json.dumps([record]), encoding="utf-8")
    (tmp_path / "sing-box-outbounds.json").write_text(json.dumps([outbound]), encoding="utf-8")
    provider = SotaExportProvider(tmp_path, revision="cache-r1")
    with pytest.raises(SourceError, match="public_key"):
        provider.load("group-1")
