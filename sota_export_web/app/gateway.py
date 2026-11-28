import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit

AUTO_TAG = "sota-auto"
AUTO_PORT = 12080
DIRECT_TAG = "direct"
DNS_TAG = "direct-dns"
PROBE_URL = "https://www.gstatic.com/generate_204"
PROBE_INTERVAL = "10m"
PROBE_TOLERANCE = 150
COUNTRY_PORT_MIN = 12100
COUNTRY_PORT_MAX = 65535
SOTA_RU_RULE_SET_PATHS = {
    "geoip": "/api/v1/public/storage/rule-sets/ru/geoip.srs",
    "geosite": "/api/v1/public/storage/rule-sets/ru/geosite.srs",
}

_MATCH_FIELDS = (
    "ip_version",
    "network",
    "protocol",
    "client",
    "domain",
    "domain_suffix",
    "domain_keyword",
    "domain_regex",
    "source_ip_cidr",
    "source_ip_is_private",
    "ip_cidr",
    "ip_is_private",
    "source_port",
    "source_port_range",
    "port",
    "port_range",
    "process_name",
    "process_path",
    "process_path_regex",
    "rule_set",
    "rule_set_ip_cidr_match_source",
    "invert",
)


def _slug(value: Any) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", str(value).lower()).strip("-.") or "country"


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _is_vless_reality_tcp(outbound: dict[str, Any]) -> bool:
    if outbound.get("type") != "vless":
        return False
    transport = outbound.get("transport") or {}
    tls = outbound.get("tls") or {}
    reality = tls.get("reality") or {}
    return (
        transport.get("type", "tcp") in {"tcp", "raw"}
        and bool(tls.get("enabled"))
        and bool(reality.get("enabled"))
    )


def _match_fields(rule: dict[str, Any]) -> dict[str, Any]:
    cleaned = {key: rule[key] for key in _MATCH_FIELDS if key in rule}
    if (
        "rule_set_ip_cidr_match_source" not in cleaned
        and "rule_set_ipcidr_match_source" in rule
    ):
        cleaned["rule_set_ip_cidr_match_source"] = rule["rule_set_ipcidr_match_source"]
    return cleaned


def _headless_rule(rule: Any) -> dict[str, Any] | None:
    if not isinstance(rule, dict):
        return None
    if rule.get("type") == "logical":
        if rule.get("mode") not in {"and", "or"}:
            return None
        children = []
        for child in _as_list(rule.get("rules")):
            cleaned_child = _headless_rule(child)
            if cleaned_child is None:
                return None
            children.append(cleaned_child)
        if not children:
            return None
        cleaned = {"type": "logical", "mode": rule["mode"], "rules": children}
        if "invert" in rule:
            cleaned["invert"] = rule["invert"]
        return cleaned
    cleaned = _match_fields(rule)
    return cleaned or None


def _rule_set_tags(rule: Any) -> set[str]:
    if not isinstance(rule, dict):
        return set()
    tags = {tag for tag in _as_list(rule.get("rule_set")) if isinstance(tag, str)}
    if rule.get("type") == "logical":
        for child in _as_list(rule.get("rules")):
            tags.update(_rule_set_tags(child))
    return tags


def _remote_rule_set(
    rule_set: Any,
    direct_tags: set[str],
) -> dict[str, Any] | None:
    if not isinstance(rule_set, dict) or rule_set.get("type") != "remote":
        return None
    tag = rule_set.get("tag")
    url = rule_set.get("url")
    if not isinstance(tag, str) or not tag or not isinstance(url, str):
        return None
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    cleaned = {"tag": tag, "type": "remote", "url": url}
    if rule_set.get("format") in {"source", "binary"}:
        cleaned["format"] = rule_set["format"]
    if isinstance(rule_set.get("update_interval"), str):
        cleaned["update_interval"] = rule_set["update_interval"]
    if "download_detour" in rule_set:
        cleaned["http_client"] = {"detour": AUTO_TAG}
    return cleaned


def _direct_routing(
    sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    source_rule_identities = set()
    generated_rule_identities = set()
    rule_sets: dict[str, dict[str, Any]] = {}
    skipped_rules = 0
    for source in sources:
        configuration = source["record"].get("configuration") or {}
        route = configuration.get("route") or {}
        direct_tags = {DIRECT_TAG}
        for outbound in configuration.get("outbounds") or []:
            if isinstance(outbound, dict) and outbound.get("type") == "direct":
                direct_tags.add(outbound.get("tag"))
        available_rule_sets = {}
        for rule_set in route.get("rule_set") or []:
            cleaned_rule_set = _remote_rule_set(rule_set, direct_tags)
            if cleaned_rule_set is not None:
                available_rule_sets[cleaned_rule_set["tag"]] = cleaned_rule_set
        for tag, rule_set in available_rule_sets.items():
            if SOTA_RU_RULE_SET_PATHS.get(tag) != urlsplit(rule_set["url"]).path:
                continue
            generated_rule = {
                "rule_set": [tag],
                "action": "route",
                "outbound": DIRECT_TAG,
            }
            identity = json.dumps(generated_rule, sort_keys=True, ensure_ascii=False)
            rules[identity] = generated_rule
            generated_rule_identities.add(identity)
            rule_sets[tag] = rule_set
        for original_rule in route.get("rules") or []:
            if not isinstance(original_rule, dict):
                continue
            if original_rule.get("outbound") not in direct_tags:
                continue
            if original_rule.get("action", "route") != "route":
                continue
            cleaned_rule = _headless_rule(original_rule)
            if cleaned_rule is None:
                skipped_rules += 1
                continue
            referenced_tags = _rule_set_tags(cleaned_rule)
            if any(tag not in available_rule_sets for tag in referenced_tags):
                skipped_rules += 1
                continue
            cleaned_rule.update({"action": "route", "outbound": DIRECT_TAG})
            identity = json.dumps(cleaned_rule, sort_keys=True, ensure_ascii=False)
            rules[identity] = cleaned_rule
            source_rule_identities.add(identity)
            for tag in referenced_tags:
                rule_sets[tag] = available_rule_sets[tag]
    generated_rule_identities -= source_rule_identities
    ordered_rules = [rules[key] for key in sorted(rules)]
    metadata = {
        "enabled": bool(ordered_rules),
        "source_rules": len(source_rule_identities),
        "generated_rules": len(generated_rule_identities),
        "skipped_unsupported_rules": skipped_rules,
        "remote_rule_sets": sorted(rule_sets),
        "private_destinations_direct": True,
        "dns": "local system resolver",
    }
    return ordered_rules, [rule_sets[tag] for tag in sorted(rule_sets)], metadata


def _country_port(identity: str, used_ports: set[int]) -> int:
    digest = hashlib.sha256(f"sota-gateway-port|{identity}".encode("utf-8")).hexdigest()
    port_range = COUNTRY_PORT_MAX - COUNTRY_PORT_MIN + 1
    port = COUNTRY_PORT_MIN + int(digest, 16) % port_range
    while port in used_ports:
        port = COUNTRY_PORT_MIN + (port - COUNTRY_PORT_MIN + 1) % port_range
    return port


def _country_groups(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    countries = {}
    for source in sources:
        record = source["record"]
        selected = [
            outbound["tag"]
            for outbound in source["outbounds"]
            if _is_vless_reality_tcp(outbound)
        ]
        if not selected:
            continue
        identity = json.dumps(
            [record.get("country_id"), record.get("shortname"), record.get("country")],
            ensure_ascii=False,
        )
        group = countries.setdefault(
            identity,
            {
                "identity": identity,
                "country_id": record.get("country_id"),
                "country": record.get("country"),
                "shortname": record.get("shortname"),
                "outbounds": set(),
            },
        )
        group["outbounds"].update(selected)

    listeners = []
    used_ports = {AUTO_PORT}
    used_choices = {"AUTO"}
    for identity in sorted(countries):
        group = countries[identity]
        digest = hashlib.sha256(f"sota-gateway-country|{identity}".encode("utf-8")).hexdigest()
        slug = _slug(group["shortname"] or group["country"] or group["country_id"])
        tag = f"sota-{slug}-{digest[:8]}"
        choice = str(group["shortname"] or f"COUNTRY-{group['country_id']}").upper()
        if choice in used_choices:
            choice = f"{choice}-{digest[:4].upper()}"
        used_choices.add(choice)
        port = _country_port(identity, used_ports)
        used_ports.add(port)
        listeners.append(
            {
                "choice": choice,
                "country_id": group["country_id"],
                "country": group["country"],
                "shortname": group["shortname"],
                "group_tag": tag,
                "listen": "127.0.0.1",
                "port": port,
                "user_inbound_tag": f"{tag}-user",
                "xray_outbound_tag": f"{tag}-xray",
                "outbounds": sorted(group["outbounds"]),
            }
        )
    return listeners


def build_gateway(sources: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    exported_outbounds = [
        outbound for source in sources for outbound in source["outbounds"]
    ]
    exported_tags = [outbound["tag"] for outbound in exported_outbounds]
    if len(exported_tags) != len(set(exported_tags)):
        raise ValueError("Gateway requires unique exported outbound tags")

    auto_outbounds = sorted(
        {
            outbound["tag"]
            for outbound in exported_outbounds
            if _is_vless_reality_tcp(outbound)
        }
    )
    if not auto_outbounds:
        raise ValueError("Gateway requires at least one VLESS REALITY TCP outbound")

    auto_listener = {
        "choice": "AUTO",
        "country_id": None,
        "country": None,
        "shortname": None,
        "group_tag": AUTO_TAG,
        "listen": "127.0.0.1",
        "port": AUTO_PORT,
        "user_inbound_tag": f"{AUTO_TAG}-user",
        "xray_outbound_tag": f"{AUTO_TAG}-xray",
        "outbounds": auto_outbounds,
    }
    listeners = [auto_listener, *_country_groups(sources)]
    group_tags = {listener["group_tag"] for listener in listeners}
    if (
        len(group_tags) != len(listeners)
        or group_tags & set(exported_tags)
        or DIRECT_TAG in exported_tags
    ):
        raise ValueError("Gateway group tags are not unique or conflict with exported tags")

    groups = [
        {
            "type": "urltest",
            "tag": listener["group_tag"],
            "outbounds": listener["outbounds"],
            "url": PROBE_URL,
            "interval": PROBE_INTERVAL,
            "tolerance": PROBE_TOLERANCE,
            "idle_timeout": "30m",
            "interrupt_exist_connections": False,
        }
        for listener in listeners
    ]
    inbounds = [
        {
            "type": "socks",
            "tag": f"{listener['group_tag']}-socks-in",
            "listen": listener["listen"],
            "listen_port": listener["port"],
        }
        for listener in listeners
    ]
    direct_rules, rule_sets, ru_direct = _direct_routing(sources)
    selection_rules = [
        {
            "inbound": [inbound["tag"]],
            "action": "route",
            "outbound": listener["group_tag"],
        }
        for inbound, listener in zip(inbounds, listeners, strict=True)
    ]
    route_rules = [
        {"action": "sniff"},
        {
            "domain": ["localhost"],
            "domain_suffix": [".localhost", ".local", ".internal", ".home.arpa"],
            "action": "route",
            "outbound": DIRECT_TAG,
        },
        {"ip_is_private": True, "action": "route", "outbound": DIRECT_TAG},
        *direct_rules,
        *selection_rules,
    ]
    configuration = {
        "log": {"level": "warn", "timestamp": True},
        "dns": {
            "servers": [{"type": "local", "tag": DNS_TAG}],
            "final": DNS_TAG,
        },
        "inbounds": inbounds,
        "outbounds": [
            *groups,
            *exported_outbounds,
            {"type": "direct", "tag": DIRECT_TAG},
        ],
        "route": {
            "rules": route_rules,
            "rule_set": rule_sets,
            "final": AUTO_TAG,
            "default_domain_resolver": {"server": DNS_TAG},
        },
    }

    ungrouped = [
        {"tag": outbound["tag"], "type": outbound["type"]}
        for outbound in exported_outbounds
        if outbound["tag"] not in auto_outbounds
    ]
    public_listeners = [
        {key: value for key, value in listener.items() if key != "outbounds"}
        for listener in listeners
    ]
    integration = {
        "schema_version": 1,
        "sidecar": {
            "config_file": "sing-box-gateway.json",
            "minimum_sing_box_version": "1.12.0",
            "listen": "127.0.0.1",
            "probe": {
                "url": PROBE_URL,
                "interval": PROBE_INTERVAL,
                "tolerance_ms": PROBE_TOLERANCE,
            },
        },
        "selection": {
            "included": "VLESS REALITY over TCP/raw only",
            "excluded_protocols": ["hysteria2"],
            "hysteria2_exported_but_ungrouped": sum(
                outbound["type"] == "hysteria2" for outbound in exported_outbounds
            ),
            "hysteria2_note": "Hysteria2 remains available as an outbound but is not in urltest groups because sidecar grouping has not been live-tested.",
            "ungrouped_outbounds": ungrouped,
        },
        "listeners": public_listeners,
        "ru_direct": ru_direct,
        "xray": {
            "outbounds": [
                {
                    "tag": listener["xray_outbound_tag"],
                    "protocol": "socks",
                    "settings": {
                        "servers": [
                            {
                                "address": listener["listen"],
                                "port": listener["port"],
                                "users": [],
                            }
                        ]
                    },
                }
                for listener in listeners
            ],
            "routing": {
                "rules": [
                    {
                        "type": "field",
                        "inboundTag": [listener["user_inbound_tag"]],
                        "outboundTag": listener["xray_outbound_tag"],
                    }
                    for listener in listeners
                ]
            },
        },
    }
    return configuration, integration
