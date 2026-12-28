"""Mocked unit & integration tests for Gemini extraction, reliability, HasData concurrency/dedup/cache, and SSE streaming."""
import asyncio
import concurrent.futures
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import auth, config, db, live_providers, llm_client, main, ratelimit, router, voice
from app.models import Base
from app.seed import seed


# ------------------------------------------------------------------ 1. Gemini response extraction
def test_extract_lc_text_variants():
    assert voice._extract_lc_text(None) == ""
    assert voice._extract_lc_text("  hello  ") == "hello"
    assert voice._extract_lc_text(SimpleNamespace(content="plain answer")) == "plain answer"
    assert voice._extract_lc_text(
        SimpleNamespace(content=[{"type": "text", "text": "part1 "}, {"type": "thinking", "text": "skip"}, {"text": "part2"}])
    ) == "part1 part2"
    assert voice._extract_lc_text(
        SimpleNamespace(content=[SimpleNamespace(text="obj1"), " obj2"])
    ) == "obj1 obj2"
    assert voice._extract_lc_text(SimpleNamespace(text="genai direct")) == "genai direct"
    assert voice._extract_lc_text(
        SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="cand1")]))])
    ) == "cand1"


# ------------------------------------------------------------------ 2. Multilingual dual writer (mocked LLM)
@pytest.mark.parametrize("lang,intro,speech", [
    ("en-IN", "Here are your trains.", "Sorted by earliest departure, Mumbai Rajdhani leaves at 16:55."),
    ("hi-IN", "ये आपकी trains हैं।", "Earliest departure के हिसाब से Mumbai Rajdhani 16:55 पर निकलती है।"),
    ("hi-en", "Ye aapki trains hain.", "Earliest departure ke hisaab se Mumbai Rajdhani 16:55 par nikalti hai."),
])
def test_dual_writer_multilingual_mocked(monkeypatch, lang, intro, speech):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")

    class FakeLLM:
        async def ainvoke(self, msgs):
            return SimpleNamespace(content=json.dumps({"intro": intro, "speech_text": speech}))

    monkeypatch.setattr(llm_client, "get_chat_llm", lambda *a, **kw: FakeLLM())
    sdata = {
        "kind": "live_trains",
        "origin": "NDLS",
        "destination": "MMCT",
        "date": "2026-12-20",
        "total_count": 1,
        "trains": [{
            "train_number": "12951",
            "name": "Mumbai Rajdhani",
            "origin": "NDLS",
            "destination": "MMCT",
            "departure_time": "16:55",
            "arrival_time": "08:35",
            "duration": "15h 40m",
            "date": "2026-12-20",
        }],
    }
    disp, sp = asyncio.run(voice.write_dual_reply("trains from delhi to mumbai", lang, sdata))
    assert intro in disp
    assert "Mumbai Rajdhani" in disp
    assert sp == speech


# ------------------------------------------------------------------ 3. Gemini 503 retry + fallback + no retry on 401 + log sanitization
def test_gemini_503_retry_and_fallback_model(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-primary")
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "gemini-secondary")
    monkeypatch.setattr(config, "GEMINI_MAX_RETRIES", 1)

    calls = []

    async def fake_call(model_name):
        calls.append(model_name)
        if model_name == "gemini-primary":
            raise RuntimeError("503 UNAVAILABLE - This model is currently experiencing high demand.")
        return "fallback-ok"

    res = asyncio.run(llm_client.invoke_with_fallback(fake_call, operation="test_503"))
    assert res == "fallback-ok"
    assert calls == ["gemini-primary", "gemini-primary", "gemini-secondary"]


def test_gemini_permanent_auth_error_not_retried(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_MODEL", "gemini-primary")
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "gemini-secondary")
    monkeypatch.setattr(config, "GEMINI_MAX_RETRIES", 2)

    calls = []

    async def fake_auth_fail(model_name):
        calls.append(model_name)
        raise RuntimeError("401 API_KEY_INVALID AIzaSyDummySecretKey123456")

    with pytest.raises(RuntimeError):
        asyncio.run(llm_client.invoke_with_fallback(fake_auth_fail, operation="test_401"))
    assert calls == ["gemini-primary"]
    sanitized = llm_client.sanitize_log_error("401 API_KEY_INVALID AIzaSyDummySecretKey123456")
    assert "AIzaSyDummySecretKey123456" not in sanitized


def test_router_falls_back_to_heuristic_on_gemini_503(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "GEMINI_MAX_RETRIES", 0)
    monkeypatch.setattr(config, "GEMINI_FALLBACK_MODEL", "")
    router.reset_router()

    class FailingRouterLLM:
        async def ainvoke(self, msgs):
            raise RuntimeError("503 UNAVAILABLE")

    monkeypatch.setattr(router, "_get_router_llm", lambda *a, **kw: FailingRouterLLM())
    dec = asyncio.run(router.route_chat_message("M001", "delhi se mumbai flight kal"))
    assert dec.route == "live_search"
    assert dec.mode == "flight"


# ------------------------------------------------------------------ 4. HasData concurrency=1, dedup, cache, 429 Retry-After, timeout
def test_hasdata_concurrency_limit_and_deduplication(monkeypatch):
    live_providers.clear_cache()
    monkeypatch.setattr(config, "HASDATA_API_KEY", "test-hasdata-key")
    monkeypatch.setattr(config, "HASDATA_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(config, "HASDATA_MAX_RETRIES", 0)

    lock = threading.Lock()
    active = 0
    max_active = 0
    calls = []

    class FakeClient:
        def get(self, url, headers=None, params=None, timeout=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                calls.append(params.get("departureId") + "->" + params.get("arrivalId"))
            time.sleep(0.08)
            with lock:
                active -= 1
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            resp.headers = {}
            resp.json.return_value = {
                "bestFlights": [{
                    "price": 4200,
                    "totalDuration": 130,
                    "flights": [{
                        "airline": "IndiGo",
                        "flightNumber": "6E-200",
                        "departureAirport": {"time": "08:00"},
                        "arrivalAirport": {"time": "10:10"},
                    }],
                }]
            }
            return resp

    monkeypatch.setattr(live_providers, "_http_get_with_retry", live_providers._DEFAULT_HTTP_GET)
    monkeypatch.setattr(live_providers, "_get_http_client", lambda: FakeClient())

    # 1. Identical concurrent searches -> deduplicated to 1 provider call
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(live_providers.search_flights_live, "DEL", "BOM", "2026-12-30") for _ in range(3)]
        results = [f.result() for f in futs]
    assert len(calls) == 1
    assert all(r["flights"][0]["flight_number"] == "6E-200" for r in results)

    # 2. Cache hit -> 0 new calls
    cached_res = live_providers.search_flights_live("DEL", "BOM", "2026-12-30")
    assert len(calls) == 1
    assert cached_res["flights"][0]["price"] == 4200.0

    # 3. Distinct simultaneous routes -> serialized by concurrency=1 semaphore
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(live_providers.search_flights_live, "DEL", "BLR", "2026-12-30")
        f2 = pool.submit(live_providers.search_flights_live, "BOM", "GOI", "2026-12-30")
        r1, r2 = f1.result(), f2.result()
    assert max_active == 1
    assert r1["flights"] and r2["flights"]


def test_hasdata_429_retry_after_and_timeout_no_fabrication(monkeypatch):
    live_providers.clear_cache()
    monkeypatch.setattr(config, "HASDATA_API_KEY", "test-hasdata-key")
    monkeypatch.setattr(config, "HASDATA_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(config, "HASDATA_MAX_RETRIES", 1)
    monkeypatch.setattr(time, "sleep", lambda *a, **kw: None)

    attempts = 0

    class RetryClient:
        def get(self, url, headers=None, params=None, timeout=None):
            nonlocal attempts
            attempts += 1
            resp = MagicMock(spec=httpx.Response)
            if attempts == 1:
                resp.status_code = 429
                resp.headers = {"Retry-After": "1"}
                resp.text = "Concurrency limit reached (1)"
                return resp
            resp.status_code = 200
            resp.headers = {}
            resp.json.return_value = {"bestFlights": []}
            return resp

    monkeypatch.setattr(live_providers, "_http_get_with_retry", live_providers._DEFAULT_HTTP_GET)
    monkeypatch.setattr(live_providers, "_get_http_client", lambda: RetryClient())
    res = live_providers.search_flights_live("DEL", "MAA", "2026-12-31")
    assert attempts == 2
    assert res.get("error") is None

    # Timeout -> clean error, no fabricated flights, error not cached
    live_providers.clear_cache()

    class TimeoutClient:
        def get(self, url, headers=None, params=None, timeout=None):
            raise httpx.ReadTimeout("The read operation timed out")

    monkeypatch.setattr(live_providers, "_get_http_client", lambda: TimeoutClient())
    res_to = live_providers.search_flights_live("DEL", "HYD", "2026-12-31")
    assert res_to["flights"] == []
    assert "error" in res_to
    assert live_providers._cache_get("flights:DEL:HYD:2026-12-31") is None


# ------------------------------------------------------------------ 5. SSE streaming & simultaneous users
def test_sse_stream_progress_display_and_simultaneous_users():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)

    orig_engine, orig_sl = db.engine, db.SessionLocal
    orig_env, orig_is_dev, orig_supa = config.APP_ENV, config.IS_DEV, config.SUPABASE_URL
    db.engine, db.SessionLocal = eng, SL
    config.APP_ENV, config.IS_DEV, config.SUPABASE_URL = "development", True, ""
    ratelimit.limiter.reset()

    with db.session_scope() as s:
        seed(s)

    try:
        c = TestClient(main.app)
        r = c.post("/api/chat/stream", headers={"X-Dev-Member-Id": "M001"}, json={"text": "Show my bookings"})
        assert r.status_code == 200
        assert "event: progress" in r.text
        assert "event: display" in r.text
        assert "event: token" in r.text
        assert "event: complete" in r.text

        # Simultaneous requests from M001 and M002
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(c.post, "/api/chat", headers={"X-Dev-Member-Id": "M001"}, json={"text": "Show my bookings"})
            f2 = pool.submit(c.post, "/api/chat", headers={"X-Dev-Member-Id": "M002"}, json={"text": "What is my auto-rebook limit?"})
            r1, r2 = f1.result(), f2.result()
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["display_text"] and r1.json()["speech_text"]
        assert r2.json()["display_text"] and r2.json()["speech_text"]
    finally:
        db.engine, db.SessionLocal = orig_engine, orig_sl
        config.APP_ENV, config.IS_DEV, config.SUPABASE_URL = orig_env, orig_is_dev, orig_supa
