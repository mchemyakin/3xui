from __future__ import annotations

import copy
import json
import re
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Mapping

from .helper_sanitize import HelperError, sanitized_endpoint_host
from .state import _atomic_write, _json_bytes, _private_dir
from .xray import vless_to_xray

SUPPORTED_TRANSPORTS = {"tcp", "xhttp", "grpc"}


def _query_value(query: Mapping[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    if values is None:
        return default
    if len(values) != 1:
        raise HelperError("invalid_request")
    return values[0]


def parse_custom_vless(value: Any) -> dict[str, Any]:
    if not isinstance(value, str) or not value or len(value) > 64 * 1024:
        raise HelperError("invalid_request")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise HelperError("invalid_request")
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme != "vless" or not parsed.hostname or parsed.port is None:
            raise ValueError
        user_id = str(uuid.UUID(parsed.username or ""))
        if not 1 <= parsed.port <= 65535:
            raise ValueError
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        transport = _query_value(query, "type", "tcp")
        security = _query_value(query, "security")
        sni = _query_value(query, "sni")
        public_key = _query_value(query, "pbk")
        short_id = _query_value(query, "sid")
        fingerprint = _query_value(query, "fp")
        flow = _query_value(query, "flow")
        if (
            transport not in SUPPORTED_TRANSPORTS
            or security != "reality"
            or not sni
            or not public_key
            or not short_id
            or not fingerprint
            or flow not in {"", "xtls-rprx-vision"}
            or _query_value(query, "encryption", "none") != "none"
        ):
            raise ValueError
        document = {
            "address": parsed.hostname,
            "port": parsed.port,
            "uuid": user_id,
            "transport": transport,
            "sni": sni,
            "public_key": public_key,
            "short_id": short_id,
            "fingerprint": fingerprint,
            "flow": flow,
            "spider_x": _query_value(query, "spx"),
            "path": "",
            "host": "",
            "service_name": "",
            "mode": _query_value(query, "mode", "auto"),
        }
        if transport == "xhttp":
            document["path"] = _query_value(query, "path")
            document["host"] = _query_value(query, "host")
            if not document["path"] or not document["host"]:
                raise ValueError
        elif transport == "grpc":
            document["service_name"] = _query_value(query, "serviceName")
            if not document["service_name"]:
                raise ValueError
        fragment = urllib.parse.unquote(parsed.fragment).strip()
        country_id = _query_value(query, "country_id", "").upper()
        if not re.fullmatch(r"[A-Z]{2}", country_id):
            match = re.search(r"(?:\s+|\|)([A-Za-z]{2})$", fragment)
            country_id = match.group(1).upper() if match else "ZZ"
            if match:
                fragment = fragment[:match.start()].strip(" |")
        if not re.fullmatch(r"[A-Z]{2}", country_id):
            raise ValueError
        document["display_name"] = fragment or "Custom upstream"
        document["country_id"] = country_id
        return document
    except (ValueError, UnicodeError):
        raise HelperError("invalid_request") from None


def _reality_settings(document: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        "serverName": document["sni"],
        "publicKey": document["public_key"],
        "shortId": document["short_id"],
        "fingerprint": document["fingerprint"],
    }
    if document["spider_x"]:
        result["spiderX"] = document["spider_x"]
    return result


def custom_vless_to_xray(document: Mapping[str, Any], tag: str) -> dict[str, Any]:
    user = {"id": document["uuid"], "encryption": "none"}
    if document["flow"]:
        user["flow"] = document["flow"]
    outbound = {
        "tag": tag,
        "protocol": "vless",
        "settings": {
            "vnext": [{
                "address": document["address"],
                "port": document["port"],
                "users": [user],
            }]
        },
        "streamSettings": {
            "security": "reality",
            "realitySettings": _reality_settings(document),
        },
    }
    transport = document["transport"]
    stream = outbound["streamSettings"]
    if transport == "tcp":
        return vless_to_xray({
            "type": "vless",
            "server": document["address"],
            "server_port": document["port"],
            "uuid": document["uuid"],
            "flow": document["flow"],
            "transport": {"type": "tcp"},
            "tls": {
                "enabled": True,
                "server_name": document["sni"],
                "utls": {"fingerprint": document["fingerprint"]},
                "reality": {
                    "enabled": True,
                    "public_key": document["public_key"],
                    "short_id": document["short_id"],
                    "spider_x": document["spider_x"] or None,
                },
            },
        }, tag)
    stream["network"] = transport
    if transport == "xhttp":
        stream["xhttpSettings"] = {
            "path": document["path"],
            "host": document["host"],
            "mode": document["mode"],
        }
    else:
        stream["grpcSettings"] = {"serviceName": document["service_name"]}
    return outbound


class CustomUpstreamStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "custom-upstreams.json"
        _private_dir(self.root)

    def _default(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "next_node_number": 1,
            "upstreams": [],
            "listeners": {},
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._default()
        try:
            if self.path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(document.get("next_node_number"), int)
            or not isinstance(document.get("upstreams"), list)
            or not isinstance(document.get("listeners"), dict)
        ):
            raise HelperError("internal_error")
        seen = set()
        for entry in document["upstreams"]:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("node_id"), str)
                or entry["node_id"] in seen
                or not isinstance(entry.get("vless"), str)
            ):
                raise HelperError("internal_error")
            seen.add(entry["node_id"])
            parse_custom_vless(entry["vless"])
        return document

    def _save(self, document: Mapping[str, Any]) -> None:
        _atomic_write(self.path, _json_bytes(document))

    def all(self) -> list[dict[str, Any]]:
        result = []
        for entry in self._load()["upstreams"]:
            parsed = parse_custom_vless(entry["vless"])
            result.append({
                "node_id": entry["node_id"],
                "custom": True,
                "display_name": entry["display_name"],
                "country_id": entry["country_id"],
                "transport": parsed["transport"],
                "tag": entry["tag"],
                "vless": entry["vless"],
                "parsed": parsed,
            })
        return result

    @staticmethod
    def dto(entry: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "node_id": entry["node_id"],
            "custom": True,
            "display_name": entry["display_name"],
            "country_id": entry["country_id"],
            "transport": entry["transport"],
            "tag": entry["tag"],
            "address": sanitized_endpoint_host(entry["parsed"]["address"]),
        }

    def node_index(self) -> dict[str, dict[str, Any]]:
        return {
            entry["node_id"]: self.dto(entry) for entry in self.all()
        }

    def get(self, node_id: str) -> dict[str, Any] | None:
        return next((entry for entry in self.all() if entry["node_id"] == node_id), None)

    def import_link(self, value: Any, display_name: Any = None) -> tuple[dict[str, Any], bool]:
        parsed = parse_custom_vless(value)
        if display_name is not None:
            if (
                not isinstance(display_name, str)
                or not display_name.strip()
                or len(display_name) > 128
                or any(ord(character) < 32 or ord(character) == 127 for character in display_name)
            ):
                raise HelperError("invalid_request")
            parsed["display_name"] = display_name.strip()
        document = self._load()
        for entry in document["upstreams"]:
            if entry["vless"] == value:
                existing = self.get(entry["node_id"])
                if display_name is not None and existing["display_name"] != parsed["display_name"]:
                    raise HelperError("conflict")
                return self.dto(existing), False
        number = document["next_node_number"]
        node_id = f"custom-{number}"
        entry = {
            "node_id": node_id,
            "vless": value,
            "display_name": parsed["display_name"],
            "country_id": parsed["country_id"],
            "tag": f"custom-node-{number}",
        }
        document["next_node_number"] = number + 1
        document["upstreams"].append(entry)
        self._save(document)
        return self.dto(self.get(node_id)), True

    def update(self, node_id: str, display_name: Any, country_id: Any) -> tuple[dict[str, Any], bool]:
        document = self._load()
        entry = next((item for item in document["upstreams"] if item["node_id"] == node_id), None)
        if entry is None:
            raise HelperError("not_found")
        changed = False
        if display_name is not None:
            if not isinstance(display_name, str) or not display_name.strip() or len(display_name) > 128:
                raise HelperError("invalid_request")
            entry["display_name"] = display_name.strip()
            changed = True
        if country_id is not None:
            if not isinstance(country_id, str) or not re.fullmatch(r"[A-Za-z]{2}", country_id):
                raise HelperError("invalid_request")
            entry["country_id"] = country_id.upper()
            changed = True
        if changed:
            self._save(document)
        return self.dto(self.get(node_id)), changed

    def delete(self, node_id: str) -> None:
        document = self._load()
        remaining = [entry for entry in document["upstreams"] if entry["node_id"] != node_id]
        if len(remaining) == len(document["upstreams"]):
            raise HelperError("not_found")
        document["upstreams"] = remaining
        self._save(document)

    def listeners(self) -> dict[str, int]:
        return copy.deepcopy(self._load()["listeners"])

    def allocate_listeners(self, group_ids: list[str], reserved: set[int]) -> dict[str, int]:
        listeners = self.listeners()
        next_port = 12201
        for group_id in group_ids:
            if group_id in listeners:
                continue
            while next_port in reserved or next_port in listeners.values():
                next_port += 1
            listeners[group_id] = next_port
            reserved.add(next_port)
        return listeners

    def save_listeners(self, listeners: Mapping[str, int]) -> None:
        document = self._load()
        document["listeners"] = copy.deepcopy(dict(listeners))
        self._save(document)

    def latency_targets(self) -> dict[str, dict[str, str]]:
        return {
            entry["node_id"]: {
                "address": entry["parsed"]["address"],
                "group_id": "custom",
                "country_id": entry["country_id"],
            }
            for entry in self.all()
        }
