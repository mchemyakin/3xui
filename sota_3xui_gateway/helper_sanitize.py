from __future__ import annotations

import ipaddress
import re
from typing import Any


_ERROR_MESSAGES = {
    "invalid_request": "The request parameters are invalid",
    "unauthorized": "The peer is not authorized to use this helper",
    "request_too_large": "The request exceeds the helper size limit",
    "protocol_error": "The helper framing protocol is invalid",
    "unknown_method": "The helper method is unknown",
    "unsupported": "The requested operation is not supported",
    "stale_conflict": "The active generation changed; reload and retry",
    "not_found": "The requested object was not found",
    "conflict": "The requested operation conflicts with current state",
    "validation_failed": "The candidate configuration failed validation",
    "deployment_failed": "The deployment failed and recovery was attempted",
    "backup_failed": "The backup could not be created",
    "xui_error": "The local 3x-ui operation failed",
    "core_protected": "Core clients cannot be disabled or deleted",
    "internal_error": "The helper operation failed",
}


class HelperError(RuntimeError):
    def __init__(self, code: str) -> None:
        if code not in _ERROR_MESSAGES:
            code = "internal_error"
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": _ERROR_MESSAGES[self.code]}


def sanitized_error(error: BaseException) -> dict[str, Any]:
    if isinstance(error, HelperError):
        return error.to_dict()
    return HelperError("internal_error").to_dict()


def json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object key")
        result[key] = value
    return result


def sanitized_endpoint_host(value: Any) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 253
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        return None
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    try:
        ascii_host = value.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    if len(ascii_host) > 253 or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", ascii_host
    ):
        return None
    labels = ascii_host.split(".")
    if any(
        not label
        or len(label) > 63
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    ):
        return None
    return value
