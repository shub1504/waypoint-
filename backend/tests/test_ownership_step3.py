"""Step 3 verification tests: default-deny auth, reusable 404 ownership checks, list filtering, thread binding, and /ws isolation."""
import asyncio
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app import auth, config, db, main
from app.models import Base, Booking, ChatThread, Decision, Member, Payment, Trip, VaultSetup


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
            "user_metadata": {"full_name": email.split("@")[0].title()},
        },
        priv,
        algorithm="ES256",
        headers={"kid": "k1"},
    )


@pytest.fixture()
def two_users(monkeypatch, tmp_path):
    db_file = tmp_path / "step3_test.db"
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

    priv, pub = _ec_pair()

    class _Key:
        key = pub

    class _Client:
        def get_signing_key_from_jwt(self, _tok):
            return _Key()

    monkeypatch.setattr(auth, "_jwks_clients", {"https://demo.supabase.co/auth/v1/.well-known/jwks.json": _Client()})

    tok_a = _token(priv, "sub-user-a-0001", "usera@example.com")
    tok_b = _token(priv, "sub-user-b-0002", "userb@example.com")

    client = TestClient(main.app)
    a = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_a}"}).json()
    b = client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_b}"}).json()

    # Seed one trip, booking, decision, payment, vault setup, and chat thread for User B
    with SL() as s:
        s.add(Trip(id="T_B1", member_id=b["id"], title="B Goa", purpose_type="leisure",
                   purpose_place="Beach", destination_city="Goa", envelope=10000, pool_credit=0))
        s.add(Booking(id="B_B1", trip_id="T_B1", kind="FLIGHT", payment_type="PREPAID",
                      amount=4200, baseline_amount=4200, origin="DEL", destination="GOI",
                      label="IndiGo 6E-101 DEL→GOI", status="ACTIVE"))
        d = Decision(event_id="ev-b1", member_id=b["id"], trip_id="T_B1", booking_id="B_B1",
                     event_type="FLIGHT_CANCELLED", status="NEEDS_APPROVAL", kind="FLIGHT",
                     payment_type="PREPAID", original_amount=4200, ceiling=6720,
                     chosen_amount=5000, chosen_label="Air India AI-101",
                     options_json='[{"label":"Air India AI-101","total_cost":5000}]',
                     reasoning="Test", notification="Test")
        s.add(d)
        p = Payment(booking_id="B_B1", trip_id="T_B1", member_id=b["id"], request_key="rk-b1",
                    amount_inr=4200, amount_usd=50.0, status="CREATED", order_id="ORDER-B1-12345")
        s.add(p)
        s.add(VaultSetup(setup_id="SETUP-B1-12345", member_id=b["id"], status="PENDING"))
        s.add(ChatThread(thread_id="thread-of-b", member_id=b["id"]))
        s.commit()
        b_dec_id = d.id
        b_pay_id = p.id

    yield {
        "client": client,
        "SL": SL,
        "tok_a": tok_a,
        "tok_b": tok_b,
        "a": a,
        "b": b,
        "b_trip": "T_B1",
        "b_booking": "B_B1",
        "b_decision": b_dec_id,
        "b_payment": b_pay_id,
        "b_order": "ORDER-B1-12345",
        "b_setup": "SETUP-B1-12345",
        "b_thread": "thread-of-b",
    }


def test_public_vs_default_deny_and_cross_user_404(two_users):
    c = two_users["client"]
    ha = {"Authorization": f"Bearer {two_users['tok_a']}"}
    hb = {"Authorization": f"Bearer {two_users['tok_b']}"}
    b_id = two_users["b"]["id"]

    # Explicit public routes stay accessible without a token
    assert c.get("/api/health").status_code == 200
    assert c.get("/api/auth/config").status_code == 200

    # Protected routes fail closed (401) with no token
    unauth_checks = [
        ("GET", "/api/auth/me"),
        ("GET", "/api/rules"),
        ("GET", "/api/trips"),
        ("GET", "/api/decisions"),
        ("GET", "/api/members"),
        ("GET", "/api/journey/stations"),
        ("GET", "/api/cancel/reasons"),
        ("GET", f"/api/members/{b_id}/bookings"),
        ("GET", f"/api/members/{b_id}/paypal"),
        ("GET", f"/api/bookings/{two_users['b_booking']}/options"),
        ("GET", f"/api/payments/by-booking/{two_users['b_booking']}"),
        ("POST", "/api/chat"),
    ]
    for method, path in unauth_checks:
        r = c.request(method, path, json={"text": "hi"} if method == "POST" else None)
        assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

    # List endpoints filter strictly to the logged-in user
    assert [m["id"] for m in c.get("/api/members", headers=ha).json()] == [two_users["a"]["id"]]
    assert c.get("/api/trips", headers=ha).json() == []
    assert c.get("/api/decisions", headers=ha).json() == []
    assert len(c.get("/api/trips", headers=hb).json()) == 1
    assert len(c.get("/api/decisions", headers=hb).json()) == 1

    # Cross-user IDs return 404 across member, trip, booking, decision, payment, PayPal setup, chat & thread_id
    cross_checks = [
        ("PATCH", f"/api/members/{b_id}", {"home_city": "Hacked"}),
        ("GET", f"/api/members/{b_id}/bookings", None),
        ("GET", f"/api/members/{b_id}/paypal", None),
        ("POST", f"/api/members/{b_id}/paypal/setup", None),
        ("POST", f"/api/members/{b_id}/paypal/complete", {"setup_id": two_users["b_setup"]}),
        ("POST", f"/api/members/{two_users['a']['id']}/paypal/complete", {"setup_id": two_users["b_setup"]}),
        ("GET", f"/api/bookings/{two_users['b_booking']}/options", None),
        ("POST", f"/api/bookings/{two_users['b_booking']}/switch", {"label": "IndiGo 6E-101"}),
        ("POST", "/api/cancel/preview", {"trip_id": two_users["b_trip"], "reason": "plans_changed"}),
        ("POST", "/api/cancel", {"trip_id": two_users["b_trip"], "reason": "plans_changed"}),
        ("POST", f"/api/decisions/{two_users['b_decision']}/approve", None),
        ("POST", f"/api/decisions/{two_users['b_decision']}/decline", None),
        ("POST", f"/api/decisions/{two_users['b_decision']}/choose/0", None),
        ("POST", "/api/payments/start", {"booking_id": two_users["b_booking"]}),
        ("POST", "/api/payments/authorize-by-order", {"order_id": two_users["b_order"]}),
        ("POST", f"/api/payments/{two_users['b_payment']}/capture", None),
        ("GET", f"/api/payments/by-booking/{two_users['b_booking']}", None),
        ("POST", "/api/trips", {"member_id": b_id, "destination": "Goa", "purpose_type": "leisure", "transports": [{"kind": "FLIGHT", "origin": "DEL", "destination": "GOI", "price": 5000}]}),
        ("POST", "/api/journey/book", {"member_id": b_id, "train_no": "12919", "cls": "SL", "date": "2026-12-30", "from": "NDLS", "to": "UJN", "budget": 5000}),
        ("POST", "/api/chat", {"member_id": b_id, "text": "show my bookings"}),
        ("POST", "/api/chat/stream", {"member_id": b_id, "text": "show my bookings"}),
        ("POST", "/api/chat/route", {"member_id": two_users["a"]["id"], "text": "hi", "thread_id": two_users["b_thread"]}),
    ]
    for method, path, body in cross_checks:
        r = c.request(method, path, headers=ha, json=body)
        assert r.status_code == 404, f"Expected 404 for {method} {path}, got {r.status_code}: {r.text}"

    # Verify B's data was untouched
    with two_users["SL"]() as s:
        assert s.get(Member, b_id).home_city == "Delhi"
        assert s.get(Booking, two_users["b_booking"]).status == "ACTIVE"
        assert s.get(Decision, two_users["b_decision"]).status == "NEEDS_APPROVAL"


def test_websocket_origin_auth_and_user_isolation(two_users):
    c = two_users["client"]
    origin = {"Origin": "http://localhost:5173"}

    # Missing or disallowed Origin rejected
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws"):
            pass
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws", headers={"Origin": "https://evil.example"}):
            pass

    # Bad token rejected
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws", headers=origin) as ws_bad:
            ws_bad.send_json({"type": "auth", "token": "bad.jwt.token"})
            ws_bad.receive_json()

    # User A and User B both connect cleanly via first-frame auth (no token in URL)
    with c.websocket_connect("/ws", headers=origin) as ws_a, c.websocket_connect("/ws", headers=origin) as ws_b:
        ws_a.send_json({"type": "auth", "token": two_users["tok_a"]})
        assert ws_a.receive_json()["member_id"] == two_users["a"]["id"]

        ws_b.send_json({"type": "auth", "token": two_users["tok_b"]})
        assert ws_b.receive_json()["member_id"] == two_users["b"]["id"]

        # Trigger B's decision decline -> B receives decision; A receives nothing from B
        r = c.post(f"/api/decisions/{two_users['b_decision']}/decline", headers={"Authorization": f"Bearer {two_users['tok_b']}"})
        assert r.status_code == 200
        b_msg = ws_b.receive_json()
        assert b_msg["type"] == "decision" and b_msg["data"]["member_id"] == two_users["b"]["id"]

        # Trigger A's trip creation -> A receives trips_changed directly (confirming A did not receive B's decision)
        ra = c.post(
            "/api/trips",
            headers={"Authorization": f"Bearer {two_users['tok_a']}"},
            json={"destination": "Jaipur", "purpose_type": "monument", "transports": [{"kind": "TRAIN", "origin": "DEL", "destination": "JP", "price": 1200}]},
        )
        assert ra.status_code == 200
        a_msg = ws_a.receive_json()
        assert a_msg == {"type": "trips_changed"}


def test_travel_agent_subapp_auth_and_thread_binding(two_users):
    from travel_agent_langgraph_complete.app import api as ta_api

    ta_client = TestClient(ta_api.app)
    ha = {"Authorization": f"Bearer {two_users['tok_a']}"}

    # Unauthenticated requests fail closed with 401
    assert ta_client.post("/chat", json={"thread_id": "t1", "message": "hi"}).status_code == 401
    assert ta_client.post("/resume", json={"thread_id": "t1", "decision": {}}).status_code == 401
    assert ta_client.get(f"/state/{two_users['b_thread']}").status_code == 401

    # User A cannot read, chat on, or resume User B's thread_id (404)
    assert ta_client.get(f"/state/{two_users['b_thread']}", headers=ha).status_code == 404
    assert ta_client.post("/chat", headers=ha, json={"thread_id": two_users["b_thread"], "message": "hi"}).status_code == 404
    assert ta_client.post("/resume", headers=ha, json={"thread_id": two_users["b_thread"], "decision": {}}).status_code == 404


def test_event_bus_processing_works_without_browser_session(two_users):
    # Background on_event executes agent.handle_event without any HTTP request/JWT
    payload = {
        "event_id": "ev-bg-step3",
        "type": "FLIGHT_CANCELLED",
        "member_id": two_users["b"]["id"],
        "trip_id": two_users["b_trip"],
        "booking_id": two_users["b_booking"],
        "delay_hours": 0,
        "demand_spike": False,
        "source": "scheduler",
        "detected_at": "2026-12-13T10:00:00Z",
    }
    asyncio.run(main.on_event(payload))
    hb = {"Authorization": f"Bearer {two_users['tok_b']}"}
    decs = two_users["client"].get("/api/decisions", headers=hb).json()
    assert any(d["event_id"] == "ev-bg-step3" for d in decs)
