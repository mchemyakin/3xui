import ipaddress
import struct

import pytest

from sota_3xui_gateway.helper_latency import ping_attempt, ping_gateway
from sota_3xui_gateway.helper_sanitize import HelperError
from sota_3xui_gateway.helper_socks5 import (
    ProxyError,
    Socks5Connector,
    TargetConnectError,
    parse_socks5_url,
)


class FakeSocket:
    def __init__(self, incoming):
        self.incoming = bytearray(incoming)
        self.sent = []
        self.timeouts = []
        self.closed = False

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def sendall(self, payload):
        self.sent.append(bytes(payload))

    def recv(self, length):
        length = min(length, 1)
        chunk = bytes(self.incoming[:length])
        del self.incoming[:length]
        return chunk

    def close(self):
        self.closed = True


def reply(atyp=1):
    if atyp == 1:
        bind = b"\x00\x00\x00\x00"
    elif atyp == 4:
        bind = b"\x00" * 16
    else:
        bind = b"\x00"
    return b"\x05\x00\x00" + bytes([atyp]) + bind + b"\x00\x00"


def test_no_auth_ipv4_handshake_and_connect_request():
    connection = FakeSocket(b"\x05\x00" + reply())
    calls = []

    def factory(endpoint, timeout):
        calls.append((endpoint, timeout))
        return connection

    proxy = parse_socks5_url("socks5://127.0.0.1:1080")
    latency = Socks5Connector(proxy, socket_factory=factory, monotonic=lambda: 0.0)(
        "192.0.2.44", 443, 0.600
    )

    assert latency == 0.0
    assert calls == [(("127.0.0.1", 1080), 0.600)]
    assert connection.sent[0] == b"\x05\x01\x00"
    assert connection.sent[1] == (
        b"\x05\x01\x00\x01" + ipaddress.ip_address("192.0.2.44").packed + struct.pack(">H", 443)
    )
    assert connection.closed is True
    assert max(connection.timeouts) <= 0.600


def test_username_password_auth_and_ipv6_atyp():
    connection = FakeSocket(b"\x05\x02\x01\x00" + reply(atyp=4))
    proxy = parse_socks5_url("socks5://fake-user:fake-pass@127.0.0.1:1080")

    Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: connection, monotonic=lambda: 0.0)(
        "2001:db8::1", 80, 0.600
    )

    assert connection.sent[0] == b"\x05\x02\x00\x02"
    assert connection.sent[1] == (
        b"\x01\x09fake-user\x09fake-pass"
    )
    assert connection.sent[2] == (
        b"\x05\x01\x00\x04" + ipaddress.ip_address("2001:db8::1").packed + struct.pack(">H", 80)
    )


def test_domain_uses_remote_dns_atyp_and_domain_bind_reply():
    connection = FakeSocket(b"\x05\x00" + reply(atyp=3))
    proxy = parse_socks5_url("socks5://127.0.0.1:1080")

    Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: connection, monotonic=lambda: 0.0)(
        "example.test", 443, 0.600
    )

    assert connection.sent[1] == (
        b"\x05\x01\x00\x03\x0cexample.test" + struct.pack(">H", 443)
    )
    assert b"example.test" in connection.sent[1]


def test_overall_timeout_includes_proxy_handshake_and_closes():
    now = [0.0]
    connection = FakeSocket(b"\x05\x00" + reply())

    def factory(endpoint, timeout):
        now[0] = 0.590
        return connection

    def slow_recv(length):
        now[0] = 0.610
        return b""

    connection.recv = slow_recv
    proxy = parse_socks5_url("socks5://127.0.0.1:1080")

    with pytest.raises(ProxyError):
        Socks5Connector(proxy, socket_factory=factory, monotonic=lambda: now[0])(
            "192.0.2.1", 443, 0.600
        )
    assert connection.closed is True


def test_auth_and_connect_failures_are_sanitized_proxy_errors():
    auth_failed = FakeSocket(b"\x05\x02\x01\x01")
    proxy = parse_socks5_url("socks5://user:pass@127.0.0.1:1080")
    with pytest.raises(ProxyError) as error:
        Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: auth_failed)(
            "192.0.2.1", 443, 0.600
        )
    assert "user" not in str(error.value)
    assert "pass" not in str(error.value)
    assert auth_failed.closed is True

    connect_failed = FakeSocket(b"\x05\x00\x05\x05\x00\x01" + b"\x00" * 6)
    no_auth = parse_socks5_url("socks5://127.0.0.1:1080")
    with pytest.raises(TargetConnectError):
        Socks5Connector(no_auth, socket_factory=lambda *args, **kwargs: connect_failed)(
            "192.0.2.1", 443, 0.600
        )


def test_socks5_fast_result_preserves_official_early_exit():
    connections = []

    def factory(endpoint, timeout):
        connection = FakeSocket(b"\x05\x00" + reply())
        connections.append(connection)
        return connection

    proxy = parse_socks5_url("socks5://127.0.0.1:1080")
    connector = Socks5Connector(proxy, socket_factory=factory, monotonic=lambda: 0.0)

    assert ping_gateway("192.0.2.9", connector) == 0
    assert len(connections) == 1
    assert connections[0].sent[1].endswith(struct.pack(">H", 443))


@pytest.mark.parametrize("value", [
    "http://127.0.0.1:8080",
    "socks5://127.0.0.1",
    "socks5://127.0.0.1:70000",
    "socks5://[2001:db8::1]:70000",
    "socks5://2001:db8::1:1080",
    "socks5://127.0.0.1:1080/path",
    "socks5://127.0.0.1:1080/?x=1",
    "socks5://:password@127.0.0.1:1080",
    "not-a-url",
])
def test_proxy_url_validation_never_reflects_value(value):
    with pytest.raises(HelperError) as error:
        parse_socks5_url(value)
    assert error.value.code == "invalid_request"
    assert value not in str(error.value)


@pytest.mark.parametrize("url,username,password", [
    ("socks5://[2001:db8::1]:1080", "", ""),
    ("socks5://fake-user:fake-pass@[2001:db8::1]:1080", "fake-user", "fake-pass"),
])
def test_bracketed_ipv6_proxy_endpoint_and_ipv6_target(url, username, password):
    proxy = parse_socks5_url(url)
    assert proxy.host == "2001:db8::1"
    assert proxy.port == 1080
    assert proxy.username == username
    assert proxy.password == password
    incoming = b"\x05\x02\x01\x00" if username else b"\x05\x00"
    connection = FakeSocket(incoming + reply(atyp=4))
    calls = []

    def factory(endpoint, timeout):
        calls.append((endpoint, timeout))
        return connection

    Socks5Connector(proxy, socket_factory=factory, monotonic=lambda: 0.0)(
        "2001:db8::2", 443, 0.600
    )

    assert calls == [(("2001:db8::1", 1080), 0.600)]
    request = connection.sent[-1]
    assert request == (
        b"\x05\x01\x00\x04" + ipaddress.ip_address("2001:db8::2").packed
        + struct.pack(">H", 443)
    )


def test_successful_443_is_returned_when_80_raises_proxy_error():
    calls = []

    def connector(address, port, timeout):
        calls.append(port)
        if port == 80:
            raise ProxyError
        return 93.8

    assert ping_attempt("192.0.2.1", connector) == 93.8
    assert calls == [443, 80]


def test_fast_443_does_not_call_80_and_80_can_replace_failed_443():
    calls = []

    def connector(address, port, timeout):
        calls.append(port)
        if port == 443:
            if len(calls) == 1:
                return 25.0
            raise ProxyError
        return 42.0

    assert ping_attempt("192.0.2.1", connector) == 25.0
    assert calls == [443]
    assert ping_attempt("192.0.2.1", connector) == 42.0
    assert calls == [443, 443, 80]


def test_both_proxy_errors_raise_sanitized_failure_and_direct_semantics_stay_unchanged():
    def proxy_failure(address, port, timeout):
        raise ProxyError

    with pytest.raises(ProxyError) as error:
        ping_attempt("192.0.2.1", proxy_failure)
    assert str(error.value) == ""

    def direct_failure(address, port, timeout):
        raise OSError

    assert ping_attempt("192.0.2.1", direct_failure) is None
    assert ping_attempt(
        "192.0.2.1",
        lambda address, port, timeout: 93.8 if port == 443 else (_ for _ in ()).throw(OSError),
    ) == 93.8


def test_full_proxy_pass_uses_successful_443_without_fallback(tmp_path):
    from tests.test_helper_latency import manager_with_targets

    manager, node_id = manager_with_targets(tmp_path, enabled=True)
    calls = []

    def connector(address, port, timeout):
        calls.append(port)
        if port == 80:
            raise ProxyError
        return 93.8

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url="socks5://127.0.0.1:1080",
    )

    result = manager.refresh()

    assert result["status"] == "success"
    assert result["fallback_from_proxy"] is False
    assert manager.catalog("generation-1")[node_id]["last_success_ms"] == 94
    assert manager.settings_get()["route_mode"] == "proxy"
    assert manager.settings_get()["fallback_active"] is False
    assert calls == [443, 80, 443, 80, 443, 80]


def test_target_connect_reply_timeout_is_node_specific_not_proxy_circuit():
    connection = FakeSocket(b"\x05\x00")
    proxy = parse_socks5_url("socks5://127.0.0.1:1080")

    with pytest.raises(TargetConnectError):
        Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: connection)(
            "192.0.2.1", 443, 0.600
        )
    assert connection.closed is True


def test_target_error_after_preflight_does_not_stop_other_nodes(tmp_path):
    from tests.test_helper_latency import manager_with_targets
    from tests.test_latency_settings import three_proxy_targets

    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)

    def connector(address, port, timeout):
        if address == "192.0.2.3":
            raise TargetConnectError
        return 10.0

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url="socks5://127.0.0.1:1080",
    )

    result = manager.refresh()

    assert result["status"] == "completed_with_errors"
    assert result["tested"] == 3
    assert result["succeeded"] == 2
    assert result["failed"] == 1
    assert result["fallback_from_proxy"] is False
    assert manager.settings_get()["route_mode"] == "proxy"
    assert manager.settings_get()["fallback_active"] is False
    cached = manager.catalog("generation-1")
    assert cached[first_node]["last_success_ms"] == 10
    assert cached["fake-node-2"]["last_success_ms"] == 10
    assert cached["fake-node-3"]["last_attempt_status"] == "error"


def test_infrastructure_proxy_error_after_preflight_still_opens_circuit(tmp_path):
    from tests.test_helper_latency import manager_with_targets
    from tests.test_latency_settings import three_proxy_targets

    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)

    def connector(address, port, timeout):
        if address == "192.0.2.3":
            raise ProxyError
        return 10.0

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url="socks5://127.0.0.1:1080",
    )

    result = manager.refresh()

    assert result["status"] == "proxy_error"
    assert result["fallback_from_proxy"] is False
    assert manager.settings_get()["route_mode"] == "direct"
    assert manager.settings_get()["fallback_active"] is True
    assert manager.settings_get()["last_proxy_error"] == "proxy_circuit_failed"
    assert manager.catalog("generation-1") == {}


def test_proxy_error_stages_are_sanitized():
    proxy = parse_socks5_url("socks5://user:pass@127.0.0.1:1080")

    with pytest.raises(ProxyError) as connect_error:
        Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: (_ for _ in ()).throw(OSError))(
            "192.0.2.1", 443, 0.600
        )
    assert connect_error.value.stage == "proxy_connect"

    auth_failed = FakeSocket(b"\x05\x02\x01\x01")
    with pytest.raises(ProxyError) as auth_error:
        Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: auth_failed)(
            "192.0.2.1", 443, 0.600
        )
    assert auth_error.value.stage == "proxy_auth"

    invalid_protocol = FakeSocket(b"\x04\x00")
    with pytest.raises(ProxyError) as protocol_error:
        Socks5Connector(proxy, socket_factory=lambda *args, **kwargs: invalid_protocol)(
            "192.0.2.1", 443, 0.600
        )
    assert protocol_error.value.stage == "proxy_protocol"

    with pytest.raises(ProxyError) as timeout_error:
        Socks5Connector(proxy, monotonic=iter([0.0, 1.0]).__next__)(
            "192.0.2.1", 443, 0.600
        )
    assert timeout_error.value.stage == "proxy_timeout"
    for error in (connect_error, auth_error, protocol_error, timeout_error):
        assert "user" not in str(error.value)
        assert "pass" not in str(error.value)
        assert "127.0.0.1" not in str(error.value)


def test_proxy_full_pass_uses_four_workers_and_preserves_stage(tmp_path):
    import threading
    import time

    from sota_3xui_gateway.state import _atomic_write, _json_bytes
    from tests.test_helper_latency import manager_with_targets

    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    node_ids = [first_node, *[f"fake-node-{index}" for index in range(2, 25)]]
    targets = {
        node_id: {
            "address": f"192.0.2.{index + 1}",
            "group_id": "group-1",
            "country_id": "LV",
        }
        for index, node_id in enumerate(node_ids)
    }
    _atomic_write(manager.targets.path("generation-1"), _json_bytes({
        "schema_version": 1,
        "generation_id": "generation-1",
        "nodes": node_ids,
        "targets": targets,
    }))
    active = 0
    maximum = 0
    lock = threading.Lock()

    def connector(address, port, timeout):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return 10.0

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url="socks5://127.0.0.1:1080",
    )
    result = manager.refresh()

    assert result["status"] == "success"
    assert result["tested"] == 24
    assert 1 < maximum <= 4
    assert result["next_run_at"] is not None
    assert "proxy_error_stage" not in result


def test_midpass_circuit_result_contains_sanitized_stage(tmp_path):
    from tests.test_helper_latency import manager_with_targets
    from tests.test_latency_settings import three_proxy_targets

    manager, first_node = manager_with_targets(tmp_path, enabled=True)
    three_proxy_targets(manager, first_node)

    def connector(address, port, timeout):
        if address == "192.0.2.3":
            raise ProxyError("proxy_auth")
        return 10.0

    manager.proxy_connector = connector
    manager.settings_set(
        enabled=True,
        proxy_url="socks5://user:pass@127.0.0.1:1080",
    )

    result = manager.refresh()

    assert result["status"] == "proxy_error"
    assert result["proxy_error_stage"] == "proxy_auth"
    assert manager.status()["last_proxy_error_stage"] == "proxy_auth"
    assert "user" not in str(result)
    assert "pass" not in str(result)
    assert "127.0.0.1" not in str(result)
