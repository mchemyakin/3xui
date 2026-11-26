import pytest

TEST_VLESS_UUID = "11111111-1111-4111-8111-111111111111"


def vless(gateway, address):
    return {
        "tag": f"{gateway}-vless-test",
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
            "reality": {"enabled": True, "public_key": "test-public-key", "short_id": "abcd"},
        },
    }


def hysteria(gateway, address):
    return {
        "tag": f"{gateway}-hysteria2-test",
        "type": "hysteria2",
        "server": address,
        "server_port": 443,
        "password": "test-hysteria-password",
        "tls": {"enabled": True, "server_name": "example.org", "alpn": ["h3"]},
    }


@pytest.fixture
def fake_api():
    sources = []
    for index, gateway in enumerate(("de-fra-01", "de-fra-02")):
        outbounds = [vless(gateway, f"192.0.2.{10 + index}")]
        if index == 0:
            outbounds.append(hysteria(gateway, "198.51.100.10"))
        sources.append({
            "record": {
                "country_id": 2,
                "country": "Германия",
                "shortname": "DE",
                "listed_address": f"192.0.2.{10 + index}",
                "configuration": {"outbounds": []},
            },
            "outbounds": outbounds,
        })
    return sources
