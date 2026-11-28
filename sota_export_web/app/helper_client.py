import asyncio
import json
import os
import struct
from itertools import count
from pathlib import Path
from typing import Any

DEFAULT_HELPER_SOCKET = "/run/sota-3xui-helper/control.sock"
PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 72 * 1024 * 1024
MAX_RESPONSE_BYTES = 72 * 1024 * 1024

ERROR_MESSAGES = {
    "invalid_request": "The request parameters are invalid.",
    "unauthorized": "The helper request was not authorized.",
    "request_too_large": "The request exceeds the size limit.",
    "protocol_error": "The helper returned an invalid response.",
    "unknown_method": "The helper operation is not supported.",
    "unsupported": "The helper operation is not supported.",
    "stale_conflict": "The active generation changed; reload and retry.",
    "not_found": "The requested object was not found.",
    "conflict": "The operation conflicts with the current state.",
    "validation_failed": "The candidate configuration failed validation.",
    "deployment_failed": "The operation failed; recovery was attempted.",
    "backup_failed": "The backup could not be created.",
    "xui_error": "The local panel operation failed.",
    "core_protected": "Core clients cannot be disabled or deleted.",
    "internal_error": "The helper operation failed.",
    "helper_unavailable": "The administration helper is unavailable.",
}

ERROR_STATUSES = {
    "invalid_request": 422,
    "request_too_large": 413,
    "stale_conflict": 409,
    "not_found": 404,
    "conflict": 409,
    "validation_failed": 422,
    "core_protected": 409,
    "helper_unavailable": 503,
}


class HelperError(RuntimeError):
    def __init__(self, code: str) -> None:
        if code not in ERROR_MESSAGES:
            code = "internal_error"
        self.code = code
        self.status_code = ERROR_STATUSES.get(code, 502)
        super().__init__(ERROR_MESSAGES[code])

    @property
    def message(self) -> str:
        return ERROR_MESSAGES[self.code]


class HelperUnavailable(HelperError):
    def __init__(self) -> None:
        super().__init__("helper_unavailable")


class HelperClient:
    def __init__(
        self,
        socket_path: str | os.PathLike[str] | None = None,
        *,
        timeout: float = 30.0,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.socket_path = Path(
            socket_path or os.environ.get("SOTA_HELPER_SOCKET", DEFAULT_HELPER_SOCKET)
        )
        self.timeout = timeout
        self.max_request_bytes = max_request_bytes
        self.max_response_bytes = max_response_bytes
        self._ids = count(1)

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        request_id = next(self._ids)
        payload = {
            "version": PROTOCOL_VERSION,
            "id": request_id,
            "method": method,
            "params": params or {},
        }
        try:
            encoded = json.dumps(
                payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise HelperError("invalid_request") from None
        if not encoded or len(encoded) > self.max_request_bytes:
            raise HelperError("request_too_large")

        writer = None
        try:
            async with asyncio.timeout(self.timeout if timeout is None else timeout):
                reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
                writer.write(struct.pack(">I", len(encoded)) + encoded)
                await writer.drain()
                header = await reader.readexactly(4)
                response_size = struct.unpack(">I", header)[0]
                if not response_size or response_size > self.max_response_bytes:
                    raise HelperError("protocol_error")
                response_bytes = await reader.readexactly(response_size)
        except HelperError:
            raise
        except (TimeoutError, OSError, asyncio.IncompleteReadError, ConnectionError):
            raise HelperUnavailable() from None
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except (OSError, ConnectionError):
                    pass

        try:
            response = json.loads(response_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("protocol_error") from None
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise HelperError("protocol_error")
        if response.get("ok") is True and set(response) == {"id", "ok", "result"}:
            result = response["result"]
            if not isinstance(result, dict):
                raise HelperError("protocol_error")
            return result
        if response.get("ok") is False and set(response) == {"id", "ok", "error"}:
            error = response["error"]
            code = error.get("code") if isinstance(error, dict) else None
            if not isinstance(code, str):
                raise HelperError("protocol_error")
            raise HelperError(code)
        raise HelperError("protocol_error")
