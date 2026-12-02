from __future__ import annotations

import base64
import copy
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
import zipfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .cli import (
    deterministic_generation_id,
    generation_summary,
    load_staged_generation,
    stage_generation,
)
from .groups import GROUPS, GROUP_BY_ID
from .helper_broker import HelperBroker
from .helper_custom import CustomUpstreamStore, custom_vless_to_xray
from .helper_device_lifecycle import DeviceLifecycleManager
from .helper_devices import (
    DeviceProxyStore,
    proxy_port_for_group,
    binding_dto,
    bindings_dto,
)
from .helper_groups import (
    GroupLayoutStore,
    empty_layout,
    evaluate_auto,
    evaluate_quarantine,
    group_dto,
    merge_new_group_xray,
    node_index,
    remove_group_xray,
    render_dynamic_gateway,
    sync_managed_xray_routes,
    unassigned_nodes,
)
from .helper_latency import LatencyManager
from .helper_pool import PoolStore
from .helper_sanitize import HelperError, sanitized_endpoint_host, sanitized_error
from .local_override import LocalXrayOverride
from .sources import SotaExportProvider, SourceError, validate_generation
from .state import (
    DEFAULT_STATE_ROOT,
    GenerationStore,
    StateError,
    _atomic_write,
    _json_bytes,
    _private_dir,
)
from .xui import (
    DEFAULT_BACKUP_ROOT,
    DEFAULT_XRAY_CONFIG,
    DEFAULT_XRAY_BINARY,
    DEFAULT_XUI_DATABASE,
    DEFAULT_XUI_ENV,
    AdditionalClientState,
    AdditionalClientStore,
    XuiApi,
    XuiConnection,
    XrayRunner,
    XuiError,
    XuiStateStore,
    _additional_subscription_document,
    _inbound_matches,
    _test_xray_config,
    create_backups,
    empty_managed_inbound,
    ensure_additional_client,
    generate_reality_keypair,
    legacy_managed_remark,
    managed_group_for_remark,
    write_subscription_urls,
)

LOGGER = logging.getLogger(__name__)
PROTOCOL_VERSION = 1
SING_BOX_SERVICE = "sota-sing-box"
POLAND_SERVICE = "sota-xray-poland"
CUSTOM_XRAY_SERVICE = "sota-xray-custom"
XUI_SERVICE = "x-ui"
RESTARTABLE_SERVICES = frozenset({SING_BOX_SERVICE, POLAND_SERVICE, CUSTOM_XRAY_SERVICE})
STATUS_SERVICES = (XUI_SERVICE, SING_BOX_SERVICE, POLAND_SERVICE, CUSTOM_XRAY_SERVICE)
DEFAULT_SING_BOX_CONFIG = Path("/etc/sota-sing-box/sing-box-gateway.json")
DEFAULT_POLAND_CONFIG = Path("/etc/sota-xray-poland/config.json")
DEFAULT_SING_BOX_BINARY = Path("/opt/sota-sing-box/sing-box")
DEFAULT_CUSTOM_XRAY_CONFIG = Path("/etc/sota-xray-custom/config.json")
MAX_IMPORT_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_IMPORT_TOTAL_BYTES = 64 * 1024 * 1024
MAX_HELPER_STATE_BYTES = 16 * 1024 * 1024
_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CLIENT_ID = re.compile(r"core:group-[1-5]|additional:group-[1-9][0-9]*:[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MUTATING_METHODS = frozenset({
    "generation.import",
    "generation.import_pool",
    "generation.delete",
    "pool.clear",
    "generation.apply",
    "generation.rollback",
    "selection.set",
    "client.create",
    "client.set_enabled",
    "client.delete",
    "backup.create",
    "backup.import",
    "backup.delete",
    "service.restart",
    "latency.refresh",
    "latency.settings_set",
    "inbound.rename_display",
    "inbound.set_sni",
    "group.create",
    "group.update",
    "group.delete",
    "group.auto_enable_all",
    "custom.import",
    "custom.update",
    "custom.delete",
    "client.remove_legacy_core",
    "client.move_additional_to_group",
    "client.sync_additional_attachments",
    "inbound.sync_dynamic_routes",
    "device.bind_proxy",
    "device.provision",
    "device.start",
    "device.stop",
    "device.login",
    "device.connect",
    "device.disconnect",
    "device.set_idle",
    "broker.server.create",
    "broker.client.create",
    "broker.client.attach",
    "broker.client.detach",
    "broker.client.update",
    "broker.client.revoke",
    "broker.client.delete",
    "broker.token.create",
    "broker.token.rotate",
    "broker.token.revoke",
})


def _params(
    params: Any,
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise HelperError("invalid_request")
    allowed = set(required) | set(optional)
    if set(params) - allowed or any(key not in params for key in required):
        raise HelperError("invalid_request")
    return params


def _string(value: Any, *, maximum: int = 256) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or "\0" in value
    ):
        raise HelperError("invalid_request")
    return value


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise HelperError("invalid_request")
    return value


def _json_size(document: Any) -> int:
    try:
        encoded = json.dumps(
            document, ensure_ascii=False, sort_keys=True, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise HelperError("invalid_request") from None
    return len(encoded)


def _read_private_json(path: Path, *, maximum: int = MAX_HELPER_STATE_BYTES) -> Any:
    try:
        if path.stat().st_size > maximum:
            raise ValueError
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise HelperError("internal_error") from None


class SelectionStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "selections.json"
        _private_dir(self.root)

    def load(self) -> dict[str, dict[str, dict[str, str]]]:
        if not self.path.exists():
            return {}
        document = _read_private_json(self.path, maximum=4 * 1024 * 1024)
        generations = document.get("generations") if isinstance(document, dict) else None
        if not isinstance(document, dict) or document.get("schema_version") != 1:
            raise HelperError("internal_error")
        if not isinstance(generations, dict):
            raise HelperError("internal_error")
        result = {}
        for generation_id, groups in generations.items():
            if not isinstance(generation_id, str) or not isinstance(groups, dict):
                raise HelperError("internal_error")
            result[generation_id] = {}
            for group_id, selection in groups.items():
                if (
                    managed_group_for_remark(group_id) is None
                    or not isinstance(selection, dict)
                    or set(selection) != {"country_id", "node_id"}
                ):
                    raise HelperError("internal_error")
                country_id = selection["country_id"]
                node_id = selection["node_id"]
                if (
                    not isinstance(country_id, str)
                    or not isinstance(node_id, str)
                    or not node_id
                    or len(node_id) > 1024
                ):
                    raise HelperError("internal_error")
                result[generation_id][group_id] = {
                    "country_id": country_id,
                    "node_id": node_id,
                }
        return result

    def save(self, selections: Mapping[str, Any]) -> None:
        document = {"schema_version": 1, "generations": selections}
        _atomic_write(self.path, _json_bytes(document))


class OperationStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / "operations.json"
        _private_dir(self.root)

    def _entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        document = _read_private_json(self.path)
        entries = document.get("operations") if isinstance(document, dict) else None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(entries, list)
        ):
            raise HelperError("internal_error")
        return entries

    def replay(self, operation_id: str, fingerprint: str) -> dict[str, Any] | None:
        for entry in self._entries():
            if not isinstance(entry, dict) or entry.get("operation_id") != operation_id:
                continue
            if entry.get("fingerprint") != fingerprint or not isinstance(entry.get("result"), dict):
                raise HelperError("conflict")
            return copy.deepcopy(entry["result"])
        return None

    def save(self, operation_id: str, fingerprint: str, result: Mapping[str, Any]) -> None:
        entries = [
            entry for entry in self._entries()
            if isinstance(entry, dict) and entry.get("operation_id") != operation_id
        ]
        entries.insert(0, {
            "operation_id": operation_id,
            "fingerprint": fingerprint,
            "result": copy.deepcopy(dict(result)),
        })
        _atomic_write(
            self.path,
            _json_bytes({"schema_version": 1, "operations": entries[:256]}),
        )


class BackupManager:
    def __init__(
        self,
        backup_root: Path = DEFAULT_BACKUP_ROOT,
        *,
        database_path: Path = DEFAULT_XUI_DATABASE,
        xray_config_path: Path = DEFAULT_XRAY_CONFIG,
        sing_box_config_path: Path = DEFAULT_SING_BOX_CONFIG,
        custom_xray_config_path: Path = DEFAULT_CUSTOM_XRAY_CONFIG,
        backup_creator: Callable[..., Any] = create_backups,
    ) -> None:
        self.root = Path(backup_root)
        self.database_path = Path(database_path)
        self.xray_config_path = Path(xray_config_path)
        self.sing_box_config_path = Path(sing_box_config_path)
        self.custom_xray_config_path = Path(custom_xray_config_path)
        self._backup_creator = backup_creator

    def create(self) -> dict[str, Any]:
        try:
            paths = self._backup_creator(
                self.database_path, self.xray_config_path, self.root
            )
            if self.sing_box_config_path.is_file():
                _atomic_write(
                    paths.directory / "sing-box-gateway.json",
                    self.sing_box_config_path.read_bytes(),
                )
            if self.custom_xray_config_path.is_file():
                _atomic_write(
                    paths.directory / "custom-xray-config.json",
                    self.custom_xray_config_path.read_bytes(),
                )
            return self._metadata(paths.directory)
        except HelperError:
            raise
        except Exception:
            raise HelperError("backup_failed") from None

    def _metadata(self, directory: Path) -> dict[str, Any]:
        if directory.parent != self.root or directory.is_symlink():
            raise HelperError("internal_error")
        names = ("x-ui.db", "config.json", "sing-box-gateway.json", "custom-xray-config.json")
        present = {name: (directory / name).is_file() for name in names}
        size = 0
        for name, exists in present.items():
            if exists:
                size += (directory / name).stat().st_size
        timestamp_path = directory / "x-ui.db" if present["x-ui.db"] else directory
        modified = datetime.fromtimestamp(timestamp_path.stat().st_mtime, timezone.utc)
        return {
            "backup_id": directory.name,
            "created_at": modified.isoformat().replace("+00:00", "Z"),
            "has_database": present["x-ui.db"],
            "has_xray_config": present["config.json"],
            "has_sing_box_config": present["sing-box-gateway.json"],
            "has_custom_xray_config": present["custom-xray-config.json"],
            "size_bytes": size,
        }

    def list(self) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        result = []
        try:
            directories = sorted(
                (path for path in self.root.iterdir() if path.is_dir() and not path.is_symlink()),
                key=lambda path: path.name,
                reverse=True,
            )
            for directory in directories:
                result.append(self._metadata(directory))
        except HelperError:
            raise
        except OSError:
            raise HelperError("internal_error") from None
        return result

    def _directory(self, backup_id: Any) -> Path:
        if not isinstance(backup_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", backup_id):
            raise HelperError("invalid_request")
        directory = self.root / backup_id
        if directory.parent != self.root or not directory.is_dir() or directory.is_symlink():
            raise HelperError("not_found")
        return directory

    def export(self, backup_id: Any) -> dict[str, str]:
        directory = self._directory(backup_id)
        names = ("x-ui.db", "config.json", "sing-box-gateway.json", "custom-xray-config.json")
        output = io.BytesIO()
        try:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", _json_bytes({"schema_version": 1, "backup_id": backup_id}))
                for name in names:
                    path = directory / name
                    if path.is_symlink() or (path.exists() and not path.is_file()):
                        raise HelperError("internal_error")
                    if path.is_file():
                        if path.stat().st_size > 64 * 1024 * 1024:
                            raise HelperError("request_too_large")
                        archive.write(path, name)
        except OSError:
            raise HelperError("internal_error") from None
        content = output.getvalue()
        if len(content) > 96 * 1024 * 1024:
            raise HelperError("request_too_large")
        return {
            "filename": f"{backup_id}.zip",
            "content_base64": base64.b64encode(content).decode("ascii"),
        }

    def import_archive(self, content: Any) -> dict[str, Any]:
        if not isinstance(content, bytes) or not content or len(content) > 96 * 1024 * 1024:
            raise HelperError("request_too_large")
        allowed = {"manifest.json", "x-ui.db", "config.json", "sing-box-gateway.json", "custom-xray-config.json"}
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                infos = archive.infolist()
                names = [info.filename for info in infos]
                if len(names) != len(set(names)) or not names or set(names) - allowed:
                    raise HelperError("validation_failed")
                total = 0
                for info in infos:
                    if info.is_dir() or info.flag_bits & 1 or info.file_size > 64 * 1024 * 1024:
                        raise HelperError("validation_failed")
                    total += info.file_size
                    if total > 96 * 1024 * 1024:
                        raise HelperError("request_too_large")
                if not set(names) & (allowed - {"manifest.json"}):
                    raise HelperError("validation_failed")
                directory = Path(tempfile.mkdtemp(prefix="import-", dir=self.root))
                os.chmod(directory, 0o700)
                try:
                    for info in infos:
                        if info.filename == "manifest.json":
                            continue
                        data = archive.read(info)
                        if len(data) != info.file_size:
                            raise HelperError("validation_failed")
                        _atomic_write(directory / info.filename, data)
                    return self._metadata(directory)
                except Exception:
                    shutil.rmtree(directory, ignore_errors=True)
                    raise
        except HelperError:
            raise
        except (OSError, zipfile.BadZipFile, RuntimeError):
            raise HelperError("validation_failed") from None

    def delete(self, backup_id: Any) -> dict[str, Any]:
        directory = self._directory(backup_id)
        shutil.rmtree(directory)
        return {"backup_id": backup_id, "deleted": True}

    def aggregate(self) -> dict[str, Any]:
        backups = self.list()
        latest = max(backups, key=lambda item: item["created_at"]) if backups else None
        return {
            "count": len(backups),
            "size_bytes": sum(item["size_bytes"] for item in backups),
            "latest_backup_id": latest["backup_id"] if latest else None,
        }


class RootDeploymentAdapter:
    def __init__(
        self,
        *,
        sing_box_config_path: Path = DEFAULT_SING_BOX_CONFIG,
        sing_box_binary: Path = DEFAULT_SING_BOX_BINARY,
        custom_xray_config_path: Path = DEFAULT_CUSTOM_XRAY_CONFIG,
        temporary_root: Path = DEFAULT_STATE_ROOT / "tmp",
        config_group: str | None = "sotagateway",
        timeout: int = 30,
    ) -> None:
        self.sing_box_config_path = Path(sing_box_config_path)
        self.sing_box_binary = Path(sing_box_binary)
        self.custom_xray_config_path = Path(custom_xray_config_path)
        self.temporary_root = Path(temporary_root)
        self.config_group = config_group
        self.timeout = timeout

    def _run(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise HelperError("deployment_failed") from None

    def check_sing_box(self, content: bytes) -> None:
        _private_dir(self.temporary_root)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.temporary_root, prefix="candidate-", delete=False
            ) as handle:
                temporary = Path(handle.name)
                os.chmod(temporary, 0o600)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            completed = self._run([
                str(self.sing_box_binary), "check", "-c", str(temporary)
            ])
            if completed.returncode != 0:
                raise HelperError("validation_failed")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def read_sing_box(self) -> bytes | None:
        try:
            return self.sing_box_config_path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise HelperError("deployment_failed") from None

    def install_sing_box(self, content: bytes) -> None:
        try:
            _atomic_write(self.sing_box_config_path, content)
            if os.name == "posix" and self.config_group is not None:
                shutil.chown(self.sing_box_config_path.parent, user="root", group=self.config_group)
                os.chmod(self.sing_box_config_path.parent, 0o750)
                shutil.chown(self.sing_box_config_path, user="root", group=self.config_group)
                os.chmod(self.sing_box_config_path, 0o640)
        except OSError:
            raise HelperError("deployment_failed") from None

    def remove_sing_box(self) -> None:
        try:
            self.sing_box_config_path.unlink(missing_ok=True)
        except OSError:
            raise HelperError("deployment_failed") from None

    def read_custom_xray(self) -> bytes | None:
        try:
            return self.custom_xray_config_path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise HelperError("deployment_failed") from None

    def install_custom_xray(self, content: bytes) -> None:
        try:
            _atomic_write(self.custom_xray_config_path, content)
            if os.name == "posix" and self.config_group is not None:
                shutil.chown(self.custom_xray_config_path.parent, user="root", group=self.config_group)
                os.chmod(self.custom_xray_config_path.parent, 0o750)
                shutil.chown(self.custom_xray_config_path, user="root", group=self.config_group)
                os.chmod(self.custom_xray_config_path, 0o640)
        except OSError:
            raise HelperError("deployment_failed") from None

    def remove_custom_xray(self) -> None:
        try:
            self.custom_xray_config_path.unlink(missing_ok=True)
        except OSError:
            raise HelperError("deployment_failed") from None

    def restart(self, service: str) -> None:
        if service not in RESTARTABLE_SERVICES:
            raise HelperError("invalid_request")
        completed = self._run(["systemctl", "restart", service])
        if completed.returncode != 0:
            raise HelperError("deployment_failed")

    def status(self, service: str) -> dict[str, Any]:
        if service not in STATUS_SERVICES:
            raise HelperError("invalid_request")
        completed = self._run(["systemctl", "is-active", service])
        state = completed.stdout.strip()
        if state not in {
            "active", "inactive", "failed", "activating", "deactivating", "reloading"
        }:
            state = "unknown"
        return {"service": service, "active": state == "active", "state": state}

    def verify(self, service: str) -> dict[str, Any]:
        status = self.status(service)
        if not status["active"]:
            raise HelperError("deployment_failed")
        return status

    def vpn_connected(self) -> bool:
        if Path("/run/sota-connect/kittend.sock").exists():
            return True
        completed = self._run(["systemctl", "is-active", "sota-connect"])
        return completed.returncode == 0 and completed.stdout.strip() == "active"


class HelperAPI:
    def __init__(
        self,
        state_root: Path = DEFAULT_STATE_ROOT,
        *,
        deployment: Any | None = None,
        backups: BackupManager | None = None,
        xui_api: Any | None = None,
        xui_connection: XuiConnection | None = None,
        poland_override_path: Path | None = None,
        poland_config_path: Path = DEFAULT_POLAND_CONFIG,
        latency: LatencyManager | None = None,
        latency_enabled: bool = False,
        latency_default_enabled: bool | None = None,
        latency_connector: Callable[[str, int, float], float | None] | None = None,
        latency_clock: Callable[[], float] | None = None,
        latency_rng: Any | None = None,
        vpn_connected: Callable[[], bool] | None = None,
        xray_config_path: Path = DEFAULT_XRAY_CONFIG,
        xray_key_runner: Callable[..., str] | None = None,
        xray_test_runner: Callable[..., str] | None = None,
    ) -> None:
        self.state_root = Path(state_root)
        self.generations = GenerationStore(self.state_root)
        helper_root = self.state_root / "helper"
        self.selections = SelectionStore(helper_root)
        self.operations = OperationStore(helper_root)
        self.custom_upstreams = CustomUpstreamStore(helper_root)
        self.pool = PoolStore(helper_root / "pools")
        self.device_proxies = DeviceProxyStore(helper_root)
        self.group_layouts = GroupLayoutStore(helper_root, self.selections)
        self.group_layouts.extra_nodes = self.custom_upstreams.node_index()
        self.xui_state = XuiStateStore(self.state_root / "xui")
        self.additional_state = AdditionalClientStore(self.state_root / "xui")
        self.deployment = deployment or RootDeploymentAdapter(
            temporary_root=self.state_root / "tmp"
        )
        self.backups = backups or BackupManager(
            self.state_root / "backups",
            sing_box_config_path=getattr(
                self.deployment, "sing_box_config_path", DEFAULT_SING_BOX_CONFIG
            ),
            custom_xray_config_path=getattr(
                self.deployment, "custom_xray_config_path", DEFAULT_CUSTOM_XRAY_CONFIG
            ),
        )
        self.device_lifecycle = DeviceLifecycleManager(
            Path("/var/lib/sota-devices"),
            Path("/opt/sota-device-pilot"),
            backup=self.backups.create,
            backup_state=self._backup_legacy_client_state,
            binding_metadata_root=helper_root / "devices",
        )
        self.poland_override_path = (
            Path(poland_override_path)
            if poland_override_path is not None
            else self.state_root / "local-override.json"
        )
        self.poland_config_path = Path(poland_config_path)
        self._xui_api = xui_api
        self._xui_connection = xui_connection
        self._mutation_lock = threading.RLock()
        if latency is None:
            latency_options: dict[str, Any] = {
                "enabled": latency_enabled,
                "mutation_lock": self._mutation_lock,
                "vpn_connected": vpn_connected or getattr(
                    self.deployment, "vpn_connected", None
                ),
            }
            if latency_default_enabled is not None:
                latency_options["default_enabled"] = latency_default_enabled
            if latency_connector is not None:
                latency_options["connector"] = latency_connector
            if latency_clock is not None:
                latency_options["clock"] = latency_clock
            if latency_rng is not None:
                latency_options["rng"] = latency_rng
            latency = LatencyManager(self.state_root, self.generations, **latency_options)
        self.latency = latency
        self.latency.custom_targets = self._all_custom_targets
        self.latency.after_commit = self._auto_evaluate
        self.latency.route_streaks_reset = self._reset_route_streaks
        self.xray_config_path = Path(xray_config_path)
        self.xray_key_runner = xray_key_runner or XrayRunner()
        self.xray_test_runner = xray_test_runner or XrayRunner()
        self.broker = HelperBroker(self)

    def _all_custom_targets(self) -> dict[str, dict[str, str]]:
        return {
            **self.pool.latency_targets(),
            **self.custom_upstreams.latency_targets(),
        }

    def _api(self) -> Any:
        if self._xui_api is None:
            self._xui_api = XuiApi(self._connection())
        return self._xui_api

    def _connection(self) -> XuiConnection:
        if self._xui_connection is None:
            self._xui_connection = XuiConnection.from_env(DEFAULT_XUI_ENV)
        return self._xui_connection

    def handle(self, request: Any) -> dict[str, Any]:
        request_id = request.get("id") if isinstance(request, dict) else None
        if (
            isinstance(request_id, bool)
            or not isinstance(request_id, (str, int))
            or (isinstance(request_id, str) and len(request_id) > 128)
        ):
            request_id = None
        try:
            if not isinstance(request, dict) or set(request) != {"version", "id", "method", "params"}:
                raise HelperError("invalid_request")
            if type(request["version"]) is not int or request["version"] != PROTOCOL_VERSION:
                raise HelperError("invalid_request")
            if request_id is None:
                raise HelperError("invalid_request")
            method = request["method"]
            params = request["params"]
            if not isinstance(method, str) or not isinstance(params, dict):
                raise HelperError("invalid_request")
            methods = {
                "system.status": self.system_status,
                "upstream.catalog": self.upstream_catalog,
                "generation.import": self.generation_import,
                "generation.import_pool": self.generation_import_pool,
                "generation.delete": self.generation_delete,
                "pool.clear": self.pool_clear,
                "generation.apply": self.generation_apply,
                "generation.rollback": self.generation_rollback,
                "selection.set": self.selection_set,
                "client.list": self.client_list,
                "client.create": self.client_create,
                "client.set_enabled": self.client_set_enabled,
                "client.delete": self.client_delete,
                "subscription.list": self.subscription_list,
                "subscription.reveal": self.subscription_reveal,
                "backup.list": self.backup_list,
                "backup.create": self.backup_create,
                "backup.export": self.backup_export,
                "backup.import": self.backup_import,
                "backup.delete": self.backup_delete,
                "service.restart": self.service_restart,
                "latency.status": self.latency_status,
                "latency.refresh": self.latency_refresh,
                "latency.settings_get": self.latency_settings_get,
                "latency.settings_set": self.latency_settings_set,
                "inbound.rename_display": self.inbound_rename_display,
                "inbound.set_sni": self.inbound_set_sni,
                "inbound.sync_dynamic_routes": self.inbound_sync_dynamic_routes,
                "device.list": self.device_list,
                "device.provision": self.device_provision,
                "device.start": self.device_start,
                "device.stop": self.device_stop,
                "device.login": self.device_login,
                "device.connect": self.device_connect,
                "device.disconnect": self.device_disconnect,
                "device.check": self.device_check,
                "device.set_idle": self.device_set_idle,
                "device.bind_proxy": self.device_bind_proxy,
                "broker.server.list": self.broker.server_list,
                "broker.server.create": self.broker.server_create,
                "broker.client.list": self.broker.client_list,
                "broker.client.create": self.broker.client_create,
                "broker.client.attach": self.broker.client_attach,
                "broker.client.detach": self.broker.client_detach,
                "broker.client.update": self.broker.client_update,
                "broker.client.revoke": self.broker.client_revoke,
                "broker.client.delete": self.broker.client_delete,
                "broker.token.list": self.broker.token_list,
                "broker.token.create": self.broker.token_create,
                "broker.token.rotate": self.broker.token_rotate,
                "broker.token.revoke": self.broker.token_revoke,
                "broker.render": self.broker.render,
                "group.list": self.group_list,
                "group.catalog": self.group_list,
                "group.create": self.group_create,
                "group.update": self.group_update,
                "group.delete": self.group_delete,
                "group.auto_enable_all": self.group_auto_enable_all,
                "custom.list": self.custom_list,
                "custom.import": self.custom_import,
                "custom.update": self.custom_update,
                "custom.delete": self.custom_delete,
                "client.remove_legacy_core": self.client_remove_legacy_core,
                "client.move_additional_to_group": self.client_move_additional_to_group,
                "client.sync_additional_attachments": self.client_sync_additional_attachments,
                "node.test": self.node_test,
            }
            if method not in methods:
                raise HelperError("unknown_method")
            call_params = copy.deepcopy(params)
            operation_id = call_params.pop("operation_id", None)
            if operation_id is not None and method not in _MUTATING_METHODS:
                raise HelperError("invalid_request")
            if method in _MUTATING_METHODS:
                result = self._mutate(method, methods[method], call_params, operation_id)
            else:
                if operation_id is not None:
                    raise HelperError("invalid_request")
                result = methods[method](call_params)
            return {"id": request_id, "ok": True, "result": result}
        except Exception as exc:
            return {"id": request_id, "ok": False, "error": sanitized_error(exc)}

    def _mutate(
        self,
        method: str,
        function: Callable[[dict[str, Any]], dict[str, Any]],
        params: dict[str, Any],
        operation_id: Any,
    ) -> dict[str, Any]:
        if operation_id is not None and (
            not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id)
        ):
            raise HelperError("invalid_request")
        try:
            fingerprint_params = copy.deepcopy(params)
            for secret_key in ("access_key", "key_file"):
                if secret_key in fingerprint_params:
                    fingerprint_params[secret_key] = "<redacted>"
            fingerprint = hashlib.sha256(json.dumps(
                {"method": method, "params": fingerprint_params},
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        except (TypeError, ValueError, RecursionError):
            raise HelperError("invalid_request") from None
        with self._mutation_lock:
            if operation_id is not None:
                replay = self.operations.replay(operation_id, fingerprint)
                if replay is not None:
                    return replay
            result = function(params)
            if operation_id is not None:
                self.operations.save(operation_id, fingerprint, result)
            return result

    def _pointer(self) -> dict[str, Any]:
        pointer = self.generations._read_pointer()
        return {
            "active": pointer.get("active") if pointer else None,
            "previous": pointer.get("previous") if pointer else None,
        }

    def _poland_metadata(self) -> dict[str, Any]:
        if not self.poland_override_path.exists():
            return {"enabled": False}
        try:
            override = LocalXrayOverride.load(self.poland_override_path)
        except XuiError:
            raise HelperError("internal_error") from None
        return {
            "enabled": True,
            "group_id": override.group_id,
            "listen": override.listen,
            "port": override.port,
        }

    def system_status(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        pointer = self._pointer()
        active = None
        if pointer["active"] is not None:
            active = generation_summary(
                load_staged_generation(self.generations, pointer["active"])
            )
        return {
            "active_generation_id": pointer["active"],
            "previous_generation_id": pointer["previous"],
            "counts": active or {"groups": 0, "countries": 0, "vless": 0, "providers": []},
            "blocked_providers": sorted(self.generations.blocked_providers()),
            "services": {
                service: self.deployment.status(service) for service in STATUS_SERVICES
            },
            "poland_override": self._poland_metadata(),
            "device_binding": bindings_dto(self.device_proxies.all()),
            "backups": self.backups.aggregate(),
        }

    def latency_status(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return self.latency.status()

    def latency_refresh(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("confirm",))
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        return self.latency.refresh()

    def latency_settings_get(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return self.latency.settings_get()

    def latency_settings_set(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            optional=(
                "enabled", "interval_min_seconds", "interval_max_seconds",
                "direct_interval_min_seconds", "direct_interval_max_seconds",
                "proxy_interval_min_seconds", "proxy_interval_max_seconds",
                "proxy_url", "clear_proxy", "route_mode",
            ),
        )
        clear_proxy = params.get("clear_proxy", False)
        if not isinstance(clear_proxy, bool):
            raise HelperError("invalid_request")
        return self.latency.settings_set(
            enabled=params.get("enabled"),
            minimum=params.get("interval_min_seconds"),
            maximum=params.get("interval_max_seconds"),
            direct_minimum=params.get("direct_interval_min_seconds"),
            direct_maximum=params.get("direct_interval_max_seconds"),
            proxy_minimum=params.get("proxy_interval_min_seconds"),
            proxy_maximum=params.get("proxy_interval_max_seconds"),
            proxy_url=params.get("proxy_url"),
            clear_proxy=clear_proxy,
            route_mode=params.get("route_mode"),
        )

    def _reset_route_streaks(self) -> None:
        generation_ids = [
            path.name for path in self.generations.generations_root.iterdir()
            if path.is_dir() and not path.is_symlink() and not path.name.startswith(".")
        ]
        for generation_id in generation_ids:
            snapshots = self._snapshots(generation_id)
            layout = self.group_layouts.get(generation_id, snapshots)
            quarantine = self.group_layouts.quarantine(generation_id, snapshots)
            updated = copy.deepcopy(layout)
            updated_quarantine = copy.deepcopy(quarantine)
            for group in updated:
                group["bad_streak"] = 0
            for state in updated_quarantine.values():
                state["bad_streak"] = 0
                state["good_streak"] = 0
            if updated != layout or updated_quarantine != quarantine:
                self.group_layouts.save(
                    generation_id, snapshots, updated, quarantine=updated_quarantine
                )

    def _snapshots(self, generation_id: str) -> tuple[Any, ...]:
        return load_staged_generation(self.generations, generation_id)

    def _extra_nodes(self) -> dict[str, dict[str, Any]]:
        return {**self.custom_upstreams.node_index(), **self.pool.node_index()}

    def _nodes(self, generation_id: str) -> dict[str, dict[str, Any]]:
        self.group_layouts.extra_nodes = self._extra_nodes()
        pool_nodes = self.pool.node_index()
        return {**node_index(self._snapshots(generation_id)), **self.group_layouts.extra_nodes, **pool_nodes}

    def _layout(self, generation_id: str) -> list[dict[str, Any]]:
        self.group_layouts.extra_nodes = self._extra_nodes()
        return self.group_layouts.get(generation_id, self._snapshots(generation_id))

    def _quarantine(self, generation_id: str) -> dict[str, dict[str, Any]]:
        self.group_layouts.extra_nodes = self._extra_nodes()
        return self.group_layouts.quarantine(generation_id, self._snapshots(generation_id))

    def _selections_for(self, generation_id: str) -> dict[str, dict[str, str]]:
        nodes = self._nodes(generation_id)
        result = {}
        for group in self._layout(generation_id):
            selected = group["selected_node_id"]
            if selected is None:
                continue
            result[group["group_id"]] = {
                "country_id": nodes[selected]["country_id"],
                "node_id": selected,
            }
        return result

    def _render(
        self,
        generation_id: str,
        selections: Mapping[str, Any] | None = None,
        *,
        layout: list[dict[str, Any]] | None = None,
        quarantine: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        layout = copy.deepcopy(layout if layout is not None else self._layout(generation_id))
        quarantine = quarantine if quarantine is not None else self._quarantine(generation_id)
        if selections is not None:
            for group in layout:
                if group["group_id"] in selections:
                    group["selected_node_id"] = selections[group["group_id"]]["node_id"]
        return render_dynamic_gateway(
            self._snapshots(generation_id),
            layout,
            quarantine=quarantine,
            extra_nodes=self.custom_upstreams.node_index(),
            pool_nodes=self.pool.node_index(),
        )

    @staticmethod
    def _server_catalog(
        node_id: str,
        selected_node_id: str | None,
        cached: Mapping[str, Any],
        quarantine: Mapping[str, Any] | None = None,
        address: str | None = None,
    ) -> dict[str, Any]:
        state = quarantine or {
            "enabled": True,
            "bad_streak": 0,
            "good_streak": 0,
            "disabled_since": None,
            "last_change_reason": None,
        }
        status = cached.get("last_attempt_status", "not_tested")
        if not state["enabled"]:
            status = "degraded" if node_id == selected_node_id else "disabled"
        elif node_id == selected_node_id and state["bad_streak"] >= 2:
            status = "degraded"
        return {
            "node_id": node_id,
            "tag": node_id,
            "address": address,
            "default": node_id == selected_node_id,
            "ms": cached.get("last_success_ms"),
            "last_tested": cached.get("last_tested"),
            "status": status,
            "test_status": status,
            "enabled": state["enabled"],
            "disabled": not state["enabled"],
            "bad_streak": state["bad_streak"],
            "good_streak": state["good_streak"],
            "disabled_since": state["disabled_since"],
            "last_change_reason": state["last_change_reason"],
        }

    def _generation_layout_catalog(self, generation_id: str) -> dict[str, Any]:
        snapshots = self._snapshots(generation_id)
        nodes = self._nodes(generation_id)
        layout = self.group_layouts.get(generation_id, snapshots)
        latency_nodes = self.latency.catalog(generation_id)
        quarantine = self.group_layouts.quarantine(generation_id, snapshots)
        groups = []
        for group in layout:
            countries: dict[str, dict[str, Any]] = {}
            for node_id in sorted(group["node_ids"]):
                node = nodes[node_id]
                country = countries.setdefault(node["country_id"], {
                    "country_id": node["country_id"],
                    "display_name": node.get("country_display_name") or node["display_name"],
                    "default": False,
                    "servers": [],
                })
                server = self._server_catalog(
                    node_id,
                    group["selected_node_id"],
                    latency_nodes.get(node_id, {}),
                    quarantine.get(node_id),
                    latency_nodes.get(node_id, {}).get("address") or node.get("address"),
                )
                if node.get("custom"):
                    server["custom"] = True
                    server["transport"] = node["transport"]
                country["servers"].append(server)
            selected = group["selected_node_id"]
            if selected is not None:
                countries[nodes[selected]["country_id"]]["default"] = True
            groups.append({
                **group_dto(group),
                "countries": [countries[key] for key in sorted(countries)],
            })
        unassigned = []
        for node_id in unassigned_nodes(layout, nodes):
            node = nodes[node_id]
            server = {
                "country_id": node["country_id"],
                "display_name": node["display_name"],
                "country_display_name": node.get("country_display_name") or node["display_name"],
                **self._server_catalog(
                    node_id, None, latency_nodes.get(node_id, {}), quarantine.get(node_id),
                    latency_nodes.get(node_id, {}).get("address") or node.get("address"),
                ),
            }
            if node.get("custom"):
                server["custom"] = True
                server["transport"] = node["transport"]
            unassigned.append(server)
        return {
            "groups": groups,
            "unassigned": unassigned,
            "selections": self._selections_for(generation_id),
        }

    def custom_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        active_id = self.generations.active_id()
        cached = self.latency.catalog(active_id) if active_id else {}
        quarantine = self._quarantine(active_id) if active_id else {}
        entries = []
        for entry in self.custom_upstreams.all():
            node_id = entry["node_id"]
            state = quarantine.get(node_id)
            entries.append({
                **self.custom_upstreams.dto(entry),
                **self._server_catalog(
                    node_id, None, cached.get(node_id, {}), state,
                    cached.get(node_id, {}).get("address") or entry["parsed"]["address"]
                ),
            })
        return {"upstreams": entries}

    def custom_import(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params, required=("vless",), optional=("display_name",)
        )
        entry, created = self.custom_upstreams.import_link(
            params["vless"], params.get("display_name")
        )
        self.group_layouts.extra_nodes = self.custom_upstreams.node_index()
        return {"node": entry, "created": created, "changed": created}

    def custom_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("node_id",),
            optional=("display_name", "country_id"),
        )
        entry, changed = self.custom_upstreams.update(
            params["node_id"], params.get("display_name"), params.get("country_id")
        )
        self.group_layouts.extra_nodes = self.custom_upstreams.node_index()
        return {"node": entry, "changed": changed}

    def custom_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("node_id",))
        node_id = params["node_id"]
        if self.custom_upstreams.get(node_id) is None:
            raise HelperError("not_found")
        for path in self.generations.generations_root.iterdir():
            if not path.is_dir() or path.is_symlink() or path.name.startswith("."):
                continue
            for group in self._layout(path.name):
                if node_id in group["node_ids"] or group["selected_node_id"] == node_id:
                    raise HelperError("conflict")
        self.custom_upstreams.delete(node_id)
        self.group_layouts.extra_nodes = self.custom_upstreams.node_index()
        return {"node_id": node_id, "deleted": True}

    def _pool_dto(self) -> dict[str, Any] | None:
        active = self.pool.active_id()
        if active is None:
            return None
        return {
            "pool_id": active,
            "counts": self.pool.load(active)["counts"],
        }

    def group_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        active_id = self.generations.active_id()
        if active_id is None:
            return {
                "active_generation_id": None, "groups": [], "unassigned": [],
                "selections": {}, "route_mode": self.latency.route_mode(),
                "device_binding": bindings_dto(self.device_proxies.all()),
                "pool": self._pool_dto(),
            }
        return {
            "active_generation_id": active_id,
            "route_mode": self.latency.route_mode(),
            "device_binding": bindings_dto(self.device_proxies.all()),
            "pool": self._pool_dto(),
            **self._generation_layout_catalog(active_id),
        }

    def upstream_catalog(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        generation_ids = []
        for path in self.generations.generations_root.iterdir():
            if path.is_dir() and not path.is_symlink() and not path.name.startswith("."):
                generation_ids.append(path.name)
        active_id = self.generations.active_id()
        generations = []
        for generation_id in sorted(generation_ids):
            catalog = self._generation_layout_catalog(generation_id)
            generations.append({
                "generation_id": generation_id,
                "active": generation_id == active_id,
                "counts": generation_summary(self._snapshots(generation_id)),
                **catalog,
            })
        return {
            "active_generation_id": active_id,
            "route_mode": self.latency.route_mode(),
            "device_binding": bindings_dto(self.device_proxies.all()),
            "pool": self._pool_dto(),
            "selections": self._selections_for(active_id) if active_id else {},
            "generations": generations,
        }

    def generation_import_pool(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("connection_list", "sing_box_outbounds"),
            optional=("pool_id",),
        )
        sizes = [
            _json_size(params["connection_list"]),
            _json_size(params["sing_box_outbounds"]),
        ]
        if any(size > MAX_IMPORT_DOCUMENT_BYTES for size in sizes) or sum(sizes) > MAX_IMPORT_TOTAL_BYTES:
            raise HelperError("request_too_large")
        temporary_root = self.state_root / "tmp"
        _private_dir(temporary_root)
        active_before = self.generations.active_id()
        initial_generation_id = None
        try:
            with tempfile.TemporaryDirectory(dir=temporary_root, prefix="pool-import-") as temporary:
                export_dir = Path(temporary)
                os.chmod(export_dir, 0o700)
                _atomic_write(
                    export_dir / "connection-list.json",
                    _json_bytes(params["connection_list"]),
                )
                _atomic_write(
                    export_dir / "sing-box-outbounds.json",
                    _json_bytes(params["sing_box_outbounds"]),
                )
                provider = SotaExportProvider(export_dir)
                document = self.pool.import_provider(params.get("pool_id"), provider)
                initial_generation_id = None
                if active_before is None:
                    snapshots = validate_generation(
                        tuple(provider.load(group.group_id) for group in GROUPS)
                    )
                    initial_generation_id = deterministic_generation_id(snapshots)
                    if (self.generations.generations_root / initial_generation_id).exists():
                        raise HelperError("conflict")
                    stage_generation(self.generations, initial_generation_id, snapshots)
                    try:
                        self.latency.targets.write_provider(initial_generation_id, provider, snapshots)
                        self.group_layouts.save(initial_generation_id, snapshots, [])
                        self.generations.activate(initial_generation_id)
                    except Exception:
                        shutil.rmtree(
                            self.generations.generations_root / initial_generation_id,
                            ignore_errors=True,
                        )
                        self.group_layouts.delete(initial_generation_id)
                        raise
        except HelperError:
            raise
        except (OSError, ValueError, TypeError, SourceError, StateError):
            raise HelperError("validation_failed") from None
        if self.generations.active_id() != (initial_generation_id or active_before):
            raise HelperError("internal_error")
        return {
            "pool_id": document["pool_id"],
            "active_pool_id": self.pool.active_id(),
            "active_generation_id": self.generations.active_id(),
            "generation_id": initial_generation_id,
            "counts": document["counts"],
            "groups_created": 0,
            "inbounds_created": 0,
            "staged": True,
        }

    def generation_import(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("connection_list", "sing_box_outbounds"),
            optional=("generation_id", "require_115"),
        )
        require_115 = _boolean(params.get("require_115", False))
        generation_id = params.get("generation_id")
        if generation_id is not None:
            generation_id = _string(generation_id, maximum=128)
        sizes = [
            _json_size(params["connection_list"]),
            _json_size(params["sing_box_outbounds"]),
        ]
        if any(size > MAX_IMPORT_DOCUMENT_BYTES for size in sizes) or sum(sizes) > MAX_IMPORT_TOTAL_BYTES:
            raise HelperError("request_too_large")
        temporary_root = self.state_root / "tmp"
        _private_dir(temporary_root)
        active_before = self.generations.active_id()
        try:
            with tempfile.TemporaryDirectory(dir=temporary_root, prefix="import-") as temporary:
                export_dir = Path(temporary)
                os.chmod(export_dir, 0o700)
                _atomic_write(
                    export_dir / "connection-list.json",
                    _json_bytes(params["connection_list"]),
                )
                _atomic_write(
                    export_dir / "sing-box-outbounds.json",
                    _json_bytes(params["sing_box_outbounds"]),
                )
                provider = SotaExportProvider(export_dir)
                snapshots = validate_generation(
                    tuple(provider.load(group.group_id) for group in GROUPS),
                    expected_vless_profile=require_115,
                )
                actual_id = generation_id or deterministic_generation_id(snapshots)
                if (self.generations.generations_root / actual_id).exists():
                    raise HelperError("conflict")
                stage_generation(self.generations, actual_id, snapshots)
                try:
                    target_document = self.latency.targets.write_provider(
                        actual_id, provider, snapshots
                    )
                    if active_before is None:
                        imported_layout = empty_layout()
                        self.group_layouts.save(actual_id, snapshots, imported_layout)
                    else:
                        imported_layout = self.group_layouts.copy_for_import(
                            active_before,
                            self._snapshots(active_before),
                            actual_id,
                            snapshots,
                        )
                except Exception:
                    shutil.rmtree(
                        self.generations.generations_root / actual_id,
                        ignore_errors=True,
                    )
                    self.group_layouts.delete(actual_id)
                    raise
        except HelperError:
            raise
        except (OSError, ValueError, TypeError, SourceError, StateError):
            raise HelperError("validation_failed") from None
        if self.generations.active_id() != active_before:
            raise HelperError("internal_error")
        return {
            "generation_id": actual_id,
            "staged": True,
            "active_generation_id": active_before,
            "counts": generation_summary(snapshots),
            "latency_target_count": len(target_document["targets"]),
            "unassigned_count": len(unassigned_nodes(imported_layout, self._nodes(actual_id))),
        }

    def generation_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("generation_id", "confirm"),
            optional=("expected_active_id",),
        )
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        generation_id = _string(params["generation_id"], maximum=128)
        expected = self._assert_active(params.get("expected_active_id"))
        self._snapshots(generation_id)
        layout = self._layout(generation_id)
        self.backups.create()
        if generation_id == expected:
            for group in sorted(layout, key=lambda item: item["port"]):
                self.group_delete({
                    "group_id": group["group_id"],
                    "expected_active_id": generation_id,
                    "confirm": True,
                })

        def finalize() -> None:
            self.generations.delete(generation_id, expected_active_id=expected)
            self.group_layouts.delete(generation_id)
            selections = self.selections.load()
            selections.pop(generation_id, None)
            self.selections.save(selections)

        if generation_id == expected:
            candidate = render_dynamic_gateway((), [], pool_nodes={})
            backup = self._deploy_candidate(candidate, finalize=finalize, layout=[])
        else:
            finalize()
            backup = {"backup_id": None}
        return {
            "generation_id": generation_id,
            "active_generation_id": self.generations.active_id(),
            "deleted": True,
            "backup_id": backup["backup_id"],
        }

    def pool_clear(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("confirm",), optional=("expected_active_id",))
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        expected = self._assert_active(params.get("expected_active_id"))
        nodes = self.pool.node_index()
        if not nodes:
            return {"deleted": False, "changed": False, "backup_id": None}
        cleanup = []
        for path in self.generations.generations_root.iterdir():
            if not path.is_dir() or path.is_symlink() or path.name.startswith("."):
                continue
            snapshots = self._snapshots(path.name)
            layout = self._layout(path.name)
            for group in layout:
                if set(group["node_ids"]).intersection(nodes):
                    raise HelperError("conflict")
            quarantine = self.group_layouts.quarantine(path.name, snapshots)
            cleanup.append((
                path.name,
                snapshots,
                layout,
                {node_id: state for node_id, state in quarantine.items() if node_id not in nodes},
            ))

        def finalize() -> None:
            self.pool.clear()
            for generation_id, snapshots, layout, quarantine in cleanup:
                self.group_layouts.save(
                    generation_id, snapshots, layout, quarantine=quarantine
                )

        backup = self._deploy_candidate(
            render_dynamic_gateway(
                self._snapshots(expected) if expected else (),
                self._layout(expected) if expected else [],
                extra_nodes=self.custom_upstreams.node_index(),
                pool_nodes={},
            ),
            finalize=finalize,
            layout=self._layout(expected) if expected else [],
        )
        return {
            "deleted": True,
            "changed": True,
            "cleared_nodes": len(nodes),
            "backup_id": backup["backup_id"],
        }

    def _assert_active(self, expected: Any) -> str | None:
        if expected is None:
            if self.generations.active_id() is not None:
                raise HelperError("stale_conflict")
            return None
        expected = _string(expected, maximum=128)
        if self.generations.active_id() != expected:
            raise HelperError("stale_conflict")
        return expected

    def _invariant_snapshot(self) -> dict[str, bytes | None]:
        paths = (
            self.xui_state.path,
            self.xui_state.root / "subscriptions.json",
            self.additional_state.path,
            self.additional_state.root / "additional-subscriptions.json",
        )
        result = {}
        for path in paths:
            try:
                result[str(path)] = path.read_bytes() if path.exists() else None
            except OSError:
                raise HelperError("internal_error") from None
        return result

    def _prepare_custom_runtime(
        self, layout: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        custom = {
            entry["node_id"]: entry for entry in self.custom_upstreams.all()
        }
        selected = {
            group["group_id"]: custom[group["selected_node_id"]]
            for group in layout
            if group["selected_node_id"] in custom
        }
        existing_listeners = {
            group_id: port
            for group_id, port in self.custom_upstreams.listeners().items()
            if group_id in {group["group_id"] for group in layout}
        }
        if not selected and not existing_listeners:
            return None
        reserved = {group["port"] for group in layout}
        reserved.update(existing_listeners.values())
        listeners = self.custom_upstreams.allocate_listeners(
            sorted(selected), reserved
        )
        original_template, test_url = self._api().get_xray_template()
        template = copy.deepcopy(original_template)
        outbounds = template.get("outbounds")
        if not isinstance(outbounds, list):
            raise HelperError("validation_failed")
        for group in layout:
            group_id = group["group_id"]
            if group_id not in selected and group_id not in existing_listeners:
                continue
            tag = f"sota-{group_id}-xray"
            matches = [
                outbound for outbound in outbounds
                if isinstance(outbound, dict) and outbound.get("tag") == tag
            ]
            if len(matches) != 1:
                raise HelperError("validation_failed")
            outbound = matches[0]
            settings = outbound.get("settings")
            servers = settings.get("servers") if isinstance(settings, dict) else None
            if outbound.get("protocol") != "socks" or not isinstance(servers, list) or len(servers) != 1:
                raise HelperError("validation_failed")
            servers[0]["address"] = group["listen"]
            servers[0]["port"] = listeners[group_id] if group_id in selected else group["port"]
        current_inbounds = self._api().list_inbounds()
        template = sync_managed_xray_routes(template, layout, current_inbounds)
        sidecar = None
        if selected:
            inbounds = []
            custom_outbounds = []
            for group_id in sorted(selected):
                entry = selected[group_id]
                inbounds.append({
                    "tag": f"custom-{group_id}-socks-in",
                    "listen": "127.0.0.1",
                    "port": listeners[group_id],
                    "protocol": "socks",
                    "settings": {"auth": "noauth", "udp": False},
                })
                custom_outbounds.append(custom_vless_to_xray(
                    entry["parsed"], f"custom-{group_id}-upstream"
                ))
            sidecar = {
                "log": {"access": "none", "error": "", "loglevel": "warning"},
                "inbounds": inbounds,
                "outbounds": custom_outbounds,
            }
        return {
            "listeners": listeners,
            "template": template,
            "original_template": original_template,
            "test_url": test_url,
            "sidecar": sidecar,
        }

    def _deploy_candidate(
        self,
        candidate: Mapping[str, Any],
        *,
        finalize: Callable[[], Any],
        layout: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        runtime = self._prepare_custom_runtime(layout) if layout is not None else None
        try:
            content = _json_bytes(candidate)
            self.deployment.check_sing_box(content)
            if runtime is not None:
                _test_xray_config(runtime["template"], self.xray_test_runner)
                if runtime["sidecar"] is not None:
                    _test_xray_config(runtime["sidecar"], self.xray_test_runner)
        except HelperError as exc:
            if exc.code == "validation_failed":
                raise
            raise HelperError("validation_failed") from None
        except Exception:
            raise HelperError("validation_failed") from None
        backup = self.backups.create()
        original = self.deployment.read_sing_box()
        original_custom = (
            self.deployment.read_custom_xray()
            if runtime is not None and runtime["sidecar"] is not None else None
        )
        installed = False
        custom_installed = False
        template_updated = False
        try:
            self.deployment.install_sing_box(content)
            installed = True
            if runtime is not None and runtime["sidecar"] is not None:
                self.deployment.install_custom_xray(_json_bytes(runtime["sidecar"]))
                custom_installed = True
                self.deployment.restart(CUSTOM_XRAY_SERVICE)
                self.deployment.verify(CUSTOM_XRAY_SERVICE)
            if runtime is not None:
                template_updated = True
                self._api().update_xray_template(runtime["template"], runtime["test_url"])
            self.deployment.restart(SING_BOX_SERVICE)
            self.deployment.verify(SING_BOX_SERVICE)
            finalize()
            if runtime is not None:
                self.custom_upstreams.save_listeners(runtime["listeners"])
        except Exception:
            try:
                if runtime is not None and template_updated:
                    self._api().update_xray_template(
                        runtime["original_template"], runtime["test_url"]
                    )
                if custom_installed:
                    if original_custom is None:
                        self.deployment.remove_custom_xray()
                    else:
                        self.deployment.install_custom_xray(original_custom)
                    self.deployment.restart(CUSTOM_XRAY_SERVICE)
                    self.deployment.verify(CUSTOM_XRAY_SERVICE)
                if installed:
                    if original is None:
                        self.deployment.remove_sing_box()
                    else:
                        self.deployment.install_sing_box(original)
                    self.deployment.restart(SING_BOX_SERVICE)
                    self.deployment.verify(SING_BOX_SERVICE)
            except Exception:
                pass
            raise HelperError("deployment_failed") from None
        return backup

    def _activate_candidate(
        self,
        target: str,
        expected: str | None,
        *,
        rollback: bool,
    ) -> dict[str, Any]:
        self.latency.targets.validate_generation(target)
        layout = self._layout(target)
        selections = self._selections_for(target)
        candidate = self._render(target, selections, layout=layout)
        invariants = self._invariant_snapshot()
        if rollback:
            finalize = lambda: self.generations.rollback(
                target, expected_active_id=expected
            )
        else:
            finalize = lambda: self.generations.activate(
                target, expected_active_id=expected
            )
        backup = self._deploy_candidate(candidate, finalize=finalize, layout=layout)
        if self._invariant_snapshot() != invariants:
            raise HelperError("internal_error")
        pointer = self._pointer()
        return {
            "active_generation_id": pointer["active"],
            "previous_generation_id": pointer["previous"],
            "backup_id": backup["backup_id"],
            "changed": True,
        }

    def generation_apply(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("generation_id", "expected_active_id"))
        target = _string(params["generation_id"], maximum=128)
        expected = self._assert_active(params["expected_active_id"])
        if target == expected:
            raise HelperError("conflict")
        load_staged_generation(self.generations, target)
        return self._activate_candidate(target, expected, rollback=False)

    def generation_rollback(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("expected_active_id",),
            optional=("generation_id",),
        )
        expected = self._assert_active(params["expected_active_id"])
        pointer = self._pointer()
        target = params.get("generation_id") or pointer["previous"]
        if target is None:
            raise HelperError("not_found")
        target = _string(target, maximum=128)
        if target == expected:
            raise HelperError("conflict")
        load_staged_generation(self.generations, target)
        return self._activate_candidate(target, expected, rollback=True)

    def _read_xray_config(self) -> dict[str, Any]:
        try:
            document = json.loads(self.xray_config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise HelperError("xui_error") from None
        if not isinstance(document, dict):
            raise HelperError("xui_error")
        return document

    def device_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return self.device_lifecycle.list()

    def _require_device_group(self, params: dict[str, Any]) -> str:
        group_id = params.get("group_id")
        active_id = self.generations.active_id()
        if active_id is None or not any(
            group["group_id"] == group_id for group in self._layout(active_id)
        ):
            raise HelperError("not_found")
        return group_id

    def device_provision(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.provision(params)

    def device_start(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.start(params)

    def device_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.stop(params)

    def device_login(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.login(params)

    def device_connect(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.connect(params)

    def device_disconnect(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.disconnect(params)

    def device_check(self, params: dict[str, Any]) -> dict[str, Any]:
        self._require_device_group(params)
        return self.device_lifecycle.check(params)

    def device_set_idle(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("device_id", "auto_stop", "idle_seconds"),
        )
        group_id = params["device_id"]
        active_id = self.generations.active_id()
        if active_id is None or not any(
            group["group_id"] == group_id for group in self._layout(active_id)
        ):
            raise HelperError("not_found")
        return self.device_lifecycle.set_idle(params)

    def device_bind_proxy(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("group_id", "proxy_port", "device_id", "country_id", "confirm"),
        )
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        group_id = _string(params["group_id"], maximum=32)
        device_id = _string(params["device_id"], maximum=128)
        country_id = _string(params["country_id"], maximum=64)
        if (
            managed_group_for_remark(group_id) is None
            or isinstance(params["proxy_port"], bool)
            or params["proxy_port"] != proxy_port_for_group(group_id)
        ):
            raise HelperError("invalid_request")
        active_id = self.generations.active_id()
        if active_id is None:
            raise HelperError("not_found")
        layout = self._layout(active_id)
        group = next((item for item in layout if item["group_id"] == group_id), None)
        if group is None:
            raise HelperError("not_found")
        if not self.device_proxies.connected(device_id):
            raise HelperError("conflict")
        existing = self.device_proxies.binding_for(group_id)
        binding = {
            "device_id": device_id,
            "group_id": group_id,
            "country_id": country_id,
            "listen": "127.0.0.1",
            "proxy_port": params["proxy_port"],
        }
        if existing is not None and existing != binding:
            raise HelperError("conflict")
        try:
            inbounds = self._api().list_inbounds()
            original, test_url = self._api().get_xray_template()
        except Exception:
            raise HelperError("xui_error") from None
        candidate = copy.deepcopy(original)
        outbounds = candidate.get("outbounds")
        if not isinstance(outbounds, list):
            raise HelperError("validation_failed")
        tag = f"sota-{group_id}-xray"
        matches = [
            outbound for outbound in outbounds
            if isinstance(outbound, dict) and outbound.get("tag") == tag
        ]
        if len(matches) != 1:
            raise HelperError("validation_failed")
        settings = matches[0].get("settings")
        servers = settings.get("servers") if isinstance(settings, dict) else None
        if not isinstance(servers, list) or len(servers) != 1:
            raise HelperError("validation_failed")
        servers[0]["address"] = "127.0.0.1"
        servers[0]["port"] = params["proxy_port"]
        sockopt = settings.get("sockopt")
        if sockopt is None:
            sockopt = {}
            settings["sockopt"] = sockopt
        if not isinstance(sockopt, dict):
            raise HelperError("validation_failed")
        sockopt["domainStrategy"] = "UseIPv4"
        candidate = sync_managed_xray_routes(candidate, layout, inbounds)
        if (
            existing == binding
            and not group["auto_select"]
            and group["manual_override"]
            and candidate == original
        ):
            return {
                "binding": binding_dto(binding),
                "changed": False,
                "backup_id": None,
            }
        backup = self.backups.create()
        self._backup_legacy_client_state(backup["backup_id"])
        template_updated = False
        try:
            if candidate != original:
                _test_xray_config(candidate, self.xray_test_runner)
                template_updated = True
                self._api().update_xray_template(candidate, test_url)
                verified, _ = self._api().get_xray_template()
                if verified != candidate:
                    raise HelperError("xui_error")
            updated = copy.deepcopy(layout)
            bound = next(item for item in updated if item["group_id"] == group_id)
            bound["auto_select"] = False
            bound["manual_override"] = True
            self.group_layouts.save(active_id, self._snapshots(active_id), updated)
            self.device_proxies.save(binding)
        except Exception:
            try:
                if template_updated:
                    self._api().update_xray_template(original, test_url)
                self.group_layouts.save(active_id, self._snapshots(active_id), layout)
            except Exception:
                pass
            raise HelperError("xui_error") from None
        return {
            "binding": binding_dto(binding),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _ensure_empty_generation(self) -> str:
        active_id = self.generations.active_id()
        if active_id is not None:
            return active_id
        generation_id = "pool-empty"
        path = self.generations.generations_root / generation_id
        if not path.exists():
            self.generations.stage(
                generation_id,
                [
                    {
                        "schema_version": 1,
                        "group_id": group.group_id,
                        "provider": "pool",
                        "revision": "empty",
                        "countries": [],
                    }
                    for group in GROUPS
                ],
            )
            snapshots = self._snapshots(generation_id)
            self.group_layouts.save(generation_id, snapshots, [])
        self.generations.activate(generation_id)
        return generation_id

    def group_create(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("display_name",),
            optional=("create_device", "country_id"),
        )
        create_device = params.get("create_device", False)
        if not isinstance(create_device, bool):
            raise HelperError("invalid_request")
        active_id = self._ensure_empty_generation()
        snapshots = self._snapshots(active_id)
        layout = self.group_layouts.get(active_id, snapshots)
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        reserved_public = {
            inbound["port"] for inbound in inbounds
            if isinstance(inbound.get("port"), int) and not isinstance(inbound.get("port"), bool)
        }
        reserved_public.update(group["public_port"] for group in layout)
        reserved_loopback = {group["port"] for group in layout}
        reserved_loopback.update({12101, 12102, 12103, 12104, 12105})
        group = self.group_layouts.allocate_group(
            params["display_name"],
            reserved_public_ports=reserved_public,
            reserved_loopback_ports=reserved_loopback,
        )
        if any(
            managed_group_for_remark(inbound.get("remark")) == group["group_id"]
            for inbound in inbounds
        ):
            raise HelperError("conflict")
        try:
            private_key, public_key = generate_reality_keypair(self.xray_key_runner)
        except XuiError:
            raise HelperError("xui_error") from None
        group["reality"] = {
            "private_key": private_key,
            "public_key": public_key,
            "short_id": secrets.token_hex(8),
        }
        desired = empty_managed_inbound(
            group["group_id"],
            group["public_port"],
            private_key=private_key,
            public_key=public_key,
            short_id=group["reality"]["short_id"],
        )
        original_config, test_url = self._api().get_xray_template()
        backup = self.backups.create()
        created_id = None
        template_updated = False
        try:
            self._api().add_inbound(desired)
            updated_inbounds = self._api().list_inbounds()
            matches = [
                inbound for inbound in updated_inbounds
                if managed_group_for_remark(inbound.get("remark")) == group["group_id"]
            ]
            if len(matches) != 1:
                raise HelperError("xui_error")
            actual = matches[0]
            created_id = actual.get("id")
            inbound_tag = actual.get("tag")
            if (
                isinstance(created_id, bool)
                or not isinstance(created_id, int)
                or not isinstance(inbound_tag, str)
                or not inbound_tag
                or not _inbound_matches(desired, actual)
                or self._settings(actual)["clients"] != []
            ):
                raise HelperError("xui_error")
            candidate = merge_new_group_xray(original_config, group, inbound_tag)
            _test_xray_config(candidate, self.xray_test_runner)
            template_updated = True
            self._api().update_xray_template(candidate, test_url)
            verified, _ = self._api().get_xray_template()
            candidate_rules = candidate.get("routing", {}).get("rules")
            verified_rules = verified.get("routing", {}).get("rules")
            if isinstance(candidate_rules, list) and isinstance(verified_rules, list):
                candidate_compare = copy.deepcopy(candidate)
                verified_compare = copy.deepcopy(verified)
                candidate_compare["routing"]["rules"] = [
                    rule for rule in candidate_rules
                    if not isinstance(rule, dict) or rule.get("outboundTag") != "api"
                ]
                verified_compare["routing"]["rules"] = [
                    rule for rule in verified_rules
                    if not isinstance(rule, dict) or rule.get("outboundTag") != "api"
                ]
            else:
                candidate_compare = candidate
                verified_compare = verified
            if verified_compare != candidate_compare:
                raise HelperError("xui_error")
            if self.generations.active_id() != active_id:
                raise HelperError("stale_conflict")
            self.group_layouts.save(active_id, snapshots, [*layout, group])
        except Exception:
            try:
                if template_updated:
                    self._api().update_xray_template(original_config, test_url)
                if created_id is not None:
                    current = next(
                        (item for item in self._api().list_inbounds() if item.get("id") == created_id),
                        None,
                    )
                    if current is not None and self._settings(current)["clients"] == []:
                        self._api().delete_inbound(created_id)
            except Exception:
                pass
            raise HelperError("xui_error") from None
        result = {
            "group": group_dto(group),
            "changed": True,
            "backup_id": backup["backup_id"],
        }
        if create_device:
            result["device"] = self.device_lifecycle.provision({
                "group_id": group["group_id"],
                "country_id": params.get("country_id", group["display_name"]),
            })["device"]
        return result

    def group_update(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("group_id", "node_ids", "expected_active_id"),
            optional=("display_name", "auto_select"),
        )
        group_id = _string(params["group_id"], maximum=32)
        expected = self._assert_active(params["expected_active_id"])
        node_ids = params["node_ids"]
        if (
            not isinstance(node_ids, list)
            or any(not isinstance(node_id, str) for node_id in node_ids)
            or len(node_ids) != len(set(node_ids))
        ):
            raise HelperError("invalid_request")
        snapshots = self._snapshots(expected)
        nodes = self._nodes(expected)
        if any(node_id not in nodes for node_id in node_ids):
            raise HelperError("invalid_request")
        layout = self.group_layouts.get(expected, snapshots)
        quarantine = self.group_layouts.quarantine(expected, snapshots)
        if not any(group["group_id"] == group_id for group in layout):
            raise HelperError("not_found")
        updated = copy.deepcopy(layout)
        for group in updated:
            if group["group_id"] == group_id:
                if "display_name" in params:
                    group["display_name"] = _string(params["display_name"], maximum=128)
                group["node_ids"] = sorted(node_ids)
                if group["selected_node_id"] not in group["node_ids"]:
                    enabled_members = [
                        node_id for node_id in group["node_ids"]
                        if quarantine.get(node_id, {}).get("enabled", True)
                    ]
                    group["selected_node_id"] = (
                        min(enabled_members) if enabled_members
                        else (min(group["node_ids"]) if group["node_ids"] else None)
                    )
                    group["bad_streak"] = 0
                if "auto_select" in params:
                    group["auto_select"] = _boolean(params["auto_select"])
                    group["manual_override"] = False
                    group["bad_streak"] = 0
            elif set(group["node_ids"]).intersection(node_ids):
                raise HelperError("invalid_request")
        binding = self.device_proxies.binding_for(group_id)
        if binding is not None:
            bound = next(group for group in updated if group["group_id"] == group_id)
            bound["auto_select"] = False
            bound["manual_override"] = True
        current = next(group for group in layout if group["group_id"] == group_id)
        changed = next(group for group in updated if group["group_id"] == group_id)
        if current == changed:
            return {
                "group": group_dto(changed),
                "unassigned_node_ids": unassigned_nodes(layout, nodes),
                "changed": False,
                "backup_id": None,
            }
        candidate = self._render(expected, layout=updated)
        invariants = self._invariant_snapshot()
        backup = self._deploy_candidate(
            candidate,
            finalize=lambda: self.group_layouts.save(expected, snapshots, updated),
            layout=updated,
        )
        if self._invariant_snapshot() != invariants:
            raise HelperError("internal_error")
        return {
            "group": group_dto(changed),
            "unassigned_node_ids": unassigned_nodes(updated, nodes),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def group_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("group_id", "expected_active_id", "confirm"),
        )
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        group_id = _string(params["group_id"], maximum=32)
        if not re.fullmatch(r"group-[1-9][0-9]*", group_id):
            raise HelperError("invalid_request")
        expected = self._assert_active(params["expected_active_id"])
        snapshots = self._snapshots(expected)
        nodes = self._nodes(expected)
        layout = self.group_layouts.get(expected, snapshots)
        group = next((item for item in layout if item["group_id"] == group_id), None)
        if group is None:
            raise HelperError("not_found")
        updated = [item for item in copy.deepcopy(layout) if item["group_id"] != group_id]
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        matches = [
            inbound for inbound in inbounds
            if managed_group_for_remark(inbound.get("remark")) == group_id
        ]
        if len(matches) > 1:
            raise HelperError("xui_error")
        original_config, test_url = self._api().get_xray_template()
        candidate_xray = remove_group_xray(original_config, group_id)
        deleted_inbound = None
        template_updated = False
        try:
            _test_xray_config(candidate_xray, self.xray_test_runner)
            template_updated = True
            self._api().update_xray_template(candidate_xray, test_url)
            verified, _ = self._api().get_xray_template()
            candidate_rules = candidate_xray.get("routing", {}).get("rules")
            verified_rules = verified.get("routing", {}).get("rules")
            if isinstance(candidate_rules, list) and isinstance(verified_rules, list):
                candidate_compare = copy.deepcopy(candidate_xray)
                verified_compare = copy.deepcopy(verified)
                candidate_compare["routing"]["rules"] = [
                    rule for rule in candidate_rules
                    if not isinstance(rule, dict) or rule.get("outboundTag") != "api"
                ]
                verified_compare["routing"]["rules"] = [
                    rule for rule in verified_rules
                    if not isinstance(rule, dict) or rule.get("outboundTag") != "api"
                ]
            else:
                candidate_compare = candidate_xray
                verified_compare = verified
            if verified_compare != candidate_compare:
                raise HelperError("xui_error")
            if matches:
                inbound_id = matches[0].get("id")
                if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
                    raise HelperError("xui_error")
                deleted_inbound = copy.deepcopy(matches[0])
                self._api().delete_inbound(inbound_id)
                remaining = [
                    inbound for inbound in self._api().list_inbounds()
                    if managed_group_for_remark(inbound.get("remark")) == group_id
                ]
                if remaining:
                    raise HelperError("xui_error")
            if self.generations.active_id() != expected:
                raise HelperError("stale_conflict")
            candidate = self._render(expected, layout=updated)
            invariants = self._invariant_snapshot()
            deployed = self._deploy_candidate(
                candidate,
                finalize=lambda: self.group_layouts.save(expected, snapshots, updated),
                layout=updated,
            )
            if self._invariant_snapshot() != invariants:
                raise HelperError("internal_error")
        except Exception:
            try:
                if template_updated:
                    self._api().update_xray_template(original_config, test_url)
                if deleted_inbound is not None:
                    restored = [
                        inbound for inbound in self._api().list_inbounds()
                        if managed_group_for_remark(inbound.get("remark")) == group_id
                    ]
                    if not restored:
                        desired = {
                            key: copy.deepcopy(value)
                            for key, value in deleted_inbound.items()
                            if key not in {"id", "tag"}
                        }
                        self._api().add_inbound(desired)
                        restored = [
                            inbound for inbound in self._api().list_inbounds()
                            if managed_group_for_remark(inbound.get("remark")) == group_id
                        ]
                    expected_inbound = {
                        key: value for key, value in deleted_inbound.items()
                        if key not in {"id", "tag"}
                    }
                    if len(restored) != 1 or not _inbound_matches(
                        expected_inbound, restored[0]
                    ):
                        raise HelperError("xui_error")
            except Exception:
                pass
            raise HelperError("xui_error") from None
        binding = self.device_proxies.binding_for(group_id)
        if binding is not None:
            self.device_proxies.remove(group_id)
        device = None
        if (self.device_lifecycle.state_root / group_id).exists():
            device = self.device_lifecycle.delete({
                "group_id": group_id,
                "confirm": True,
            })
        return {
            "group_id": group_id,
            "unassigned_node_ids": unassigned_nodes(updated, nodes),
            "changed": True,
            "backup_id": deployed["backup_id"],
            "device": device,
        }

    def group_auto_enable_all(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("expected_active_id",))
        expected = self._assert_active(params["expected_active_id"])
        snapshots = self._snapshots(expected)
        layout = self.group_layouts.get(expected, snapshots)
        bound_group_ids = {binding["group_id"] for binding in self.device_proxies.all()}
        if all(
            (
                not group["auto_select"] and group["manual_override"]
                if group["group_id"] in bound_group_ids
                else group["auto_select"] and not group["manual_override"]
            )
            for group in layout
        ):
            return {
                "active_generation_id": expected,
                "group_ids": [group["group_id"] for group in layout],
                "changed": False,
                "backup_id": None,
            }
        updated = copy.deepcopy(layout)
        for group in updated:
            if group["group_id"] in bound_group_ids:
                group["auto_select"] = False
                group["manual_override"] = True
            else:
                group["auto_select"] = True
                group["manual_override"] = False
        backup = self.backups.create()
        self.group_layouts.save(expected, snapshots, updated)
        return {
            "active_generation_id": expected,
            "group_ids": [group["group_id"] for group in updated],
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _auto_evaluate(self, generation_id: str) -> dict[str, Any]:
        snapshots = self._snapshots(generation_id)
        layout = self.group_layouts.get(generation_id, snapshots)
        quarantine = self.group_layouts.quarantine(generation_id, snapshots)
        cached = self.latency.catalog(generation_id)
        layout_for_auto = copy.deepcopy(layout)
        bound_group_ids = {
            binding["group_id"] for binding in self.device_proxies.all()
        }
        for bound in layout_for_auto:
            if bound["group_id"] in bound_group_ids:
                bound["auto_select"] = False
                bound["manual_override"] = True
        now_seconds = self.latency.clock()
        now = datetime.fromtimestamp(now_seconds, timezone.utc).isoformat().replace("+00:00", "Z")
        updated, switches = evaluate_auto(
            layout_for_auto,
            cached,
            now=now,
            now_seconds=now_seconds,
            quarantine=quarantine,
        )
        updated_quarantine = evaluate_quarantine(
            updated, cached, quarantine, now=now
        )
        quarantined = [
            node_id for node_id in updated_quarantine
            if quarantine[node_id]["enabled"] and not updated_quarantine[node_id]["enabled"]
        ]
        recovered = [
            node_id for node_id in updated_quarantine
            if not quarantine[node_id]["enabled"] and updated_quarantine[node_id]["enabled"]
        ]
        if updated == layout and updated_quarantine == quarantine:
            return {
                "switches": [], "quarantined": [], "recovered": [],
                "changed": False, "backup_id": None,
            }
        routing_changed = bool(switches or quarantined or recovered)

        def finalize() -> None:
            self.group_layouts.save(
                generation_id,
                snapshots,
                updated,
                quarantine=updated_quarantine,
            )

        if not routing_changed:
            finalize()
            return {
                "switches": switches, "quarantined": quarantined, "recovered": recovered,
                "changed": True, "backup_id": None,
            }
        candidate = self._render(
            generation_id, layout=updated, quarantine=updated_quarantine
        )
        invariants = self._invariant_snapshot()
        backup = self._deploy_candidate(candidate, finalize=finalize, layout=updated)
        if self._invariant_snapshot() != invariants:
            raise HelperError("internal_error")
        return {
            "switches": switches,
            "quarantined": quarantined,
            "recovered": recovered,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def selection_set(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("group_id", "country_id", "node_id", "expected_active_id"),
        )
        group_id = _string(params["group_id"], maximum=16)
        country_id = _string(params["country_id"], maximum=2)
        node_id = _string(params["node_id"], maximum=1024)
        expected = self._assert_active(params["expected_active_id"])
        nodes = self._nodes(expected)
        layout = self._layout(expected)
        group = next((item for item in layout if item["group_id"] == group_id), None)
        if (
            group is None
            or node_id not in nodes
            or node_id not in group["node_ids"]
            or nodes[node_id]["country_id"] != country_id
        ):
            raise HelperError("invalid_request")
        binding = self.device_proxies.binding_for(group_id)
        if binding is not None:
            raise HelperError("conflict")
        if not self._quarantine(expected)[node_id]["enabled"]:
            raise HelperError("conflict")
        if (
            group["selected_node_id"] == node_id
            and not group["auto_select"]
            and group["manual_override"]
        ):
            return {
                "generation_id": expected,
                "group_id": group_id,
                "country_id": country_id,
                "node_id": node_id,
                "changed": False,
                "backup_id": None,
            }
        updated = copy.deepcopy(layout)
        updated_group = next(item for item in updated if item["group_id"] == group_id)
        updated_group["selected_node_id"] = node_id
        updated_group["auto_select"] = False
        updated_group["manual_override"] = True
        updated_group["bad_streak"] = 0
        candidate = self._render(expected, layout=updated)
        invariants = self._invariant_snapshot()
        selections = self.selections.load()
        selections[expected] = self._selections_for(expected)
        selections[expected][group_id] = {"country_id": country_id, "node_id": node_id}

        def finalize() -> None:
            self.group_layouts.save(expected, self._snapshots(expected), updated)
            self.selections.save(selections)

        backup = self._deploy_candidate(candidate, finalize=finalize, layout=updated)
        if self._invariant_snapshot() != invariants:
            raise HelperError("internal_error")
        return {
            "generation_id": expected,
            "group_id": group_id,
            "country_id": country_id,
            "node_id": node_id,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    @staticmethod
    def _settings(inbound: Mapping[str, Any]) -> dict[str, Any]:
        value = inbound.get("settings")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                raise HelperError("xui_error") from None
        if not isinstance(value, dict) or not isinstance(value.get("clients"), list):
            raise HelperError("xui_error")
        return value

    @staticmethod
    def _client_dto(
        client_id: str,
        group_id: str,
        inbound: Mapping[str, Any],
        client: Mapping[str, Any],
    ) -> dict[str, Any]:
        def number(key: str) -> int:
            value = client.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0
            return int(value)

        return {
            "client_id": client_id,
            "email": client.get("email"),
            "group_id": group_id,
            "enabled": client.get("enable", True) is True,
            "traffic": {
                "up": number("up"),
                "down": number("down"),
                "total": number("total") or number("totalGB"),
                "limit_ip": number("limitIp"),
            },
            "expiry_time": number("expiryTime"),
            "inbound": {
                "remark": inbound.get("remark"),
                "port": inbound.get("port"),
                "protocol": inbound.get("protocol"),
            },
        }

    def _client_records(self) -> list[dict[str, Any]]:
        try:
            inbounds = self._api().list_inbounds()
            core_states = self.xui_state.load()
            additional_states = self.additional_state.load()
        except HelperError:
            raise
        except Exception as exc:
            LOGGER.warning("client records read failed with %s", type(exc).__name__)
            raise HelperError("xui_error") from None
        core_by_identity = {
            (state.group_id, state.client_uuid, state.sub_id): group_id
            for group_id, state in core_states.items()
        }
        additional_by_identity = {}
        for (_, email), state in additional_states.items():
            identity = (state.client_uuid, state.sub_id)
            if identity in additional_by_identity:
                raise HelperError("xui_error")
            additional_by_identity[identity] = state
        records: dict[str, dict[str, Any]] = {}
        for inbound in inbounds:
            remark = inbound.get("remark")
            if not isinstance(remark, str):
                continue
            group_id = managed_group_for_remark(remark)
            if group_id is None:
                continue
            for client in self._settings(inbound)["clients"]:
                if not isinstance(client, dict):
                    raise HelperError("xui_error")
                identity = (group_id, client.get("id"), client.get("subId"))
                if identity in core_by_identity:
                    client_id = f"core:{group_id}"
                    records[client_id] = {
                        "dto": self._client_dto(client_id, group_id, inbound, client),
                        "inbound": inbound,
                        "client": client,
                        "core": True,
                    }
                    continue
                additional = additional_by_identity.get(
                    (client.get("id"), client.get("subId"))
                )
                if additional is None or client.get("email") != additional.email:
                    raise HelperError("xui_error")
                client_id = f"additional:{additional.group_id}:{additional.email}"
                if client_id not in records:
                    records[client_id] = {
                        "dto": {
                            **self._client_dto(
                                client_id, additional.group_id, inbound, client
                            ),
                            "group_ids": [],
                        },
                        "inbound": inbound,
                        "client": client,
                        "core": False,
                    }
                record = records[client_id]
                if group_id in record["dto"]["group_ids"]:
                    raise HelperError("xui_error")
                record["dto"]["group_ids"].append(group_id)
                if group_id == additional.group_id:
                    record["inbound"] = inbound
                    record["client"] = client
        result = []
        for client_id, record in records.items():
            if not record["core"]:
                primary = record["dto"]["group_id"]
                record["dto"]["group_ids"] = [
                    primary,
                    *sorted(set(record["dto"]["group_ids"]) - {primary}),
                ]
                record["dto"].update(self._client_dto(
                    client_id,
                    primary,
                    record["inbound"],
                    record["client"],
                ) | {"group_ids": record["dto"]["group_ids"]})
            result.append(record)
        return result

    def client_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return {"clients": [record["dto"] for record in self._client_records()]}

    def client_create(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("group_id", "email"))
        group_id = _string(params["group_id"], maximum=16)
        email = _string(params["email"], maximum=64)
        if group_id not in GROUP_BY_ID or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email
        ):
            raise HelperError("invalid_request")
        try:
            inbounds = self._api().list_inbounds()
            for inbound in inbounds:
                if inbound.get("settings") is None:
                    continue
                for client in self._settings(inbound)["clients"]:
                    if isinstance(client, dict) and client.get("email") == email:
                        raise HelperError("conflict")
            if any(key[1] == email for key in self.additional_state.load()):
                raise HelperError("conflict")
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        backup = self.backups.create()
        try:
            state, created = ensure_additional_client(
                self._api(), self.additional_state, self._connection(), group_id, email
            )
            if not created:
                raise HelperError("conflict")
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        client_id = f"additional:{group_id}:{email}"
        record = next(
            (item for item in self._client_records() if item["dto"]["client_id"] == client_id),
            None,
        )
        if record is None:
            raise HelperError("xui_error")
        return {
            "client": record["dto"],
            "created": True,
            "backup_id": backup["backup_id"],
        }

    def _find_client(self, client_id: Any) -> dict[str, Any]:
        client_id = _string(client_id, maximum=128)
        if not _CLIENT_ID.fullmatch(client_id):
            raise HelperError("invalid_request")
        record = next(
            (item for item in self._client_records() if item["dto"]["client_id"] == client_id),
            None,
        )
        if record is None:
            raise HelperError("not_found")
        return record

    def client_set_enabled(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("client_id", "enabled"))
        enabled = _boolean(params["enabled"])
        record = self._find_client(params["client_id"])
        if len(record["dto"].get("group_ids", [])) > 1:
            raise HelperError("conflict")
        if record["core"]:
            if not enabled:
                raise HelperError("core_protected")
            return {"client": record["dto"], "changed": False, "backup_id": None}
        if record["client"].get("enable", True) is enabled:
            return {"client": record["dto"], "changed": False, "backup_id": None}
        inbound = record["inbound"]
        inbound_id = inbound.get("id")
        if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
            raise HelperError("xui_error")
        candidate = copy.deepcopy(record["client"])
        candidate["enable"] = enabled
        backup = self.backups.create()
        try:
            self._api().update_client(inbound_id, candidate)
            updated = next(
                item for item in self._api().list_inbounds()
                if item.get("id") == inbound_id
            )
            clients = self._settings(updated)["clients"]
            actual = next(
                (item for item in clients if item.get("email") == candidate["email"]), None
            )
            others_before = [
                item for item in self._settings(inbound)["clients"]
                if item.get("email") != candidate["email"]
            ]
            others_after = [
                item for item in clients if item.get("email") != candidate["email"]
            ]
            if actual != candidate or others_after != others_before:
                raise HelperError("xui_error")
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        refreshed = self._find_client(record["dto"]["client_id"])
        return {
            "client": refreshed["dto"],
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _additional_public_parameters(
        self, group_id: str, inbounds: list[dict[str, Any]]
    ) -> dict[str, Any]:
        active_id = self.generations.active_id()
        if active_id is None:
            raise HelperError("xui_error")
        group = next(
            (item for item in self._layout(active_id) if item["group_id"] == group_id),
            None,
        )
        inbound = next(
            (
                item for item in inbounds
                if managed_group_for_remark(item.get("remark")) == group_id
            ),
            None,
        )
        if group is None or inbound is None:
            raise HelperError("xui_error")
        reality = group.get("reality")
        if isinstance(reality, dict):
            public_key = reality["public_key"]
            short_id = reality["short_id"]
        else:
            state = self.xui_state.load().get(group_id)
            if state is None:
                raise HelperError("xui_error")
            public_key = state.public_key
            short_id = state.short_id
        stream = inbound.get("streamSettings")
        if isinstance(stream, str):
            try:
                stream = json.loads(stream)
            except json.JSONDecodeError:
                raise HelperError("xui_error") from None
        settings = stream.get("realitySettings") if isinstance(stream, dict) else None
        if not isinstance(settings, dict):
            raise HelperError("xui_error")
        server_names = settings.get("serverNames")
        sni = server_names[0] if isinstance(server_names, list) and server_names else None
        nested = settings.get("settings")
        if not sni and isinstance(nested, dict):
            sni = nested.get("serverName")
        if (
            not isinstance(inbound.get("port"), int)
            or not isinstance(sni, str)
            or not sni
            or short_id not in settings.get("shortIds", [])
            or (
                isinstance(nested, dict)
                and nested.get("publicKey") not in {None, public_key}
            )
        ):
            raise HelperError("xui_error")
        connection = self._connection()
        domains = set()
        for prefix in (connection.raw_subscription_prefix, connection.json_subscription_prefix):
            parsed = urllib.parse.urlsplit(prefix)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.port != connection.subscription_port
            ):
                raise HelperError("xui_error")
            domains.add(parsed.hostname)
        if len(domains) != 1:
            raise HelperError("xui_error")
        return {
            "domain": next(iter(domains)),
            "subscription_port": connection.subscription_port,
            "vless_port": inbound["port"],
            "public_key": public_key,
            "short_id": short_id,
            "sni": sni,
        }

    def _write_additional_subscriptions(self) -> None:
        states = self.additional_state.load()
        document = _additional_subscription_document(states, self._connection())
        try:
            inbounds = self._api().list_inbounds()
            for entry in document["subscriptions"]:
                try:
                    entry["public"] = self._additional_public_parameters(
                        entry["group_id"], inbounds
                    )
                except HelperError:
                    continue
        except HelperError:
            pass
        _atomic_write(
            self.additional_state.root / "additional-subscriptions.json",
            _json_bytes(document),
        )

    def client_sync_additional_attachments(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("email", "group_ids", "confirm"),
        )
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        email = _string(params["email"], maximum=64)
        requested = params["group_ids"]
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email)
            or not isinstance(requested, list)
            or not requested
            or any(
                not isinstance(group_id, str)
                or managed_group_for_remark(group_id) is None
                for group_id in requested
            )
            or len(requested) != len(set(requested))
        ):
            raise HelperError("invalid_request")
        states = self.additional_state.load()
        matching = [state for (_, state_email), state in states.items() if state_email == email]
        if len(matching) != 1:
            raise HelperError("not_found")
        additional = matching[0]
        primary = additional.group_id
        if primary not in requested:
            raise HelperError("invalid_request")
        normalized = (
            primary,
            *sorted(set(requested) - {primary}),
        )
        if additional.group_ids == normalized:
            return {
                "email": email,
                "group_id": primary,
                "group_ids": list(normalized),
                "changed": False,
                "backup_id": None,
            }
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        actual_groups = set()
        for inbound in inbounds:
            group_id = managed_group_for_remark(inbound.get("remark"))
            if group_id is None or inbound.get("settings") is None:
                continue
            matches = [
                client for client in self._settings(inbound)["clients"]
                if isinstance(client, dict) and client.get("email") == email
            ]
            if len(matches) > 1:
                raise HelperError("conflict")
            for client in matches:
                if (
                    client.get("id") != additional.client_uuid
                    or client.get("subId") != additional.sub_id
                ):
                    raise HelperError("conflict")
                actual_groups.add(group_id)
        if actual_groups != set(normalized):
            raise HelperError("conflict")
        backup = self.backups.create()
        self._backup_legacy_client_state(backup["backup_id"])
        updated = replace(additional, group_ids=normalized)
        key = (additional.group_id, additional.email)
        states[key] = updated
        self.additional_state.save(states)
        return {
            "email": email,
            "group_id": primary,
            "group_ids": list(normalized),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_move_additional_to_group(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("email", "target_group_id", "confirm"),
        )
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        email = _string(params["email"], maximum=64)
        target_group_id = _string(params["target_group_id"], maximum=32)
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email)
            or managed_group_for_remark(target_group_id) is None
        ):
            raise HelperError("invalid_request")
        states = self.additional_state.load()
        matching_states = [
            state for (_, state_email), state in states.items() if state_email == email
        ]
        if len(matching_states) != 1:
            raise HelperError("not_found")
        additional = matching_states[0]
        active_id = self.generations.active_id()
        if active_id is None or not any(
            group["group_id"] == target_group_id for group in self._layout(active_id)
        ):
            raise HelperError("not_found")
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        target_inbounds = [
            inbound for inbound in inbounds
            if managed_group_for_remark(inbound.get("remark")) == target_group_id
        ]
        if len(target_inbounds) != 1:
            raise HelperError("xui_error")
        target_inbound = target_inbounds[0]
        target_id = target_inbound.get("id")
        if isinstance(target_id, bool) or not isinstance(target_id, int):
            raise HelperError("xui_error")
        self._additional_public_parameters(target_group_id, inbounds)
        occurrences = []
        for inbound in inbounds:
            group_id = managed_group_for_remark(inbound.get("remark"))
            if group_id is None or inbound.get("settings") is None:
                continue
            clients = [
                client for client in self._settings(inbound)["clients"]
                if isinstance(client, dict) and client.get("email") == email
            ]
            if len(clients) > 1:
                raise HelperError("xui_error")
            for client in clients:
                occurrences.append((group_id, inbound, client))
        identities = {
            (client.get("id"), client.get("subId"))
            for _, _, client in occurrences
        }
        if identities != {(additional.client_uuid, additional.sub_id)} and occurrences:
            raise HelperError("xui_error")
        target_occurrences = [item for item in occurrences if item[0] == target_group_id]
        source_occurrences = [item for item in occurrences if item[0] != target_group_id]
        target_present = bool(target_occurrences)
        already_final = (
            additional.group_id == target_group_id
            and target_present
            and not source_occurrences
        )
        if already_final:
            return {
                "email": email,
                "target_group_id": target_group_id,
                "added_to_target": False,
                "removed_from": [],
                "changed": False,
                "backup_id": None,
            }
        preserved = json.dumps([
            {"inbound_id": inbound.get("id"), "client": client}
            for inbound in inbounds if inbound.get("settings") is not None
            for client in self._settings(inbound)["clients"]
            if not isinstance(client, dict) or client.get("email") != email
        ], sort_keys=True)
        backup = self.backups.create()
        self._backup_legacy_client_state(backup["backup_id"])
        removed_from = []
        source_ids = []
        for _, inbound, _ in source_occurrences:
            inbound_id = inbound.get("id")
            if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
                raise HelperError("xui_error")
            source_ids.append(inbound_id)
        try:
            if not target_present:
                self._api().attach_client(email, target_id)
            after_attach = self._api().list_inbounds()
            target = next(item for item in after_attach if item.get("id") == target_id)
            target_clients = [
                client for client in self._settings(target)["clients"]
                if isinstance(client, dict) and client.get("email") == email
            ]
            if (
                len(target_clients) != 1
                or target_clients[0].get("id") != additional.client_uuid
                or target_clients[0].get("subId") != additional.sub_id
            ):
                raise HelperError("xui_error")
            if source_ids:
                self._api().detach_client(email, source_ids)
            final_inbounds = self._api().list_inbounds()
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        final_occurrences = [
            (managed_group_for_remark(inbound.get("remark")), inbound, client)
            for inbound in final_inbounds if inbound.get("settings") is not None
            for client in self._settings(inbound)["clients"]
            if isinstance(client, dict) and client.get("email") == email
        ]
        if len(final_occurrences) != 1 or final_occurrences[0][0] != target_group_id:
            raise HelperError("xui_error")
        removed_from = [
            managed_group_for_remark(inbound.get("remark"))
            for _, inbound, _ in source_occurrences
        ]
        final_preserved = json.dumps([
            {"inbound_id": inbound.get("id"), "client": client}
            for inbound in final_inbounds if inbound.get("settings") is not None
            for client in self._settings(inbound)["clients"]
            if not isinstance(client, dict) or client.get("email") != email
        ], sort_keys=True)
        if final_preserved != preserved:
            raise HelperError("xui_error")
        updated_states = {
            key: state for key, state in states.items() if key[1] != email
        }
        updated_states[(target_group_id, email)] = AdditionalClientState(
            group_id=target_group_id,
            email=email,
            client_uuid=additional.client_uuid,
            sub_id=additional.sub_id,
        )
        self.additional_state.save(updated_states)
        self._write_additional_subscriptions()
        return {
            "email": email,
            "target_group_id": target_group_id,
            "added_to_target": not target_present,
            "removed_from": removed_from,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def client_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("client_id",))
        record = self._find_client(params["client_id"])
        if len(record["dto"].get("group_ids", [])) > 1:
            raise HelperError("conflict")
        if record["core"]:
            raise HelperError("core_protected")
        dto = record["dto"]
        email = dto["email"]
        group_id = dto["group_id"]
        backup = self.backups.create()
        try:
            self._api().delete_client(email)
            remaining = self._api().list_inbounds()
            if any(
                isinstance(client, dict) and client.get("email") == email
                for inbound in remaining
                for client in self._settings(inbound)["clients"]
            ):
                raise HelperError("xui_error")
            states = self.additional_state.load()
            if (group_id, email) not in states:
                raise HelperError("xui_error")
            del states[(group_id, email)]
            self.additional_state.save(states)
            self._write_additional_subscriptions()
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        return {
            "client_id": dto["client_id"],
            "deleted": True,
            "backup_id": backup["backup_id"],
        }

    def inbound_sync_dynamic_routes(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("expected_active_id",))
        expected = self._assert_active(params["expected_active_id"])
        layout = self._layout(expected)
        try:
            inbounds = self._api().list_inbounds()
            original, test_url = self._api().get_xray_template()
            candidate = sync_managed_xray_routes(original, layout, inbounds)
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        if candidate == original:
            return {"synced": [], "changed": False, "backup_id": None}
        backup = self.backups.create()
        try:
            _test_xray_config(candidate, self.xray_test_runner)
            self._api().update_xray_template(candidate, test_url)
            verified, _ = self._api().get_xray_template()
            if sorted((tuple(rule.get("inboundTag", [])), rule.get("outboundTag")) for rule in verified.get("routing", {}).get("rules", [])) != sorted((tuple(rule.get("inboundTag", [])), rule.get("outboundTag")) for rule in candidate.get("routing", {}).get("rules", [])):
                raise HelperError("xui_error")
        except Exception:
            try:
                self._api().update_xray_template(original, test_url)
            except Exception:
                pass
            raise HelperError("xui_error") from None
        synced = [
            group["group_id"] for group in layout
            if any(
                managed_group_for_remark(inbound.get("remark")) == group["group_id"]
                for inbound in inbounds
            )
        ]
        return {
            "synced": synced,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def inbound_set_sni(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(
            params,
            required=("group_id", "sni", "expected_active_id"),
        )
        group_id = _string(params["group_id"], maximum=32)
        expected = self._assert_active(params["expected_active_id"])
        value = params["sni"]
        if not isinstance(value, str) or value != value.strip():
            raise HelperError("invalid_request")
        try:
            ipaddress.ip_address(value)
        except ValueError:
            pass
        else:
            raise HelperError("invalid_request")
        try:
            sni = value.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise HelperError("invalid_request") from None
        if sanitized_endpoint_host(sni) != sni:
            raise HelperError("invalid_request")
        snapshots = self._snapshots(expected)
        layout = self.group_layouts.get(expected, snapshots)
        group = next((item for item in layout if item["group_id"] == group_id), None)
        if group is None:
            raise HelperError("not_found")
        inbounds = self._api().list_inbounds()
        matches = [
            inbound for inbound in inbounds
            if managed_group_for_remark(inbound.get("remark")) == group_id
        ]
        if len(matches) != 1:
            raise HelperError("xui_error")
        actual = matches[0]
        inbound_id = actual.get("id")
        if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
            raise HelperError("xui_error")
        stream = actual.get("streamSettings")
        if isinstance(stream, str):
            try:
                stream = json.loads(stream)
            except json.JSONDecodeError:
                raise HelperError("xui_error") from None
        if not isinstance(stream, dict):
            raise HelperError("xui_error")
        reality = stream.get("realitySettings")
        if not isinstance(reality, dict):
            raise HelperError("xui_error")
        candidate = copy.deepcopy(actual)
        candidate_stream = candidate["streamSettings"] = copy.deepcopy(stream)
        candidate_reality = candidate_stream["realitySettings"] = copy.deepcopy(reality)
        candidate_reality["serverNames"] = [sni]
        candidate_reality["dest"] = f"{sni}:443"
        candidate_reality["target"] = f"{sni}:443"
        backup = self.backups.create()
        self._backup_legacy_client_state(backup["backup_id"])
        try:
            self._api().update_inbound(inbound_id, candidate)
            updated_inbounds = self._api().list_inbounds()
            updated = next(
                (item for item in updated_inbounds if item.get("id") == inbound_id),
                None,
            )
            if updated is None or not _inbound_matches(candidate, updated):
                raise HelperError("xui_error")
            if self._settings(updated)["clients"] != self._settings(actual)["clients"]:
                raise HelperError("xui_error")
            updated_layout = copy.deepcopy(layout)
            updated_group = next(item for item in updated_layout if item["group_id"] == group_id)
            updated_group["sni"] = sni
            self.group_layouts.save(expected, snapshots, updated_layout)
        except Exception:
            try:
                self._api().update_inbound(inbound_id, copy.deepcopy(actual))
            except Exception:
                pass
            raise HelperError("xui_error") from None
        return {
            "group": group_dto(next(
                item for item in updated_layout if item["group_id"] == group_id
            )),
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def inbound_rename_display(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        by_group: dict[str, list[dict[str, Any]]] = {}
        for inbound in inbounds:
            group_id = managed_group_for_remark(inbound.get("remark"))
            if group_id in GROUP_BY_ID:
                by_group.setdefault(group_id, []).append(inbound)
        if set(by_group) != set(GROUP_BY_ID) or any(
            len(items) != 1 for items in by_group.values()
        ):
            raise HelperError("xui_error")
        updates = []
        already_new = []
        for group in GROUPS:
            inbound = by_group[group.group_id][0]
            if inbound.get("remark") == group.group_id:
                already_new.append(group.group_id)
                continue
            if inbound.get("remark") != legacy_managed_remark(group.group_id):
                raise HelperError("xui_error")
            inbound_id = inbound.get("id")
            if isinstance(inbound_id, bool) or not isinstance(inbound_id, int):
                raise HelperError("xui_error")
            candidate = copy.deepcopy(inbound)
            candidate["remark"] = group.group_id
            updates.append((group.group_id, inbound_id, candidate))
        if not updates:
            return {
                "renamed": [],
                "already_new": already_new,
                "changed": False,
                "backup_id": None,
            }
        backup = self.backups.create()
        try:
            for _, inbound_id, candidate in updates:
                self._api().update_inbound(inbound_id, candidate)
            remaining = self._api().list_inbounds()
            actual_by_id = {
                inbound.get("id"): inbound for inbound in remaining
            }
            for _, inbound_id, candidate in updates:
                if actual_by_id.get(inbound_id) != candidate:
                    raise HelperError("xui_error")
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        return {
            "renamed": [group_id for group_id, _, _ in updates],
            "already_new": already_new,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _backup_legacy_client_state(self, backup_id: str) -> None:
        directory = self.backups.root / backup_id
        paths = (
            self.xui_state.path,
            self.xui_state.root / "subscriptions.json",
            self.additional_state.path,
            self.additional_state.root / "additional-subscriptions.json",
            self.group_layouts.path,
            self.custom_upstreams.path,
        )
        for source in paths:
            if source.exists():
                _atomic_write(directory / f"state-{source.name}", source.read_bytes())

    def client_remove_legacy_core(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("confirm",))
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        states = self.xui_state.load()
        if set(states) != set(GROUP_BY_ID):
            raise HelperError("xui_error")
        try:
            inbounds = self._api().list_inbounds()
        except Exception:
            raise HelperError("xui_error") from None
        core_emails = {
            group_id: f"{legacy_managed_remark(group_id)}-client"
            for group_id in GROUP_BY_ID
        }
        present = set()
        for group in GROUPS:
            group_id = group.group_id
            matches = [
                inbound for inbound in inbounds
                if managed_group_for_remark(inbound.get("remark")) == group_id
            ]
            if len(matches) != 1:
                raise HelperError("xui_error")
            clients = self._settings(matches[0])["clients"]
            core = [
                client for client in clients
                if isinstance(client, dict) and client.get("email") == core_emails[group_id]
            ]
            if len(core) > 1:
                raise HelperError("xui_error")
            global_matches = [
                client for inbound in inbounds if inbound.get("settings") is not None
                for client in self._settings(inbound)["clients"]
                if isinstance(client, dict) and client.get("email") == core_emails[group_id]
            ]
            if len(global_matches) != len(core):
                raise HelperError("xui_error")
            if core:
                present.add(group_id)
        removed = sorted(present)
        already_absent = [group.group_id for group in GROUPS if group.group_id not in present]
        legacy_subscription_active = any(
            client_id.startswith("core:") for client_id in self._subscriptions()
        )
        changed = bool(present) or any(
            not state.client_removed for state in states.values()
        ) or legacy_subscription_active
        if not changed:
            return {
                "removed": [],
                "already_absent": already_absent,
                "changed": False,
                "backup_id": None,
            }
        preserved_clients = json.dumps([
            {
                "inbound_id": inbound.get("id"),
                "client": client,
            }
            for inbound in inbounds if inbound.get("settings") is not None
            for client in self._settings(inbound)["clients"]
            if not isinstance(client, dict) or client.get("email") not in core_emails.values()
        ], sort_keys=True)
        backup = self.backups.create()
        self._backup_legacy_client_state(backup["backup_id"])
        try:
            for group in GROUPS:
                group_id = group.group_id
                if group_id in present:
                    self._api().delete_client(core_emails[group_id])
                    remaining = self._api().list_inbounds()
                    if any(
                        isinstance(client, dict) and client.get("email") == core_emails[group_id]
                        for inbound in remaining if inbound.get("settings") is not None
                        for client in self._settings(inbound)["clients"]
                    ):
                        raise HelperError("xui_error")
                states[group_id] = replace(states[group_id], client_removed=True)
                self.xui_state.save(states)
                write_subscription_urls(
                    self.xui_state.root / "subscriptions.json",
                    states,
                    self._connection(),
                )
            final_inbounds = self._api().list_inbounds()
        except HelperError:
            raise
        except Exception:
            raise HelperError("xui_error") from None
        final_preserved = json.dumps([
            {
                "inbound_id": inbound.get("id"),
                "client": client,
            }
            for inbound in final_inbounds if inbound.get("settings") is not None
            for client in self._settings(inbound)["clients"]
            if not isinstance(client, dict) or client.get("email") not in core_emails.values()
        ], sort_keys=True)
        if final_preserved != preserved_clients:
            raise HelperError("xui_error")
        return {
            "removed": removed,
            "already_absent": already_absent,
            "changed": True,
            "backup_id": backup["backup_id"],
        }

    def _subscriptions(self) -> dict[str, dict[str, Any]]:
        documents = (
            ("core", self.xui_state.root / "subscriptions.json"),
            ("additional", self.additional_state.root / "additional-subscriptions.json"),
        )
        result = {}
        for kind, path in documents:
            if not path.exists():
                continue
            document = _read_private_json(path, maximum=4 * 1024 * 1024)
            entries = document.get("subscriptions") if isinstance(document, dict) else None
            if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(entries, list):
                raise HelperError("internal_error")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise HelperError("internal_error")
                group_id = entry.get("group_id")
                if managed_group_for_remark(group_id) is None:
                    raise HelperError("internal_error")
                if kind == "core":
                    client_id = f"core:{group_id}"
                else:
                    email = entry.get("email")
                    if not isinstance(email, str) or not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", email
                    ):
                        raise HelperError("internal_error")
                    client_id = f"additional:{group_id}:{email}"
                urls = {}
                for format_name, key in (("raw", "raw_url"), ("json", "json_url")):
                    url = entry.get(key)
                    if not isinstance(url, str) or not 1 <= len(url) <= 8192:
                        raise HelperError("internal_error")
                    urls[format_name] = url
                if client_id in result:
                    raise HelperError("internal_error")
                result[client_id] = {
                    "client_id": client_id,
                    "group_id": group_id,
                    "email": entry.get("email", f"sota-3xui-{group_id}-client"),
                    "urls": urls,
                }
        return result

    def subscription_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        subscriptions = [
            {
                "client_id": entry["client_id"],
                "group_id": entry["group_id"],
                "email": entry["email"],
                "formats": sorted(entry["urls"]),
            }
            for entry in self._subscriptions().values()
        ]
        subscriptions.sort(key=lambda item: item["client_id"])
        return {"subscriptions": subscriptions}

    def subscription_reveal(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("client_id", "format"))
        client_id = _string(params["client_id"], maximum=128)
        format_name = _string(params["format"], maximum=8)
        if not _CLIENT_ID.fullmatch(client_id) or format_name not in {"raw", "json"}:
            raise HelperError("invalid_request")
        entry = self._subscriptions().get(client_id)
        if entry is None or format_name not in entry["urls"]:
            raise HelperError("not_found")
        return {
            "client_id": client_id,
            "format": format_name,
            "url": entry["urls"][format_name],
        }

    def backup_list(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return {"backups": self.backups.list()}

    def backup_create(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        return {"backup": self.backups.create()}

    def backup_export(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("backup_id",))
        return self.backups.export(params["backup_id"])

    def backup_import(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("content_base64", "confirm"))
        if params["confirm"] is not True or not isinstance(params["content_base64"], str):
            raise HelperError("invalid_request")
        try:
            content = base64.b64decode(params["content_base64"], validate=True)
        except (ValueError, TypeError):
            raise HelperError("invalid_request") from None
        return {"backup": self.backups.import_archive(content)}

    def backup_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("backup_id", "confirm"))
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        return self.backups.delete(params["backup_id"])

    def service_restart(self, params: dict[str, Any]) -> dict[str, Any]:
        params = _params(params, required=("service", "confirm"))
        service = _string(params["service"], maximum=64)
        if params["confirm"] is not True:
            raise HelperError("invalid_request")
        if service not in RESTARTABLE_SERVICES:
            raise HelperError("invalid_request")
        self.deployment.restart(service)
        return {"service": service, "status": self.deployment.verify(service)}

    def node_test(self, params: dict[str, Any]) -> dict[str, Any]:
        _params(params)
        raise HelperError("unsupported")
