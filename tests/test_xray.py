import pytest

from sota_3xui_gateway.xray import vless_to_xray
from tests.conftest import TEST_VLESS_UUID, vless


def test_vless_reality_tcp_is_converted_without_losing_parameters():
    result = vless_to_xray(vless("de-fra-01", "192.0.2.10"), "de-test")
    assert result["tag"] == "de-test"
    assert result["protocol"] == "vless"
    vnext = result["settings"]["vnext"][0]
    user = vnext["users"][0]
    assert vnext["address"] == "192.0.2.10"
    assert vnext["port"] == 443
    assert user == {
        "id": TEST_VLESS_UUID,
        "encryption": "none",
        "flow": "xtls-rprx-vision",
    }
    assert result["streamSettings"]["network"] == "tcp"
    assert result["streamSettings"]["security"] == "reality"
    assert result["streamSettings"]["realitySettings"] == {
        "serverName": "example.com",
        "publicKey": "test-public-key",
        "shortId": "abcd",
        "fingerprint": "chrome",
    }


def test_non_tcp_transport_is_rejected():
    with pytest.raises(ValueError, match="TCP/RAW"):
        vless_to_xray({"type": "vless", "transport": {"type": "ws"}}, "test")
