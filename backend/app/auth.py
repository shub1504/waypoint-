"""Supabase Auth JWT verification, default-deny route gate, ownership checks, and WS auth.

Identity rules:
- In production (or whenever a Bearer token is provided), identity comes ONLY
  from the cryptographically verified Supabase JWT (`sub` claim), never from
  request bodies, query strings, or URL path parameters.
- Demo accounts (M001..M003) and account switching work ONLY when APP_ENV=development.
- Ownership checks return HTTP 404 when a resource belongs to another user.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import jwt
from fastapi import Header, HTTPException
from starlette.requests import HTTPConnection
from jwt import InvalidTokenError, PyJWKClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.db import session_scope
from app.models import Booking, ChatThread, Decision, Member, Payment, Trip, VaultSetup

log = logging.getLogger("waypoint.auth")

_ALLOWED_ASYMMETRIC_ALGS = {"ES256", "RS256", "EdDSA"}
_DEMO_MEMBER_IDS = frozenset({"M001", "M002", "M003"})
_jwks_clients: dict[str, PyJWKClient] = {}

# Explicit list of endpoints allowed without authentication.
PUBLIC_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/api/health"),
    ("GET", "/api/auth/config"),
})

if config.IS_DEV:
    _DEV_DOCS = frozenset({
        ("GET", "/docs"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
        ("GET", "/docs/oauth2-redirect"),
    })
else:
    _DEV_DOCS = frozenset()


class AuthError(Exception):
    """Raised when an access token is missing, malformed, or fails verification."""


def _get_jwks_client(jwks_url: str) -> PyJWKClient:
    client = _jwks_clients.get(jwks_url)
    if client is None:
        client = PyJWKClient(jwks_url, cache_keys=True, lifespan=300)
        _jwks_clients[jwks_url] = client
    return client


def extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    tok = parts[1].strip()
    return tok or None


def verify_supabase_token(token: str) -> dict[str, Any]:
    """Verify signature, exp, iss, aud and sub of a Supabase access token."""
    if not token or not isinstance(token, str):
        raise AuthError("Missing access token")

    if not config.SUPABASE_URL and not config.SUPABASE_JWT_SECRET:
        raise AuthError("Authentication provider is not configured")

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise AuthError("Invalid token header") from exc

    alg = header.get("alg")
    if not alg or alg.lower() == "none":
        raise AuthError("Unsupported token algorithm")

    options = {
        "verify_signature": True,
        "verify_exp": True,
        "verify_nbf": True,
        "verify_iat": True,
        "verify_iss": bool(config.SUPABASE_ISSUER),
        "verify_aud": True,
        "require": ["exp", "aud", "sub"] + (["iss"] if config.SUPABASE_ISSUER else []),
    }

    decode_kwargs: dict[str, Any] = {
        "audience": config.SUPABASE_JWT_AUD,
        "options": options,
    }
    if config.SUPABASE_ISSUER:
        decode_kwargs["issuer"] = config.SUPABASE_ISSUER

    try:
        if alg in _ALLOWED_ASYMMETRIC_ALGS:
            if not config.SUPABASE_JWKS_URL:
                raise AuthError("SUPABASE_URL is required for asymmetric token verification")
            signing_key = _get_jwks_client(config.SUPABASE_JWKS_URL).get_signing_key_from_jwt(token)
            claims = jwt.decode(token, signing_key.key, algorithms=[alg], **decode_kwargs)
        elif alg == "HS256":
            if not config.SUPABASE_JWT_SECRET:
                raise AuthError("HS256 tokens require SUPABASE_JWT_SECRET")
            claims = jwt.decode(token, config.SUPABASE_JWT_SECRET, algorithms=["HS256"], **decode_kwargs)
        else:
            raise AuthError("Unsupported token algorithm")
    except AuthError:
        raise
    except InvalidTokenError as exc:
        raise AuthError("Invalid or expired session token") from exc
    except Exception as exc:
        log.warning("JWT verification error: %s", exc)
        raise AuthError("Unable to verify session token") from exc

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthError("Token missing subject")
    return claims


def _next_member_id(session: Session) -> str:
    nums = [
        int(m.group(1))
        for mid in session.scalars(select(Member.id)).all()
        if (m := re.fullmatch(r"M(\d+)", mid))
    ]
    nxt = max(nums, default=0) + 1
    while session.get(Member, f"M{nxt:03d}") is not None:
        nxt += 1
    return f"M{nxt:03d}"


def get_or_create_member_for_claims(session: Session, claims: dict[str, Any]) -> tuple[Member, bool]:
    """Look up Member by verified auth_user_id (`sub`). Create cleanly on first login."""
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthError("Token missing subject")

    existing = session.scalar(select(Member).where(Member.auth_user_id == sub))
    if existing is not None:
        return existing, False

    email = str(claims.get("email") or "").strip().lower()
    meta = claims.get("user_metadata") if isinstance(claims.get("user_metadata"), dict) else {}
    raw_name = str(meta.get("full_name") or meta.get("name") or "").strip()
    if not raw_name:
        raw_name = email.split("@", 1)[0].replace(".", " ").replace("_", " ").strip().title() if email else "Traveller"

    member = Member(
        id=_next_member_id(session),
        auth_user_id=sub,
        name=raw_name[:80] or "Traveller",
        email=(email or f"{sub[:12]}@users.waypoint")[:120],
        phone="",
        home_city="Delhi",
        budget_level="medium",
        alert_channel="Push",
        consent_autorebook=False,
        consent_history=False,
    )
    session.add(member)
    session.flush()
    return member, True


def resolve_member_from_headers(
    session: Session,
    authorization: str | None,
    dev_member_id: str | None = None,
) -> tuple[Member, bool]:
    """Resolve current Member from Bearer JWT, or (in APP_ENV=development only) dev demo header.

    Returns (member, is_newly_created).
    """
    token = extract_bearer_token(authorization)
    if token:
        try:
            claims = verify_supabase_token(token)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        return get_or_create_member_for_claims(session, claims)

    if config.IS_DEV:
        target_id = (dev_member_id or "M001").strip()
        m = session.get(Member, target_id)
        if m is not None and m.auth_user_id is not None:
            raise HTTPException(status_code=401, detail="Sign in required for this account")
        if m is None and target_id in _DEMO_MEMBER_IDS:
            m = session.scalar(select(Member).where(Member.auth_user_id.is_(None)).order_by(Member.id).limit(1))
        if m is None:
            raise HTTPException(status_code=401, detail="No demo member found; sign in required")
        return m, False

    raise HTTPException(status_code=401, detail="Authentication required")


def enforce_api_auth(
    conn: HTTPConnection,
    authorization: str | None = Header(default=None),
    x_dev_member_id: str | None = Header(default=None),
) -> str | None:
    """Default-deny FastAPI gate applied at app level: every /api route requires auth unless explicitly public."""
    if conn.scope.get("type") == "websocket":
        return None
    method = getattr(conn, "method", "GET").upper()
    path = conn.url.path
    key = (method, path)
    if key in PUBLIC_ROUTES or (config.IS_DEV and key in _DEV_DOCS):
        return None
    # Non-API GET/HEAD requests serve static frontend assets / SPA shell (checked for traversal & dotfiles there).
    if method in ("GET", "HEAD") and path != "/api" and not path.startswith("/api/"):
        if path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect") and config.IS_PROD:
            raise HTTPException(status_code=404, detail="Not found")
        return None
    cached = getattr(conn.state, "member_id", None)
    if cached:
        return cached
    with session_scope() as s:
        m, created = resolve_member_from_headers(s, authorization, x_dev_member_id)
        conn.state.member_id = m.id
        conn.state.auth_created = created
        return m.id


def current_member_id(
    conn: HTTPConnection,
    authorization: str | None = Header(default=None),
    x_dev_member_id: str | None = Header(default=None),
) -> str:
    """FastAPI dependency returning the authenticated member_id (never trusts body/URL)."""
    cached = getattr(conn.state, "member_id", None)
    if cached:
        return cached
    with session_scope() as s:
        m, created = resolve_member_from_headers(s, authorization, x_dev_member_id)
        conn.state.member_id = m.id
        conn.state.auth_created = created
        return m.id


def require_owned(
    session: Session,
    model: type,
    obj_id: Any,
    owner_member_id: str,
    detail: str | None = None,
) -> Any:
    """Reusable ownership check for member, trip, booking, decision, payment, vault setup & chat thread.

    Always raises HTTP 404 when the resource does not exist OR belongs to another user.
    """
    if obj_id is None or str(obj_id).strip() == "":
        raise HTTPException(status_code=404, detail=detail or "Not found")

    if model is Member:
        row = session.get(Member, obj_id)
        if row is None or row.id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown member")
        return row

    if model is Trip:
        row = session.get(Trip, obj_id)
        if row is None or row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown trip")
        return row

    if model is Booking:
        row = session.get(Booking, obj_id)
        trip = session.get(Trip, row.trip_id) if row is not None else None
        if row is None or trip is None or trip.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown booking")
        return row

    if model is Decision:
        row = session.get(Decision, obj_id)
        if row is None or row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown decision")
        return row

    if model is Payment:
        row = session.get(Payment, obj_id)
        if row is None or row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown payment")
        return row

    if model is VaultSetup:
        row = session.scalar(select(VaultSetup).where(VaultSetup.setup_id == str(obj_id)))
        if row is None or row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown PayPal setup")
        return row

    if model is ChatThread:
        row = session.get(ChatThread, str(obj_id))
        if row is None or row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail=detail or "Unknown thread")
        return row

    raise TypeError(f"Unsupported ownership model: {model}")


def bind_or_check_thread(session: Session, thread_id: str, owner_member_id: str) -> ChatThread:
    """Bind a new thread_id to the logged-in member, or return 404 if owned by another user."""
    tid = str(thread_id or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="Invalid thread_id")
    row = session.get(ChatThread, tid)
    if row is not None:
        if row.member_id != owner_member_id:
            raise HTTPException(status_code=404, detail="Unknown thread")
        return row
    row = ChatThread(thread_id=tid, member_id=owner_member_id)
    session.add(row)
    session.flush()
    return row


def is_allowed_ws_origin(origin: str | None) -> bool:
    """Validate WebSocket Origin header against exact configured origins (no wildcard)."""
    if not origin:
        return False
    clean = origin.strip().rstrip("/")
    allowed = {o.strip().rstrip("/") for o in config.CORS_ORIGINS if o.strip() and o.strip() != "*"}
    return clean in allowed


def authenticate_ws_frame(payload: Any) -> str:
    """Authenticate a WebSocket first-frame payload without putting tokens in the URL."""
    if not isinstance(payload, dict) or payload.get("type") != "auth":
        raise AuthError("Expected auth handshake frame")

    token = payload.get("token")
    if isinstance(token, str) and token.strip():
        claims = verify_supabase_token(token.strip())
        with session_scope() as s:
            m, _ = get_or_create_member_for_claims(s, claims)
            return m.id

    if config.IS_DEV:
        dev_id = payload.get("dev_member_id")
        if isinstance(dev_id, str) and dev_id.strip():
            with session_scope() as s:
                m, _ = resolve_member_from_headers(s, None, dev_id.strip())
                return m.id

    raise AuthError("Authentication required")
