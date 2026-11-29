import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from .helper_client import HelperClient, HelperError

router = APIRouter()
ADMIN_PREFIX = "/api/admin/broker"
PUBLIC_PREFIX = "/api/broker/exports/"
FORMATS = {
    "raw": "raw",
    "vless.txt": "raw",
    "xray.json": "xray.json",
    "sing-box.json": "sing-box.json",
}
CONTENT_TYPES = {
    "raw": "text/plain; charset=utf-8",
    "xray.json": "application/json",
    "sing-box.json": "application/json",
}
GROUP_ID = re.compile(r"group-[1-9][0-9]*")
CLIENT_ID = re.compile(r"client-[1-9][0-9]*")
TOKEN_ID = re.compile(r"token-[1-9][0-9]*")
EXPORT_ID = re.compile(r"export-[1-9][0-9]*")


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationRequest(InputModel):
    operation_id: str = Field(
        max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
    )


class ServerCreate(OperationRequest):
    display_name: str = Field(min_length=1, max_length=128)


class ClientCreate(OperationRequest):
    server_id: str | None = Field(default=None, pattern=r"^server-[1-9][0-9]*$")
    group_id: str = Field(pattern=r"^group-[1-9][0-9]*$")
    group_ids: list[str] | None = None
    display_name: str | None = Field(default=None, max_length=128)
    traffic_limit_bytes: StrictInt = Field(default=0, ge=0, le=9007199254740991)
    expiry_at: str = "1970-01-01T00:00:00Z"
    limit_ip: StrictInt = Field(default=0, ge=0, le=1000000)


class ClientUpdate(OperationRequest):
    display_name: str | None = Field(default=None, max_length=128)
    enabled: StrictBool | None = None
    traffic_limit_bytes: StrictInt | None = Field(default=None, ge=0, le=9007199254740991)
    expiry_at: str | None = None
    limit_ip: StrictInt | None = Field(default=None, ge=0, le=1000000)


class ClientRevoke(OperationRequest):
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def confirmed(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("Confirmation required")
        return value


class Attachment(OperationRequest):
    group_ids: list[str]

    @field_validator("group_ids")
    @classmethod
    def valid_groups(cls, value: list[str]) -> list[str]:
        return _group_ids(value)


class TokenCreate(OperationRequest):
    client_id: str = Field(pattern=r"^client-[1-9][0-9]*$")
    group_ids: list[str]
    formats: list[Literal["raw", "xray.json", "sing-box.json"]]
    expires_at: str

    @field_validator("group_ids")
    @classmethod
    def valid_groups(cls, value: list[str]) -> list[str]:
        return _group_ids(value)

    @field_validator("formats")
    @classmethod
    def valid_formats(cls, value: list[str]) -> list[str]:
        if not value or len(value) != len(set(value)):
            raise ValueError("Invalid formats")
        return value


class TokenRotate(OperationRequest):
    expires_at: str


def _group_ids(value: list[str]) -> list[str]:
    if not value or len(value) != len(set(value)) or any(
        not isinstance(group_id, str) or not GROUP_ID.fullmatch(group_id) for group_id in value
    ):
        raise ValueError("Invalid groups")
    return value


def _fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    return {name: source[name] for name in names if name in source}


def _server(value: Any) -> dict[str, Any]:
    return _fields(value, ("server_id", "display_name"))


def _client(value: Any) -> dict[str, Any]:
    return _fields(
        value,
        (
            "client_id",
            "server_id",
            "display_name",
            "group_id",
            "group_ids",
            "enabled",
            "traffic_limit_bytes",
            "expiry_at",
            "limit_ip",
        ),
    ) | {"traffic": _fields(value.get("traffic") if isinstance(value, dict) else None, ("up", "down", "total"))}


def _token(value: Any) -> dict[str, Any]:
    result = _fields(
        value,
        ("token_id", "export_id", "client_id", "created_at", "expires_at", "revoked_at"),
    )
    scope = value.get("scope") if isinstance(value, dict) else None
    result["scope"] = _fields(scope, ("group_ids", "formats"))
    return result


def sanitize(method: str, value: dict[str, Any]) -> dict[str, Any]:
    if method == "broker.server.list":
        return {"servers": [_server(item) for item in value.get("servers", [])]}
    if method == "broker.server.create":
        return _fields(value, ("changed", "backup_id")) | {"server": _server(value.get("server"))}
    if method == "broker.client.list":
        return {"clients": [_client(item) for item in value.get("clients", [])]}
    if method == "broker.client.create":
        return _fields(value, ("created", "backup_id")) | {"client": _client(value.get("client"))}
    if method in {"broker.client.attach", "broker.client.detach"}:
        return _fields(value, ("client_id", "group_ids", "changed", "backup_id"))
    if method == "broker.client.update":
        return _fields(value, ("client_id", "changed", "backup_id"))
    if method == "broker.client.revoke":
        return _fields(value, ("client_id", "revoked_tokens", "changed", "backup_id"))
    if method == "broker.client.delete":
        return _fields(value, ("client_id", "deleted", "revoked_tokens", "backup_id"))
    if method == "broker.token.list":
        return {"tokens": [_token(item) for item in value.get("tokens", [])]}
    if method in {"broker.token.create", "broker.token.rotate"}:
        return _fields(value, ("changed", "backup_id")) | {"token": _token(value.get("token"))}
    if method == "broker.token.revoke":
        return _fields(value, ("token_id", "revoked", "backup_id"))
    if method == "broker.render":
        content = value.get("content")
        if not isinstance(content, str) or len(content) > 256 * 1024:
            raise HelperError("protocol_error")
        return {"content": content}
    return {}


async def _call(request: Request, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    helper: HelperClient = request.app.state.helper
    return sanitize(method, await helper.call(method, params))


def _valid_path(value: str, pattern: re.Pattern[str]) -> str:
    if len(value) > 64 or not pattern.fullmatch(value):
        raise HelperError("not_found")
    return value


@router.get(f"{ADMIN_PREFIX}/servers")
async def servers(request: Request):
    return await _call(request, "broker.server.list")


@router.post(f"{ADMIN_PREFIX}/servers")
async def create_server(payload: ServerCreate, request: Request):
    return await _call(request, "broker.server.create", payload.model_dump())


@router.get(f"{ADMIN_PREFIX}/clients")
async def clients(request: Request):
    return await _call(request, "broker.client.list")


@router.get(f"{ADMIN_PREFIX}/clients/{{client_id}}/render")
async def render_client_keys(client_id: str, request: Request):
    rendered = await _call(
        request,
        "broker.render",
        {"client_id": _valid_path(client_id, CLIENT_ID), "format": "raw"},
    )
    return {"client_id": client_id, "format": "raw", "content": rendered["content"]}


@router.post(f"{ADMIN_PREFIX}/clients")
async def create_client(payload: ClientCreate, request: Request):
    return await _call(request, "broker.client.create", payload.model_dump(exclude_none=True))


@router.patch(f"{ADMIN_PREFIX}/clients/{{client_id}}")
async def update_client(client_id: str, payload: ClientUpdate, request: Request):
    return await _call(
        request,
        "broker.client.update",
        {
            "client_id": _valid_path(client_id, CLIENT_ID),
            **payload.model_dump(exclude_none=True),
        },
    )


@router.post(f"{ADMIN_PREFIX}/clients/{{client_id}}/attachments")
async def attach_client(client_id: str, payload: Attachment, request: Request):
    return await _call(
        request,
        "broker.client.attach",
        {"client_id": _valid_path(client_id, CLIENT_ID), **payload.model_dump()},
    )


@router.delete(f"{ADMIN_PREFIX}/clients/{{client_id}}/attachments")
async def detach_client(client_id: str, payload: Attachment, request: Request):
    return await _call(
        request,
        "broker.client.detach",
        {"client_id": _valid_path(client_id, CLIENT_ID), **payload.model_dump()},
    )


@router.post(f"{ADMIN_PREFIX}/clients/{{client_id}}/revoke")
async def revoke_client(client_id: str, payload: ClientRevoke, request: Request):
    return await _call(
        request,
        "broker.client.revoke",
        {"client_id": _valid_path(client_id, CLIENT_ID), **payload.model_dump()},
    )


@router.delete(f"{ADMIN_PREFIX}/clients/{{client_id}}")
async def delete_client(client_id: str, payload: ClientRevoke, request: Request):
    return await _call(
        request,
        "broker.client.delete",
        {"client_id": _valid_path(client_id, CLIENT_ID), **payload.model_dump()},
    )


@router.get(f"{ADMIN_PREFIX}/tokens")
async def tokens(request: Request):
    return await _call(request, "broker.token.list")


def _raw_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode("ascii")).hexdigest()


def _issued_token(raw: str, result: dict[str, Any]) -> dict[str, Any]:
    token = result["token"]
    return {
        "token": raw,
        "token_id": token["token_id"],
        "export_id": token["export_id"],
        "expires_at": token["expires_at"],
    }


@router.post(f"{ADMIN_PREFIX}/tokens")
async def create_token(payload: TokenCreate, request: Request):
    raw, digest = _raw_token()
    params = payload.model_dump()
    params["digest"] = digest
    result = await _call(request, "broker.token.create", params)
    return _issued_token(raw, result)


@router.post(f"{ADMIN_PREFIX}/tokens/{{token_id}}/rotate")
async def rotate_token(token_id: str, payload: TokenRotate, request: Request):
    raw, digest = _raw_token()
    result = await _call(
        request,
        "broker.token.rotate",
        {
            "token_id": _valid_path(token_id, TOKEN_ID),
            "digest": digest,
            "expires_at": payload.expires_at,
            "operation_id": payload.operation_id,
        },
    )
    return _issued_token(raw, result)


@router.post(f"{ADMIN_PREFIX}/tokens/{{token_id}}/revoke")
async def revoke_token(token_id: str, payload: OperationRequest, request: Request):
    return await _call(
        request,
        "broker.token.revoke",
        {
            "token_id": _valid_path(token_id, TOKEN_ID),
            "operation_id": payload.operation_id,
        },
    )


def _public_error(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


def _bearer(request: Request) -> str | None:
    value = request.headers.get("Authorization")
    if not value:
        return None
    parts = value.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    if not token or len(token) > 512 or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        return None
    return token


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _expired(value: Any, now: datetime) -> bool:
    timestamp = _timestamp(value)
    if timestamp is None:
        return True
    if timestamp.year <= 1970:
        return False
    return timestamp <= now


def _group_content(content: str, format_name: str, group_id: str) -> str | None:
    if format_name == "raw":
        selected = []
        for line in content.splitlines():
            try:
                if unquote(urlsplit(line).fragment) == group_id:
                    selected.append(line)
            except ValueError:
                return None
        return "\n".join(selected) + "\n" if selected else None
    try:
        document = json.loads(content)
        groups = document.get("groups") if isinstance(document, dict) else None
        if not isinstance(groups, list):
            return None
        selected = [item for item in groups if isinstance(item, dict) and item.get("group_id") == group_id]
        if len(selected) != 1:
            return None
        return json.dumps(
            {"groups": selected}, ensure_ascii=False, indent=2, sort_keys=True
        ) + "\n"
    except (ValueError, TypeError):
        return None


async def _export(
    export_id: str,
    format_name: str,
    request: Request,
    group_id: str | None = None,
) -> Response:
    if not EXPORT_ID.fullmatch(export_id) or format_name not in FORMATS:
        return _public_error(404, "Not found")
    raw = _bearer(request)
    if raw is None:
        return _public_error(401, "Unauthorized")
    helper: HelperClient = request.app.state.helper
    try:
        tokens = (await helper.call("broker.token.list", {})).get("tokens", [])
        matching = [item for item in tokens if isinstance(item, dict) and item.get("export_id") == export_id]
        if len(matching) != 1:
            return _public_error(404, "Not found")
        token = matching[0]
        expected_digest = token.get("digest_sha256")
        if not isinstance(expected_digest, str) or not secrets.compare_digest(
            hashlib.sha256(raw.encode("ascii")).hexdigest().encode("ascii"),
            expected_digest.encode("ascii"),
        ):
            return _public_error(403, "Forbidden")
        now = datetime.now(timezone.utc)
        if token.get("revoked_at") is not None or _expired(token.get("expires_at"), now):
            return _public_error(403, "Forbidden")
        clients = (await helper.call("broker.client.list", {})).get("clients", [])
        client = next(
            (item for item in clients if isinstance(item, dict) and item.get("client_id") == token.get("client_id")),
            None,
        )
        if (
            client is None
            or client.get("enabled") is not True
            or _expired(client.get("expiry_at"), now)
        ):
            return _public_error(403, "Forbidden")
        scope = token.get("scope") if isinstance(token.get("scope"), dict) else {}
        group_ids = scope.get("group_ids")
        formats = scope.get("formats")
        helper_format = FORMATS[format_name]
        if (
            not isinstance(group_ids, list)
            or not isinstance(formats, list)
            or helper_format not in formats
            or not isinstance(client.get("group_ids"), list)
            or any(group not in client["group_ids"] for group in group_ids)
        ):
            return _public_error(403, "Forbidden")
        if group_id is not None and (
            not GROUP_ID.fullmatch(group_id)
            or group_id not in group_ids
            or group_id not in client["group_ids"]
        ):
            return _public_error(403, "Forbidden")
        rendered = await helper.call(
            "broker.render", {"client_id": client["client_id"], "format": helper_format}
        )
    except HelperError as error:
        if error.code == "not_found":
            return _public_error(404, "Not found")
        return _public_error(403, "Forbidden")
    content = rendered.get("content")
    if not isinstance(content, str):
        return _public_error(404, "Not found")
    if group_id is not None:
        content = _group_content(content, helper_format, group_id)
        if content is None:
            return _public_error(404, "Not found")
    return Response(
        content=content,
        media_type=CONTENT_TYPES[helper_format],
        headers={"Cache-Control": "private, no-store"},
    )


@router.get(f"{PUBLIC_PREFIX}{{export_id}}/groups/{{group_id}}/{{format_name}}")
async def export_group(export_id: str, group_id: str, format_name: str, request: Request):
    return await _export(export_id, format_name, request, group_id)


@router.get(f"{PUBLIC_PREFIX}{{export_id}}/{{format_name}}")
async def export_document(export_id: str, format_name: str, request: Request):
    return await _export(export_id, format_name, request)
