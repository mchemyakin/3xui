from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Iterable
from urllib.parse import urlsplit

from .groups import GROUPS, GROUP_BY_ID
from .sources import NormalizedSnapshot, normalize_snapshot, validate_generation

DIRECT_TAG = "direct"
DNS_TAG = "direct-dns"
SOTA_RU_RULE_SET_PATHS = {
    "geoip": "/api/v1/public/storage/rule-sets/ru/geoip.srs",
    "geosite": "/api/v1/public/storage/rule-sets/ru/geosite.srs",
}
RU_DIRECT_DOMAIN_SUFFIXES = [".ru", ".рф", ".su"]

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


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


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


def _remote_rule_set(rule_set: Any) -> dict[str, Any] | None:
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
    cleaned = {
        "tag": tag,
        "type": "remote",
        "url": url,
        "http_client": {"detour": DIRECT_TAG},
    }
    if rule_set.get("format") in {"source", "binary"}:
        cleaned["format"] = rule_set["format"]
    return cleaned


def _direct_routing(
    sources: Iterable[dict[str, Any]],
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
            cleaned_rule_set = _remote_rule_set(rule_set)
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
        "enabled": True,
        "source_rules": len(source_rule_identities),
        "generated_rules": len(generated_rule_identities),
        "skipped_unsupported_rules": skipped_rules,
        "remote_rule_sets": sorted(rule_sets),
        "domain_suffixes": RU_DIRECT_DOMAIN_SUFFIXES,
        "private_destinations_direct": True,
        "dns": "local system resolver",
        "rkn_upstream": False,
    }
    return ordered_rules, [rule_sets[tag] for tag in sorted(rule_sets)], metadata


def country_selector_tag(group_id: str, country_id: str) -> str:
    if group_id not in GROUP_BY_ID:
        raise ValueError("Unknown group_id")
    if not re.fullmatch(r"[A-Z]{2}", country_id):
        raise ValueError("Invalid country_id")
    return f"sota-{group_id}-{country_id.lower()}"


def _normalized_generation(
    snapshots: Iterable[NormalizedSnapshot],
) -> tuple[NormalizedSnapshot, ...]:
    supplied = tuple(snapshots)
    by_group = {}
    for snapshot in supplied:
        if not isinstance(snapshot, NormalizedSnapshot):
            raise ValueError("Gateway requires five NormalizedSnapshot instances")
        if snapshot.group_id in by_group:
            raise ValueError("Gateway generation contains duplicate group snapshots")
        by_group[snapshot.group_id] = snapshot
    if set(by_group) != set(GROUP_BY_ID) or len(supplied) != len(GROUPS):
        raise ValueError("Gateway requires exactly one snapshot for every device group")
    normalized = tuple(
        normalize_snapshot(
            group_id=group.group_id,
            provider=by_group[group.group_id].provider,
            revision=by_group[group.group_id].revision,
            countries=[
                country.to_dict()
                for country in by_group[group.group_id].countries
            ],
        )
        for group in GROUPS
    )
    tags = [
        outbound["tag"]
        for snapshot in normalized
        for country in snapshot.countries
        for outbound in country.outbounds
    ]
    reserved = {DIRECT_TAG, DNS_TAG}
    reserved.update(group.tag for group in GROUPS)
    reserved.update(
        country_selector_tag(group.group_id, country.country_id)
        for group in GROUPS
        for country in group.countries
    )
    if len(tags) != len(set(tags)) or reserved.intersection(tags):
        namespaced = []
        for snapshot in normalized:
            countries = []
            for country in snapshot.countries:
                outbounds = []
                for outbound in country.outbounds:
                    replacement = copy.deepcopy(outbound)
                    digest = hashlib.sha256(outbound["tag"].encode("utf-8")).hexdigest()
                    replacement["tag"] = (
                        f"sota-node-{snapshot.group_id}-{country.country_id.lower()}-"
                        f"{digest[:16]}"
                    )
                    outbounds.append(replacement)
                countries.append({
                    "country_id": country.country_id,
                    "outbounds": outbounds,
                })
            namespaced.append(
                normalize_snapshot(
                    group_id=snapshot.group_id,
                    provider=snapshot.provider,
                    revision=snapshot.revision,
                    countries=countries,
                )
            )
        normalized = tuple(namespaced)
    return validate_generation(normalized)


def build_gateway(
    snapshots: Iterable[NormalizedSnapshot],
    *,
    routing_sources: Iterable[dict[str, Any]] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    generation = _normalized_generation(snapshots)
    group_selectors = []
    country_selectors = []
    exported_outbounds = []
    listener_metadata = []

    for group, snapshot in zip(GROUPS, generation, strict=True):
        country_tags = []
        country_metadata = []
        for country_spec, country in zip(group.countries, snapshot.countries, strict=True):
            tag = country_selector_tag(group.group_id, country_spec.country_id)
            outbounds = sorted(country.outbounds, key=lambda outbound: outbound["tag"])
            outbound_tags = [outbound["tag"] for outbound in outbounds]
            country_selectors.append({
                "type": "selector",
                "tag": tag,
                "outbounds": outbound_tags,
                "default": outbound_tags[0],
            })
            exported_outbounds.extend(copy.deepcopy(outbounds))
            country_tags.append(tag)
            country_metadata.append({
                "country_id": country_spec.country_id,
                "display_name": country_spec.display_name,
                "selector_tag": tag,
            })
        default = sorted(country_tags)[0]
        group_selectors.append({
            "type": "selector",
            "tag": group.tag,
            "outbounds": country_tags,
            "default": default,
        })
        listener_metadata.append({
            "choice": group.group_id.upper().replace("-", "_"),
            "group_id": group.group_id,
            "group_tag": group.tag,
            "listen": group.listen,
            "port": group.port,
            "user_inbound_tag": f"{group.tag}-user",
            "xray_outbound_tag": f"{group.tag}-xray",
            "default": default,
            "countries": country_metadata,
        })

    inbounds = [
        {
            "type": "socks",
            "tag": f"{listener['group_tag']}-socks-in",
            "listen": listener["listen"],
            "listen_port": listener["port"],
        }
        for listener in listener_metadata
    ]
    direct_rules, rule_sets, ru_direct = _direct_routing(routing_sources)
    selection_rules = [
        {
            "inbound": [inbound["tag"]],
            "action": "route",
            "outbound": listener["group_tag"],
        }
        for inbound, listener in zip(inbounds, listener_metadata, strict=True)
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
        {
            "domain_suffix": RU_DIRECT_DOMAIN_SUFFIXES,
            "action": "route",
            "outbound": DIRECT_TAG,
        },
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
            *group_selectors,
            *country_selectors,
            *exported_outbounds,
            {"type": "direct", "tag": DIRECT_TAG},
        ],
        "route": {
            "rules": route_rules,
            "rule_set": rule_sets,
            "final": GROUPS[0].tag,
            "default_domain_resolver": {"server": DNS_TAG},
        },
    }

    integration = {
        "schema_version": 1,
        "sidecar": {
            "config_file": "sing-box-gateway.json",
            "minimum_sing_box_version": "1.12.0",
            "listen": "127.0.0.1",
            "health_checks": {"enabled": False, "mode": "manual-selectors-only"},
        },
        "selection": {
            "included": "VLESS REALITY over TCP/raw only",
            "excluded_protocols": ["hysteria2"],
            "hysteria2_exported_but_ungrouped": 0,
            "ungrouped_outbounds": [],
        },
        "listeners": listener_metadata,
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
                for listener in listener_metadata
            ],
            "routing": {
                "rules": [
                    {
                        "type": "field",
                        "inboundTag": [listener["user_inbound_tag"]],
                        "outboundTag": listener["xray_outbound_tag"],
                    }
                    for listener in listener_metadata
                ]
            },
        },
    }
    return configuration, integration
