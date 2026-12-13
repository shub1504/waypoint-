"""Tests for dual outputs (display_text + speech_text) across query types, languages, and result counts."""
import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, main, voice
from app.models import Base
from app.seed import seed


@pytest.fixture(scope="module")
def client():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)

    orig_engine = db.engine
    orig_sl = db.SessionLocal
    orig_env = config.APP_ENV
    orig_is_dev = config.IS_DEV
    orig_supa = config.SUPABASE_URL
    db.engine = eng
    db.SessionLocal = SessionLocal
    config.APP_ENV = "development"
    config.IS_DEV = True
    config.SUPABASE_URL = ""
    main.app.dependency_overrides[auth.current_member_id] = lambda: "M001"

    with db.session_scope() as s:
        seed(s)

    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(auth.current_member_id, None)
        db.engine = orig_engine
        db.SessionLocal = orig_sl
        config.APP_ENV = orig_env
        config.IS_DEV = orig_is_dev
        config.SUPABASE_URL = orig_supa


def _sample_trains(count: int, with_status: bool = False):
    base = [
        ("12951", "Mumbai Rajdhani", "NDLS", "MMCT", "16:55", "08:35", "15h 40m", "2026-12-20"),
        ("12953", "August Kranti", "NZM", "MMCT", "17:15", "09:45", "16h 30m", "2026-12-20"),
        ("12904", "Golden Temple", "NDLS", "MMCT", "04:00", "23:35", "19h 35m", "2026-12-20"),
        ("12926", "Paschim Express", "NDLS", "MMCT", "16:35", "14:40", "22h 05m", "2026-12-20"),
    ]
    out = []
    for i in range(count):
        num, name, orig, dest, dep, arr, dur, dt = base[i % len(base)]
        item = {
            "train_number": num,
            "name": name,
            "origin": orig,
            "destination": dest,
            "departure_time": dep,
            "arrival_time": arr,
            "duration": dur if i != 1 else None,  # test missing field -> Not available
            "date": dt,
        }
        if with_status:
            item["running_status"] = "On time"
        out.append(item)
    return out


@pytest.mark.parametrize("lang", ["en-IN", "hi-IN", "hi-en"])
@pytest.mark.parametrize("count", [0, 1, 4])
def test_dual_output_trains_counts_and_languages(lang, count):
    trains = _sample_trains(count, with_status=(count == 1))
    sdata = {
        "kind": "live_trains",
        "origin": "NDLS",
        "destination": "MMCT",
        "date": "2026-12-20",
        "total_count": count,
        "trains": trains,
    }
    disp = voice.build_structured_display_text(sdata)
    speech = voice.build_structured_speech_fallback(sdata, lang)

    if count > 0:
        assert "Mumbai Rajdhani" in disp
        assert "12951" in disp
        assert "16:55" in disp
        assert "08:35" in disp
        assert "2026-12-20" in disp
        if count == 1:
            assert "Running Status" in disp
            assert "On time" in disp
        else:
            assert "Running Status" not in disp
            assert "Not available" in disp  # missing duration on item 2
        # Never invent fares or seats
        assert "₹" not in disp

    # Speech checks: city names, no raw codes, no markdown/JSON, times match, "screen" only if >3
    assert "NDLS" not in speech and "MMCT" not in speech
    assert "**" not in speech and "|" not in speech and "{" not in speech
    if count > 0:
        assert "16:55" in speech
    if count > 3:
        assert "screen" in speech.lower()
    else:
        assert "screen" not in speech.lower()


@pytest.mark.parametrize("lang", ["en-IN", "hi-IN", "hi-en"])
@pytest.mark.parametrize("count", [0, 1, 4])
def test_dual_output_flights_counts_and_languages(lang, count):
    flights = [
        {
            "airline": "IndiGo",
            "flight_number": f"6E-10{i}",
            "origin": "DEL",
            "destination": "BOM",
            "departure_time": f"0{6+i}:15",
            "arrival_time": f"0{8+i}:25",
            "duration": "2h 10m",
            "stops_label": "Nonstop",
            "price": 4500 + i * 300,
        }
        for i in range(count)
    ]
    sdata = {
        "kind": "live_flights",
        "origin": "DEL",
        "destination": "BOM",
        "date": "2026-12-20",
        "total_count": count,
        "flights": flights,
    }
    disp = voice.build_structured_display_text(sdata)
    speech = voice.build_structured_speech_fallback(sdata, lang)

    if count > 0:
        assert "IndiGo" in disp
        assert "6E-100" in disp
        assert "₹4,500" in disp
        assert "06:15" in speech
        assert "4,500" in speech
    assert "DEL" not in speech and "BOM" not in speech
    if count > 3:
        assert "screen" in speech.lower()
    else:
        assert "screen" not in speech.lower()


@pytest.mark.parametrize("lang", ["en-IN", "hi-IN", "hi-en"])
def test_api_chat_and_stream_dual_outputs_for_bookings_limit_and_general(client, lang):
    from app import ratelimit
    ratelimit.limiter.reset()
    headers = {"X-Dev-Member-Id": "M001"}

    # 1. Bookings
    r_b = client.post("/api/chat", headers=headers, json={"text": "Show my bookings", "language": lang})
    assert r_b.status_code == 200
    jb = r_b.json()
    assert jb["display_text"]
    assert jb["speech_text"]
    assert "|" in jb["display_text"]  # table rendered in display_text
    assert "|" not in jb["speech_text"] and "**" not in jb["speech_text"]
    assert "T1-FL" not in jb["speech_text"]  # no booking IDs in speech

    # 2. Limit
    r_l = client.post("/api/chat", headers=headers, json={"text": "What is my auto-rebook limit?", "language": lang})
    assert r_l.status_code == 200
    jl = r_l.json()
    assert "Auto-Rebook Limits" in jl["display_text"]
    assert jl["speech_text"]
    assert "|" not in jl["speech_text"]

    # 3. General question via /api/chat/stream emits display_text and speech_text
    with patch("app.router.route_chat_message", new=AsyncMock(return_value=type("R", (), {
        "route": "general", "reply_language": lang, "origin": None, "destination": None,
        "mode": None, "date": None, "model_dump": lambda self: {"route": "general", "reply_language": lang}
    })())):
        r_s = client.post("/api/chat/stream", headers=headers, json={"text": "Hello Waypoint", "language": lang})
        assert r_s.status_code == 200
        assert "event: complete" in r_s.text
        # Parse complete event JSON
        for block in r_s.text.split("\n\n"):
            if block.startswith("event: complete"):
                data_line = [ln for ln in block.splitlines() if ln.startswith("data:")][0]
                payload = json.loads(data_line[5:].strip())
                assert payload["display_text"]
                assert payload["speech_text"]
