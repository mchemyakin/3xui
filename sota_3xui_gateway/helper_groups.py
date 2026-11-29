from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .gateway import DIRECT_TAG, build_gateway, country_selector_tag
from .groups import GROUPS
from .helper_sanitize import HelperError, sanitized_endpoint_host
from .state import _atomic_write, _json_bytes, _private_dir
from .xui import managed_group_for_remark

_GROUP_ID = re.compile(r"group-[1-9][0-9]*")
AUTO_COOLDOWN_SECONDS = 6 * 3600
AUTO_BAD_MS = 400
AUTO_BAD_STREAK = 2
AUTO_CANDIDATE_MS = 250
AUTO_IMPROVEMENT_MS = 150


def node_index(snapshots: Iterable[Any]) -> dict[str, dict[str, Any]]:
    result = {}
    for snapshot in snapshots:
        for country in snapshot.countries:
            for outbound in country.outbounds:
                result[outbound["tag"]] = {
                    "node_id": outbound["tag"],
                    "country_id": country.country_id,
                    "display_name": country.display_name,
                    "address": sanitized_endpoint_host(outbound.get("server")),
                }
    return result


def _auto_state(
    selected_node_id: str | None, *, auto_select: bool = False
) -> dict[str, Any]:
    return {
        "selected_node_id": selected_node_id,
        "auto_select": auto_select,
        "bad_streak": 0,
        "previous_node_id": None,
        "last_switch_reason": None,
        "last_switch_at": None,
        "manual_override": False,
    }


def default_quarantine(snapshots: Iterable[Any]) -> dict[str, dict[str, Any]]:
    return {
        node_id: {
            "enabled": True,
            "bad_streak": 0,
            "good_streak": 0,
            "disabled_since": None,
            "last_change_reason": None,
        }
        for node_id in node_index(snapshots)
    }


def default_layout(
    snapshots: Iterable[Any], legacy_selections: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    ordered = tuple(snapshots)
    by_group = {snapshot.group_id: snapshot for snapshot in ordered}
    legacy_selections = legacy_selections or {}
    result = []
    for index, group in enumerate(GROUPS):
        snapshot = by_group[group.group_id]
        country = min(snapshot.countries, key=lambda item: item.country_id)
        selected = min(outbound["tag"] for outbound in country.outbounds)
        legacy = legacy_selections.get(group.group_id)
        if isinstance(legacy, Mapping):
            legacy_country = next(
                (item for item in snapshot.countries if item.country_id == legacy.get("country_id")),
                None,
            )
            if legacy_country is not None and legacy.get("node_id") in {
                outbound["tag"] for outbound in legacy_country.outbounds
            }:
                selected = legacy["node_id"]
        result.append({
            "group_id": group.group_id,
            "display_name": group.group_id,
            "listen": group.listen,
            "port": group.port,
            "public_port": 18500 + index + 1,
            "node_ids": sorted(
                outbound["tag"]
                for country in snapshot.countries
                for outbound in country.outbounds
            ),
            **_auto_state(selected),
            "reality": None,
        })
    return result


def empty_layout() -> list[dict[str, Any]]:
    result = []
    for index, group in enumerate(GROUPS):
        result.append({
            "group_id": group.group_id,
            "display_name": group.group_id,
            "listen": group.listen,
            "port": group.port,
            "public_port": 18500 + index + 1,
            "node_ids": [],
            **_auto_state(None),
            "reality": None,
        })
    return result


def unassigned_nodes(layout: Iterable[Mapping[str, Any]], nodes: Mapping[str, Any]) -> list[str]:
    assigned = {
        node_id for group in layout for node_id in group["node_ids"]
    }
    return sorted(set(nodes) - assigned)


def _validate_display_name(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 128
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise HelperError("invalid_request")
    return value.strip()


def validate_layout(layout: Any, nodes: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(layout, list):
        raise HelperError("internal_error")
    group_ids = set()
    assigned = set()
    ports = set()
    public_ports = set()
    for group in layout:
        if not isinstance(group, dict):
            raise HelperError("internal_error")
        group_id = group.get("group_id")
        if not isinstance(group_id, str) or not _GROUP_ID.fullmatch(group_id) or group_id in group_ids:
            raise HelperError("internal_error")
        group_ids.add(group_id)
        _validate_display_name(group.get("display_name"))
        if group.get("listen") != "127.0.0.1":
            raise HelperError("internal_error")
        port = group.get("port")
        public_port = group.get("public_port")
        if (
            isinstance(port, bool) or not isinstance(port, int) or not 12101 <= port <= 65535
            or isinstance(public_port, bool) or not isinstance(public_port, int)
            or not 18501 <= public_port <= 65535 or port in ports or public_port in public_ports
        ):
            raise HelperError("internal_error")
        ports.add(port)
        public_ports.add(public_port)
        node_ids = group.get("node_ids")
        if not isinstance(node_ids, list) or any(
            not isinstance(node_id, str) or node_id not in nodes for node_id in node_ids
        ):
            raise HelperError("internal_error")
        if len(node_ids) != len(set(node_ids)) or assigned.intersection(node_ids):
            raise HelperError("internal_error")
        assigned.update(node_ids)
        selected = group.get("selected_node_id")
        if selected is not None and selected not in node_ids:
            raise HelperError("internal_error")
        if not node_ids and selected is not None:
            raise HelperError("internal_error")
        if not isinstance(group.get("auto_select"), bool) or not isinstance(group.get("bad_streak"), int):
            raise HelperError("internal_error")
        if group["bad_streak"] < 0 or not isinstance(group.get("manual_override"), bool):
            raise HelperError("internal_error")
    return layout


def validate_quarantine(
    quarantine: Any, nodes: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    if not isinstance(quarantine, dict) or not set(quarantine) <= set(nodes):
        raise HelperError("internal_error")
    for node_id, state in quarantine.items():
        if (
            not isinstance(state, dict)
            or set(state) != {
                "enabled", "bad_streak", "good_streak", "disabled_since", "last_change_reason"
            }
            or not isinstance(state["enabled"], bool)
            or not isinstance(state["bad_streak"], int)
            or not isinstance(state["good_streak"], int)
            or state["bad_streak"] < 0
            or state["good_streak"] < 0
            or (
                state["disabled_since"] is not None
                and not isinstance(state["disabled_since"], str)
            )
            or (
                state["last_change_reason"] is not None
                and state["last_change_reason"] not in {"bad_2_passes", "recovered_2_good_passes"}
            )
        ):
            raise HelperError("internal_error")
    return quarantine


class GroupLayoutStore:
    def __init__(self, root: Path, legacy_selections: Any) -> None:
        self.root = Path(root)
        self.path = self.root / "group-layouts.json"
        self.legacy_selections = legacy_selections
        self.extra_nodes: dict[str, dict[str, Any]] = {}
        _private_dir(self.root)

    def _nodes(self, snapshots: Iterable[Any]) -> dict[str, dict[str, Any]]:
        return {**node_index(snapshots), **copy.deepcopy(self.extra_nodes)}

    def _document(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema_version": 1, "next_group_number": 6, "generations": {}}
        try:
            if self.path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(document.get("next_group_number"), int)
            or not isinstance(document.get("generations"), dict)
        ):
            raise HelperError("internal_error")
        return document

    def get(self, generation_id: str, snapshots: Iterable[Any]) -> list[dict[str, Any]]:
        ordered = tuple(snapshots)
        nodes = self._nodes(ordered)
        document = self._document()
        generation = document["generations"].get(generation_id)
        if generation is None:
            legacy = self.legacy_selections.load().get(generation_id, {})
            return default_layout(ordered, legacy)
        if not isinstance(generation, dict) or not isinstance(generation.get("groups"), list):
            raise HelperError("internal_error")
        layout = copy.deepcopy(generation["groups"])
        known_layout = {
            group["group_id"]: group for group in layout if isinstance(group, dict)
        }
        default = {group["group_id"]: group for group in default_layout(ordered)} if any(snapshot.countries for snapshot in ordered) else {}
        for group_id, default_group in default.items():
            if group_id not in known_layout and generation.get("default_five", True):
                layout.append(default_group)
        for group in layout:
            group["node_ids"] = [
                node_id for node_id in group.get("node_ids", []) if node_id in nodes
            ]
            if group.get("selected_node_id") not in group["node_ids"]:
                group["selected_node_id"] = min(group["node_ids"]) if group["node_ids"] else None
                group["bad_streak"] = 0
        validate_layout(layout, nodes)
        return layout

    def quarantine(
        self, generation_id: str, snapshots: Iterable[Any]
    ) -> dict[str, dict[str, Any]]:
        defaults = default_quarantine(snapshots)
        for node_id in self.extra_nodes:
            defaults.setdefault(node_id, {
                "enabled": True,
                "bad_streak": 0,
                "good_streak": 0,
                "disabled_since": None,
                "last_change_reason": None,
            })
        generation = self._document()["generations"].get(generation_id, {})
        stored = generation.get("quarantine", {}) if isinstance(generation, dict) else {}
        validate_quarantine(stored, defaults | {node_id: {} for node_id in stored})
        for node_id, state in stored.items():
            if node_id in defaults:
                defaults[node_id] = copy.deepcopy(state)
        return defaults

    def save(
        self,
        generation_id: str,
        snapshots: Iterable[Any],
        layout: list[dict[str, Any]],
        quarantine: Mapping[str, Any] | None = None,
    ) -> None:
        ordered = tuple(snapshots)
        nodes = self._nodes(ordered)
        validate_layout(layout, nodes)
        document = self._document()
        if quarantine is None:
            quarantine = self.quarantine(generation_id, ordered)
        else:
            quarantine = copy.deepcopy(dict(quarantine))
            validate_quarantine(quarantine, nodes)
        highest = max(
            [5] + [
                int(group["group_id"].split("-")[1])
                for generation in document["generations"].values()
                if isinstance(generation, dict)
                for group in generation.get("groups", [])
                if isinstance(group, dict) and _GROUP_ID.fullmatch(group.get("group_id", ""))
            ] + [
                int(group["group_id"].split("-")[1]) for group in layout
            ]
        )
        document["next_group_number"] = max(document["next_group_number"], highest + 1)
        document["generations"][generation_id] = {
            "default_five": False,
            "groups": copy.deepcopy(layout),
            "quarantine": copy.deepcopy(dict(quarantine)),
        }
        _atomic_write(self.path, _json_bytes(document))

    def delete(self, generation_id: str) -> None:
        document = self._document()
        if generation_id in document["generations"]:
            del document["generations"][generation_id]
            _atomic_write(self.path, _json_bytes(document))

    def copy_for_import(
        self,
        source_generation_id: str,
        source_snapshots: Iterable[Any],
        target_generation_id: str,
        target_snapshots: Iterable[Any],
    ) -> list[dict[str, Any]]:
        layout = self.get(source_generation_id, source_snapshots)
        quarantine = self.quarantine(source_generation_id, source_snapshots)
        nodes = self._nodes(tuple(target_snapshots))
        quarantine = {
            node_id: state for node_id, state in quarantine.items() if node_id in nodes
        }
        for group in layout:
            group["node_ids"] = [
                node_id for node_id in group["node_ids"] if node_id in nodes
            ]
            if group.get("selected_node_id") not in group["node_ids"]:
                group["selected_node_id"] = min(group["node_ids"]) if group["node_ids"] else None
                group["bad_streak"] = 0
        self.save(
            target_generation_id, target_snapshots, layout, quarantine=quarantine
        )
        return self.get(target_generation_id, target_snapshots)

    def allocate_group(
        self,
        display_name: str,
        *,
        reserved_public_ports: set[int],
        reserved_loopback_ports: set[int],
    ) -> dict[str, Any]:
        document = self._document()
        number = max(6, document["next_group_number"])
        group_id = f"group-{number}"
        port = 12106
        while port in reserved_loopback_ports:
            port += 1
        public_port = 18506
        while public_port in reserved_public_ports:
            public_port += 1
        if port > 65535 or public_port > 65535:
            raise HelperError("conflict")
        return {
            "group_id": group_id,
            "display_name": _validate_display_name(display_name),
            "listen": "127.0.0.1",
            "port": port,
            "public_port": public_port,
            "sni": "www.google.com",
            "node_ids": [],
            **_auto_state(None, auto_select=True),
            "reality": None,
        }


def group_dto(group: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "group_id": group["group_id"],
        "display_name": group["display_name"],
        "listen": group["listen"],
        "port": group["port"],
        "public_port": group["public_port"],
        "sni": group.get("sni", "www.google.com"),
        "node_ids": sorted(group["node_ids"]),
        "selected_node_id": group["selected_node_id"],
        "auto_select": group["auto_select"],
        "auto": {
            "bad_streak": group["bad_streak"],
            "previous_node_id": group["previous_node_id"],
            "last_switch_reason": group["last_switch_reason"],
            "last_switch_at": group["last_switch_at"],
            "manual_override": group["manual_override"],
        },
    }


def render_dynamic_gateway(
    snapshots: Iterable[Any],
    layout: list[dict[str, Any]],
    quarantine: Mapping[str, Any] | None = None,
    extra_nodes: Mapping[str, Any] | None = None,
    pool_nodes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ordered = tuple(snapshots)
    nodes = {**node_index(ordered), **copy.deepcopy(dict(extra_nodes or {})), **copy.deepcopy(dict(pool_nodes or {}))}
    validate_layout(layout, nodes)
    quarantine = quarantine or default_quarantine(ordered)
    validate_quarantine(quarantine, nodes)
    if any(snapshot.countries for snapshot in ordered):
        gateway, _ = build_gateway(ordered)
    else:
        gateway = {
            "log": {"level": "warn", "timestamp": True},
            "inbounds": [],
            "outbounds": [{"type": "direct", "tag": DIRECT_TAG}],
            "route": {"rules": [], "final": DIRECT_TAG},
        }
    existing_tags = {
        outbound.get("tag") for outbound in gateway["outbounds"] if isinstance(outbound, dict)
    }
    for node_id, node in (pool_nodes or {}).items():
        if node_id not in existing_tags:
            gateway["outbounds"].append(copy.deepcopy(node["outbound"]))
    static_selectors = {group.tag for group in GROUPS}
    static_selectors.update(
        country_selector_tag(group.group_id, country.country_id)
        for group in GROUPS for country in group.countries
    )
    static_inbounds = {f"{group.tag}-socks-in" for group in GROUPS}
    gateway["outbounds"] = [
        outbound for outbound in gateway["outbounds"]
        if outbound.get("tag") not in static_selectors
    ]
    gateway["inbounds"] = [
        inbound for inbound in gateway["inbounds"]
        if inbound.get("tag") not in static_inbounds
    ]
    gateway["route"]["rules"] = [
        rule for rule in gateway["route"]["rules"]
        if not set(rule.get("inbound", [])).intersection(static_inbounds)
    ]
    nonempty = [group for group in layout if group["node_ids"]]
    for group in sorted(nonempty, key=lambda item: item["port"]):
        tag = f"sota-{group['group_id']}"
        members = sorted(
            node_id for node_id in group["node_ids"]
            if quarantine.get(node_id, {}).get("enabled", True)
            and node_id not in (extra_nodes or {})
        )
        selected = group["selected_node_id"]
        if selected is None:
            selected = members[0] if members else min(group["node_ids"])
        if selected in (extra_nodes or {}):
            if DIRECT_TAG not in members:
                members.append(DIRECT_TAG)
            selected = DIRECT_TAG
        elif selected not in members:
            members = sorted([*members, selected])
        inbound_tag = f"{tag}-socks-in"
        gateway["outbounds"].insert(0, {
            "type": "selector",
            "tag": tag,
            "outbounds": members,
            "default": selected,
        })
        gateway["inbounds"].append({
            "type": "socks",
            "tag": inbound_tag,
            "listen": group["listen"],
            "listen_port": group["port"],
        })
        gateway["route"]["rules"].append({
            "inbound": [inbound_tag],
            "action": "route",
            "outbound": tag,
        })
    gateway["route"]["final"] = (
        f"sota-{min(nonempty, key=lambda item: item['port'])['group_id']}"
        if nonempty else DIRECT_TAG
    )
    return gateway


def remove_group_xray(config: Mapping[str, Any], group_id: str) -> dict[str, Any]:
    result = copy.deepcopy(dict(config))
    outbounds = result.get("outbounds")
    routing = result.get("routing")
    rules = routing.get("rules") if isinstance(routing, dict) else None
    if not isinstance(outbounds, list) or not isinstance(rules, list):
        raise HelperError("validation_failed")
    tag = f"sota-{group_id}-xray"
    result["outbounds"] = [
        item for item in outbounds
        if not (isinstance(item, dict) and item.get("tag") == tag)
    ]
    routing_result = copy.deepcopy(routing)
    routing_result["rules"] = [
        item for item in rules
        if not (isinstance(item, dict) and item.get("outboundTag") == tag)
    ]
    result["routing"] = routing_result
    return result


def merge_new_group_xray(
    config: Mapping[str, Any], group: Mapping[str, Any], inbound_tag: str
) -> dict[str, Any]:
    result = copy.deepcopy(dict(config))
    outbounds = result.get("outbounds")
    routing = result.get("routing")
    rules = routing.get("rules") if isinstance(routing, dict) else None
    if not isinstance(outbounds, list) or not isinstance(rules, list) or not inbound_tag:
        raise HelperError("validation_failed")
    tag = f"sota-{group['group_id']}-xray"
    if any(
        isinstance(item, dict) and item.get("tag") == tag for item in outbounds
    ) or any(
        isinstance(item, dict) and item.get("outboundTag") == tag for item in rules
    ):
        raise HelperError("conflict")
    result["outbounds"] = [*outbounds, {
        "tag": tag,
        "protocol": "socks",
        "settings": {
            "servers": [{
                "address": group["listen"],
                "port": group["port"],
                "users": [],
            }]
        },
    }]
    routing_result = copy.deepcopy(routing)
    routing_result["rules"] = [{
        "type": "field",
        "inboundTag": [inbound_tag],
        "outboundTag": tag,
    }, *rules]
    result["routing"] = routing_result
    return result


def evaluate_auto(
    layout: list[dict[str, Any]],
    cached_nodes: Mapping[str, Any],
    *,
    now: str,
    now_seconds: float,
    quarantine: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    updated = copy.deepcopy(layout)
    quarantine = quarantine or {}
    switches = []
    for group in updated:
        if not group["auto_select"] or group["manual_override"] or not group["node_ids"]:
            continue
        current = group["selected_node_id"] or min(group["node_ids"])
        cached = cached_nodes.get(current, {})
        current_ms = cached.get("last_success_ms")
        bad = (
            cached.get("last_attempt_status") != "success"
            or not isinstance(current_ms, int)
            or current_ms >= AUTO_BAD_MS
        )
        group["bad_streak"] = group["bad_streak"] + 1 if bad else 0
        if group["bad_streak"] < AUTO_BAD_STREAK:
            continue
        last_switch = group.get("last_switch_at")
        if last_switch:
            try:
                elapsed = now_seconds - datetime.fromisoformat(
                    last_switch.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                raise HelperError("internal_error") from None
            if elapsed < AUTO_COOLDOWN_SECONDS:
                continue
        candidates = []
        for node_id in group["node_ids"]:
            if node_id in {current, group.get("previous_node_id")}:
                continue
            if not quarantine.get(node_id, {}).get("enabled", True):
                continue
            entry = cached_nodes.get(node_id, {})
            value = entry.get("last_success_ms")
            if (
                entry.get("last_attempt_status") == "success"
                and isinstance(value, int)
                and value <= AUTO_CANDIDATE_MS
                and (not isinstance(current_ms, int) or value <= current_ms - AUTO_IMPROVEMENT_MS)
            ):
                candidates.append((value, node_id))
        if not candidates:
            continue
        value, selected = min(candidates)
        group["previous_node_id"] = current
        group["selected_node_id"] = selected
        group["last_switch_reason"] = "current_bad_2_passes_latency_candidate"
        group["last_switch_at"] = now
        group["bad_streak"] = 0
        switches.append({
            "group_id": group["group_id"],
            "from_node_id": current,
            "to_node_id": selected,
            "ms": value,
            "reason": group["last_switch_reason"],
            "time": now,
        })
    return updated, switches


def evaluate_quarantine(
    layout: list[dict[str, Any]],
    cached_nodes: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    now: str,
) -> dict[str, dict[str, Any]]:
    updated = copy.deepcopy(dict(current))
    for node_id in sorted(updated):
        state = updated[node_id]
        cached = cached_nodes.get(node_id, {})
        status = cached.get("last_attempt_status", "not_tested")
        value = cached.get("last_success_ms")
        bad = status == "error" or (status == "success" and isinstance(value, int) and value >= 400)
        good = status == "success" and isinstance(value, int) and value <= 250
        if bad:
            state["bad_streak"] += 1
            state["good_streak"] = 0
        elif good:
            state["good_streak"] += 1
            state["bad_streak"] = 0
        else:
            state["bad_streak"] = 0
            state["good_streak"] = 0
        if state["enabled"] and state["bad_streak"] >= 2:
            can_disable = True
            for group in layout:
                if node_id not in group["node_ids"]:
                    continue
                other_enabled = any(
                    other != node_id
                    and other in updated
                    and updated[other]["enabled"]
                    for other in group["node_ids"]
                )
                if not other_enabled:
                    can_disable = False
                    break
            if can_disable:
                state["enabled"] = False
                state["disabled_since"] = now
                state["last_change_reason"] = "bad_2_passes"
        elif not state["enabled"] and state["good_streak"] >= 2:
            state["enabled"] = True
            state["disabled_since"] = None
            state["last_change_reason"] = "recovered_2_good_passes"
    return updated


def sync_managed_xray_routes(
    config: Mapping[str, Any],
    layout: list[dict[str, Any]],
    inbounds: list[Mapping[str, Any]],
) -> dict[str, Any]:
    result = copy.deepcopy(dict(config))
    routing = result.get("routing")
    rules = routing.get("rules") if isinstance(routing, dict) else None
    if not isinstance(rules, list):
        raise HelperError("validation_failed")
    by_group: dict[str, list[Mapping[str, Any]]] = {}
    for inbound in inbounds:
        group_id = managed_group_for_remark(inbound.get("remark"))
        if group_id is not None:
            by_group.setdefault(group_id, []).append(inbound)
    for group in layout:
        group_id = group["group_id"]
        matches = by_group.get(group_id, [])
        if not matches:
            continue
        if len(matches) != 1:
            raise HelperError("validation_failed")
        inbound_tag = matches[0].get("tag")
        if not isinstance(inbound_tag, str) or not inbound_tag:
            raise HelperError("validation_failed")
        outbound_tag = f"sota-{group_id}-xray"
        canonical = {
            "type": "field",
            "inboundTag": [inbound_tag],
            "outboundTag": outbound_tag,
        }
        updated_rules = []
        inserted = False
        for rule in rules:
            if isinstance(rule, dict) and rule.get("outboundTag") == outbound_tag:
                if not inserted:
                    updated_rules.append(canonical)
                    inserted = True
                continue
            updated_rules.append(rule)
        if not inserted:
            updated_rules.insert(0, canonical)
        rules = updated_rules
    routing_result = copy.deepcopy(routing)
    routing_result["rules"] = rules
    result["routing"] = routing_result
    return result
