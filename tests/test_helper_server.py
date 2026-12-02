import base64
import io
import json
import sqlite3
import struct
import time
import zipfile
from pathlib import Path

from sota_3xui_gateway.helper_api import BackupManager
from sota_3xui_gateway.helper_server import handle_connection
from sota_3xui_gateway.xui import XuiApi


ROOT = Path(__file__).resolve().parents[1]


class FakeConnection:
    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.outgoing = bytearray()
        self.timeout = None
        self.closed = False

    def settimeout(self, timeout):
        self.timeout = timeout

    def recv(self, length):
        chunk = bytes(self.incoming[:length])
        del self.incoming[:length]
        return chunk

    def sendall(self, content):
        self.outgoing.extend(content)


class FakeAPI:
    def __init__(self):
        self.requests = []

    def handle(self, request):
        self.requests.append(request)
        if type(request.get("version")) is not int or request.get("version") != 1:
            return {
                "id": request.get("id"),
                "ok": False,
                "error": {"code": "invalid_request", "message": "invalid"},
            }
        if request.get("method") == "explode":
            raise RuntimeError("secret-payload-must-not-leak")
        return {
            "id": request["id"],
            "ok": True,
            "result": {"method": request["method"]},
        }


def frame(document):
    payload = json.dumps(document).encode()
    return struct.pack(">I", len(payload)) + payload


def response(connection):
    length = struct.unpack(">I", connection.outgoing[:4])[0]
    return json.loads(connection.outgoing[4:4 + length])


def test_length_prefixed_protocol_and_timeout():
    connection = FakeConnection(frame({
        "version": 1, "id": "web-42", "method": "system.status", "params": {},
    }))
    api = FakeAPI()

    handle_connection(connection, api, expected_uid=123, uid_reader=lambda connection: 123)

    assert response(connection) == {
        "id": "web-42", "ok": True, "result": {"method": "system.status"},
    }
    assert connection.timeout == 20.0
    assert api.requests[0]["id"] == "web-42"


def test_peer_uid_is_checked_before_request_is_dispatched():
    connection = FakeConnection(frame({
        "version": 1, "id": 1, "method": "system.status", "params": {},
    }))
    api = FakeAPI()

    handle_connection(connection, api, expected_uid=123, uid_reader=lambda connection: 999)

    assert response(connection)["error"]["code"] == "unauthorized"
    assert api.requests == []


def test_oversized_zero_and_truncated_frames_fail_closed():
    for incoming, expected in (
        (struct.pack(">I", 100) + b"ignored", "request_too_large"),
        (struct.pack(">I", 0), "request_too_large"),
        (struct.pack(">I", 10) + b"{}", "protocol_error"),
    ):
        connection = FakeConnection(incoming)
        api = FakeAPI()
        handle_connection(
            connection, api, expected_uid=1, uid_reader=lambda connection: 1,
            max_request_bytes=64,
        )
        assert response(connection)["error"]["code"] == expected
        assert api.requests == []


def test_duplicate_json_keys_and_bad_versions_are_rejected():
    duplicate = (
        b'{"version":1,"id":"r","method":"system.status",'
        b'"method":"client.list","params":{}}'
    )
    connection = FakeConnection(struct.pack(">I", len(duplicate)) + duplicate)
    api = FakeAPI()
    handle_connection(connection, api, expected_uid=1, uid_reader=lambda connection: 1)
    assert response(connection)["error"]["code"] == "invalid_request"
    assert api.requests == []

    bad_version = FakeConnection(frame({
        "version": True, "id": "r", "method": "system.status", "params": {},
    }))
    handle_connection(bad_version, api, expected_uid=1, uid_reader=lambda connection: 1)
    assert response(bad_version)["error"]["code"] == "invalid_request"


def test_internal_errors_never_include_exception_payload():
    connection = FakeConnection(frame({
        "version": 1, "id": "r", "method": "explode",
        "params": {"secret": "secret-payload-must-not-leak"},
    }))
    api = FakeAPI()

    handle_connection(connection, api, expected_uid=1, uid_reader=lambda connection: 1)

    result = response(connection)
    assert result["error"]["code"] == "internal_error"
    assert "secret-payload" not in json.dumps(result)


def test_deploy_socket_and_service_are_hardened_without_timers():
    socket_unit = (ROOT / "deploy" / "sota-3xui-helper.socket").read_text()
    service_unit = (ROOT / "deploy" / "sota-3xui-helper.service").read_text()
    assert "ListenStream=/run/sota-3xui-helper/control.sock" in socket_unit
    assert "SocketUser=root" in socket_unit
    assert "SocketGroup=control" in socket_unit
    assert "SocketMode=0660" in socket_unit
    assert "User=root" in service_unit
    assert "Environment=SOTA_HELPER_LATENCY_ENABLED=1" in service_unit
    assert "Environment=SOTA_HELPER_LATENCY_DEFAULT_ENABLED=0" in service_unit
    assert "Restart=no" in service_unit
    assert "NoNewPrivileges=yes" in service_unit
    assert "ProtectSystem=strict" in service_unit
    assert "PrivateTmp=yes" in service_unit
    assert "ExecStartPre=/bin/chown root:control /run/sota-3xui-helper" in service_unit
    assert "ReadWritePaths=/var/lib/sota-3xui-gateway /var/lib/sota-devices /etc/sota-sing-box /etc/sota-xray-custom /etc/sota-xray-latency /run/sota-3xui-helper" in service_unit
    sing_box_unit = (ROOT / "deploy" / "sota-sing-box.service").read_text()
    assert "StartLimitIntervalSec=0" in sing_box_unit
    assert "Restart=no" in sing_box_unit
    assert not list((ROOT / "deploy").glob("*.timer"))


def test_backup_export_import_delete_roundtrip_and_archive_guards(tmp_path):
    root = tmp_path / "backups"
    manager = BackupManager(root)
    source = root / "apply-test"
    source.mkdir(parents=True)
    (source / "config.json").write_text('{"fake":"config"}', encoding="utf-8")
    (source / "sing-box-gateway.json").write_text('{"fake":"sing"}', encoding="utf-8")

    exported = manager.export("apply-test")
    content = base64.b64decode(exported["content_base64"], validate=True)
    imported = manager.import_archive(content)

    assert imported["backup_id"].startswith("import-")
    assert imported["has_xray_config"] is True
    assert imported["has_sing_box_config"] is True
    restored = root / imported["backup_id"]
    assert (restored / "config.json").read_text() == '{"fake":"config"}'
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.read("sing-box-gateway.json") == b'{"fake":"sing"}'
    assert manager.delete(imported["backup_id"])["deleted"] is True
    assert not restored.exists()

    unsafe = io.BytesIO()
    with zipfile.ZipFile(unsafe, "w") as archive:
        archive.writestr("../escape", "bad")
    try:
        manager.import_archive(unsafe.getvalue())
    except Exception as error:
        assert getattr(error, "code") == "validation_failed"
    else:
        raise AssertionError("unsafe archive accepted")


def test_backup_manager_uses_online_sqlite_and_returns_no_paths(tmp_path):
    database = tmp_path / "x-ui.db"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE fake (value TEXT)")
    connection.execute("INSERT INTO fake VALUES ('fake-online-value')")
    connection.commit()
    xray = tmp_path / "config.json"
    xray.write_text('{"fake":"xray"}', encoding="utf-8")
    sing_box = tmp_path / "sing-box.json"
    sing_box.write_text('{"fake":"sing-box"}', encoding="utf-8")
    manager = BackupManager(
        tmp_path / "backups",
        database_path=database,
        xray_config_path=xray,
        sing_box_config_path=sing_box,
    )

    created = manager.create()

    assert created["has_database"] is True
    assert created["has_xray_config"] is True
    assert created["has_sing_box_config"] is True
    backup_dir = tmp_path / "backups" / created["backup_id"]
    copied = sqlite3.connect(backup_dir / "x-ui.db")
    assert copied.execute("SELECT value FROM fake").fetchall() == [("fake-online-value",)]
    copied.close()
    connection.close()
    assert (backup_dir / "sing-box-gateway.json").read_bytes() == sing_box.read_bytes()
    assert manager.list() == [created]
    assert str(tmp_path) not in json.dumps(created)


def test_update_client_uses_official_full_object_endpoint(monkeypatch):
    calls = []

    def fake_request(self, path, *, method="GET", payload=None, form=None, csrf=None):
        calls.append((path, method, payload, form, csrf))
        return {"success": True}

    monkeypatch.setattr(XuiApi, "_request", fake_request)
    api = XuiApi.__new__(XuiApi)
    api._logged_in = True
    api._auth_acquired_at = time.monotonic()
    api._csrf = "fake-csrf"
    client = {
        "id": "00000000-0000-4000-8000-000000000001",
        "email": "fake-device",
        "subId": "fake-subscription",
        "enable": False,
        "expiryTime": 0,
    }

    api.update_client(42, client)

    assert calls == [(
        "panel/api/clients/update/fake-device?inboundIds=42", "POST",
        client, None, "fake-csrf",
    )]


def test_update_inbound_uses_official_full_object_endpoint(monkeypatch):
    calls = []

    def fake_request(self, path, *, method="GET", payload=None, form=None, csrf=None):
        calls.append((path, method, payload, form, csrf))
        return {"success": True}

    monkeypatch.setattr(XuiApi, "_request", fake_request)
    api = XuiApi.__new__(XuiApi)
    api._logged_in = True
    api._auth_acquired_at = time.monotonic()
    api._csrf = "fake-csrf"
    inbound = {
        "id": 42,
        "remark": "group-1",
        "settings": '{"clients":[{"email":"sota-3xui-group-1-client"}]}',
        "port": 18501,
    }

    api.update_inbound(42, inbound)

    assert calls == [(
        "panel/api/inbounds/update/42", "POST", inbound, None, "fake-csrf",
    )]
