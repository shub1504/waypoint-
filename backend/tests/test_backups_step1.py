"""Step 1 tests: Proactive backup creation on book & manual add, provider failures, lazy backfill, and RLS."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, backups, config, db, explore, journey, main, payments, ratelimit
from app.models import Base, Booking, BookingBackup, Member, Payment, Trip, VaultToken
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
        headers={"kid": "step1-k1"},
    )


@pytest.fixture()
def env(monkeypatch, tmp_path):
    db_file = tmp_path / "step1_test.db"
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

    tok_a = _make_jwt(priv, "sub-b1-a", "b1a@example.com")
    c = TestClient(main.app, raise_server_exceptions=False)
    a = c.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).json()
    return {"client": c, "SL": SL, "tok_a": tok_a, "a": a}


def test_rls_includes_booking_backups():
    assert 'ALTER TABLE "booking_backups" ENABLE ROW LEVEL SECURITY;' in db.rls_statements()


def test_backup_created_on_journey_book_and_manual_trip_without_charging(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    future_date = (datetime.now().date() + timedelta(days=4)).strftime("%Y-%m-%d")

    with SL() as s:
        s.add(VaultToken(member_id=env["a"]["id"], vault_id="VAULT-B1-1", active=True))
        s.commit()

    charged = []

    def ok_charge(vault_id, usd, desc, request_id=None):
        charged.append(desc)
        return {
            "id": f"ORD-{len(charged)}",
            "status": "COMPLETED",
            "purchase_units": [{"payments": {"captures": [{"id": f"CAP-{len(charged)}", "amount": {"value": str(usd)}}]}}],
        }

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", ok_charge)

    # 1. Book train through Waypoint -> backup row created automatically, never same train, no extra PayPal call
    search_tr = c.get(f"/api/journey/search?from=NDLS&to=UJN&date={future_date}&budget=2000&mode=train", headers=ha).json()
    tr = search_tr["trains"][0]
    cls_pick = next(x for x in tr["classes"] if x["available"])
    r_tr = c.post(
        "/api/journey/book",
        headers=ha,
        json={"train_no": tr["train_no"], "cls": cls_pick["cls"], "date": future_date, "from": "NDLS", "to": "UJN", "budget": 5000, "confirm_over_budget": True},
    )
    assert r_tr.status_code == 200, r_tr.text
    tr_bid = r_tr.json()["booking_id"]
    assert len(charged) == 1

    # 2. Manual Add Trip (flight + hotel) -> backups created for both, 0 extra PayPal charges
    r_man = c.post(
        "/api/trips",
        headers=ha,
        json={
            "title": "Ujjain pilgrimage",
            "destination": "Ujjain",
            "purpose_type": "temple",
            "purpose_place": "Mahakaleshwar Temple",
            "transports": [{"kind": "FLIGHT", "origin": "DEL", "destination": "IDR", "name": "IndiGo 6E-512", "price": 4900}],
            "hotels": [{"name": "Mahakal Residency", "area": "Temple Area", "distance_km": 0.3, "nights": 2, "price_per_night": 2300}],
        },
    )
    assert r_man.status_code == 200
    assert len(charged) == 1  # manual add + backups never charge PayPal

    with SL() as s:
        b_tr = s.get(Booking, tr_bid)
        bak_tr = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == tr_bid))
        assert bak_tr is not None and bak_tr.status == "READY"
        assert bak_tr.option_label != b_tr.label
        assert bak_tr.travel_date == future_date
        assert bak_tr.departure_time
        assert bak_tr.price is not None and bak_tr.price > 0
        assert bak_tr.source == "simulated"
        assert bak_tr.checked_at is not None

        man_bookings = s.scalars(select(Booking).where(Booking.trip_id == r_man.json()["id"])).all()
        assert len(man_bookings) == 2
        for mb in man_bookings:
            mbak = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == mb.id))
            assert mbak is not None and mbak.status == "READY"
            assert mbak.option_label and mb.label.split(" (")[0] not in mbak.option_label


def test_provider_failure_does_not_break_booking_and_lazy_backfill_works(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    orig_build = explore.build_options

    # Provider failure during manual Add Trip must NOT fail the booking
    monkeypatch.setattr(explore, "build_options", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Supplier down")))
    r_man = c.post(
        "/api/trips",
        headers=ha,
        json={
            "title": "Backup failure safe trip",
            "destination": "BOM",
            "purpose_type": "business",
            "transports": [{"kind": "FLIGHT", "origin": "DEL", "destination": "BOM", "name": "IndiGo 6E-900", "price": 6000}],
            "hotels": [],
        },
    )
    assert r_man.status_code == 200
    with SL() as s:
        b = s.scalar(select(Booking).where(Booking.trip_id == r_man.json()["id"]))
        bak = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == b.id))
        assert bak is not None and bak.status == "FAILED"
        assert bak.provider_error

    # Existing booking with no backup row gets one on first ensure_backup()
    monkeypatch.setattr(explore, "build_options", orig_build)
    with SL() as s:
        seed(s, force=True)
        s.commit()
        existing_b = s.get(Booking, "T1-FL")
        assert s.scalar(select(BookingBackup).where(BookingBackup.booking_id == existing_b.id)) is None
        lazy_bak = backups.ensure_backup(s, existing_b.id)
        s.commit()
        assert lazy_bak is not None and lazy_bak.status == "READY"
        assert lazy_bak.option_label != existing_b.label
