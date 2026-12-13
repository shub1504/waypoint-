"""Step 0 tests: StartJourney flight booking charges saved sandbox PayPal & verifies fare on server."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, journey, main, payments, ratelimit
from app.models import Base, Booking, Member, Payment, Trip, VaultToken
from app.paypal_client import PayPalError


def _ec_pair():
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, priv.public_key()


def _make_jwt(priv, sub: str, email: str):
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
        headers={"kid": "step0-k1"},
    )


@pytest.fixture()
def env(monkeypatch, tmp_path):
    db_file = tmp_path / "step0_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    monkeypatch.setattr(config, "IS_DEV", False)
    monkeypatch.setattr(config, "IS_PROD", True)
    monkeypatch.setattr(config, "USE_PAYPAL", True)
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

    tok_a = _make_jwt(priv, "sub-f0-a", "fa@example.com")
    tok_b = _make_jwt(priv, "sub-f0-b", "fb@example.com")
    c = TestClient(main.app, raise_server_exceptions=False)
    a = c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).json()
    b = c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_b}"}).json()
    return {"client": c, "SL": SL, "tok_a": tok_a, "tok_b": tok_b, "a": a, "b": b}


def test_flight_book_verifies_fare_charges_paypal_and_keeps_manual_uncharged(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    hb = {"Authorization": f"Bearer {env['tok_b']}"}
    future_date = (datetime.now().date() + timedelta(days=5)).strftime("%Y-%m-%d")

    flights = journey.get_flights_for_booking("DEL", "BOM", future_date)
    pick = flights[0]
    real_fare = float(pick["fare"])

    # 1. Auth & cross-user ownership checks
    payload = {
        "flight_no": pick["flight_no"],
        "date": future_date,
        "from": "DEL",
        "to": "BOM",
        "budget": real_fare + 500,
        "fare": 1.0,  # tampered browser price must be ignored
    }
    assert c.post("/api/journey/book-flight", json=payload).status_code == 401
    assert c.post("/api/journey/book-flight", headers=hb, json={**payload, "member_id": env["a"]["id"]}).status_code == 404

    # 2. Missing saved PayPal -> 400 and creates nothing
    r_nopay = c.post("/api/journey/book-flight", headers=ha, json=payload)
    assert r_nopay.status_code == 400
    assert "PayPal" in r_nopay.json()["detail"]
    with SL() as s:
        assert s.scalar(select(func.count(Trip.id))) == 0
        assert s.scalar(select(func.count(Booking.id))) == 0

    # Save sandbox vault token for user A
    with SL() as s:
        s.add(VaultToken(member_id=env["a"]["id"], vault_id="VAULT-TEST-123", active=True))
        s.commit()

    # 3. Over budget without confirmation -> 409 and creates nothing
    r_over = c.post(
        "/api/journey/book-flight",
        headers=ha,
        json={**payload, "budget": 100.0, "confirm_over_budget": False},
    )
    assert r_over.status_code == 409
    with SL() as s:
        assert s.scalar(select(func.count(Trip.id))) == 0

    # 4. PayPal failure rolls back cleanly -> 400, 0 trips, 0 bookings
    def fail_charge(*_a, **_kw):
        raise PayPalError("Sandbox declined")

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", fail_charge)
    r_fail = c.post("/api/journey/book-flight", headers=ha, json=payload)
    assert r_fail.status_code == 400
    with SL() as s:
        assert s.scalar(select(func.count(Trip.id))) == 0
        assert s.scalar(select(func.count(Booking.id))) == 0

    # 5. Successful booking ignores tampered fare=1.0, charges real_fare once, captures Payment
    charged = []

    def ok_charge(vault_id, usd, desc, request_id=None):
        charged.append((vault_id, str(usd), desc))
        return {
            "id": "ORD-FL-1",
            "status": "COMPLETED",
            "purchase_units": [{"payments": {"captures": [{"id": "CAP-FL-1", "amount": {"value": str(usd)}}]}}],
        }

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", ok_charge)
    r_ok = c.post("/api/journey/book-flight", headers=ha, json=payload)
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["amount"] == real_fare
    assert body["payment_status"] == "CAPTURED"
    assert len(charged) == 1

    # Duplicate booking returns 409 and does NOT charge a second time
    r_dup = c.post("/api/journey/book-flight", headers=ha, json=payload)
    assert r_dup.status_code == 409
    assert len(charged) == 1

    # 6. Manual Add Trip (/api/trips) remains completely uncharged
    r_manual = c.post(
        "/api/trips",
        headers=ha,
        json={
            "title": "Manual flight",
            "destination": "BOM",
            "purpose_type": "leisure",
            "transports": [{"kind": "FLIGHT", "origin": "DEL", "destination": "BOM", "name": "IndiGo 6E-999", "price": 4500}],
            "hotels": [],
        },
    )
    assert r_manual.status_code == 200
    assert len(charged) == 1
    with SL() as s:
        assert s.scalar(select(func.count(Payment.id))) == 1
