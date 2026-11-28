import os
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

TEST_KEY = "00000000-0000-4000-8000-000000000001"
TEST_DEVICE = "00000000-0000-4000-8000-000000000002"
TEST_VLESS_UUID = "11111111-1111-4111-8111-111111111111"

os.environ.setdefault("SOTA_DEVICE_ID", TEST_DEVICE)

COUNTRIES = [
    {
        "id": 8,
        "name": "Лучший сервер",
        "shortname": "BST",
        "is_best": False,
        "gateways": [{"name": "de-fra-01", "address": "192.0.2.10"}],
    },
    {
        "id": 2,
        "name": "Германия",
        "shortname": "DE",
        "is_best": True,
        "gateways": [
            {"name": "de-fra-01", "address": "192.0.2.10"},
            {"name": "de-fra-02", "address": "192.0.2.11"},
        ],
    },
]


def configuration_for(gateway: str, include_hysteria: bool = True) -> dict:
    address = "192.0.2.10" if gateway == "de-fra-01" else "192.0.2.11"
    outbounds = [
        {
            "tag": "proxy-1",
            "type": "vless",
            "server": address,
            "server_port": 443,
            "uuid": TEST_VLESS_UUID,
            "flow": "xtls-rprx-vision",
            "transport": {},
            "tls": {
                "enabled": True,
                "server_name": "example.com",
                "utls": {"enabled": True, "fingerprint": "chrome"},
                "reality": {
                    "enabled": True,
                    "public_key": "test-public-key",
                    "short_id": "abcd",
                },
            },
        }
    ]
    if include_hysteria:
        outbounds.append(
            {
                "tag": "proxy-2",
                "type": "hysteria2",
                "server": address.replace("192.0.2", "198.51.100"),
                "server_port": 443,
                "password": "test-hysteria-password",
                "tls": {"enabled": True, "server_name": "example.org", "alpn": ["h3"]},
            }
        )
    return {"outbounds": outbounds}


@pytest.fixture
def fake_api():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["X-Access-Key"] == TEST_KEY
        assert request.headers["X-HWID"] == TEST_DEVICE.replace("-", "")
        assert request.url.path.startswith("/api/v1/public/")
        if request.url.path == "/api/v1/public/subscription/profile":
            return httpx.Response(
                200,
                json={
                    "name": "Test key",
                    "data_limit": 0,
                    "data_usage": 0,
                    "expiration_at": "2030-01-01T00:00:00Z",
                    "profile_url": "https://account.example/?auth-token=must-not-be-exported",
                },
            )
        if request.url.path == "/api/v1/public/connection/list":
            return httpx.Response(200, json=COUNTRIES)
        if request.url.path == "/api/v1/public/connection/connect":
            query = parse_qs(request.url.query.decode())
            gateway = query["gateway_name"][0]
            if gateway == "de-fra-01" and query["gate_id"] != ["2"]:
                return httpx.Response(400, json={"error": "wrong location"})
            return httpx.Response(
                200,
                json={
                    "platform": "singbox",
                    "expiration_at": None,
                    "configuration": configuration_for(
                        gateway,
                        include_hysteria=gateway != "de-fra-02",
                    ),
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    return SimpleNamespace(
        handler=handler,
        transport=httpx.MockTransport(handler),
        requests=requests,
    )
