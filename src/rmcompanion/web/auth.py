"""Optional companion token for the REST API and HTTP MCP transport."""

from __future__ import annotations

import hmac
import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from rmcompanion.store.db import Database

SESSION_COOKIE = "rmc_session"


class SessionLoginRequest(BaseModel):
    token: str = ""


def _token(db: Database) -> str:
    env_token = db.settings.api_token.strip()
    if env_token:
        return env_token
    cached: str | None = getattr(db, "_cached_api_token", None)
    if cached is None:
        cached = db.get_state("api_token").strip()
        db._cached_api_token = cached
    return cached


def _session_value(token: str) -> str:
    # Rotation invalidates sessions without putting the API token itself in cookies.
    return hmac.digest(token.encode(), b"rmc_session", "sha256").hex()


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    return forwarded_proto.split(",")[0].strip().lower() == "https"


def _set_session(request: Request, response: Response, token: str) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        SESSION_COOKIE,
        _session_value(token) if token else "",
        max_age=None if token else 0,
        httponly=True,
        samesite="strict",
        secure=_is_https(request),
    )


class ApiTokenAuthMiddleware:
    def __init__(self, app: ASGIApp, *, db: Database) -> None:
        self.app = app
        self.db = db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = get_route_path(scope)
            if path in ("/api", "/mcp") or path.startswith(("/api/", "/mcp/")):
                request = Request(scope)
                token = _token(self.db)
                scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
                authenticated = bool(token) and (
                    (scheme.lower() == "bearer" and hmac.compare_digest(bearer.strip().encode(), token.encode()))
                    or hmac.compare_digest(request.cookies.get(SESSION_COOKIE, "").encode(), _session_value(token).encode())
                )
                if request.method == "GET" and path == "/api/status":
                    request.state.auth_required = bool(token)
                    request.state.authenticated = authenticated
                elif token and not authenticated and (request.method, path) != ("POST", "/api/auth/session"):
                    await JSONResponse({"detail": "token required"}, status_code=401)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def get_auth_router(db: Database) -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.post("/auth/session")
    def login(payload: SessionLoginRequest, request: Request, response: Response):
        token = _token(db)
        if token and not hmac.compare_digest(payload.token.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="token required")
        _set_session(request, response, token)
        return {"ok": True, "auth_required": bool(token)}

    @r.delete("/auth/session")
    def logout(request: Request, response: Response):
        _set_session(request, response, "")
        return {"ok": True}

    @r.get("/settings/security")
    def security_settings():
        if db.settings.api_token.strip():
            return {"auth_required": True, "source": "environment"}
        active = bool(_token(db))
        return {"auth_required": active, "source": "database" if active else "none"}

    @r.post("/settings/security/token")
    @r.delete("/settings/security/token")
    def change_token(request: Request, response: Response):
        if db.settings.api_token.strip():
            raise HTTPException(status_code=409, detail="API token is managed by RMC_API_TOKEN")
        token = secrets.token_urlsafe(32) if request.method == "POST" else ""
        db.set_state("api_token", token)
        db._cached_api_token = token
        _set_session(request, response, token)
        result = {"ok": True, **security_settings()}
        if token:
            result["token"] = token
        return result

    return r
