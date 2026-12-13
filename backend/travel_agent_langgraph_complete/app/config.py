import os
from pathlib import Path
from dotenv import dotenv_values

_backend_env = dotenv_values(Path(__file__).resolve().parents[2] / ".env")
_local_env = {**_backend_env, **dotenv_values(Path(__file__).resolve().parents[1] / ".env")}

APP_ENV = (os.getenv("APP_ENV") or _local_env.get("APP_ENV") or "production").strip().lower() or "production"
IS_DEV = APP_ENV == "development"
IS_PROD = not IS_DEV
_raw_cors = os.getenv("CORS_ORIGINS") or _local_env.get("CORS_ORIGINS") or "http://localhost:5173,http://127.0.0.1:5173"
CORS_ORIGINS = [o.strip().rstrip("/") for o in _raw_cors.split(",") if o.strip() and o.strip() != "*"]

_langsmith_key = (os.getenv("LANGSMITH_API_KEY") or _local_env.get("LANGSMITH_API_KEY") or "").strip()
_langsmith_req = (os.getenv("LANGSMITH_TRACING") or _local_env.get("LANGSMITH_TRACING") or "false").strip().lower()
LANGSMITH_TRACING = _langsmith_req in ("true", "1", "yes") and bool(_langsmith_key)
os.environ["LANGSMITH_TRACING"] = "true" if LANGSMITH_TRACING else "false"
os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"]

_RAW_MODEL = os.getenv("MODEL_NAME") or os.getenv("GEMINI_MODEL") or _local_env.get("MODEL_NAME") or _local_env.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"
MODEL_NAME = "gemini-3.5-flash-lite" if _RAW_MODEL == "3.5-flash-lite" else _RAW_MODEL
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or _local_env.get("GOOGLE_API_KEY") or _local_env.get("GEMINI_API_KEY")
RAILRADAR_API_KEY = os.getenv("RAILRADAR_API_KEY") or _local_env.get("RAILRADAR_API_KEY") or ""
HASDATA_API_KEY = os.getenv("HASDATA_API_KEY") or _local_env.get("HASDATA_API_KEY") or ""
HOTEL_API_KEY = os.getenv("HOTEL_API_KEY") or _local_env.get("HOTEL_API_KEY") or ""
HOTEL_API_URL = os.getenv("HOTEL_API_URL") or _local_env.get("HOTEL_API_URL") or ""
BOOKING_API_URL = os.getenv("BOOKING_API_URL") or _local_env.get("BOOKING_API_URL") or ""
BOOKING_API_KEY = os.getenv("BOOKING_API_KEY") or _local_env.get("BOOKING_API_KEY") or ""
_configured_database_url = (
    os.getenv("TRAVEL_AGENT_DATABASE_URL")
    or os.getenv("LANGGRAPH_DATABASE_URL")
    or _local_env.get("TRAVEL_AGENT_DATABASE_URL")
    or _local_env.get("LANGGRAPH_DATABASE_URL")
)
if not _configured_database_url:
    for _generic_database_url in (
        os.getenv("DATABASE_URL", ""),
        _local_env.get("DATABASE_URL", ""),
    ):
        if _generic_database_url.startswith(("postgresql://", "postgres://")):
            _configured_database_url = _generic_database_url
            break
DATABASE_URL = _configured_database_url
