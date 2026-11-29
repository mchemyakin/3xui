from __future__ import annotations

import copy
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Iterable, Mapping

from .helper_sanitize import HelperError, sanitized_endpoint_host
from .sources import SotaExportProvider, _supported_export_vless, _validated_vless
from .state import _atomic_write, _json_bytes, _private_dir


class PoolStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        _private_dir(self.root)
        self.pointer_path = self.root / "active-pool.json"

    def _path(self, pool_id: str) -> Path:
        if not isinstance(pool_id, str) or not pool_id.replace("-", "").replace("_", "").replace(".", "").isalnum():
            raise HelperError("invalid_request")
        return self.root / f"{pool_id}.json"

    def import_provider(self, pool_id: str | None, provider: SotaExportProvider) -> dict[str, Any]:
        nodes = {}
        countries = set()
        for source in provider._sources:
            record = source.get("record")
            if not isinstance(record, Mapping):
                raise HelperError("validation_failed")
            country_id = record.get("shortname") or record.get("country_id")
            if not isinstance(country_id, str):
                raise HelperError("validation_failed")
            country_id = country_id.upper()
            display_name = record.get("country") or country_id
            for outbound in source.get("outbounds", []):
                if not _supported_export_vless(outbound):
                    continue
                outbound = _validated_vless(outbound)
                tag = outbound.get("tag")
                if not isinstance(tag, str) or not tag or tag in nodes:
                    raise HelperError("validation_failed")
                address = sanitized_endpoint_host(outbound.get("server"))
                if address is None:
                    raise HelperError("validation_failed")
                nodes[tag] = {
                    "node_id": tag,
                    "tag": tag,
                    "country_id": country_id,
                    "display_name": tag,
                    "country_display_name": display_name,
                    "address": address,
                    "outbound": copy.deepcopy(outbound),
                }
                countries.add(country_id)
        if not nodes:
            raise HelperError("validation_failed")
        if pool_id is None:
            canonical = json.dumps(nodes, ensure_ascii=False, sort_keys=True).encode("utf-8")
            pool_id = f"pool-{hashlib.sha256(canonical).hexdigest()[:16]}"
        document = {
            "schema_version": 1,
            "pool_id": pool_id,
            "counts": {
                "nodes": len(nodes),
                "countries": len(countries),
                "providers": sorted({SotaExportProvider.provider}),
            },
            "nodes": [nodes[node_id] for node_id in sorted(nodes)],
        }
        _atomic_write(self._path(pool_id), _json_bytes(document))
        _atomic_write(self.pointer_path, _json_bytes({"schema_version": 1, "active_pool_id": pool_id}))
        return self.load(pool_id)

    def clear(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)
        _private_dir(self.root)

    def active_id(self) -> str | None:
        if not self.pointer_path.exists():
            return None
        try:
            document = json.loads(self.pointer_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("internal_error") from None
        if not isinstance(document, dict) or not isinstance(document.get("active_pool_id"), str):
            raise HelperError("internal_error")
        return document["active_pool_id"]

    def load(self, pool_id: str) -> dict[str, Any]:
        try:
            document = json.loads(self._path(pool_id).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("not_found") from None
        if not isinstance(document, dict) or document.get("schema_version") != 1 or document.get("pool_id") != pool_id:
            raise HelperError("internal_error")
        if not isinstance(document.get("nodes"), list):
            raise HelperError("internal_error")
        return document

    def node_index(self) -> dict[str, dict[str, Any]]:
        active = self.active_id()
        if active is None:
            return {}
        return {
            node["node_id"]: {
                "node_id": node["node_id"],
                "country_id": node["country_id"],
                "display_name": node["display_name"] if node.get("country_display_name") else node["tag"],
                "country_display_name": node.get("country_display_name") or node["display_name"],
                "address": node["address"],
                "outbound": node["outbound"],
            }
            for node in self.load(active)["nodes"]
        }

    def latency_targets(self) -> dict[str, dict[str, str]]:
        active = self.active_id()
        if active is None:
            return {}
        targets = {}
        for node in self.load(active)["nodes"]:
            outbound = node["outbound"]
            targets[node["node_id"]] = {
                "address": node["address"],
                "group_id": "pool",
                "country_id": node["country_id"],
            }
        return targets
