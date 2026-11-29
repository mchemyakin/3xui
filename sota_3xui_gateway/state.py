from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .groups import GROUPS, GROUP_BY_ID, require_group

DEFAULT_STATE_ROOT = Path("/var/lib/sota-3xui-gateway")
_DEVICE_SCHEMA_VERSION = 1
_GENERATION_SCHEMA_VERSION = 1
_GENERATION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_PROVIDER_PATTERN = re.compile(r"[a-z][a-z0-9._-]{0,63}")
_MAX_JSON_BYTES = 64 * 1024 * 1024


class StateError(RuntimeError):
    pass


class StateLockedError(StateError):
    pass


class BlockedProviderError(StateError):
    pass


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains a duplicate object key")
        result[key] = value
    return result


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _atomic_write(path: Path, content: bytes) -> None:
    _private_dir(path.parent)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _json_bytes(document: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    if path.stat().st_size > _MAX_JSON_BYTES:
        raise StateError("State JSON file is too large")
    try:
        document = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_json_object
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError("State file is not valid JSON") from exc
    if not isinstance(document, dict):
        raise StateError("State JSON must contain an object")
    return document


def _validate_provider(provider: Any) -> str:
    if not isinstance(provider, str) or not _PROVIDER_PATTERN.fullmatch(provider):
        raise ValueError("Invalid provider identity")
    return provider


def _validate_revision(revision: Any) -> str:
    if (
        not isinstance(revision, str)
        or not revision
        or revision != revision.strip()
        or len(revision) > 256
    ):
        raise ValueError("Snapshot revision must be a non-empty bounded string")
    return revision


def _validate_generation_id(generation_id: Any) -> str:
    if (
        not isinstance(generation_id, str)
        or not _GENERATION_ID_PATTERN.fullmatch(generation_id)
        or generation_id in {".", ".."}
    ):
        raise ValueError("Invalid generation identity")
    return generation_id


class _StateLock(AbstractContextManager["_StateLock"]):
    def __init__(self, root: Path) -> None:
        _private_dir(root)
        self._path = root / "state.lock"
        self._handle: Any = None

    def __enter__(self) -> _StateLock:
        self._handle = self._path.open("a+b")
        os.chmod(self._path, 0o600)
        self._handle.seek(0, os.SEEK_END)
        if self._handle.tell() == 0:
            self._handle.write(b"\0")
            self._handle.flush()
        self._handle.seek(0)
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self._handle.close()
            self._handle = None
            raise StateLockedError("State store is locked by another operation") from None
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            if os.name == "posix":
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            else:
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._handle.close()
            self._handle = None


@dataclass(frozen=True, slots=True)
class DeviceState:
    group_id: str
    hwid: str = field(repr=False)


class DeviceStateStore:
    def __init__(self, root: Path = DEFAULT_STATE_ROOT) -> None:
        self.root = Path(root)
        self.groups_root = self.root / "groups"
        _private_dir(self.root)
        _private_dir(self.groups_root)

    def lock(self) -> _StateLock:
        return _StateLock(self.root)

    def device_dir(self, group_id: str) -> Path:
        require_group(group_id)
        return self.groups_root / group_id

    def device_path(self, group_id: str) -> Path:
        return self.device_dir(group_id) / "device.json"

    def load(self, group_id: str) -> DeviceState | None:
        require_group(group_id)
        path = self.device_path(group_id)
        if not path.exists():
            return None
        document = _read_json(path)
        if (
            document.get("schema_version") != _DEVICE_SCHEMA_VERSION
            or document.get("group_id") != group_id
            or not self._valid_hwid(document.get("hwid"))
        ):
            raise StateError("Device state has an invalid schema")
        return DeviceState(group_id=group_id, hwid=document["hwid"])

    def require_hwid(self, group_id: str) -> str:
        state = self.load(group_id)
        if state is None:
            raise StateError("Device group has no externally initialized HWID")
        return state.hwid

    def initialize(self, group_id: str, external_hwid: str) -> DeviceState:
        return self._save(group_id, external_hwid, refresh=False)

    def refresh(self, group_id: str, external_hwid: str) -> DeviceState:
        return self._save(group_id, external_hwid, refresh=True)

    def initialized_groups(self) -> tuple[str, ...]:
        return tuple(
            group.group_id
            for group in GROUPS
            if self.device_path(group.group_id).is_file()
        )

    def assert_unique_hwids(self) -> None:
        states = [self.load(group.group_id) for group in GROUPS]
        initialized = [state for state in states if state is not None]
        hwids = [state.hwid for state in initialized]
        if len(hwids) != len(set(hwids)):
            raise StateError("Initialized device groups contain a duplicate HWID")

    @staticmethod
    def _valid_hwid(hwid: Any) -> bool:
        return (
            isinstance(hwid, str)
            and bool(hwid)
            and hwid == hwid.strip()
            and len(hwid) <= 4096
            and "\0" not in hwid
        )

    def _save(
        self, group_id: str, external_hwid: str, *, refresh: bool
    ) -> DeviceState:
        require_group(group_id)
        if not self._valid_hwid(external_hwid):
            raise ValueError("External HWID must be a non-empty bounded string")
        with self.lock():
            existing = self.load(group_id)
            if refresh and existing is None:
                raise StateError("Cannot refresh an uninitialized device group")
            if not refresh and existing is not None:
                raise StateError("Device group is already initialized; refresh is explicit")
            for other_group_id in GROUP_BY_ID:
                if other_group_id == group_id:
                    continue
                other = self.load(other_group_id)
                if other is not None and other.hwid == external_hwid:
                    raise StateError("External HWID is already used by another group")
            document = {
                "schema_version": _DEVICE_SCHEMA_VERSION,
                "group_id": group_id,
                "hwid": external_hwid,
            }
            _atomic_write(self.device_path(group_id), _json_bytes(document))
        return DeviceState(group_id=group_id, hwid=external_hwid)


class GenerationStore:
    def __init__(self, root: Path = DEFAULT_STATE_ROOT) -> None:
        self.root = Path(root)
        self.generations_root = self.root / "generations"
        self.pointer_path = self.root / "active.json"
        self.blocked_path = self.root / "blocked-providers.json"
        _private_dir(self.root)
        _private_dir(self.generations_root)

    def lock(self) -> _StateLock:
        return _StateLock(self.root)

    def stage(
        self,
        generation_id: str,
        snapshots: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    ) -> dict[str, Any]:
        generation_id = _validate_generation_id(generation_id)
        documents = [self._snapshot_document(snapshot) for snapshot in snapshots]
        manifest_entries = self._validate_snapshots(generation_id, documents)
        manifest = {
            "schema_version": _GENERATION_SCHEMA_VERSION,
            "generation_id": generation_id,
            "snapshots": manifest_entries,
        }
        with self.lock():
            final_dir = self.generations_root / generation_id
            staging_dir = self.generations_root / f".{generation_id}.staging"
            if final_dir.exists() or staging_dir.exists():
                raise StateError("Generation or its staging directory already exists")
            try:
                _private_dir(staging_dir / "snapshots")
                for entry, document in zip(manifest_entries, documents, strict=True):
                    path = staging_dir / "snapshots" / f"{entry['group_id']}.json"
                    _atomic_write(path, _json_bytes(document))
                _atomic_write(staging_dir / "manifest.json", _json_bytes(manifest))
                os.replace(staging_dir, final_dir)
            except Exception:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir)
                raise
        return manifest

    def activate(
        self, generation_id: str, *, expected_active_id: str | None = None
    ) -> dict[str, Any]:
        generation_id = _validate_generation_id(generation_id)
        with self.lock():
            manifest = self._verified_manifest(generation_id)
            self._ensure_not_blocked(manifest)
            pointer = self._read_pointer()
            active = pointer.get("active") if pointer else None
            if expected_active_id is not None and active != expected_active_id:
                raise StateError("Active generation changed during the operation")
            new_pointer = {
                "schema_version": 1,
                "active": generation_id,
                "previous": active if active != generation_id else pointer.get("previous"),
            }
            _atomic_write(self.pointer_path, _json_bytes(new_pointer))
            return new_pointer

    def rollback(
        self,
        generation_id: str | None = None,
        *,
        expected_active_id: str | None = None,
    ) -> dict[str, Any]:
        with self.lock():
            pointer = self._read_pointer()
            if pointer is None:
                raise StateError("No active generation is available for rollback")
            if expected_active_id is not None and pointer["active"] != expected_active_id:
                raise StateError("Active generation changed during the operation")
            target = generation_id or pointer.get("previous")
            if target is None:
                raise StateError("No previous generation is available for rollback")
            target = _validate_generation_id(target)
            if target == pointer["active"]:
                raise StateError("Rollback target is already active")
            manifest = self._verified_manifest(target)
            self._ensure_not_blocked(manifest)
            new_pointer = {
                "schema_version": 1,
                "active": target,
                "previous": pointer["active"],
            }
            _atomic_write(self.pointer_path, _json_bytes(new_pointer))
            return new_pointer

    def delete(
        self, generation_id: str, *, expected_active_id: str | None = None
    ) -> None:
        generation_id = _validate_generation_id(generation_id)
        with self.lock():
            pointer = self._read_pointer()
            active = pointer.get("active") if pointer else None
            if expected_active_id is not None and active != expected_active_id:
                raise StateError("Active generation changed during the operation")
            target = self.generations_root / generation_id
            if not target.is_dir() or target.is_symlink():
                raise StateError("Generation does not exist")
            if active == generation_id:
                pointer = None
            elif pointer is not None and pointer.get("previous") == generation_id:
                pointer.pop("previous", None)
            if pointer is None:
                self.pointer_path.unlink(missing_ok=True)
            else:
                _atomic_write(self.pointer_path, _json_bytes(pointer))
            shutil.rmtree(target)

    def active_id(self) -> str | None:
        pointer = self._read_pointer()
        return pointer.get("active") if pointer else None

    def active_manifest(self) -> dict[str, Any] | None:
        active = self.active_id()
        return self._verified_manifest(active) if active is not None else None

    def load_snapshots(
        self, generation_id: str | None = None
    ) -> dict[str, dict[str, Any]]:
        target = generation_id or self.active_id()
        if target is None:
            raise StateError("No active generation is available")
        manifest = self._verified_manifest(target)
        result = {}
        for entry in manifest["snapshots"]:
            result[entry["group_id"]] = _read_json(
                self._snapshot_path(target, entry["group_id"])
            )
        return result

    def mark_provider_blocked(self, provider: str) -> None:
        provider = _validate_provider(provider)
        with self.lock():
            blocked = self._blocked_providers()
            blocked.add(provider)
            _atomic_write(
                self.blocked_path,
                _json_bytes({"schema_version": 1, "providers": sorted(blocked)}),
            )

    def blocked_providers(self) -> frozenset[str]:
        return frozenset(self._blocked_providers())

    def _snapshot_document(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        if hasattr(snapshot, "to_dict"):
            snapshot = snapshot.to_dict()
        if not isinstance(snapshot, Mapping):
            raise ValueError("Snapshot must be a mapping or expose to_dict()")
        try:
            encoded = _json_bytes(snapshot)
            document = json.loads(encoded, object_pairs_hook=_json_object)
        except (TypeError, ValueError) as exc:
            raise ValueError("Snapshot must contain JSON-compatible values") from exc
        return document

    def _validate_snapshots(
        self, generation_id: str, documents: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        by_group = {}
        for document in documents:
            group_id = document.get("group_id")
            if group_id not in GROUP_BY_ID:
                raise ValueError("Snapshot has an unknown group_id")
            if group_id in by_group:
                raise ValueError("A generation cannot contain duplicate group snapshots")
            provider = _validate_provider(document.get("provider"))
            revision = _validate_revision(document.get("revision"))
            if not isinstance(document.get("countries"), list):
                raise ValueError("Snapshot countries must be a list")
            by_group[group_id] = (provider, revision, document)
        if set(by_group) != set(GROUP_BY_ID) or len(documents) != len(GROUPS):
            raise ValueError("A generation requires exactly one snapshot for each of five groups")
        outbound_tags = set()
        entries = []
        for group in GROUPS:
            provider, revision, document = by_group[group.group_id]
            for country in document["countries"]:
                if not isinstance(country, dict) or not isinstance(
                    country.get("outbounds"), list
                ):
                    raise ValueError("Snapshot country entries require outbounds")
                for outbound in country["outbounds"]:
                    tag = outbound.get("tag") if isinstance(outbound, dict) else None
                    if not isinstance(tag, str) or not tag or tag in outbound_tags:
                        raise ValueError("Snapshot outbound tags must be unique and non-empty")
                    outbound_tags.add(tag)
            content = _json_bytes(document)
            entries.append({
                "group_id": group.group_id,
                "provider": provider,
                "revision": revision,
                "sha256": hashlib.sha256(content).hexdigest(),
            })
        return entries

    def _manifest_path(self, generation_id: str) -> Path:
        return self.generations_root / generation_id / "manifest.json"

    def _snapshot_path(self, generation_id: str, group_id: str) -> Path:
        return self.generations_root / generation_id / "snapshots" / f"{group_id}.json"

    def _verified_manifest(self, generation_id: str) -> dict[str, Any]:
        generation_id = _validate_generation_id(generation_id)
        path = self._manifest_path(generation_id)
        if not path.is_file():
            raise StateError("Generation is missing or incomplete")
        manifest = _read_json(path)
        entries = manifest.get("snapshots")
        if (
            manifest.get("schema_version") != _GENERATION_SCHEMA_VERSION
            or manifest.get("generation_id") != generation_id
            or not isinstance(entries, list)
            or len(entries) != len(GROUPS)
        ):
            raise StateError("Generation manifest has an invalid schema")
        expected_groups = {group.group_id for group in GROUPS}
        if {entry.get("group_id") for entry in entries if isinstance(entry, dict)} != expected_groups:
            raise StateError("Generation manifest does not cover all groups")
        for entry in entries:
            if not isinstance(entry, dict):
                raise StateError("Generation manifest contains an invalid entry")
            provider = _validate_provider(entry.get("provider"))
            _validate_revision(entry.get("revision"))
            path = self._snapshot_path(generation_id, entry["group_id"])
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != entry.get("sha256"):
                raise StateError("Generation snapshot failed its integrity check")
            document = _read_json(path)
            if document.get("provider") != provider:
                raise StateError("Generation snapshot provider does not match manifest")
        return manifest

    def _read_pointer(self) -> dict[str, Any] | None:
        if not self.pointer_path.exists():
            return None
        pointer = _read_json(self.pointer_path)
        if (
            pointer.get("schema_version") != 1
            or not isinstance(pointer.get("active"), str)
            or (
                pointer.get("previous") is not None
                and not isinstance(pointer.get("previous"), str)
            )
        ):
            raise StateError("Active generation pointer has an invalid schema")
        return pointer

    def _blocked_providers(self) -> set[str]:
        if not self.blocked_path.exists():
            return set()
        document = _read_json(self.blocked_path)
        providers = document.get("providers")
        if document.get("schema_version") != 1 or not isinstance(providers, list):
            raise StateError("Blocked provider state has an invalid schema")
        return {_validate_provider(provider) for provider in providers}

    def _ensure_not_blocked(self, manifest: Mapping[str, Any]) -> None:
        blocked = self._blocked_providers()
        if any(entry["provider"] in blocked for entry in manifest["snapshots"]):
            raise BlockedProviderError("Generation belongs to a blocked provider")
