import asyncio
import io
import json
import zipfile
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.archive import build_archive
from app.exporter import ExportError, export_subscription, normalize_access_key
from tests.conftest import TEST_DEVICE, TEST_KEY


def run_export(api):
    progress = []
    result = asyncio.run(
        export_subscription(
            TEST_KEY,
            TEST_DEVICE,
            progress=lambda *args: progress.append(args),
            transport=api.transport,
        )
    )
    return result, progress


def test_export_deduplicates_gateways_and_builds_links(fake_api):
    result, progress = run_export(fake_api)

    assert len(result.records) == 2
    assert result.errors == []
    assert result.records[0]["country_id"] == 2
    assert result.records[0]["gateway"] == "de-fra-01"
    assert {record["shortname"] for record in result.records} == {"DE"}
    assert all(record["country"] == "Германия" for record in result.records)
    assert len(result.records[0]["share_links"]) == 2
    assert len(result.records[1]["share_links"]) == 1
    assert progress[0] == (0, 2, 0)
    assert progress[-1] == (2, 2, 0)
    assert "profile_url" not in result.subscription

    link = result.records[0]["share_links"][0]["uri"]
    parsed = urlsplit(link)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "vless"
    assert parsed.hostname == "192.0.2.10"
    assert query["security"] == ["reality"]
    assert query["pbk"] == ["test-public-key"]
    assert query["sid"] == ["abcd"]


def test_archive_contains_configs_but_not_subscription_secrets(fake_api):
    result, _ = run_export(fake_api)
    content = build_archive(result)

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        assert len([name for name in names if name.startswith("configs/")]) == 2
        assert "share-links.txt" in names
        assert "sing-box-gateway.json" in names
        assert "3x-ui-gateway.json" in names
        outbounds = json.loads(archive.read("sing-box-outbounds.json"))
        assert len(outbounds) == 3
        assert len({outbound["tag"] for outbound in outbounds}) == 3
        assert all(outbound["tag"] not in {"proxy-1", "proxy-2"} for outbound in outbounds)
        assert outbounds[0]["uuid"] == "11111111-1111-4111-8111-111111111111"
        assert outbounds[1]["password"] == "test-hysteria-password"
        summary = json.loads(archive.read("summary.json"))
        assert summary["gateways_exported"] == 2
        assert summary["protocol_endpoints"] == {"vless": 2, "hysteria2": 1}
        for name in names:
            info = archive.getinfo(name)
            assert (info.external_attr >> 16) & 0o777 == 0o600
            body = archive.read(name)
            assert TEST_KEY.encode() not in body
            assert TEST_DEVICE.encode() not in body
            assert TEST_DEVICE.replace("-", "").encode() not in body
            assert b"profile_url" not in body
            assert b"must-not-be-exported" not in body
            assert b"account.example" not in body


def test_api_transport_error_stops_without_domain_fallback(fake_api):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "meow5g.com":
            raise httpx.ConnectError("blocked", request=request)
        return fake_api.handler(request)

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )

    assert calls == ["meow5g.com"]


@pytest.mark.parametrize(
    ("path", "stage", "expected_calls"),
    [
        (
            "/api/v1/public/subscription/profile",
            "profile",
            [("meow5g.com", "/api/v1/public/subscription/profile")],
        ),
        (
            "/api/v1/public/connection/list",
            "connection_list",
            [
                ("meow5g.com", "/api/v1/public/subscription/profile"),
                ("meow5g.com", "/api/v1/public/connection/list"),
            ],
        ),
    ],
)
def test_http_408_has_stage_30s_timeout_and_single_retry(
    fake_api, path, stage, expected_calls, monkeypatch
):
    calls = []
    sleeps = []

    async def instant_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    def handler(request):
        calls.append(request)
        if request.url.path == path:
            return httpx.Response(408, json={"error": f"timeout {TEST_KEY}"})
        return fake_api.handler(request)

    with pytest.raises(ExportError) as error:
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )

    message = str(error.value)
    assert "Временный timeout API" in message
    assert f"этапе {stage} (HTTP 408)" in message
    assert "Один автоматический повтор запроса также не удался" in message
    assert TEST_KEY not in message
    assert [(request.url.host, request.url.path) for request in calls] == [
        *expected_calls, expected_calls[-1],
    ]
    assert sleeps == [3.0]
    for request in calls:
        assert request.extensions["timeout"] == {
            "connect": 30.0,
            "read": 30.0,
            "write": 30.0,
            "pool": 30.0,
        }


def test_http_408_succeeds_after_single_retry(fake_api, monkeypatch):
    attempts = []

    async def instant_sleep(delay):
        pass

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    def handler(request):
        if request.url.path == "/api/v1/public/subscription/profile":
            attempts.append(request)
            if len(attempts) == 1:
                return httpx.Response(408)
        return fake_api.handler(request)

    result = asyncio.run(
        export_subscription(
            TEST_KEY,
            TEST_DEVICE,
            progress=lambda *args: None,
            transport=httpx.MockTransport(handler),
        )
    )

    assert len(attempts) == 2
    assert len(result.records) == 2


def test_api_error_does_not_echo_access_key():
    def handler(request):
        return httpx.Response(401, json={"error": f"bad key {TEST_KEY}"})

    with pytest.raises(ExportError) as error:
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    assert TEST_KEY not in str(error.value)
    assert "401" in str(error.value)


def test_redirects_are_not_followed():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://evil.example/collect"})

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                base_urls=("https://meow5g.com",),
                transport=httpx.MockTransport(handler),
            )
        )
    assert calls == ["meow5g.com"]


def test_invalid_access_key_is_rejected():
    with pytest.raises(ExportError):
        normalize_access_key("not-a-uuid")


def test_xray_outbounds_preserve_vless_reality_parameters(fake_api):
    result, _ = run_export(fake_api)
    content = build_archive(result)

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        outbounds = json.loads(archive.read("xray-outbounds.json"))
        assert len(outbounds) == 2
        assert len({outbound["tag"] for outbound in outbounds}) == 2
        assert all(outbound["protocol"] == "vless" for outbound in outbounds)
        first = outbounds[0]
        vnext = first["settings"]["vnext"][0]
        user = vnext["users"][0]
        reality = first["streamSettings"]["realitySettings"]
        assert vnext["address"] == "192.0.2.10"
        assert vnext["port"] == 443
        assert user["id"] == "11111111-1111-4111-8111-111111111111"
        assert user["encryption"] == "none"
        assert user["flow"] == "xtls-rprx-vision"
        assert first["streamSettings"]["network"] == "tcp"
        assert first["streamSettings"]["security"] == "reality"
        assert reality == {
            "serverName": "example.com",
            "publicKey": "test-public-key",
            "shortId": "abcd",
            "fingerprint": "chrome",
        }
        summary = json.loads(archive.read("summary.json"))
        assert summary["xray_outbounds"] == 2
        assert summary["xray_compatibility"]["tested_core"] == "1.8.1"
        assert summary["xray_compatibility"]["network"] == "tcp"


def test_xray_converter_rejects_non_tcp_transport():
    from app.xray import vless_to_xray

    with pytest.raises(ValueError, match="TCP/RAW"):
        vless_to_xray({"type": "vless", "transport": {"type": "ws"}}, "test")


def test_non_unit_concurrency_is_rejected_before_requests(fake_api):
    with pytest.raises(ValueError, match="concurrency=1"):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                concurrency=2,
                transport=fake_api.transport,
            )
        )
    assert fake_api.requests == []


def test_node_requests_are_serial(fake_api):
    active = 0
    max_active = 0

    async def handler(request):
        nonlocal active, max_active
        if request.url.path != "/api/v1/public/connection/connect":
            return fake_api.handler(request)
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        response = fake_api.handler(request)
        active -= 1
        return response

    result = asyncio.run(
        export_subscription(
            TEST_KEY,
            TEST_DEVICE,
            transport=httpx.MockTransport(handler),
        )
    )
    assert len(result.records) == 2
    assert max_active == 1


def test_two_second_delay_between_nodes(fake_api, monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("app.exporter.asyncio.sleep", fake_sleep)
    result, _ = run_export(fake_api)
    assert len(result.records) == 2
    assert delays == [2.0]


def test_node_http_error_stops_remaining_requests(fake_api):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/api/v1/public/connection/connect":
            return httpx.Response(401, json={"error": "stop"})
        return fake_api.handler(request)

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    connect_calls = [
        request
        for request in calls
        if request.url.path == "/api/v1/public/connection/connect"
    ]
    assert len(connect_calls) == 1
    assert {request.url.host for request in calls} == {"meow5g.com"}


def test_node_transport_error_stops_remaining_requests(fake_api):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/api/v1/public/connection/connect":
            raise httpx.ConnectError("blocked", request=request)
        return fake_api.handler(request)

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    connect_calls = [
        request
        for request in calls
        if request.url.path == "/api/v1/public/connection/connect"
    ]
    assert len(connect_calls) == 1
    assert {request.url.host for request in calls} == {"meow5g.com"}


def test_connection_list_error_has_no_domain_fallback(fake_api):
    calls = []

    def handler(request):
        calls.append((request.url.host, request.url.path))
        if request.url.path == "/api/v1/public/connection/list":
            return httpx.Response(503, json={"error": "stop"})
        return fake_api.handler(request)

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    assert calls == [
        ("meow5g.com", "/api/v1/public/subscription/profile"),
        ("meow5g.com", "/api/v1/public/connection/list"),
    ]


def test_invalid_json_has_no_domain_fallback():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, content=b"{")

    with pytest.raises(ExportError):
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    assert calls == ["meow5g.com"]


def test_rate_limit_has_no_domain_fallback():
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(429, json={"error": "stop"})

    with pytest.raises(ExportError) as error:
        asyncio.run(
            export_subscription(
                TEST_KEY,
                TEST_DEVICE,
                transport=httpx.MockTransport(handler),
            )
        )
    assert "429" in str(error.value)
    assert calls == ["meow5g.com"]
