from __future__ import annotations

import json
import urllib.parse
from typing import Any, Mapping

from .xui import AdditionalClientState

FLOW = "xtls-rprx-vision"
FINGERPRINT = "chrome"


def _raw_url(state: AdditionalClientState, public: Mapping[str, Any], group_id: str) -> str:
    query = urllib.parse.urlencode({
        "security": "reality",
        "type": "tcp",
        "sni": public["sni"],
        "pbk": public["public_key"],
        "sid": public["short_id"],
        "fp": FINGERPRINT,
        "flow": FLOW,
    })
    fragment = urllib.parse.quote(group_id, safe="")
    return (
        f"vless://{state.client_uuid}@{public['domain']}:{public['vless_port']}"
        f"?{query}#{fragment}"
    )


def render_client_configs(
    state: AdditionalClientState,
    public_parameters: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    result = []
    for group_id in state.group_ids:
        public = public_parameters[group_id]
        outbound = {
            "tag": f"broker-{group_id}",
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": public["domain"],
                    "port": public["vless_port"],
                    "users": [{
                        "id": state.client_uuid,
                        "encryption": "none",
                        "flow": FLOW,
                    }],
                }]
            },
            "streamSettings": {
                "network": "tcp",
                "security": "reality",
                "realitySettings": {
                    "serverName": public["sni"],
                    "publicKey": public["public_key"],
                    "shortId": public["short_id"],
                    "fingerprint": FINGERPRINT,
                },
            },
        }
        sing_outbound = {
            "type": "vless",
            "tag": f"broker-{group_id}",
            "server": public["domain"],
            "server_port": public["vless_port"],
            "uuid": state.client_uuid,
            "flow": FLOW,
            "tls": {
                "enabled": True,
                "server_name": public["sni"],
                "utls": {"enabled": True, "fingerprint": FINGERPRINT},
                "reality": {
                    "enabled": True,
                    "public_key": public["public_key"],
                    "short_id": public["short_id"],
                },
            },
        }
        result.append({
            "group_id": group_id,
            "raw": _raw_url(state, public, group_id) + "\n",
            "xray": {
                "outbounds": [outbound],
                "routing": {"rules": []},
            },
            "sing_box": {"outbounds": [sing_outbound]},
        })
    return result


def render_document(state: AdditionalClientState, public_parameters: Mapping[str, Mapping[str, Any]], format_name: str) -> dict[str, Any]:
    groups = render_client_configs(state, public_parameters)
    if format_name == "raw":
        content = "".join(group["raw"] for group in groups)
    elif format_name == "xray.json":
        content = json.dumps({
            "groups": [
                {
                    "group_id": group["group_id"],
                    "config": group["xray"],
                }
                for group in groups
            ]
        }, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    elif format_name == "sing-box.json":
        content = json.dumps({
            "groups": [
                {
                    "group_id": group["group_id"],
                    "config": group["sing_box"],
                }
                for group in groups
            ]
        }, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    else:
        raise ValueError("Unsupported broker render format")
    return {
        "client_id": state.email,
        "group_id": state.group_id,
        "group_ids": list(state.group_ids),
        "format": format_name,
        "content": content,
    }
