import re
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from .helper_client import HelperClient, HelperError

router = APIRouter(prefix="/api/admin")
GROUP_ID = re.compile(r"group-[1-9][0-9]*")


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationRequest(InputModel):
    operation_id: str = Field(
        max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
    )


class SecretRequest(OperationRequest):
    access_key: str | None = Field(default=None, min_length=8, max_length=2048)

    @field_validator("access_key")
    @classmethod
    def valid_secret(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"\S+", value):
            raise ValueError("Invalid access key")
        return value


class ProvisionRequest(SecretRequest):
    group_id: str = Field(pattern=r"^group-[1-9][0-9]*$")
    country_id: str = Field(min_length=1, max_length=64)
    create_device: StrictBool = True

    @field_validator("country_id")
    @classmethod
    def valid_country(cls, value: str) -> str:
        return _country(value)


class IdleRequest(OperationRequest):
    auto_stop: StrictBool = True
    idle_seconds: StrictInt = Field(default=900, ge=0, le=604800)

    @field_validator("idle_seconds")
    @classmethod
    def valid_idle_seconds(cls, value: int) -> int:
        if value != 0 and value < 60:
            raise ValueError("Idle seconds must be zero or at least 60")
        return value


class ConnectRequest(OperationRequest):
    server: str = Field(min_length=1, max_length=128)
    confirm: StrictBool

    @field_validator("server")
    @classmethod
    def valid_server(cls, value: str) -> str:
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("Invalid server")
        return value

    @field_validator("confirm")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Confirmation required")
        return value


def _country(value: str) -> str:
    value = value.strip()
    if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Invalid country")
    return value


def _fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    return {name: source[name] for name in names if name in source}


def _status(value: Any) -> dict[str, Any]:
    result = _fields(
        value,
        (
            "device_id",
            "running",
            "authenticated",
            "connected",
            "proxy",
            "server",
            "country_id",
            "auto_stop",
            "idle_seconds",
            "last_activity",
        ),
    )
    last_check = value.get("last_check") if isinstance(value, dict) else None
    result["last_check"] = (
        _fields(last_check, ("ok", "http_status", "latency_ms", "stage"))
        if isinstance(last_check, dict)
        else None
    )
    return result


def sanitize(method: str, value: dict[str, Any]) -> dict[str, Any]:
    if method == "device.list":
        return {"devices": [_status(item) for item in value.get("devices", [])]}
    if method == "device.provision":
        return _fields(
            value, ("started", "logged_in", "connected", "changed", "backup_id")
        ) | {"device": _status(value.get("device"))}
    if method in {"device.start", "device.stop", "device.login", "device.connect", "device.disconnect"}:
        return _fields(value, ("backup_id",)) | {"device": _status(value.get("device"))}
    if method == "device.check":
        return _fields(value, ("device_id", "ok", "http_status", "latency_ms", "stage"))
    if method == "device.set_idle":
        return _fields(value, ("backup_id",)) | {
            "device": _fields(
                value, ("device_id", "auto_stop", "idle_seconds", "last_activity")
            )
        }
    return {}


async def _call(request: Request, method: str, params: dict[str, Any]) -> dict[str, Any]:
    helper: HelperClient = request.app.state.helper
    return sanitize(method, await helper.call(method, params))


def _device_id(value: str) -> str:
    if len(value) > 32 or not GROUP_ID.fullmatch(value):
        raise HelperError("not_found")
    return value


async def provision_device(
    request: Request,
    *,
    group_id: str,
    country_id: str,
    operation_id: str,
    access_key: str | None = None,
) -> dict[str, Any]:
    params = {
        "group_id": group_id,
        "country_id": country_id,
        "operation_id": operation_id,
    }
    if access_key is not None:
        params["access_key"] = access_key
    return await _call(request, "device.provision", params)


@router.get("/devices")
async def devices(request: Request):
    return await _call(request, "device.list", {})


@router.post("/devices/provision")
async def provision(payload: ProvisionRequest, request: Request):
    if not payload.create_device:
        return {
            "device": {
                "device_id": payload.group_id,
                "running": False,
                "authenticated": False,
                "connected": False,
                "proxy": None,
                "server": None,
                "country_id": payload.country_id,
                "auto_stop": True,
                "idle_seconds": 900,
                "last_activity": None,
                "last_check": None,
            },
            "started": False,
            "logged_in": False,
            "connected": False,
            "changed": False,
            "backup_id": None,
        }
    return await provision_device(
        request,
        group_id=payload.group_id,
        country_id=payload.country_id,
        operation_id=payload.operation_id,
        access_key=payload.access_key,
    )


@router.post("/devices/{device_id}/start")
async def start(device_id: str, payload: OperationRequest, request: Request):
    return await _call(
        request,
        "device.start",
        {"group_id": _device_id(device_id), "operation_id": payload.operation_id},
    )


@router.post("/devices/{device_id}/stop")
async def stop(device_id: str, payload: OperationRequest, request: Request):
    return await _call(
        request,
        "device.stop",
        {"group_id": _device_id(device_id), "operation_id": payload.operation_id},
    )


@router.post("/devices/{device_id}/login")
async def login(device_id: str, payload: SecretRequest, request: Request):
    return await _call(
        request,
        "device.login",
        {
            "group_id": _device_id(device_id),
            **payload.model_dump(exclude_none=True),
        },
    )


@router.post("/devices/{device_id}/connect")
async def connect(device_id: str, payload: ConnectRequest, request: Request):
    return await _call(
        request,
        "device.connect",
        {
            "group_id": _device_id(device_id),
            **payload.model_dump(),
        },
    )


@router.post("/devices/{device_id}/disconnect")
async def disconnect(device_id: str, payload: OperationRequest, request: Request):
    return await _call(
        request,
        "device.disconnect",
        {"group_id": _device_id(device_id), "operation_id": payload.operation_id},
    )


@router.post("/devices/{device_id}/check")
async def check(device_id: str, payload: OperationRequest, request: Request):
    return await _call(
        request,
        "device.check",
        {"group_id": _device_id(device_id), "operation_id": payload.operation_id},
    )


@router.post("/devices/{device_id}/idle")
async def set_idle(device_id: str, payload: IdleRequest, request: Request):
    return await _call(
        request,
        "device.set_idle",
        {
            "device_id": _device_id(device_id),
            "auto_stop": payload.auto_stop,
            "idle_seconds": payload.idle_seconds,
            "operation_id": payload.operation_id,
        },
    )
