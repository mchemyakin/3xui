import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SESSION_COOKIE = "__Host-sota_export_session"
PROXY_HEADER = "X-Sota-Proxy-Token"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TTL = 3600
MAX_SESSIONS = 4096
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(slots=True)
class Session:
    csrf_token: str
    expires_at: float


class SessionStore:
    def __init__(self, ttl: int = SESSION_TTL) -> None:
        self.ttl = ttl
        self._sessions: dict[str, Session] = {}

    def create_or_resume(self, session_id: str | None) -> tuple[str, Session]:
        now = time.monotonic()
        self._purge(now)
        if session_id and self.is_valid(session_id):
            session = self._sessions[session_id]
            session.expires_at = now + self.ttl
            return session_id, session
        session_id = secrets.token_urlsafe(32)
        session = Session(secrets.token_urlsafe(32), now + self.ttl)
        self._sessions[session_id] = session
        return session_id, session

    def is_valid(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        session = self._sessions.get(session_id)
        if session is None:
            return False
        if session.expires_at <= time.monotonic():
            self._sessions.pop(session_id, None)
            return False
        return True

    def valid_csrf(self, session_id: str | None, token: str | None) -> bool:
        if not self.is_valid(session_id) or not token:
            return False
        return secrets.compare_digest(
            self._sessions[session_id].csrf_token.encode("utf-8"), token.encode("utf-8")
        )

    def _purge(self, now: float) -> None:
        expired = [key for key, value in self._sessions.items() if value.expires_at <= now]
        for key in expired:
            self._sessions.pop(key, None)
        if len(self._sessions) >= MAX_SESSIONS:
            oldest = sorted(self._sessions, key=lambda key: self._sessions[key].expires_at)
            for key in oldest[: len(self._sessions) - MAX_SESSIONS + 1]:
                self._sessions.pop(key, None)


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("Origin")
    fetch_site = request.headers.get("Sec-Fetch-Site")
    host = request.headers.get("Host")
    if not origin or not host or fetch_site != "same-origin":
        return False
    scheme = request.headers.get("X-Forwarded-Proto", request.url.scheme).split(",", 1)[0].strip()
    if scheme not in {"http", "https"}:
        return False
    try:
        parsed = urlsplit(origin)
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host_parts = urlsplit(f"{scheme}://{host}")
        host_port = host_parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False
    return (
        parsed.scheme == scheme
        and parsed.hostname == host_parts.hostname
        and origin_port == host_port
        and not parsed.username
        and not parsed.password
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
    )


def install_security(app: FastAPI, sessions: SessionStore, proxy_token: str | None) -> None:
    expected_proxy_token = proxy_token or ""

    @app.middleware("http")
    async def protect(request: Request, call_next):
        response = None
        if request.url.path != "/api/health" and not request.url.path.startswith("/api/broker/exports/"):
            supplied_proxy_token = request.headers.get(PROXY_HEADER, "")
            if not expected_proxy_token or not secrets.compare_digest(
                supplied_proxy_token.encode("utf-8"), expected_proxy_token.encode("utf-8")
            ):
                response = JSONResponse(status_code=403, content={"detail": "Forbidden."})

        session_id = request.cookies.get(SESSION_COOKIE)
        if response is None and request.method in MUTATING_METHODS:
            if not sessions.is_valid(session_id) or not sessions.valid_csrf(
                session_id, request.headers.get(CSRF_HEADER)
            ):
                response = JSONResponse(status_code=403, content={"detail": "Forbidden."})
            else:
                content_type = request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type != "application/json":
                    response = JSONResponse(status_code=415, content={"detail": "Invalid request."})
                elif not _same_origin(request):
                    response = JSONResponse(status_code=403, content={"detail": "Forbidden."})

        if response is None:
            response = await call_next(request)
        response.headers["Cache-Control"] = (
            "private, no-store"
            if request.url.path.startswith("/api/broker/exports/")
            else "no-store"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response
