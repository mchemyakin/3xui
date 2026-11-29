import asyncio
import io
import time
import zipfile

from fastapi.testclient import TestClient

from app.exporter import ExportResult, export_subscription
from app.jobs import JobManager
from app.main import create_app
from tests.conftest import TEST_DEVICE, TEST_KEY

PROXY_TOKEN = "test-proxy-token"
PROXY_HEADERS = {
    "X-Sota-Proxy-Token": PROXY_TOKEN,
    "Origin": "https://testserver",
    "Sec-Fetch-Site": "same-origin",
}


def secure_client(application):
    client = TestClient(application, base_url="https://testserver", headers=PROXY_HEADERS)
    response = client.get("/api/session")
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client


def make_client(api):
    async def fake_export(access_key, device_id, progress):
        return await export_subscription(
            access_key, device_id, progress=progress, transport=api.transport
        )

    application = create_app(
        export_function=fake_export, device_id=TEST_DEVICE, proxy_token=PROXY_TOKEN
    )
    return secure_client(application)


def wait_for_completion(client, job_id):
    for _ in range(100):
        response = client.get(f"/api/scans/{job_id}")
        job = response.json()
        if job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.02)
    raise AssertionError("Background scan did not finish")


def test_scan_session_download_and_delete(fake_api):
    with make_client(fake_api) as client:
        response = client.post("/api/scans", json={"access_key": TEST_KEY})
        assert response.status_code == 202
        assert TEST_KEY not in response.text
        cookie = client.get("/api/session").headers["set-cookie"].lower()
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert "secure" in cookie

        job_id = response.json()["id"]
        job = wait_for_completion(client, job_id)
        assert job["status"] == "completed"
        assert job["exported"] == 2
        assert job["subscription"]["name"] == "Test key"
        assert TEST_KEY not in str(job)

        download = client.get(job["download_url"])
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            assert len(archive.namelist()) == 12
            for name in archive.namelist():
                assert TEST_KEY.encode() not in archive.read(name)

        assert client.request("DELETE", f"/api/scans/{job_id}", json={}).status_code == 200
        assert client.get(f"/api/scans/{job_id}").status_code == 404


def test_logout_invalidates_session_and_clears_browser_state(fake_api):
    with make_client(fake_api) as client:
        response = client.post("/api/logout", json={})
        assert response.status_code == 200
        assert response.json() == {"status": "logged_out"}
        assert "clear-site-data" in response.headers
        assert "max-age=0" in response.headers["set-cookie"].lower()
        assert client.post("/api/scans", json={"access_key": TEST_KEY}).status_code == 403


def test_result_is_not_available_to_another_session(fake_api):
    application = make_client(fake_api).app
    with secure_client(application) as owner:
        job_id = owner.post("/api/scans", json={"access_key": TEST_KEY}).json()["id"]
        wait_for_completion(owner, job_id)
        with secure_client(application) as stranger:
            assert stranger.get(f"/api/scans/{job_id}").status_code == 404
            assert stranger.get(f"/api/scans/{job_id}/download").status_code == 404
            assert stranger.request("DELETE", f"/api/scans/{job_id}", json={}).status_code == 404


def test_invalid_key_response_does_not_reflect_input(fake_api):
    with make_client(fake_api) as client:
        response = client.post("/api/scans", json={"access_key": "invalid-secret-value"})
        assert response.status_code == 422
        assert "invalid-secret-value" not in response.text


def test_static_frontend_and_health(fake_api):
    with make_client(fake_api) as client:
        health = client.get("/api/health")
        assert health.json() == {"status": "ok"}
        page = client.get("/")
        assert page.status_code == 200
        assert "Sota Export" in page.text
        assert "https://" not in page.text
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["cache-control"] == "no-store"


def test_frontend_does_not_use_browser_storage():
    from pathlib import Path

    static = Path(__file__).parents[1] / "app" / "static"
    javascript = (static / "app.js").read_text(encoding="utf-8")
    page = (static / "index.html").read_text(encoding="utf-8")
    assert "localStorage" not in javascript
    assert "sessionStorage" not in javascript
    assert "localStorage" not in page
    assert "sessionStorage" not in page


def test_exports_are_sequential(monkeypatch):
    monkeypatch.setattr("app.jobs.build_archive", lambda result: b"fake-archive")
    active = 0
    maximum_active = 0

    async def fake_export(access_key, device_id, progress):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(0)
        active -= 1
        return ExportResult({}, [], [], [], "start", "finish")

    async def scenario():
        manager = JobManager(export_function=fake_export, device_id=TEST_DEVICE)
        first = manager.create("first-session", TEST_KEY)
        second = manager.create("second-session", TEST_KEY)
        await asyncio.gather(first.task, second.task)
        assert first.status == second.status == "completed"
        await manager.close()

    asyncio.run(scenario())
    assert maximum_active == 1
