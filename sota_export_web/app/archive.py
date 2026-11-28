import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from typing import Any

from .exporter import ExportResult
from .gateway import build_gateway
from .xray import vless_to_xray


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _config_name(record: dict[str, Any]) -> str:
    country_id = record.get("country_id")
    gateway = re.sub(r"[^A-Za-z0-9._-]+", "-", str(record["gateway"])).strip("-.")
    digest = hashlib.sha256(
        f"{record['gateway']}|{record['listed_address']}".encode("utf-8")
    ).hexdigest()[:8]
    return f"configs/{country_id}-{gateway}-{digest}.json"


def _outbound_tag(record: dict[str, Any], outbound: dict[str, Any]) -> str:
    gateway = re.sub(r"[^A-Za-z0-9._-]+", "-", str(record["gateway"])).strip("-.")
    identity = json.dumps(outbound, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
    return f"{gateway}-{outbound['type']}-{digest}"


def build_archive(result: ExportResult) -> bytes:
    buffer = io.BytesIO()
    records = []
    links = []
    sing_box_outbounds = []
    xray_outbounds = []
    gateway_sources = []
    protocol_counts = Counter()
    for record in result.records:
        config_name = _config_name(record)
        protocols = []
        record_outbounds = []
        for outbound in record["configuration"]["outbounds"]:
            if outbound.get("type") not in {"vless", "hysteria2"}:
                continue
            protocol_counts[outbound["type"]] += 1
            tag = _outbound_tag(record, outbound)
            tagged_outbound = dict(outbound) | {"tag": tag}
            sing_box_outbounds.append(tagged_outbound)
            record_outbounds.append(tagged_outbound)
            if outbound["type"] == "vless":
                xray_outbounds.append(vless_to_xray(outbound, tag))
            protocols.append(
                {
                    "type": outbound["type"],
                    "server": outbound["server"],
                    "server_port": outbound["server_port"],
                    "sni": outbound.get("tls", {}).get("server_name"),
                }
            )
        records.append(
            {
                key: record[key]
                for key in ("country_id", "country", "shortname", "gateway", "listed_address")
            }
            | {"file": config_name, "protocols": protocols}
        )
        links.extend(record["share_links"])
        gateway_sources.append({"record": record, "outbounds": record_outbounds})

    gateway_config, gateway_integration = build_gateway(gateway_sources)

    summary = {
        "started_at": result.started_at,
        "finished_at": result.finished_at,
        "subscription": result.subscription,
        "locations": len(result.countries),
        "gateways_found": len(result.records) + len(result.errors),
        "gateways_exported": len(result.records),
        "errors": len(result.errors),
        "protocol_endpoints": dict(protocol_counts),
        "xray_outbounds": len(xray_outbounds),
        "xray_compatibility": {
            "tested_core": "1.8.1",
            "network": "tcp",
            "note": "Sota REALITY accepted Xray 1.8.1 and rejected 24.12.31/26.11.9 in live verification",
        },
    }
    link_lines = []
    for link in links:
        link_lines.extend((f"# {link['label']}", link["uri"], ""))

    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        entries: dict[str, bytes] = {
            "summary.json": _json_bytes(summary),
            "profile.json": _json_bytes(result.subscription),
            "connection-list.json": _json_bytes(result.countries),
            "servers-index.json": _json_bytes(records),
            "errors.json": _json_bytes(result.errors),
            "share-links.txt": "\n".join(link_lines).encode("utf-8"),
            "sing-box-outbounds.json": _json_bytes(sing_box_outbounds),
            "sing-box-gateway.json": _json_bytes(gateway_config),
            "3x-ui-gateway.json": _json_bytes(gateway_integration),
            "xray-outbounds.json": _json_bytes(xray_outbounds),
        }
        for record in result.records:
            private_record = {
                key: value for key, value in record.items() if key != "share_links"
            }
            entries[_config_name(record)] = _json_bytes(private_record)
        for name, content in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o600 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return buffer.getvalue()
