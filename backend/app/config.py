"""All settings come from environment variables (or a .env file).

Nothing here is required to run locally: with no .env the app uses SQLite and an
in-process event queue. Add the Azure values below to switch to the cloud services.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

# --- Environment ----------------------------------------------------------
APP_ENV = (os.getenv("APP_ENV") or "production").strip().lower() or "production"
IS_DEV = APP_ENV == "development"
IS_PROD = not IS_DEV
APP_BASE_URL = (os.getenv("APP_BASE_URL") or "http://localhost:5173").strip().rstrip("/") or "http://localhost:5173"

# --- Supabase Auth --------------------------------------------------------
SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
SUPABASE_JWT_SECRET = (os.getenv("SUPABASE_JWT_SECRET") or "").strip()
SUPABASE_JWT_AUD = (os.getenv("SUPABASE_JWT_AUD") or "authenticated").strip()
SUPABASE_ISSUER = f"{SUPABASE_URL}/auth/v1" if SUPABASE_URL else ""
SUPABASE_JWKS_URL = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json" if SUPABASE_URL else ""
USE_SUPABASE = bool(SUPABASE_URL or SUPABASE_JWT_SECRET)

# --- Database -------------------------------------------------------------
# Local default: SQLite file. For Azure SQL use (see azure/README.md):
#   mssql+pyodbc://USER:PASSWORD@SERVER.database.windows.net:1433/waypoint
#   ?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&TrustServerCertificate=no
_DEFAULT_DB = (Path(__file__).resolve().parents[1] / "waypoint.db").as_posix()
DATABASE_URL = os.getenv("DATABASE_URL") or f"sqlite:///{_DEFAULT_DB}"
TRAVEL_AGENT_DATABASE_URL = (
    os.getenv("TRAVEL_AGENT_DATABASE_URL")
    or os.getenv("LANGGRAPH_DATABASE_URL")
    or ""
)

# --- Azure Event Hubs (real-time bus) ------------------------------------
EVENTHUB_CONNECTION_STRING = os.getenv("EVENTHUB_CONNECTION_STRING", "")
EVENTHUB_NAME = os.getenv("EVENTHUB_NAME") or "disruptions"
EVENTHUB_CONSUMER_GROUP = os.getenv("EVENTHUB_CONSUMER_GROUP", "$Default")
USE_EVENTHUB = bool(EVENTHUB_CONNECTION_STRING)

# --- LLM & Live Providers -----------------------------------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
GOOGLE_API_KEY = GEMINI_API_KEY
_RAW_GEMINI_MODEL = os.getenv("GEMINI_MODEL") or os.getenv("MODEL_NAME") or "gemini-3.5-flash-lite"
if _RAW_GEMINI_MODEL == "3.5-flash-lite":
    _RAW_GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_MODEL = _RAW_GEMINI_MODEL
MODEL_NAME = GEMINI_MODEL
GEMINI_FALLBACK_MODEL = (os.getenv("GEMINI_FALLBACK_MODEL") or "gemini-2.5-flash-lite").strip()
GEMINI_TIMEOUT_S = float(os.getenv("GEMINI_TIMEOUT_S") or 10.0)
GEMINI_MAX_RETRIES = max(0, int(os.getenv("GEMINI_MAX_RETRIES") or 1))
CHAT_REQUEST_DEADLINE_S = float(os.getenv("CHAT_REQUEST_DEADLINE_S") or 35.0)

RAILRADAR_API_KEY = os.getenv("RAILRADAR_API_KEY", "")
HASDATA_API_KEY = os.getenv("HASDATA_API_KEY", "")
HASDATA_MAX_CONCURRENCY = max(1, int(os.getenv("HASDATA_MAX_CONCURRENCY") or 1))
HASDATA_TIMEOUT_S = float(os.getenv("HASDATA_TIMEOUT_S") or 25.0)
HASDATA_MAX_RETRIES = max(0, int(os.getenv("HASDATA_MAX_RETRIES") or 2))
FLIGHT_CACHE_TTL_S = max(10, int(os.getenv("FLIGHT_CACHE_TTL_S") or 180))
USE_LIVE_DATA = os.getenv("USE_LIVE_DATA", "false").lower() in ("true", "1", "yes")
GNANI_API_KEY = os.getenv("GNANI_API_KEY", "")
GNANI_TTS_VOICE = os.getenv("GNANI_TTS_VOICE", "Shivani")

# LangSmith tracing stays OFF by default unless both explicitly enabled and an API key is provided.
LANGSMITH_API_KEY = (os.getenv("LANGSMITH_API_KEY") or "").strip()
LANGSMITH_TRACING = (
    os.getenv("LANGSMITH_TRACING", "false").strip().lower() in ("true", "1", "yes")
    and bool(LANGSMITH_API_KEY)
)
os.environ["LANGSMITH_TRACING"] = "true" if LANGSMITH_TRACING else "false"
os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"]

# --- CORS (exact origins only, never '*') ---------------------------------
CORS_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")
    if o.strip() and o.strip() != "*"
]

# --- PayPal (Sandbox only) -----------------------------------------------
PAYPAL_CLIENT_ID = os.getenv("PAYPAL_CLIENT_ID", "")
PAYPAL_CLIENT_SECRET = os.getenv("PAYPAL_CLIENT_SECRET", "")
PAYPAL_BASE_URL = os.getenv("PAYPAL_BASE_URL") or "https://api-m.sandbox.paypal.com"
DEMO_INR_PER_USD = float(os.getenv("DEMO_INR_PER_USD") or 85)  # demo exchange rate only
USE_PAYPAL = bool(PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET)

# Safety: this project must never talk to the live PayPal API.
if "sandbox" not in PAYPAL_BASE_URL:
    raise RuntimeError("PAYPAL_BASE_URL must be the sandbox URL")