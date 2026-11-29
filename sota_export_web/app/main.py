import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .admin import router as admin_router
from .broker import router as broker_router
from .devices import router as devices_router
from .device import load_or_create_device_id, normalize_device_id
from .exporter import ExportError, normalize_access_key
from .helper_client import HelperClient, HelperError
from .jobs import JobManager
from .security import SESSION_COOKIE, SESSION_TTL, SessionStore, install_security

STATIC_DIR = Path(__file__).parent / "static"


class ScanRequest(BaseModel):
    access_key: str = Field(min_length=36, max_length=36)

    @field_validator("access_key")
    @classmethod
    def validate_access_key(cls, value: str) -> str:
        try:
            return normalize_access_key(value)
        except ExportError:
            raise ValueError("Invalid subscription UUID") from None


def create_app(
    export_function=None,
    device_id: str | None = None,
    helper_client: HelperClient | None = None,
    proxy_token: str | None = None,
) -> FastAPI:
    if device_id is None:
        data_dir = Path(os.environ.get("SOTA_DATA_DIR", ".data"))
        device_id = load_or_create_device_id(data_dir)
    device_id = normalize_device_id(device_id)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await app.state.jobs.close()

    app = FastAPI(
        title="Sota Export Web",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    manager = JobManager(device_id=device_id)
    if export_function is not None:
        manager._export = export_function
    app.state.jobs = manager
    app.state.helper = helper_client or HelperClient()
    app.state.sessions = SessionStore()
    install_security(
        app,
        app.state.sessions,
        proxy_token if proxy_token is not None else os.environ.get("SOTA_PROXY_TOKEN"),
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": "Invalid request."})

    @app.exception_handler(HelperError)
    async def helper_error(request: Request, error: HelperError):
        return JSONResponse(
            status_code=error.status_code,
            content={"detail": error.message, "code": error.code},
        )

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/session")
    async def session(request: Request):
        session_id, current = app.state.sessions.create_or_resume(
            request.cookies.get(SESSION_COOKIE)
        )
        forwarded_proto = request.headers.get("X-Forwarded-Proto", request.url.scheme)
        scheme = forwarded_proto.split(",", 1)[0].strip()
        response = JSONResponse({"csrf_token": current.csrf_token, "expires_in": SESSION_TTL})
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=SESSION_TTL,
            httponly=True,
            secure=(scheme == "https"),
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        app.state.sessions.delete(request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"status": "logged_out"})
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.headers["Clear-Site-Data"] = '"cache", "cookies", "storage"'
        return response

    @app.post("/api/scans", status_code=202)
    async def create_scan(payload: ScanRequest, request: Request):
        job = app.state.jobs.create(request.cookies[SESSION_COOKIE], payload.access_key)
        return job.public()

    @app.get("/api/scans/{job_id}")
    async def get_scan(job_id: str, request: Request):
        job = app.state.jobs.get(job_id, request.cookies.get(SESSION_COOKIE))
        if not job:
            return JSONResponse(status_code=404, content={"detail": "Задание не найдено."})
        return job.public()

    @app.get("/api/scans/{job_id}/download")
    async def download_scan(job_id: str, request: Request):
        job = app.state.jobs.get(job_id, request.cookies.get(SESSION_COOKIE))
        if not job or not job.archive or not job.download_name:
            return JSONResponse(status_code=404, content={"detail": "Архив не найден."})
        return Response(
            content=job.archive,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{job.download_name}"'},
        )

    @app.delete("/api/scans/{job_id}")
    async def delete_scan(job_id: str, request: Request):
        if not app.state.jobs.delete(job_id, request.cookies.get(SESSION_COOKIE)):
            return JSONResponse(status_code=404, content={"detail": "Задание не найдено."})
        return {"status": "deleted"}

    app.include_router(admin_router)
    app.include_router(broker_router)
    app.include_router(devices_router)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
