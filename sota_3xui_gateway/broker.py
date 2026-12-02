from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

from .helper_sanitize import HelperError
from .state import _atomic_write, _json_bytes, _private_dir
from .xui import AdditionalClientState, AdditionalClientStore, managed_group_for_remark


class BrokerApi(Protocol):
    def list_inbounds(self) -> list[dict[str, Any]]: ...
    def add_client(self, inbound_id: int, client: Mapping[str, Any]) -> None: ...
    def attach_client(self, email: str, inbound_id: int) -> None: ...
    def detach_client(self, email: str, inbound_ids: list[int]) -> None: ...
    def update_client(self, inbound_id: int, client: Mapping[str, Any]) -> None: ...
    def delete_client(self, email: str, inbound_id: int | None = None) -> None: ...


def _text(value: Any, maximum: int = 128) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise HelperError("invalid_request")
    return value.strip()


def _groups(value: Any) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or any(managed_group_for_remark(group_id) is None for group_id in value)
        or len(value) != len(set(value))
    ):
        raise HelperError("invalid_request")
    return tuple(value)


def _timestamp(value: Any) -> str:
    if not isinstance(value, str):
        raise HelperError("invalid_request")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HelperError("invalid_request") from None
    if parsed.tzinfo is None:
        raise HelperError("invalid_request")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _milliseconds(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def _nonnegative_int(value: Any, maximum: int = 2**53 - 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise HelperError("invalid_request")
    return value


def quota_fields(traffic_limit_bytes: int, expiry_at: str, limit_ip: int) -> dict[str, Any]:
    result = {
        "totalGB": (traffic_limit_bytes + 999_999_999) // 1_000_000_000,
        "expiryTime": _milliseconds(expiry_at),
        "limitIp": limit_ip,
    }
    if traffic_limit_bytes == 0:
        result["total"] = 0
    return result


class BrokerStateStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        _private_dir(self.root)
        self.servers_path = self.root / "broker-servers.json"
        self.tokens_path = self.root / "broker-tokens.json"

    def _read(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return copy.deepcopy(default)
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None

    def servers(self) -> dict[str, Any]:
        document = self._read(self.servers_path, {
            "schema_version": 1,
            "next_server_number": 1,
            "next_client_number": 1,
            "servers": [],
            "clients": [],
        })
        if not isinstance(document.get("servers"), list) or not isinstance(document.get("clients"), list):
            raise HelperError("internal_error")
        return document

    def save_servers(self, document: Mapping[str, Any]) -> None:
        _atomic_write(self.servers_path, _json_bytes(document))

    def tokens(self) -> dict[str, Any]:
        document = self._read(self.tokens_path, {
            "schema_version": 1,
            "next_token_number": 1,
            "next_export_number": 1,
            "tokens": [],
        })
        if not isinstance(document.get("tokens"), list):
            raise HelperError("internal_error")
        return document

    def save_tokens(self, document: Mapping[str, Any]) -> None:
        _atomic_write(self.tokens_path, _json_bytes(document))


@dataclass(frozen=True, slots=True)
class BrokerServices:
    api: BrokerApi
    additional: AdditionalClientStore
    backup: Callable[[], dict[str, Any]]
    backup_state: Callable[[str], None]
    public_parameters: Callable[[str, list[dict[str, Any]]], dict[str, Any]]
    now: Callable[[], str]


class BrokerManager:
    def __init__(self, root: Path, services: BrokerServices) -> None:
        self.store = BrokerStateStore(root)
        self.services = services

    def _settings(self, inbound: Mapping[str, Any]) -> dict[str, Any]:
        value = inbound.get("settings")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                raise HelperError("xui_error") from None
        if not isinstance(value, dict) or not isinstance(value.get("clients"), list):
            raise HelperError("xui_error")
        return value

    def _inbound(self, group_id: str, inbounds: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        inbounds = self.services.api.list_inbounds() if inbounds is None else inbounds
        matches = [
            inbound for inbound in inbounds
            if managed_group_for_remark(inbound.get("remark")) == group_id
        ]
        if len(matches) != 1:
            raise HelperError("xui_error")
        inbound_id = matches[0].get("id")
        if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
            raise HelperError("xui_error")
        return matches[0]

    def _occurrences(self, email: str, inbounds: list[dict[str, Any]] | None = None) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        inbounds = self.services.api.list_inbounds() if inbounds is None else inbounds
        result = []
        for inbound in inbounds:
            group_id = managed_group_for_remark(inbound.get("remark"))
            if group_id is None or inbound.get("settings") is None:
                continue
            matches = [
                client for client in self._settings(inbound)["clients"]
                if isinstance(client, dict) and client.get("email") == email
            ]
            if len(matches) > 1:
                raise HelperError("xui_error")
            for client in matches:
                result.append((group_id, inbound, client))
        return result

    def _state(self, client_id: str) -> AdditionalClientState:
        matches = [
            state for (_, email), state in self.services.additional.load().items()
            if email == client_id
        ]
        if len(matches) != 1:
            raise HelperError("not_found")
        return matches[0]

    def _verify(
        self, state: AdditionalClientState, expected_groups: Iterable[str] | None = None
    ) -> None:
        occurrences = self._occurrences(state.email)
        identities = {
            (client.get("id"), client.get("subId")) for _, _, client in occurrences
        }
        if identities != {(state.client_uuid, state.sub_id)}:
            raise HelperError("xui_error")
        actual = {group_id for group_id, _, _ in occurrences}
        expected = set(expected_groups if expected_groups is not None else state.group_ids)
        if actual != expected:
            raise HelperError("xui_error")

    @staticmethod
    def _client_dto(state: AdditionalClientState, metadata: Mapping[str, Any], client: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "client_id": state.email,
            "server_id": metadata["server_id"],
            "display_name": metadata["display_name"],
            "group_id": state.group_id,
            "group_ids": list(state.group_ids),
            "enabled": metadata["enabled"],
            "traffic_limit_bytes": metadata["traffic_limit_bytes"],
            "expiry_at": metadata["expiry_at"],
            "limit_ip": metadata["limit_ip"],
            "traffic": {
                "up": client.get("up", 0),
                "down": client.get("down", 0),
                "total": client.get("total", 0),
            },
        }

    def _metadata(self, client_id: str) -> dict[str, Any]:
        return next(
            (item for item in self.store.servers()["clients"] if item["client_id"] == client_id),
            None,
        )

    def server_list(self) -> dict[str, Any]:
        return {
            "servers": [
                {key: server[key] for key in ("server_id", "display_name")}
                for server in self.store.servers()["servers"]
            ]
        }

    def server_create(self, display_name: Any) -> dict[str, Any]:
        document = self.store.servers()
        server = {
            "server_id": f"server-{document['next_server_number']}",
            "display_name": _text(display_name),
        }
        if any(item["display_name"] == server["display_name"] for item in document["servers"]):
            raise HelperError("conflict")
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        document["next_server_number"] += 1
        document["servers"].append(server)
        self.store.save_servers(document)
        return {"server": server, "changed": True, "backup_id": backup["backup_id"]}

    def client_list(self) -> dict[str, Any]:
        # One panel read for the whole list; _occurrences would otherwise repeat
        # panel/api/inbounds/list once per client.
        inbounds = self.services.api.list_inbounds()
        result = []
        for metadata in self.store.servers()["clients"]:
            state = self._state(metadata["client_id"])
            occurrences = self._occurrences(state.email, inbounds)
            canonical = occurrences[0][2] if occurrences else {}
            result.append(self._client_dto(state, metadata, canonical))
        return {"clients": result}

    def client_create(self, params: Mapping[str, Any]) -> dict[str, Any]:
        raw_server_id = params.get("server_id")
        server_id = _text(raw_server_id, 64) if raw_server_id is not None else None
        primary = _text(params.get("group_id"), 32)
        groups = _groups(params.get("group_ids") or [primary])
        if primary not in groups:
            raise HelperError("invalid_request")
        metadata = next((item for item in self.store.servers()["servers"] if item["server_id"] == server_id), None)
        if server_id is not None and metadata is None:
            raise HelperError("not_found")
        if self._metadata(f"client-{self.store.servers()['next_client_number']}") is not None:
            raise HelperError("conflict")
        client_id = f"client-{self.store.servers()['next_client_number']}"
        for group_id in groups:
            self._inbound(group_id)
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        state = self.services.additional.get_or_create(primary, client_id)
        groups = (primary, *sorted(set(groups) - {primary}))
        state = AdditionalClientState(
            group_id=primary,
            email=client_id,
            client_uuid=state.client_uuid,
            sub_id=state.sub_id,
            group_ids=groups,
        )
        client = {
            "id": state.client_uuid,
            "flow": "xtls-rprx-vision",
            "email": client_id,
            "enable": True,
            "tgId": 0,
            "subId": state.sub_id,
            "reset": 0,
            **quota_fields(
                _nonnegative_int(params.get("traffic_limit_bytes", 0)),
                _timestamp(params.get("expiry_at", "1970-01-01T00:00:00Z")),
                _nonnegative_int(params.get("limit_ip", 0), 1000000),
            ),
        }
        target = self._inbound(primary)
        actual_groups = {
            group_id for group_id, _, _ in self._occurrences(client_id)
        }
        if not actual_groups:
            self.services.api.add_client(target["id"], client)
        for group_id in groups[1:]:
            if group_id not in actual_groups:
                self.services.api.attach_client(client_id, self._inbound(group_id)["id"])
        self._verify(state)
        document = self.store.servers()
        document["next_client_number"] += 1
        record = {
            "client_id": client_id,
            "server_id": server_id,
            "display_name": _text(params.get("display_name") or (metadata or {}).get("display_name") or client_id),
            "enabled": True,
            "traffic_limit_bytes": params.get("traffic_limit_bytes", 0),
            "expiry_at": _timestamp(params.get("expiry_at", "1970-01-01T00:00:00Z")),
            "limit_ip": params.get("limit_ip", 0),
        }
        document["clients"].append(record)
        self.store.save_servers(document)
        self.services.additional.save({**self.services.additional.load(), (primary, client_id): state})
        return {
            "client": self._client_dto(state, record, client),
            "created": True,
            "backup_id": backup["backup_id"],
        }

    def client_attach(self, client_id: Any, group_ids: Any) -> dict[str, Any]:
        state = self._state(_text(client_id, 64))
        requested = _groups(group_ids)
        actual_groups = {
            group_id for group_id, _, _ in self._occurrences(state.email)
        }
        additional = set(requested) - actual_groups
        if not additional:
            return {"client_id": state.email, "changed": False, "backup_id": None}
        if state.group_id not in requested:
            raise HelperError("invalid_request")
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        for group_id in sorted(additional):
            self.services.api.attach_client(state.email, self._inbound(group_id)["id"])
        updated = AdditionalClientState(
            group_id=state.group_id,
            email=state.email,
            client_uuid=state.client_uuid,
            sub_id=state.sub_id,
            group_ids=(state.group_id, *sorted(set(requested) - {state.group_id})),
        )
        self._verify(updated)
        states = self.services.additional.load()
        states[(state.group_id, state.email)] = updated
        self.services.additional.save(states)
        return {
            "client_id": state.email,
            "group_ids": list(updated.group_ids),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_detach(self, client_id: Any, group_ids: Any) -> dict[str, Any]:
        state = self._state(_text(client_id, 64))
        requested = _groups(group_ids)
        actual_groups = {
            group_id for group_id, _, _ in self._occurrences(state.email)
        }
        detached = set(requested) & actual_groups
        if not detached:
            return {"client_id": state.email, "changed": False, "backup_id": None}
        remaining = actual_groups - detached
        if state.group_id not in remaining or not remaining:
            raise HelperError("invalid_request")
        inbound_ids = [self._inbound(group_id)["id"] for group_id in sorted(detached)]
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        self.services.api.detach_client(state.email, inbound_ids)
        updated = AdditionalClientState(
            group_id=state.group_id,
            email=state.email,
            client_uuid=state.client_uuid,
            sub_id=state.sub_id,
            group_ids=(state.group_id, *sorted(remaining - {state.group_id})),
        )
        self._verify(updated)
        states = self.services.additional.load()
        states[(state.group_id, state.email)] = updated
        self.services.additional.save(states)
        return {
            "client_id": state.email,
            "group_ids": list(updated.group_ids),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_update(self, client_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        state = self._state(_text(client_id, 64))
        metadata = self._metadata(state.email)
        if metadata is None:
            raise HelperError("not_found")
        self._verify(state)
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        current = self._occurrences(state.email)[0][2]
        updated = copy.deepcopy(current)
        enabled = params.get("enabled", metadata["enabled"])
        if not isinstance(enabled, bool):
            raise HelperError("invalid_request")
        updated["enable"] = enabled
        updated.update(quota_fields(
            _nonnegative_int(params.get("traffic_limit_bytes", metadata["traffic_limit_bytes"])),
            _timestamp(params.get("expiry_at", metadata["expiry_at"])),
            _nonnegative_int(params.get("limit_ip", metadata["limit_ip"]), 1000000),
        ))
        primary = self._inbound(state.group_id)
        self.services.api.update_client(primary["id"], updated)
        document = self.store.servers()
        for item in document["clients"]:
            if item["client_id"] == state.email:
                item["enabled"] = enabled
                item["traffic_limit_bytes"] = params.get("traffic_limit_bytes", item["traffic_limit_bytes"])
                item["expiry_at"] = _timestamp(params.get("expiry_at", item["expiry_at"]))
                item["limit_ip"] = params.get("limit_ip", item["limit_ip"])
                if "display_name" in params:
                    item["display_name"] = _text(params["display_name"])
        self.store.save_servers(document)
        self._verify(state)
        return {
            "client_id": state.email,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_revoke(self, client_id: Any, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise HelperError("invalid_request")
        state = self._state(_text(client_id, 64))
        metadata = self._metadata(state.email)
        if metadata is None:
            raise HelperError("not_found")
        occurrences = self._occurrences(state.email)
        identities = {
            (client.get("id"), client.get("subId")) for _, _, client in occurrences
        }
        if identities - {(state.client_uuid, state.sub_id)}:
            raise HelperError("xui_error")
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        for group_id, inbound, current in occurrences:
            target = self._inbound(group_id, [inbound])
            updated = copy.deepcopy(current)
            updated["enable"] = False
            self.services.api.update_client(target["id"], updated)
        remaining = self._occurrences(state.email)
        if any(client.get("enable") is not False for _, _, client in remaining):
            raise HelperError("xui_error")
        document = self.store.servers()
        for item in document["clients"]:
            if item["client_id"] == state.email:
                item["enabled"] = False
        self.store.save_servers(document)
        revoked = self._revoke_tokens_for_client(state.email)
        return {
            "client_id": state.email,
            "revoked_tokens": revoked,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_delete(self, client_id: Any, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise HelperError("invalid_request")
        state = self._state(_text(client_id, 64))
        metadata = self._metadata(state.email)
        if metadata is None:
            raise HelperError("not_found")
        occurrences = self._occurrences(state.email)
        identities = {
            (client.get("id"), client.get("subId")) for _, _, client in occurrences
        }
        if identities - {(state.client_uuid, state.sub_id)}:
            raise HelperError("xui_error")
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        for group_id, inbound, _ in occurrences:
            target = self._inbound(group_id, [inbound])
            self.services.api.delete_client(state.email, target["id"])
        if self._occurrences(state.email):
            raise HelperError("xui_error")
        states = self.services.additional.load()
        states.pop((state.group_id, state.email), None)
        self.services.additional.save(states)
        document = self.store.servers()
        document["clients"] = [
            item for item in document["clients"] if item["client_id"] != state.email
        ]
        self.store.save_servers(document)
        revoked = self._revoke_tokens_for_client(state.email)
        return {
            "client_id": state.email,
            "deleted": True,
            "revoked_tokens": revoked,
            "backup_id": backup["backup_id"],
        }

    def token_create(self, client_id: Any, group_ids: Any, formats: Any, digest: Any, expires_at: Any) -> dict[str, Any]:
        state = self._state(_text(client_id, 64))
        groups = _groups(group_ids)
        self._verify(state, groups)
        if (
            not isinstance(formats, list)
            or not formats
            or any(format_name not in {"raw", "xray.json", "sing-box.json"} for format_name in formats)
            or len(formats) != len(set(formats))
        ):
            raise HelperError("invalid_request")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise HelperError("invalid_request")
        expires = _timestamp(expires_at)
        backup = self.services.backup()
        self.services.backup_state(backup["backup_id"])
        document = self.store.tokens()
        number = document["next_token_number"]
        export_number = document["next_export_number"]
        document["next_token_number"] += 1
        document["next_export_number"] += 1
        token = {
            "token_id": f"token-{number}",
            "export_id": f"export-{export_number}",
            "client_id": state.email,
            "scope": {
                "group_ids": list(groups),
                "formats": sorted(formats),
            },
            "digest_sha256": digest.lower(),
            "created_at": self.services.now(),
            "expires_at": expires,
            "revoked_at": None,
        }
        document["tokens"].append(token)
        self.store.save_tokens(document)
        return {"token": self._token_dto(token), "changed": True, "backup_id": backup["backup_id"]}

    @staticmethod
    def _token_dto(token: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "token_id": token["token_id"],
            "export_id": token["export_id"],
            "client_id": token["client_id"],
            "scope": copy.deepcopy(token["scope"]),
            "created_at": token["created_at"],
            "expires_at": token["expires_at"],
            "revoked_at": token["revoked_at"],
        }

    def token_list(self) -> dict[str, Any]:
        return {
            "tokens": [
                self._token_dto(token) | {"digest_sha256": token["digest_sha256"]}
                for token in self.store.tokens()["tokens"]
            ]
        }

    def token_rotate(self, token_id: Any, digest: Any, expires_at: Any) -> dict[str, Any]:
        document = self.store.tokens()
        token_id = _text(token_id, 64)
        old = next((token for token in document["tokens"] if token["token_id"] == token_id), None)
        if old is None:
            raise HelperError("not_found")
        self.token_revoke(token_id)
        return self.token_create(old["client_id"], old["scope"]["group_ids"], old["scope"]["formats"], digest, expires_at)

    def token_revoke(self, token_id: Any) -> dict[str, Any]:
        document = self.store.tokens()
        token_id = _text(token_id, 64)
        for token in document["tokens"]:
            if token["token_id"] == token_id and token["revoked_at"] is None:
                backup = self.services.backup()
                self.services.backup_state(backup["backup_id"])
                token["revoked_at"] = self.services.now()
                self.store.save_tokens(document)
                return {
                    "token_id": token_id,
                    "revoked": True,
                    "backup_id": backup["backup_id"],
                }
        return {"token_id": token_id, "revoked": False}

    def _revoke_tokens_for_client(self, client_id: str) -> int:
        document = self.store.tokens()
        count = 0
        for token in document["tokens"]:
            if token["client_id"] == client_id and token["revoked_at"] is None:
                token["revoked_at"] = self.services.now()
                count += 1
        if count:
            self.store.save_tokens(document)
        return count
