import copy
import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.helper_client import HelperError, HelperUnavailable
from app.jobs import ScanJob
from app.main import create_app
from app.security import SESSION_COOKIE
from tests.conftest import TEST_DEVICE
from tests.test_api import PROXY_HEADERS, PROXY_TOKEN, secure_client

SECRET = "fake-secret-canary"
ADDRESS = "192.0.2.10"
OPERATION_ID = "operation-1"


def server(node_id="node-a", address=ADDRESS, custom=None, transport=None):
    result = {
        "node_id": node_id,
        "tag": node_id,
        "address": address,
        "default": node_id == "node-a",
        "ms": 42,
        "last_tested": "2030-01-01T00:00:00Z",
        "status": "success",
        "test_status": "success",
        "enabled": True,
        "disabled": False,
        "bad_streak": 0,
        "good_streak": 2,
        "disabled_since": None,
        "last_change_reason": "recovered_2_good_passes",
        "uuid": SECRET,
        "pbk": SECRET,
        "sid": SECRET,
    }
    if custom:
        result.update(custom=True, transport=transport)
    return result


def layout():
    return {
        "groups": [
            {
                "group_id": "group-6",
                "display_name": "Dynamic",
                "listen": SECRET,
                "port": 12106,
                "public_port": 18506,
                "node_ids": ["node-a", "custom-1"],
                "selected_node_id": "node-a",
                "auto_select": True,
                "auto": {
                    "bad_streak": 0,
                    "previous_node_id": None,
                    "last_switch_reason": None,
                    "last_switch_at": None,
                    "manual_override": False,
                },
                "reality": {"private_key": SECRET},
                "countries": [
                    {
                        "country_id": "DE",
                        "display_name": "Germany",
                        "default": True,
                        "servers": [
                            server(),
                            server("custom-1", "2001:db8::1", True, "grpc"),
                        ],
                    }
                ],
            }
        ],
        "unassigned": [
            server("custom-2", None, True, "xhttp")
            | {"display_name": "Unassigned", "country_id": "DE", "default": False}
        ],
        "selections": {"group-6": {"country_id": "DE", "node_id": "node-a"}},
    }


def custom_mutation_node():
    return {
        "node_id": "custom-1",
        "custom": True,
        "display_name": "Custom",
        "country_id": "DE",
        "transport": "tcp",
        "tag": "custom-1",
        "vless": SECRET,
    }


def device_status():
    return {
        "device_id": "group-6",
        "running": False,
        "authenticated": False,
        "connected": False,
        "proxy": "127.0.0.1:2086",
        "server": "de-fra-01",
        "country_id": "DE",
        "auto_stop": True,
        "idle_seconds": 900,
        "last_activity": None,
        "last_check": {"ok": True, "http_status": 204, "latency_ms": 42, "stage": "network"},
        "hwid": SECRET,
        "access_key": SECRET,
        "local_auth": SECRET,
    }


def default_results():
    current = layout()
    return {
        "system.status": {
            "active_generation_id": "gen-active",
            "previous_generation_id": "gen-old",
            "counts": {"groups": 1, "countries": 1, "vless": 2, "providers": []},
            "blocked_providers": [],
            "services": {
                "x-ui": {"service": "x-ui", "active": True, "state": "active"},
                "sota-sing-box": {"service": "sota-sing-box", "active": True, "state": "active"},
                "sota-xray-poland": {
                    "service": "sota-xray-poland", "active": False, "state": "inactive"
                },
                "sota-xray-custom": {
                    "service": "sota-xray-custom", "active": True, "state": "active"
                },
            },
            "poland_override": {"enabled": False},
            "backups": {"count": 1, "size_bytes": 100, "latest_backup_id": "backup-1"},
            "settings": SECRET,
        },
        "latency.status": {
            "enabled": True,
            "last_run_at": "2030-01-01T00:00:00Z",
            "last_run_status": "success",
            "next_run_at": "2030-01-01T02:00:00Z",
            "in_progress": False,
            "fallback_active": True,
            "last_proxy_error": "proxy_preflight_failed",
            "route_mode": "direct",
            "proxy": {"configured": True, "scheme": "vless"},
            "cache": {
                "generation_count": 1,
                "node_count": 3,
                "last_success_count": 3,
                "active_target_count": 3,
            },
        },
        "latency.settings_get": settings_dto(),
        "latency.settings_set": settings_dto(),
        "latency.refresh": {
            "status": "success",
            "tested": 3,
            "succeeded": 3,
            "failed": 0,
            "next_run_at": "2030-01-01T02:00:00Z",
        },
        "custom.list": {
            "upstreams": [
                server("custom-1", "2001:db8::1", True, "tcp")
                | {"display_name": "One", "country_id": "DE"},
                server("custom-2", "example.com", True, "xhttp")
                | {"display_name": "Two", "country_id": "DE"},
                server("custom-3", None, True, "grpc")
                | {"display_name": "Three", "country_id": "DE"},
            ]
        },
        "custom.import": {"node": custom_mutation_node(), "created": True, "changed": True},
        "custom.update": {"node": custom_mutation_node(), "changed": True},
        "custom.delete": {"node_id": "custom-1", "deleted": True},
        "group.list": {
            "active_generation_id": "gen-active",
            "route_mode": "proxy",
            "pool": {"pool_id": "pool-1", "counts": {"nodes": 3, "countries": 1, "providers": ["one"]}},
            **current,
        },
        "upstream.catalog": {
            "active_generation_id": "gen-active",
            "route_mode": "proxy",
            "pool": {"pool_id": "pool-1", "counts": {"nodes": 3, "countries": 1, "providers": ["one"]}},
            "selections": current["selections"],
            "generations": [
                {
                    "generation_id": "gen-active",
                    "active": True,
                    "counts": {"groups": 1, "countries": 1, "vless": 2, "providers": []},
                    **current,
                }
            ],
        },
        "device.list": {"devices": [device_status()]},
        "device.provision": {
            "device": device_status(),
            "started": False,
            "logged_in": False,
            "connected": False,
            "changed": True,
            "backup_id": "backup-device",
        },
        "device.start": {"device": device_status(), "backup_id": "backup-device"},
        "device.stop": {"device": device_status(), "backup_id": "backup-device"},
        "device.login": {"device": device_status(), "backup_id": "backup-device"},
        "device.connect": {"device": device_status(), "backup_id": "backup-device"},
        "device.disconnect": {"device": device_status(), "backup_id": "backup-device"},
        "device.set_idle": {
            "device_id": "group-6",
            "auto_stop": True,
            "idle_seconds": 900,
            "last_activity": None,
            "backup_id": "backup-idle",
            "ip_address": SECRET,
            "hwid": SECRET,
        },
        "device.check": {
            "device_id": "group-6",
            "ok": True,
            "http_status": 204,
            "latency_ms": 42,
            "stage": "network",
            "access_key": SECRET,
        },
        "group.create": {
            "group": current["groups"][0], "changed": True, "backup_id": "backup-create"
        },
        "group.update": {
            "group": current["groups"][0],
            "unassigned_node_ids": ["custom-2"],
            "changed": True,
            "backup_id": "backup-update",
        },
        "inbound.set_sni": {
            "group": current["groups"][0], "changed": True, "backup_id": "backup-sni"
        },
        "group.delete": {
            "group_id": "group-6",
            "unassigned_node_ids": ["node-a"],
            "changed": True,
            "backup_id": "backup-delete",
            "device": {"device_id": "group-6", "deleted": True, "drop": SECRET},
        },
        "group.auto_enable_all": {
            "active_generation_id": "gen-active",
            "group_ids": ["group-6"],
            "changed": True,
            "backup_id": "backup-auto",
        },
        "inbound.sync_dynamic_routes": {
            "synced": ["group-6"], "changed": True, "backup_id": "backup-sync"
        },
        "generation.import_pool": {
            "pool_id": "pool-1",
            "active_pool_id": "pool-1",
            "staged": True,
            "active_generation_id": "gen-active",
            "counts": {"nodes": 2, "countries": 1, "providers": ["one"]},
            "groups_created": 0,
            "inbounds_created": 0,
        },
        "generation.import": {
            "generation_id": "gen-new",
            "staged": True,
            "active_generation_id": "gen-active",
            "counts": {"groups": 1, "countries": 1, "vless": 2, "providers": []},
        },
        "generation.delete": {
            "generation_id": "gen-old", "active_generation_id": "gen-active",
            "deleted": True, "backup_id": "backup-delete", "secret": SECRET,
        },
        "pool.clear": {
            "deleted": True, "changed": True, "cleared_nodes": 2,
            "backup_id": "backup-pool", "secret": SECRET,
        },
        "generation.apply": {
            "active_generation_id": "gen-new",
            "previous_generation_id": "gen-active",
            "changed": True,
            "backup_id": "backup-apply",
        },
        "generation.rollback": {
            "active_generation_id": "gen-old",
            "previous_generation_id": "gen-active",
            "changed": True,
            "backup_id": "backup-rollback",
        },
        "selection.set": {
            "generation_id": "gen-active",
            "group_id": "group-6",
            "country_id": "DE",
            "node_id": "node-a",
            "changed": True,
            "backup_id": "backup-selection",
        },
        "backup.list": {
            "backups": [
                {
                    "backup_id": "backup-1",
                    "created_at": "2030-01-01T00:00:00Z",
                    "has_database": True,
                    "has_xray_config": True,
                    "has_sing_box_config": True,
                    "has_custom_xray_config": True,
                    "size_bytes": 100,
                    "path": SECRET,
                }
            ]
        },
        "backup.create": {
            "backup": {
                "backup_id": "backup-2",
                "created_at": "2030-01-01T00:00:00Z",
                "has_custom_xray_config": False,
            }
        },
        "backup.export": {"filename": "backup-1.zip", "content_base64": "ZmFrZXppcA=="},
        "backup.import": {"backup": {"backup_id": "import-1", "has_custom_xray_config": False}},
        "backup.delete": {"backup_id": "backup-1", "deleted": True},
        "service.restart": {
            "service": "sota-sing-box",
            "status": {"service": "sota-sing-box", "active": True, "state": "active"},
        },
    }


def settings_dto():
    return {
        "scheduler_enabled": True,
        "interval_min_seconds": 3600,
        "interval_max_seconds": 10800,
        "direct_interval_min_seconds": 3600,
        "direct_interval_max_seconds": 10800,
        "proxy_interval_min_seconds": 60,
        "proxy_interval_max_seconds": 1200,
        "proxy": {"configured": True, "scheme": "vless"},
        "route_mode": "proxy",
        "sidecar": None,
        "fallback_active": True,
        "last_proxy_error": "proxy_circuit_failed",
        "proxy_url": SECRET,
        "profile_fingerprint": SECRET,
    }


class FakeHelper:
    def __init__(self):
        self.calls = []
        self.timeouts = []
        self.results = default_results()
        self.errors = {}

    async def call(self, method, params=None, *, timeout=None):
        self.calls.append((method, copy.deepcopy(params or {})))
        if timeout is not None:
            self.timeouts.append((method, timeout))
        error = self.errors.get(method)
        if isinstance(error, BaseException):
            raise error
        if isinstance(error, str):
            raise HelperError(error)
        return copy.deepcopy(self.results[method])


def make_application(helper, export_function=None):
    return create_app(
        export_function=export_function,
        device_id=TEST_DEVICE,
        helper_client=helper,
        proxy_token=PROXY_TOKEN,
    )


def assert_sanitized(response):
    assert SECRET not in response.text
    assert "private_key" not in response.text
    assert "proxy_url" not in response.text
    assert "profile_fingerprint" not in response.text


def add_job(client, status="completed"):
    buffer = io.BytesIO()
    countries = [{"id": 2, "name": "Germany"}]
    outbounds = [{"tag": "node-a", "type": "vless"}]
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("connection-list.json", json.dumps(countries))
        archive.writestr("sing-box-outbounds.json", json.dumps(outbounds))
        archive.writestr("sing-box-gateway.json", json.dumps({"secret": SECRET}))
    job = ScanJob(
        id="job-1",
        session_id=client.cookies.get(SESSION_COOKIE),
        created_at=time.time(),
        status=status,
        archive=buffer.getvalue(),
        download_name="export.zip",
    )
    client.app.state.jobs._jobs[job.id] = job
    return countries, outbounds


def test_proxy_session_cookie_csrf_origin_and_headers():
    application = make_application(FakeHelper())
    with TestClient(application, base_url="https://testserver") as raw:
        assert raw.get("/api/health").status_code == 200
        blocked = raw.get("/")
        assert blocked.status_code == 403
        assert blocked.headers["cache-control"] == "no-store"
        assert blocked.headers["content-security-policy"]
        assert raw.get("/", headers={"X-Sota-Proxy-Token": "wrong"}).status_code == 403

    with TestClient(application, base_url="https://testserver", headers=PROXY_HEADERS) as raw:
        session = raw.get("/api/session")
        cookie = session.headers["set-cookie"]
        assert SESSION_COOKIE in cookie
        assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
        assert "Domain=" not in cookie
        assert session.json()["csrf_token"] not in cookie
        assert raw.post("/api/admin/backups", json={}).status_code == 403
        csrf = session.json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        assert raw.post("/api/admin/backups", json={}, headers=headers).status_code == 200
        assert raw.post(
            "/api/admin/backups", json={}, headers=headers | {"Origin": "https://evil.example"}
        ).status_code == 403
        assert raw.post(
            "/api/admin/backups", json={}, headers=headers | {"Sec-Fetch-Site": "cross-site"}
        ).status_code == 403
        assert raw.post(
            "/api/admin/backups", content="{}", headers=headers | {"Content-Type": "text/plain"}
        ).status_code == 415


def test_all_get_routes_success_and_sanitized():
    helper = FakeHelper()
    expected = {
        "/api/admin/dashboard": "system.status",
        "/api/admin/upstream": "upstream.catalog",
        "/api/admin/groups": "group.list",
        "/api/admin/custom": "custom.list",
        "/api/admin/latency": "latency.status",
        "/api/admin/latency/settings": "latency.settings_get",
        "/api/admin/backups": "backup.list",
        "/api/admin/settings": "system.status",
    }
    with secure_client(make_application(helper)) as client:
        for path, method in expected.items():
            response = client.get(path)
            assert response.status_code == 200, path
            assert helper.calls[-1][0] == method
            assert_sanitized(response)
        settings = client.get("/api/admin/settings").json()
        assert settings["health_checks"] is False
        assert "latency" not in settings


def test_dynamic_upstream_quarantine_custom_transport_and_addresses():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        for path in ("/api/admin/groups", "/api/admin/upstream"):
            body = client.get(path).json()
            assert body["route_mode"] == "proxy"
            assert body["pool"] == {
                "pool_id": "pool-1",
                "counts": {"nodes": 3, "countries": 1, "providers": ["one"]},
            }
            current = body if path.endswith("groups") else body["generations"][0]
            group = current["groups"][0]
            assert group["group_id"] == "group-6"
            assert group["selected_node_id"] == "node-a"
            assert group["auto_select"] is True
            assert group["auto"]["manual_override"] is False
            regular, custom = group["countries"][0]["servers"]
            assert regular["address"] == ADDRESS
            assert regular["enabled"] is True and regular["disabled"] is False
            assert regular["bad_streak"] == 0 and regular["good_streak"] == 2
            assert custom["custom"] is True and custom["transport"] == "grpc"
            assert custom["address"] == "2001:db8::1"
            assert current["unassigned"][0]["address"] is None
            assert current["unassigned"][0]["transport"] == "xhttp"
            assert "listen" not in json.dumps(group)
            assert "reality" not in json.dumps(group)

        custom = client.get("/api/admin/custom").json()["upstreams"]
        assert [node["transport"] for node in custom] == ["tcp", "xhttp", "grpc"]
        assert [node["address"] for node in custom] == ["2001:db8::1", "example.com", None]
        assert all(node["good_streak"] == 2 for node in custom)


@pytest.mark.parametrize(
    "address",
    ["https://example.com", "user:secret@example.com", "example.com:443", "[2001:db8::1]", "bad host", "a" * 254, 123],
)
def test_invalid_server_address_is_protocol_error(address):
    helper = FakeHelper()
    helper.results["group.list"]["groups"][0]["countries"][0]["servers"][0]["address"] = address
    with secure_client(make_application(helper)) as client:
        response = client.get("/api/admin/groups")
        assert response.status_code == 502
        assert response.json()["code"] == "protocol_error"
        assert "secret" not in response.text


def test_generation_import_same_session_no_export_and_mutations():
    helper = FakeHelper()
    exports = []

    async def fake_export(*args, **kwargs):
        exports.append(True)
        raise AssertionError("No export expected")

    with secure_client(make_application(helper, fake_export)) as client:
        countries, outbounds = add_job(client)
        imported = client.post(
            "/api/admin/upstream/import",
            json={"job_id": "job-1", "pool_id": "pool-1", "operation_id": "import-1"},
        )
        assert imported.status_code == 200
        assert imported.json()["pool_id"] == "pool-1"
        assert imported.json()["counts"] == {"nodes": 2, "countries": 1, "providers": ["one"]}
        assert imported.json()["countries"] == 1
        assert imported.json()["groups_created"] == 0
        assert imported.json()["inbounds_created"] == 0
        assert helper.calls[-1] == (
            "generation.import_pool",
            {
                "connection_list": countries,
                "sing_box_outbounds": outbounds,
                "pool_id": "pool-1",
                "operation_id": "import-1",
            },
        )
        assert exports == []
        with secure_client(client.app) as stranger:
            assert stranger.post("/api/admin/upstream/import", json={"job_id": "job-1"}).status_code == 404

        cases = [
            ("/api/admin/upstream/apply", {"generation_id": "gen-new", "expected_active_id": "gen-active"}, "generation.apply"),
            ("/api/admin/upstream/rollback", {"expected_active_id": "gen-active"}, "generation.rollback"),
            ("/api/admin/upstream/selection", {"group_id": "group-6", "country_id": "DE", "node_id": "node-a", "expected_active_id": "gen-active"}, "selection.set"),
        ]
        for path, payload, method in cases:
            body = payload | {"operation_id": f"{method}-1"}
            response = client.post(path, json=body)
            assert response.status_code == 200
            assert helper.calls[-1] == (method, body)

        delete = {"confirm": True, "expected_active_id": "gen-active", "operation_id": "generation-delete-1"}
        response = client.request("DELETE", "/api/admin/upstream/generations/gen-old", json=delete)
        assert response.status_code == 200
        assert response.json()["deleted"] is True
        assert "secret" not in response.text
        assert helper.calls[-1] == ("generation.delete", {"generation_id": "gen-old", **delete})
        clear = {"confirm": True, "expected_active_id": "gen-active", "operation_id": "pool-clear-1"}
        response = client.request("DELETE", "/api/admin/upstream/pool", json=clear)
        assert response.status_code == 200
        assert response.json()["cleared_nodes"] == 2
        assert "secret" not in response.text
        assert helper.calls[-1] == ("pool.clear", clear)


def test_group_create_update_auto_enable_and_sync_routes():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        create = {"display_name": "New group", "create_device": False, "operation_id": "group-create"}
        assert client.post("/api/admin/groups", json=create).status_code == 200
        assert helper.calls[-1] == (
            "group.create",
            {"display_name": "New group", "operation_id": "group-create"},
        )
        update = {
            "display_name": "Updated",
            "node_ids": ["node-a", "custom-1"],
            "auto_select": True,
            "expected_active_id": "gen-active",
            "operation_id": "group-update",
        }
        assert client.patch("/api/admin/groups/group-6", json=update).status_code == 200
        assert helper.calls[-1] == ("group.update", {"group_id": "group-6", **update})
        sni = {"sni": "example.com", "expected_active_id": "gen-active", "operation_id": "group-sni-1"}
        assert client.patch("/api/admin/groups/group-6/sni", json=sni).status_code == 200
        assert helper.calls[-1] == ("inbound.set_sni", {"group_id": "group-6", **sni})
        assert client.patch("/api/admin/groups/group-6/sni", json={**sni, "sni": "https://example.com"}).status_code == 422
        for path, method in (
            ("/api/admin/groups/auto-enable-all", "group.auto_enable_all"),
            ("/api/admin/upstream/sync-dynamic-routes", "inbound.sync_dynamic_routes"),
        ):
            payload = {"expected_active_id": "gen-active", "operation_id": f"{method}-1"}
            response = client.post(path, json=payload)
            assert response.status_code == 200
            assert helper.calls[-1] == (method, payload)
        invalid = client.patch(
            "/api/admin/groups/group-0",
            json={"node_ids": [], "expected_active_id": "gen-active", "operation_id": OPERATION_ID},
        )
        assert invalid.status_code == 422
        delete = {"expected_active_id": "gen-active", "confirm": True, "operation_id": "group-delete"}
        response = client.request("DELETE", "/api/admin/groups/group-6", json=delete)
        assert response.status_code == 200
        payload = response.json()
        assert payload["device"] == {"device_id": "group-6", "deleted": True}
        assert SECRET not in response.text
        assert helper.calls[-1] == ("group.delete", {"group_id": "group-6", **delete})
        unconfirmed = client.request(
            "DELETE",
            "/api/admin/groups/group-6",
            json={"expected_active_id": "gen-active", "confirm": False, "operation_id": "group-delete-2"},
        )
        assert unconfirmed.status_code == 422


def test_latency_refresh_default_fallback_and_90_second_timeout():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/latency/refresh", json={"confirm": True, "operation_id": "refresh-1"}
        )
        assert response.status_code == 200
        assert response.json()["fallback_from_proxy"] is False
        assert helper.timeouts == [("latency.refresh", 90.0)]
        helper.results["latency.refresh"].update(
            status="proxy_error", fallback_from_proxy=True
        )
        response = client.post(
            "/api/admin/latency/refresh", json={"confirm": True, "operation_id": "refresh-2"}
        )
        assert response.json()["status"] == "proxy_error"
        assert response.json()["fallback_from_proxy"] is True


def test_latency_settings_independent_only_route_only_and_clear():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        payload = {
            "direct_interval_min_seconds": 300,
            "direct_interval_max_seconds": 7200,
            "proxy_interval_min_seconds": 60,
            "proxy_interval_max_seconds": 1200,
            "operation_id": "independent-only",
        }
        response = client.patch("/api/admin/latency/settings", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "latency.settings_set", {**payload, "clear_proxy": False}
        )
        assert response.json()["proxy_interval_min_seconds"] == 60

        helper.results["latency.settings_set"].update(
            route_mode="direct",
            proxy={"configured": True, "scheme": "vless"},
            fallback_active=False,
            last_proxy_error=None,
        )
        route = {"route_mode": "direct", "operation_id": "route-only"}
        response = client.patch("/api/admin/latency/settings", json=route)
        assert response.status_code == 200
        assert response.json()["proxy"]["configured"] is True
        assert response.json()["route_mode"] == "direct"
        assert helper.calls[-1] == (
            "latency.settings_set", {**route, "clear_proxy": False}
        )

        clear = {"clear_proxy": True, "operation_id": "clear-proxy"}
        assert client.patch("/api/admin/latency/settings", json=clear).status_code == 200
        assert helper.calls[-1] == ("latency.settings_set", clear)

        empty = client.patch("/api/admin/latency/settings", json={"operation_id": OPERATION_ID})
        assert empty.status_code == 422


def test_latency_settings_ipv6_auth_proxy_secret_and_reversed_pass_through(caplog):
    helper = FakeHelper()
    proxy_url = (
        "vless://11111111-1111-4111-8111-111111111111@[2001:db8::1]:443"
        "?security=reality&pbk=proxy-secret&sid=abcd#Latency"
    )
    payload = {
        "interval_min_seconds": 10800,
        "interval_max_seconds": 3600,
        "proxy_url": proxy_url,
        "operation_id": "proxy-ipv6",
    }
    with secure_client(make_application(helper)) as client:
        response = client.patch("/api/admin/latency/settings", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "latency.settings_set", {**payload, "clear_proxy": False}
        )
        assert proxy_url not in response.text and "proxy-secret" not in response.text
    assert proxy_url not in caplog.text and "proxy-secret" not in caplog.text


def test_latency_settings_vless_and_sanitized_sidecar_state(caplog):
    helper = FakeHelper()
    proxy_url = (
        "vless://11111111-1111-4111-8111-111111111111@[2001:db8::1]:443"
        "?security=reality&pbk=vless-key-secret&sid=vless-id-secret#Latency"
    )
    sidecar = {
        "configured": True,
        "state": "running",
        "local_auth": {"username": "secret-user", "password": "secret-password"},
        "proxy_url": proxy_url,
        "uuid": "vless-uuid-secret",
        "private_key": "vless-private-key-secret",
    }
    helper.results["latency.settings_set"].update(
        proxy={"configured": True, "scheme": "vless"}, sidecar=sidecar
    )
    helper.results["latency.settings_get"].update(
        proxy={"configured": True, "scheme": "vless"}, sidecar=sidecar
    )
    helper.results["latency.status"].update(
        proxy={"configured": True, "scheme": "vless"}, sidecar=sidecar
    )
    payload = {"proxy_url": proxy_url, "operation_id": "vless-latency"}
    with secure_client(make_application(helper)) as client:
        response = client.patch("/api/admin/latency/settings", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "latency.settings_set", {**payload, "clear_proxy": False}
        )
        assert response.json()["proxy"] == {"configured": True, "scheme": "vless"}
        assert response.json()["sidecar"] == {"configured": True, "state": "running"}
        for result in (
            response,
            client.get("/api/admin/latency/settings"),
            client.get("/api/admin/latency"),
        ):
            assert result.json()["sidecar"] == {"configured": True, "state": "running"}
            assert proxy_url not in result.text
            assert "vless-key-secret" not in result.text
            assert "vless-id-secret" not in result.text
            assert "local_auth" not in result.text
            assert "secret-password" not in result.text
            assert "vless-uuid-secret" not in result.text
            assert "vless-private-key-secret" not in result.text
    assert proxy_url not in caplog.text
    assert "vless-key-secret" not in caplog.text
    assert "vless-id-secret" not in caplog.text
    assert "secret-password" not in caplog.text


def test_latency_settings_invalid_vless_does_not_leak_secret(caplog):
    helper = FakeHelper()
    proxy_url = "vless://not-a-uuid:vless-auth-secret@example.com:443"
    with secure_client(make_application(helper)) as client:
        response = client.patch(
            "/api/admin/latency/settings",
            json={"proxy_url": proxy_url, "operation_id": "invalid-vless"},
        )
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid request."}
        assert proxy_url not in response.text
        assert "vless-auth-secret" not in response.text
        assert helper.calls == []
    assert proxy_url not in caplog.text
    assert "vless-auth-secret" not in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"direct_interval_min_seconds": 299},
        {"proxy_interval_min_seconds": 59},
        {"route_mode": "invalid"},
        {"route_mode": None},
        {"proxy_url": "http://proxy.example:1080"},
        {"proxy_url": "socks5://user:proxy-secret@proxy.example:1080"},
        {"proxy_url": "socks5://proxy.example:1080/\n"},
        {"proxy_url": "socks5://user:secret@2001:db8::1:1080"},
        {"proxy_url": "socks5://proxy.example:1080", "clear_proxy": True},
        {"operation_id": "invalid operation"},
    ],
)
def test_latency_settings_invalid_input_never_reaches_helper(changes):
    helper = FakeHelper()
    payload = {"enabled": True, "operation_id": OPERATION_ID} | changes
    with secure_client(make_application(helper)) as client:
        response = client.patch("/api/admin/latency/settings", json=payload)
        assert response.status_code == 422
        assert response.json() == {"detail": "Invalid request."}
        assert helper.calls == []


def test_custom_crud_secret_path_validation_and_errors(caplog):
    helper = FakeHelper()
    vless = "vless://custom-secret@example.com:443?pbk=key-secret&sid=id-secret#Custom"
    with secure_client(make_application(helper)) as client:
        imported = client.post(
            "/api/admin/custom",
            json={"vless": vless, "display_name": "Custom", "operation_id": "custom-import"},
        )
        assert imported.status_code == 200
        assert helper.calls[-1][1]["vless"] == vless
        assert vless not in imported.text and "custom-secret" not in imported.text

        updated = client.patch(
            "/api/admin/custom/custom-1",
            json={"display_name": "Renamed", "country_id": "de", "operation_id": "custom-update"},
        )
        assert updated.status_code == 200
        assert helper.calls[-1][0] == "custom.update"
        deleted = client.request(
            "DELETE", "/api/admin/custom/custom-1", json={"operation_id": "custom-delete"}
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"node_id": "custom-1", "deleted": True}

        helper.errors["custom.delete"] = "conflict"
        assigned = client.request(
            "DELETE", "/api/admin/custom/custom-1", json={"operation_id": "custom-delete"}
        )
        assert assigned.status_code == 409
        assert assigned.json()["code"] == "conflict"

        before = len(helper.calls)
        assert client.post(
            "/api/admin/custom", json={"vless": "bad\nvalue", "operation_id": OPERATION_ID}
        ).status_code == 422
        assert client.patch(
            "/api/admin/custom/group-1",
            json={"display_name": "Bad", "operation_id": OPERATION_ID},
        ).status_code == 422
        assert len(helper.calls) == before
    assert vless not in caplog.text and "custom-secret" not in caplog.text


def test_backup_custom_flag_and_only_sing_box_restart():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        backups = client.get("/api/admin/backups").json()
        assert backups["backups"][0]["has_custom_xray_config"] is True
        created = client.post("/api/admin/backups", json={}).json()
        assert created["backup"]["has_custom_xray_config"] is False
        assert client.post(
            "/api/admin/services/restart", json={"service": "sota-sing-box", "confirm": True}
        ).status_code == 200
        poland = client.post(
            "/api/admin/services/restart", json={"service": "sota-xray-poland", "confirm": True}
        )
        assert poland.status_code == 422
        assert helper.calls[-1][0] == "service.restart"


def test_backup_download_import_and_delete_routes():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        downloaded = client.get("/api/admin/backups/backup-1/download")
        assert downloaded.status_code == 200
        assert downloaded.content == b"fakezip"
        assert downloaded.headers["content-type"] == "application/zip"
        imported = client.post(
            "/api/admin/backups/import",
            json={"content_base64": "ZmFrZXppcA==", "confirm": True, "operation_id": "backup-import-1"},
        )
        assert imported.status_code == 200
        assert imported.json()["backup"]["backup_id"] == "import-1"
        assert helper.calls[-1][0] == "backup.import"
        deleted = client.request(
            "DELETE", "/api/admin/backups/backup-1",
            json={"confirm": True, "operation_id": "backup-delete-1"},
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"backup_id": "backup-1", "deleted": True}
        assert helper.calls[-1][0] == "backup.delete"


def test_dashboard_poland_disabled_and_helper_unavailable_degraded():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        dashboard = client.get("/api/admin/dashboard").json()
        assert dashboard["status"]["poland_override"] == {"enabled": False}
        assert dashboard["status"]["services"]["sota-xray-poland"]["state"] == "inactive"
        assert dashboard["status"]["services"]["sota-xray-custom"]["state"] == "active"

    helper = FakeHelper()
    helper.errors["system.status"] = HelperUnavailable()
    helper.errors["upstream.catalog"] = HelperUnavailable()
    with secure_client(make_application(helper)) as client:
        assert client.get("/api/admin/dashboard").json()["available"] is False
        assert client.get("/api/admin/settings").json()["helper_available"] is False
        response = client.get("/api/admin/upstream")
        assert response.status_code == 503
        assert response.json()["code"] == "helper_unavailable"
        assert "/run/" not in response.text


def test_clients_and_subscriptions_are_absent():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        requests = [
            ("GET", "/api/admin/clients", None),
            ("POST", "/api/admin/clients", {}),
            ("PATCH", "/api/admin/clients/core:group-1", {"enabled": False}),
            ("DELETE", "/api/admin/clients/core:group-1", {}),
            ("GET", "/api/admin/subscriptions", None),
            ("POST", "/api/admin/subscriptions/reveal", {}),
        ]
        for method, path, payload in requests:
            response = client.request(method, path, json=payload) if payload is not None else client.request(method, path)
            assert response.status_code == 404
        assert helper.calls == []


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/admin/dashboard", "system.status"),
        ("/api/admin/upstream", "upstream.catalog"),
        ("/api/admin/groups", "group.list"),
        ("/api/admin/custom", "custom.list"),
        ("/api/admin/latency", "latency.status"),
        ("/api/admin/latency/settings", "latency.settings_get"),
        ("/api/admin/backups", "backup.list"),
        ("/api/admin/settings", "system.status"),
    ],
)
def test_get_helper_errors_are_sanitized(path, method):
    helper = FakeHelper()
    helper.errors[method] = "internal_error"
    with secure_client(make_application(helper)) as client:
        response = client.get(path)
        assert response.status_code == 502
        assert response.json()["code"] == "internal_error"
        assert_sanitized(response)


def test_stale_conflict_is_neutral():
    helper = FakeHelper()
    helper.errors["generation.apply"] = "stale_conflict"
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/upstream/apply",
            json={"generation_id": "private-generation", "expected_active_id": "old-private"},
        )
        assert response.status_code == 409
        assert response.json()["code"] == "stale_conflict"
        assert "private-generation" not in response.text
