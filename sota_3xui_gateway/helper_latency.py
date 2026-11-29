from __future__ import annotations

import copy
import errno
import hashlib
import ipaddress
import json
import os
import random
import secrets
import select
import socket
import statistics
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .cli import load_staged_generation
from .helper_sanitize import HelperError
from .helper_socks5 import ProxyError, Socks5Connector, TargetConnectError
from .helper_vless_latency import (
    VlessLatencySidecar,
    local_socks_proxy,
    render_vless_latency_config,
)
from .sources import SotaExportProvider
from .state import GenerationStore, _atomic_write, _json_bytes, _private_dir

CONNECT_TIMEOUT_SECONDS = 0.600
FAST_LIMIT_MS = 50.0
ATTEMPTS = 3
CONCURRENCY = 16
PROXY_CONCURRENCY = 4
MIN_SCHEDULE_SECONDS = 3600.0
MAX_SCHEDULE_SECONDS = 10800.0
MIN_INTERVAL_SECONDS = 300
PROXY_MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 7 * 24 * 3600
DIRECT_PROFILE_FINGERPRINT = hashlib.sha256(b"direct").hexdigest()
LATENCY_CACHE_FILE = "latency-cache.json"
LATENCY_TARGETS_FILE = "latency-targets.json"


def tcp_connect_ms(address: str, port: int, timeout: float = CONNECT_TIMEOUT_SECONDS) -> float | None:
    started = time.perf_counter()
    connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        connection.setblocking(False)
        result = connection.connect_ex((address, port))
        if result != 0:
            pending = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY}
            if os.name == "nt":
                pending.add(errno.WSAEWOULDBLOCK)
            if result not in pending:
                return None
            _, writable, _ = select.select([], [connection], [], timeout)
            if not writable:
                return None
            if connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                return None
        return (time.perf_counter() - started) * 1000
    except (OSError, ValueError):
        return None
    finally:
        connection.close()


def ping_attempt(
    address: str,
    connector: Callable[[str, int, float], float | None] = tcp_connect_ms,
) -> float | None:
    proxy_errors = 0
    last_proxy_error = None
    try:
        latency_443 = connector(address, 443, CONNECT_TIMEOUT_SECONDS)
    except (OSError, ValueError, ProxyError) as exc:
        latency_443 = None
        proxy_errors += int(
            isinstance(exc, ProxyError) and not isinstance(exc, TargetConnectError)
        )
        if isinstance(exc, ProxyError) and not isinstance(exc, TargetConnectError):
            last_proxy_error = exc
    if latency_443 is not None and latency_443 < FAST_LIMIT_MS:
        return latency_443
    try:
        latency_80 = connector(address, 80, CONNECT_TIMEOUT_SECONDS)
    except (OSError, ValueError, ProxyError) as exc:
        latency_80 = None
        proxy_errors += int(
            isinstance(exc, ProxyError) and not isinstance(exc, TargetConnectError)
        )
        if isinstance(exc, ProxyError) and not isinstance(exc, TargetConnectError):
            last_proxy_error = exc
    candidates = [value for value in (latency_443, latency_80) if value is not None]
    if candidates:
        return min(candidates)
    if proxy_errors:
        raise last_proxy_error
    return None


def ping_gateway(
    address: str,
    connector: Callable[[str, int, float], float | None] = tcp_connect_ms,
) -> int | None:
    samples = []
    for _ in range(ATTEMPTS):
        latency = ping_attempt(address, connector)
        if latency is None:
            continue
        if latency < FAST_LIMIT_MS:
            return round(latency)
        samples.append(latency)
    return round(statistics.median(samples)) if samples else None


def refresh_cached_gateways(
    gateways: Iterable[Mapping[str, str]],
    *,
    connector: Callable[[str, int, float], float | None] = tcp_connect_ms,
    max_workers: int = CONCURRENCY,
    circuit_breaker: threading.Event | None = None,
) -> dict[str, int | None]:
    ordered = list(gateways)
    if not ordered:
        return {}

    def guarded(address: str, port: int, timeout: float) -> float | None:
        if circuit_breaker is not None and circuit_breaker.is_set():
            raise ProxyError
        return connector(address, port, timeout)

    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(ping_gateway, gateway["address"], guarded): gateway["node_id"]
            for gateway in ordered
        }
        try:
            for future in as_completed(futures):
                results[futures[future]] = future.result()
        except ProxyError:
            if circuit_breaker is not None:
                circuit_breaker.set()
            for future in futures:
                future.cancel()
            raise
    return results


def _iso_timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _gateway_address(record: Mapping[str, Any], tag: str) -> str | None:
    gateways = record.get("gateways")
    if not isinstance(gateways, list):
        return None
    candidates = []
    for gateway in gateways:
        if not isinstance(gateway, dict):
            continue
        address = gateway.get("address")
        name = gateway.get("name")
        if not isinstance(address, str):
            continue
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            continue
        if parsed.version != 4 or parsed.is_unspecified or parsed.is_multicast:
            continue
        candidates.append((name if isinstance(name, str) else "", address))
    named = [address for name, address in candidates if name and name in tag]
    if len(set(named)) == 1:
        return named[0]
    if named:
        return None
    addresses = {address for _, address in candidates}
    if len(addresses) == 1:
        return next(iter(addresses))
    return None


class LatencyTargetStore:
    def __init__(self, generations: GenerationStore) -> None:
        self.generations = generations

    def path(self, generation_id: str) -> Path:
        return self.generations.generations_root / generation_id / LATENCY_TARGETS_FILE

    def write_provider(
        self,
        generation_id: str,
        provider: SotaExportProvider,
        snapshots: Iterable[Any],
    ) -> dict[str, Any]:
        ordered = tuple(snapshots)
        nodes = {
            outbound["tag"]: (snapshot.group_id, country.country_id)
            for snapshot in ordered
            for country in snapshot.countries
            for outbound in country.outbounds
        }
        targets = {}
        for source in provider._sources:
            if not isinstance(source, Mapping) or not isinstance(source.get("record"), Mapping):
                continue
            outbounds = source.get("outbounds")
            if not isinstance(outbounds, list):
                continue
            for outbound in outbounds:
                if not isinstance(outbound, dict) or outbound.get("type") != "vless":
                    continue
                tag = outbound.get("tag")
                if tag not in nodes or tag in targets:
                    continue
                address = _gateway_address(source["record"], tag)
                if address is None:
                    continue
                group_id, country_id = nodes[tag]
                targets[tag] = {
                    "address": address,
                    "group_id": group_id,
                    "country_id": country_id,
                }
        document = {
            "schema_version": 1,
            "generation_id": generation_id,
            "nodes": sorted(nodes),
            "targets": {node_id: targets[node_id] for node_id in sorted(targets)},
        }
        _atomic_write(self.path(generation_id), _json_bytes(document))
        return document

    def load(self, generation_id: str) -> dict[str, Any] | None:
        path = self.path(generation_id)
        if not path.exists():
            return None
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        nodes = document.get("nodes") if isinstance(document, dict) else None
        targets = document.get("targets") if isinstance(document, dict) else None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or document.get("generation_id") != generation_id
            or not isinstance(nodes, list)
            or not all(isinstance(node_id, str) and node_id for node_id in nodes)
            or len(nodes) != len(set(nodes))
            or not isinstance(targets, dict)
            or not set(targets) <= set(nodes)
        ):
            raise HelperError("internal_error")
        for target in targets.values():
            if not isinstance(target, dict) or set(target) != {"address", "group_id", "country_id"}:
                raise HelperError("internal_error")
            try:
                address = ipaddress.ip_address(target["address"])
            except (KeyError, TypeError, ValueError):
                raise HelperError("internal_error") from None
            if address.version != 4:
                raise HelperError("internal_error")
        return document

    def validate_generation(self, generation_id: str) -> None:
        self.load(generation_id)


class LatencySettingsStore:
    def __init__(self, root: Path, default_enabled: bool, *, sidecar: Any | None = None) -> None:
        self.root = Path(root)
        self.manifest_path = self.root / "latency-settings.json"
        self.secret_path = self.root / "latency-proxy.json"
        self.default_enabled = default_enabled
        self.sidecar = sidecar or VlessLatencySidecar()
        _private_dir(self.root)

    def _default(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "scheduler_enabled": self.default_enabled,
            "interval_min_seconds": int(MIN_SCHEDULE_SECONDS),
            "interval_max_seconds": int(MAX_SCHEDULE_SECONDS),
            "direct_interval_min_seconds": int(MIN_SCHEDULE_SECONDS),
            "direct_interval_max_seconds": int(MAX_SCHEDULE_SECONDS),
            "proxy_interval_min_seconds": int(MIN_SCHEDULE_SECONDS),
            "proxy_interval_max_seconds": int(MAX_SCHEDULE_SECONDS),
            "route_mode": "direct",
            "profile_fingerprint": DIRECT_PROFILE_FINGERPRINT,
            "proxy_configured": False,
            "proxy_scheme": None,
            "proxy_fingerprint": None,
            "fallback_active": False,
            "last_proxy_error": None,
        }

    def load(self) -> dict[str, Any]:
        if not self.manifest_path.exists():
            return self._default()
        try:
            if self.manifest_path.stat().st_size > 64 * 1024:
                raise ValueError
            document = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(document.get("scheduler_enabled"), bool)
            or document.get("route_mode") not in {"direct", "proxy"}
            or not isinstance(document.get("profile_fingerprint"), str)
            or len(document["profile_fingerprint"]) != 64
        ):
            raise HelperError("internal_error")
        route = document["route_mode"]
        document.setdefault("proxy_configured", route == "proxy")
        document.setdefault(
            "proxy_fingerprint",
            document["profile_fingerprint"] if route == "proxy" else None,
        )
        document.setdefault("fallback_active", False)
        document.setdefault("last_proxy_error", None)
        document.setdefault("proxy_scheme", "socks5" if route == "proxy" else None)
        if (
            document["proxy_scheme"] not in {None, "socks5", "vless"}
            or (route == "proxy" and document["proxy_scheme"] is None)
        ):
            raise HelperError("internal_error")
        if (
            not isinstance(document["proxy_configured"], bool)
            or not isinstance(document["fallback_active"], bool)
            or (
                document["proxy_fingerprint"] is not None
                and not isinstance(document["proxy_fingerprint"], str)
            )
            or (
                document["last_proxy_error"] is not None
                and document["last_proxy_error"] not in {
                    "proxy_preflight_failed", "proxy_circuit_failed"
                }
            )
        ):
            raise HelperError("internal_error")
        legacy_min = document.get("interval_min_seconds", int(MIN_SCHEDULE_SECONDS))
        legacy_max = document.get("interval_max_seconds", int(MAX_SCHEDULE_SECONDS))
        active_min_missing = f"{route}_interval_min_seconds" not in document
        active_max_missing = f"{route}_interval_max_seconds" not in document
        document.setdefault("direct_interval_min_seconds", int(MIN_SCHEDULE_SECONDS))
        document.setdefault("direct_interval_max_seconds", int(MAX_SCHEDULE_SECONDS))
        document.setdefault("proxy_interval_min_seconds", int(MIN_SCHEDULE_SECONDS))
        document.setdefault("proxy_interval_max_seconds", int(MAX_SCHEDULE_SECONDS))
        if active_min_missing:
            document[f"{route}_interval_min_seconds"] = legacy_min
        if active_max_missing:
            document[f"{route}_interval_max_seconds"] = legacy_max
        for profile, minimum_bound in (("direct", MIN_INTERVAL_SECONDS), ("proxy", PROXY_MIN_INTERVAL_SECONDS)):
            minimum = document[f"{profile}_interval_min_seconds"]
            maximum = document[f"{profile}_interval_max_seconds"]
            if (
                isinstance(minimum, bool) or not isinstance(minimum, int)
                or isinstance(maximum, bool) or not isinstance(maximum, int)
                or not minimum_bound <= minimum <= MAX_INTERVAL_SECONDS
                or not minimum_bound <= maximum <= MAX_INTERVAL_SECONDS
                or minimum > maximum
            ):
                raise HelperError("internal_error")
        document["interval_min_seconds"] = document[f"{route}_interval_min_seconds"]
        document["interval_max_seconds"] = document[f"{route}_interval_max_seconds"]
        if document["proxy_scheme"] == "socks5":
            return self._migrate_socks5(document)
        return document

    def _migrate_socks5(self, document: dict[str, Any]) -> dict[str, Any]:
        try:
            self.sidecar.stop()
            self.secret_path.unlink(missing_ok=True)
        except OSError:
            raise HelperError("deployment_failed") from None
        document["route_mode"] = "direct"
        document["profile_fingerprint"] = DIRECT_PROFILE_FINGERPRINT
        document["proxy_configured"] = False
        document["proxy_scheme"] = None
        document["proxy_fingerprint"] = None
        document["fallback_active"] = False
        document["last_proxy_error"] = None
        _atomic_write(self.manifest_path, _json_bytes(document))
        return document

    def _secret_document(self) -> dict[str, Any]:
        settings = self.load()
        if not settings["proxy_configured"]:
            raise HelperError("internal_error")
        try:
            if self.secret_path.stat().st_size > 8192:
                raise ValueError
            document = json.loads(self.secret_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        if not isinstance(document, dict) or document.get("schema_version") not in {1, 2}:
            raise HelperError("internal_error")
        scheme = document.get("scheme", "socks5")
        if scheme != settings["proxy_scheme"]:
            raise HelperError("internal_error")
        fingerprint = hashlib.sha256(document["proxy_url"].encode("utf-8")).hexdigest()
        if fingerprint != settings["proxy_fingerprint"]:
            raise HelperError("internal_error")
        return document

    def local_auth(self) -> dict[str, str]:
        document = self._secret_document()
        auth = document.get("local_auth")
        if (
            not isinstance(auth, dict)
            or not isinstance(auth.get("username"), str)
            or not isinstance(auth.get("password"), str)
            or not auth["username"]
            or not auth["password"]
        ):
            raise HelperError("internal_error")
        return auth

    def proxy(self) -> Any | None:
        settings = self.load()
        if not settings["proxy_configured"]:
            return None
        return local_socks_proxy(self.local_auth())

    def dto(self) -> dict[str, Any]:
        settings = self.load()
        return {
            "scheduler_enabled": settings["scheduler_enabled"],
            "interval_min_seconds": settings["interval_min_seconds"],
            "interval_max_seconds": settings["interval_max_seconds"],
            "direct_interval_min_seconds": settings["direct_interval_min_seconds"],
            "direct_interval_max_seconds": settings["direct_interval_max_seconds"],
            "proxy_interval_min_seconds": settings["proxy_interval_min_seconds"],
            "proxy_interval_max_seconds": settings["proxy_interval_max_seconds"],
            "proxy": {
                "configured": settings["proxy_configured"],
                "scheme": settings["proxy_scheme"] if settings["proxy_configured"] else None,
            },
            "route_mode": settings["route_mode"],
            "fallback_active": settings["fallback_active"],
            "last_proxy_error": settings["last_proxy_error"],
            "sidecar": (
                self.sidecar.status(True).dto()
                if settings["proxy_configured"] and settings["proxy_scheme"] == "vless"
                else None
            ),
        }

    def save(
        self,
        *,
        enabled: bool | None = None,
        minimum: int | None = None,
        maximum: int | None = None,
        direct_minimum: int | None = None,
        direct_maximum: int | None = None,
        proxy_minimum: int | None = None,
        proxy_maximum: int | None = None,
        proxy_url: Any = None,
        clear_proxy: bool = False,
        route_mode: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if enabled is not None and not isinstance(enabled, bool):
            raise HelperError("invalid_request")
        if proxy_url is not None and clear_proxy:
            raise HelperError("invalid_request")
        current = self.load()
        enabled = current["scheduler_enabled"] if enabled is None else enabled
        requested_route = route_mode
        route_mode = current["route_mode"]
        ranges = {
            "direct": [
                current["direct_interval_min_seconds"],
                current["direct_interval_max_seconds"],
            ],
            "proxy": [
                current["proxy_interval_min_seconds"],
                current["proxy_interval_max_seconds"],
            ],
        }
        supplied = {
            "direct": [direct_minimum, direct_maximum],
            "proxy": [proxy_minimum, proxy_maximum],
        }
        for profile, (new_minimum, new_maximum) in supplied.items():
            if new_minimum is not None:
                ranges[profile][0] = new_minimum
            if new_maximum is not None:
                ranges[profile][1] = new_maximum
        if minimum is not None:
            ranges[route_mode][0] = minimum
        if maximum is not None:
            ranges[route_mode][1] = maximum
        for profile, minimum_bound in (("direct", MIN_INTERVAL_SECONDS), ("proxy", PROXY_MIN_INTERVAL_SECONDS)):
            values = ranges[profile]
            if any(
                isinstance(value, bool) or not isinstance(value, int)
                or not minimum_bound <= value <= MAX_INTERVAL_SECONDS
                for value in values
            ):
                raise HelperError("invalid_request")
            ranges[profile] = sorted(values)
        fingerprint = current["profile_fingerprint"]
        proxy_configured = current["proxy_configured"]
        proxy_scheme = current["proxy_scheme"]
        proxy_fingerprint = current["proxy_fingerprint"]
        fallback_active = current["fallback_active"]
        last_proxy_error = current["last_proxy_error"]
        if proxy_url is not None:
            try:
                scheme = urllib.parse.urlsplit(proxy_url).scheme
            except (TypeError, ValueError):
                raise HelperError("invalid_request") from None
            if scheme != "vless":
                raise HelperError("invalid_request")
            render_vless_latency_config(
                proxy_url, {"username": "validation", "password": "validation"}
            )
            route_mode = "proxy"
            proxy_configured = True
            proxy_scheme = scheme
            proxy_fingerprint = hashlib.sha256(proxy_url.encode("utf-8")).hexdigest()
            fingerprint = proxy_fingerprint
            fallback_active = False
            last_proxy_error = None
            local_auth = None
            if scheme == "vless":
                if current["proxy_scheme"] == "vless":
                    try:
                        local_auth = self.local_auth()
                    except HelperError:
                        local_auth = None
                if local_auth is None:
                    local_auth = {
                        "username": secrets.token_urlsafe(12),
                        "password": secrets.token_urlsafe(24),
                    }
            secret_document = {
                "schema_version": 2,
                "scheme": scheme,
                "proxy_url": proxy_url,
            }
            if local_auth is not None:
                secret_document["local_auth"] = local_auth
            previous_secret = self.secret_path.read_bytes() if self.secret_path.exists() else None
            _atomic_write(self.secret_path, _json_bytes(secret_document))
            if scheme == "vless":
                try:
                    self.sidecar.prepare(proxy_url, local_auth)
                except Exception:
                    if previous_secret is None:
                        self.secret_path.unlink(missing_ok=True)
                    else:
                        _atomic_write(self.secret_path, previous_secret)
                    self.sidecar.rollback()
                    raise HelperError("deployment_failed") from None
        elif clear_proxy:
            route_mode = "direct"
            proxy_configured = False
            proxy_fingerprint = None
            fingerprint = DIRECT_PROFILE_FINGERPRINT
            fallback_active = False
            last_proxy_error = None
        if requested_route is not None:
            if requested_route not in {"direct", "proxy"}:
                raise HelperError("invalid_request")
            if requested_route == "proxy" and not proxy_configured:
                raise HelperError("invalid_request")
            route_mode = requested_route
            fingerprint = (
                proxy_fingerprint if route_mode == "proxy" else DIRECT_PROFILE_FINGERPRINT
            )
            fallback_active = False
            last_proxy_error = None
        if clear_proxy and current["proxy_scheme"] == "vless":
            self.sidecar.stop(remove_config=True)
        elif route_mode == "direct" and current["proxy_scheme"] == "vless":
            self.sidecar.stop()
        document = {
            "schema_version": 1,
            "scheduler_enabled": enabled,
            "interval_min_seconds": ranges[route_mode][0],
            "interval_max_seconds": ranges[route_mode][1],
            "direct_interval_min_seconds": ranges["direct"][0],
            "direct_interval_max_seconds": ranges["direct"][1],
            "proxy_interval_min_seconds": ranges["proxy"][0],
            "proxy_interval_max_seconds": ranges["proxy"][1],
            "route_mode": route_mode,
            "profile_fingerprint": fingerprint,
            "proxy_configured": proxy_configured,
            "proxy_scheme": proxy_scheme,
            "proxy_fingerprint": proxy_fingerprint,
            "fallback_active": fallback_active,
            "last_proxy_error": last_proxy_error,
        }
        _atomic_write(self.manifest_path, _json_bytes(document))
        if clear_proxy:
            try:
                self.secret_path.unlink(missing_ok=True)
            except OSError:
                raise HelperError("internal_error") from None
        route_changed = (
            current["route_mode"] != route_mode
            or current["profile_fingerprint"] != fingerprint
        )
        return document, route_changed

    def activate_fallback(self, reason: str) -> tuple[dict[str, Any], bool]:
        if reason not in {"proxy_preflight_failed", "proxy_circuit_failed"}:
            raise HelperError("internal_error")
        current = self.load()
        if not current["proxy_configured"]:
            raise HelperError("internal_error")
        document = copy.deepcopy(current)
        document["route_mode"] = "direct"
        document["profile_fingerprint"] = DIRECT_PROFILE_FINGERPRINT
        document["fallback_active"] = True
        document["last_proxy_error"] = reason
        if current["proxy_scheme"] == "vless":
            self.sidecar.stop()
        _atomic_write(self.manifest_path, _json_bytes(document))
        route_changed = (
            current["route_mode"] != "direct"
            or current["profile_fingerprint"] != DIRECT_PROFILE_FINGERPRINT
        )
        return document, route_changed


class LatencyManager:
    def __init__(
        self,
        state_root: Path,
        generations: GenerationStore,
        *,
        enabled: bool = False,
        default_enabled: bool | None = None,
        connector: Callable[[str, int, float], float | None] = tcp_connect_ms,
        clock: Callable[[], float] = time.time,
        rng: Any | None = None,
        vpn_connected: Callable[[], bool] | None = None,
        mutation_lock: threading.RLock | None = None,
        after_commit: Callable[[str], Any] | None = None,
        settings_store: LatencySettingsStore | None = None,
        proxy_connector: Callable[[str, int, float], float | None] | None = None,
        sidecar: Any | None = None,
        custom_targets: Callable[[], dict[str, dict[str, str]]] | None = None,
    ) -> None:
        self.state_root = Path(state_root)
        self.cache_path = self.state_root / LATENCY_CACHE_FILE
        self.generations = generations
        self.targets = LatencyTargetStore(generations)
        self.connector = connector
        self.clock = clock
        self.rng = rng or random.Random()
        self.vpn_connected = vpn_connected or (lambda: False)
        self.mutation_lock = mutation_lock or threading.RLock()
        self.after_commit = after_commit
        self.settings_store = settings_store or LatencySettingsStore(
            self.state_root / "helper",
            enabled if default_enabled is None else default_enabled,
            sidecar=sidecar,
        )
        self.proxy_connector = proxy_connector
        self.custom_targets = custom_targets
        self.route_streaks_reset: Callable[[], Any] | None = None
        self._scheduler_configured = enabled
        self._state_lock = threading.RLock()
        self._job_lock = threading.Lock()
        self._in_progress = False
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None

    def _scheduler_enabled(self) -> bool:
        return self.settings_store.load()["scheduler_enabled"]

    def route_mode(self) -> str:
        return self.settings_store.load()["route_mode"]

    def settings_get(self) -> dict[str, Any]:
        return self.settings_store.dto()

    def settings_set(
        self,
        *,
        enabled: bool | None = None,
        minimum: int | None = None,
        maximum: int | None = None,
        direct_minimum: int | None = None,
        direct_maximum: int | None = None,
        proxy_minimum: int | None = None,
        proxy_maximum: int | None = None,
        proxy_url: Any = None,
        clear_proxy: bool = False,
        route_mode: str | None = None,
    ) -> dict[str, Any]:
        previous = self.settings_store.load()
        settings, route_changed = self.settings_store.save(
            enabled=enabled,
            minimum=minimum,
            maximum=maximum,
            direct_minimum=direct_minimum,
            direct_maximum=direct_maximum,
            proxy_minimum=proxy_minimum,
            proxy_maximum=proxy_maximum,
            proxy_url=proxy_url,
            clear_proxy=clear_proxy,
            route_mode=route_mode,
        )
        previous_route = previous["route_mode"]
        active_route = settings["route_mode"]
        active_interval_changed = (
            previous[f"{previous_route}_interval_min_seconds"] != settings[f"{previous_route}_interval_min_seconds"]
            or previous[f"{previous_route}_interval_max_seconds"] != settings[f"{previous_route}_interval_max_seconds"]
        )
        if route_changed:
            active_interval_changed = (
                previous[f"{previous_route}_interval_min_seconds"] != settings[f"{active_route}_interval_min_seconds"]
                or previous[f"{previous_route}_interval_max_seconds"] != settings[f"{active_route}_interval_max_seconds"]
            )
        reschedule = (
            route_changed
            or active_interval_changed
            or previous["scheduler_enabled"] != settings["scheduler_enabled"]
        )
        with self._state_lock:
            document = self._load()
            scheduler = document["scheduler"]
            scheduler["enabled"] = settings["scheduler_enabled"]
            if not settings["scheduler_enabled"]:
                scheduler["next_run_at"] = None
            elif reschedule:
                scheduler["next_run_at"] = self._next_run()
            self._save(document)
        if route_changed and self.route_streaks_reset is not None:
            self.route_streaks_reset()
        return self.settings_get()

    def _default_document(self) -> dict[str, Any]:
        settings = self.settings_store.load()
        return {
            "schema_version": 1,
            "scheduler": {
                "enabled": settings["scheduler_enabled"],
                "next_run_at": None,
                "last_run_at": None,
                "last_run_status": "never",
            },
            "route_mode": settings["route_mode"],
            "profile_fingerprint": settings["profile_fingerprint"],
            "nodes": {},
        }

    def _load(self) -> dict[str, Any]:
        if not self.cache_path.exists():
            return self._default_document()
        try:
            if self.cache_path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError
            document = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HelperError("internal_error") from None
        scheduler = document.get("scheduler") if isinstance(document, dict) else None
        nodes = document.get("nodes") if isinstance(document, dict) else None
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != 1
            or not isinstance(scheduler, dict)
            or not isinstance(nodes, dict)
            or not isinstance(scheduler.get("enabled"), bool)
        ):
            raise HelperError("internal_error")
        settings = self.settings_store.load()
        document.setdefault("route_mode", "direct")
        document.setdefault("profile_fingerprint", DIRECT_PROFILE_FINGERPRINT)
        if (
            document["route_mode"] != settings["route_mode"]
            or document["profile_fingerprint"] != settings["profile_fingerprint"]
        ):
            document["route_mode"] = settings["route_mode"]
            document["profile_fingerprint"] = settings["profile_fingerprint"]
            document["nodes"] = {}
        return document

    def _save(self, document: Mapping[str, Any]) -> None:
        settings = self.settings_store.load()
        document["route_mode"] = settings["route_mode"]
        document["profile_fingerprint"] = settings["profile_fingerprint"]
        _atomic_write(self.cache_path, _json_bytes(document))

    def _next_run(self) -> str:
        settings = self.settings_store.load()
        delay = self.rng.uniform(
            settings["interval_min_seconds"], settings["interval_max_seconds"]
        )
        return _iso_timestamp(self.clock() + delay)

    def prepare_scheduler(self) -> None:
        with self._state_lock:
            document = self._load()
            scheduler = document["scheduler"]
            next_run = _parse_timestamp(scheduler.get("next_run_at"))
            blocked = bool(self.generations.blocked_providers())
            enabled = self._scheduler_enabled() and not blocked
            scheduler["enabled"] = enabled
            if not enabled:
                scheduler["next_run_at"] = None
            elif next_run is None or next_run <= self.clock():
                scheduler["next_run_at"] = self._next_run()
            self._save(document)

    def start_scheduler(self) -> None:
        if not self._scheduler_configured or self._scheduler_thread is not None:
            return
        self.prepare_scheduler()
        self._stop_event.clear()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop,
            name="sota-latency-scheduler",
            daemon=True,
        )
        self._scheduler_thread.start()

    def stop_scheduler(self) -> None:
        self._stop_event.set()
        thread = self._scheduler_thread
        if thread is not None:
            thread.join(timeout=2)
        self._scheduler_thread = None

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._state_lock:
                document = self._load()
                scheduler = document["scheduler"]
                next_run = _parse_timestamp(scheduler.get("next_run_at"))
            if not scheduler.get("enabled") or next_run is None:
                self._stop_event.wait(60)
                continue
            delay = next_run - self.clock()
            if delay > 0:
                self._stop_event.wait(min(delay, 60))
                continue
            self.run_pass(scheduled=True)

    def run_due(self) -> dict[str, Any] | None:
        with self._state_lock:
            scheduler = self._load()["scheduler"]
            next_run = _parse_timestamp(scheduler.get("next_run_at"))
        if not scheduler.get("enabled") or next_run is None or next_run > self.clock():
            return None
        return self.run_pass(scheduled=True)

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            document = self._load()
            scheduler = copy.deepcopy(document["scheduler"])
            entries = [
                entry
                for generation in document["nodes"].values()
                if isinstance(generation, dict)
                for entry in generation.values()
                if isinstance(entry, dict)
            ]
        active_id = self.generations.active_id()
        targets = self.targets.load(active_id) if active_id else None
        return {
            "enabled": scheduler["enabled"],
            "last_run_at": scheduler.get("last_run_at"),
            "last_run_status": scheduler.get("last_run_status", "never"),
            "next_run_at": scheduler.get("next_run_at"),
            "in_progress": self._in_progress,
            "fallback_active": self.settings_store.load()["fallback_active"],
            "last_proxy_error": self.settings_store.load()["last_proxy_error"],
            "last_proxy_error_stage": scheduler.get("last_proxy_error_stage"),
            "sidecar": self.settings_get()["sidecar"],
            "cache": {
                "generation_count": len(document["nodes"]),
                "node_count": len(entries),
                "last_success_count": sum(
                    entry.get("last_success_ms") is not None for entry in entries
                ),
                "active_target_count": len(targets["targets"]) if targets else 0,
            },
        }

    def catalog(self, generation_id: str) -> dict[str, dict[str, Any]]:
        with self._state_lock:
            nodes = self._load()["nodes"].get(generation_id, {})
            if not isinstance(nodes, dict):
                return {}
            return copy.deepcopy(nodes)

    def _blocked(self) -> bool:
        return bool(self.generations.blocked_providers())

    def _activate_fallback(self, reason: str) -> None:
        _, route_changed = self.settings_store.activate_fallback(reason)
        with self._state_lock:
            document = self._load()
            self._save(document)
        if route_changed and self.route_streaks_reset is not None:
            self.route_streaks_reset()

    def _skip(self, status: str, proxy_error_stage: str | None = None) -> dict[str, Any]:
        with self._state_lock:
            document = self._load()
            scheduler = document["scheduler"]
            scheduler["last_run_at"] = _iso_timestamp(self.clock())
            scheduler["last_run_status"] = status
            scheduler["last_proxy_error_stage"] = proxy_error_stage
            if status == "blocked_provider":
                scheduler["enabled"] = False
                scheduler["next_run_at"] = None
            elif self._scheduler_enabled():
                scheduler["enabled"] = True
                scheduler["next_run_at"] = self._next_run()
            else:
                scheduler["enabled"] = False
                scheduler["next_run_at"] = None
            self._save(document)
        result = {
            "status": status,
            "tested": 0,
            "succeeded": 0,
            "failed": 0,
            "fallback_from_proxy": False,
            "next_run_at": scheduler["next_run_at"],
        }
        if proxy_error_stage is not None:
            result["proxy_error_stage"] = proxy_error_stage
        return result

    def run_pass(self, *, scheduled: bool) -> dict[str, Any]:
        if not self._job_lock.acquire(blocking=False):
            return {
                "status": "already_in_progress",
                "tested": 0,
                "succeeded": 0,
                "failed": 0,
                "fallback_from_proxy": False,
                "next_run_at": self._load()["scheduler"].get("next_run_at"),
            }
        with self.mutation_lock:
            self._in_progress = True
            try:
                if self._blocked():
                    return self._skip("blocked_provider")
                try:
                    if self.vpn_connected():
                        return self._skip("skipped_vpn_connected")
                except Exception:
                    return self._skip("skipped_vpn_connected")
                active_id = self.generations.active_id()
                if active_id is None:
                    return self._skip("no_active_generation")
                target_document = self.targets.load(active_id)
                custom_targets = self.custom_targets() if self.custom_targets else {}
                if target_document is None and not custom_targets:
                    return self._skip("no_targets")
                if target_document is None:
                    target_document = {"nodes": [], "targets": {}}
                target_document = copy.deepcopy(target_document)
                target_document["nodes"] = sorted({
                    *target_document["nodes"], *custom_targets.keys()
                })
                target_document["targets"].update(custom_targets)
                gateways = [
                    {"node_id": node_id, "address": target["address"]}
                    for node_id, target in target_document["targets"].items()
                ]
                route_mode = self.route_mode()
                connector = self.connector
                if route_mode == "proxy":
                    connector = self.proxy_connector or Socks5Connector(
                        self.settings_store.proxy()
                    )
                circuit_breaker = threading.Event() if route_mode == "proxy" else None
                preflight_complete = False
                fallback_from_proxy = False
                proxy_error_stage = None
                try:
                    if route_mode == "proxy" and self.settings_store.load()["proxy_scheme"] == "vless":
                        self.settings_store.sidecar.ensure_running()
                    if route_mode == "proxy" and gateways:
                        first = ping_gateway(gateways[0]["address"], connector)
                        preflight_complete = True
                        measurements = {gateways[0]["node_id"]: first}
                        measurements.update(refresh_cached_gateways(
                            gateways[1:],
                            connector=connector,
                            max_workers=PROXY_CONCURRENCY,
                            circuit_breaker=circuit_breaker,
                        ))
                    else:
                        measurements = refresh_cached_gateways(
                            gateways, connector=connector, max_workers=CONCURRENCY
                        )
                except HelperError as exc:
                    if exc.code != "deployment_failed":
                        raise
                    self._activate_fallback("proxy_preflight_failed")
                    fallback_from_proxy = True
                    proxy_error_stage = "proxy_protocol"
                    measurements = refresh_cached_gateways(
                        gateways, connector=self.connector, max_workers=CONCURRENCY
                    )
                except ProxyError as exc:
                    proxy_error_stage = exc.stage if exc.stage in {
                        "proxy_connect", "proxy_auth", "proxy_protocol", "proxy_timeout"
                    } else "proxy_protocol"
                    if preflight_complete:
                        self._activate_fallback("proxy_circuit_failed")
                        return self._skip("proxy_error", proxy_error_stage)
                    self._activate_fallback("proxy_preflight_failed")
                    fallback_from_proxy = True
                    measurements = refresh_cached_gateways(
                        gateways, connector=self.connector, max_workers=CONCURRENCY
                    )
                if (
                    route_mode == "proxy"
                    and gateways
                    and all(value is None for value in measurements.values())
                ):
                    return self._skip("completed_with_errors")
                with self._state_lock:
                    document = self._load()
                    cached_nodes = document["nodes"].setdefault(active_id, {})
                    attempted_at = _iso_timestamp(self.clock())
                    for node_id in target_document["nodes"]:
                        previous = cached_nodes.get(node_id, {})
                        value = measurements.get(node_id)
                        entry = {
                            "last_success_ms": previous.get("last_success_ms"),
                            "last_success_at": previous.get("last_success_at"),
                            "last_tested": attempted_at,
                            "last_attempt_status": "success" if value is not None else "error",
                            "last_error": None if value is not None else (
                                "tcp_connect_failed" if node_id in measurements else "target_unavailable"
                            ),
                        }
                        if value is not None:
                            entry["last_success_ms"] = value
                            entry["last_success_at"] = attempted_at
                        cached_nodes[node_id] = entry
                    succeeded = sum(value is not None for value in measurements.values())
                    tested = len(target_document["nodes"])
                    failed = tested - succeeded
                    status = "success" if failed == 0 else "completed_with_errors"
                    scheduler = document["scheduler"]
                    scheduler["enabled"] = self._scheduler_enabled()
                    scheduler["last_run_at"] = attempted_at
                    scheduler["last_run_status"] = status
                    scheduler["last_proxy_error_stage"] = (
                        proxy_error_stage if fallback_from_proxy else None
                    )
                    scheduler["next_run_at"] = self._next_run() if self._scheduler_enabled() else None
                    self._save(document)
                if self.after_commit is not None:
                    try:
                        self.after_commit(active_id)
                    except Exception:
                        pass
                result = {
                    "status": status,
                    "tested": tested,
                    "succeeded": succeeded,
                    "failed": failed,
                    "fallback_from_proxy": fallback_from_proxy,
                    "next_run_at": scheduler["next_run_at"],
                }
                if proxy_error_stage is not None:
                    result["proxy_error_stage"] = proxy_error_stage
                return result
            except HelperError:
                raise
            except Exception:
                return self._skip("internal_error")
            finally:
                self._in_progress = False
                self._job_lock.release()

    def refresh(self) -> dict[str, Any]:
        result = self.run_pass(scheduled=False)
        if result["status"] == "already_in_progress":
            raise HelperError("conflict")
        return result
