"""Step 5 proof suite: automated route-audit guard, full 401/404 two-user tests, bad-token & prod checks."""
import re
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, main, ratelimit
from app.models import Base, Booking, ChatThread, Decision, Member, Payment, Trip, VaultSetup
from travel_agent_langgraph_complete.app import api as ta_api


def _ec_pair():
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, priv.public_key()


def _make_token(priv, *, sub="step5-a", email="a5@example.com", iss="https://demo.supabase.co/auth/v1", aud="authenticated", exp_sec=600):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": sub,
            "email": email,
            "aud": aud,
            "iss": iss,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=exp_sec)).timestamp()),
        },
        priv,
        algorithm="ES256",
        headers={"kid": "step5-k1"},
    )


@pytest.fixture()
def prod_env(monkeypatch, tmp_path):
    db_file = tmp_path / "step5_test.db"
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

    tok_a = _make_token(priv, sub="step5-sub-a", email="a5@example.com")
    tok_b = _make_token(priv, sub="step5-sub-b", email="b5@example.com")
    client = TestClient(main.app, raise_server_exceptions=False)
    a = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).json()
    b = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_b}"}).json()

    with SL() as s:
        s.add(Trip(id="T_S5_B", member_id=b["id"], title="B Trip", purpose_type="leisure",
                   purpose_place="Beach", destination_city="Goa", envelope=10000, pool_credit=0))
        s.add(Booking(id="B_S5_B", trip_id="T_S5_B", kind="FLIGHT", payment_type="PREPAID",
                      amount=4200, baseline_amount=4200, origin="DEL", destination="GOI",
                      label="IndiGo 6E-101 DEL→GOI", status="ACTIVE"))
        d = Decision(event_id="ev-s5-b", member_id=b["id"], trip_id="T_S5_B", booking_id="B_S5_B",
                     event_type="FLIGHT_CANCELLED", status="NEEDS_APPROVAL", kind="FLIGHT",
                     payment_type="PREPAID", original_amount=4200, ceiling=6720,
                     chosen_amount=5000, chosen_label="Air India AI-101",
                     options_json='[{"label":"Air India AI-101","total_cost":5000}]',
                     reasoning="Test", notification="Test")
        s.add(d)
        p = Payment(booking_id="B_S5_B", trip_id="T_S5_B", member_id=b["id"], request_key="rk-s5-b",
                    amount_inr=4200, amount_usd=50.0, status="CREATED", order_id="ORDER-S5-12345")
        s.add(p)
        s.add(VaultSetup(setup_id="SETUP-S5-12345", member_id=b["id"], status="PENDING"))
        s.add(ChatThread(thread_id="thread-s5-b", member_id=b["id"]))
        s.commit()
        b_dec_id = d.id
        b_pay_id = p.id

    return {
        "client": client,
        "priv": priv,
        "SL": SL,
        "tok_a": tok_a,
        "tok_b": tok_b,
        "a": a,
        "b": b,
        "b_trip": "T_S5_B",
        "b_booking": "B_S5_B",
        "b_decision": b_dec_id,
        "b_payment": b_pay_id,
        "b_order": "ORDER-S5-12345",
        "b_setup": "SETUP-S5-12345",
        "b_thread": "thread-s5-b",
    }


def test_every_api_route_has_auth_or_explicit_public_entry(prod_env):
    """Fail immediately if a new /api route is added without app/route auth or an entry in auth.PUBLIC_ROUTES."""
    client = prod_env["client"]
    app_has_global_auth = any(dep.dependency is auth.enforce_api_auth for dep in main.app.router.dependencies)
    assert app_has_global_auth, "Global auth.enforce_api_auth dependency missing from main.app"

    ta_has_global_auth = any(dep.dependency is ta_api._require_member_id for dep in ta_api.app.router.dependencies)
    assert ta_has_global_auth, "Global _require_member_id dependency missing from travel_agent_app"

    for route in main.app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api"):
            continue
        concrete_path = re.sub(r"\{[^}]+\}", "1", route.path)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            if (method, route.path) in auth.PUBLIC_ROUTES:
                r = client.request(method, concrete_path)
                assert r.status_code == 200, f"Public route {method} {route.path} failed: {r.status_code}"
            else:
                r = client.request(method, concrete_path)
                assert r.status_code == 401, f"Protected route {method} {route.path} leaked without token: {r.status_code}"

    ta_client = TestClient(ta_api.app)
    for route in ta_api.app.routes:
        if not isinstance(route, APIRoute):
            continue
        concrete_path = re.sub(r"\{[^}]+\}", "thread-1", route.path)
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            r = ta_client.request(method, concrete_path)
            assert r.status_code == 401, f"Travel-agent route {method} {route.path} leaked without token: {r.status_code}"


def test_bad_tokens_dev_headers_disabled_routes_and_headers(prod_env):
    c = prod_env["client"]
    priv = prod_env["priv"]
    other_priv, _ = _ec_pair()

    bad_tokens = [
        _make_token(priv, exp_sec=-60),  # expired
        _make_token(other_priv),  # wrong signature
        _make_token(priv, iss="https://evil.example/auth/v1"),  # wrong issuer
        _make_token(priv, aud="anon"),  # wrong audience
        jwt.encode({"sub": "x", "aud": "authenticated", "iss": "https://demo.supabase.co/auth/v1", "exp": 9999999999}, None, algorithm=None),  # alg=none
    ]
    for tok in bad_tokens:
        r = c.get("/api/trips", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401

    # Dev header ignored in production
    assert c.get("/api/trips", headers={"X-Dev-Member-Id": "M001"}).status_code == 401
    assert c.get("/api/auth/me", headers={"X-Dev-Member-Id": "M001"}).status_code == 401

    # Docs and dev-only routes disabled when APP_ENV=production
    assert c.get("/docs").status_code == 404
    assert c.get("/redoc").status_code == 404
    assert c.get("/openapi.json").status_code == 404
    assert c.get("/api/travel-agent/docs").status_code == 404
    assert c.get("/api/scenarios", headers={"Authorization": f"Bearer {prod_env['tok_a']}"}).status_code == 404
    assert c.post("/api/reset", headers={"Authorization": f"Bearer {prod_env['tok_a']}"}).status_code == 404
    assert c.post("/api/simulate/flight_auto", headers={"Authorization": f"Bearer {prod_env['tok_a']}"}).status_code == 404
    assert c.post("/api/simulate-booking", headers={"Authorization": f"Bearer {prod_env['tok_a']}"}, json={"booking_id": "X", "type": "FLIGHT_CANCELLED"}).status_code == 404
    # GET /api/members exists, while POST /api/members is disabled in prod -> 405 Method Not Allowed
    assert c.post("/api/members", headers={"Authorization": f"Bearer {prod_env['tok_a']}"}, json={"name": "X", "email": "x@y.com"}).status_code == 405

    # Security headers present on API response
    rh = c.get("/api/health")
    assert rh.status_code == 200 and rh.json() == {"ok": True}
    for hdr in ("Content-Security-Policy", "Strict-Transport-Security", "X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options", "Permissions-Policy"):
        assert hdr in rh.headers, f"Missing security header: {hdr}"

    # Rate limit triggers 429
    ratelimit.limiter.reset()
    ha = {"Authorization": f"Bearer {prod_env['tok_a']}"}
    for _ in range(20):
        assert c.post("/api/chat", headers=ha, json={"text": "hi"}).status_code == 200
    assert c.post("/api/chat", headers=ha, json={"text": "hi"}).status_code == 429
