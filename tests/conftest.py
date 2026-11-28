import copy
import json

import pytest

from sota_3xui_gateway.groups import GROUPS
from sota_3xui_gateway.sources import normalize_snapshot

TEST_VLESS_UUID = "11111111-1111-4111-8111-111111111111"


def vless(gateway, address):
    return {
        "tag": f"{gateway}-vless-test",
        "type": "vless",
        "server": address,
        "server_port": 443,
        "uuid": TEST_VLESS_UUID,
        "flow": "xtls-rprx-vision",
        "transport": {},
        "tls": {
            "enabled": True,
            "server_name": "example.com",
            "utls": {"enabled": True, "fingerprint": "chrome"},
            "reality": {"enabled": True, "public_key": "test-public-key", "short_id": "abcd"},
        },
    }


def hysteria(gateway, address):
    return {
        "tag": f"{gateway}-hysteria2-test",
        "type": "hysteria2",
        "server": address,
        "server_port": 443,
        "password": "test-hysteria-password",
        "tls": {"enabled": True, "server_name": "example.org", "alpn": ["h3"]},
    }


@pytest.fixture
def fake_api():
    sources = []
    for index, gateway in enumerate(("de-fra-01", "de-fra-02")):
        outbounds = [vless(gateway, f"192.0.2.{10 + index}")]
        if index == 0:
            outbounds.append(hysteria(gateway, "198.51.100.10"))
        sources.append({
            "record": {
                "country_id": 2,
                "country": "Германия",
                "shortname": "DE",
                "listed_address": f"192.0.2.{10 + index}",
                "configuration": {"outbounds": []},
            },
            "outbounds": outbounds,
        })
    return sources


def make_snapshots(revision="offline-r1", provider="local-vless-v1", shared_tags=False):
    snapshots = []
    for group in GROUPS:
        countries = []
        for index, country in enumerate(group.countries):
            tag = f"shared-{index}" if shared_tags else f"{group.group_id}-{country.country_id}-{revision}"
            countries.append({
                "country_id": country.country_id,
                "outbounds": [vless(tag, "192.0.2.10")],
            })
        snapshots.append(normalize_snapshot(
            group_id=group.group_id,
            provider=provider,
            revision=revision,
            countries=countries,
        ))
    return tuple(snapshots)


def local_document(snapshots):
    return {
        "format": "local-vless-v1",
        "revision": snapshots[0].revision,
        "groups": [
            {
                "group_id": snapshot.group_id,
                "countries": [country.to_dict() for country in snapshot.countries],
            }
            for snapshot in snapshots
        ],
    }


def write_sotaexport(export_dir, snapshots):
    records = []
    outbounds = []
    index = 1
    for snapshot in snapshots:
        for country in snapshot.countries:
            for original in country.outbounds:
                outbound = copy.deepcopy(original)
                outbound["server"] = f"192.0.2.{index}"
                records.append({
                    "country_id": index,
                    "country": country.display_name,
                    "shortname": country.country_id,
                    "listed_address": outbound["server"],
                })
                outbounds.append(outbound)
                index += 1
    export_dir.mkdir(parents=True, exist_ok=True)
    (export_dir / "connection-list.json").write_text(
        json.dumps(records), encoding="utf-8"
    )
    (export_dir / "sing-box-outbounds.json").write_text(
        json.dumps({"outbounds": outbounds}), encoding="utf-8"
    )


@pytest.fixture
def fake_generation():
    return make_snapshots()
