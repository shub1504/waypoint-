from contextlib import contextmanager
import re
from urllib.parse import quote, unquote

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import config
from app.models import Base

APP_TABLES = (
    "members",
    "trips",
    "bookings",
    "booking_history",
    "disruption_events",
    "decisions",
    "payments",
    "payment_refunds",
    "vault_tokens",
    "vault_setups",
    "chat_threads",
    "booking_backups",
)


def normalize_database_url(url: str) -> str:
    """Normalize Postgres connection URLs (e.g. Supabase) to use psycopg v3 + SSL."""
    u = (url or "").strip()
    if u.startswith("postgres://"):
        u = "postgresql+psycopg://" + u[len("postgres://"):]
    elif u.startswith("postgresql://"):
        u = "postgresql+psycopg://" + u[len("postgresql://"):]

    if u.startswith("postgresql+psycopg://"):
        # Safely URL-encode unencoded special characters (like '@') in the DB password.
        scheme, rest = u.split("://", 1)
        if "/" in rest:
            authority, tail = rest.split("/", 1)
            tail = "/" + tail
        else:
            authority, tail = rest, ""
        if "@" in authority:
            userinfo, hostport = authority.rsplit("@", 1)
            if ":" in userinfo:
                user, pwd = userinfo.split(":", 1)
                if re.search(r"[@#?/\s:]", pwd):
                    pwd = quote(unquote(pwd), safe="")
                    u = f"{scheme}://{user}:{pwd}@{hostport}{tail}"

    if u.startswith("postgresql+psycopg://") and "sslmode=" not in u:
        if "localhost" not in u and "127.0.0.1" not in u:
            sep = "&" if "?" in u else "?"
            u = f"{u}{sep}sslmode=require"
    return u


_DB_URL = normalize_database_url(config.DATABASE_URL)

_kwargs = {}
if _DB_URL.startswith("sqlite"):
    # FastAPI handles requests on several threads; SQLite needs this flag for that.
    _kwargs["connect_args"] = {"check_same_thread": False}
else:
    # Cloud Postgres / Azure SQL can drop idle connections; pre-ping re-opens them.
    _kwargs["pool_pre_ping"] = True

engine = create_engine(_DB_URL, **_kwargs)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def rls_statements() -> list[str]:
    """Return SQL statements enabling Row Level Security with no public access policies."""
    return [f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;' for table in APP_TABLES]


def ensure_postgres_rls(target_engine=None) -> None:
    """Enable RLS on every public Waypoint table when running on Postgres (e.g. Supabase).

    With RLS enabled and zero permissive policies for anon/authenticated roles,
    Supabase's public Data API cannot read or write any rows, while the backend
    Postgres role bypasses RLS as table owner.
    """
    eng = target_engine or engine
    if eng.dialect.name != "postgresql":
        return
    with eng.begin() as conn:
        for stmt in rls_statements():
            conn.execute(text(stmt))


def _ensure_member_auth_column(target_engine=None) -> None:
    eng = target_engine or engine
    with eng.begin() as conn:
        if eng.dialect.name == "sqlite":
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(members)")).fetchall()}
            if "auth_user_id" not in cols:
                conn.execute(text("ALTER TABLE members ADD COLUMN auth_user_id VARCHAR(64)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_members_auth_user_id ON members (auth_user_id)"))
        elif eng.dialect.name == "postgresql":
            conn.execute(text("ALTER TABLE members ADD COLUMN IF NOT EXISTS auth_user_id VARCHAR(64)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_members_auth_user_id ON members (auth_user_id)"))


def init_db(target_engine=None) -> None:
    eng = target_engine or engine
    Base.metadata.create_all(eng)
    _ensure_member_auth_column(eng)
    ensure_postgres_rls(eng)


@contextmanager
def session_scope():
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
