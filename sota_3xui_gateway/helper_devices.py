from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

from .helper_sanitize import HelperError
from .state import _atomic_write, _json_bytes, _private_dir

FLEET_PROXY_PORTS = {
    "group-1": 2081,
    "group-2": 2082,
    "group-3": 2083,
    "group-4": 2080,
    "group-5": 2084,
}


class DeviceProxyStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "device-proxies.json"
        _private_dir(self.root)

    def provisioned(self, device_id: str) -> bool:
        path = self.root / "devices" / device_id / "metadata.json"
        try:
            if not path.is_file() or path.stat().st_size > 64 * 1024:
                return False
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        return (
            isinstance(document, dict)
            and set(document) == {"device_id", "provisioned"}
            and document.get("device_id") == device_id
            and document.get("provisioned") is True
        )

    def all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            if self.path.stat().st_size > 128 * 1024:
                raise ValueError
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        if not isinstance(document, dict):
            raise HelperError("internal_error")
        if document.get("schema_version") == 1 and isinstance(document.get("binding"), dict):
            bindings = [document["binding"]]
        elif document.get("schema_version") == 2 and isinstance(document.get("bindings"), list):
            bindings = document["bindings"]
        else:
            raise HelperError("internal_error")
        result = [copy_safe_binding(binding) for binding in bindings]
        groups = [binding["group_id"] for binding in result]
        ports = [binding["proxy_port"] for binding in result]
        if len(groups) != len(set(groups)) or len(ports) != len(set(ports)):
            raise HelperError("internal_error")
        for binding in result:
            if FLEET_PROXY_PORTS.get(binding["group_id"]) != binding["proxy_port"]:
                raise HelperError("internal_error")
        return result

    def current(self) -> dict[str, Any] | None:
        bindings = self.all()
        return next(
            (binding for binding in bindings if binding["group_id"] == "group-4"),
            bindings[0] if bindings else None,
        )

    def binding_for(self, group_id: str) -> dict[str, Any] | None:
        return next(
            (binding for binding in self.all() if binding["group_id"] == group_id),
            None,
        )

    def save(self, binding: Mapping[str, Any]) -> None:
        bindings = self.all()
        existing = next(
            (item for item in bindings if item["group_id"] == binding["group_id"]),
            None,
        )
        if existing is not None:
            if existing != binding:
                raise HelperError("conflict")
            return
        bindings.append(copy_safe_binding(binding))
        _atomic_write(self.path, _json_bytes({
            "schema_version": 2,
            "bindings": bindings,
        }))


def copy_safe_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    required = {"device_id", "group_id", "country_id", "listen", "proxy_port"}
    if not isinstance(binding, dict) or set(binding) != required:
        raise HelperError("internal_error")
    return {
        "device_id": binding["device_id"],
        "group_id": binding["group_id"],
        "country_id": binding["country_id"],
        "listen": binding["listen"],
        "proxy_port": binding["proxy_port"],
    }


def binding_dto(binding: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if binding is None:
        return None
    return {
        "device_id": binding["device_id"],
        "group_id": binding["group_id"],
        "country_id": binding["country_id"],
        "proxy": {
            "listen": binding["listen"],
            "port": binding["proxy_port"],
        },
    }


def bindings_dto(bindings: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [binding_dto(binding) for binding in bindings]
