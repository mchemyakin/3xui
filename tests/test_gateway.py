import json

import pytest

from sota_3xui_gateway.gateway import build_gateway, country_selector_tag
from sota_3xui_gateway.groups import GROUPS
from tests.conftest import TEST_VLESS_UUID, make_snapshots


def test_gateway_has_five_loopback_groups_and_manual_country_selectors(fake_generation):
    gateway, integration = build_gateway(fake_generation)

    assert len(gateway["inbounds"]) == 5
    assert [inbound["listen_port"] for inbound in gateway["inbounds"]] == [
        12101, 12102, 12103, 12104, 12105
    ]
    assert all(inbound["type"] == "socks" for inbound in gateway["inbounds"])
    assert all(inbound["listen"] == "127.0.0.1" for inbound in gateway["inbounds"])

    selectors = [item for item in gateway["outbounds"] if item["type"] == "selector"]
    nodes = [item for item in gateway["outbounds"] if item["type"] == "vless"]
    assert len(selectors) == 25
    assert len(nodes) == 20
    assert not any(item["type"] in {"urltest", "hysteria2"} for item in gateway["outbounds"])
    assert gateway["route"]["final"] == "sota-group-1"
    serialized = json.dumps({"gateway": gateway, "integration": integration})
    assert "generate_204" not in serialized
    assert "observatory" not in serialized.lower()
    assert '"probe"' not in serialized
    assert '"interval"' not in serialized
    assert integration["sidecar"]["health_checks"]["enabled"] is False

    for group in GROUPS:
        selector = next(item for item in selectors if item["tag"] == group.tag)
        expected_countries = [
            country_selector_tag(group.group_id, country.country_id)
            for country in group.countries
        ]
        assert selector["outbounds"] == expected_countries
        assert selector["default"] == min(expected_countries)


def test_nodes_cannot_cross_group_or_country_and_duplicate_tags_are_namespaced():
    snapshots = make_snapshots(shared_tags=True)

    gateway, _ = build_gateway(snapshots)

    selectors = {
        item["tag"]: item
        for item in gateway["outbounds"]
        if item["type"] == "selector"
    }
    nodes = {
        item["tag"]: item
        for item in gateway["outbounds"]
        if item["type"] == "vless"
    }
    assigned = set()
    for snapshot, group in zip(snapshots, GROUPS, strict=True):
        group_node_tags = set()
        for country in snapshot.countries:
            tag = country_selector_tag(group.group_id, country.country_id)
            selected = selectors[tag]["outbounds"]
            assert len(selected) == len(country.outbounds)
            assert all(node.startswith(f"sota-node-{group.group_id}-") for node in selected)
            assert not assigned.intersection(selected)
            assigned.update(selected)
            group_node_tags.update(selected)
            assert selectors[tag]["default"] == min(selected)
        assert set(selectors[group.tag]["outbounds"]) == {
            country_selector_tag(group.group_id, country.country_id)
            for country in group.countries
        }
        assert group_node_tags <= assigned
    assert assigned == set(nodes)

    reordered_gateway, _ = build_gateway(tuple(reversed(snapshots)))
    assert reordered_gateway == gateway


def test_gateway_rejects_incomplete_or_duplicate_group_generation(fake_generation):
    with pytest.raises(ValueError, match="exactly one"):
        build_gateway(fake_generation[:-1])
    with pytest.raises(ValueError, match="duplicate group"):
        build_gateway([fake_generation[0], *fake_generation])
    with pytest.raises(ValueError, match="NormalizedSnapshot"):
        build_gateway([snapshot.to_dict() for snapshot in fake_generation])


def test_gateway_preserves_private_localhost_and_safe_ru_direct(fake_generation, fake_api):
    fake_api[0]["record"]["configuration"]["route"] = {
        "rules": [
            {"rule_set": ["geosite-ru"], "outbound": "direct"},
            {
                "type": "logical",
                "mode": "or",
                "rules": [
                    {"rule_set": ["geoip-ru"]},
                    {"domain_suffix": [".ru"]},
                ],
                "outbound": "direct",
            },
            {"domain": ["proxied.example"], "outbound": "proxy-1"},
            {"rule_set": ["missing-rules"], "outbound": "direct"},
        ],
        "rule_set": [
            {
                "tag": "geosite-ru",
                "type": "remote",
                "format": "binary",
                "url": "https://rules.example/geosite-ru.srs",
                "download_detour": "direct",
                "update_interval": "1d",
            },
            {
                "tag": "geoip-ru",
                "type": "remote",
                "format": "binary",
                "url": "https://rules.example/geoip-ru.srs",
                "download_detour": "proxy",
            },
        ],
    }

    gateway, integration = build_gateway(fake_generation, routing_sources=fake_api)

    private_rule = next(
        rule for rule in gateway["route"]["rules"] if rule.get("ip_is_private") is True
    )
    assert private_rule == {"ip_is_private": True, "action": "route", "outbound": "direct"}
    local_rule = next(
        rule for rule in gateway["route"]["rules"] if rule.get("domain") == ["localhost"]
    )
    assert local_rule["outbound"] == "direct"
    assert ".local" in local_rule["domain_suffix"]
    static_ru = next(
        rule for rule in gateway["route"]["rules"] if rule.get("domain_suffix") == [".ru", ".рф", ".su"]
    )
    assert static_ru["outbound"] == "direct"
    ru_rules = [
        rule
        for rule in gateway["route"]["rules"]
        if rule.get("outbound") == "direct" and "rule_set" in json.dumps(rule)
    ]
    assert len(ru_rules) == 2
    assert "proxied.example" not in json.dumps(ru_rules)
    rule_sets = {item["tag"]: item for item in gateway["route"]["rule_set"]}
    assert set(rule_sets) == {"geoip-ru", "geosite-ru"}
    assert all(item["http_client"] == {"detour": "direct"} for item in rule_sets.values())
    assert all("download_detour" not in item for item in rule_sets.values())
    assert all("update_interval" not in item for item in rule_sets.values())
    assert gateway["dns"] == {
        "servers": [{"type": "local", "tag": "direct-dns"}],
        "final": "direct-dns",
    }
    assert integration["ru_direct"] == {
        "enabled": True,
        "source_rules": 2,
        "generated_rules": 0,
        "skipped_unsupported_rules": 1,
        "remote_rule_sets": ["geoip-ru", "geosite-ru"],
        "domain_suffixes": [".ru", ".рф", ".su"],
        "private_destinations_direct": True,
        "dns": "local system resolver",
        "rkn_upstream": False,
    }


def test_gateway_generates_only_trusted_sota_ru_rule_sets(fake_generation, fake_api):
    route = {
        "rule_set": [
            {
                "tag": "geoip",
                "type": "remote",
                "format": "binary",
                "url": "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs",
            },
            {
                "tag": "geosite",
                "type": "remote",
                "format": "binary",
                "url": "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geosite.srs",
            },
        ]
    }
    for source in fake_api:
        source["record"]["configuration"]["route"] = route

    gateway, integration = build_gateway(fake_generation, routing_sources=fake_api)

    generated = [
        rule for rule in gateway["route"]["rules"]
        if rule.get("outbound") == "direct" and "rule_set" in rule
    ]
    assert {tuple(rule["rule_set"]) for rule in generated} == {("geoip",), ("geosite",)}
    assert integration["ru_direct"]["generated_rules"] == 2


@pytest.mark.parametrize(
    "rule_set",
    [
        {"tag": "other", "type": "remote", "url": "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs"},
        {"tag": "geoip", "type": "remote", "url": "http://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs"},
        {"tag": "geoip", "type": "remote", "url": "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs?token=secret"},
        {"tag": "geoip", "type": "remote", "url": "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs.extra"},
    ],
)
def test_gateway_rejects_untrusted_ru_rule_sets(fake_generation, fake_api, rule_set):
    for source in fake_api:
        source["record"]["configuration"]["route"] = {"rule_set": [rule_set]}

    gateway, integration = build_gateway(fake_generation, routing_sources=fake_api)

    assert gateway["route"]["rule_set"] == []
    assert integration["ru_direct"]["remote_rule_sets"] == []
    assert integration["ru_direct"]["enabled"] is True


def test_integration_mapping_is_stable_and_contains_no_upstream_secrets(fake_generation):
    gateway, integration = build_gateway(fake_generation)

    listeners = integration["listeners"]
    assert len(listeners) == len(integration["xray"]["outbounds"]) == 5
    assert len(integration["xray"]["routing"]["rules"]) == 5
    for listener, outbound, rule in zip(
        listeners,
        integration["xray"]["outbounds"],
        integration["xray"]["routing"]["rules"],
        strict=True,
    ):
        assert outbound == {
            "tag": listener["xray_outbound_tag"],
            "protocol": "socks",
            "settings": {
                "servers": [{
                    "address": "127.0.0.1",
                    "port": listener["port"],
                    "users": [],
                }]
            },
        }
        assert rule == {
            "type": "field",
            "inboundTag": [listener["user_inbound_tag"]],
            "outboundTag": listener["xray_outbound_tag"],
        }

    serialized = json.dumps(integration)
    assert TEST_VLESS_UUID not in serialized
    assert "test-public-key" not in serialized
    assert "192.0.2." not in serialized
    assert "offline-r1" not in serialized
    assert TEST_VLESS_UUID in json.dumps(gateway)

    _, reordered_integration = build_gateway(tuple(reversed(fake_generation)))
    assert reordered_integration == integration
