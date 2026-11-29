import base64
import io
import ipaddress
import json
import re
import uuid
import zipfile
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from .devices import provision_device
from .helper_client import HelperClient, HelperError, HelperUnavailable, PROTOCOL_VERSION
from .security import SESSION_COOKIE

router = APIRouter(prefix="/api/admin")
GROUP_ID = re.compile(r"group-[1-9][0-9]*")
GROUP_PATTERN = r"^group-[1-9][0-9]*$"
LATENCY_REFRESH_TIMEOUT = 90.0
MAX_IMPORT_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_IMPORT_TOTAL_BYTES = 64 * 1024 * 1024


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationRequest(InputModel):
    operation_id: str | None = Field(
        default=None, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
    )


class RequiredOperationRequest(InputModel):
    operation_id: str = Field(
        max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
    )


class ActiveGenerationRequest(RequiredOperationRequest):
    expected_active_id: str = Field(min_length=1, max_length=128)


class ImportRequest(OperationRequest):
    job_id: str = Field(min_length=1, max_length=128)
    pool_id: str | None = Field(default=None, min_length=1, max_length=128)


class ApplyRequest(OperationRequest):
    generation_id: str = Field(min_length=1, max_length=128)
    expected_active_id: str | None = Field(default=None, min_length=1, max_length=128)


class RollbackRequest(OperationRequest):
    expected_active_id: str = Field(min_length=1, max_length=128)
    generation_id: str | None = Field(default=None, min_length=1, max_length=128)


class SelectionRequest(OperationRequest):
    group_id: str = Field(max_length=16, pattern=GROUP_PATTERN)
    country_id: str = Field(min_length=2, max_length=2)
    node_id: str = Field(min_length=1, max_length=1024)
    expected_active_id: str = Field(min_length=1, max_length=128)


class GroupCreateRequest(RequiredOperationRequest):
    display_name: str = Field(min_length=1, max_length=128)
    create_device: StrictBool = True
    country_id: str | None = Field(default=None, min_length=1, max_length=64)
    access_key: str | None = Field(default=None, min_length=8, max_length=2048)

    @field_validator("display_name")
    @classmethod
    def valid_display_name(cls, value: str) -> str:
        return _display_name(value)

    @field_validator("country_id")
    @classmethod
    def valid_country(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Invalid country")
        return value

    @field_validator("access_key")
    @classmethod
    def valid_secret(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"\S+", value):
            raise ValueError("Invalid access key")
        return value


class GroupUpdateRequest(RequiredOperationRequest):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    node_ids: list[str]
    auto_select: StrictBool | None = None
    expected_active_id: str = Field(min_length=1, max_length=128)

    @field_validator("display_name", "auto_select", mode="before")
    @classmethod
    def optional_fields_are_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Null is not allowed")
        return value

    @field_validator("display_name")
    @classmethod
    def valid_display_name(cls, value: str | None) -> str | None:
        return _display_name(value) if value is not None else None

    @field_validator("node_ids")
    @classmethod
    def valid_node_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)) or any(
            not node_id or len(node_id) > 1024 for node_id in value
        ):
            raise ValueError("Invalid node list")
        return value


class GroupSniRequest(ActiveGenerationRequest):
    sni: str = Field(min_length=3, max_length=253)

    @field_validator("sni")
    @classmethod
    def valid_sni(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value):
            raise ValueError("Invalid SNI")
        return value


class GroupDeleteRequest(RequiredOperationRequest):
    expected_active_id: str = Field(min_length=1, max_length=128)
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Confirmation required")
        return value


class CustomImportRequest(RequiredOperationRequest):
    vless: str = Field(min_length=1, max_length=8192)
    display_name: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("vless")
    @classmethod
    def valid_vless(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Invalid VLESS")
        return value

    @field_validator("display_name", mode="before")
    @classmethod
    def display_name_is_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Null is not allowed")
        return value

    @field_validator("display_name")
    @classmethod
    def valid_display_name(cls, value: str | None) -> str | None:
        return _display_name(value) if value is not None else None


class CustomUpdateRequest(RequiredOperationRequest):
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    country_id: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")

    @field_validator("display_name", "country_id", mode="before")
    @classmethod
    def optional_fields_are_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Null is not allowed")
        return value

    @field_validator("display_name")
    @classmethod
    def valid_display_name(cls, value: str | None) -> str | None:
        return _display_name(value) if value is not None else None


class CustomDeleteRequest(RequiredOperationRequest):
    pass


class LatencyRefreshRequest(RequiredOperationRequest):
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Confirmation required")
        return value


class GenerationDeleteRequest(LatencyRefreshRequest):
    expected_active_id: str | None = Field(default=None, max_length=128)


class BackupImportRequest(LatencyRefreshRequest):
    content_base64: str = Field(min_length=4, max_length=140000000)


class LatencySettingsRequest(RequiredOperationRequest):
    enabled: StrictBool | None = None
    interval_min_seconds: StrictInt | None = Field(default=None, ge=300, le=604800)
    interval_max_seconds: StrictInt | None = Field(default=None, ge=300, le=604800)
    direct_interval_min_seconds: StrictInt | None = Field(default=None, ge=300, le=604800)
    direct_interval_max_seconds: StrictInt | None = Field(default=None, ge=300, le=604800)
    proxy_interval_min_seconds: StrictInt | None = Field(default=None, ge=60, le=604800)
    proxy_interval_max_seconds: StrictInt | None = Field(default=None, ge=60, le=604800)
    proxy_url: str | None = Field(default=None, max_length=2048)
    clear_proxy: StrictBool = False
    route_mode: Literal["direct", "proxy"] | None = None

    @field_validator(
        "enabled",
        "interval_min_seconds",
        "interval_max_seconds",
        "direct_interval_min_seconds",
        "direct_interval_max_seconds",
        "proxy_interval_min_seconds",
        "proxy_interval_max_seconds",
        "proxy_url",
        "route_mode",
        mode="before",
    )
    @classmethod
    def optional_settings_are_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Null is not allowed")
        return value

    @field_validator("proxy_url")
    @classmethod
    def valid_proxy(cls, value: str | None) -> str | None:
        return _proxy_url(value) if value is not None else None

    @model_validator(mode="after")
    def proxy_actions_are_exclusive(self):
        if self.proxy_url is not None and self.clear_proxy:
            raise ValueError("Proxy actions are mutually exclusive")
        mutable_fields = {
            "enabled",
            "interval_min_seconds",
            "interval_max_seconds",
            "direct_interval_min_seconds",
            "direct_interval_max_seconds",
            "proxy_interval_min_seconds",
            "proxy_interval_max_seconds",
            "proxy_url",
            "clear_proxy",
            "route_mode",
        }
        if self.model_fields_set.isdisjoint(mutable_fields):
            raise ValueError("At least one setting is required")
        return self


class EmptyRequest(OperationRequest):
    pass


class RestartRequest(OperationRequest):
    service: Literal["sota-sing-box"]
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Confirmation required")
        return value


def _display_name(value: str) -> str:
    value = value.strip()
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Invalid display name")
    return value


def _proxy_url(value: str) -> str:
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Invalid proxy URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = parsed.hostname
        if (
            parsed.scheme != "vless"
            or not host
            or port is None
            or not 1 <= port <= 65535
            or len(host) > 253
            or any(character in host for character in "/?#@")
            or not parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("Invalid proxy URL")
        uuid.UUID(parsed.username)
    except (ValueError, UnicodeError):
        raise ValueError("Invalid proxy URL") from None
    return value


def _fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    return {name: source[name] for name in names if name in source}


def _counts(value: Any) -> dict[str, Any]:
    return _fields(value, ("groups", "countries", "vless", "providers"))


def _pool(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    return _fields(value, ("pool_id",)) | {
        "counts": _fields(
            value.get("counts") if isinstance(value, dict) else None,
            ("nodes", "countries", "providers"),
        )
    }


def _poland_override(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and value.get("enabled") is False:
        return {"enabled": False}
    return _fields(value, ("enabled", "group_id"))


def _backup(value: Any) -> dict[str, Any]:
    result = _fields(
        value,
        (
            "backup_id",
            "created_at",
            "has_database",
            "has_xray_config",
            "has_sing_box_config",
            "has_custom_xray_config",
            "size_bytes",
        ),
    )
    if "has_custom_xray_config" in result and type(result["has_custom_xray_config"]) is not bool:
        raise HelperError("protocol_error")
    return result


def _selections(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        group_id: _fields(selection, ("country_id", "node_id"))
        for group_id, selection in value.items()
        if isinstance(group_id, str) and GROUP_ID.fullmatch(group_id)
    }


def _server_address(value: Any) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 253
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        raise HelperError("protocol_error")
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    try:
        ascii_host = value.encode("idna").decode("ascii")
    except UnicodeError:
        raise HelperError("protocol_error") from None
    if len(ascii_host) > 253 or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", ascii_host
    ):
        raise HelperError("protocol_error")
    labels = ascii_host.split(".")
    if any(
        not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
        for label in labels
    ):
        raise HelperError("protocol_error")
    return value


def _server(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HelperError("protocol_error")
    enabled = value.get("enabled")
    disabled = value.get("disabled")
    bad_streak = value.get("bad_streak")
    good_streak = value.get("good_streak")
    disabled_since = value.get("disabled_since")
    last_change_reason = value.get("last_change_reason")
    if (
        type(enabled) is not bool
        or type(disabled) is not bool
        or disabled is enabled
        or type(bad_streak) is not int
        or bad_streak < 0
        or type(good_streak) is not int
        or good_streak < 0
        or (disabled_since is not None and not isinstance(disabled_since, str))
        or last_change_reason not in {None, "bad_2_passes", "recovered_2_good_passes"}
    ):
        raise HelperError("protocol_error")
    result = _fields(
        value,
        ("node_id", "tag", "default", "ms", "last_tested", "status", "test_status"),
    ) | {
        "enabled": enabled,
        "disabled": disabled,
        "bad_streak": bad_streak,
        "good_streak": good_streak,
        "disabled_since": disabled_since,
        "last_change_reason": last_change_reason,
    }
    if "address" in value:
        result["address"] = _server_address(value["address"])
    if "custom" in value:
        if value["custom"] is not True or value.get("transport") not in {"tcp", "xhttp", "grpc"}:
            raise HelperError("protocol_error")
        result["custom"] = True
        result["transport"] = value["transport"]
    return result


def _custom_node(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HelperError("protocol_error")
    return _fields(value, ("display_name", "country_id")) | _server(value)


def _custom_mutation_node(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or value.get("custom") is not True
        or value.get("transport") not in {"tcp", "xhttp", "grpc"}
    ):
        raise HelperError("protocol_error")
    return _fields(
        value, ("node_id", "custom", "display_name", "country_id", "transport", "tag")
    )


def _group(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    countries = []
    for country in source.get("countries", []):
        if not isinstance(country, dict):
            continue
        countries.append(
            _fields(country, ("country_id", "display_name", "default"))
            | {
                "servers": [
                    _server(server)
                    for server in country.get("servers", [])
                    if isinstance(server, dict)
                ]
            }
        )
    return _fields(
        source,
        (
            "group_id",
            "display_name",
            "port",
            "public_port",
            "sni",
            "node_ids",
            "selected_node_id",
            "auto_select",
        ),
    ) | {
        "auto": _fields(
            source.get("auto"),
            (
                "bad_streak",
                "previous_node_id",
                "last_switch_reason",
                "last_switch_at",
                "manual_override",
            ),
        ),
        "countries": countries,
    }


def _unassigned(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        _fields(item, ("country_id", "display_name", "country_display_name")) | _server(item)
        for item in value
        if isinstance(item, dict)
    ]


def _layout_catalog(value: dict[str, Any]) -> dict[str, Any]:
    groups = value.get("groups") if isinstance(value.get("groups"), list) else []
    return {
        "groups": [_group(group) for group in groups if isinstance(group, dict)],
        "unassigned": _unassigned(value.get("unassigned")),
        "selections": _selections(value.get("selections")),
    }


def _route_mode(value: Any) -> str:
    if value not in {"direct", "proxy"}:
        raise HelperError("protocol_error")
    return value


def _fallback(value: dict[str, Any]) -> dict[str, Any]:
    fallback_active = value.get("fallback_active")
    last_proxy_error = value.get("last_proxy_error")
    if type(fallback_active) is not bool or last_proxy_error not in {
        None,
        "proxy_preflight_failed",
        "proxy_circuit_failed",
    }:
        raise HelperError("protocol_error")
    return {"fallback_active": fallback_active, "last_proxy_error": last_proxy_error}


def _proxy_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or type(value.get("configured")) is not bool:
        raise HelperError("protocol_error")
    scheme = value.get("scheme")
    if scheme not in {None, "vless"}:
        raise HelperError("protocol_error")
    return {"configured": value["configured"], "scheme": scheme}


def _sidecar(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or type(value.get("configured")) is not bool
        or value.get("state") not in {"running", "stopped"}
    ):
        raise HelperError("protocol_error")
    return {"configured": value["configured"], "state": value["state"]}


def _latency_settings(value: dict[str, Any]) -> dict[str, Any]:
    return _fields(
        value,
        (
            "scheduler_enabled",
            "interval_min_seconds",
            "interval_max_seconds",
            "direct_interval_min_seconds",
            "direct_interval_max_seconds",
            "proxy_interval_min_seconds",
            "proxy_interval_max_seconds",
        ),
    ) | {
        "proxy": _proxy_metadata(value.get("proxy")),
        "route_mode": _route_mode(value.get("route_mode")),
        "sidecar": _sidecar(value.get("sidecar")),
    } | _fallback(value)


def _catalog(value: dict[str, Any]) -> dict[str, Any]:
    generations = []
    source_generations = value.get("generations")
    if isinstance(source_generations, list):
        for generation in source_generations:
            if not isinstance(generation, dict):
                continue
            generations.append(
                _fields(generation, ("generation_id", "active"))
                | {"counts": _counts(generation.get("counts"))}
                | _layout_catalog(generation)
            )
    return _fields(value, ("active_generation_id",)) | {
        "route_mode": _route_mode(value.get("route_mode")),
        "pool": _pool(value.get("pool")),
        "selections": _selections(value.get("selections")),
        "generations": generations,
    }


def sanitize_helper_result(method: str, value: dict[str, Any]) -> dict[str, Any]:
    if method == "system.status":
        services = value.get("services") if isinstance(value.get("services"), dict) else {}
        return _fields(value, ("active_generation_id", "previous_generation_id", "blocked_providers")) | {
            "counts": _counts(value.get("counts")),
            "services": {
                service: _fields(services.get(service), ("service", "active", "state"))
                for service in ("x-ui", "sota-sing-box", "sota-xray-poland", "sota-xray-custom")
            },
            "poland_override": _poland_override(value.get("poland_override")),
            "backups": _fields(
                value.get("backups"), ("count", "size_bytes", "latest_backup_id")
            ),
        }
    if method == "latency.status":
        result = _fields(
            value, ("enabled", "last_run_at", "last_run_status", "next_run_at", "in_progress")
        ) | _fallback(value) | {
            "cache": _fields(
                value.get("cache"),
                ("generation_count", "node_count", "last_success_count", "active_target_count"),
            )
        }
        if "route_mode" in value:
            result["route_mode"] = _route_mode(value["route_mode"])
        if "proxy" in value:
            result["proxy"] = _proxy_metadata(value["proxy"])
        result["sidecar"] = _sidecar(value.get("sidecar"))
        return result
    if method == "latency.refresh":
        fallback_from_proxy = value.get("fallback_from_proxy", False)
        if type(fallback_from_proxy) is not bool:
            raise HelperError("protocol_error")
        return _fields(value, ("status", "tested", "succeeded", "failed", "next_run_at")) | {
            "fallback_from_proxy": fallback_from_proxy
        }
    if method in {"latency.settings_get", "latency.settings_set"}:
        return _latency_settings(value)
    if method == "custom.list":
        return {
            "upstreams": [
                _custom_node(node)
                for node in value.get("upstreams", [])
                if isinstance(node, dict)
            ]
        }
    if method == "custom.import":
        return _fields(value, ("created", "changed")) | {
            "node": _custom_mutation_node(value.get("node"))
        }
    if method == "custom.update":
        return _fields(value, ("changed",)) | {
            "node": _custom_mutation_node(value.get("node"))
        }
    if method == "custom.delete":
        return _fields(value, ("node_id", "deleted"))
    if method == "upstream.catalog":
        return _catalog(value)
    if method == "group.list":
        return _fields(value, ("active_generation_id",)) | {
            "route_mode": _route_mode(value.get("route_mode")),
            "pool": _pool(value.get("pool")),
        } | _layout_catalog(value)
    if method == "group.create":
        return _fields(value, ("changed", "backup_id")) | {"group": _group(value.get("group"))}
    if method == "inbound.set_sni":
        return _fields(value, ("changed", "backup_id")) | {"group": _group(value.get("group"))}
    if method == "group.update":
        return _fields(value, ("unassigned_node_ids", "changed", "backup_id")) | {
            "group": _group(value.get("group"))
        }
    if method == "group.delete":
        result = _fields(value, ("group_id", "unassigned_node_ids", "changed", "backup_id"))
        device = value.get("device")
        if device is not None:
            result["device"] = _fields(device, ("device_id", "deleted"))
        return result
    if method == "group.auto_enable_all":
        return _fields(value, ("active_generation_id", "group_ids", "changed", "backup_id"))
    if method == "inbound.sync_dynamic_routes":
        return _fields(value, ("synced", "changed", "backup_id"))
    if method == "generation.delete":
        return _fields(value, ("generation_id", "active_generation_id", "deleted", "changed", "backup_id"))
    if method == "pool.clear":
        return _fields(value, ("deleted", "changed", "cleared_nodes", "backup_id"))
    if method == "generation.import_pool":
        counts = _fields(value.get("counts"), ("nodes", "countries", "providers"))
        return _fields(value, ("pool_id", "active_pool_id", "active_generation_id", "generation_id", "staged")) | {
            "counts": counts,
            "countries": counts.get("countries", 0),
            "groups_created": 0,
            "inbounds_created": 0,
        }
    if method == "generation.import":
        return _fields(value, ("generation_id", "staged", "active_generation_id")) | {
            "counts": _counts(value.get("counts"))
        }
    if method in {"generation.apply", "generation.rollback"}:
        return _fields(
            value, ("active_generation_id", "previous_generation_id", "backup_id", "changed")
        )
    if method == "selection.set":
        return _fields(
            value,
            ("generation_id", "group_id", "country_id", "node_id", "changed", "backup_id"),
        )
    if method == "backup.list":
        return {"backups": [_backup(item) for item in value.get("backups", [])]}
    if method == "backup.create":
        return {"backup": _backup(value.get("backup"))}
    if method == "backup.export":
        return _fields(value, ("filename", "content_base64"))
    if method == "backup.import":
        return {"backup": _backup(value.get("backup"))}
    if method == "backup.delete":
        return _fields(value, ("backup_id", "deleted"))
    if method == "service.restart":
        return _fields(value, ("service",)) | {
            "status": _fields(value.get("status"), ("service", "active", "state"))
        }
    return {}


async def _call(
    request: Request,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    helper: HelperClient = request.app.state.helper
    if timeout is None:
        result = await helper.call(method, params)
    else:
        result = await helper.call(method, params, timeout=timeout)
    return sanitize_helper_result(method, result)


def _valid_group_id(group_id: str) -> str:
    if len(group_id) > 32 or not GROUP_ID.fullmatch(group_id):
        raise HTTPException(status_code=422, detail="Invalid request.")
    return group_id


def _valid_custom_node_id(node_id: str) -> str:
    if len(node_id) > 32 or not re.fullmatch(r"custom-[1-9][0-9]*", node_id):
        raise HTTPException(status_code=422, detail="Invalid request.")
    return node_id


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def _import_documents(archive_bytes: bytes) -> tuple[Any, Any]:
    documents = []
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError("Duplicate archive member")
            total = 0
            for name in ("connection-list.json", "sing-box-outbounds.json"):
                info = archive.getinfo(name)
                if info.is_dir() or info.file_size > MAX_IMPORT_DOCUMENT_BYTES:
                    raise ValueError("Invalid document")
                total += info.file_size
                if total > MAX_IMPORT_TOTAL_BYTES:
                    raise ValueError("Import too large")
                content = archive.read(info)
                if len(content) != info.file_size or len(content) > MAX_IMPORT_DOCUMENT_BYTES:
                    raise ValueError("Invalid document")
                documents.append(json.loads(content, object_pairs_hook=_reject_duplicates))
    except (KeyError, OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile):
        raise HTTPException(status_code=422, detail="Invalid export archive.") from None
    return documents[0], documents[1]


@router.get("/dashboard")
async def dashboard(request: Request):
    try:
        return {"available": True, "status": await _call(request, "system.status")}
    except HelperUnavailable:
        return {
            "available": False,
            "status": None,
            "error": {"code": "helper_unavailable", "message": "The administration helper is unavailable."},
        }


@router.get("/latency")
async def latency(request: Request):
    return await _call(request, "latency.status")


@router.get("/latency/settings")
async def latency_settings(request: Request):
    return await _call(request, "latency.settings_get")


@router.patch("/latency/settings")
async def update_latency_settings(payload: LatencySettingsRequest, request: Request):
    return await _call(request, "latency.settings_set", payload.model_dump(exclude_none=True))


@router.post("/latency/refresh")
async def refresh_latency(payload: LatencyRefreshRequest, request: Request):
    return await _call(
        request, "latency.refresh", payload.model_dump(), timeout=LATENCY_REFRESH_TIMEOUT
    )


@router.get("/custom")
async def custom_upstreams(request: Request):
    return await _call(request, "custom.list")


@router.post("/custom")
async def import_custom_upstream(payload: CustomImportRequest, request: Request):
    return await _call(request, "custom.import", payload.model_dump(exclude_none=True))


@router.patch("/custom/{node_id}")
async def update_custom_upstream(node_id: str, payload: CustomUpdateRequest, request: Request):
    return await _call(
        request,
        "custom.update",
        {"node_id": _valid_custom_node_id(node_id), **payload.model_dump(exclude_none=True)},
    )


@router.delete("/custom/{node_id}")
async def delete_custom_upstream(node_id: str, payload: CustomDeleteRequest, request: Request):
    return await _call(
        request,
        "custom.delete",
        {"node_id": _valid_custom_node_id(node_id), **payload.model_dump()},
    )


@router.get("/groups")
async def groups(request: Request):
    return await _call(request, "group.list")


@router.post("/groups")
async def create_group(payload: GroupCreateRequest, request: Request):
    result = await _call(
        request,
        "group.create",
        {
            "display_name": payload.display_name,
            "operation_id": payload.operation_id,
        },
    )
    if payload.create_device:
        provision = await provision_device(
            request,
            group_id=result["group"]["group_id"],
            country_id=payload.country_id or payload.display_name,
            operation_id=f"{payload.operation_id}:provision"[:128],
            access_key=payload.access_key,
        )
        result["device"] = provision["device"]
    return result


@router.patch("/groups/{group_id}")
async def update_group(group_id: str, payload: GroupUpdateRequest, request: Request):
    return await _call(
        request,
        "group.update",
        {"group_id": _valid_group_id(group_id), **payload.model_dump(exclude_none=True)},
    )


@router.patch("/groups/{group_id}/sni")
async def set_group_sni(group_id: str, payload: GroupSniRequest, request: Request):
    return await _call(
        request,
        "inbound.set_sni",
        {"group_id": _valid_group_id(group_id), **payload.model_dump()},
    )


@router.delete("/groups/{group_id}")
async def delete_group(group_id: str, payload: GroupDeleteRequest, request: Request):
    return await _call(
        request,
        "group.delete",
        {"group_id": _valid_group_id(group_id), **payload.model_dump()},
    )


@router.post("/groups/auto-enable-all")
async def auto_enable_all(payload: ActiveGenerationRequest, request: Request):
    return await _call(request, "group.auto_enable_all", payload.model_dump())


@router.get("/upstream")
async def upstream(request: Request):
    return await _call(request, "upstream.catalog")


@router.post("/upstream/import")
async def import_upstream(payload: ImportRequest, request: Request):
    job = request.app.state.jobs.get(payload.job_id, request.cookies.get(SESSION_COOKIE))
    if job is None:
        raise HTTPException(status_code=404, detail="Export archive not found.")
    if job.status != "completed" or job.archive is None:
        raise HTTPException(status_code=409, detail="Export archive is not ready.")
    connection_list, sing_box_outbounds = _import_documents(job.archive)
    return await _call(
        request,
        "generation.import_pool",
        {
            "connection_list": connection_list,
            "sing_box_outbounds": sing_box_outbounds,
            **payload.model_dump(include={"pool_id", "operation_id"}, exclude_none=True),
        },
    )


@router.delete("/upstream/generations/{generation_id}")
async def delete_generation(generation_id: str, payload: GenerationDeleteRequest, request: Request):
    return await _call(
        request,
        "generation.delete",
        {
            "generation_id": generation_id,
            **payload.model_dump(),
        },
    )


@router.delete("/upstream/pool")
async def clear_pool(payload: GenerationDeleteRequest, request: Request):
    return await _call(request, "pool.clear", payload.model_dump())


@router.post("/upstream/apply")
async def apply_upstream(payload: ApplyRequest, request: Request):
    return await _call(
        request,
        "generation.apply",
        {
            **payload.model_dump(exclude_none=True),
            "expected_active_id": payload.expected_active_id,
        },
    )


@router.post("/upstream/rollback")
async def rollback_upstream(payload: RollbackRequest, request: Request):
    return await _call(request, "generation.rollback", payload.model_dump(exclude_none=True))


@router.post("/upstream/selection")
async def set_selection(payload: SelectionRequest, request: Request):
    return await _call(request, "selection.set", payload.model_dump(exclude_none=True))


@router.post("/upstream/sync-dynamic-routes")
async def sync_dynamic_routes(payload: ActiveGenerationRequest, request: Request):
    return await _call(request, "inbound.sync_dynamic_routes", payload.model_dump())


@router.get("/backups")
async def backups(request: Request):
    return await _call(request, "backup.list")


@router.post("/backups")
async def create_backup(payload: EmptyRequest, request: Request):
    return await _call(request, "backup.create", payload.model_dump(exclude_none=True))


@router.get("/backups/{backup_id}/download")
async def download_backup(backup_id: str, request: Request):
    result = await _call(request, "backup.export", {"backup_id": backup_id})
    try:
        content = base64.b64decode(result["content_base64"], validate=True)
    except (KeyError, ValueError):
        raise HelperError("protocol_error") from None
    filename = result.get("filename") or f"{backup_id}.zip"
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/backups/import")
async def import_backup(payload: BackupImportRequest, request: Request):
    return await _call(
        request,
        "backup.import",
        payload.model_dump(),
        timeout=120.0,
    )


@router.delete("/backups/{backup_id}")
async def delete_backup(backup_id: str, payload: LatencyRefreshRequest, request: Request):
    return await _call(
        request,
        "backup.delete",
        {"backup_id": backup_id, **payload.model_dump()},
    )


@router.post("/services/restart")
async def restart_service(payload: RestartRequest, request: Request):
    return await _call(request, "service.restart", payload.model_dump(exclude_none=True))


@router.get("/settings")
async def settings(request: Request):
    try:
        await _call(request, "system.status")
        available = True
    except HelperUnavailable:
        available = False
    try:
        web_version = version("sota-export-web")
    except PackageNotFoundError:
        web_version = "1.0.0"
    return {
        "versions": {"web": web_version, "helper": "unknown", "helper_protocol": PROTOCOL_VERSION},
        "helper_available": available,
        "socket_available": available,
        "health_checks": False,
    }
