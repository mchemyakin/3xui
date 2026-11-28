from __future__ import annotations

import copy
import ipaddress
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol
from urllib.parse import parse_qs, urlsplit

from .groups import GROUP_BY_ID, GROUPS
from .xray import vless_to_xray
from .xui import PUBLIC_PORTS, Runner, XuiError, _test_xray_config

_MAX_LINK_BYTES = 64 * 1024


class XrayTemplateApi(Protocol):
    def get_xray_template(self) -> tuple[dict[str, Any], str]: ...

    def update_xray_template(
        self, template: Mapping[str, Any], outbound_test_url: str
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class LocalXrayOverride:
    group_id: str
    port: int
    vless_file: Path
    listen: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if self.group_id not in GROUP_BY_ID:
            raise XuiError("Local Xray override contains an unknown group")
        try:
            address = ipaddress.ip_address(self.listen)
        except ValueError:
            raise XuiError("Local Xray override listen address is invalid") from None
        if not address.is_loopback:
            raise XuiError("Local Xray override must listen on loopback")
        used_ports = {group.port for group in GROUPS} | set(PUBLIC_PORTS)
        if not 1024 <= self.port <= 65535 or self.port in used_ports:
            raise XuiError("Local Xray override port is invalid or already reserved")
        object.__setattr__(self, "vless_file", Path(self.vless_file))

    @classmethod
    def from_dict(cls, document: Mapping[str, Any]) -> LocalXrayOverride:
        if not isinstance(document, Mapping) or set(document) != {
            "schema_version", "group_id", "listen", "port", "vless_file"
        }:
            raise XuiError("Local Xray override manifest has an invalid schema")
        if document.get("schema_version") != 1:
            raise XuiError("Local Xray override manifest has an unsupported schema")
        try:
            return cls(
                group_id=document["group_id"],
                listen=document["listen"],
                port=document["port"],
                vless_file=Path(document["vless_file"]),
            )
        except (KeyError, TypeError, ValueError):
            raise XuiError("Local Xray override manifest contains invalid values") from None

    @classmethod
    def load(cls, path: Path) -> LocalXrayOverride:
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise XuiError("Local Xray override manifest cannot be read") from None
        return cls.from_dict(document)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "group_id": self.group_id,
            "listen": self.listen,
            "port": self.port,
            "vless_file": str(self.vless_file),
        }


def _single_query_value(query: Mapping[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    if values is None:
        return default
    if len(values) != 1:
        raise XuiError("Local VLESS link contains an ambiguous parameter")
    return values[0]


def _load_vless_outbound(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > _MAX_LINK_BYTES:
            raise XuiError("Local VLESS link is too large")
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        raise XuiError("Local VLESS link cannot be read") from None
    if len(lines) != 1:
        raise XuiError("Local VLESS source must contain exactly one link")
    parsed = urlsplit(lines[0])
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        server_port = parsed.port
        parsed_uuid = str(uuid.UUID(parsed.username or ""))
    except ValueError:
        raise XuiError("Local VLESS link has an invalid identity or port") from None
    required = {
        "type": "tcp",
        "security": "reality",
    }
    if parsed.scheme != "vless" or not parsed.hostname or server_port is None:
        raise XuiError("Local VLESS link has an unsupported shape")
    if any(_single_query_value(query, key) != value for key, value in required.items()):
        raise XuiError("Local VLESS link must use TCP REALITY")
    values = {
        key: _single_query_value(query, key)
        for key in ("sni", "pbk", "sid", "fp")
    }
    if not all(values.values()) or not 1 <= server_port <= 65535:
        raise XuiError("Local VLESS REALITY parameters are incomplete")
    return {
        "type": "vless",
        "server": parsed.hostname,
        "server_port": server_port,
        "uuid": parsed_uuid,
        "encryption": _single_query_value(query, "encryption", "none"),
        "flow": _single_query_value(query, "flow"),
        "transport": {"type": "tcp"},
        "tls": {
            "enabled": True,
            "server_name": values["sni"],
            "utls": {"enabled": True, "fingerprint": values["fp"]},
            "reality": {
                "enabled": True,
                "public_key": values["pbk"],
                "short_id": values["sid"],
                "spider_x": _single_query_value(query, "spx") or None,
            },
        },
    }


def render_local_xray_config(override: LocalXrayOverride) -> dict[str, Any]:
    outbound = vless_to_xray(_load_vless_outbound(override.vless_file), "local-vless")
    return {
        "log": {"access": "none", "error": "", "loglevel": "warning"},
        "inbounds": [{
            "tag": "local-socks",
            "listen": override.listen,
            "port": override.port,
            "protocol": "socks",
            "settings": {"auth": "noauth", "udp": False},
        }],
        "outbounds": [outbound],
    }


def override_xray_template(
    template: Mapping[str, Any], override: LocalXrayOverride
) -> dict[str, Any]:
    group = GROUP_BY_ID[override.group_id]
    tag = f"{group.tag}-xray"
    outbounds = template.get("outbounds")
    if not isinstance(outbounds, list):
        raise XuiError("Xray template requires an outbounds list")
    matches = [
        item for item in outbounds
        if isinstance(item, Mapping) and item.get("tag") == tag
    ]
    if len(matches) != 1:
        raise XuiError("Xray template must contain exactly one managed group outbound")
    outbound = matches[0]
    settings = outbound.get("settings")
    servers = settings.get("servers") if isinstance(settings, Mapping) else None
    if outbound.get("protocol") != "socks" or not isinstance(servers, list) or len(servers) != 1:
        raise XuiError("Managed group outbound must contain one SOCKS server")
    server = servers[0]
    if not isinstance(server, Mapping) or server.get("address") != group.listen or server.get("port") != group.port:
        raise XuiError("Managed group outbound does not match its expected loopback listener")
    if server.get("users") not in ([], None):
        raise XuiError("Managed group SOCKS outbound must not contain users")
    result = copy.deepcopy(dict(template))
    for candidate in result["outbounds"]:
        if isinstance(candidate, dict) and candidate.get("tag") == tag:
            candidate["settings"]["servers"][0]["address"] = override.listen
            candidate["settings"]["servers"][0]["port"] = override.port
            break
    return result


def apply_local_xray_override(
    api: XrayTemplateApi,
    override: LocalXrayOverride,
    xray_test_runner: Runner,
    *,
    current: tuple[Mapping[str, Any], str] | None = None,
) -> dict[str, Any]:
    original, test_url = api.get_xray_template() if current is None else current
    candidate = override_xray_template(original, override)
    if candidate == original:
        return {
            "group_id": override.group_id,
            "listen": override.listen,
            "port": override.port,
            "changed": False,
            "applied": True,
        }
    _test_xray_config(candidate, xray_test_runner)
    api.update_xray_template(candidate, test_url)
    return {
        "group_id": override.group_id,
        "listen": override.listen,
        "port": override.port,
        "changed": True,
        "applied": True,
    }
