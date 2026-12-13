"""Step 2 verification tests: Supabase JWT verification, first-login provisioning, dev vs prod gating, and Postgres RLS SQL."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, main, payments
from app.models import Base, Member, Trip


def _ec_keypair():
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key()
    return priv, pub


def _make_es256_token(priv_key, *, sub="550e8400-e29b-41d4-a716-446655440000", email="alice@example.com",
                      iss="https://demo.supabase.co/auth/v1", aud="authenticated", exp_delta_sec=300):
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "email": email,
        "aud": aud,
        "iss": iss,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=exp_delta_sec)).timestamp()),
        "user_metadata": {"full_name": "Alice Tester"},
    }
    return jwt.encode(payload, priv_key, algorithm="ES256", headers={"kid": "test-kid-1"})


@pytest.fixture()
def isolated_db(monkeypatch, tmp_path):
    db_file = tmp_path / "step2_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    yield eng, SL, db_file


def test_es256_jwt_verification_checks_sig_exp_iss_aud(monkeypatch):
    priv, pub = _ec_keypair()
    other_priv, _ = _ec_keypair()

    monkeypatch.setattr(config, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_ISSUER", "https://demo.supabase.co/auth/v1")
    monkeypatch.setattr(config, "SUPABASE_JWKS_URL", "https://demo.supabase.co/auth/v1/.well-known/jwks.json")
    monkeypatch.setattr(config, "SUPABASE_JWT_AUD", "authenticated")
    monkeypatch.setattr(config, "SUPABASE_JWT_SECRET", "")

    class _FakeSigningKey:
        key = pub

    class _FakeJWKClient:
        def get_signing_key_from_jwt(self, _tok):
            return _FakeSigningKey()

    monkeypatch.setattr(auth, "_jwks_clients", {"https://demo.supabase.co/auth/v1/.well-known/jwks.json": _FakeJWKClient()})

    valid = _make_es256_token(priv)
    claims = auth.verify_supabase_token(valid)
    assert claims["sub"] == "550e8400-e29b-41d4-a716-446655440000"

    # Wrong signature
    bad_sig = _make_es256_token(other_priv)
    with pytest.raises(auth.AuthError):
        auth.verify_supabase_token(bad_sig)

    # Expired token
    expired = _make_es256_token(priv, exp_delta_sec=-30)
    with pytest.raises(auth.AuthError):
        auth.verify_supabase_token(expired)

    # Wrong issuer
    bad_iss = _make_es256_token(priv, iss="https://evil.supabase.co/auth/v1")
    with pytest.raises(auth.AuthError):
        auth.verify_supabase_token(bad_iss)

    # Wrong audience
    bad_aud = _make_es256_token(priv, aud="anon")
    with pytest.raises(auth.AuthError):
        auth.verify_supabase_token(bad_aud)

    # alg=none rejected
    none_tok = jwt.encode({"sub": "x", "aud": "authenticated", "iss": "https://demo.supabase.co/auth/v1", "exp": 9999999999}, None, algorithm=None)
    with pytest.raises(auth.AuthError):
        auth.verify_supabase_token(none_tok)


def test_first_login_creates_clean_member_and_persists_across_restart(monkeypatch, isolated_db):
    eng, SL, db_file = isolated_db
    priv, pub = _ec_keypair()

    monkeypatch.setattr(config, "IS_DEV", False)
    monkeypatch.setattr(config, "IS_PROD", True)
    monkeypatch.setattr(config, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_ISSUER", "https://demo.supabase.co/auth/v1")
    monkeypatch.setattr(config, "SUPABASE_JWKS_URL", "https://demo.supabase.co/auth/v1/.well-known/jwks.json")
    monkeypatch.setattr(config, "SUPABASE_JWT_AUD", "authenticated")
    monkeypatch.setattr(config, "SUPABASE_JWT_SECRET", "")

    class _FakeSigningKey:
        key = pub

    class _FakeJWKClient:
        def get_signing_key_from_jwt(self, _tok):
            return _FakeSigningKey()

    monkeypatch.setattr(auth, "_jwks_clients", {"https://demo.supabase.co/auth/v1/.well-known/jwks.json": _FakeJWKClient()})

    client = TestClient(main.app)
    token = _make_es256_token(priv, sub="11111111-2222-3333-4444-555555555555", email="real@example.com")

    # Old otp_testing routes are gone
    assert client.post("/api/auth/request-otp", json={"email": "real@example.com"}).status_code == 404
    assert client.post("/api/auth/verify-otp", json={"email": "real@example.com", "otp": "123456"}).status_code == 404

    # Production ignores dev header
    assert client.get("/api/auth/me", headers={"X-Dev-Member-Id": "M001"}).status_code == 401

    # First login provisions clean Member: consent off, 0 trips, no PayPal
    r1 = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r1.status_code == 200
    me = r1.json()
    assert me["is_new"] is True
    assert me["email"] == "real@example.com"
    assert me["consent_autorebook"] is False
    assert me["consent_history"] is False

    with SL() as s:
        assert s.scalars(select(Trip).where(Trip.member_id == me["id"])).all() == []
        assert payments.has_saved_paypal(s, me["id"]) is False

    # Update profile and verify persistence with a brand new engine/session (simulating server restart)
    r_patch = client.patch(
        f"/api/members/{me['id']}",
        json={"home_city": "Mumbai", "consent_autorebook": True},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["home_city"] == "Mumbai"
    assert r_patch.json()["consent_autorebook"] is True

    # Reopen SQLite file from scratch to verify persistence
    eng2 = create_engine(f"sqlite:///{db_file}")
    SL2 = sessionmaker(bind=eng2, expire_on_commit=False)
    with SL2() as s2:
        saved = s2.get(Member, me["id"])
        assert saved is not None
        assert saved.auth_user_id == "11111111-2222-3333-4444-555555555555"
        assert saved.home_city == "Mumbai"
        assert saved.consent_autorebook is True


def test_postgres_url_normalization_and_rls_statements():
    url = db.normalize_database_url("postgresql://postgres.abc:pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres")
    assert url.startswith("postgresql+psycopg://")
    assert "sslmode=require" in url

    # Password with unencoded '@' must be encoded so host resolution does not split inside password
    url_at = db.normalize_database_url("postgresql://postgres.abc:my@pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres")
    assert url_at.startswith("postgresql+psycopg://postgres.abc:my%40pass@aws-0-ap-south-1.pooler.supabase.com:5432/postgres")

    stmts = db.rls_statements()
    assert len(stmts) == len(db.APP_TABLES)
    for table in ("members", "trips", "bookings", "payments", "vault_tokens"):
        assert f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;' in stmts


def test_dev_mode_demo_accounts_and_protection_of_real_users(monkeypatch, isolated_db):
    from app import seed
    eng, SL, _ = isolated_db
    monkeypatch.setattr(config, "IS_DEV", True)
    monkeypatch.setattr(config, "IS_PROD", False)

    with SL() as s:
        seed.seed(s)
        s.add(Member(
            id="M009", auth_user_id="real-sub-999", name="Real User", email="real9@example.com",
            phone="", home_city="Delhi", budget_level="medium", alert_channel="Push",
            consent_autorebook=False, consent_history=False,
        ))
        s.commit()

    client = TestClient(main.app)
    r = client.get("/api/auth/me", headers={"X-Dev-Member-Id": "M002"})
    assert r.status_code == 200 and r.json()["id"] == "M002"

    # Even in dev mode, X-Dev-Member-Id must never impersonate a real Supabase user
    r_real = client.get("/api/auth/me", headers={"X-Dev-Member-Id": "M009"})
    assert r_real.status_code == 401
