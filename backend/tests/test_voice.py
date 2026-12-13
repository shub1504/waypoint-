"""Tests for Gnani AI voice endpoints (/api/transcribe, /api/speak) and speech formatting."""
from datetime import datetime, timedelta, timezone
import io
import wave
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, main, ratelimit, voice
from app.db import session_scope
from app.models import Base, Member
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
        headers={"kid": "voice-k1"},
    )


def _make_wav(duration_s: float = 1.0, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_frames = int(duration_s * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


@pytest.fixture()
def voice_env(monkeypatch, tmp_path):
    """Isolated offline production-auth environment independent of .env or APP_ENV."""
    db_file = tmp_path / "voice_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", eng)
    monkeypatch.setattr(db, "SessionLocal", SL)
    monkeypatch.setattr(config, "IS_DEV", False)
    monkeypatch.setattr(config, "IS_PROD", True)
    monkeypatch.setattr(config, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_ISSUER", "https://demo.supabase.co/auth/v1")
    monkeypatch.setattr(config, "SUPABASE_JWKS_URL", "https://demo.supabase.co/auth/v1/.well-known/jwks.json")
    monkeypatch.setattr(config, "SUPABASE_JWT_AUD", "authenticated")
    monkeypatch.setattr(config, "SUPABASE_JWT_SECRET", "")
    monkeypatch.setattr(config, "GNANI_API_KEY", "test-gnani-secret-key")
    monkeypatch.setattr(config, "GNANI_TTS_VOICE", "Shivani")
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
        m1 = s.get(Member, "M001")
        m1.auth_user_id = "voice-sub-m001"
        m2 = s.get(Member, "M002")
        m2.auth_user_id = "voice-sub-m002"
        s.commit()

    tok_m1 = _make_jwt(priv, "voice-sub-m001", "aarav@example.com")
    tok_m2 = _make_jwt(priv, "voice-sub-m002", "priya@example.com")

    c = TestClient(main.app, raise_server_exceptions=False)
    c.headers.update({"Authorization": f"Bearer {tok_m1}"})
    anon = TestClient(main.app, raise_server_exceptions=False)
    return {"client": c, "anon": anon, "tok_m1": tok_m1, "tok_m2": tok_m2}


@pytest.fixture()
def client(voice_env):
    return voice_env["client"]


def test_prepare_speech_text_strips_markdown_urls_json():
    raw = (
        "Here is **your** [booking link](https://example.com/book?id=1) "
        "and `status`: https://irctc.co.in\n"
        "```json\n{\"pnr\": \"1234567890\"}\n```\n"
        "{\"extra\": \"raw json payload that should not be spoken\"}"
    )
    out = voice.prepare_speech_text(raw)
    assert "**" not in out
    assert "`" not in out
    assert "https://" not in out
    assert "pnr" not in out
    assert "raw json payload" not in out
    assert "Here is your booking link and status:" in out


def test_prepare_speech_text_summarizes_long_lists():
    raw = (
        "Trains from Delhi to Mumbai on 2026-12-13 (found 5 trains, soonest first):\n"
        "• 12952 Rajdhani Express: departs 16:55, arrives 08:35\n"
        "• 12954 August Kranti: departs 17:15, arrives 09:45\n"
        "• 12904 Golden Temple: departs 04:00, arrives 23:35\n"
        "• 12926 Paschim Express: departs 16:35, arrives 14:40\n"
        "• 12138 Punjab Mail: departs 05:10, arrives 07:35"
    )
    out = voice.prepare_speech_text(raw)
    assert "full list of 5 options is on your screen" in out
    assert "12952 Rajdhani Express" in out
    assert "12138 Punjab Mail" not in out


def test_transcribe_success_default_and_indic_auto(client, monkeypatch):
    captured = []

    async def fake_post(self, url, headers=None, files=None, data=None, **kwargs):
        captured.append({"url": url, "headers": headers, "data": data})
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 200
        resp.json.return_value = {
            "success": True,
            "transcript": "Delhi se Mumbai kal ki train dikhao",
            "detected_language_code": "hi-IN",
            "model": "prisma-v3.0",
        }
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    wav = _make_wav(1.0)
    r = client.post(
        "/api/transcribe",
        data={"member_id": "M001"},
        files={"audio_file": ("voice.wav", wav, "audio/wav")},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["transcript"] == "Delhi se Mumbai kal ki train dikhao"
    assert body["detected_language_code"] == "hi-IN"
    assert captured[0]["url"] == voice.STT_URL
    assert captured[0]["headers"]["X-API-Key-ID"] == "test-gnani-secret-key"
    assert captured[0]["data"]["model"] == "prisma-v3.0"
    assert captured[0]["data"]["language_code"] == "hi-IN,en-IN"
    assert captured[0]["data"]["format"] == "transcribe"

    r2 = client.post(
        "/api/transcribe",
        data={"member_id": "M001", "language_code": "indic-auto"},
        files={"audio_file": ("voice.wav", wav, "audio/wav")},
    )
    assert r2.status_code == 200
    assert captured[1]["data"]["language_code"] == "indic-auto"


def test_transcribe_validation_and_errors(client, monkeypatch):
    wav = _make_wav(1.0)

    # Unknown member
    r = client.post(
        "/api/transcribe",
        data={"member_id": "UNKNOWN"},
        files={"audio_file": ("voice.wav", wav, "audio/wav")},
    )
    assert r.status_code == 404

    # Non-WAV rejected
    r = client.post(
        "/api/transcribe",
        data={"member_id": "M001"},
        files={"audio_file": ("voice.webm", b"not-a-wav", "audio/webm")},
    )
    assert r.status_code == 400

    # Over 30 seconds rejected
    long_wav = _make_wav(31.0, sample_rate=8000)
    r = client.post(
        "/api/transcribe",
        data={"member_id": "M001"},
        files={"audio_file": ("long.wav", long_wav, "audio/wav")},
    )
    assert r.status_code == 400

    # Missing API key
    monkeypatch.setattr(config, "GNANI_API_KEY", "")
    r = client.post(
        "/api/transcribe",
        data={"member_id": "M001"},
        files={"audio_file": ("voice.wav", wav, "audio/wav")},
    )
    assert r.status_code == 503


def test_speak_success_and_errors(client, monkeypatch):
    captured = []

    async def fake_post(self, url, headers=None, json=None, **kwargs):
        captured.append({"url": url, "headers": headers, "json": json})
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 200
        resp.headers = {"content-type": "audio/mpeg"}
        resp.content = b"ID3-fake-mp3-bytes"
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    r = client.post(
        "/api/speak",
        json={"member_id": "M001", "text": "Namaste! Your budget is ₹5,000.", "language": "hi-en"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert r.content == b"ID3-fake-mp3-bytes"
    assert captured[0]["url"] == voice.TTS_URL
    assert captured[0]["headers"]["X-API-Key-ID"] == "test-gnani-secret-key"
    assert captured[0]["json"]["model"] == "timbre-v3.0"
    assert captured[0]["json"]["voice"] == "Shivani"
    assert captured[0]["json"]["language"] == "hi-en"
    assert captured[0]["json"]["text"] == "Namaste! Your budget is ₹5,000."

    # Unknown member
    r_bad = client.post("/api/speak", json={"member_id": "NOPE", "text": "Hello"})
    assert r_bad.status_code == 404

    # Upstream failure
    async def fake_fail(self, url, **kwargs):
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 500
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_fail)
    r_err = client.post("/api/speak", json={"member_id": "M001", "text": "Hello"})
    assert r_err.status_code == 502


    # Unsupported Timbre language returns 422
    r_unsup = client.post("/api/speak", json={"member_id": "M001", "text": "Bonjour", "language": "fr-FR"})
    assert r_unsup.status_code == 422
    assert "unavailable" in r_unsup.json()["detail"].lower()


def test_router_first_hindi_and_multilang_mid_chat_switching(client, monkeypatch, caplog):
    from app import router as wp_router

    captured_raw_inputs = []

    async def fake_route(member_id, text, member_profile=None, history=None):
        captured_raw_inputs.append(text)
        if "इंदौर" in text:
            return wp_router.RouteDecision(
                route="live_search",
                origin="Delhi",
                destination="Indore",
                date="2026-12-13",
                mode="train",
                reply_language="hi-IN",
                reason="Hindi train search",
            )
        if "சென்னை" in text:
            return wp_router.RouteDecision(
                route="account_question",
                reply_language="ta-IN",
                reason="Tamil budget query",
            )
        if "kal" in text.lower() or "budget" in text.lower() and "kitna" in text.lower():
            return wp_router.RouteDecision(
                route="account_question",
                reply_language="hi-en",
                reason="Hinglish query",
            )
        if text.lower().strip() in ("ok", "haan"):
            return wp_router.RouteDecision(
                route="smalltalk",
                reply_language="en-IN",
                reason="Short acknowledgment",
            )
        return wp_router.RouteDecision(
            route="account_question",
            reply_language="en-IN",
            reason="English query",
        )

    monkeypatch.setattr(wp_router, "route_chat_message", fake_route)

    # 1. Hindi raw transcript reaches router untouched & triggers RailRadar search with English city names
    with caplog.at_level("INFO"):
        r_hi = client.post("/api/chat", json={"member_id": "M001", "text": "मुझे कल दिल्ली से इंदौर जाना है"})
    assert r_hi.status_code == 200
    assert captured_raw_inputs[0] == "मुझे कल दिल्ली से इंदौर जाना है"
    hi_body = r_hi.json()
    assert hi_body["reply_language"] == "hi-IN"
    for forbidden in ("प्रस्थान", "आगमन", "रेलगाड़ी", "विलंब"):
        assert forbidden not in hi_body["reply"]

    # 2. Short continuation "haan" keeps previous Hindi language
    r_short = client.post(
        "/api/chat",
        json={
            "member_id": "M001",
            "text": "haan",
            "history": [{"from": "me", "text": "मुझे कल दिल्ली से इंदौर जाना है", "language": "hi-IN"}],
        },
    )
    assert r_short.status_code == 200
    assert r_short.json()["reply_language"] == "hi-IN"

    # 3. Switch mid-chat to Hinglish
    r_hinglish = client.post(
        "/api/chat",
        json={"member_id": "M001", "text": "mera budget kitna bacha hai?"},
    )
    assert r_hinglish.status_code == 200
    assert r_hinglish.json()["reply_language"] == "hi-en"

    # 4. Switch mid-chat to Tamil
    r_ta = client.post(
        "/api/chat",
        json={"member_id": "M001", "text": "சென்னை budget எவ்வளவு"},
    )
    assert r_ta.status_code == 200
    assert r_ta.json()["reply_language"] == "ta-IN"

    # 5. Switch mid-chat to English
    r_en = client.post(
        "/api/chat",
        json={"member_id": "M001", "text": "How much budget is left?"},
    )
    assert r_en.status_code == 200
    assert r_en.json()["reply_language"] == "en-IN"

    # Verify user transcript/chat text is NEVER logged while non-PII metadata stays logged without secrets
    assert "transcript=" not in caplog.text
    assert "मुझे कल दिल्ली से इंदौर जाना है" not in caplog.text
    assert "mera budget kitna bacha hai?" not in caplog.text
    assert "How much budget is left?" not in caplog.text
    assert "reply_language=" in caplog.text
    assert "test-gnani-secret-key" not in caplog.text


def test_hindi_fallback_does_not_fail_silently(client):
    r = client.post("/api/chat", json={"member_id": "M001", "text": "अरे कुछ अजीब सा बोल दिया"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply_language"] == "hi-IN"
    assert "try" in body["reply"].lower() or "समझ" in body["reply"]


def test_live_search_templates_skip_second_llm_call(client, monkeypatch):
    from app import live_providers, router as wp_router

    async def fake_route(member_id, text, member_profile=None, history=None):
        return wp_router.RouteDecision(
            route="live_search",
            origin="Delhi",
            destination="Mumbai",
            date="2026-12-13",
            mode="train",
            reply_language="hi-en" if "se" in text.lower() else "hi-IN",
        )

    def fake_trains(orig, dest, date=""):
        return {
            "trains": [
                {
                    "title": "Punjab Mail (12138)",
                    "origin": "NDLS",
                    "destination": "CSMT",
                    "departure_time": "05:10",
                    "arrival_time": "07:35",
                    "day_str": " (+1 day)",
                    "duration": "26h 25m",
                    "distance_label": "1544 km",
                    "summary_line": "Punjab Mail (12138): departs 05:10 from NDLS, arrives 07:35 (+1 day) at CSMT, 26h 25m (1544 km)",
                }
            ]
        }

    async def fail_localize(*args, **kwargs):
        raise AssertionError("localize_reply should not be called for templated live_search")

    monkeypatch.setattr(wp_router, "route_chat_message", fake_route)
    monkeypatch.setattr(live_providers, "search_trains_live", fake_trains)
    monkeypatch.setattr(voice, "localize_reply", fail_localize)

    r_hi = client.post("/api/chat", json={"member_id": "M001", "text": "मुझे कल दिल्ली से मुंबई जाना है"})
    assert r_hi.status_code == 200
    assert "Punjab Mail (12138)" in r_hi.json()["reply"]
    assert "departure" in r_hi.json()["speech_text"].lower()
    assert "arrival" in r_hi.json()["reply"].lower()

    r_hn = client.post("/api/chat", json={"member_id": "M001", "text": "Delhi se Mumbai kal train"})
    assert r_hn.status_code == 200
    assert "Punjab Mail (12138)" in r_hn.json()["reply"]
    assert "trains hain" in r_hn.json()["speech_text"] or "mil rahi hain" in r_hn.json()["speech_text"]
    assert "1544 km" in r_hn.json()["reply"]


def test_speak_stream_sse_success_and_validation(client, monkeypatch):
    captured = {}

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for line in [
                "event: start",
                'data: {"status": "streaming_started"}',
                "",
                "event: chunk",
                'data: {"chunk_index": 1, "audio": "UklGRg==", "is_final": false}',
                "",
                "event: complete",
                'data: {"chunk_index": 2, "audio": "", "is_final": true}',
                "",
            ]:
                yield line

    def fake_stream(self, method, url, headers=None, json=None, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeStreamResp()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)

    r = client.post(
        "/api/speak/stream",
        json={"member_id": "M001", "text": "Namaste, train time par hai.", "language": "hi-en"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert captured["url"] == voice.TTS_SSE_URL
    assert captured["headers"]["X-API-Key-ID"] == "test-gnani-secret-key"
    assert captured["json"]["model"] == "timbre-v3.0"
    assert captured["json"]["audio_config"]["container"] == "wav"
    assert "event: chunk" in r.text
    assert "UklGRg==" in r.text

    # Validation checks before streaming
    assert client.post("/api/speak/stream", json={"member_id": "NOPE", "text": "Hi"}).status_code == 404
    assert client.post("/api/speak/stream", json={"member_id": "M001", "text": "Hi", "language": "fr-FR"}).status_code == 422


def test_booking_speech_one_trip_and_cost_flag(client):
    # One trip (M001: Ujjain darshan with DEL->IDR flight, Ujjain hotel, UJN->NDLS train)
    r = client.post("/api/chat", json={"member_id": "M001", "text": "Show my bookings"})
    assert r.status_code == 200
    body = r.json()
    assert "reply_text" in body
    assert "display_text" in body
    assert "speech_text" in body
    sp = body["speech_text"]
    assert "Ujjain darshan trip has 3 bookings" in sp
    assert "Delhi" in sp and "Indore" in sp and "New Delhi" in sp
    assert "First," in sp and "then" in sp and "for the return," in sp
    assert "DEL" not in sp and "IDR" not in sp and "NDLS" not in sp
    assert "→" not in sp and "T1-" not in sp
    assert "₹" not in sp  # user did not ask about cost
    assert "screen" not in sp.lower()

    # When user asks about cost in Hinglish
    r_cost = client.post("/api/chat", json={"member_id": "M001", "text": "meri bookings aur kitna cost hai dikhao"})
    assert r_cost.status_code == 200
    sp_hn = r_cost.json()["speech_text"]
    assert r_cost.json()["reply_language"] == "hi-en"
    assert "Ujjain darshan trip mein 3 bookings" in sp_hn
    assert "₹4,200" in sp_hn


def test_booking_speech_several_trips_no_bookings_and_unknown_code():
    # No bookings
    assert "no active bookings" in voice.build_bookings_speech_text([], reply_language="en-IN").lower()
    assert "active booking नहीं" in voice.build_bookings_speech_text([{"title": "Empty", "bookings": []}], reply_language="hi-IN")

    # Several trips: finishes Trip A before starting Trip B
    trips_multi = [
        {
            "title": "Goa break",
            "bookings": [
                {"kind": "FLIGHT", "label": "IndiGo 6E-101 DEL→GOI", "origin": "DEL", "destination": "GOI", "amount": 5000},
                {"kind": "HOTEL", "label": "Beach Stay", "origin": None, "destination": None, "amount": 6000},
            ],
        },
        {
            "title": "Pune work",
            "bookings": [
                {"kind": "TRAIN", "label": "Shatabdi", "origin": "BOM", "destination": "PUNE", "amount": 900},
            ],
        },
    ]
    sp_multi = voice.build_bookings_speech_text(trips_multi, reply_language="en-IN", include_cost=False)
    assert sp_multi.index("Goa break") < sp_multi.index("Beach Stay") < sp_multi.index("Pune work")
    assert "Delhi to Goa" in sp_multi and "Mumbai to Pune" in sp_multi
    assert "₹" not in sp_multi

    # Unknown code is left out of speech (not spoken raw)
    trips_unknown = [
        {
            "title": "Mystery leg",
            "bookings": [
                {"kind": "FLIGHT", "label": "Air X XYZ→QWE", "origin": "XYZ", "destination": "QWE", "amount": 3000},
            ],
        }
    ]
    sp_unk = voice.build_bookings_speech_text(trips_unknown, reply_language="en-IN", include_cost=False)
    assert "XYZ" not in sp_unk and "QWE" not in sp_unk
    assert "Mystery leg trip has 1 booking" in sp_unk


def test_single_writer_details_card_and_timeout_fallback(client, monkeypatch):
    # Enrich with city names alongside codes
    enriched = voice.enrich_with_city_names({"origin": "DEL", "destination": "IDR"})
    assert enriched["origin_city"] == "Delhi"
    assert enriched["destination_city"] == "Indore"

    # Details card returned separately from plain reply_text
    r = client.post("/api/chat", json={"member_id": "M001", "text": "Show my bookings"})
    assert r.status_code == 200
    body = r.json()
    assert body["details"]["title"] == "Your active bookings"
    assert len(body["details"]["items"]) == 3
    assert "T1-FL" not in body["speech_text"]
    assert "T1-FL" in body["details"]["items"][0]["label"]

    # Stream endpoint also returns details + display_text + speech_text
    r_stream = client.post("/api/chat/stream", json={"member_id": "M001", "text": "Show my bookings"})
    assert r_stream.status_code == 200
    assert "event: token" in r_stream.text
    assert '"details":' in r_stream.text
    assert '"reply_text":' in r_stream.text
    assert '"speech_text":' in r_stream.text

    # Timeout/error fallback in write_final_reply returns short fixed message
    monkeypatch.setattr(config, "GEMINI_API_KEY", "fake-key")
    import langchain_google_genai

    class BrokenLLM:
        def __init__(self, **kwargs):
            assert "temperature" not in kwargs
            assert kwargs.get("thinking_config") == {"thinking_level": "MINIMAL"}

        async def ainvoke(self, *args, **kwargs):
            raise TimeoutError("Gemini timed out")

    monkeypatch.setattr(langchain_google_genai, "ChatGoogleGenerativeAI", BrokenLLM)
    import asyncio
    out = asyncio.run(voice.write_final_reply("Show my bookings", "hi-en", {"details": {"items": [1]}}))
    assert "try karein" in out.lower()


def test_tts_receives_exact_reply_text(client, monkeypatch, caplog):
    sent_to_tts = []

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for line in [
                "event: chunk",
                'data: {"chunk_index": 1, "audio": "UklGRg==", "is_final": true}',
                "",
            ]:
                yield line

    def fake_stream(self, method, url, headers=None, json=None, **kwargs):
        sent_to_tts.append(json["text"])
        return FakeStreamResp()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)

    r_chat = client.post("/api/chat", json={"member_id": "M001", "text": "Show my bookings"})
    assert r_chat.status_code == 200
    reply_text = r_chat.json()["reply_text"]

    r_speak = client.post(
        "/api/speak/stream",
        json={"member_id": "M001", "text": reply_text, "language": r_chat.json()["reply_language"]},
    )
    assert r_speak.status_code == 200
    assert sent_to_tts[0] == reply_text
    print("LOG reply_text:", reply_text)
    print("LOG tts_text:  ", sent_to_tts[0])


def test_limit_questions_english_hindi_hinglish_and_no_raw_json(client, monkeypatch):
    from app import chat_agent
    from app.models import Booking, Member

    # 1. English, Hindi, Hinglish limit queries never return raw JSON or internal field names
    for q, expected_lang in [
        ("What is my auto-rebook limit?", "en-IN"),
        ("मेरी auto booking limit क्या है?", "hi-IN"),
        ("meri auto booking limit kitni hai?", "hi-en"),
    ]:
        r = client.post("/api/chat", json={"member_id": "M001", "text": q})
        assert r.status_code == 200
        body = r.json()
        txt = body["reply_text"]
        assert body["reply_language"] == expected_lang
        assert not txt.lstrip().startswith("{") and not txt.lstrip().startswith("[")
        assert "prepaid_limit_multiplier" not in txt
        assert "prepaidlimitmultiplier" not in txt
        assert "auto_rebook_allowed" not in txt
        assert "6,720" in txt or "6720" in txt
        assert body["details"]["title"] == "Auto-rebook limits"

    # 2. If auto_rebook_allowed is False, say auto-rebooking is off
    with session_scope() as s:
        m = s.get(Member, "M001")
        m.consent_autorebook = False
        s.commit()
    try:
        r_off = client.post("/api/chat", json={"member_id": "M001", "text": "What is my auto-rebook limit?"})
        assert r_off.status_code == 200
        assert "off" in r_off.json()["reply_text"].lower()
    finally:
        with session_scope() as s:
            m = s.get(Member, "M001")
            m.consent_autorebook = True
            s.commit()

    # 3. If no active bookings, explain the 1.6x / 2.5x rule
    with session_scope() as s:
        for b in s.query(Booking).filter(Booking.trip_id == "T1").all():
            b.status = "CANCELLED"
        s.commit()
    try:
        r_empty = client.post("/api/chat", json={"member_id": "M001", "text": "What is my auto-rebook limit?"})
        assert r_empty.status_code == 200
        txt_empty = r_empty.json()["reply_text"]
        assert "1.6x" in txt_empty and "2.5x" in txt_empty
        assert not txt_empty.lstrip().startswith("{")
    finally:
        with session_scope() as s:
            for b in s.query(Booking).filter(Booking.trip_id == "T1").all():
                b.status = "ACTIVE"
            s.commit()

    # 4. Even if agent returns raw JSON, main.py blocks it and never returns '{' or '['
    async def fake_agent_raw_json(*args, **kwargs):
        return {"reply": '{"name": "Aarav", "prepaid_limit_multiplier": 1.6}', "actions": []}

    monkeypatch.setattr(chat_agent, "available", lambda: True)
    monkeypatch.setattr(chat_agent, "ask", fake_agent_raw_json)
    r_guard = client.post("/api/chat", json={"member_id": "M001", "text": "Tell me about my account"})
    assert r_guard.status_code == 200
    assert not r_guard.json()["reply_text"].lstrip().startswith("{")
    assert not r_guard.json()["reply_text"].lstrip().startswith("[")


def test_voice_auth_ownership_size_limit_and_rate_limit(voice_env, monkeypatch):
    c = voice_env["client"]
    anon = voice_env["anon"]
    wav = _make_wav(1.0)

    # 1. Unauthenticated requests to voice routes return 401
    assert anon.post("/api/transcribe", files={"audio_file": ("v.wav", wav, "audio/wav")}).status_code == 401
    assert anon.post("/api/speak", json={"text": "Hello"}).status_code == 401
    assert anon.post("/api/speak/stream", json={"text": "Hello"}).status_code == 401

    # Mock upstream Gnani HTTP calls cleanly
    async def fake_post(self, url, headers=None, files=None, data=None, json=None, **kwargs):
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 200
        if "stt" in str(url):
            resp.json.return_value = {"success": True, "transcript": "Hello", "detected_language_code": "en-IN"}
        else:
            resp.headers = {"content-type": "audio/mpeg"}
            resp.content = b"ID3-ok"
        return resp

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield "event: chunk"
            yield 'data: {"chunk_index": 1, "audio": "UklGRg==", "is_final": true}'
            yield ""

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(httpx.AsyncClient, "stream", lambda *a, **kw: FakeStreamResp())

    # 2. Cross-user member_id spoofing (M001 passing M002) returns 404 on all three voice endpoints
    assert c.post(
        "/api/transcribe",
        data={"member_id": "M002"},
        files={"audio_file": ("v.wav", wav, "audio/wav")},
    ).status_code == 404
    assert c.post("/api/speak", json={"member_id": "M002", "text": "Hello"}).status_code == 404
    assert c.post("/api/speak/stream", json={"member_id": "M002", "text": "Hello"}).status_code == 404

    # 3. Omitting member_id succeeds using only the verified token identity
    assert c.post("/api/transcribe", files={"audio_file": ("v.wav", wav, "audio/wav")}).status_code == 200
    assert c.post("/api/speak", json={"text": "Hello"}).status_code == 200
    assert c.post("/api/speak/stream", json={"text": "Hello"}).status_code == 200

    # 4. Rate limits enforced on /api/transcribe (20/min) and /api/speak + /api/speak/stream (30/min)
    ratelimit.limiter.reset()
    for _ in range(20):
        assert c.post("/api/transcribe", files={"audio_file": ("v.wav", wav, "audio/wav")}).status_code == 200
    assert c.post("/api/transcribe", files={"audio_file": ("v.wav", wav, "audio/wav")}).status_code == 429

    ratelimit.limiter.reset()
    for _ in range(30):
        assert c.post("/api/speak", json={"text": "Hi"}).status_code == 200
    assert c.post("/api/speak", json={"text": "Hi"}).status_code == 429
    assert c.post("/api/speak/stream", json={"text": "Hi"}).status_code == 429

    # 5. Oversized audio upload (> MAX_AUDIO_BYTES) rejected with 413 before reaching Gnani
    ratelimit.limiter.reset()
    monkeypatch.setattr(voice, "MAX_AUDIO_BYTES", 1024)
    too_big = b"RIFF" + (b"\x00" * 2048)
    r_big = c.post("/api/transcribe", files={"audio_file": ("big.wav", too_big, "audio/wav")})
    assert r_big.status_code == 413
