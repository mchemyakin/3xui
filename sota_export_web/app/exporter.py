import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlunsplit

import httpx

DEFAULT_BASE_URLS = (
    "https://meow5g.com",
    "https://ltekitten.com",
    "https://sotacdn.com",
)
REQUEST_TIMEOUT_SECONDS = 30.0
REQUEST_STAGES = {
    "/api/v1/public/subscription/profile": "profile",
    "/api/v1/public/connection/list": "connection_list",
    "/api/v1/public/connection/connect": "connection_config",
}
ProgressCallback = Callable[[int, int, int], None]


class ExportError(Exception):
    pass


@dataclass(slots=True)
class ExportResult:
    subscription: dict[str, Any]
    countries: list[dict[str, Any]]
    records: list[dict[str, Any]]
    errors: list[dict[str, Any]]
    started_at: str
    finished_at: str


def normalize_access_key(value: str) -> str:
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError) as error:
        raise ExportError("Ключ должен быть в формате UUID.") from None


def _headers(access_key: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "X-Access-Key": access_key,
        "X-App-Version": "1.8.11",
        "User-Agent": "Sota Connect (v1.8.11/linux)",
    }


def _timeout_error(path: str, status_code: int | None = None) -> ExportError:
    stage = REQUEST_STAGES.get(path, "unknown")
    status = f" (HTTP {status_code})" if status_code is not None else ""
    return ExportError(
        f"Временный timeout API на этапе {stage}{status}. "
        "Один автоматический повтор запроса также не удался; запуск можно повторить явно."
    )


async def _request_json(
    client: httpx.AsyncClient,
    access_key: str,
    device_id: str,
    base_urls: tuple[str, ...],
    path: str,
    params: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    if not base_urls:
        raise ExportError(f"API недоступен для {path}. Проверьте сеть и повторите попытку.")
    base_url = base_urls[0]
    headers = _headers(access_key)
    headers["X-HWID"] = device_id
    headers["X-Device-Name"] = "Sota Export Web"
    response = None
    for attempt in range(2):
        try:
            response = await client.get(
                f"{base_url}{path}",
                params=params,
                headers=headers,
            )
        except httpx.TimeoutException:
            if attempt == 0:
                await asyncio.sleep(3.0)
                continue
            raise _timeout_error(path) from None
        except httpx.TransportError:
            raise ExportError(
                f"API недоступен для {path}. Проверьте сеть и повторите попытку."
            ) from None
        if response.status_code == 408 and attempt == 0:
            await asyncio.sleep(3.0)
            continue
        break
    if response is None or response.status_code == 408:
        raise _timeout_error(path, 408 if response is not None else None)
    if response.status_code in {400, 401, 402, 403, 404}:
        raise ExportError(f"API отклонил запрос {path} (HTTP {response.status_code}).")
    if response.status_code != 200:
        raise ExportError(f"API временно недоступен для {path} (HTTP {response.status_code}).")
    try:
        return response.json(), base_url
    except ValueError:
        raise ExportError(f"API вернул неподдерживаемый ответ для {path}.") from None


def _unique_gateways(countries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: dict[tuple[str, str], dict[str, Any]] = {}
    for country in countries:
        gateways = country.get("gateways")
        if not isinstance(gateways, list):
            continue
        for gateway in gateways:
            if not isinstance(gateway, dict):
                continue
            name = gateway.get("name")
            address = gateway.get("address")
            if not isinstance(name, str) or not name or not isinstance(address, str) or not address:
                continue
            entry = {
                "country_id": country.get("id"),
                "country": country.get("name", "Неизвестно"),
                "shortname": country.get("shortname", ""),
                "gateway": name,
                "listed_address": address,
                "is_best": country.get("shortname") == "BST",
            }
            key = (name, address)
            previous = selected.get(key)
            if previous is None or (previous["is_best"] and not entry["is_best"]):
                selected[key] = entry
    return sorted(
        selected.values(),
        key=lambda item: (str(item["country"]), item["gateway"], item["listed_address"]),
    )


def _protocols(configuration: dict[str, Any]) -> list[dict[str, Any]]:
    outbounds = configuration.get("outbounds")
    if not isinstance(outbounds, list):
        raise ExportError("API вернул конфигурацию без outbounds.")
    protocols = [
        outbound
        for outbound in outbounds
        if isinstance(outbound, dict) and outbound.get("type") in {"vless", "hysteria2"}
    ]
    if not protocols:
        raise ExportError("В конфигурации нет VLESS или Hysteria2.")
    for outbound in protocols:
        if not outbound.get("server") or not outbound.get("server_port"):
            raise ExportError("В конфигурации отсутствует адрес или порт сервера.")
        if outbound["type"] == "vless":
            reality = outbound.get("tls", {}).get("reality", {})
            if not outbound.get("uuid") or not reality.get("public_key") or "short_id" not in reality:
                raise ExportError("VLESS-конфигурация не содержит нужных параметров REALITY.")
        elif not outbound.get("password"):
            raise ExportError("Hysteria2-конфигурация не содержит пароль.")
    return protocols


def _network_location(outbound: dict[str, Any], user: str) -> str:
    server = str(outbound["server"])
    host = f"[{server}]" if ":" in server else server
    return f"{user}@{host}:{outbound['server_port']}"


def _share_links(record: dict[str, Any]) -> list[dict[str, str]]:
    links = []
    for outbound in _protocols(record["configuration"]):
        kind = outbound["type"]
        tls = outbound.get("tls", {})
        label = f"{record['country']} {record['gateway']} {kind.upper()}"
        if kind == "vless":
            reality = tls.get("reality", {})
            transport = outbound.get("transport") or {}
            query = {
                "type": transport.get("type", "tcp"),
                "security": "reality" if reality.get("enabled") else "tls",
                "encryption": outbound.get("encryption", "none"),
                "flow": outbound.get("flow"),
                "sni": tls.get("server_name"),
                "fp": tls.get("utls", {}).get("fingerprint"),
                "pbk": reality.get("public_key"),
                "sid": reality.get("short_id"),
                "path": transport.get("path"),
                "host": transport.get("headers", {}).get("Host"),
                "serviceName": transport.get("service_name"),
            }
            user = quote(str(outbound["uuid"]), safe="")
        else:
            query = {
                "sni": tls.get("server_name"),
                "alpn": ",".join(tls.get("alpn", [])),
                "insecure": "1" if tls.get("insecure") else "0",
            }
            user = quote(str(outbound["password"]), safe="")
        uri = urlunsplit(
            (
                kind,
                _network_location(outbound, user),
                "",
                urlencode({key: value for key, value in query.items() if value is not None}),
                quote(label, safe=""),
            )
        )
        links.append({"protocol": kind, "label": label, "uri": uri})
    return links


async def export_subscription(
    access_key: str,
    device_id: str,
    progress: ProgressCallback | None = None,
    base_urls: tuple[str, ...] = DEFAULT_BASE_URLS,
    concurrency: int = 1,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ExportResult:
    if concurrency != 1:
        raise ValueError("Serial exporter requires concurrency=1.")
    access_key = normalize_access_key(access_key)
    device_id = uuid.UUID(device_id).hex
    started_at = datetime.now(timezone.utc).isoformat()
    timeout = httpx.Timeout(REQUEST_TIMEOUT_SECONDS)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    ) as client:
        profile, selected_base = await _request_json(
            client,
            access_key,
            device_id,
            base_urls,
            "/api/v1/public/subscription/profile",
        )
        if not isinstance(profile, dict):
            raise ExportError("API вернул неподдерживаемый профиль.")
        countries, selected_base = await _request_json(
            client,
            access_key,
            device_id,
            (selected_base,),
            "/api/v1/public/connection/list",
        )
        if not isinstance(countries, list):
            raise ExportError("API вернул неподдерживаемый список серверов.")
        entries = _unique_gateways(countries)
        if not entries:
            raise ExportError("Для этой подписки не найдено серверов.")
        selected_bases = (selected_base,)
        completed = 0
        failed = 0
        if progress:
            progress(0, len(entries), 0)

        outcomes = []
        for index, entry in enumerate(entries):
            if index:
                await asyncio.sleep(2.0)
            response, _ = await _request_json(
                client,
                access_key,
                device_id,
                selected_bases,
                "/api/v1/public/connection/connect",
                {"gate_id": entry["country_id"], "gateway_name": entry["gateway"]},
            )
            configuration = response.get("configuration")
            if not isinstance(configuration, dict):
                raise ExportError("API вернул пустую конфигурацию.")
            _protocols(configuration)
            record = {key: value for key, value in entry.items() if key != "is_best"}
            record.update(
                {
                    "platform": response.get("platform"),
                    "expiration_at": response.get("expiration_at"),
                    "configuration": configuration,
                }
            )
            record["share_links"] = _share_links(record)
            outcomes.append((record, None))
            completed += 1
            if progress:
                progress(completed, len(entries), failed)

    records = [record for record, _ in outcomes if record is not None]
    errors = [error for _, error in outcomes if error is not None]
    for error in errors:
        error.pop("is_best", None)
    subscription = {
        key: profile.get(key)
        for key in ("name", "data_limit", "data_usage", "expiration_at")
    }
    return ExportResult(
        subscription=subscription,
        countries=countries,
        records=records,
        errors=errors,
        started_at=started_at,
        finished_at=datetime.now(timezone.utc).isoformat(),
    )
