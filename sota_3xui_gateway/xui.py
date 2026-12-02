from __future__ import annotations

import copy
import http.cookiejar
import ipaddress
import json
import os
import re
import secrets
import shlex
import sqlite3
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .groups import GROUPS, GROUP_BY_ID
from .state import _atomic_write, _json_bytes, _private_dir

MANAGED_REMARK_PREFIX = "sota-3xui-"
PUBLIC_PORTS = (18501, 18502, 18503, 18504, 18505)
REALITY_TARGET = "www.google.com:443"
REALITY_SERVER_NAMES = ("www.google.com",)
VLESS_FLOW = "xtls-rprx-vision"
DEFAULT_XUI_ENV = Path("/etc/x-ui/install-result.env")
DEFAULT_XRAY_CONFIG = Path("/usr/local/x-ui/bin/config.json")
DEFAULT_XRAY_BINARY = Path("/usr/local/x-ui/bin/xray")
DEFAULT_XUI_DATABASE = Path("/etc/x-ui/x-ui.db")
DEFAULT_BACKUP_ROOT = Path("/var/lib/sota-3xui-gateway/backups")
_MAX_API_RESPONSE = 16 * 1024 * 1024
_MAX_ENV_BYTES = 64 * 1024
# 3x-ui answers a request that carries an expired or otherwise unusable session
# with an empty HTTP 404, not with 401/403 and not with a JSON envelope. A real
# missing object is reported as success:false with HTTP 200, so 404 here only
# ever means the session itself is gone.
_DEAD_SESSION_STATUSES = frozenset({401, 403, 404})
_READ_ONLY_PREFLIGHT_PATHS = frozenset({
    "panel/api/inbounds/list", "panel/api/clients/list", "panel/api/xray/"
})
# The panel session cookie lives for six hours. A helper process lives for days,
# so it must rotate the session before it lapses rather than discover the dead
# session through a user request.
_SESSION_LIFETIME_SECONDS = 4 * 60 * 60


def legacy_managed_remark(group_id: str) -> str:
    return f"{MANAGED_REMARK_PREFIX}{group_id}"


def managed_group_for_remark(remark: Any) -> str | None:
    if isinstance(remark, str) and re.fullmatch(r"group-[1-9][0-9]*", remark):
        return remark
    if isinstance(remark, str) and remark.startswith(MANAGED_REMARK_PREFIX):
        group_id = remark[len(MANAGED_REMARK_PREFIX):]
        if re.fullmatch(r"group-[1-9][0-9]*", group_id):
            return group_id
    return None


class XuiError(RuntimeError):
    pass


class XuiDriftError(XuiError):
    pass


class XuiConflictError(XuiError):
    pass


class XuiApiError(XuiError):
    pass


class Runner(Protocol):
    def __call__(self, arguments: Sequence[str]) -> str: ...


class XuiApiProtocol(Protocol):
    def list_inbounds(self) -> list[dict[str, Any]]: ...

    def add_inbound(self, inbound: Mapping[str, Any]) -> None: ...

    def delete_inbound(self, inbound_id: int) -> None: ...


@dataclass(frozen=True, slots=True)
class XrayRunner:
    binary: Path = DEFAULT_XRAY_BINARY
    timeout: int = 30

    def __call__(self, arguments: Sequence[str]) -> str:
        try:
            completed = subprocess.run(
                [str(self.binary), *map(str, arguments)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise XuiError("Installed Xray command could not be executed") from None
        if completed.returncode != 0:
            raise XuiError("Installed Xray command returned a failure status")
        return completed.stdout


@dataclass(frozen=True, slots=True)
class XuiConnection:
    username: str = field(repr=False)
    password: str = field(repr=False)
    panel_port: int = 18443
    base_path: str = "/"
    subscription_port: int = 18444
    raw_subscription_prefix: str = field(default="", repr=False)
    json_subscription_prefix: str = field(default="", repr=False)
    host: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if not self.username or not self.password:
            raise XuiError("XUI credentials are missing")
        if not 1 <= self.panel_port <= 65535 or not 1 <= self.subscription_port <= 65535:
            raise XuiError("XUI ports are invalid")
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError:
            raise XuiError("XUI API host must be a loopback IP address") from None
        if not address.is_loopback:
            raise XuiError("XUI API is restricted to loopback HTTPS")
        if any(character in self.base_path for character in "?#\0"):
            raise XuiError("XUI base path is invalid")
        normalized_base = self.base_path.strip("/")
        object.__setattr__(
            self, "base_path", f"/{normalized_base}/" if normalized_base else "/"
        )
        for prefix in (self.raw_subscription_prefix, self.json_subscription_prefix):
            if prefix:
                parsed = urllib.parse.urlsplit(prefix)
                if (
                    parsed.scheme != "https"
                    or not parsed.hostname
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.query
                    or parsed.fragment
                    or not parsed.path.endswith("/")
                ):
                    raise XuiError("Subscription URL prefix is invalid")

    @classmethod
    def from_env(
        cls,
        env_file: Path | None = DEFAULT_XUI_ENV,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> XuiConnection:
        values: dict[str, str] = {}
        overrides = os.environ if environ is None else environ
        lines = []
        if env_file is not None:
            path = Path(env_file)
            try:
                if path.stat().st_size > _MAX_ENV_BYTES:
                    raise XuiError("XUI environment file is too large")
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                if not {"XUI_USERNAME", "XUI_PASSWORD"} <= set(overrides):
                    raise XuiError("XUI environment file cannot be read") from None
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[7:].lstrip()
            key, separator, raw_value = stripped.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise XuiError("XUI environment file has an invalid entry")
            try:
                words = shlex.split(raw_value, posix=True)
            except ValueError:
                raise XuiError("XUI environment file has invalid quoting") from None
            if len(words) > 1:
                raise XuiError("XUI environment file has an invalid value")
            values[key] = words[0] if words else ""
        for key in (
            "XUI_USERNAME",
            "XUI_PASSWORD",
            "XUI_PANEL_PORT",
            "XUI_WEB_BASE_PATH",
            "XUI_SUBSCRIPTION_PORT",
            "XUI_RAW_SUBSCRIPTION_URL_PREFIX",
            "XUI_JSON_SUBSCRIPTION_URL_PREFIX",
        ):
            if key in overrides:
                values[key] = overrides[key]
        try:
            raw_prefix = values.get("XUI_RAW_SUBSCRIPTION_URL_PREFIX", "")
            json_prefix = values.get("XUI_JSON_SUBSCRIPTION_URL_PREFIX", "")
            return cls(
                username=values["XUI_USERNAME"],
                password=values["XUI_PASSWORD"],
                panel_port=int(values.get("XUI_PANEL_PORT", "18443")),
                base_path=values.get("XUI_WEB_BASE_PATH", "/"),
                subscription_port=int(values.get("XUI_SUBSCRIPTION_PORT", "18444")),
                raw_subscription_prefix=raw_prefix,
                json_subscription_prefix=json_prefix,
            )
        except (KeyError, ValueError):
            raise XuiError("XUI environment is incomplete or invalid") from None

    @property
    def panel_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"https://{host}:{self.panel_port}{self.base_path}"


class XuiApi:
    def __init__(self, connection: XuiConnection, *, timeout: int = 20) -> None:
        self._connection = connection
        self._timeout = timeout
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self._cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(self._cookies),
        )
        self._csrf: str | None = None
        self._logged_in = False
        self._auth_acquired_at = time.monotonic()

    def _reset_auth(self) -> None:
        self._logged_in = False
        self._csrf = None
        self._auth_acquired_at = 0.0
        self._cookies.clear()

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: Mapping[str, Any] | None = None,
        form: Mapping[str, str] | None = None,
        csrf: str | None = None,
        _reauthenticate: bool = True,
    ) -> dict[str, Any]:
        if payload is not None and form is not None:
            raise ValueError("JSON payload and form payload are mutually exclusive")
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
        else:
            data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = (
                "application/x-www-form-urlencoded" if form is not None else "application/json"
            )
        if csrf:
            headers["X-CSRF-Token"] = csrf
        request = urllib.request.Request(
            self._connection.panel_url + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read(_MAX_API_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in _DEAD_SESSION_STATUSES:
                if self._logged_in and _reauthenticate:
                    self._reset_auth()
                    self._login()
                    return self._request(
                        path,
                        method=method,
                        payload=payload,
                        form=form,
                        csrf=self._csrf if csrf else None,
                        _reauthenticate=False,
                    )
                self._reset_auth()
            raise XuiApiError(f"XUI API request failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError):
            raise XuiApiError("XUI API request failed") from None
        if len(body) > _MAX_API_RESPONSE:
            raise XuiApiError("XUI API response is too large")
        try:
            document = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise XuiApiError("XUI API returned invalid JSON") from None
        if not isinstance(document, dict):
            raise XuiApiError("XUI API returned an unsuccessful response")
        if document.get("success") is not True:
            message = document.get("msg")
            auth_expired = isinstance(message, str) and any(
                marker in message.casefold()
                for marker in ("login", "session", "unauthorized", "forbidden", "csrf", "cookie")
            )
            read_only_preflight = path in _READ_ONLY_PREFLIGHT_PATHS
            if (auth_expired or read_only_preflight) and self._logged_in:
                if _reauthenticate:
                    self._reset_auth()
                    self._login()
                    return self._request(
                        path,
                        method=method,
                        payload=payload,
                        form=form,
                        csrf=self._csrf if csrf else None,
                        _reauthenticate=False,
                    )
                self._reset_auth()
            raise XuiApiError("XUI API returned an unsuccessful response")
        return document

    def _login(self) -> None:
        if self._logged_in and time.monotonic() - self._auth_acquired_at >= _SESSION_LIFETIME_SECONDS:
            self._reset_auth()
        if self._logged_in:
            return
        token = self._request("csrf-token").get("obj")
        if not isinstance(token, str) or not token:
            raise XuiApiError("XUI API did not provide a CSRF token")
        self._request(
            "login",
            method="POST",
            payload={
                "username": self._connection.username,
                "password": self._connection.password,
            },
            csrf=token,
        )
        token = self._request("csrf-token").get("obj")
        if not isinstance(token, str) or not token:
            raise XuiApiError("XUI API did not provide a session CSRF token")
        self._csrf = token
        self._logged_in = True
        self._auth_acquired_at = time.monotonic()

    def list_inbounds(self) -> list[dict[str, Any]]:
        self._login()
        result = self._request("panel/api/inbounds/list").get("obj")
        if result is None:
            return []
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise XuiApiError("XUI inbound list has an invalid shape")
        return copy.deepcopy(result)

    def get_xray_template(self) -> tuple[dict[str, Any], str]:
        self._login()
        result = self._request(
            "panel/api/xray/", method="POST", payload={}, csrf=self._csrf
        ).get("obj")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except json.JSONDecodeError:
                raise XuiApiError("XUI Xray settings returned invalid JSON") from None
        if not isinstance(result, dict):
            raise XuiApiError("XUI Xray settings have an invalid shape")
        template = result.get("xraySetting")
        if isinstance(template, str):
            try:
                template = json.loads(template)
            except json.JSONDecodeError:
                raise XuiApiError("XUI Xray template returned invalid JSON") from None
        test_url = result.get("outboundTestUrl")
        if not isinstance(template, dict) or not isinstance(test_url, str):
            raise XuiApiError("XUI Xray settings are incomplete")
        return copy.deepcopy(template), test_url or "https://www.google.com/generate_204"

    def update_xray_template(
        self, template: Mapping[str, Any], outbound_test_url: str
    ) -> None:
        self._login()
        self._request(
            "panel/api/xray/update",
            method="POST",
            form={
                "xraySetting": json.dumps(
                    template, ensure_ascii=False, separators=(",", ":")
                ),
                "outboundTestUrl": outbound_test_url,
            },
            csrf=self._csrf,
        )

    def add_inbound(self, inbound: Mapping[str, Any]) -> None:
        self._login()
        self._request(
            "panel/api/inbounds/add",
            method="POST",
            payload=inbound,
            csrf=self._csrf,
        )

    def update_inbound(self, inbound_id: int, inbound: Mapping[str, Any]) -> None:
        self._login()
        self._request(
            f"panel/api/inbounds/update/{inbound_id}",
            method="POST",
            payload=inbound,
            csrf=self._csrf,
        )

    def delete_inbound(self, inbound_id: int) -> None:
        self._login()
        self._request(
            f"panel/api/inbounds/del/{inbound_id}",
            method="POST",
            payload={},
            csrf=self._csrf,
        )

    def add_client(self, inbound_id: int, client: Mapping[str, Any]) -> None:
        self._login()
        self._request(
            "panel/api/clients/add",
            method="POST",
            payload={"client": client, "inboundIds": [inbound_id]},
            csrf=self._csrf,
        )

    def attach_client(self, email: str, inbound_id: int) -> None:
        self._login()
        self._request(
            f"panel/api/clients/{urllib.parse.quote(email, safe='')}/attach",
            method="POST",
            payload={"inboundIds": [inbound_id]},
            csrf=self._csrf,
        )

    def detach_client(self, email: str, inbound_ids: Sequence[int]) -> None:
        self._login()
        self._request(
            f"panel/api/clients/{urllib.parse.quote(email, safe='')}/detach",
            method="POST",
            payload={"inboundIds": list(inbound_ids)},
            csrf=self._csrf,
        )

    def update_client(self, inbound_id: int, client: Mapping[str, Any]) -> None:
        email = client.get("email")
        if not isinstance(email, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", email):
            raise XuiError("XUI client identity is invalid")
        self._login()
        self._request(
            f"panel/api/clients/update/{urllib.parse.quote(email, safe='')}?inboundIds={inbound_id}",
            method="POST",
            payload=client,
            csrf=self._csrf,
        )

    def list_clients(self) -> list[dict[str, Any]]:
        self._login()
        result = self._request("panel/api/clients/list").get("obj")
        if result is None:
            return []
        if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
            raise XuiApiError("XUI client list has an invalid shape")
        return copy.deepcopy(result)

    def delete_client(self, email: str, inbound_id: int | None = None) -> None:
        self._login()
        self._request(
            f"panel/api/clients/del/{urllib.parse.quote(email, safe='')}",
            method="POST",
            payload={} if inbound_id is None else {"inboundIds": [inbound_id]},
            csrf=self._csrf,
        )


@dataclass(frozen=True, slots=True)
class XuiClientState:
    group_id: str
    client_uuid: str = field(repr=False)
    sub_id: str = field(repr=False)
    private_key: str = field(repr=False)
    public_key: str = field(repr=False)
    short_id: str = field(repr=False)
    client_removed: bool = False

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "group_id": self.group_id,
            "client_uuid": self.client_uuid,
            "sub_id": self.sub_id,
            "private_key": self.private_key,
            "public_key": self.public_key,
            "short_id": self.short_id,
        }
        if self.client_removed:
            document["client_removed"] = True
        return document


class XuiStateStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "clients.json"

    def load(self) -> dict[str, XuiClientState]:
        if not self.path.exists():
            return {}
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise XuiError("XUI client state cannot be read") from None
        entries = document.get("clients") if isinstance(document, dict) else None
        if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(entries, list):
            raise XuiError("XUI client state has an invalid schema")
        states: dict[str, XuiClientState] = {}
        for entry in entries:
            required = {
                "group_id", "client_uuid", "sub_id", "private_key", "public_key", "short_id"
            }
            if (
                not isinstance(entry, dict)
                or not required <= set(entry)
                or set(entry) - required - {"client_removed"}
                or not isinstance(entry.get("client_removed", False), bool)
            ):
                raise XuiError("XUI client state contains an invalid entry")
            group_id = entry.get("group_id")
            if group_id not in GROUP_BY_ID or group_id in states:
                raise XuiError("XUI client state contains an invalid group")
            values = [entry.get(key) for key in (
                "client_uuid", "sub_id", "private_key", "public_key", "short_id"
            )]
            if not all(isinstance(value, str) and 1 <= len(value) <= 256 for value in values):
                raise XuiError("XUI client state contains an invalid secret")
            try:
                uuid.UUID(entry["client_uuid"])
            except ValueError:
                raise XuiError("XUI client state contains an invalid UUID") from None
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", entry["sub_id"]):
                raise XuiError("XUI client state contains an invalid subscription ID")
            if not re.fullmatch(r"[0-9a-fA-F]{2,64}", entry["short_id"]):
                raise XuiError("XUI client state contains an invalid short ID")
            states[group_id] = XuiClientState(**entry)
        secrets_by_kind = [
            [getattr(state, key) for state in states.values()]
            for key in ("client_uuid", "sub_id", "private_key", "public_key", "short_id")
        ]
        if any(len(items) != len(set(items)) for items in secrets_by_kind):
            raise XuiError("XUI client state contains duplicate identities")
        return states

    def save(self, states: Mapping[str, XuiClientState]) -> None:
        if any(group_id not in GROUP_BY_ID for group_id in states):
            raise XuiError("Cannot save an unknown XUI client group")
        document = {
            "schema_version": 1,
            "clients": [states[group.group_id].to_dict() for group in GROUPS if group.group_id in states],
        }
        _atomic_write(self.path, _json_bytes(document))


@dataclass(frozen=True, slots=True)
class AdditionalClientState:
    group_id: str
    email: str
    client_uuid: str = field(repr=False)
    sub_id: str = field(repr=False)
    group_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        group_ids = self.group_ids or (self.group_id,)
        if (
            group_ids[0] != self.group_id
            or len(group_ids) != len(set(group_ids))
            or any(managed_group_for_remark(group_id) is None for group_id in group_ids)
        ):
            raise XuiError("Additional client group attachments are invalid")
        object.__setattr__(self, "group_ids", tuple(group_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "group_ids": list(self.group_ids),
            "email": self.email,
            "client_uuid": self.client_uuid,
            "sub_id": self.sub_id,
        }


class AdditionalClientStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "additional-clients.json"

    def load(self) -> dict[tuple[str, str], AdditionalClientState]:
        if not self.path.exists():
            return {}
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise XuiError("Additional client state cannot be read") from None
        entries = document.get("clients") if isinstance(document, dict) else None
        if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(entries, list):
            raise XuiError("Additional client state has an invalid schema")
        states = {}
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not {"group_id", "email", "client_uuid", "sub_id"} <= set(entry)
                or set(entry) - {"group_id", "group_ids", "email", "client_uuid", "sub_id"}
            ):
                raise XuiError("Additional client state contains an invalid entry")
            group_id = entry.get("group_id")
            email = entry.get("email")
            if managed_group_for_remark(group_id) is None or not isinstance(email, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email):
                raise XuiError("Additional client state contains an invalid identity")
            try:
                uuid.UUID(entry["client_uuid"])
            except (KeyError, TypeError, ValueError):
                raise XuiError("Additional client state contains an invalid UUID") from None
            sub_id = entry.get("sub_id")
            if not isinstance(sub_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", sub_id):
                raise XuiError("Additional client state contains an invalid subscription ID")
            key = (group_id, email)
            if key in states:
                raise XuiError("Additional client state contains a duplicate client")
            entry = copy.deepcopy(entry)
            entry["group_ids"] = tuple(entry.get("group_ids", [group_id]))
            states[key] = AdditionalClientState(**entry)
        return states

    def save(self, states: Mapping[tuple[str, str], AdditionalClientState]) -> None:
        document = {
            "schema_version": 1,
            "clients": [
                states[key].to_dict() for key in sorted(states)
            ],
        }
        _atomic_write(self.path, _json_bytes(document))

    def get_or_create(self, group_id: str, email: str) -> AdditionalClientState:
        if managed_group_for_remark(group_id) is None or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email):
            raise XuiError("Additional client identity is invalid")
        states = self.load()
        key = (group_id, email)
        if key not in states:
            states[key] = AdditionalClientState(
                group_id=group_id,
                email=email,
                client_uuid=str(uuid.uuid4()),
                sub_id=secrets.token_hex(16),
            )
            self.save(states)
        return states[key]


def _additional_subscription_document(
    states: Mapping[tuple[str, str], AdditionalClientState], connection: XuiConnection
) -> dict[str, Any]:
    if not connection.raw_subscription_prefix or not connection.json_subscription_prefix:
        raise XuiError("Subscription URL prefixes are missing")
    return {
        "schema_version": 1,
        "subscriptions": [
            {
                "group_id": group_id,
                "email": email,
                "raw_url": connection.raw_subscription_prefix + states[(group_id, email)].sub_id,
                "json_url": connection.json_subscription_prefix + states[(group_id, email)].sub_id,
            }
            for group_id, email in sorted(states)
        ],
    }


def ensure_additional_client(
    api: XuiApi,
    store: AdditionalClientStore,
    connection: XuiConnection,
    group_id: str,
    email: str,
) -> tuple[AdditionalClientState, bool]:
    if group_id not in GROUP_BY_ID:
        raise XuiError("Additional client group is invalid")
    inbounds = api.list_inbounds()
    matches = [
        item for item in inbounds
        if managed_group_for_remark(item.get("remark")) == group_id
    ]
    if len(matches) != 1:
        raise XuiError("Additional client requires exactly one managed inbound")
    inbound = matches[0]
    inbound_id = inbound.get("id")
    if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
        raise XuiError("Additional client inbound has no valid identity")
    settings = _parsed_json_object(inbound["settings"])
    initial_clients = copy.deepcopy(settings.get("clients"))
    if not isinstance(initial_clients, list):
        raise XuiError("Additional client inbound has invalid clients")
    existing = [item for item in initial_clients if item.get("email") == email]
    states = store.load()
    state = states.get((group_id, email))
    if existing:
        if len(existing) != 1 or state is None:
            raise XuiDriftError("Additional client exists without matching persistent state")
        if existing[0].get("id") != state.client_uuid or existing[0].get("subId") != state.sub_id:
            raise XuiDriftError("Additional client identity drift detected")
        created = False
    else:
        state = store.get_or_create(group_id, email)
        api.add_client(inbound_id, {
            "id": state.client_uuid,
            "flow": VLESS_FLOW,
            "email": email,
            "limitIp": 0,
            "total": 0,
            "expiryTime": 0,
            "enable": True,
            "tgId": 0,
            "subId": state.sub_id,
            "reset": 0,
        })
        created = True
        updated_inbounds = api.list_inbounds()
        updated = next(item for item in updated_inbounds if item.get("id") == inbound_id)
        updated_settings = _parsed_json_object(updated["settings"])
        updated_clients = updated_settings.get("clients")
        if not isinstance(updated_clients, list):
            raise XuiError("Additional client verification has invalid clients")
        added = [item for item in updated_clients if item.get("email") == email]
        if len(added) != 1 or added[0].get("id") != state.client_uuid or added[0].get("subId") != state.sub_id:
            raise XuiDriftError("Additional client creation did not pass verification")
        if [item for item in updated_clients if item.get("email") != email] != initial_clients:
            raise XuiDriftError("Existing clients changed during additional client creation")
    listed = [item for item in api.list_clients() if item.get("email") == email]
    if len(listed) != 1:
        raise XuiDriftError("Additional client list verification failed")
    states = store.load()
    content = _json_bytes(_additional_subscription_document(states, connection))
    subscription_path = store.root / "additional-subscriptions.json"
    if not subscription_path.exists() or subscription_path.read_bytes() != content:
        _atomic_write(subscription_path, content)
    return state, created


def generate_reality_keypair(runner: Runner) -> tuple[str, str]:
    try:
        output = runner(["x25519"])
    except Exception:
        raise XuiError("Xray x25519 key generation failed") from None
    keys: dict[str, str] = {}
    for line in output.splitlines():
        match = re.match(r"^\s*(Private\s*key|Public\s*key|PrivateKey|PublicKey|Password(?:\s*\(PublicKey\))?)\s*:\s*(\S+)\s*$", line, re.IGNORECASE)
        if match:
            normalized = match.group(1).lower().replace(" ", "")
            if normalized in {"password", "password(publickey)"}:
                normalized = "publickey"
            keys[normalized] = match.group(2)
    if "privatekey" not in keys or "publickey" not in keys:
        raise XuiError("Xray x25519 returned an invalid keypair")
    return keys["privatekey"], keys["publickey"]


def _generated_state(group_id: str, runner: Runner) -> XuiClientState:
    private_key, public_key = generate_reality_keypair(runner)
    return XuiClientState(
        group_id=group_id,
        client_uuid=str(uuid.uuid4()),
        sub_id=secrets.token_hex(16),
        private_key=private_key,
        public_key=public_key,
        short_id=secrets.token_hex(8),
    )


def ensure_client_states(store: XuiStateStore, runner: Runner) -> dict[str, XuiClientState]:
    states = store.load()
    missing = [group.group_id for group in GROUPS if group.group_id not in states]
    if not missing:
        return states
    for group_id in missing:
        states[group_id] = _generated_state(group_id, runner)
    store.save(states)
    return states


@dataclass(frozen=True, slots=True)
class _Binding:
    group_id: str
    remark: str
    public_port: int
    outbound_tag: str
    socks_listen: str
    socks_port: int


def _bindings(integration: Mapping[str, Any]) -> tuple[_Binding, ...]:
    if not isinstance(integration, Mapping) or integration.get("schema_version") != 1:
        raise XuiError("3x-ui integration has an unsupported schema")
    listeners = integration.get("listeners")
    xray = integration.get("xray")
    outbounds = xray.get("outbounds") if isinstance(xray, Mapping) else None
    if not isinstance(listeners, list) or not isinstance(outbounds, list) or len(outbounds) != len(GROUPS):
        raise XuiError("3x-ui integration requires five Xray SOCKS outbounds")
    listener_by_group = {
        item.get("group_id"): item for item in listeners if isinstance(item, Mapping)
    }
    outbound_by_tag = {
        item.get("tag"): item for item in outbounds if isinstance(item, Mapping)
    }
    if len(listener_by_group) != len(GROUPS) or len(outbound_by_tag) != len(GROUPS):
        raise XuiError("3x-ui integration contains duplicate or invalid entries")
    bindings = []
    for group, public_port in zip(GROUPS, PUBLIC_PORTS, strict=True):
        listener = listener_by_group.get(group.group_id)
        if not isinstance(listener, Mapping):
            raise XuiError("3x-ui integration is missing a device group")
        outbound_tag = f"{group.tag}-xray"
        outbound = outbound_by_tag.get(outbound_tag)
        if not isinstance(outbound, Mapping) or outbound.get("protocol") != "socks":
            raise XuiError("Every managed Xray outbound must use SOCKS")
        settings = outbound.get("settings")
        servers = settings.get("servers") if isinstance(settings, Mapping) else None
        if not isinstance(servers, list) or len(servers) != 1 or not isinstance(servers[0], Mapping):
            raise XuiError("Every managed Xray outbound requires one SOCKS server")
        server = servers[0]
        if server.get("address") != group.listen or server.get("port") != group.port:
            raise XuiError("Managed Xray outbounds must target their group loopback SOCKS listener")
        if server.get("users") not in ([], None):
            raise XuiError("Managed loopback SOCKS outbounds must not contain users")
        bindings.append(_Binding(
            group_id=group.group_id,
            remark=group.group_id,
            public_port=public_port,
            outbound_tag=outbound_tag,
            socks_listen=group.listen,
            socks_port=group.port,
        ))
    return tuple(bindings)


def _encoded_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _desired_inbound(
    binding: _Binding,
    state: XuiClientState,
    *,
    clients: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    settings = {
        "clients": [{
            "id": state.client_uuid,
            "flow": VLESS_FLOW,
            "email": f"{legacy_managed_remark(binding.group_id)}-client",
            "limitIp": 0,
            "totalGB": 0,
            "expiryTime": 0,
            "enable": True,
            "tgId": 0,
            "subId": state.sub_id,
            "reset": 0,
        }] if clients is None else clients,
        "decryption": "none",
        "fallbacks": [],
    }
    stream_settings = {
        "network": "tcp",
        "security": "reality",
        "realitySettings": {
            "show": False,
            "xver": 0,
            "target": REALITY_TARGET,
            "dest": REALITY_TARGET,
            "serverNames": list(REALITY_SERVER_NAMES),
            "privateKey": state.private_key,
            "shortIds": [state.short_id],
            "settings": {
                "publicKey": state.public_key,
                "fingerprint": "chrome",
                "serverName": "",
                "spiderX": "/",
            },
        },
        "tcpSettings": {
            "acceptProxyProtocol": False,
            "header": {"type": "none"},
        },
    }
    sniffing = {
        "enabled": True,
        "destOverride": ["http", "tls", "quic"],
        "metadataOnly": False,
        "routeOnly": False,
    }
    return {
        "up": 0,
        "down": 0,
        "total": 0,
        "remark": binding.remark,
        "enable": True,
        "expiryTime": 0,
        "listen": "",
        "port": binding.public_port,
        "protocol": "vless",
        "settings": _encoded_json(settings),
        "streamSettings": _encoded_json(stream_settings),
        "sniffing": _encoded_json(sniffing),
    }


def desired_inbounds(
    integration: Mapping[str, Any], states: Mapping[str, XuiClientState]
) -> dict[str, dict[str, Any]]:
    bindings = _bindings(integration)
    if set(states) != set(GROUP_BY_ID):
        raise XuiError("All five persistent XUI client states are required")
    return {
        binding.group_id: _desired_inbound(
            binding,
            states[binding.group_id],
            clients=[] if states[binding.group_id].client_removed else None,
        )
        for binding in bindings
    }


def empty_managed_inbound(
    group_id: str,
    public_port: int,
    *,
    private_key: str,
    public_key: str,
    short_id: str,
) -> dict[str, Any]:
    if managed_group_for_remark(group_id) != group_id or public_port not in range(18506, 65536):
        raise XuiError("Empty managed inbound identity is invalid")
    state = XuiClientState(
        group_id=group_id,
        client_uuid=str(uuid.UUID(int=0)),
        sub_id="unused",
        private_key=private_key,
        public_key=public_key,
        short_id=short_id,
    )
    binding = _Binding(
        group_id=group_id,
        remark=group_id,
        public_port=public_port,
        outbound_tag=f"sota-{group_id}-xray",
        socks_listen="127.0.0.1",
        socks_port=0,
    )
    return _desired_inbound(binding, state, clients=[])


def _parsed_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        raise XuiDriftError("Managed inbound contains an invalid encoded JSON field")
    try:
        document = json.loads(value)
    except json.JSONDecodeError:
        raise XuiDriftError("Managed inbound contains malformed encoded JSON") from None
    if not isinstance(document, dict):
        raise XuiDriftError("Managed inbound encoded JSON must be an object")
    return document


def _matches_expected(expected: Any, actual: Any, *, encoded: bool = False) -> bool:
    if encoded:
        try:
            actual = _parsed_json_object(actual)
        except XuiDriftError:
            return False
    if isinstance(expected, Mapping):
        return isinstance(actual, Mapping) and all(
            (key not in actual and value in (None, [], {}))
            or (key in actual and _matches_expected(value, actual[key]))
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(
            _matches_expected(first, second)
            for first, second in zip(expected, actual, strict=True)
        )
    return expected == actual


def _inbound_matches(desired: Mapping[str, Any], actual: Mapping[str, Any]) -> bool:
    for key, expected in desired.items():
        if key in {"up", "down", "total"}:
            continue
        if key not in actual:
            if expected in (None, [], {}):
                continue
            return False
        if key in {"settings", "streamSettings", "sniffing"}:
            expected_value = _parsed_json_object(expected)
            if not _matches_expected(expected_value, actual[key], encoded=True):
                return False
        elif not _matches_expected(expected, actual[key]):
            return False
    return True


def plan_xui_changes(
    integration: Mapping[str, Any],
    existing_inbounds: Sequence[Mapping[str, Any]],
    states: Mapping[str, XuiClientState] | None = None,
) -> tuple[dict[str, Any], ...]:
    bindings = _bindings(integration)
    states = {} if states is None else states
    by_group: dict[str, list[Mapping[str, Any]]] = {}
    managed_unknown = []
    for inbound in existing_inbounds:
        if not isinstance(inbound, Mapping):
            raise XuiError("XUI inbound list contains an invalid entry")
        remark = inbound.get("remark")
        group_id = managed_group_for_remark(remark)
        if group_id is not None:
            by_group.setdefault(group_id, []).append(inbound)
        elif isinstance(remark, str) and remark.startswith(MANAGED_REMARK_PREFIX):
            managed_unknown.append(remark)
        if inbound.get("port") in PUBLIC_PORTS and group_id is None:
            raise XuiConflictError("A public XUI port is already used by an unmanaged inbound")
    if managed_unknown or any(len(items) != 1 for items in by_group.values()):
        raise XuiDriftError("Unexpected or duplicate managed XUI inbounds; apply stopped")
    desired = desired_inbounds(integration, states) if set(states) == set(GROUP_BY_ID) else None
    plan = []
    for binding in bindings:
        matches = by_group.get(binding.group_id, [])
        if not matches:
            action = "create"
        elif desired is None:
            raise XuiDriftError("Managed inbound exists without persistent client state")
        else:
            expected = desired[binding.group_id]
            if matches[0].get("remark") == legacy_managed_remark(binding.group_id):
                expected = copy.deepcopy(expected)
                expected["remark"] = legacy_managed_remark(binding.group_id)
            actual = matches[0]
            if states[binding.group_id].client_removed:
                actual = copy.deepcopy(actual)
                settings = _parsed_json_object(actual["settings"])
                settings["clients"] = []
                actual["settings"] = _encoded_json(settings)
            if not _inbound_matches(expected, actual):
                raise XuiDriftError(f"Managed XUI inbound drift detected for {binding.group_id}")
            action = "no-op"
        plan.append({
            "group_id": binding.group_id,
            "remark": binding.remark,
            "port": binding.public_port,
            "action": action,
        })
    return tuple(plan)


def merge_xray_config(
    config: Mapping[str, Any],
    integration: Mapping[str, Any],
    managed_inbounds: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    bindings = _bindings(integration)
    xray = integration["xray"]
    generated_outbounds = copy.deepcopy(xray["outbounds"])
    generated_tags = {binding.outbound_tag for binding in bindings}
    by_group = {
        managed_group_for_remark(inbound.get("remark")): inbound
        for inbound in managed_inbounds
        if managed_group_for_remark(inbound.get("remark")) in GROUP_BY_ID
    }
    if set(by_group) != {binding.group_id for binding in bindings}:
        raise XuiError("Actual managed XUI inbound tags are incomplete")
    actual_tags = []
    for binding in bindings:
        tag = by_group[binding.group_id].get("tag")
        if not isinstance(tag, str) or not tag or tag in actual_tags:
            raise XuiError("Actual managed XUI inbound tags are missing or duplicated")
        actual_tags.append(tag)
    generated_rules = [
        {
            "type": "field",
            "inboundTag": [tag],
            "outboundTag": binding.outbound_tag,
        }
        for binding, tag in zip(bindings, actual_tags, strict=True)
    ]
    result = copy.deepcopy(dict(config))
    existing_outbounds = result.get("outbounds")
    if not isinstance(existing_outbounds, list):
        raise XuiError("Xray configuration requires an outbounds list")

    def replace_namespace(
        items: Sequence[Any],
        is_managed: Callable[[Any], bool],
        generated: list[Any],
        *,
        prepend: bool = False,
    ) -> list[Any]:
        output = []
        inserted = False
        for item in items:
            if is_managed(item):
                if not inserted:
                    output.extend(copy.deepcopy(generated))
                    inserted = True
                continue
            output.append(copy.deepcopy(item))
        if not inserted:
            if prepend:
                output[:0] = copy.deepcopy(generated)
            else:
                output.extend(copy.deepcopy(generated))
        return output

    result["outbounds"] = replace_namespace(
        existing_outbounds,
        lambda item: isinstance(item, Mapping) and item.get("tag") in generated_tags,
        generated_outbounds,
    )
    routing = result.get("routing", {})
    if not isinstance(routing, Mapping):
        raise XuiError("Xray routing must be an object")
    routing_result = copy.deepcopy(dict(routing))
    rules = routing_result.get("rules", [])
    if not isinstance(rules, list):
        raise XuiError("Xray routing rules must be a list")
    routing_result["rules"] = replace_namespace(
        rules,
        lambda item: isinstance(item, Mapping) and item.get("outboundTag") in generated_tags,
        generated_rules,
        prepend=True,
    )
    result["routing"] = routing_result
    return result


def remove_managed_xray_groups(
    config: Mapping[str, Any],
    integration: Mapping[str, Any],
    group_ids: Sequence[str],
) -> dict[str, Any]:
    bindings = _bindings(integration)
    selected = {group_id for group_id in group_ids}
    if not selected <= set(GROUP_BY_ID):
        raise XuiError("Rollback contains an unknown device group")
    tags = {binding.outbound_tag for binding in bindings if binding.group_id in selected}
    result = copy.deepcopy(dict(config))
    outbounds = result.get("outbounds")
    routing = result.get("routing", {})
    rules = routing.get("rules", []) if isinstance(routing, Mapping) else None
    if not isinstance(outbounds, list) or not isinstance(rules, list):
        raise XuiError("Xray configuration has an invalid shape")
    result["outbounds"] = [
        copy.deepcopy(item) for item in outbounds
        if not (isinstance(item, Mapping) and item.get("tag") in tags)
    ]
    routing_result = copy.deepcopy(dict(routing))
    routing_result["rules"] = [
        copy.deepcopy(item) for item in rules
        if not (isinstance(item, Mapping) and item.get("outboundTag") in tags)
    ]
    result["routing"] = routing_result
    return result


@dataclass(frozen=True, slots=True)
class BackupPaths:
    directory: Path
    database: Path
    config: Path


def create_backups(
    database_path: Path, config_path: Path, backup_root: Path
) -> BackupPaths:
    backup_root = Path(backup_root)
    _private_dir(backup_root)
    directory = Path(tempfile.mkdtemp(prefix="apply-", dir=backup_root))
    os.chmod(directory, 0o700)
    database_backup = directory / "x-ui.db"
    config_backup = directory / "config.json"
    source = None
    destination = None
    try:
        source = sqlite3.connect(
            f"{Path(database_path).resolve().as_uri()}?mode=ro", uri=True
        )
        destination = sqlite3.connect(database_backup)
        source.backup(destination)
        destination.close()
        destination = None
        source.close()
        source = None
        os.chmod(database_backup, 0o600)
        _atomic_write(config_backup, Path(config_path).read_bytes())
    finally:
        if destination is not None:
            destination.close()
        if source is not None:
            source.close()
    return BackupPaths(directory, database_backup, config_backup)


def _load_xray_config(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise XuiError("Xray configuration cannot be read as valid JSON") from None
    if not isinstance(document, dict):
        raise XuiError("Xray configuration must contain a JSON object")
    return document


def _test_xray_config(config: Mapping[str, Any], runner: Runner) -> None:
    with tempfile.TemporaryDirectory(prefix="sota-xray-test-") as temporary:
        candidate = Path(temporary) / "config.json"
        candidate.write_bytes(_json_bytes(config))
        os.chmod(candidate, 0o600)
        try:
            runner(["run", "-test", "-config", str(candidate)])
        except Exception:
            raise XuiError(
                "Xray validation failed; configuration and subscriptions were not finalized"
            ) from None


def _subscription_document(
    states: Mapping[str, XuiClientState], connection: XuiConnection
) -> dict[str, Any]:
    if not connection.raw_subscription_prefix or not connection.json_subscription_prefix:
        raise XuiError("Subscription URL prefixes are missing")
    return {
        "schema_version": 1,
        "subscriptions": [
            {
                "group_id": group.group_id,
                "raw_url": connection.raw_subscription_prefix + states[group.group_id].sub_id,
                "json_url": connection.json_subscription_prefix + states[group.group_id].sub_id,
            }
            for group in GROUPS
            if not states[group.group_id].client_removed
        ],
    }


def write_subscription_urls(
    path: Path, states: Mapping[str, XuiClientState], connection: XuiConnection
) -> Path:
    path = Path(path)
    content = _json_bytes(_subscription_document(states, connection))
    if path.exists() and path.read_bytes() == content:
        return path
    _atomic_write(path, content)
    return path


def reconcile_xui(
    api: XuiApiProtocol,
    integration: Mapping[str, Any],
    *,
    state_store: XuiStateStore,
    connection: XuiConnection,
    xray_config_path: Path = DEFAULT_XRAY_CONFIG,
    database_path: Path = DEFAULT_XUI_DATABASE,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
    subscription_path: Path | None = None,
    key_runner: Runner | None = None,
    xray_test_runner: Runner | None = None,
    backup_creator: Callable[[Path, Path, Path], BackupPaths] = create_backups,
    dry_run: bool = True,
) -> dict[str, Any]:
    existing = api.list_inbounds()
    states = state_store.load()
    plan = plan_xui_changes(integration, existing, states)
    if dry_run:
        return {
            "applied": False,
            "changed": any(item["action"] == "create" for item in plan),
            "managed_inbounds": len(plan),
            "actions": list(plan),
        }
    if not connection.raw_subscription_prefix or not connection.json_subscription_prefix:
        raise XuiError("Subscription URL prefixes are missing")

    original_config = _load_xray_config(xray_config_path)
    key_runner = key_runner or XrayRunner()
    xray_test_runner = xray_test_runner or XrayRunner()
    states = ensure_client_states(state_store, key_runner)
    desired = desired_inbounds(integration, states)
    create_groups = [item["group_id"] for item in plan if item["action"] == "create"]
    current = existing
    candidate = merge_xray_config(original_config, integration, current) if not create_groups else None
    config_changed = candidate is not None and candidate != original_config
    subscription_path = subscription_path or state_store.root / "subscriptions.json"
    backup: BackupPaths | None = None
    if create_groups or config_changed:
        backup = backup_creator(Path(database_path), Path(xray_config_path), Path(backup_root))
    for item in plan:
        if item["action"] == "create":
            try:
                api.add_inbound(copy.deepcopy(desired[item["group_id"]]))
            except Exception:
                raise XuiApiError(
                    "XUI inbound creation failed; no retry or automatic deletion was attempted"
                ) from None
    if create_groups:
        current = api.list_inbounds()
        verified_plan = plan_xui_changes(integration, current, states)
        if any(item["action"] != "no-op" for item in verified_plan):
            raise XuiDriftError("Created XUI inbounds did not pass verification")
        candidate = merge_xray_config(original_config, integration, current)
        config_changed = candidate != original_config
    if candidate is None:
        raise XuiError("Internal Xray rendering invariant failed")
    if config_changed:
        _test_xray_config(candidate, xray_test_runner)
        _atomic_write(Path(xray_config_path), _json_bytes(candidate))
    write_subscription_urls(subscription_path, states, connection)
    return {
        "applied": True,
        "changed": bool(create_groups) or config_changed,
        "managed_inbounds": len(plan),
        "created_groups": create_groups,
        "config_updated": config_changed,
        "config_path": str(xray_config_path),
        "subscription_path": str(subscription_path),
        "backup_dir": str(backup.directory) if backup is not None else None,
        "actions": list(plan),
    }


def rollback_created_inbounds(
    api: XuiApiProtocol,
    integration: Mapping[str, Any],
    state_store: XuiStateStore,
    created_group_ids: Sequence[str],
) -> dict[str, Any]:
    selected = tuple(dict.fromkeys(created_group_ids))
    if any(group_id not in GROUP_BY_ID for group_id in selected):
        raise XuiError("Rollback contains an unknown device group")
    states = state_store.load()
    current = api.list_inbounds()
    plan_xui_changes(integration, current, states)
    bindings = _bindings(integration)
    by_group = {
        managed_group_for_remark(inbound.get("remark")): inbound
        for inbound in current
        if isinstance(inbound, Mapping)
        and managed_group_for_remark(inbound.get("remark")) in GROUP_BY_ID
    }
    to_delete = []
    for binding in bindings:
        if binding.group_id not in selected:
            continue
        inbound = by_group[binding.group_id]
        inbound_id = inbound.get("id")
        if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
            raise XuiError("Managed inbound has no valid API identity; rollback stopped")
        to_delete.append((binding.group_id, inbound_id))
    for _, inbound_id in to_delete:
        api.delete_inbound(inbound_id)
    return {"deleted_groups": [group_id for group_id, _ in to_delete]}
