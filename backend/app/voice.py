"""Gnani AI voice integration (Prisma v3.0 STT and Timbre v3.0 TTS)."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
import wave
from typing import Any, Optional

import httpx

from app import config

log = logging.getLogger("waypoint.voice")

STT_URL = "https://api.vachana.ai/stt/v3"
TTS_URL = "https://api.vachana.ai/api/v1/tts/inference"
TTS_SSE_URL = "https://api.vachana.ai/api/v1/tts/sse"

STT_MODEL = "prisma-v3.0"
TTS_MODEL = "timbre-v3.0"
MAX_AUDIO_SECONDS = 30.0
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB safety cap

# All 10 languages supported by Gnani AI Prisma v3.0 & Timbre v3.0
SUPPORTED_LANGUAGES = {
    "hi-IN": "Hindi",
    "en-IN": "English",
    "bn-IN": "Bengali",
    "gu-IN": "Gujarati",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "pa-IN": "Punjabi",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
}

DEFAULT_STT_LANGUAGE = "hi-IN,en-IN"
DEFAULT_TTS_LANGUAGE = "auto"

CODE_TO_CITY: dict[str, str] = {
    # Airports & railway stations across seed.py, inventory.py, and live_providers.py
    "DEL": "Delhi",
    "NDLS": "New Delhi",
    "NZM": "Hazrat Nizamuddin",
    "DLI": "Old Delhi",
    "ANVT": "Anand Vihar",
    "IDR": "Indore",
    "INDB": "Indore",
    "UJN": "Ujjain",
    "DWX": "Dewas",
    "BOM": "Mumbai",
    "CSMT": "Mumbai",
    "BCT": "Mumbai",
    "MMCT": "Mumbai",
    "BDTS": "Mumbai",
    "LTT": "Mumbai",
    "BKC": "Bandra Kurla Complex",
    "JAI": "Jaipur",
    "JP": "Jaipur",
    "BLR": "Bengaluru",
    "SBC": "Bengaluru",
    "MAA": "Chennai",
    "MAS": "Chennai",
    "CCU": "Kolkata",
    "HWH": "Howrah",
    "SDAH": "Sealdah",
    "HYD": "Hyderabad",
    "SC": "Secunderabad",
    "PNQ": "Pune",
    "PUNE": "Pune",
    "AMD": "Ahmedabad",
    "ADI": "Ahmedabad",
    "LKO": "Lucknow",
    "VNS": "Varanasi",
    "AGC": "Agra",
    "GOI": "Goa",
    "IXC": "Chandigarh",
    "CDG": "Chandigarh",
    "BPL": "Bhopal",
    "STV": "Surat",
    "COK": "Kochi",
    "ATQ": "Amritsar",
    "ASR": "Amritsar",
    "PAT": "Patna",
    "PNBE": "Patna",
    "NAG": "Nagpur",
    "NGP": "Nagpur",
    "GZB": "Ghaziabad",
    "GGN": "Gurugram",
    "FDB": "Faridabad",
    "SRE": "Saharanpur",
    "MB": "Moradabad",
    "BE": "Bareilly",
    "FD": "Ayodhya",
    "AY": "Ayodhya",
    "BSBS": "Varanasi",
    "MUV": "Varanasi",
    "VGLJ": "Jhansi",
    "RKSH": "Rishikesh",
    "KGM": "Kathgodam",
    "ET": "Itarsi",
    "KTE": "Katni",
    "RTM": "Ratlam",
    "NED": "Nanded",
    "AWB": "Aurangabad",
    "SUR": "Solapur",
    "SNSI": "Shirdi",
    "KOP": "Kolhapur",
    "VAPI": "Vapi",
    "DWK": "Dwarka",
    "VRL": "Somnath",
    "RNC": "Ranchi",
    "ROU": "Rourkela",
    "KGP": "Kharagpur",
    "BGP": "Bhagalpur",
    "MFP": "Muzaffarpur",
    "DBG": "Darbhanga",
    "DBRG": "Dibrugarh",
    "AGTL": "Agartala",
    "TPTY": "Tirupati",
    "GNT": "Guntur",
    "RJY": "Rajahmundry",
    "WL": "Warangal",
    "KPD": "Vellore",
    "SA": "Salem",
    "ED": "Erode",
    "CAPE": "Kanyakumari",
    "RMM": "Rameswaram",
    "TCR": "Thrissur",
    "QLN": "Kollam",
    "CAN": "Kannur",
    "UD": "Udupi",
    "BGM": "Belagavi",
}

_COST_QUERY_WORDS = {
    "cost", "price", "amount", "fare", "fares", "rupee", "rupees", "budget",
    "spent", "spend", "expensive", "cheap", "cheaper", "kitna", "paisa", "paise",
    "kharch", "keemat", "कितना", "पैसे", "पैसा", "खर्च", "कीमत", "किराया", "बजट",
}


def user_asked_about_cost(text: str) -> bool:
    words = set(re.findall(r"[\w\u0900-\u0D7F]+", (text or "").lower()))
    return bool(words & _COST_QUERY_WORDS)


def _city_for_code(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    return CODE_TO_CITY.get(code.strip().upper())


def _is_delhi_family(city_name: Optional[str]) -> bool:
    return (city_name or "").lower() in {"delhi", "new delhi", "old delhi", "hazrat nizamuddin", "anand vihar"}


def _same_hub(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    if a.lower() == b.lower():
        return True
    return _is_delhi_family(a) and _is_delhi_family(b)


def _clean_booking_label(label: str) -> str:
    """Remove raw route codes (DEL->IDR, DEL→IDR) and unknown 3-4 letter codes from a booking label."""
    # Remove route patterns like "DEL→IDR", "DEL -> IDR", "(DEL-IDR)"
    cleaned = re.sub(r"\(?\b[A-Z]{2,5}\s*(?:→|->|-)\s*[A-Z]{2,5}\b\)?", "", label or "")
    # Remove any standalone 3-4 letter uppercase airport/station codes
    cleaned = re.sub(r"\b[A-Z]{3,4}\b", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-")
    return cleaned


def _order_trip_bookings(bookings: list[dict]) -> list[dict]:
    """Order bookings in travel date order, or outbound -> hotel -> return when dates match."""
    def _kind_rank(b: dict) -> int:
        k = (b.get("kind") or "").upper()
        if k in ("FLIGHT", "TRAIN", "BUS"):
            return 0
        if k == "HOTEL":
            return 1
        return 2

    # If explicit travel_date exists and differs, sort by travel_date first
    has_dates = any(b.get("travel_date") for b in bookings)
    if has_dates:
        return sorted(bookings, key=lambda b: (str(b.get("travel_date") or "9999-99-99"), _kind_rank(b)))

    # Otherwise keep transport outbound -> hotel -> return transport
    transports = [b for b in bookings if (b.get("kind") or "").upper() in ("FLIGHT", "TRAIN", "BUS")]
    hotels = [b for b in bookings if (b.get("kind") or "").upper() == "HOTEL"]
    others = [b for b in bookings if (b.get("kind") or "").upper() not in ("FLIGHT", "TRAIN", "BUS", "HOTEL")]
    if transports and hotels:
        return [transports[0], *hotels, *transports[1:], *others]
    return list(bookings)


def _describe_booking_leg(b: dict, connector: str, lang: str, include_cost: bool) -> str:
    kind = (b.get("kind") or "booking").lower()
    orig_city = _city_for_code(b.get("origin"))
    dest_city = _city_for_code(b.get("destination"))
    clean_name = _clean_booking_label(b.get("label") or "")

    route_en = ""
    route_hi = ""
    route_hn = ""
    if orig_city and dest_city:
        route_en = f"from {orig_city} to {dest_city}"
        route_hi = f"{orig_city} से {dest_city} की"
        route_hn = f"{orig_city} se {dest_city} ki"
    elif orig_city:
        route_en = f"from {orig_city}"
        route_hi = f"{orig_city} से"
        route_hn = f"{orig_city} se"
    elif dest_city:
        route_en = f"to {dest_city}"
        route_hi = f"{dest_city} के लिए"
        route_hn = f"{dest_city} ke liye"

    cost_en = f" for ₹{b['amount']:,.0f}" if include_cost and b.get("amount") is not None else ""
    cost_hi = f" (₹{b['amount']:,.0f})" if include_cost and b.get("amount") is not None else ""
    cost_hn = f" (₹{b['amount']:,.0f})" if include_cost and b.get("amount") is not None else ""

    if lang == "hi-IN":
        conn_map = {"first": "सबसे पहले", "then": "फिर", "return": "वापसी के लिए", "only": ""}
        c = conn_map.get(connector, "")
        prefix = f"{c} " if c else ""
        if kind == "hotel":
            nights = f"{b['nights']} nights के लिए " if b.get("nights") else ""
            area = f" ({b['hotel_area']})" if b.get("hotel_area") else ""
            return f"{prefix}{nights}{clean_name or 'hotel'} में stay{area}{cost_hi} है।".strip()
        leg_desc = f"{route_hi} {clean_name} {kind}".strip() if route_hi else f"{clean_name} {kind}".strip()
        return f"{prefix}{leg_desc}{cost_hi} है।".strip()

    if lang == "hi-en":
        conn_map = {"first": "Sabse pehle", "then": "phir", "return": "return ke liye", "only": ""}
        c = conn_map.get(connector, "")
        prefix = f"{c} " if c else ""
        if kind == "hotel":
            nights = f"{b['nights']} nights ke liye " if b.get("nights") else ""
            return f"{prefix}{nights}{clean_name or 'hotel'} mein stay{cost_hn} hai.".strip()
        leg_desc = f"{route_hn} {clean_name} {kind}".strip() if route_hn else f"{clean_name} {kind}".strip()
        return f"{prefix}{leg_desc}{cost_hn} hai.".strip()

    # English (en-IN)
    conn_map = {"first": "First,", "then": "then", "return": "for the return,", "only": ""}
    c = conn_map.get(connector, "")
    prefix = f"{c} " if c else ""
    if kind == "hotel":
        return f"{prefix}you have {clean_name or 'a hotel stay'}{cost_en}.".strip()
    if route_en:
        return f"{prefix}a {kind} {route_en} on {clean_name}{cost_en}.".strip() if clean_name else f"{prefix}a {kind} {route_en}{cost_en}.".strip()
    return f"{prefix}a {clean_name or kind}{cost_en}.".strip()


def build_bookings_speech_text(
    trips_with_bookings: list[dict],
    reply_language: str = "en-IN",
    include_cost: bool = False,
) -> str:
    """Build natural spoken text from structured trip & booking data (never stripping markdown)."""
    non_empty = [t for t in trips_with_bookings if t.get("bookings")]
    lang = reply_language or "en-IN"
    if lang not in ("en-IN", "hi-IN", "hi-en"):
        lang = "en-IN"

    if not non_empty:
        if lang == "hi-IN":
            return "अभी आपकी कोई active booking नहीं है।"
        if lang == "hi-en":
            return "Abhi aapki koi active booking nahi hai."
        return "You have no active bookings right now."

    parts: list[str] = []
    for trip in non_empty:
        title = trip.get("title") or "your trip"
        ordered = _order_trip_bookings(trip["bookings"])
        count = len(ordered)

        if lang == "hi-IN":
            intro = f"आपकी {title} trip में {count} {'booking' if count == 1 else 'bookings'} हैं।"
        elif lang == "hi-en":
            intro = f"Aapki {title} trip mein {count} {'booking' if count == 1 else 'bookings'} hain."
        else:
            intro = f"Your {title} trip has {count} {'booking' if count == 1 else 'bookings'}."

        first_orig = _city_for_code(ordered[0].get("origin"))
        leg_sentences: list[str] = []
        for idx, b in enumerate(ordered):
            if count == 1:
                conn = "only"
            elif idx == 0:
                conn = "first"
            else:
                dest_city = _city_for_code(b.get("destination"))
                is_return = (
                    idx == count - 1
                    and (b.get("kind") or "").upper() in ("FLIGHT", "TRAIN", "BUS")
                    and _same_hub(dest_city, first_orig)
                )
                conn = "return" if is_return else "then"
            leg_sentences.append(_describe_booking_leg(b, conn, lang, include_cost))

        parts.append(intro + " " + " ".join(leg_sentences))

    return " ".join(parts)

_SCRIPT_RANGES = [
    (0x0900, 0x097F, "hi-IN"),  # Devanagari (Hindi / Marathi)
    (0x0980, 0x09FF, "bn-IN"),  # Bengali
    (0x0A00, 0x0A7F, "pa-IN"),  # Gurmukhi (Punjabi)
    (0x0A80, 0x0AFF, "gu-IN"),  # Gujarati
    (0x0B80, 0x0BFF, "ta-IN"),  # Tamil
    (0x0C00, 0x0C7F, "te-IN"),  # Telugu
    (0x0C80, 0x0CFF, "kn-IN"),  # Kannada
    (0x0D00, 0x0D7F, "ml-IN"),  # Malayalam
]

_HINGLISH_WORDS = {
    "se", "kal", "parso", "aaj", "kitna", "bacha", "kyun", "kyu", "mujhe",
    "dikhao", "batao", "bataiye", "ghumne", "karo", "hai", "hain", "kya",
    "kaun", "kab", "kahan", "chahiye", "jana", "jaana", "gaadi", "gadi",
}

_SHORT_CONTINUATION_WORDS = {
    "ok", "okay", "k", "kk", "haan", "ha", "han", "yes", "yeah", "yep",
    "no", "nahi", "na", "ji", "jee", "thik", "theek", "fine", "sure",
    "cool", "done", "hm", "hmm", "acha", "achha", "accha",
    "अच्छा", "हाँ", "हां", "जी", "ठीक", "नहीं", "ओके", "हम्म",
}


def _is_short_continuation(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s\u0900-\u0D7F]", "", (text or "").strip().lower())
    tokens = [w for w in cleaned.split() if w]
    return 0 < len(tokens) <= 2 and all(w in _SHORT_CONTINUATION_WORDS for w in tokens)


def detect_user_language(
    text: str,
    language_hint: Optional[str] = None,
    history: Optional[list[dict]] = None,
    router_language: Optional[str] = None,
) -> str:
    """Detect user's language from latest message, keeping previous language on short inputs like 'ok'/'haan'."""
    if _is_short_continuation(text) and history:
        for prev in reversed(history):
            if prev.get("language"):
                return prev["language"]
            prev_text = prev.get("text", "")
            if prev.get("from") in ("me", "user") and prev_text and not _is_short_continuation(prev_text):
                return detect_user_language(prev_text, language_hint=language_hint)

    if text:
        for ch in text:
            cp = ord(ch)
            for lo, hi, code in _SCRIPT_RANGES:
                if lo <= cp <= hi:
                    if code == "hi-IN" and language_hint == "mr-IN":
                        return "mr-IN"
                    return code
        words = set(re.findall(r"[a-zA-Z]+", text.lower()))
        if words & _HINGLISH_WORDS:
            return "hi-en"
    if router_language and router_language != "en-IN":
        return router_language
    if language_hint and language_hint in SUPPORTED_LANGUAGES and language_hint != "en-IN":
        return language_hint
    return "en-IN"


def _has_indic_script(text: str) -> bool:
    for ch in text or "":
        cp = ord(ch)
        for lo, hi, _ in _SCRIPT_RANGES:
            if lo <= cp <= hi:
                return True
    return False


def _offline_hindi_reply(reply: str) -> str:
    """Conversational Hindi fallback for common Waypoint replies when offline (keeps English travel terms)."""
    out = reply
    replacements = [
        ("Note: RailRadar provides live schedules and delays. Fares and seat availability must be verified on IRCTC.",
         "Note: RailRadar सिर्फ़ live schedule और delay दिखाता है। Fare और seat availability IRCTC पर check करें।"),
        ("Trains from ", "ये trains मिली हैं ("),
        ("Flights from ", "ये flights मिली हैं ("),
        ("soonest first", "सबसे पहले वाली"),
        ("departs ", "departure "),
        ("arrives ", "arrival "),
        ("running on time", "time पर चल रही है, कोई delay नहीं है"),
        ("running late by ", "delay से चल रही है: "),
        ("Currently near ", "अभी ये station के पास है: "),
        ("You have no active bookings.", "आपकी कोई active booking नहीं है।"),
        ("Your active bookings:", "आपकी active bookings:"),
        ("Nothing has been disrupted yet, so there is nothing to explain.", "अभी तक कोई disruption या change नहीं हुआ है।"),
        ("Sorry, I couldn't understand that clearly. Please try again with your travel question.",
         "माफ़ कीजिए, मैं समझ नहीं पाया। Please अपनी travel से जुड़ी बात फिर से try करें।"),
        ("Please share the 5-digit train number so I can check its live status.",
         "Please 5-digit train number बताएं ताकि मैं live status check कर सकूं।"),
        ("Please tell me your origin city, destination city, and travel date.",
         "Please बताएं आप कहाँ से कहाँ और किस date को travel करना चाहते हैं?"),
        ("I am Waypoint, your travel disruption concierge. I can only assist with trips, trains, flights, hotels, and disruption rebooking.",
         "मैं Waypoint हूँ, आपका travel assistant। मैं सिर्फ़ trips, trains, flights, hotels और rebooking में मदद कर सकता हूँ।"),
    ]
    for src, dst in replacements:
        out = out.replace(src, dst)
    return out


async def localize_reply(
    reply: str,
    user_text: str,
    language_hint: Optional[str] = None,
    history: Optional[list[dict]] = None,
    router_language: Optional[str] = None,
) -> tuple[str, str]:
    """Translate/adapt an English reply into the user's language in everyday conversational tone."""
    lang = detect_user_language(
        user_text,
        language_hint=language_hint,
        history=history,
        router_language=router_language,
    )
    if not reply or lang == "en-IN":
        return reply, lang
    if lang != "hi-en" and _has_indic_script(reply):
        return reply, lang

    if config.GEMINI_API_KEY:
        target_label = "Hinglish (Hindi words written in Latin/English script)" if lang == "hi-en" else SUPPORTED_LANGUAGES.get(lang, lang)
        try:
            from langchain_core.messages import HumanMessage, SystemMessage
            from langchain_google_genai import ChatGoogleGenerativeAI

            llm = ChatGoogleGenerativeAI(
                model=config.GEMINI_MODEL,
                google_api_key=config.GEMINI_API_KEY,
                thinking_config={"thinking_level": "MINIMAL"},
                max_retries=0,
                timeout=15.0,
            )
            sys_prompt = (
                f"Rewrite this travel assistant reply in everyday, natural {target_label} the way people actually talk — "
                "NOT formal or textbook language. Keep common travel words in English: train, flight, departure, arrival, "
                "platform, station, ticket, booking, cancel, delay, refund, payment, confirm. "
                "NEVER use formal words like प्रस्थान, आगमन, रेलगाड़ी, or विलंब. "
                "Keep all train/flight names, train numbers, station/airport codes, times, dates, and rupee amounts (₹) "
                "exact and unchanged. Do not invent fares or seats. Return only the rewritten reply."
            )
            resp = await llm.ainvoke([
                SystemMessage(content=sys_prompt),
                HumanMessage(content=reply),
            ])
            raw_content = getattr(resp, "content", "")
            if isinstance(raw_content, list):
                translated = "".join(
                    p.get("text", "") if isinstance(p, dict) else str(p)
                    for p in raw_content
                ).strip()
            else:
                translated = str(raw_content or "").strip()
            if translated:
                return translated, lang
        except Exception as exc:
            log.warning("Reply localization failed, using fallback: %s", exc)

    if lang == "hi-IN":
        return _offline_hindi_reply(reply), lang
    return reply, lang


class VoiceError(Exception):
    """Raised when audio validation or Gnani API fails."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def validate_wav_audio(audio_bytes: bytes) -> float:
    """Validate WAV header and enforce the 30-second max duration."""
    if not audio_bytes:
        raise VoiceError("No audio data received.", status_code=400)
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise VoiceError("Audio file is too large (max 10 MB).", status_code=400)
    if not (audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE"):
        raise VoiceError("Audio must be a valid WAV file.", status_code=400)

    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate <= 0:
                raise VoiceError("Invalid WAV sample rate.", status_code=400)
            duration = frames / float(rate)
    except VoiceError:
        raise
    except Exception:
        raise VoiceError("Could not parse WAV audio file.", status_code=400)

    if duration <= 0.05:
        raise VoiceError("Recording was too short. Please try again.", status_code=400)
    if duration > MAX_AUDIO_SECONDS:
        raise VoiceError("Recording exceeds the 30-second limit.", status_code=400)
    return duration


def normalize_stt_language(language_code: Optional[str]) -> str:
    """Normalize STT language_code to Gnani-supported values (default: hi-IN,en-IN)."""
    if not language_code or not language_code.strip():
        return DEFAULT_STT_LANGUAGE
    raw = language_code.strip()
    if raw == "indic-auto":
        return "indic-auto"
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    valid = [p for p in parts if p in SUPPORTED_LANGUAGES]
    if not valid:
        raise VoiceError(
            f"Unsupported language_code '{language_code}'. Use indic-auto or 1-4 of: {', '.join(SUPPORTED_LANGUAGES)}.",
            status_code=400,
        )
    if len(valid) > 4:
        raise VoiceError("Gnani STT accepts at most 4 comma-separated language codes.", status_code=400)
    return ",".join(valid)


def normalize_tts_language(language: Optional[str]) -> str:
    """Normalize TTS language to Gnani Timbre v3.0 values; raise 422 if unsupported."""
    if not language or not language.strip():
        return DEFAULT_TTS_LANGUAGE
    raw = language.strip()
    if raw in ("auto", "hi-en") or raw in SUPPORTED_LANGUAGES:
        return raw
    if "," in raw:
        return "auto"
    if raw == "indic-auto":
        return "auto"
    raise VoiceError(
        f"Voice playback is unavailable for language '{raw}'. Please read the text reply on screen.",
        status_code=422,
    )


def prepare_speech_text(text: str) -> str:
    """Clean markdown/URLs/JSON and summarize long lists for natural TTS playback.

    Never invents fares, seat counts, or schedule numbers.
    """
    if not text or not text.strip():
        return ""

    # Remove fenced code blocks / raw JSON blocks
    cleaned = re.sub(r"```[\s\S]*?```", "", text)
    # Remove standalone JSON objects or arrays if any
    cleaned = re.sub(r"\{[^{}]{20,}\}", "", cleaned)
    cleaned = re.sub(r"\[[^\[\]]{20,}\]", "", cleaned)

    # Convert markdown links [label](url) -> label, then strip remaining URLs
    cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)

    # Strip markdown formatting symbols (*, _, `, #, >)
    cleaned = re.sub(r"[*_`#>~]+", "", cleaned)

    # Split into non-empty lines to detect long lists (e.g., trains/flights/options)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    bullet_lines = [ln for ln in lines if re.match(r"^(?:•|-|\d+[.)])\s+", ln)]

    if len(bullet_lines) > 2:
        # Keep non-bullet intro/header line(s) and summarize without inventing data
        intro_lines = [ln for ln in lines if not re.match(r"^(?:•|-|\d+[.)])\s+", ln)]
        # Drop trailing boilerplate notes if we already have an intro
        intro = intro_lines[0] if intro_lines else f"I found {len(bullet_lines)} options."
        first_item = re.sub(r"^(?:•|-|\d+[.)])\s+", "", bullet_lines[0])
        summary = f"{intro} The first option is {first_item}. The full list of {len(bullet_lines)} options is on your screen."
        cleaned = summary
    else:
        # Remove leading bullet markers for clean speech
        norm_lines = [re.sub(r"^(?:•|-)\s+", "", ln) for ln in lines]
        cleaned = " ".join(norm_lines)

    # Collapse whitespace and limit length for responsive TTS
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 600:
        cutoff = cleaned[:580].rsplit(" ", 1)[0]
        cleaned = f"{cutoff}. Full details are on your screen."
    return cleaned


async def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "recording.wav",
    language_code: Optional[str] = None,
) -> dict:
    """Call Gnani Prisma v3.0 STT endpoint with a WAV audio clip (max 30s)."""
    validate_wav_audio(audio_bytes)
    lang = normalize_stt_language(language_code)

    if not config.GNANI_API_KEY:
        raise VoiceError("Voice transcription is not configured (missing GNANI_API_KEY).", status_code=503)

    headers = {"X-API-Key-ID": config.GNANI_API_KEY}
    files = {"audio_file": (filename or "recording.wav", audio_bytes, "audio/wav")}
    data = {
        "model": STT_MODEL,
        "language_code": lang,
        "format": "transcribe",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(STT_URL, headers=headers, files=files, data=data)
    except httpx.TimeoutException:
        raise VoiceError("Voice transcription timed out. Please try again.", status_code=504)
    except httpx.HTTPError:
        raise VoiceError("Could not reach Gnani STT service.", status_code=502)

    if resp.status_code >= 400:
        log.warning("Gnani STT returned status %s", resp.status_code)
        raise VoiceError(f"Gnani STT failed (status {resp.status_code}).", status_code=502)

    try:
        payload = resp.json()
    except json.JSONDecodeError:
        raise VoiceError("Invalid response from Gnani STT.", status_code=502)

    if payload.get("success") is False:
        raise VoiceError("Gnani STT could not transcribe the audio.", status_code=502)

    transcript = (payload.get("transcript") or "").strip()
    return {
        "transcript": transcript,
        "detected_language_code": payload.get("detected_language_code") or lang.split(",")[0],
        "model": payload.get("model") or STT_MODEL,
    }


async def synthesize_speech(
    text: str,
    language: Optional[str] = None,
    voice: Optional[str] = None,
) -> tuple[bytes, str]:
    """Call Gnani Timbre v3.0 TTS endpoint with the exact reply_text."""
    spoken = (text or "").strip()
    if not spoken:
        raise VoiceError("Nothing to speak.", status_code=400)

    if not config.GNANI_API_KEY:
        raise VoiceError("Voice playback is not configured (missing GNANI_API_KEY).", status_code=503)

    lang = normalize_tts_language(language)
    chosen_voice = (voice or config.GNANI_TTS_VOICE or "Shivani").strip()

    headers = {
        "Content-Type": "application/json",
        "X-API-Key-ID": config.GNANI_API_KEY,
    }
    body = {
        "text": spoken,
        "voice": chosen_voice,
        "model": TTS_MODEL,
        "language": lang,
        "audio_config": {
            "container": "mp3",
            "sample_rate": 24000,
            "bitrate": "128k",
        },
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        for attempt in range(3):
            await _pace_gnani_tts()
            try:
                resp = await client.post(TTS_URL, headers=headers, json=body)
            except httpx.TimeoutException:
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise VoiceError("Voice synthesis timed out. Please try again.", status_code=504)
            except httpx.HTTPError:
                if attempt < 2:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise VoiceError("Could not reach Gnani TTS service.", status_code=502)

            if resp.status_code == 429 and attempt < 2:
                backoff = 1.0 * (2 ** attempt)
                log.warning("Gnani TTS 429 RATE_LIMITED, retrying in %.1fs", backoff)
                await asyncio.sleep(backoff)
                continue
            if resp.status_code >= 400:
                log.warning("Gnani TTS returned status %s", resp.status_code)
                raise VoiceError(f"Gnani TTS failed (status {resp.status_code}).", status_code=502)

            content_type = resp.headers.get("content-type", "audio/mpeg").split(";")[0].strip()
            if not resp.content:
                raise VoiceError("Empty audio returned from Gnani TTS.", status_code=502)
            return resp.content, content_type or "audio/mpeg"


_TTS_LOCK = asyncio.Lock()
_LAST_TTS_TS = 0.0
_TTS_MIN_INTERVAL_S = 1.0  # Gnani REST/SSE limit: 1 req/s per API key


def looks_like_raw_json(text: str) -> bool:
    s = (text or "").strip()
    return s.startswith("{") or s.startswith("[")


def _sanitize_plain_reply(text: str) -> str:
    """Ensure plain text: no raw JSON/dicts, no markdown, arrows, or internal field names."""
    if looks_like_raw_json(text):
        return ""
    out = re.sub(r"```[\s\S]*?```", "", text or "")
    out = re.sub(r"[*_`#>~•]+", "", out)
    out = out.replace("→", " to ").replace("->", " to ")
    for field_name in (
        "prepaid_limit_multiplier",
        "pay_after_limit_multiplier",
        "prepaidlimitmultiplier",
        "pay_after_multiplier",
        "auto_rebook_allowed",
        "autorebookallowed",
    ):
        out = re.sub(rf"\b{field_name}\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+", " ", out).strip()
    if looks_like_raw_json(out):
        return ""
    return out


def enrich_with_city_names(data: Any) -> Any:
    """Recursively attach origin_city / destination_city alongside station/airport codes."""
    if isinstance(data, list):
        return [enrich_with_city_names(x) for x in data]
    if isinstance(data, dict):
        out = {k: enrich_with_city_names(v) for k, v in data.items()}
        if out.get("origin") and not out.get("origin_city"):
            c = _city_for_code(str(out["origin"]))
            if c:
                out["origin_city"] = c
        if out.get("destination") and not out.get("destination_city"):
            c = _city_for_code(str(out["destination"]))
            if c:
                out["destination_city"] = c
        return out
    return data


def _short_fixed_fallback(reply_language: str) -> str:
    lang = reply_language or "en-IN"
    if lang == "hi-IN":
        return "माफ़ कीजिए, अभी response नहीं बन पाया। Please फिर से try करें।"
    if lang == "hi-en":
        return "Sorry, abhi response nahi ban paya. Please phir se try karein."
    return "Sorry, I couldn't process that right now. Please try again."


def _sanitize_speech_text(text: str) -> str:
    """Clean text for TTS: strip markdown, booking IDs, URLs, arrows, and JSON."""
    out = _sanitize_plain_reply(text)
    if not out:
        return ""
    # Strip booking-like IDs such as (T1-FL), T1-FL, B-101, M001
    out = re.sub(r"\(\s*[A-Z]{1,3}\d+[-_][A-Z0-9]+\s*\)", "", out)
    out = re.sub(r"\b[A-Z]{1,3}\d+[-_][A-Z0-9]+\b", "", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


_STRUCTURED_KINDS = {
    "live_trains",
    "live_flights",
    "train_status",
    "bookings",
    "auto_rebook_limit",
    "budget",
    "decision",
    "settings",
}


def _na(val: Any) -> str:
    if val is None:
        return "Not available"
    s = str(val).strip()
    return s if s and s.upper() != "N/A" else "Not available"


def _fmt_inr(val: Any) -> str:
    if val is None or val == "":
        return "Not available"
    try:
        return f"₹{round(float(val)):,}"
    except (TypeError, ValueError):
        return _na(val)


def _cell(val: Any) -> str:
    """Escape pipes and newlines for Markdown table cells."""
    return _na(val).replace("|", "/").replace("\n", " ")


def build_structured_display_text(structured_data: dict, intro: str = "") -> str:
    """Build deterministic Markdown headings/tables/lists from structured_data."""
    if not isinstance(structured_data, dict):
        return intro.strip()
    data = enrich_with_city_names(structured_data)
    kind = data.get("kind")
    parts: list[str] = []
    if intro and intro.strip():
        parts.append(intro.strip())

    if kind == "live_trains":
        orig = data.get("origin_city") or data.get("origin") or "Origin"
        dest = data.get("destination_city") or data.get("destination") or "Destination"
        date_str = data.get("date") or ""
        heading = f"### Trains: {orig} to {dest}" + (f" ({date_str})" if date_str else "")
        trains = data.get("trains") or []
        has_status = any(t.get("running_status") for t in trains)
        headers = ["Train", "Number", "Source", "Destination", "Departure", "Arrival", "Duration", "Distance", "Date"]
        if has_status:
            headers.append("Running Status")
        rows = [
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join(["---"] * len(headers)) + " |",
        ]
        for t in trains:
            arr = _na(t.get("arrival_time"))
            day_s = (t.get("day_str") or "").strip()
            if arr != "Not available" and day_s:
                arr = f"{arr} {day_s}" if day_s.startswith("(") else f"{arr} ({day_s})"
            row = [
                _cell(t.get("name") or t.get("title")),
                _cell(t.get("train_number")),
                _cell(t.get("origin_city") or t.get("origin")),
                _cell(t.get("destination_city") or t.get("destination")),
                _cell(t.get("departure_time")),
                _cell(arr),
                _cell(t.get("duration")),
                _cell(t.get("distance_label")),
                _cell(date_str or t.get("date")),
            ]
            if has_status:
                row.append(_cell(t.get("running_status")))
            rows.append("| " + " | ".join(row) + " |")
        parts.append(heading + "\n\n" + "\n".join(rows))
        parts.append("*Note: Live fares and seat availability are not provided here; please check IRCTC.*")

    elif kind == "live_flights":
        orig = data.get("origin_city") or data.get("origin") or "Origin"
        dest = data.get("destination_city") or data.get("destination") or "Destination"
        date_str = data.get("date") or ""
        heading = f"### Flights: {orig} to {dest}" + (f" ({date_str})" if date_str else "")
        flights = data.get("flights") or []
        headers = ["Airline", "Flight", "Source", "Destination", "Departure", "Arrival", "Duration", "Stops", "Fare"]
        rows = [
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join(["---"] * len(headers)) + " |",
        ]
        for f in flights:
            row = [
                _cell(f.get("airline") or f.get("name")),
                _cell(f.get("flight_number") or f.get("id")),
                _cell(f.get("origin_city") or f.get("origin")),
                _cell(f.get("destination_city") or f.get("destination")),
                _cell(f.get("departure_time")),
                _cell(f.get("arrival_time")),
                _cell(f.get("duration")),
                _cell(f.get("stops_label")),
                _cell(_fmt_inr(f.get("price")) if f.get("price") is not None else None),
            ]
            rows.append("| " + " | ".join(row) + " |")
        parts.append(heading + "\n\n" + "\n".join(rows))

    elif kind == "train_status":
        num = _na(data.get("train_number"))
        name = _na(data.get("train_name"))
        delay_min = data.get("delay_min")
        delay_str = "On time" if delay_min == 0 else (f"{delay_min} min late" if delay_min is not None else "Not available")
        parts.append(
            f"### Train {num} ({name})\n\n"
            f"- **Running Status:** {_na(data.get('status'))}\n"
            f"- **Delay:** {delay_str}\n"
            f"- **Current Station:** {_na(data.get('current_station'))}"
        )

    elif kind == "bookings":
        trips = data.get("trips") or []
        all_rows = []
        for t in trips:
            t_title = _na(t.get("title"))
            for b in t.get("bookings") or []:
                route = (
                    f"{_na(b.get('origin_city') or b.get('origin'))} to {_na(b.get('destination_city') or b.get('destination'))}"
                    if b.get("origin") or b.get("destination")
                    else _na(b.get("hotel_area"))
                )
                all_rows.append([
                    _cell(t_title),
                    _cell((b.get("kind") or "").title()),
                    _cell(b.get("label")),
                    _cell(route),
                    _cell(b.get("payment_type")),
                    _cell(_fmt_inr(b.get("amount"))),
                    _cell(_fmt_inr(b.get("auto_rebook_limit_inr"))),
                ])
        if not all_rows:
            parts.append("### Your Active Bookings\n\nYou have no active bookings right now.")
        else:
            headers = ["Trip", "Type", "Booking", "Route / Area", "Payment", "Amount", "Auto-Rebook Limit"]
            rows = [
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join(["---"] * len(headers)) + " |",
            ] + ["| " + " | ".join(r) + " |" for r in all_rows]
            parts.append("### Your Active Bookings\n\n" + "\n".join(rows))

    elif kind == "auto_rebook_limit":
        allowed = "ON" if data.get("auto_rebook_allowed") else "OFF"
        level = _na(data.get("budget_level"))
        p_mult = data.get("prepaid_multiplier")
        pa_mult = data.get("pay_later_multiplier")
        summary = (
            f"### Auto-Rebook Limits\n\n"
            f"- **Auto-rebooking:** {allowed}\n"
            f"- **Budget profile:** {level} ({p_mult}x prepaid, {pa_mult}x pay-later)"
        )
        b_list = data.get("bookings") or []
        if b_list:
            headers = ["Booking", "Type", "Payment", "Paid", "Auto-Rebook Limit"]
            rows = [
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join(["---"] * len(headers)) + " |",
            ]
            for b in b_list:
                rows.append("| " + " | ".join([
                    _cell(b.get("label")),
                    _cell((b.get("kind") or "").title()),
                    _cell(b.get("payment")),
                    _cell(_fmt_inr(b.get("paid_amount_inr"))),
                    _cell(_fmt_inr(b.get("auto_rebook_limit_inr"))),
                ]) + " |")
            summary += "\n\n" + "\n".join(rows)
        parts.append(summary)

    elif kind == "budget":
        trips = data.get("trips") or []
        if not trips:
            parts.append("### Trip Budgets\n\nYou have no trips yet.")
        else:
            headers = ["Trip", "Committed", "Original Budget", "Remaining", "Trip Pool"]
            rows = [
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join(["---"] * len(headers)) + " |",
            ]
            for t in trips:
                rows.append("| " + " | ".join([
                    _cell(t.get("title")),
                    _cell(_fmt_inr(t.get("spent_inr"))),
                    _cell(_fmt_inr(t.get("envelope_inr"))),
                    _cell(_fmt_inr(t.get("remaining_inr"))),
                    _cell(_fmt_inr(t.get("pool_credit_inr"))),
                ]) + " |")
            parts.append("### Trip Budgets\n\n" + "\n".join(rows))

    elif kind == "decision":
        if not data.get("has_decision"):
            parts.append("### Latest Disruption Decision\n\nNothing has been disrupted yet, so there is no decision to explain.")
        else:
            parts.append(
                f"### Latest Disruption Decision\n\n"
                f"- **Selected option:** {_na(data.get('chosen_label'))}\n"
                f"- **Category:** {_na(data.get('decision_kind'))}\n"
                f"- **Amount:** {_fmt_inr(data.get('chosen_amount_inr'))}\n"
                f"- **Reasoning:** {_na(data.get('reasoning'))}"
            )

    elif kind == "settings":
        parts.append(
            f"### Preferences\n\n"
            f"- **Auto-rebook:** {'ON' if data.get('auto_rebook') else 'OFF'}\n"
            f"- **Budget comfort:** {_na(data.get('budget_level'))}\n"
            f"- **Alert channel:** {_na(data.get('alert_channel'))}"
        )

    return "\n\n".join(p for p in parts if p).strip()


def build_structured_speech_fallback(
    structured_data: dict,
    reply_language: str,
    fallback_text: str = "",
) -> str:
    """Deterministic 2-4 sentence conversational speech_text fallback when Gemini is offline."""
    lang = reply_language or "en-IN"
    data = enrich_with_city_names(structured_data or {})
    kind = data.get("kind")

    if kind == "live_trains":
        trains = data.get("trains") or []
        total = data.get("total_count") or len(trains)
        orig = data.get("origin_city") or data.get("origin") or "origin"
        dest = data.get("destination_city") or data.get("destination") or "destination"
        top = trains[:3]
        bits = [
            f"{t.get('name', 'Train')} departing at {t.get('departure_time', 'unknown time')} and arriving at {t.get('arrival_time', 'unknown time')}"
            for t in top
        ]
        more_en = " The other options are on your screen." if total > len(top) else ""
        more_hi = " बाकी options आपकी screen पर हैं।" if total > len(top) else ""
        more_hn = " Baaki options aapki screen par hain." if total > len(top) else ""
        if lang == "hi-IN":
            return _sanitize_speech_text(f"{orig} से {dest} के लिए earliest departure के हिसाब से top {len(top)} trains हैं: {', '.join(bits)}।{more_hi}")
        if lang == "hi-en":
            return _sanitize_speech_text(f"{orig} se {dest} ke liye earliest departure ke hisaab se top {len(top)} trains hain: {', '.join(bits)}.{more_hn}")
        return _sanitize_speech_text(f"Sorted by earliest departure, here are the top {len(top)} trains from {orig} to {dest}: {'; '.join(bits)}.{more_en}")

    if kind == "live_flights":
        flights = data.get("flights") or []
        total = data.get("total_count") or len(flights)
        orig = data.get("origin_city") or data.get("origin") or "origin"
        dest = data.get("destination_city") or data.get("destination") or "destination"
        top = flights[:3]
        bits = []
        for f in top:
            price = f" for {_fmt_inr(f.get('price'))}" if f.get("price") is not None else ""
            bits.append(f"{f.get('airline', 'Flight')} departing at {f.get('departure_time', 'unknown time')}{price}")
        more_en = " The other options are on your screen." if total > len(top) else ""
        more_hi = " बाकी options आपकी screen पर हैं।" if total > len(top) else ""
        more_hn = " Baaki options aapki screen par hain." if total > len(top) else ""
        if lang == "hi-IN":
            return _sanitize_speech_text(f"{orig} से {dest} के लिए best fare के हिसाब से top {len(top)} flights हैं: {', '.join(bits)}।{more_hi}")
        if lang == "hi-en":
            return _sanitize_speech_text(f"{orig} se {dest} ke liye best fare ke hisaab se top {len(top)} flights hain: {', '.join(bits)}.{more_hn}")
        return _sanitize_speech_text(f"Sorted by best fare, here are the top {len(top)} flights from {orig} to {dest}: {'; '.join(bits)}.{more_en}")

    if kind == "train_status":
        num = data.get("train_number", "")
        name = data.get("train_name", f"Train {num}")
        delay_min = data.get("delay_min", 0)
        station = data.get("current_station", "in transit")
        if lang == "hi-IN":
            d_txt = "time पर चल रही है" if delay_min == 0 else f"{delay_min} minutes delay से चल रही है"
            return _sanitize_speech_text(f"Train {num} {name} अभी {d_txt} और {station} के पास है।")
        if lang == "hi-en":
            d_txt = "time par chal rahi hai" if delay_min == 0 else f"{delay_min} minutes delay se chal rahi hai"
            return _sanitize_speech_text(f"Train {num} {name} abhi {d_txt} aur {station} ke paas hai.")
        d_txt = "running on time" if delay_min == 0 else f"running {delay_min} minutes late"
        return _sanitize_speech_text(f"Train {num} {name} is {d_txt} and is currently near {station}.")

    if kind == "bookings":
        return build_bookings_speech_text(
            data.get("trips") or [],
            reply_language=lang,
            include_cost=bool(data.get("include_cost")),
        )

    cleaned = _sanitize_speech_text(fallback_text)
    return cleaned or _short_fixed_fallback(lang)


def _dual_writer_system_prompt(reply_language: str, has_structured_table: bool) -> str:
    lang_label = (
        "Hinglish (Hindi words written in Latin/English letters)"
        if reply_language == "hi-en"
        else SUPPORTED_LANGUAGES.get(reply_language, "English")
    )
    if has_structured_table:
        return (
            f"You are Waypoint, a helpful Indian travel concierge. Reply in {lang_label}.\n"
            "Return ONLY valid JSON with two string keys: \"intro\" and \"speech_text\".\n"
            "RULES for \"intro\" (shown above a detailed table on screen):\n"
            "- 1 short, clear sentence introducing the results below.\n"
            "RULES for \"speech_text\" (spoken aloud via TTS):\n"
            "- 2 to 4 short sentences in everyday conversational language (NOT formal Hindi).\n"
            "- Keep common travel words in English: train, flight, departure, arrival, delay, booking, station, ticket, cancel, refund.\n"
            "- NEVER use formal Hindi words like प्रस्थान, आगमन, रेलगाड़ी, or विलंब.\n"
            "- For lists: mention the top 2 to 3 results with exact times/amounts and say how they were chosen (e.g. earliest departure, lowest fare). "
            "Say the other options are on the screen ONLY if total_count > 3 or there are more than 3 items.\n"
            "- For single answers (0 or 1 item, or a single status/limit): state the answer directly, NEVER just say 'check your screen'.\n"
            "- Convert station/airport codes to city names. NO booking IDs (like T1-FL), NO markdown (*, **, #), NO JSON, NO arrows.\n"
            "- Use ONLY facts in the provided data. NEVER invent fares, seats, or times."
        )
    return (
        f"You are Waypoint, a helpful Indian travel concierge. Reply in {lang_label}.\n"
        "Return ONLY valid JSON with two string keys: \"display_text\" and \"speech_text\".\n"
        "RULES for \"display_text\" (shown on screen):\n"
        "- Clear, complete, professional answer using Markdown headings or lists where useful. Do not pad simple answers.\n"
        "- Use ONLY facts in the provided data. NEVER invent fares, seats, or times.\n"
        "RULES for \"speech_text\" (spoken aloud via TTS):\n"
        "- 2 to 4 short sentences in everyday conversational language (NOT formal Hindi).\n"
        "- Keep common travel words in English: train, flight, departure, arrival, delay, booking, station, ticket, cancel, refund.\n"
        "- State the actual answer directly; NEVER say 'check your screen'.\n"
        "- Convert station/airport codes to city names. NO booking IDs, NO markdown (*, **, #), NO JSON, NO arrows."
    )


def _parse_json_object(raw: str) -> dict | None:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", txt, re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _extract_lc_text(resp: Any) -> str:
    """Extract plain text from LangChain AIMessage/chunk, google.genai response, or content blocks."""
    if resp is None:
        return ""
    if isinstance(resp, str):
        return resp.strip()

    raw_content = getattr(resp, "content", None)
    if raw_content is None:
        # google.genai GenerateContentResponse or simple .text object
        txt = getattr(resp, "text", None)
        if isinstance(txt, str) and txt.strip():
            return txt.strip()
        candidates = getattr(resp, "candidates", None)
        if isinstance(candidates, list) and candidates:
            parts = getattr(getattr(candidates[0], "content", None), "parts", None)
            if isinstance(parts, list):
                raw_content = parts
    if raw_content is None:
        return ""
    if isinstance(raw_content, str):
        return raw_content.strip()
    if isinstance(raw_content, list):
        chunks: list[str] = []
        for p in raw_content:
            if isinstance(p, str):
                chunks.append(p)
            elif isinstance(p, dict):
                if p.get("type") in (None, "text"):
                    chunks.append(str(p.get("text") or ""))
            else:
                ptxt = getattr(p, "text", None)
                if isinstance(ptxt, str):
                    chunks.append(ptxt)
                elif isinstance(p, object):
                    chunks.append(str(p))
        return "".join(chunks).strip()
    return str(raw_content).strip()


def _is_short_plain_reply(text: str) -> bool:
    """True when an agent reply is already concise enough for TTS without an extra LLM call."""
    if not text or len(text) > 420:
        return False
    if "|" in text or "###" in text or "```" in text:
        return False
    sentences = [s for s in re.split(r"[.!?।]+", text.strip()) if s.strip()]
    return len(sentences) <= 4


async def write_dual_reply(
    user_message: str,
    reply_language: str,
    structured_data: dict | None,
    fallback_text: str = "",
    agent_display_text: str = "",
) -> tuple[str, str]:
    """Single Gemini call producing (display_text, speech_text) for any query type."""
    from app import llm_client

    sdata = structured_data or {}
    enriched = enrich_with_city_names(sdata)
    has_table = isinstance(enriched, dict) and enriched.get("kind") in _STRUCTURED_KINDS
    table_md = build_structured_display_text(enriched) if has_table else ""

    if agent_display_text:
        display_out = agent_display_text.strip()
        if looks_like_raw_json(display_out):
            fb = _short_fixed_fallback(reply_language)
            return fb, fb
        # Fast path: if agent already produced 1-4 concise sentences, skip extra LLM call
        if not config.GEMINI_API_KEY or _is_short_plain_reply(display_out):
            return display_out, _sanitize_speech_text(display_out) or _short_fixed_fallback(reply_language)
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            sys_p = (
                f"Summarize this travel assistant reply into 2-4 everyday spoken sentences in "
                f"{'Hinglish' if reply_language == 'hi-en' else SUPPORTED_LANGUAGES.get(reply_language, 'English')}. "
                "Keep train, flight, departure, delay, booking in English. Convert codes to city names. "
                "No booking IDs, no markdown, no JSON. State the answer directly."
            )
            msgs = [
                SystemMessage(content=sys_p),
                HumanMessage(content=f"User message: {user_message}\nReply: {display_out}"),
            ]
            resp = await llm_client.invoke_with_fallback(
                lambda m: llm_client.get_chat_llm(m).ainvoke(msgs),
                operation="agent_speech_summary",
            )
            sp = _sanitize_speech_text(_extract_lc_text(resp))
            return display_out, sp or _sanitize_speech_text(display_out) or _short_fixed_fallback(reply_language)
        except Exception as exc:
            log.warning("Agent speech summary failed, using sanitized fallback: %s", llm_client.sanitize_log_error(exc))
            return display_out, _sanitize_speech_text(display_out) or _short_fixed_fallback(reply_language)

    if not config.GEMINI_API_KEY:
        if has_table:
            sp = build_structured_speech_fallback(enriched, reply_language, fallback_text)
            return table_md, sp
        disp = (fallback_text or "").strip() or _short_fixed_fallback(reply_language)
        sp = _sanitize_speech_text(disp) or _short_fixed_fallback(reply_language)
        return disp, sp

    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        prompt = (
            f"User message: {user_message}\n"
            f"Data: {json.dumps(enriched, ensure_ascii=False, default=str)}"
        )
        msgs = [
            SystemMessage(content=_dual_writer_system_prompt(reply_language, has_table)),
            HumanMessage(content=prompt),
        ]
        resp = await llm_client.invoke_with_fallback(
            lambda m: llm_client.get_chat_llm(m).ainvoke(msgs),
            operation="dual_writer",
        )
        parsed = _parse_json_object(_extract_lc_text(resp))
        if parsed:
            sp = _sanitize_speech_text(str(parsed.get("speech_text") or ""))
            if has_table:
                intro = str(parsed.get("intro") or "").strip()
                disp = build_structured_display_text(enriched, intro=intro)
                return disp, sp or build_structured_speech_fallback(enriched, reply_language, fallback_text)
            disp = str(parsed.get("display_text") or "").strip() or (fallback_text or "").strip()
            return disp or _short_fixed_fallback(reply_language), sp or _sanitize_speech_text(disp) or _short_fixed_fallback(reply_language)
    except Exception as exc:
        log.warning("Dual Gemini writer failed, using deterministic fallback: %s", llm_client.sanitize_log_error(exc))

    if has_table:
        return table_md, build_structured_speech_fallback(enriched, reply_language, fallback_text)
    disp = (fallback_text or "").strip()
    if not disp or looks_like_raw_json(disp):
        disp = _short_fixed_fallback(reply_language)
    return disp, _sanitize_speech_text(disp) or _short_fixed_fallback(reply_language)


async def write_final_reply(
    user_message: str,
    reply_language: str,
    structured_data: dict,
    fallback_text: str = "",
) -> str:
    """Backwards-compatible wrapper returning speech_text."""
    _disp, speech = await write_dual_reply(
        user_message=user_message,
        reply_language=reply_language,
        structured_data=structured_data,
        fallback_text=fallback_text,
    )
    return speech


def _writer_system_prompt(reply_language: str) -> str:
    lang_label = (
        "Hinglish (Hindi words written in Latin/English letters)"
        if reply_language == "hi-en"
        else SUPPORTED_LANGUAGES.get(reply_language, "English")
    )
    return (
        f"You are Waypoint, a helpful Indian travel concierge. Reply in {lang_label}.\n"
        "Output 2 to 4 short everyday spoken sentences. Keep train, flight, departure, delay, booking in English.\n"
        "Convert station/airport codes to city names. No markdown, no booking IDs, no JSON. State the answer directly."
    )


async def stream_final_reply(
    user_message: str,
    reply_language: str,
    structured_data: dict,
    fallback_text: str = "",
):
    """Async generator yielding text chunks from Gemini (with fallback model and offline fallback)."""
    from app import llm_client

    enriched = enrich_with_city_names(structured_data or {})

    if not config.GEMINI_API_KEY:
        text = _sanitize_plain_reply(fallback_text) or _short_fixed_fallback(reply_language)
        yield text
        return

    from langchain_core.messages import HumanMessage, SystemMessage

    prompt = (
        f"User message: {user_message}\n"
        f"Structured data: {json.dumps(enriched, ensure_ascii=False, default=str)}"
    )
    msgs = [
        SystemMessage(content=_writer_system_prompt(reply_language)),
        HumanMessage(content=prompt),
    ]
    models = [config.GEMINI_MODEL]
    if config.GEMINI_FALLBACK_MODEL and config.GEMINI_FALLBACK_MODEL != config.GEMINI_MODEL:
        models.append(config.GEMINI_FALLBACK_MODEL)

    for idx, model_name in enumerate(models):
        emitted = False
        try:
            llm = llm_client.get_chat_llm(model_name)
            async for chunk in llm.astream(msgs):
                piece = _extract_lc_text(chunk)
                if piece:
                    emitted = True
                    yield piece
            if emitted:
                return
        except Exception as exc:
            log.warning(
                "Streaming Gemini writer failed (model=%s, fallback=%s): %s",
                model_name,
                idx > 0,
                llm_client.sanitize_log_error(exc),
            )
            if emitted or llm_client.is_permanent_auth_error(exc) or not llm_client.is_transient_gemini_error(exc):
                break

    yield _sanitize_plain_reply(fallback_text) or _short_fixed_fallback(reply_language)


async def _pace_gnani_tts() -> None:
    """Enforce Gnani's 1 req/s rate limit across concurrent TTS calls."""
    global _LAST_TTS_TS
    async with _TTS_LOCK:
        now = time.monotonic()
        wait = _TTS_MIN_INTERVAL_S - (now - _LAST_TTS_TS)
        if wait > 0:
            await asyncio.sleep(wait)
        _LAST_TTS_TS = time.monotonic()


async def stream_speech(
    text: str,
    language: Optional[str] = None,
    voice: Optional[str] = None,
):
    """Stream SSE audio chunks from Gnani Timbre v3.0 (/api/v1/tts/sse) with 429 backoff."""
    spoken = (text or "").strip()
    if not spoken:
        raise VoiceError("Nothing to speak.", status_code=400)

    if not config.GNANI_API_KEY:
        raise VoiceError("Voice playback is not configured (missing GNANI_API_KEY).", status_code=503)

    lang = normalize_tts_language(language)
    chosen_voice = (voice or config.GNANI_TTS_VOICE or "Shivani").strip()

    headers = {
        "Content-Type": "application/json",
        "X-API-Key-ID": config.GNANI_API_KEY,
    }
    body = {
        "text": spoken,
        "voice": chosen_voice,
        "model": TTS_MODEL,
        "language": lang,
        "audio_config": {
            "sample_rate": 24000,
            "container": "wav",
        },
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        for attempt in range(3):
            await _pace_gnani_tts()
            try:
                async with client.stream("POST", TTS_SSE_URL, headers=headers, json=body) as resp:
                    if resp.status_code == 429 and attempt < 2:
                        backoff = 1.0 * (2 ** attempt)
                        log.warning("Gnani TTS SSE 429 RATE_LIMITED, retrying in %.1fs", backoff)
                        await asyncio.sleep(backoff)
                        continue
                    if resp.status_code >= 400:
                        log.warning("Gnani TTS SSE returned status %s", resp.status_code)
                        yield f"event: error\ndata: {json.dumps({'message': f'Gnani TTS failed (status {resp.status_code}).'})}\n\n"
                        return
                    async for line in resp.aiter_lines():
                        if line == "":
                            yield "\n"
                        else:
                            yield line + "\n"
                    return
            except httpx.TimeoutException:
                yield f"event: error\ndata: {json.dumps({'message': 'Voice synthesis timed out. Please try again.'})}\n\n"
                return
            except httpx.HTTPError:
                yield f"event: error\ndata: {json.dumps({'message': 'Could not reach Gnani TTS streaming service.'})}\n\n"
                return
