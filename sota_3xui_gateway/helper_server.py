from __future__ import annotations

import json
import os
import socket
import stat
import struct
from pathlib import Path
from typing import Any, Callable

from .helper_api import HelperAPI
from .helper_sanitize import HelperError, json_object

if os.name == "posix":
    import grp
    import pwd

SOCKET_PATH = Path("/run/sota-3xui-helper/control.sock")
CONTROL_GROUP = "control"
EXPECTED_USER = "sotaexport"
MAX_REQUEST_BYTES = 72 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 20.0


def peer_uid(connection: socket.socket) -> int:
    if os.name != "posix" or not hasattr(socket, "SO_PEERCRED"):
        raise HelperError("unauthorized")
    credentials = connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
    )
    pid, uid, gid = struct.unpack("3i", credentials)
    if pid < 0 or gid < 0:
        raise HelperError("unauthorized")
    return uid


def _receive_exact(connection: socket.socket, length: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < length:
        chunk = connection.recv(length - len(chunks))
        if not chunk:
            raise HelperError("protocol_error")
        chunks.extend(chunk)
    return bytes(chunks)


def _error_response(request_id: Any, code: str) -> dict[str, Any]:
    return {
        "id": request_id,
        "ok": False,
        "error": HelperError(code).to_dict(),
    }


def handle_connection(
    connection: socket.socket,
    api: HelperAPI,
    *,
    expected_uid: int,
    uid_reader: Callable[[socket.socket], int] = peer_uid,
    max_request_bytes: int = MAX_REQUEST_BYTES,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
) -> None:
    request_id = None
    try:
        connection.settimeout(REQUEST_TIMEOUT_SECONDS)
        if uid_reader(connection) != expected_uid:
            raise HelperError("unauthorized")
        header = _receive_exact(connection, 4)
        length = struct.unpack(">I", header)[0]
        if length == 0 or length > max_request_bytes:
            raise HelperError("request_too_large")
        body = _receive_exact(connection, length)
        try:
            request = json.loads(body, object_pairs_hook=json_object)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
            raise HelperError("invalid_request") from None
        if isinstance(request, dict):
            candidate_id = request.get("id")
            if (
                not isinstance(candidate_id, bool)
                and isinstance(candidate_id, (str, int))
                and (not isinstance(candidate_id, str) or len(candidate_id) <= 128)
            ):
                request_id = candidate_id
        response = api.handle(request)
    except HelperError as exc:
        response = {"id": request_id, "ok": False, "error": exc.to_dict()}
    except (OSError, socket.timeout):
        response = _error_response(request_id, "protocol_error")
    except Exception:
        response = _error_response(request_id, "internal_error")
    try:
        payload = json.dumps(
            response, ensure_ascii=False, sort_keys=True, allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(payload) > max_response_bytes:
            payload = json.dumps(
                _error_response(request_id, "request_too_large"),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        connection.sendall(struct.pack(">I", len(payload)) + payload)
    except (OSError, TypeError, ValueError):
        return


class HelperServer:
    def __init__(
        self,
        api: HelperAPI,
        *,
        expected_uid: int,
        socket_path: Path = SOCKET_PATH,
        control_group: str = CONTROL_GROUP,
    ) -> None:
        self.api = api
        self.expected_uid = expected_uid
        self.socket_path = Path(socket_path)
        self.control_group = control_group
        self._socket: socket.socket | None = None

    def bind(self) -> None:
        if os.name != "posix":
            raise RuntimeError("The root helper requires a POSIX Unix stream socket")
        group_id = grp.getgrnam(self.control_group).gr_gid
        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if parent.is_symlink():
            raise RuntimeError("Helper socket directory must not be a symlink")
        os.chown(parent, 0, group_id)
        os.chmod(parent, 0o750)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            mode = self.socket_path.lstat().st_mode
            if not stat.S_ISSOCK(mode):
                raise RuntimeError("Refusing to replace a non-socket helper path")
            self.socket_path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(self.socket_path))
            os.chown(self.socket_path, 0, group_id)
            os.chmod(self.socket_path, 0o660)
            listener.listen(16)
            listener.settimeout(None)
        except Exception:
            listener.close()
            raise
        self._socket = listener

    def use_systemd_socket(self) -> None:
        listen_pid = os.environ.get("LISTEN_PID")
        listen_fds = os.environ.get("LISTEN_FDS")
        if listen_pid != str(os.getpid()) or listen_fds != "1":
            raise RuntimeError("Expected exactly one systemd helper socket")
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=3)

    def serve_forever(self) -> None:
        if self._socket is None:
            self.bind()
        assert self._socket is not None
        while True:
            connection, _ = self._socket.accept()
            try:
                handle_connection(
                    connection, self.api, expected_uid=self.expected_uid
                )
            finally:
                connection.close()

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None


def main() -> int:
    expected_uid = pwd.getpwnam(EXPECTED_USER).pw_uid
    latency_options = {
        "latency_enabled": os.environ.get("SOTA_HELPER_LATENCY_ENABLED") == "1"
    }
    if "SOTA_HELPER_LATENCY_DEFAULT_ENABLED" in os.environ:
        latency_options["latency_default_enabled"] = (
            os.environ["SOTA_HELPER_LATENCY_DEFAULT_ENABLED"] == "1"
        )
    api = HelperAPI(**latency_options)
    server = HelperServer(api, expected_uid=expected_uid)
    if os.environ.get("LISTEN_FDS"):
        server.use_systemd_socket()
    try:
        api.latency.start_scheduler()
        if os.environ.get("SOTA_DEVICE_IDLE_WATCHDOG") == "1":
            api.device_lifecycle.start_watchdog()
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        api.latency.stop_scheduler()
        api.device_lifecycle.stop_watchdog()
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
