"""Step 4 verification tests: rate limits, proxy IP extraction, security headers, CORS, generic errors, input limits, LangSmith, SPA static host."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, main, ratelimit
from app.models import Base


def _ec_pair():
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, priv.public_key()


def _token(priv, sub: str, email: str):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": sub,
            "email": email,
            "aud": "authenticated",
            "iss": "https://demo.supabase.co/auth/v1",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        },
        priv,
        algorithm="ES256",
        headers={"kid": "k1"},
    )


@pytest.fixture()
def hardened_app(monkeypatch, tmp_path):
    db_file = tmp_path / "step4_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    monkeypatch.setattr(config, "IS_DEV", False)
    monkeypatch.setattr(config, "IS_PROD", True)
    monkeypatch.setattr(config, "CORS_ORIGINS", ["http://localhost:5173"])
    monkeypatch.setattr(config, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_ISSUER", "https://demo.supabase.co/auth/v1")
    monkeypatch.setattr(config, "SUPABASE_JWKS_URL", "https://demo.supabase.co/auth/v1/.well-known/jwks.json")
    monkeypatch.setattr(config, "SUPABASE_JWT_AUD", "authenticated")
    monkeypatch.setattr(config, "SUPABASE_JWT_SECRET", "")
    ratelimit.limiter.reset()

    priv, pub = _ec_pair()

    class _Key:
        key = pub

    class _Client:
        def get_signing_key_from_jwt(self, _tok):
            return _Key()

    monkeypatch.setattr(auth, "_jwks_clients", {"https://demo.supabase.co/auth/v1/.well-known/jwks.json": _Client()})
    tok_a = _token(priv, "step4-user-a", "a4@example.com")
    tok_b = _token(priv, "step4-user-b", "b4@example.com")
    client = TestClient(main.app, raise_server_exceptions=False)
    return client, tok_a, tok_b


def test_health_minimal_and_security_headers_and_cors(hardened_app):
    client, tok_a, _ = hardened_app
    r = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert "Content-Security-Policy" in r.headers
    assert "media-src 'self' blob:" in r.headers["Content-Security-Policy"]
    assert "Strict-Transport-Security" in r.headers
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "camera=()" in r.headers["Permissions-Policy"]
    assert "microphone=(self)" in r.headers["Permissions-Policy"]
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"

    # Disallowed origin gets no CORS allow header
    r_evil = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r_evil.headers

    # /api/system/status requires auth
    assert client.get("/api/system/status").status_code == 401
    rs = client.get("/api/system/status", headers={"Authorization": f"Bearer {tok_a}"})
    assert rs.status_code == 200 and "chat" in rs.json() and "bus" not in rs.json()


def test_rate_limit_per_user_and_render_proxy_ip(hardened_app):
    client, tok_a, tok_b = hardened_app
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    # Exceed chat rate limit (20/min) for User A
    for _ in range(20):
        resp = client.post("/api/chat", headers=ha, json={"text": "hello"})
        assert resp.status_code == 200
    r429 = client.post("/api/chat", headers=ha, json={"text": "hello"})
    assert r429.status_code == 429
    assert "Retry-After" in r429.headers

    # User B has an independent quota
    assert client.post("/api/chat", headers=hb, json={"text": "hello"}).status_code == 200

    # Unauthenticated /api/auth/config uses rightmost X-Forwarded-For IP (Render edge), ignoring spoofed leftmost IP
    ratelimit.limiter.reset()
    for i in range(60):
        r = client.get("/api/auth/config", headers={"X-Forwarded-For": f"10.0.0.{i}, 198.51.100.7"})
        assert r.status_code == 200
    # 61st request from the same true rightmost IP (even with a different spoofed leftmost IP) is blocked
    r_ip_429 = client.get("/api/auth/config", headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.7"})
    assert r_ip_429.status_code == 429


def test_generic_errors_and_input_limits(hardened_app):
    client, tok_a, _ = hardened_app
    ha = {"Authorization": f"Bearer {tok_a}"}

    # Oversized chat text rejected (422)
    assert client.post("/api/chat", headers=ha, json={"text": "x" * 2001}).status_code == 422
    # Oversized history list rejected (422)
    assert client.post("/api/chat", headers=ha, json={"text": "hi", "history": [{"from": "me", "text": "a"}] * 21}).status_code == 422

    # Chat stream must NOT expose raw exception text
    with patch.object(main, "_process_chat_turn", side_effect=RuntimeError("SECRET_SQL_TRACE_LEAK")):
        r = client.post("/api/chat/stream", headers=ha, json={"text": "hello"})
        assert r.status_code == 200
        assert "SECRET_SQL_TRACE_LEAK" not in r.text
        assert "Unable to process your message right now" in r.text


def test_spa_static_hosting_blocks_api_fallback_dotfiles_traversal_and_maps(hardened_app, monkeypatch, tmp_path):
    client, tok_a, _ = hardened_app
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>Waypoint</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    (dist / "assets" / "app.js.map").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(main, "FRONTEND_DIST", dist)

    # SPA root serves index.html with security headers
    r_root = client.get("/")
    assert r_root.status_code == 200 and "Waypoint" in r_root.text
    assert "Content-Security-Policy" in r_root.headers

    # Unknown /api route never returns index.html (always 404)
    r_api_unauth = client.get("/api/nonexistent")
    assert r_api_unauth.status_code == 404 and "Waypoint" not in r_api_unauth.text
    r_api_404 = client.get("/api/nonexistent", headers={"Authorization": f"Bearer {tok_a}"})
    assert r_api_404.status_code == 404 and "Waypoint" not in r_api_404.text

    # Hidden files, traversal, .map, /docs return 404
    for bad in ("/.env", "/.git/config", "/assets/app.js.map", "/docs", "/redoc", "/openapi.json", "/assets/missing.js"):
        rb = client.get(bad)
        assert rb.status_code == 404, f"Expected 404 for {bad}, got {rb.status_code}"


def test_langsmith_off_by_default():
    assert config.LANGSMITH_TRACING is False
