import copy
import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import TEST_DEVICE
from tests.test_api import PROXY_HEADERS, PROXY_TOKEN, secure_client

RAW_TOKEN = "fake-broker-raw-token-for-tests-only"
OPERATION_ID = "broker-operation-1"


def token_dto(**changes):
    result = {
        "token_id": "token-1",
        "export_id": "export-1",
        "client_id": "client-1",
        "scope": {"group_ids": ["group-1", "group-2"], "formats": ["raw", "xray.json", "sing-box.json"]},
        "digest_sha256": hashlib.sha256(RAW_TOKEN.encode("ascii")).hexdigest(),
        "created_at": "2029-01-01T00:00:00Z",
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked_at": None,
    }
    result.update(changes)
    return result


def client_dto(**changes):
    result = {
        "client_id": "client-1",
        "server_id": "server-1",
        "display_name": "Client",
        "group_id": "group-1",
        "group_ids": ["group-1", "group-2"],
        "enabled": True,
        "traffic_limit_bytes": 0,
        "expiry_at": "2030-01-01T00:00:00Z",
        "limit_ip": 0,
        "traffic": {"up": 1, "down": 2, "total": 0},
        "uuid": "must-not-be-returned",
        "subId": "must-not-be-returned",
    }
    result.update(changes)
    return result


class FakeHelper:
    def __init__(self):
        self.calls = []
        self.tokens = [token_dto()]
        self.clients = [client_dto()]

    async def call(self, method, params=None):
        params = copy.deepcopy(params or {})
        self.calls.append((method, params))
        if method == "broker.server.list":
            return {"servers": [{"server_id": "server-1", "display_name": "Server", "secret": "drop"}]}
        if method == "broker.server.create":
            return {
                "server": {"server_id": "server-1", "display_name": params["display_name"]},
                "changed": True,
                "backup_id": "backup-1",
            }
        if method == "broker.client.list":
            return {"clients": copy.deepcopy(self.clients)}
        if method == "broker.client.create":
            return {"client": client_dto(), "created": True, "backup_id": "backup-2"}
        if method in {"broker.client.attach", "broker.client.detach"}:
            return {
                "client_id": params["client_id"],
                "group_ids": params["group_ids"],
                "changed": True,
                "backup_id": "backup-3",
            }
        if method == "broker.client.update":
            return {"client_id": params["client_id"], "changed": True, "backup_id": "backup-4"}
        if method == "broker.client.revoke":
            return {
                "client_id": params["client_id"],
                "revoked_tokens": 1,
                "changed": True,
                "backup_id": "backup-5",
            }
        if method == "broker.client.delete":
            return {
                "client_id": params["client_id"],
                "deleted": True,
                "revoked_tokens": 1,
                "backup_id": "backup-5",
            }
        if method == "broker.token.list":
            return {"tokens": copy.deepcopy(self.tokens)}
        if method in {"broker.token.create", "broker.token.rotate"}:
            token = token_dto(
                scope={"group_ids": params["group_ids"], "formats": sorted(params["formats"])}
                if method == "broker.token.create"
                else self.tokens[0]["scope"],
                digest_sha256=params["digest"],
                expires_at=params["expires_at"],
            )
            return {"token": token, "changed": True, "backup_id": "backup-6"}
        if method == "broker.token.revoke":
            return {"token_id": params["token_id"], "revoked": True, "backup_id": "backup-7"}
        if method == "broker.render":
            format_name = params["format"]
            if format_name == "raw":
                content = (
                    "vless://fake-uuid@example.com:443?pbk=fake-key#group-1\n"
                    "vless://fake-uuid@example.com:444?pbk=fake-key#group-2\n"
                )
            else:
                content = json.dumps({
                    "groups": [
                        {"group_id": "group-1", "config": {"secret": "one"}},
                        {"group_id": "group-2", "config": {"secret": "two"}},
                    ]
                })
            return {"client_id": "client-1", "format": format_name, "content": content}
        raise AssertionError(method)


def make_application(helper):
    return create_app(
        device_id=TEST_DEVICE, helper_client=helper, proxy_token=PROXY_TOKEN
    )


def assert_admin_sanitized(response):
    assert "must-not-be-returned" not in response.text
    assert "digest" not in response.text
    assert "subId" not in response.text
    assert "uuid" not in response.text
    assert "vless://" not in response.text


def test_broker_admin_crud_operation_ids_and_sanitized_dto():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        assert client.get("/api/admin/broker/servers").status_code == 200
        response = client.post(
            "/api/admin/broker/servers",
            json={"display_name": "Server", "operation_id": OPERATION_ID},
        )
        assert response.status_code == 200
        assert helper.calls[-1][0] == "broker.server.create"
        assert_admin_sanitized(response)

        payload = {
            "group_id": "group-1",
            "group_ids": ["group-1", "group-2"],
            "display_name": "Client",
            "traffic_limit_bytes": 0,
            "expiry_at": "2030-01-01T00:00:00Z",
            "limit_ip": 0,
            "operation_id": "client-create",
        }
        response = client.post("/api/admin/broker/clients", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == ("broker.client.create", payload)
        assert_admin_sanitized(response)
        assert client.get("/api/admin/broker/clients").status_code == 200

        update = {"enabled": False, "operation_id": "client-update"}
        assert client.patch("/api/admin/broker/clients/client-1", json=update).status_code == 200
        assert helper.calls[-1] == (
            "broker.client.update", {"client_id": "client-1", **update}
        )
        for method, helper_method in (
            ("POST", "broker.client.attach"),
            ("DELETE", "broker.client.detach"),
        ):
            response = client.request(
                method,
                "/api/admin/broker/clients/client-1/attachments",
                json={"group_ids": ["group-1", "group-2"], "operation_id": "attachment-1"},
            )
            assert response.status_code == 200
            assert helper.calls[-1][0] == helper_method

        revoked = client.post(
            "/api/admin/broker/clients/client-1/revoke",
            json={"confirm": True, "operation_id": "client-revoke"},
        )
        assert revoked.status_code == 200
        assert revoked.json()["revoked_tokens"] == 1
        deleted = client.request(
            "DELETE", "/api/admin/broker/clients/client-1",
            json={"confirm": True, "operation_id": "client-delete"},
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert helper.calls[-1][0] == "broker.client.delete"
        token_revoked = client.post(
            "/api/admin/broker/tokens/token-1/revoke",
            json={"operation_id": "token-revoke"},
        )
        assert token_revoked.status_code == 200
        assert token_revoked.json()["revoked"] is True


def test_token_issue_rotate_digest_only_no_replay_or_logs(caplog):
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        payload = {
            "client_id": "client-1",
            "group_ids": ["group-1"],
            "formats": ["raw"],
            "expires_at": "2030-01-01T00:00:00Z",
            "operation_id": "token-create",
        }
        first = client.post("/api/admin/broker/tokens", json=payload)
        assert first.status_code == 200
        raw = first.json()["token"]
        assert first.json()["export_id"] == "export-1"
        method, params = helper.calls[-1]
        assert method == "broker.token.create"
        assert params["digest"] == hashlib.sha256(raw.encode("ascii")).hexdigest()
        assert raw not in json.dumps(params)
        assert "digest" not in first.text

        listed = client.get("/api/admin/broker/tokens")
        assert listed.status_code == 200
        assert raw not in listed.text
        assert "digest" not in listed.text

        second = client.post(
            "/api/admin/broker/tokens", json=payload | {"operation_id": "token-create-2"}
        )
        assert second.json()["token"] != raw
        rotated = client.post(
            "/api/admin/broker/tokens/token-1/rotate",
            json={"expires_at": "2031-01-01T00:00:00Z", "operation_id": "token-rotate"},
        )
        assert rotated.status_code == 200
        assert rotated.json()["token"] not in {raw, second.json()["token"]}
        assert helper.calls[-1][1]["digest"] == hashlib.sha256(
            rotated.json()["token"].encode("ascii")
        ).hexdigest()
        for value in (raw, second.json()["token"], rotated.json()["token"]):
            assert value not in caplog.text


def test_broker_mutation_works_without_session_or_csrf_only_with_proxy_proof():
    helper = FakeHelper()
    application = make_application(helper)
    with TestClient(application, base_url="https://testserver", headers=PROXY_HEADERS) as client:
        response = client.post(
            "/api/admin/broker/tokens",
            json={
                "client_id": "client-1",
                "group_ids": ["group-1"],
                "formats": ["raw"],
                "expires_at": "2030-01-01T00:00:00Z",
                "operation_id": OPERATION_ID,
            },
        )
        assert response.status_code == 200
        assert helper.calls[-1][0] == "broker.token.create"

    with TestClient(application, base_url="https://testserver") as direct:
        response = direct.post(
            "/api/admin/broker/tokens/token-1/revoke",
            json={"operation_id": "direct-denied"},
        )
        assert response.status_code == 403
        assert len(helper.calls) == 1


def public_client(helper):
    return TestClient(make_application(helper), base_url="https://testserver")


def auth():
    return {"Authorization": f"Bearer {RAW_TOKEN}"}


def test_public_export_formats_content_types_cache_and_no_proxy_proof():
    helper = FakeHelper()
    with public_client(helper) as client:
        for format_name, content_type in (
            ("raw", "text/plain"),
            ("vless.txt", "text/plain"),
            ("xray.json", "application/json"),
            ("sing-box.json", "application/json"),
        ):
            response = client.get(f"/api/broker/exports/export-1/{format_name}", headers=auth())
            assert response.status_code == 200, format_name
            assert response.headers["content-type"].startswith(content_type)
            assert response.headers["cache-control"] == "private, no-store"
        assert client.get("/api/broker/exports/export-1/raw").status_code == 401
        assert client.get("/api/broker/exports/export-1/raw?token=secret").status_code == 401
        assert client.get("/api/broker/exports/export-1/raw?access_token=secret").status_code == 401
        assert client.get(
            "/api/broker/exports/export-1/raw", headers={"Authorization": "Bearer wrong"}
        ).status_code == 403
        assert client.get("/api/broker/exports/export-99/raw", headers=auth()).status_code == 404
        assert client.get("/api/broker/exports/export-1/invalid", headers=auth()).status_code == 404


def test_public_export_revoke_expiry_client_state_and_scope():
    helper = FakeHelper()
    with public_client(helper) as client:
        helper.tokens[0]["revoked_at"] = "2029-06-01T00:00:00Z"
        assert client.get("/api/broker/exports/export-1/raw", headers=auth()).status_code == 403
        helper.tokens[0]["revoked_at"] = None
        helper.tokens[0]["expires_at"] = "2020-01-01T00:00:00Z"
        assert client.get("/api/broker/exports/export-1/raw", headers=auth()).status_code == 403
        helper.tokens[0]["expires_at"] = "2030-01-01T00:00:00Z"
        helper.clients[0]["enabled"] = False
        assert client.get("/api/broker/exports/export-1/raw", headers=auth()).status_code == 403
        helper.clients[0]["enabled"] = True
        helper.clients[0]["expiry_at"] = "2020-01-01T00:00:00Z"
        assert client.get("/api/broker/exports/export-1/raw", headers=auth()).status_code == 403
        helper.clients[0]["expiry_at"] = "2030-01-01T00:00:00Z"
        helper.tokens[0]["scope"]["formats"] = ["xray.json"]
        assert client.get("/api/broker/exports/export-1/raw", headers=auth()).status_code == 403
        assert client.get("/api/broker/exports/export-1/xray.json", headers=auth()).status_code == 200


def test_group_scoped_export_filters_content_and_enforces_scope():
    helper = FakeHelper()
    with public_client(helper) as client:
        for format_name in ("raw", "xray.json", "sing-box.json"):
            response = client.get(
                f"/api/broker/exports/export-1/groups/group-1/{format_name}", headers=auth()
            )
            assert response.status_code == 200
            assert "group-1" in response.text
            assert "group-2" not in response.text
        forbidden = client.get(
            "/api/broker/exports/export-1/groups/group-3/raw", headers=auth()
        )
        assert forbidden.status_code == 403
        helper.tokens[0]["scope"]["group_ids"] = ["group-1"]
        assert client.get(
            "/api/broker/exports/export-1/groups/group-2/raw", headers=auth()
        ).status_code == 403


def test_caddy_opens_only_exports_without_basic_or_proxy_proof():
    script = (Path(__file__).parents[1] / "deploy" / "install_public.sh").read_text()
    public = script.split("handle /api/broker/exports/* {", 1)[1].split("handle {", 1)[0]
    admin = script.split("handle /api/broker/exports/* {", 1)[1].split("handle {", 1)[1]
    assert "reverse_proxy 127.0.0.1:8000" in public
    assert "basic_auth" not in public
    assert "X-Sota-Proxy-Token" not in public
    assert "basic_auth" in admin
    assert "header_up X-Sota-Proxy-Token" in admin


def test_admin_render_returns_client_keys_for_direct_copy():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.get("/api/admin/broker/clients/client-1/render")
        assert response.status_code == 200
        payload = response.json()
        assert payload["client_id"] == "client-1"
        assert payload["format"] == "raw"
        assert "vless://fake-uuid@example.com:443" in payload["content"]
        assert helper.calls[-1] == (
            "broker.render",
            {"client_id": "client-1", "format": "raw"},
        )
        assert client.get("/api/admin/broker/clients/invalid/render").status_code == 404
