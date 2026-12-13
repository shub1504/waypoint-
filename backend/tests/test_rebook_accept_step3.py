"""Step 3 tests: Rebook on 'Yes', PayPal capture/missing/fail rules, hotel Pay at hotel, concurrency, refund-on-save-fail, expiry."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import agent, auth, backups, config, db, explore, main, payments, ratelimit
from app.models import Base, Booking, BookingBackup, Decision, Member, Payment, Trip, VaultToken
from app.paypal_client import PayPalError
from app.scenarios import build_booking_event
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
        headers={"kid": "step3-k1"},
    )


@pytest.fixture()
def env(monkeypatch, tmp_path):
    db_file = tmp_path / "step3_accept.db"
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

    with SL() as s:
        seed(s)
        s.get(Member, "M001").auth_user_id = "sub-r3-a"
        s.get(Member, "M002").auth_user_id = "sub-r3-b"
        s.commit()

    tok_a = _make_jwt(priv, "sub-r3-a", "aarav@example.com")
    tok_b = _make_jwt(priv, "sub-r3-b", "priya@example.com")
    c = TestClient(main.app, raise_server_exceptions=False)
    return {"client": c, "SL": SL, "tok_a": tok_a, "tok_b": tok_b}


def test_prepaid_accept_paypal_rules_manual_note_double_yes_and_new_backup(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    hb = {"Authorization": f"Bearer {env['tok_b']}"}

    # Cancel manually seeded flight T1-FL (no Payment row -> manually added style)
    r_can = c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-FL", "reason": "plans_changed"})
    assert r_can.status_code == 200
    offer = r_can.json()["rebook_offer"]
    assert offer["available"] is True

    # Auth & ownership 404
    assert c.post("/api/bookings/T1-FL/rebook-offer/accept", json={}).status_code == 401
    assert c.post("/api/bookings/T1-FL/rebook-offer/accept", headers=hb, json={}).status_code == 404

    # 1. PayPal not configured -> 400, no booking created, offer kept
    monkeypatch.setattr(config, "USE_PAYPAL", False)
    r_nocfg = c.post("/api/bookings/T1-FL/rebook-offer/accept", headers=ha, json={})
    assert r_nocfg.status_code == 400
    with SL() as s:
        assert s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-FL")).status == "OFFERED"
        assert s.scalar(select(Booking).where(Booking.replaces_id == "T1-FL")) is None

    # 2. PayPal configured, not saved -> 400, no booking created, offer kept
    monkeypatch.setattr(config, "USE_PAYPAL", True)
    r_nosave = c.post("/api/bookings/T1-FL/rebook-offer/accept", headers=ha, json={})
    assert r_nosave.status_code == 400
    assert "PayPal" in r_nosave.json()["detail"]

    with SL() as s:
        s.add(VaultToken(member_id="M001", vault_id="VAULT-R3-1", active=True))
        s.commit()

    # 3. PayPal charge failure -> 400, no booking created, offer kept
    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", lambda *_a, **_kw: (_ for _ in ()).throw(PayPalError("Declined")))
    r_fail = c.post("/api/bookings/T1-FL/rebook-offer/accept", headers=ha, json={})
    assert r_fail.status_code == 400
    with SL() as s:
        assert s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-FL")).status == "OFFERED"
        assert s.scalar(select(Booking).where(Booking.replaces_id == "T1-FL")) is None

    # 4. Success: ignores client tampered price, charges once with offer request_id, no re-refund on old, manual note present
    charges = []
    refunds = []

    def ok_charge(vault_id, usd, desc, request_id=None):
        charges.append({"vault": vault_id, "usd": str(usd), "request_id": request_id})
        return {
            "id": "ORD-RB-1",
            "status": "COMPLETED",
            "purchase_units": [{"payments": {"captures": [{"id": "CAP-RB-1", "status": "COMPLETED", "amount": {"value": str(usd)}}]}}],
        }

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", ok_charge)
    monkeypatch.setattr(payments.paypal_client, "refund_capture", lambda *a, **kw: refunds.append(a))

    r_ok = c.post(
        "/api/bookings/T1-FL/rebook-offer/accept",
        headers=ha,
        json={"price": 1.0, "option_label": "Tampered Air"},
    )
    assert r_ok.status_code == 200
    res = r_ok.json()
    assert res["amount"] == offer["price"]
    assert res["label"] == offer["option_label"]
    assert res["payment_status"] == "CAPTURED"
    assert "manually added booking" in res["manual_old_note"]
    assert len(charges) == 1
    assert len(refunds) == 0  # old booking NOT refunded again

    # Double Yes returns 409 and charges nothing more
    r_dup = c.post("/api/bookings/T1-FL/rebook-offer/accept", headers=ha, json={})
    assert r_dup.status_code == 409
    assert len(charges) == 1

    # New booking gets a fresh proactive backup and Decision recorded
    with SL() as s:
        new_b = s.get(Booking, res["booking_id"])
        assert new_b is not None and new_b.status == "ACTIVE"
        new_bak = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == new_b.id))
        assert new_bak is not None and new_bak.status == "READY"
        dec = s.get(Decision, res["decision_id"])
        assert dec is not None and dec.event_type == "PROACTIVE_REBOOK" and dec.status == "USER_CHOSE"


def test_hotel_stays_pay_at_hotel_never_paid(env, monkeypatch):
    c = env["client"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}
    called = []
    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", lambda *a, **kw: called.append(a))

    assert c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-HT", "reason": "plans_changed"}).status_code == 200
    r_ok = c.post("/api/bookings/T1-HT/rebook-offer/accept", headers=ha, json={})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["payment_type"] == "PAY_AFTER"
    assert body["payment_status"] == "Pay at hotel"
    assert "Paid" not in body["payment_status"]
    assert len(called) == 0


def test_expired_offer_over_limit_and_save_failure_refund(env, monkeypatch):
    c = env["client"]
    SL = env["SL"]
    ha = {"Authorization": f"Bearer {env['tok_a']}"}

    with SL() as s:
        s.add(VaultToken(member_id="M001", vault_id="VAULT-R3-2", active=True))
        s.commit()

    assert c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-TR", "reason": "plans_changed"}).status_code == 200

    # Force offer expired + over_limit
    with SL() as s:
        bak = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-TR"))
        bak.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
        s.commit()

    r_exp = c.post("/api/bookings/T1-TR/rebook-offer/accept", headers=ha, json={})
    assert r_exp.status_code == 409
    assert r_exp.json()["offer"]["available"] is True

    # Mark refreshed offer as over-limit
    with SL() as s:
        bak = s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-TR"))
        bak.within_limit = False
        s.commit()

    # Simulate DB save failure AFTER PayPal CAPTURED -> must refund capture & keep offer
    charges = []
    refunds = []

    def ok_charge(vault_id, usd, desc, request_id=None):
        charges.append(request_id)
        return {
            "id": "ORD-RB-SAVEFAIL",
            "status": "COMPLETED",
            "purchase_units": [{"payments": {"captures": [{"id": "CAP-SAVEFAIL", "status": "COMPLETED", "amount": {"value": str(usd)}}]}}],
        }

    def ok_refund(capture_id, usd, note="", request_id=None):
        refunds.append(capture_id)
        return {"id": "REF-1", "status": "COMPLETED"}

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", ok_charge)
    monkeypatch.setattr(payments.paypal_client, "refund_capture", ok_refund)

    orig_apply = agent._apply
    monkeypatch.setattr(agent, "_apply", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("DB disk full")))
    r_savefail = c.post("/api/bookings/T1-TR/rebook-offer/accept", headers=ha, json={})
    assert r_savefail.status_code == 400
    assert refunds == ["CAP-SAVEFAIL"]
    with SL() as s:
        assert s.scalar(select(BookingBackup).where(BookingBackup.booking_id == "T1-TR")).status == "OFFERED"
        assert s.scalar(select(Booking).where(Booking.replaces_id == "T1-TR")) is None

    # Restore _apply -> over-limit explicit Yes succeeds and logs explicit approval
    monkeypatch.setattr(agent, "_apply", orig_apply)
    r_ok = c.post("/api/bookings/T1-TR/rebook-offer/accept", headers=ha, json={})
    assert r_ok.status_code == 200
    with SL() as s:
        dec = s.get(Decision, r_ok.json()["decision_id"])
        assert "explicitly approved" in dec.reasoning.lower()


def test_simultaneous_accepts_atomic_single_charge_and_q2_disruption_accept(env, monkeypatch, tmp_path):
    # Use a multi-connection file-backed SQLite engine (not StaticPool) so two threads get distinct DB connections.
    conc_eng = create_engine(f"sqlite:///{tmp_path / 'conc.db'}", connect_args={"check_same_thread": False, "timeout": 30})
    Base.metadata.create_all(conc_eng)
    SL = sessionmaker(bind=conc_eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", conc_eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    with SL() as s:
        seed(s)
        s.get(Member, "M001").auth_user_id = "sub-r3-a"
        s.add(VaultToken(member_id="M001", vault_id="VAULT-R3-3", active=True))
        s.commit()

    c = TestClient(main.app, raise_server_exceptions=False)
    ha = {"Authorization": f"Bearer {env['tok_a']}"}

    assert c.post("/api/cancel", headers=ha, json={"trip_id": "T1", "booking_id": "T1-FL", "reason": "plans_changed"}).status_code == 200

    charges = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def slow_charge(vault_id, usd, desc, request_id=None):
        with lock:
            charges.append(request_id)
        return {
            "id": "ORD-CONC",
            "status": "COMPLETED",
            "purchase_units": [{"payments": {"captures": [{"id": "CAP-CONC", "status": "COMPLETED", "amount": {"value": str(usd)}}]}}],
        }

    monkeypatch.setattr(payments.paypal_client, "charge_vaulted", slow_charge)

    def _call():
        barrier.wait()
        try:
            res, _ = backups.accept_offer(SL, "T1-FL", "M001")
            return 200, res
        except backups.OfferConflictError:
            return 409, None

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(_call)
        f2 = ex.submit(_call)
        resps = [f1.result(), f2.result()]

    codes = sorted(code for code, _ in resps)
    assert codes == [200, 409]
    assert len(charges) == 1
    with SL() as s:
        assert s.scalar(select(func.count(Booking.id)).where(Booking.replaces_id == "T1-FL")) == 1

    # Q2 disruption without auto-rebook -> Yes rebooks & pays & resolves Decision USER_APPROVED
    with SL() as s:
        m = s.get(Member, "M001")
        m.consent_autorebook = False
        s.commit()
        ev = build_booking_event(s, "T1-TR", "TRAIN_CANCELLED")
        d = agent.handle_event(s, ev)
        s.commit()
        did = d.id

    r_q2 = c.post("/api/bookings/T1-TR/rebook-offer/accept", headers=ha, json={})
    assert r_q2.status_code == 200
    with SL() as s:
        assert s.get(Decision, did).status == "USER_APPROVED"
