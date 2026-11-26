from typing import Any


def vless_to_xray(outbound: dict[str, Any], tag: str) -> dict[str, Any]:
    if outbound.get("type") != "vless":
        raise ValueError("Only VLESS outbounds can be converted with this converter")
    transport = outbound.get("transport") or {}
    if transport.get("type", "tcp") not in {"tcp", "raw"}:
        raise ValueError("Only VLESS TCP/RAW outbounds are supported")
    tls = outbound.get("tls") or {}
    reality = tls.get("reality") or {}
    if not tls.get("enabled") or not reality.get("enabled"):
        raise ValueError("VLESS outbound must use REALITY")

    user = {
        "id": outbound["uuid"],
        "encryption": outbound.get("encryption", "none"),
    }
    if outbound.get("flow"):
        user["flow"] = outbound["flow"]

    reality_settings = {
        "serverName": tls["server_name"],
        "publicKey": reality["public_key"],
        "shortId": reality["short_id"],
        "fingerprint": tls.get("utls", {}).get("fingerprint", "chrome"),
    }
    if reality.get("spider_x") is not None:
        reality_settings["spiderX"] = reality["spider_x"]

    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": outbound["server"],
                    "port": outbound["server_port"],
                    "users": [user],
                }
            ]
        },
        "streamSettings": {
            "network": "tcp",
            "security": "reality",
            "realitySettings": reality_settings,
        },
    }
