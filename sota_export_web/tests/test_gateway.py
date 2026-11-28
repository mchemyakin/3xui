import asyncio
import io
import json
import zipfile

from app.archive import build_archive
from app.exporter import export_subscription
from tests.conftest import TEST_DEVICE, TEST_KEY, TEST_VLESS_UUID


def run_archive(fake_api):
    result = asyncio.run(
        export_subscription(TEST_KEY, TEST_DEVICE, transport=fake_api.transport)
    )
    return result


def read_gateway(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return (
            json.loads(archive.read("sing-box-gateway.json")),
            json.loads(archive.read("3x-ui-gateway.json")),
            json.loads(archive.read("sing-box-outbounds.json")),
        )


def test_gateway_binds_loopback_and_groups_only_vless_reality(fake_api):
    result = run_archive(fake_api)

    gateway, integration, exported = read_gateway(build_archive(result))

    assert len(gateway["inbounds"]) == 2
    assert all(inbound["type"] == "socks" for inbound in gateway["inbounds"])
    assert all(inbound["listen"] == "127.0.0.1" for inbound in gateway["inbounds"])
    assert len({inbound["listen_port"] for inbound in gateway["inbounds"]}) == 2
    assert gateway["inbounds"][0]["listen_port"] == 12080

    exported_tags = {outbound["tag"] for outbound in exported}
    gateway_tags = [outbound["tag"] for outbound in gateway["outbounds"]]
    assert len(gateway_tags) == len(set(gateway_tags))
    assert exported_tags <= set(gateway_tags)
    groups = [outbound for outbound in gateway["outbounds"] if outbound["type"] == "urltest"]
    assert len(groups) == 2
    assert all(group["url"] == "https://www.gstatic.com/generate_204" for group in groups)
    assert all(group["interval"] == "10m" for group in groups)
    assert all(group["tolerance"] == 150 for group in groups)

    vless_tags = sorted(
        outbound["tag"] for outbound in exported if outbound["type"] == "vless"
    )
    hysteria_tags = {
        outbound["tag"] for outbound in exported if outbound["type"] == "hysteria2"
    }
    auto = next(group for group in groups if group["tag"] == "sota-auto")
    country = next(group for group in groups if group["tag"] != "sota-auto")
    assert auto["outbounds"] == vless_tags
    assert country["outbounds"] == vless_tags
    assert not hysteria_tags.intersection(
        tag for group in groups for tag in group["outbounds"]
    )
    assert integration["selection"]["hysteria2_exported_but_ungrouped"] == 1
    assert integration["selection"]["excluded_protocols"] == ["hysteria2"]
    assert [listener["choice"] for listener in integration["listeners"]] == ["AUTO", "DE"]
    assert all(listener["shortname"] != "BST" for listener in integration["listeners"])


def test_gateway_preserves_remote_ru_direct_and_uses_local_dns(fake_api):
    result = run_archive(fake_api)
    result.records[0]["configuration"]["route"] = {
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

    gateway, integration, _ = read_gateway(build_archive(result))

    private_rule = next(
        rule for rule in gateway["route"]["rules"] if rule.get("ip_is_private") is True
    )
    assert private_rule["action"] == "route"
    assert private_rule["outbound"] == "direct"
    local_rule = next(
        rule for rule in gateway["route"]["rules"] if rule.get("domain") == ["localhost"]
    )
    assert local_rule["outbound"] == "direct"
    assert ".local" in local_rule["domain_suffix"]
    ru_rules = [
        rule
        for rule in gateway["route"]["rules"]
        if rule.get("outbound") == "direct" and "rule_set" in json.dumps(rule)
    ]
    assert len(ru_rules) == 2
    assert all(rule["action"] == "route" for rule in ru_rules)
    assert "proxied.example" not in json.dumps(ru_rules)
    assert {rule_set["tag"] for rule_set in gateway["route"]["rule_set"]} == {
        "geoip-ru",
        "geosite-ru",
    }
    rule_sets = {rule_set["tag"]: rule_set for rule_set in gateway["route"]["rule_set"]}
    assert rule_sets["geosite-ru"]["http_client"] == {"detour": "sota-auto"}
    assert rule_sets["geosite-ru"]["update_interval"] == "1d"
    assert rule_sets["geoip-ru"]["http_client"] == {"detour": "sota-auto"}
    assert all("download_detour" not in rule_set for rule_set in rule_sets.values())
    assert gateway["dns"] == {
        "servers": [{"type": "local", "tag": "direct-dns"}],
        "final": "direct-dns",
    }
    assert gateway["route"]["default_domain_resolver"] == {"server": "direct-dns"}
    assert gateway["route"]["final"] == "sota-auto"
    assert integration["ru_direct"] == {
        "enabled": True,
        "source_rules": 2,
        "generated_rules": 0,
        "skipped_unsupported_rules": 1,
        "remote_rule_sets": ["geoip-ru", "geosite-ru"],
        "private_destinations_direct": True,
        "dns": "local system resolver",
    }


def test_gateway_generates_ru_direct_for_actual_sota_route_shape(fake_api):
    result = run_archive(fake_api)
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
    assert "rules" not in route
    for record in result.records:
        record["configuration"]["route"] = route

    gateway, integration, _ = read_gateway(build_archive(result))

    generated = [
        rule
        for rule in gateway["route"]["rules"]
        if rule.get("outbound") == "direct" and "rule_set" in rule
    ]
    assert {tuple(rule["rule_set"]) for rule in generated} == {
        ("geoip",),
        ("geosite",),
    }
    assert all(rule["action"] == "route" for rule in generated)
    assert {rule_set["tag"] for rule_set in gateway["route"]["rule_set"]} == {
        "geoip",
        "geosite",
    }
    assert integration["ru_direct"] == {
        "enabled": True,
        "source_rules": 0,
        "generated_rules": 2,
        "skipped_unsupported_rules": 0,
        "remote_rule_sets": ["geoip", "geosite"],
        "private_destinations_direct": True,
        "dns": "local system resolver",
    }


def test_gateway_does_not_generate_ru_direct_for_untrusted_rule_sets(fake_api):
    result = run_archive(fake_api)
    base = "https://sotacdn.test/api/v1/public/storage/rule-sets/ru/geoip.srs"
    variants = [
        {"tag": "other", "type": "remote", "format": "binary", "url": base},
        {
            "tag": "geoip",
            "type": "remote",
            "format": "binary",
            "url": base.replace("https:", "http:"),
        },
        {
            "tag": "geoip",
            "type": "remote",
            "format": "binary",
            "url": f"{base}?token=secret",
        },
        {
            "tag": "geoip",
            "type": "remote",
            "format": "binary",
            "url": f"{base}.extra",
        },
    ]
    for rule_set in variants:
        for record in result.records:
            record["configuration"]["route"] = {"rule_set": [rule_set]}

        gateway, integration, _ = read_gateway(build_archive(result))

        assert gateway["route"]["rule_set"] == []
        assert integration["ru_direct"]["enabled"] is False
        assert integration["ru_direct"]["source_rules"] == 0
        assert integration["ru_direct"]["generated_rules"] == 0
        assert integration["ru_direct"]["remote_rule_sets"] == []


def test_3x_ui_mapping_is_deterministic_and_contains_no_server_credentials(fake_api):
    result = run_archive(fake_api)
    gateway, integration, _ = read_gateway(build_archive(result))

    listeners = integration["listeners"]
    xray_outbounds = integration["xray"]["outbounds"]
    routing_rules = integration["xray"]["routing"]["rules"]
    assert len(listeners) == len(xray_outbounds) == len(routing_rules) == 2
    for listener, outbound, rule in zip(
        listeners, xray_outbounds, routing_rules, strict=True
    ):
        assert outbound == {
            "tag": listener["xray_outbound_tag"],
            "protocol": "socks",
            "settings": {
                "servers": [
                    {
                        "address": "127.0.0.1",
                        "port": listener["port"],
                        "users": [],
                    }
                ]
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
    assert "test-hysteria-password" not in serialized
    assert "192.0.2." not in serialized
    assert TEST_VLESS_UUID in json.dumps(gateway)

    result.records.reverse()
    _, reordered_integration, _ = read_gateway(build_archive(result))
    assert reordered_integration == integration
