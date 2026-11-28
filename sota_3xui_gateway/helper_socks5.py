from __future__ import annotations

import ipaddress
import socket
import struct
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

from .helper_sanitize import HelperError


class ProxyError(RuntimeError):
    def __init__(self, stage: str = "proxy_protocol") -> None:
        self.stage = stage
        super().__init__()


class TargetConnectError(ProxyError):
    def __init__(self, stage: str = "target_connect") -> None:
        super().__init__(stage)


@dataclass(frozen=True, slots=True)
class Socks5Proxy:
    host: str = field(repr=False)
    port: int
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)


def parse_socks5_url(value: Any) -> Socks5Proxy:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise HelperError("invalid_request")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise HelperError("invalid_request")
    try:
        parsed = urllib.parse.urlsplit(value)
        if (
            parsed.scheme != "socks5"
            or not parsed.hostname
            or parsed.port is None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        username = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
        if len(username.encode("utf-8")) > 255 or len(password.encode("utf-8")) > 255:
            raise ValueError
        if password and not username:
            raise ValueError
        if not 1 <= parsed.port <= 65535:
            raise ValueError
        host = parsed.hostname
        if len(host) > 253 or any(character in host for character in "/?#@"):
            raise ValueError
        return Socks5Proxy(host, parsed.port, username, password)
    except (ValueError, UnicodeError):
        raise HelperError("invalid_request") from None


class Socks5Connector:
    def __init__(
        self,
        proxy: Socks5Proxy,
        *,
        socket_factory: Callable[..., Any] = socket.create_connection,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.proxy = proxy
        self.socket_factory = socket_factory
        self.monotonic = monotonic

    def __call__(self, address: str, port: int, timeout: float) -> float:
        started = self.monotonic()
        deadline = started + timeout
        connection = None
        try:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise ProxyError("proxy_timeout")
            try:
                connection = self.socket_factory(
                    (self.proxy.host, self.proxy.port), timeout=remaining
                )
            except TimeoutError:
                raise ProxyError("proxy_timeout") from None
            except OSError:
                raise ProxyError("proxy_connect") from None
            self._set_timeout(connection, deadline)
            if self.proxy.username:
                connection.sendall(b"\x05\x02\x00\x02")
            else:
                connection.sendall(b"\x05\x01\x00")
            version, method = self._receive_exact(connection, 2, deadline)
            if version != 5 or method not in {0, 2}:
                raise ProxyError
            if method == 2:
                if not self.proxy.username:
                    raise ProxyError("proxy_auth")
                username = self.proxy.username.encode("utf-8")
                password = self.proxy.password.encode("utf-8")
                connection.sendall(
                    bytes([1, len(username)]) + username + bytes([len(password)]) + password
                )
                auth_version, status = self._receive_exact(connection, 2, deadline)
                if auth_version != 1 or status != 0:
                    raise ProxyError("proxy_auth")
            elif self.proxy.username:
                raise ProxyError("proxy_auth")
            try:
                connection.sendall(self._connect_request(address, port))
                self._set_timeout(connection, deadline, TargetConnectError)
                version, reply, reserved, atyp = self._receive_exact(
                    connection, 4, deadline, TargetConnectError
                )
                if version != 5 or reserved != 0:
                    raise ProxyError
                if atyp == 1:
                    self._receive_exact(connection, 4, deadline, TargetConnectError)
                elif atyp == 4:
                    self._receive_exact(connection, 16, deadline, TargetConnectError)
                elif atyp == 3:
                    length = self._receive_exact(connection, 1, deadline, TargetConnectError)[0]
                    self._receive_exact(connection, length, deadline, TargetConnectError)
                else:
                    raise ProxyError
                self._receive_exact(connection, 2, deadline, TargetConnectError)
                if reply != 0:
                    raise TargetConnectError
                elapsed = self.monotonic() - started
                if elapsed < 0 or elapsed > timeout:
                    raise TargetConnectError
                return elapsed * 1000
            except (OSError, ValueError, UnicodeError, struct.error):
                raise TargetConnectError from None
        except ProxyError:
            raise
        except (OSError, ValueError, UnicodeError, struct.error):
            raise ProxyError from None
        finally:
            if connection is not None:
                connection.close()

    def _set_timeout(
        self, connection: Any, deadline: float, error_type: type[Exception] = ProxyError
    ) -> None:
        remaining = deadline - self.monotonic()
        if remaining <= 0:
            stage = "target_connect" if issubclass(error_type, TargetConnectError) else "proxy_timeout"
            raise error_type(stage)
        connection.settimeout(remaining)

    def _receive_exact(
        self,
        connection: Any,
        length: int,
        deadline: float,
        error_type: type[Exception] = ProxyError,
    ) -> bytes:
        result = bytearray()
        while len(result) < length:
            self._set_timeout(connection, deadline, error_type)
            chunk = connection.recv(length - len(result))
            if not chunk:
                raise error_type
            result.extend(chunk)
        return bytes(result)

    @staticmethod
    def _connect_request(address: str, port: int) -> bytes:
        if not 1 <= port <= 65535:
            raise TargetConnectError
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            try:
                encoded = address.encode("idna")
            except UnicodeError:
                raise TargetConnectError from None
            if not 1 <= len(encoded) <= 255:
                raise TargetConnectError
            target = bytes([3, len(encoded)]) + encoded
        else:
            if parsed.version == 4:
                target = b"\x01" + parsed.packed
            else:
                target = b"\x04" + parsed.packed
        return b"\x05\x01\x00" + target + struct.pack(">H", port)
