"""Step 2 tests: Cancel re-check, price change, over limit, Q1 whole-trip main leg, Q2 disruption single card, and ownership 404."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import agent, auth, backups, config, db, explore, main, ratelimit
from app.models import Base, Booking, BookingBackup, Member, Trip
from app.scenarios import build_event
from app.seed import seed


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
        headers={"kid": "step2-k1"},
    )


@pytest.fixture()
def env(monkeypatch, tmp_path):
    db_file = tmp_path / "step2_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    monkeypatch.setattr(config, "IS_DEV", False)
    monkeypatch.setattr(config, "IS_PROD", True)
    monkeypatch.setattr(config, "USE_PAYPAL", False)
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

    with SL() as s:
        seed(s)
        s.get(Member, "M001").auth_user_id = "sub-s2-a"
        s.get(Member, "M002").auth_user_id = "sub-s2-b"
        s.commit()

    tok_a = _make_jwt(priv, "sub-s2-a", "aarav@example.com")
    tok_b = _make_jwt(priv, "sub-s2-b", "priya@example.com")
    c = TestClient(main.app, raise_server_exceptions=False)
    return {"client": c, "SL": SL, "tok_a": tok_a, "tok_b": tok_b}


def test_single_cancel_recheck_price_change_no_option_decline_and_ownership(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    hb = {"Authorization": f"Bearer {env['tok_b']}"}

    # Ensure earlier backup exists with an older price to verify price_changed detection
    with SL() as s:
        bak = backups.ensure_backup(s, "T1-FL")
        bak.price = 3100.0
        s.commit()

    # Auth & ownership checks
    assert c.get("/api/bookings/T1-FL/rebook-offer").status_code == 401
    assert c.get("/api/bookings/T1-FL/rebook-offer", headers=hb).status_code == 404
    assert c.post("/api/bookings/T1-FL/rebook-offer/decline", headers=hb).status_code == 404

    # Cancel single booking -> re-checks backup, flags price change, returns offer
    r = c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-FL", "reason": "plans_changed"})
    assert r.status_code == 200
    body = r.json()
    offer = body["rebook_offer"]
    assert offer["booking_id"] == "T1-FL"
    assert offer["available"] is True
    assert offer["previous_price"] == 3100.0
    assert offer["price"] != 3100.0
    assert offer["price_changed"] is True
    assert offer["source_label"] == "simulated estimate"

    # Decline ("No, keep it cancelled") changes nothing and keeps booking CANCELLED
    r_dec = c.post("/api/bookings/T1-FL/rebook-offer/decline", headers=ha)
    assert r_dec.status_code == 200
    assert r_dec.json()["offer"]["status"] == "DECLINED"
    with SL() as s:
        assert s.get(Booking, "T1-FL").status == "CANCELLED"

    # Reopen from cancelled booking refreshes offer cleanly
    r_reopen = c.get("/api/bookings/T1-FL/rebook-offer", headers=ha)
    assert r_reopen.status_code == 200
    assert r_reopen.json()["available"] is True

    # When no option is available, available=False (UI hides Yes button)
    monkeypatch.setattr(explore, "build_options", lambda s, bid: (s.get(Booking, bid), s.get(Trip, "T1"), s.get(Member, "M001"), []))
    r_none = c.get("/api/bookings/T1-FL/rebook-offer", headers=ha)
    assert r_none.status_code == 200
    assert r_none.json()["available"] is False


def test_better_option_skips_rebook_question(env):
    c = env["client"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    r = c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-HT", "reason": "better_option"})
    assert r.status_code == 200
    assert "rebook_offer" not in r.json()


def test_q1_whole_trip_cancel_offers_main_flight_or_train_leg_only(env):
    c = env["client"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    r = c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": None, "reason": "plans_changed"})
    assert r.status_code == 200
    offer = r.json()["rebook_offer"]
    assert offer["booking_id"] == "T1-FL"
    assert offer["kind"] == "FLIGHT"

    # Other cancelled legs (T1-TR, T1-HT) can still be reopened from cancelled cards
    assert c.get("/api/bookings/T1-TR/rebook-offer", headers=ha).json()["available"] is True
    assert c.get("/api/bookings/T1-HT/rebook-offer", headers=ha).json()["available"] is True


def test_q2_disruption_without_auto_rebook_attaches_single_offer_and_decline_keeps_behaviour(env):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}

    with SL() as s:
        m = s.get(Member, "M001")
        m.consent_autorebook = False
        s.commit()
        ev = build_event(s, "flight_auto", member="M001")
        d = agent.handle_event(s, ev)
        s.commit()
        did = d.id

    decs = c.get("/api/decisions", headers=ha).json()
    mine = next(x for x in decs if x["id"] == did)
    assert mine["status"] == "NEEDS_APPROVAL"
    assert mine["rebook_offer"]["available"] is True
    assert mine["rebook_offer"]["decision_id"] == did

    r_decl = c.post(f"/api/decisions/{did}/decline", headers=ha)
    assert r_decl.status_code == 200
    assert r_decl.json()["status"] == "DECLINED"
    with SL() as s:
        assert s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-FL")).status == "DECLINED"
