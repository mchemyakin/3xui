import pytest
from fastapi.testclient import TestClient

from tests.test_admin import FakeHelper, make_application
from tests.test_api import PROXY_HEADERS, secure_client

SECRET = "device-access-key-secret"
OPERATION_ID = "device-operation-1"


def assert_secret_free(response):
    assert SECRET not in response.text
    assert "access_key" not in response.text
    assert "hwid" not in response.text.lower()
    assert "local_auth" not in response.text


def test_device_list_and_provision_secret_no_logging(caplog):
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        listed = client.get("/api/admin/devices")
        assert listed.status_code == 200
        device = listed.json()["devices"][0]
        assert device["device_id"] == "group-6"
        assert device["running"] is False
        assert device["last_check"]["latency_ms"] == 42
        assert_secret_free(listed)

        payload = {
            "group_id": "group-6",
            "country_id": "DE",
            "create_device": True,
            "access_key": SECRET,
            "operation_id": "provision-1",
        }
        response = client.post("/api/admin/devices/provision", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "device.provision",
            {
                "group_id": "group-6",
                "country_id": "DE",
                "access_key": SECRET,
                "operation_id": "provision-1",
            },
        )
        assert response.json()["started"] is False
        assert response.json()["logged_in"] is False
        assert response.json()["connected"] is False
        assert_secret_free(response)

        before = len(helper.calls)
        skipped = client.post(
            "/api/admin/devices/provision",
            json={
                "group_id": "group-6",
                "country_id": "DE",
                "create_device": False,
                "operation_id": "provision-skip",
            },
        )
        assert skipped.status_code == 200
        assert skipped.json()["changed"] is False
        assert len(helper.calls) == before
    assert SECRET not in caplog.text


def test_start_stop_do_not_auto_login_or_connect():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        for action in ("start", "stop"):
            response = client.post(
                f"/api/admin/devices/group-6/{action}",
                json={"operation_id": f"device-{action}"},
            )
            assert response.status_code == 200
            assert helper.calls[-1] == (
                f"device.{action}",
                {"group_id": "group-6", "operation_id": f"device-{action}"},
            )
        assert [method for method, _ in helper.calls] == ["device.start", "device.stop"]


def test_login_with_and_without_access_key_is_secret_free(caplog):
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/devices/group-6/login",
            json={"access_key": SECRET, "operation_id": "login-1"},
        )
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "device.login",
            {"group_id": "group-6", "access_key": SECRET, "operation_id": "login-1"},
        )
        assert_secret_free(response)
        response = client.post(
            "/api/admin/devices/group-6/login", json={"operation_id": "login-2"}
        )
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "device.login", {"group_id": "group-6", "operation_id": "login-2"}
        )
    assert SECRET not in caplog.text


def test_connect_disconnect_and_single_check():
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/devices/group-6/connect",
            json={"server": "de-fra-01", "confirm": True, "operation_id": "connect-1"},
        )
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "device.connect",
            {
                "group_id": "group-6",
                "server": "de-fra-01",
                "confirm": True,
                "operation_id": "connect-1",
            },
        )
        assert client.post(
            "/api/admin/devices/group-6/disconnect", json={"operation_id": "disconnect-1"}
        ).status_code == 200
        checked = client.post(
            "/api/admin/devices/group-6/check", json={"operation_id": "check-1"}
        )
        assert checked.status_code == 200
        assert checked.json() == {
            "device_id": "group-6",
            "ok": True,
            "http_status": 204,
            "latency_ms": 42,
            "stage": "network",
        }
        assert [method for method, _ in helper.calls].count("device.check") == 1
        assert_secret_free(checked)


def test_device_validation_and_csrf_block_before_helper():
    helper = FakeHelper()
    application = make_application(helper)
    with secure_client(application) as client:
        before = len(helper.calls)
        assert client.post(
            "/api/admin/devices/group-6/connect",
            json={"server": "de-fra-01", "confirm": False, "operation_id": OPERATION_ID},
        ).status_code == 422
        assert client.post(
            "/api/admin/devices/group-0/check", json={"operation_id": OPERATION_ID}
        ).status_code == 404
        assert client.post(
            "/api/admin/devices/group-6/login",
            json={"access_key": "x" * 2049, "operation_id": OPERATION_ID},
        ).status_code == 422
        assert len(helper.calls) == before

    with TestClient(application, base_url="https://testserver", headers=PROXY_HEADERS) as raw:
        raw.get("/api/session")
        response = raw.post(
            "/api/admin/devices/group-6/check", json={"operation_id": OPERATION_ID}
        )
        assert response.status_code == 403
        assert len(helper.calls) == before


@pytest.mark.parametrize(
    ("auto_stop", "idle_seconds"),
    [(True, 900), (False, 0), (True, 60), (True, 604800)],
)
def test_device_idle_defaults_off_and_bounds(auto_stop, idle_seconds):
    helper = FakeHelper()
    helper.results["device.set_idle"].update(
        auto_stop=auto_stop, idle_seconds=idle_seconds
    )
    payload = {"operation_id": f"idle-{idle_seconds}"}
    if (auto_stop, idle_seconds) != (True, 900):
        payload.update(auto_stop=auto_stop, idle_seconds=idle_seconds)
    with secure_client(make_application(helper)) as client:
        response = client.post("/api/admin/devices/group-6/idle", json=payload)
        assert response.status_code == 200
        assert helper.calls[-1] == (
            "device.set_idle",
            {
                "device_id": "group-6",
                "auto_stop": auto_stop,
                "idle_seconds": idle_seconds,
                "operation_id": f"idle-{idle_seconds}",
            },
        )
        assert response.json()["device"] == {
            "device_id": "group-6",
            "auto_stop": auto_stop,
            "idle_seconds": idle_seconds,
            "last_activity": None,
        }
        assert response.json()["backup_id"] == "backup-idle"
        assert "ip_address" not in response.text
        assert "hwid" not in response.text.lower()
        assert "fake-secret-canary" not in response.text
        assert not any(method in {"device.start", "device.stop"} for method, _ in helper.calls)


@pytest.mark.parametrize(
    "changes",
    [
        {"idle_seconds": 59},
        {"idle_seconds": -1},
        {"idle_seconds": 604801},
        {"idle_seconds": "900"},
        {"idle_seconds": True},
        {"auto_stop": 1},
        {"operation_id": None},
    ],
)
def test_device_idle_validation_and_device_id(changes):
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/devices/group-6/idle", json={"operation_id": OPERATION_ID} | changes
        )
        assert response.status_code == 422
        assert helper.calls == []
        invalid_id = client.post(
            "/api/admin/devices/group-0/idle", json={"operation_id": OPERATION_ID}
        )
        assert invalid_id.status_code == 404
        assert helper.calls == []


def test_device_idle_requires_csrf_before_helper():
    helper = FakeHelper()
    application = make_application(helper)
    with TestClient(application, base_url="https://testserver", headers=PROXY_HEADERS) as client:
        client.get("/api/session")
        response = client.post(
            "/api/admin/devices/group-6/idle", json={"operation_id": OPERATION_ID}
        )
        assert response.status_code == 403
        assert helper.calls == []


def test_group_create_device_provisions_after_empty_inbound_without_start(caplog):
    helper = FakeHelper()
    with secure_client(make_application(helper)) as client:
        response = client.post(
            "/api/admin/groups",
            json={
                "display_name": "New group",
                "create_device": True,
                "country_id": "DE",
                "access_key": SECRET,
                "operation_id": "group-device-1",
            },
        )
        assert response.status_code == 200
        assert helper.calls == [
            (
                "group.create",
                {"display_name": "New group", "operation_id": "group-device-1"},
            ),
            (
                "device.provision",
                {
                    "group_id": "group-6",
                    "country_id": "DE",
                    "operation_id": "group-device-1:provision",
                    "access_key": SECRET,
                },
            ),
        ]
        assert response.json()["device"]["device_id"] == "group-6"
        assert_secret_free(response)
        assert not any(method in {"device.start", "device.login", "device.connect"} for method, _ in helper.calls)
    assert SECRET not in caplog.text
