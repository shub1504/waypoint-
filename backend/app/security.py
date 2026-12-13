"""Security headers middleware (CSP, HSTS, frame protection) and generic error handlers."""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app import config

log = logging.getLogger("waypoint.security")


def build_csp() -> str:
    """Build a Content-Security-Policy allowing Supabase, Google Auth, PayPal redirect, WS, and UI assets."""
    connect_sources = ["'self'", "ws:", "wss:"]
    if config.SUPABASE_URL:
        parsed = urlparse(config.SUPABASE_URL)
        if parsed.scheme and parsed.netloc:
            connect_sources.append(f"{parsed.scheme}://{parsed.netloc}")
            ws_scheme = "wss" if parsed.scheme == "https" else "ws"
            connect_sources.append(f"{ws_scheme}://{parsed.netloc}")

    directives = [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com data:",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        f"connect-src {' '.join(dict.fromkeys(connect_sources))}",
        "form-action 'self' https://www.sandbox.paypal.com https://accounts.google.com",
        "frame-ancestors 'none'",
        "object-src 'none'",
        "base-uri 'self'",
    ]
    return "; ".join(directives)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline security headers to every API and static frontend response."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", build_csp())
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=(), payment=()")
        if config.IS_PROD:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


def install_generic_error_handler(app: FastAPI) -> None:
    """Ensure unhandled exceptions never leak raw tracebacks or internal exception text to the browser."""
    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("Unhandled server error on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "Something went wrong. Please try again."})
