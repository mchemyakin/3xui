from __future__ import annotations

import copy
import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

from .groups import (
    EXPECTED_VLESS_COUNTS,
    GROUPS,
    GROUP_BY_COUNTRY_ID,
    GROUP_BY_ID,
    GroupSpec,
    require_group,
)
from .state import DeviceStateStore

LOCAL_VLESS_FORMAT = "local-vless-v1"
SNAPSHOT_SCHEMA_VERSION = 1
_MAX_SOURCE_BYTES = 64 * 1024 * 1024
_COUNTRY_CODE_ALIASES = {"UK": "GB"}


class SourceError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CountrySnapshot:
    country_id: str
    display_name: str
    outbounds: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "country_id": self.country_id,
            "display_name": self.display_name,
            "outbounds": copy.deepcopy(list(self.outbounds)),
        }


@dataclass(frozen=True, slots=True)
class NormalizedSnapshot:
    group_id: str
    provider: str
    revision: str
    countries: tuple[CountrySnapshot, ...]

    @property
    def vless_count(self) -> int:
        return sum(len(country.outbounds) for country in self.countries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "group_id": self.group_id,
            "provider": self.provider,
            "revision": self.revision,
            "countries": [country.to_dict() for country in self.countries],
        }


class SourceProvider(Protocol):
    provider: str

    def load(
        self, group_id: str, *, revision: str | None = None
    ) -> NormalizedSnapshot: ...


class ExternalExporter(Protocol):
    def export_group(
        self, *, group_id: str, hwid: str, state_dir: Path
    ) -> Any: ...


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceError("Source JSON contains a duplicate object key")
        result[key] = value
    return result


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > _MAX_SOURCE_BYTES:
            raise SourceError("Source JSON file is too large")
        return json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_json_object
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError("Cannot read a valid local source JSON file") from exc


def _provider_and_revision(provider: Any, revision: Any) -> tuple[str, str]:
    if not isinstance(provider, str) or not provider or len(provider) > 64:
        raise SourceError("Snapshot provider must be a non-empty bounded string")
    if (
        not isinstance(revision, str)
        or not revision
        or revision != revision.strip()
        or len(revision) > 256
    ):
        raise SourceError("Snapshot revision must be a non-empty bounded string")
    return provider, revision


def _validated_vless(outbound: Any) -> dict[str, Any]:
    if not isinstance(outbound, dict) or outbound.get("type") != "vless":
        raise SourceError("Normalized snapshots accept VLESS outbounds only")
    tag = outbound.get("tag")
    server = outbound.get("server")
    port = outbound.get("server_port")
    user_id = outbound.get("uuid")
    if not isinstance(tag, str) or not tag:
        raise SourceError("VLESS outbound requires a non-empty tag")
    if not isinstance(server, str) or not server:
        raise SourceError("VLESS outbound requires a server address")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise SourceError("VLESS outbound requires a valid TCP server port")
    if not isinstance(user_id, str):
        raise SourceError("VLESS outbound requires a UUID")
    try:
        uuid.UUID(user_id)
    except ValueError as exc:
        raise SourceError("VLESS outbound contains an invalid UUID") from exc
    transport = outbound.get("transport") or {}
    if not isinstance(transport, dict) or transport.get("type", "raw") not in {
        "tcp",
        "raw",
    }:
        raise SourceError("VLESS outbound must use TCP/raw transport")
    tls = outbound.get("tls")
    if not isinstance(tls, dict) or tls.get("enabled") is not True:
        raise SourceError("VLESS outbound requires TLS")
    if not isinstance(tls.get("server_name"), str) or not tls["server_name"]:
        raise SourceError("VLESS REALITY outbound requires server_name")
    reality = tls.get("reality")
    if not isinstance(reality, dict) or reality.get("enabled") is not True:
        raise SourceError("VLESS outbound requires REALITY")
    if not isinstance(reality.get("public_key"), str) or not reality["public_key"]:
        raise SourceError("VLESS REALITY outbound requires public_key")
    if not isinstance(reality.get("short_id"), str):
        raise SourceError("VLESS REALITY outbound requires short_id")
    if "flow" in outbound and not isinstance(outbound["flow"], str):
        raise SourceError("VLESS flow must be a string")
    return copy.deepcopy(outbound)


def normalize_snapshot(
    *,
    group_id: str,
    provider: str,
    revision: str,
    countries: Iterable[Mapping[str, Any]],
) -> NormalizedSnapshot:
    group = require_group(group_id)
    provider, revision = _provider_and_revision(provider, revision)
    by_country: dict[str, list[dict[str, Any]]] = {}
    for country in countries:
        if not isinstance(country, Mapping):
            raise SourceError("Snapshot country entries must be objects")
        country_id = country.get("country_id")
        if not isinstance(country_id, str) or country_id not in GROUP_BY_COUNTRY_ID:
            raise SourceError("Snapshot contains an unknown or excluded country")
        if GROUP_BY_COUNTRY_ID[country_id].group_id != group_id:
            raise SourceError("Snapshot country belongs to another device group")
        if country_id in by_country:
            raise SourceError("Snapshot contains a duplicate country entry")
        outbounds = country.get("outbounds")
        if not isinstance(outbounds, list):
            raise SourceError("Snapshot country outbounds must be a list")
        by_country[country_id] = [
            _validated_vless(outbound) for outbound in outbounds
        ]
    expected = {country.country_id for country in group.countries}
    if set(by_country) != expected:
        raise SourceError("Snapshot must contain every country assigned to its group")
    normalized_countries = []
    tags = set()
    for country_spec in group.countries:
        outbounds = by_country[country_spec.country_id]
        if not outbounds:
            raise SourceError("Every assigned country requires at least one VLESS outbound")
        for outbound in outbounds:
            if outbound["tag"] in tags:
                raise SourceError("VLESS outbound tags must be unique within a generation")
            tags.add(outbound["tag"])
        normalized_countries.append(
            CountrySnapshot(
                country_id=country_spec.country_id,
                display_name=country_spec.display_name,
                outbounds=tuple(outbounds),
            )
        )
    return NormalizedSnapshot(group_id, provider, revision, tuple(normalized_countries))


def snapshot_from_dict(document: Mapping[str, Any]) -> NormalizedSnapshot:
    if document.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise SourceError("Unsupported normalized snapshot schema")
    if document.get("provider") == "pool" and document.get("revision") == "empty":
        if document.get("countries") not in (None, []):
            raise SourceError("Empty pool generation must not contain countries")
        group_id = document.get("group_id")
        require_group(group_id)
        return NormalizedSnapshot(group_id, "pool", "empty", ())
    return normalize_snapshot(
        group_id=document.get("group_id"),
        provider=document.get("provider"),
        revision=document.get("revision"),
        countries=document.get("countries") or [],
    )


def validate_generation(
    snapshots: Iterable[NormalizedSnapshot], *, expected_vless_profile: bool = False
) -> tuple[NormalizedSnapshot, ...]:
    ordered = tuple(snapshots)
    by_group = {}
    tags = set()
    for snapshot in ordered:
        if snapshot.group_id in by_group:
            raise SourceError("Generation contains duplicate group snapshots")
        by_group[snapshot.group_id] = snapshot
        for country in snapshot.countries:
            for outbound in country.outbounds:
                if outbound["tag"] in tags:
                    raise SourceError("VLESS outbound tags must be unique within a generation")
                tags.add(outbound["tag"])
    if set(by_group) != set(GROUP_BY_ID) or len(ordered) != len(GROUPS):
        raise SourceError("Generation requires exactly one snapshot for every device group")
    result = tuple(by_group[group.group_id] for group in GROUPS)
    if expected_vless_profile:
        actual = {snapshot.group_id: snapshot.vless_count for snapshot in result}
        if actual != dict(EXPECTED_VLESS_COUNTS):
            raise SourceError("Generation does not match the expected 115-VLESS cache profile")
    return result


def _record_country_id(record: Mapping[str, Any]) -> str | None:
    shortname = record.get("shortname")
    if isinstance(shortname, str) and shortname:
        code = shortname.upper()
        return _COUNTRY_CODE_ALIASES.get(code, code)
    country_id = record.get("country_id")
    if isinstance(country_id, str) and country_id:
        code = country_id.upper()
        return _COUNTRY_CODE_ALIASES.get(code, code)
    return None


def _supported_export_vless(outbound: Any) -> bool:
    if not isinstance(outbound, dict) or outbound.get("type") != "vless":
        return False
    transport = outbound.get("transport") or {}
    tls = outbound.get("tls") or {}
    if not isinstance(transport, dict) or not isinstance(tls, dict):
        return False
    reality = tls.get("reality") or {}
    return (
        transport.get("type", "raw") in {"tcp", "raw"}
        and tls.get("enabled") is True
        and isinstance(reality, dict)
        and reality.get("enabled") is True
    )


def _normalize_sources(
    group: GroupSpec,
    provider: str,
    revision: str,
    sources: Iterable[Mapping[str, Any]],
) -> NormalizedSnapshot:
    countries: dict[str, dict[str, Any]] = {}
    for source in sources:
        if not isinstance(source, Mapping) or not isinstance(source.get("record"), Mapping):
            raise SourceError("Exporter sources must contain record and outbounds objects")
        record = source["record"]
        if record.get("bridge") is True or record.get("is_bridge") is True:
            continue
        country_id = _record_country_id(record)
        if country_id not in GROUP_BY_COUNTRY_ID:
            continue
        if GROUP_BY_COUNTRY_ID[country_id].group_id != group.group_id:
            continue
        outbounds = source.get("outbounds")
        if not isinstance(outbounds, list):
            raise SourceError("Exporter source outbounds must be a list")
        selected = [
            copy.deepcopy(outbound)
            for outbound in outbounds
            if _supported_export_vless(outbound)
        ]
        entry = countries.setdefault(
            country_id, {"country_id": country_id, "outbounds": []}
        )
        entry["outbounds"].extend(selected)
    return normalize_snapshot(
        group_id=group.group_id,
        provider=provider,
        revision=revision,
        countries=list(countries.values()),
    )


class SotaProvider:
    provider = "sota"

    def __init__(self, exporter: ExternalExporter, devices: DeviceStateStore) -> None:
        self._exporter = exporter
        self._devices = devices

    def load(
        self, group_id: str, *, revision: str | None = None
    ) -> NormalizedSnapshot:
        group = require_group(group_id)
        hwid = self._devices.require_hwid(group_id)
        result = self._exporter.export_group(
            group_id=group_id,
            hwid=hwid,
            state_dir=self._devices.device_dir(group_id),
        )
        if getattr(result, "errors", None):
            raise SourceError("External exporter returned errors; partial snapshots are rejected")
        sources = result if isinstance(result, list) else getattr(result, "sources", None)
        if not isinstance(sources, list):
            raise SourceError("External exporter returned an unsupported result")
        actual_revision = revision or getattr(result, "revision", None)
        return _normalize_sources(group, self.provider, actual_revision, sources)


class LocalVlessProvider:
    provider = LOCAL_VLESS_FORMAT

    def __init__(self, path: Path) -> None:
        document = _read_json(Path(path))
        if not isinstance(document, dict) or document.get("format") != LOCAL_VLESS_FORMAT:
            raise SourceError("Local import requires the versioned local-vless-v1 format")
        self._revision = document.get("revision")
        _provider_and_revision(self.provider, self._revision)
        groups = document.get("groups")
        if not isinstance(groups, list):
            raise SourceError("local-vless-v1 requires a groups list")
        self._groups = {}
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("group_id"), str):
                raise SourceError("local-vless-v1 contains an invalid group entry")
            group_id = group["group_id"]
            if group_id in self._groups:
                raise SourceError("local-vless-v1 contains duplicate groups")
            snapshot = normalize_snapshot(
                group_id=group_id,
                provider=self.provider,
                revision=self._revision,
                countries=group.get("countries") or [],
            )
            self._groups[group_id] = snapshot
        validate_generation(self._groups.values())

    def load(
        self, group_id: str, *, revision: str | None = None
    ) -> NormalizedSnapshot:
        require_group(group_id)
        if revision is not None and revision != self._revision:
            raise SourceError("Requested revision does not match the local import")
        return self._groups[group_id]

    def load_all(self) -> tuple[NormalizedSnapshot, ...]:
        return tuple(self._groups[group.group_id] for group in GROUPS)


class SotaExportProvider:
    provider = "sotaexport-cache"

    def __init__(self, export_dir: Path, *, revision: str | None = None) -> None:
        export_dir = Path(export_dir)
        connection_path = export_dir / "connection-list.json"
        outbounds_path = export_dir / "sing-box-outbounds.json"
        connection_document = _read_json(connection_path)
        outbounds_document = _read_json(outbounds_path)
        self._sources = self._join_sources(connection_document, outbounds_document)
        if revision is None:
            digest = hashlib.sha256()
            for path in (connection_path, outbounds_path):
                digest.update(path.read_bytes())
            revision = f"sha256:{digest.hexdigest()}"
        self._revision = revision
        _provider_and_revision(self.provider, self._revision)

    def load(
        self, group_id: str, *, revision: str | None = None
    ) -> NormalizedSnapshot:
        group = require_group(group_id)
        if revision is not None and revision != self._revision:
            raise SourceError("Requested revision does not match the cached export")
        return _normalize_sources(group, self.provider, self._revision, self._sources)

    @staticmethod
    def _join_sources(connection_document: Any, outbounds_document: Any) -> list[dict[str, Any]]:
        if isinstance(connection_document, list):
            connection_items = connection_document
        elif isinstance(connection_document, dict):
            connection_items = connection_document.get("sources")
            if connection_items is None:
                connection_items = connection_document.get("records")
        else:
            connection_items = None
        if not isinstance(connection_items, list):
            raise SourceError("connection-list.json must contain records or sources")

        embedded = []
        records = []
        for item in connection_items:
            if not isinstance(item, dict):
                raise SourceError("connection-list.json entries must be objects")
            if isinstance(item.get("record"), dict):
                embedded.append(item)
            else:
                records.append(item)
        if embedded and records:
            raise SourceError("connection-list.json mixes records and joined sources")
        if embedded:
            return copy.deepcopy(embedded)

        if isinstance(outbounds_document, dict):
            outbound_items = outbounds_document.get("sources")
            if outbound_items is None:
                outbound_items = outbounds_document.get("outbounds")
        else:
            outbound_items = outbounds_document
        if not isinstance(outbound_items, list):
            raise SourceError("sing-box-outbounds.json must contain sources or outbounds")
        if len(outbound_items) == len(records) and all(
            isinstance(item, list) for item in outbound_items
        ):
            return [
                {"record": copy.deepcopy(record), "outbounds": copy.deepcopy(outbounds)}
                for record, outbounds in zip(records, outbound_items, strict=True)
            ]

        flat_outbounds = []
        for item in outbound_items:
            if isinstance(item, dict) and isinstance(item.get("outbounds"), list):
                flat_outbounds.extend(item["outbounds"])
            else:
                flat_outbounds.append(item)
        address_records = {}
        gateway_name_records = {}
        all_gateway_names = set()
        for index, record in enumerate(records):
            gateways = record.get("gateways") or []
            if not isinstance(gateways, list):
                raise SourceError("Cached record gateways must be a list")
            for gateway in gateways:
                if not isinstance(gateway, dict):
                    continue
                name = gateway.get("name")
                if isinstance(name, str) and name:
                    all_gateway_names.add(name)
            if _record_country_id(record) not in GROUP_BY_COUNTRY_ID:
                continue
            addresses = []
            listed_address = record.get("listed_address")
            if isinstance(listed_address, str):
                addresses.append(listed_address)
            for gateway in gateways:
                if not isinstance(gateway, dict):
                    continue
                name = gateway.get("name")
                if isinstance(name, str) and name:
                    gateway_name_records.setdefault(name, set()).add(index)
                address = gateway.get("address")
                if isinstance(address, str):
                    addresses.append(address)
            for address in addresses:
                address_records.setdefault(address, set()).add(index)
        sources = [
            {"record": copy.deepcopy(record), "outbounds": []} for record in records
        ]
        for outbound in flat_outbounds:
            if not isinstance(outbound, dict):
                raise SourceError("Exported outbounds must be objects")
            tag = outbound.get("tag")
            matched_names = {
                name for name in all_gateway_names
                if isinstance(tag, str) and name in tag
            }
            assigned_names = matched_names.intersection(gateway_name_records)
            matches = set().union(
                *(gateway_name_records[name] for name in assigned_names)
            ) if assigned_names else set()
            if len(matches) > 1:
                raise SourceError("Cached gateway name maps to multiple records")
            if matches:
                index = next(iter(matches))
                sources[index]["outbounds"].append(copy.deepcopy(outbound))
                continue
            if matched_names:
                continue
            matches = address_records.get(outbound.get("server"), set())
            if len(matches) > 1:
                raise SourceError("Cached server address maps to multiple records")
            if matches:
                index = next(iter(matches))
                sources[index]["outbounds"].append(copy.deepcopy(outbound))
        return sources
