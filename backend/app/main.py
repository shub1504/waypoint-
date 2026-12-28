"""FastAPI app: REST for the React UI, a WebSocket for the live feed, and the bus consumer."""
import asyncio
from datetime import datetime
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select

from app import agent, auth, backups, cancel, chat, chat_agent, config, db as db_mod, explore, guardrail, journey, live_providers, payments, ratelimit, router, security, trips as trips_mod, voice
from app.bus import make_bus
from app.db import engine, init_db, session_scope
from app.models import Booking, BookingBackup, Decision, Member, Payment, Trip, VaultSetup
from app.paypal_client import PayPalError
from app.scenarios import SCENARIOS, build_booking_event, build_event
from app.seed import create_member, seed
try:
    from travel_agent_langgraph_complete.app.api import app as travel_agent_app
    from travel_agent_langgraph_complete.app.graph import shutdown as shutdown_travel_agent
    from travel_agent_langgraph_complete.app.graph import startup as startup_travel_agent
except Exception as exc:  # agent packages ya Postgres na ho toh bhi Waypoint chalti rahe
    travel_agent_app = None
    logging.getLogger("waypoint").warning("Travel agent disabled: %s", exc)
travel_agent_ready = False  # becomes True only if the travel agent really started (the UI reads this from /api/health)
log = logging.getLogger("waypoint")
logging.basicConfig(level=logging.INFO)


class Hub:
    """Fan-out of live messages, strictly scoped to each authenticated member."""

    def __init__(self) -> None:
        self.sockets: dict[WebSocket, str] = {}

    def add(self, ws: WebSocket, member_id: str) -> None:
        self.sockets[ws] = member_id

    def discard(self, ws: WebSocket) -> None:
        self.sockets.pop(ws, None)

    async def send_to_member(self, member_id: str | None, msg: dict) -> None:
        if not member_id:
            return
        dead = []
        for ws, owner in list(self.sockets.items()):
            if owner != member_id:
                continue
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.sockets.pop(ws, None)

    async def broadcast_dev(self, msg: dict) -> None:
        """Dev-only broadcast for reset/demo member addition."""
        if not config.IS_DEV:
            return
        dead = []
        for ws in list(self.sockets.keys()):
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.sockets.pop(ws, None)


hub = Hub()
bus = make_bus()


def _offer_for_decision(d: Decision, session) -> dict | None:
    if session is None:
        return None
    if d.status in ("NEEDS_APPROVAL", "FALLBACK_OPTIONS"):
        bak = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == d.booking_id))
        b = session.get(Booking, d.booking_id)
        return backups.backup_dict(bak, b, session=session)
    if d.status == "BOOKING_CANCELLED":
        bak = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == d.booking_id))
        b = session.get(Booking, d.booking_id)
        return backups.backup_dict(bak, b, session=session)
    if d.status == "TRIP_CANCELLED":
        items = json.loads(d.options_json) if d.options_json else []
        ids = [i.get("booking_id") for i in items if i.get("booking_id")]
        if not ids:
            return None
        cancelled = list(session.scalars(select(Booking).where(Booking.id.in_(ids))).all())
        main_leg = backups.main_leg_booking(cancelled)
        if main_leg is None:
            return None
        bak = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == main_leg.id))
        return backups.backup_dict(bak, main_leg, session=session)
    return None


def decision_dict(d: Decision, session=None) -> dict:
    out = dict(
        id=d.id, event_id=d.event_id, member_id=d.member_id, trip_id=d.trip_id, booking_id=d.booking_id,
        event_type=d.event_type, status=d.status, kind=d.kind, payment_type=d.payment_type,
        original_amount=d.original_amount, ceiling=d.ceiling, pool_credit_used=d.pool_credit_used,
        chosen_amount=d.chosen_amount, chosen_label=d.chosen_label,
        options=json.loads(d.options_json) if d.options_json else [],
        reasoning=d.reasoning, notification=d.notification, channel=d.channel,
        latency_ms=d.latency_ms, created_at=d.created_at.isoformat() + "Z",
        resolved_at=d.resolved_at.isoformat() + "Z" if d.resolved_at else None,
    )
    offer = _offer_for_decision(d, session)
    if offer is not None:
        out["rebook_offer"] = offer
    return out


async def on_event(payload: dict) -> None:
    """Called for every event that comes off the bus (runs without a browser session)."""
    log.info("Event received: %s (%s)", payload.get("event_id"), payload.get("type"))
    target_mid = payload.get("member_id")
    if target_mid:
        await hub.send_to_member(target_mid, {"type": "event", "data": payload})

    def work():
        with session_scope() as s:
            d = agent.handle_event(s, payload)
            return decision_dict(d, s) if d else None

    try:
        out = await asyncio.to_thread(work)
    except Exception:
        log.exception("Handling event %s failed", payload.get("event_id"))
        return
    if not out:
        log.info("Event %s produced no decision", payload.get("event_id"))
        return
    await hub.send_to_member(out.get("member_id"), {"type": "decision", "data": out})
    await hub.send_to_member(out.get("member_id"), {"type": "trips_changed"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    global travel_agent_ready
    init_db()
    if config.IS_DEV:
        with session_scope() as s:
            if seed(s):
                log.info("Seeded demo data")
    agent_up = False
    if travel_agent_app is not None:
        try:
            await startup_travel_agent()
            agent_up = True
            travel_agent_ready = True
        except Exception as exc:  # jaise Postgres chal nahi raha
            log.warning("Travel agent startup failed, continuing without it: %s", exc)
    task = asyncio.create_task(bus.consume(on_event))
    log.info("Event bus: %s | DB: %s", bus.name, engine.dialect.name)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if agent_up:
            await shutdown_travel_agent()
        await bus.close()


FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def _resolve_spa_file(raw_path: str) -> Path | None:
    clean = (raw_path or "").lstrip("/")
    if (
        clean == "api"
        or clean.startswith("api/")
        or clean == "ws"
        or clean in ("docs", "redoc", "openapi.json", "docs/oauth2-redirect")
        or "\x00" in clean
        or "\\" in clean
        or clean.endswith(".map")
    ):
        return None
    parts = [p for p in clean.split("/") if p]
    if any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    if not FRONTEND_DIST.is_dir():
        return None
    dist_root = FRONTEND_DIST.resolve()
    if parts:
        candidate = (dist_root / Path(*parts)).resolve()
        if not candidate.is_relative_to(dist_root):
            return None
        if candidate.is_file():
            return candidate
        if "." in parts[-1]:
            return None
    index_file = dist_root / "index.html"
    return index_file if index_file.is_file() else None


class SPAStaticMiddleware(BaseHTTPMiddleware):
    """Serve built React assets and SPA routes on same origin without shadowing API 404/405 behavior."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if response.status_code == 404 and request.method in ("GET", "HEAD"):
            target = _resolve_spa_file(request.url.path)
            if target is not None:
                return FileResponse(target)
        return response


app = FastAPI(
    title="Waypoint - Disruption Concierge",
    lifespan=lifespan,
    docs_url="/docs" if config.IS_DEV else None,
    redoc_url="/redoc" if config.IS_DEV else None,
    openapi_url="/openapi.json" if config.IS_DEV else None,
    dependencies=[Depends(auth.enforce_api_auth)],
)
app.add_middleware(SPAStaticMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Dev-Member-Id"],
)
app.add_middleware(security.SecurityHeadersMiddleware)
security.install_generic_error_handler(app)
if travel_agent_app is not None:
    app.mount("/api/travel-agent", travel_agent_app)


def _combined_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    travel_schema = travel_agent_app.openapi() if travel_agent_app is not None else {}
    for path, path_schema in travel_schema.get("paths", {}).items():
        schema["paths"][f"/api/travel-agent{path}"] = path_schema
    components = schema.setdefault("components", {})
    for component_type, values in travel_schema.get("components", {}).items():
        components.setdefault(component_type, {}).update(values)
    app.openapi_schema = schema
    return schema


if config.IS_DEV:
    app.openapi = _combined_openapi


@app.get("/api/auth/config", dependencies=[Depends(ratelimit.rate_limit("auth_config", 60, 60))])
def auth_config():
    return {
        "dev_mode": config.IS_DEV,
        "supabase_configured": config.USE_SUPABASE,
    }


@app.get("/api/auth/me", dependencies=[Depends(ratelimit.rate_limit("auth_me", 30, 60))])
def auth_me(
    request: Request,
    current_mid: str = Depends(auth.current_member_id),
):
    with session_scope() as s:
        m = auth.require_owned(s, Member, current_mid, current_mid)
        out = member_dict(m)
        out["is_new"] = bool(getattr(request.state, "auth_created", False))
        out["dev_mode"] = config.IS_DEV
        return out


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/system/status")
def system_status(current_mid: str = Depends(auth.current_member_id)):
    ta_status = False
    if travel_agent_ready:
        try:
            from travel_agent_langgraph_complete.app import graph as tagraph
            ta_status = bool(tagraph.checkpointer_mode or True)
        except Exception:
            ta_status = True
    out = {
        "chat": "adk" if chat_agent.available() else "rules",
        "travel_agent": ta_status,
    }
    if config.IS_DEV:
        out["bus"] = bus.name
        out["db"] = engine.dialect.name
    return out


@app.get("/api/rules")
def rules():
    """The guardrail multipliers, so the UI never hard-codes numbers that could drift."""
    return dict(prepaid=guardrail.PREPAID_MULT, pay_after=guardrail.PAY_AFTER_MULT, trip_cap=guardrail.TRIP_CAP_MULT)


if config.IS_DEV:
    @app.get("/api/scenarios")
    def scenarios():
        return [{"id": k, "title": v["title"], "slide": v["slide"], "member": v["member"]} for k, v in SCENARIOS.items()]


@app.get("/api/trips")
def trips(current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        out = []
        for t in s.scalars(select(Trip).where(Trip.member_id == current_mid)).all():
            m = s.get(Member, t.member_id)
            bks = s.scalars(select(Booking).where(Booking.trip_id == t.id).order_by(Booking.created_at)).all()
            active = [b for b in bks if b.status == "ACTIVE"]
            out.append(dict(
                id=t.id, title=t.title, purpose=t.purpose_place, envelope=t.envelope, pool_credit=t.pool_credit,
                spent=sum(b.amount for b in active),
                member=dict(id=m.id, name=m.name, budget_level=m.budget_level, channel=m.alert_channel,
                            consent_autorebook=m.consent_autorebook),
                bookings=[explore.with_limit(explore.booking_dict(b), b, t, m) for b in bks],
            ))
        return out


class TransportIn(BaseModel):
    kind: str = Field(pattern="^(FLIGHT|TRAIN|BUS)$")
    origin: str = Field(min_length=1, max_length=60)
    destination: str = Field(min_length=1, max_length=60)
    name: str = Field(default="", max_length=120)
    price: float = Field(gt=0, le=10_000_000)


class HotelIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    area: str = Field(default="", max_length=60)
    distance_km: float = Field(default=1.0, ge=0, le=500)
    nights: int = Field(default=1, ge=1, le=60)
    price_per_night: float = Field(gt=0, le=1_000_000)


class TripIn(BaseModel):
    member_id: str | None = Field(default=None, max_length=20)
    title: str = Field(default="", max_length=120)
    destination: str = Field(min_length=1, max_length=60)
    purpose_type: str = Field(pattern="^(temple|business|monument|leisure)$")
    purpose_place: str = Field(default="", max_length=80)
    transports: list[TransportIn] = Field(default_factory=list, max_length=20)
    hotels: list[HotelIn] = Field(default_factory=list, max_length=10)


@app.post("/api/trips", dependencies=[Depends(ratelimit.rate_limit("trips_create", 10, 60))])
async def add_trip(body: TripIn, current_mid: str = Depends(auth.current_member_id)):
    try:
        with session_scope() as s:
            if body.member_id is not None:
                auth.require_owned(s, Member, body.member_id, current_mid)
            t = trips_mod.create_trip(s, current_mid, body.model_dump())
            out = dict(id=t.id, title=t.title, envelope=t.envelope)
    except ValueError as e:
        raise HTTPException(400, str(e))
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


# ------------------------------------------------------------------ start a journey
STATION_CODE_RE = re.compile(r"^[A-Z]{2,5}$")


class JourneyBookIn(BaseModel):
    member_id: str | None = Field(default=None, max_length=20)
    train_no: str = Field(min_length=1, max_length=20)
    cls: str = Field(min_length=1, max_length=10)
    date: str = Field(min_length=8, max_length=20)
    from_station: str = Field(alias="from", min_length=2, max_length=10)
    to_station: str = Field(alias="to", min_length=2, max_length=10)
    budget: float = Field(gt=0, le=1_000_000)
    confirm_over_budget: bool = False

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


@app.get("/api/journey/stations")
def journey_stations(mode: str = Query("train", max_length=16)):
    if mode == "flight":
        return [{"code": code, "name": name} for code, name in sorted(journey.AIRPORT_NAMES.items(), key=lambda x: x[1])]
    return [{"code": code, "name": name} for code, name in sorted(journey.STATION_NAMES.items(), key=lambda x: x[1])]


@app.get("/api/journey/airports")
def journey_airports():
    return [{"code": code, "name": name} for code, name in sorted(journey.AIRPORT_NAMES.items(), key=lambda x: x[1])]


@app.get("/api/journey/search", dependencies=[Depends(ratelimit.rate_limit("journey_search", 30, 60))])
def search_journey(
    from_station: str = Query(..., alias="from", min_length=2, max_length=10),
    to_station: str = Query(..., alias="to", min_length=2, max_length=10),
    date: str = Query(..., min_length=8, max_length=20),
    budget: float = Query(..., gt=0, le=1_000_000),
    mode: str = Query("train", max_length=16),
    limit: int = Query(10, ge=1, le=50),
):
    orig = from_station.strip().upper()
    dest = to_station.strip().upper()
    date_str = date.strip()

    if not STATION_CODE_RE.match(orig) or not STATION_CODE_RE.match(dest):
        raise HTTPException(400, "Station codes must be 2 to 5 letters (e.g. NDLS, UJN)")
    if orig == dest:
        raise HTTPException(400, "Origin and destination stations cannot be the same")
    if budget <= 0:
        raise HTTPException(400, "Budget must be greater than zero")

    try:
        journey_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format. Expected YYYY-MM-DD")

    if journey_date < datetime.now().date():
        raise HTTPException(400, "Journey date must be today or later")

    return journey.search_journey(orig, dest, date_str, budget, mode=mode, limit=limit)


@app.post("/api/journey/book", dependencies=[Depends(ratelimit.rate_limit("journey_book", 10, 60))])
async def book_journey(body: JourneyBookIn, current_mid: str = Depends(auth.current_member_id)):
    if body.member_id is not None:
        with session_scope() as s:
            auth.require_owned(s, Member, body.member_id, current_mid)

    orig = body.from_station.strip().upper()
    dest = body.to_station.strip().upper()
    date_str = body.date.strip()
    train_no = str(body.train_no).strip()
    cls_name = body.cls.strip().upper()

    if not STATION_CODE_RE.match(orig) or not STATION_CODE_RE.match(dest):
        raise HTTPException(400, "Station codes must be 2 to 5 letters (e.g. NDLS, UJN)")
    if orig == dest:
        raise HTTPException(400, "Origin and destination stations cannot be the same")

    try:
        journey_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format. Expected YYYY-MM-DD")

    if journey_date < datetime.now().date():
        raise HTTPException(400, "Journey date must be today or later")

    if cls_name not in journey.CLASSES:
        raise HTTPException(400, f"Invalid class '{cls_name}'. Must be one of: {', '.join(journey.CLASSES)}")

    # Verification: recompute fare on the server; NEVER trust client-sent fare
    trains_for_booking = journey.get_trains_for_booking(orig, dest, date_str)
    matched_train = next((t for t in trains_for_booking if t["train_no"] == train_no), None)
    if matched_train is None:
        raise HTTPException(400, f"Train {train_no} not found for route {orig} to {dest} on {date_str}")

    matched_cls = next((c for c in matched_train["classes"] if c["cls"].upper() == cls_name), None)
    if matched_cls is None:
        raise HTTPException(400, f"Class {cls_name} not available on train {train_no}")

    # Waitlisted (WL) classes cannot be booked
    if matched_cls["availability"].startswith("WL") or not matched_cls.get("available", True):
        raise HTTPException(400, f"Waitlisted (WL) classes cannot be booked ({matched_cls['availability']})")

    fare = float(matched_cls["fare"])

    # Over-budget check: require explicit confirmation
    if fare > body.budget and not body.confirm_over_budget:
        raise HTTPException(409, "This fare is over your budget. Please confirm to continue.")

    orig_name = journey.STATION_NAMES.get(orig, orig)
    dest_name = journey.STATION_NAMES.get(dest, dest)
    trip_title = f"{orig_name} to {dest_name} on {date_str}"
    booking_name = f"{matched_train['name']} ({cls_name}) {date_str}"
    expected_label = f"{booking_name} {trips_mod._place(orig)}\u2192{trips_mod._place(dest)}"

    try:
        with session_scope() as s:
            if body.member_id is not None:
                auth.require_owned(s, Member, body.member_id, current_mid)
            member = auth.require_owned(s, Member, current_mid, current_mid)

            # Check saved PayPal before creating any record
            if not payments.has_saved_paypal(s, member.id):
                raise HTTPException(400, "Member has not saved PayPal")

            # Duplicate guard: return 409 if active booking with same label already exists
            existing = s.scalar(
                select(Booking.id)
                .join(Trip, Trip.id == Booking.trip_id)
                .where(
                    Trip.member_id == member.id,
                    Booking.kind == "TRAIN",
                    Booking.status == "ACTIVE",
                    Booking.label == expected_label,
                )
            )
            if existing:
                raise HTTPException(409, "You already booked this train")

            trip_data = {
                "destination": dest,
                "title": trip_title,
                "purpose_type": "leisure",
                "purpose_place": dest_name,
                "transports": [
                    {
                        "kind": "TRAIN",
                        "origin": orig,
                        "destination": dest,
                        "name": booking_name,
                        "price": fare,
                    }
                ],
                "hotels": [],
            }

            trip = trips_mod.create_trip(s, member.id, trip_data)
            booking = s.scalar(select(Booking).where(Booking.trip_id == trip.id, Booking.status == "ACTIVE"))
            if booking is None:
                raise HTTPException(500, "Failed to create booking")

            # Charge saved PayPal; roll back on failure so no orphaned records exist
            try:
                payment = payments.charge_saved(s, booking.id)
            except PayPalError as e:
                log.warning("PayPal charge for journey booking %s failed: %s", booking.id, e)
                s.rollback()
                raise HTTPException(400, "The PayPal payment could not be completed, so nothing was changed")

            out = {
                "ok": True,
                "trip_id": trip.id,
                "booking_id": booking.id,
                "amount": booking.amount,
                "payment_id": payment.id,
                "payment_status": payment.status,
                "label": booking.label,
            }
    except ValueError as e:
        raise HTTPException(400, str(e))

    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


class FlightBookIn(BaseModel):
    member_id: str | None = Field(default=None, max_length=20)
    flight_no: str = Field(min_length=1, max_length=30)
    date: str = Field(min_length=8, max_length=20)
    from_station: str = Field(alias="from", min_length=2, max_length=10)
    to_station: str = Field(alias="to", min_length=2, max_length=10)
    budget: float = Field(gt=0, le=1_000_000)
    confirm_over_budget: bool = False

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


@app.post("/api/journey/book-flight", dependencies=[Depends(ratelimit.rate_limit("journey_book", 10, 60))])
async def book_flight_journey(body: FlightBookIn, current_mid: str = Depends(auth.current_member_id)):
    if body.member_id is not None:
        with session_scope() as s:
            auth.require_owned(s, Member, body.member_id, current_mid)

    orig = body.from_station.strip().upper()
    dest = body.to_station.strip().upper()
    date_str = body.date.strip()
    flight_no = str(body.flight_no).strip()

    if not STATION_CODE_RE.match(orig) or not STATION_CODE_RE.match(dest):
        raise HTTPException(400, "Airport codes must be 2 to 5 letters (e.g. DEL, BOM)")
    if orig == dest:
        raise HTTPException(400, "Origin and destination airports cannot be the same")

    try:
        journey_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "Invalid date format. Expected YYYY-MM-DD")

    if journey_date < datetime.now().date():
        raise HTTPException(400, "Journey date must be today or later")

    # Verification: recompute fare on the server; NEVER trust client-sent fare
    flights_for_booking = journey.get_flights_for_booking(orig, dest, date_str)
    matched = next((f for f in flights_for_booking if str(f.get("flight_no", "")).strip() == flight_no), None)
    if matched is None:
        raise HTTPException(400, f"Flight {flight_no} not found for route {orig} to {dest} on {date_str}")

    fare = float(matched["fare"])
    if fare > body.budget and not body.confirm_over_budget:
        raise HTTPException(409, "This fare is over your budget. Please confirm to continue.")

    orig_name = journey.AIRPORT_NAMES.get(orig, orig)
    dest_name = journey.AIRPORT_NAMES.get(dest, dest)
    trip_title = f"{orig_name} to {dest_name} on {date_str}"
    flight_name = matched.get("name") or f"Flight {flight_no}"
    booking_name = f"{flight_name} {date_str}"
    expected_label = f"{booking_name} {trips_mod._place(orig)}\u2192{trips_mod._place(dest)}"

    try:
        with session_scope() as s:
            if body.member_id is not None:
                auth.require_owned(s, Member, body.member_id, current_mid)
            member = auth.require_owned(s, Member, current_mid, current_mid)

            if not payments.has_saved_paypal(s, member.id):
                raise HTTPException(400, "Member has not saved PayPal")

            existing = s.scalar(
                select(Booking.id)
                .join(Trip, Trip.id == Booking.trip_id)
                .where(
                    Trip.member_id == member.id,
                    Booking.kind == "FLIGHT",
                    Booking.status == "ACTIVE",
                    Booking.label == expected_label,
                )
            )
            if existing:
                raise HTTPException(409, "You already booked this flight")

            trip_data = {
                "destination": dest,
                "title": trip_title,
                "purpose_type": "leisure",
                "purpose_place": dest_name,
                "transports": [
                    {
                        "kind": "FLIGHT",
                        "origin": orig,
                        "destination": dest,
                        "name": booking_name,
                        "price": fare,
                    }
                ],
                "hotels": [],
            }

            trip = trips_mod.create_trip(s, member.id, trip_data)
            booking = s.scalar(select(Booking).where(Booking.trip_id == trip.id, Booking.status == "ACTIVE"))
            if booking is None:
                raise HTTPException(500, "Failed to create booking")

            try:
                payment = payments.charge_saved(s, booking.id)
                if payment.status != "CAPTURED":
                    raise PayPalError(f"Unexpected payment status: {payment.status}")
            except PayPalError as e:
                log.warning("PayPal charge for flight booking %s failed: %s", booking.id, e)
                s.rollback()
                raise HTTPException(400, "The PayPal payment could not be completed, so nothing was changed")

            out = {
                "ok": True,
                "trip_id": trip.id,
                "booking_id": booking.id,
                "amount": booking.amount,
                "payment_id": payment.id,
                "payment_status": payment.status,
                "label": booking.label,
            }
    except ValueError as e:
        raise HTTPException(400, str(e))

    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


class CancelIn(BaseModel):
    trip_id: str = Field(min_length=1, max_length=30)
    booking_id: str | None = Field(default=None, max_length=30)  # None = the whole trip
    reason: str = Field(min_length=1, max_length=40)
    note: str = Field(default="", max_length=200)


@app.get("/api/cancel/reasons")
def cancel_reasons():
    return [dict(id=k, **v) for k, v in cancel.REASONS.items()]


@app.post("/api/cancel/preview")
def cancel_preview(body: CancelIn, current_mid: str = Depends(auth.current_member_id)):
    try:
        with session_scope() as s:
            auth.require_owned(s, Trip, body.trip_id, current_mid)
            if body.booking_id:
                b = auth.require_owned(s, Booking, body.booking_id, current_mid)
                if b.trip_id != body.trip_id:
                    raise HTTPException(404, "Unknown booking")
            return cancel.plan(s, body.trip_id, body.booking_id, body.reason, body.note)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/cancel")
async def cancel_now(body: CancelIn, current_mid: str = Depends(auth.current_member_id)):
    try:
        with session_scope() as s:
            auth.require_owned(s, Trip, body.trip_id, current_mid)
            if body.booking_id:
                b = auth.require_owned(s, Booking, body.booking_id, current_mid)
                if b.trip_id != body.trip_id:
                    raise HTTPException(404, "Unknown booking")
            d = cancel.apply(s, body.trip_id, body.booking_id, body.reason, body.note)
            out = decision_dict(d, s)
    except (ValueError, IndexError) as e:
        raise HTTPException(400, str(e))
    await hub.send_to_member(current_mid, {"type": "decision", "data": out})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


@app.get("/api/decisions")
def decisions(current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        rows = s.scalars(
            select(Decision).where(Decision.member_id == current_mid).order_by(Decision.id.desc()).limit(50)
        ).all()
        return [decision_dict(d, s) for d in rows]


@app.get("/api/bookings/{booking_id}/rebook-offer", dependencies=[Depends(ratelimit.rate_limit("rebook_offer_read", 30, 60))])
def get_rebook_offer(booking_id: str, current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        b = auth.require_owned(s, Booking, booking_id, current_mid)
        if b.status not in ("CANCELLED", "ACTIVE"):
            raise HTTPException(400, "This booking has already been replaced")
        repl = s.scalar(select(Booking.id).where(Booking.replaces_id == b.id, Booking.status == "ACTIVE"))
        if repl:
            raise HTTPException(400, "This booking has already been rebooked")
        bak = backups.get_or_refresh_offer(s, b.id, force_refresh=True)
        out = backups.backup_dict(bak, b)
        if out is None:
            raise HTTPException(404, "No rebooking offer available")
        out["paypal_saved"] = payments.has_saved_paypal(s, current_mid)
        out["paypal_configured"] = bool(config.USE_PAYPAL)
        out["manual_old_booking"] = bool(
            b.payment_type == "PREPAID"
            and s.scalar(select(Payment.id).where(Payment.booking_id == b.id)) is None
        )
        return out


@app.post("/api/bookings/{booking_id}/rebook-offer/accept", dependencies=[Depends(ratelimit.rate_limit("rebook_offer_act", 20, 60))])
async def accept_rebook_offer(booking_id: str, current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        auth.require_owned(s, Booking, booking_id, current_mid)
    try:
        result, dec_id = backups.accept_offer(db_mod.SessionLocal, booking_id, current_mid)
    except backups.OfferConflictError as e:
        if e.offer_dict is not None:
            return JSONResponse(status_code=409, content={"detail": str(e), "offer": e.offer_dict})
        raise HTTPException(409, str(e))
    except backups.OfferAcceptError as e:
        raise HTTPException(400, str(e))

    with session_scope() as s:
        dec = s.get(Decision, dec_id)
        dec_out = decision_dict(dec, s) if dec else None
    if dec_out is not None:
        await hub.send_to_member(current_mid, {"type": "decision", "data": dec_out})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return result


@app.post("/api/bookings/{booking_id}/rebook-offer/decline", dependencies=[Depends(ratelimit.rate_limit("rebook_offer_act", 20, 60))])
async def decline_rebook_offer(booking_id: str, current_mid: str = Depends(auth.current_member_id)):
    updated_decision = None
    with session_scope() as s:
        b = auth.require_owned(s, Booking, booking_id, current_mid)
        bak = backups.decline_offer(s, b.id)
        if bak and bak.decision_id:
            dec = s.get(Decision, bak.decision_id)
            if dec and dec.status in ("NEEDS_APPROVAL", "FALLBACK_OPTIONS"):
                dec = agent.decline(s, dec.id)
                updated_decision = decision_dict(dec, s)
        out = {"ok": True, "offer": backups.backup_dict(bak, b)}
    if updated_decision is not None:
        await hub.send_to_member(current_mid, {"type": "decision", "data": updated_decision})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


if config.IS_DEV:
    @app.post("/api/simulate/{scenario_id}")
    async def simulate(scenario_id: str, member: str | None = None):
        if scenario_id not in SCENARIOS:
            raise HTTPException(404, "Unknown scenario")
        with session_scope() as s:
            event = build_event(s, scenario_id, member)
        if event is None:
            raise HTTPException(409, "No active booking of that kind is left on this account. Add a trip or press Reset demo data.")
        await bus.publish(event)  # goes through Event Hubs when configured
        return {"published": event["event_id"], "bus": bus.name}


    class BookingEventIn(BaseModel):
        booking_id: str
        type: str
        delay_hours: float = 0
        demand_spike: bool = False


    @app.post("/api/simulate-booking")
    async def simulate_booking(body: BookingEventIn):
        """Fire a disruption at one specific booking of a trip the member entered."""
        try:
            with session_scope() as s:
                event = build_booking_event(s, body.booking_id, body.type, body.delay_hours, body.demand_spike)
        except ValueError as e:
            raise HTTPException(400, str(e))
        await bus.publish(event)
        return {"published": event["event_id"], "bus": bus.name}


    @app.post("/api/reset")
    async def reset():
        with session_scope() as s:
            seed(s, force=True)
        chat_agent.reset_sessions()
        router.reset_router()
        await hub.broadcast_dev({"type": "reset"})
        return {"ok": True}


def _answer(fn, *args, owner_mid: str | None = None, decision_id: int | None = None, booking_id: str | None = None):
    try:
        with session_scope() as s:
            if owner_mid is not None and decision_id is not None:
                auth.require_owned(s, Decision, decision_id, owner_mid)
            if owner_mid is not None and booking_id is not None:
                auth.require_owned(s, Booking, booking_id, owner_mid)
            return decision_dict(fn(s, *args), s)
    except (ValueError, IndexError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/decisions/{decision_id}/approve")
async def approve(decision_id: int, current_mid: str = Depends(auth.current_member_id)):
    out = _answer(agent.approve, decision_id, owner_mid=current_mid, decision_id=decision_id)
    await hub.send_to_member(current_mid, {"type": "decision", "data": out})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


@app.post("/api/decisions/{decision_id}/decline")
async def decline(decision_id: int, current_mid: str = Depends(auth.current_member_id)):
    out = _answer(agent.decline, decision_id, owner_mid=current_mid, decision_id=decision_id)
    await hub.send_to_member(current_mid, {"type": "decision", "data": out})
    return out


@app.post("/api/decisions/{decision_id}/choose/{option_index}")
async def choose(decision_id: int, option_index: int, current_mid: str = Depends(auth.current_member_id)):
    out = _answer(agent.choose, decision_id, option_index, owner_mid=current_mid, decision_id=decision_id)
    await hub.send_to_member(current_mid, {"type": "decision", "data": out})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


# ------------------------------------------------------------------ profile / explore / chat
def member_dict(m: Member) -> dict:
    return dict(id=m.id, name=m.name, email=m.email, phone=m.phone, home_city=m.home_city,
                budget_level=m.budget_level, alert_channel=m.alert_channel,
                consent_autorebook=m.consent_autorebook, consent_history=m.consent_history)


class MemberUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    budget_level: str | None = Field(default=None, max_length=16)
    alert_channel: str | None = Field(default=None, max_length=16)
    home_city: str | None = Field(default=None, max_length=60)
    consent_autorebook: bool | None = None
    consent_history: bool | None = None


class ChatHistoryItem(BaseModel):
    sender: str | None = Field(default=None, alias="from", max_length=20)
    text: str = Field(default="", max_length=4000)

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


class ChatIn(BaseModel):
    member_id: str | None = Field(default=None, max_length=20)
    text: str = Field(min_length=1, max_length=2000)
    history: list[ChatHistoryItem] = Field(default_factory=list, max_length=20)
    language: str | None = Field(default=None, max_length=20)


class ChatRouteIn(BaseModel):
    member_id: str | None = Field(default=None, max_length=20)
    text: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=200)
    history: list[ChatHistoryItem] = Field(default_factory=list, max_length=20)


@app.post("/api/chat/route", dependencies=[Depends(ratelimit.rate_limit("chat", 20, 60))])
async def chat_route(body: ChatRouteIn, current_mid: str = Depends(auth.current_member_id)):
    """Fast routing decision: checks thread interrupts, then classifies intent."""
    prof = None
    history_dicts = [h.model_dump(by_alias=True) for h in body.history]
    with session_scope() as s:
        if body.member_id is not None:
            auth.require_owned(s, Member, body.member_id, current_mid)
        if body.thread_id:
            auth.bind_or_check_thread(s, body.thread_id, current_mid)
        m = auth.require_owned(s, Member, current_mid, current_mid)
        prof = member_dict(m)

    if body.thread_id and travel_agent_ready:
        try:
            from travel_agent_langgraph_complete.app import graph as tagraph
            g = await tagraph.startup()
            snapshot = await g.aget_state({"configurable": {"thread_id": body.thread_id}})
            if any(task.interrupts for task in snapshot.tasks):
                return {
                    "route": "resume_pending",
                    "origin": None,
                    "destination": None,
                    "date": None,
                    "mode": None,
                    "reason": "Thread has pending approval",
                }
        except Exception as exc:
            log.debug("Thread interrupt check error: %s", exc)

    decision = await router.route_chat_message(
        member_id=current_mid,
        text=body.text,
        member_profile=prof,
        history=history_dicts,
    )
    return decision.model_dump()


class SwitchIn(BaseModel):
    label: str = Field(min_length=1, max_length=200)


@app.get("/api/members")
def members(
    authorization: str | None = Header(default=None),
    x_dev_member_id: str | None = Header(default=None),
):
    token = auth.extract_bearer_token(authorization)
    with session_scope() as s:
        if config.IS_PROD or token:
            m, _ = auth.resolve_member_from_headers(s, authorization, x_dev_member_id)
            return [member_dict(m)]
        rows = s.scalars(
            select(Member).where(Member.auth_user_id.is_(None)).order_by(Member.id)
        ).all()
        return [member_dict(m) for m in rows]


if config.IS_DEV:
    class MemberCreate(BaseModel):
        name: str
        email: str
        phone: str = ""
        home_city: str = "Delhi"
        budget_level: str = "medium"
        alert_channel: str = "Push"


    @app.post("/api/members")
    async def add_member(body: MemberCreate):
        if not body.name.strip() or not body.email.strip():
            raise HTTPException(400, "Name and email are required")
        if body.budget_level not in ("low", "medium", "high"):
            raise HTTPException(400, "budget_level must be low, medium or high")
        if body.alert_channel not in ("SMS", "Email", "Push"):
            raise HTTPException(400, "alert_channel must be SMS, Email or Push")
        with session_scope() as s:
            m = create_member(s, body.name.strip(), body.email.strip(), body.phone.strip(),
                              body.home_city.strip() or "Delhi", body.budget_level, body.alert_channel)
            out = member_dict(m)
        await hub.broadcast_dev({"type": "member_added", "data": out})
        return out


@app.patch("/api/members/{member_id}")
async def update_member(
    member_id: str,
    body: MemberUpdate,
    current_mid: str = Depends(auth.current_member_id),
):
    if body.budget_level not in (None, "low", "medium", "high"):
        raise HTTPException(400, "budget_level must be low, medium or high")
    if body.alert_channel not in (None, "SMS", "Email", "Push"):
        raise HTTPException(400, "alert_channel must be SMS, Email or Push")
    for f in ("name", "email", "phone"):
        v = getattr(body, f)
        if v is not None and not v.strip():
            raise HTTPException(400, f"{f} cannot be empty")
        if v is not None:
            setattr(body, f, v.strip())
    with session_scope() as s:
        m = auth.require_owned(s, Member, member_id, current_mid)
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(m, k, v)
        out = member_dict(m)
    await hub.send_to_member(current_mid, {"type": "member_changed", "data": out})
    return out


@app.get("/api/members/{member_id}/bookings")
def member_bookings(member_id: str, current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        auth.require_owned(s, Member, member_id, current_mid)
        return explore.bookings_payload(s, member_id)


@app.get("/api/bookings/{booking_id}/options")
def booking_options(booking_id: str, current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        auth.require_owned(s, Booking, booking_id, current_mid)
        try:
            return explore.options_payload(s, booking_id)
        except ValueError as e:
            raise HTTPException(404, str(e))


@app.post("/api/bookings/{booking_id}/switch")
async def booking_switch(booking_id: str, body: SwitchIn, current_mid: str = Depends(auth.current_member_id)):
    out = _answer(explore.switch, booking_id, body.label, owner_mid=current_mid, booking_id=booking_id)
    await hub.send_to_member(current_mid, {"type": "decision", "data": out})
    await hub.send_to_member(current_mid, {"type": "trips_changed"})
    return out


def _run_chat_reply_sync(current_mid: str, text: str, history_dicts: list[dict], ext_payload: dict) -> dict:
    with session_scope() as s:
        return chat.reply(s, current_mid, text, history=history_dicts, extracted=ext_payload)


async def _process_chat_turn(body: ChatIn, current_mid: str, *, raw_only: bool = False) -> dict:
    t0 = time.perf_counter()
    deadline = config.CHAT_REQUEST_DEADLINE_S
    try:
        out = await asyncio.wait_for(_process_chat_turn_raw(body, current_mid), timeout=deadline)
    except asyncio.TimeoutError:
        detected_lang = voice.detect_user_language(body.text, language_hint=body.language)
        fb = voice._short_fixed_fallback(detected_lang)
        log.warning("Chat turn timed out after %.1fs | member=%s", deadline, current_mid)
        return dict(
            display_text=fb,
            speech_text=fb,
            reply=fb,
            reply_text=fb,
            details=None,
            actions=[],
            suggestions=chat.SUGGESTIONS,
            engine="timeout",
            language=detected_lang,
            reply_language=detected_lang,
        )

    if raw_only:
        return out
    detected_lang = out.get("router_language") or "en-IN"
    t_writer = time.perf_counter()

    if out.get("already_localized") and not out.get("structured_data"):
        display_text = (out.get("reply") or "").strip() or voice._short_fixed_fallback(detected_lang)
        speech_text = voice._sanitize_speech_text(display_text) or voice._short_fixed_fallback(detected_lang)
    else:
        rem = max(3.0, deadline - (time.perf_counter() - t0))
        try:
            display_text, speech_text = await asyncio.wait_for(
                voice.write_dual_reply(
                    user_message=body.text,
                    reply_language=detected_lang,
                    structured_data=out.get("structured_data"),
                    fallback_text=out.get("reply", ""),
                    agent_display_text=out.get("reply", "") if out.get("agent_wrote_final") else "",
                ),
                timeout=rem,
            )
        except asyncio.TimeoutError:
            sdata = out.get("structured_data")
            if isinstance(sdata, dict) and sdata.get("kind") in voice._STRUCTURED_KINDS:
                display_text = voice.build_structured_display_text(sdata)
                speech_text = voice.build_structured_speech_fallback(sdata, detected_lang, out.get("reply", ""))
            else:
                display_text = (out.get("reply") or "").strip() or voice._short_fixed_fallback(detected_lang)
                speech_text = voice._sanitize_speech_text(display_text) or voice._short_fixed_fallback(detected_lang)

    if voice.looks_like_raw_json(speech_text):
        speech_text = voice._short_fixed_fallback(detected_lang)

    writer_ms = round((time.perf_counter() - t_writer) * 1000, 1)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)
    out["display_text"] = display_text
    out["speech_text"] = speech_text
    out["reply"] = display_text
    out["reply_text"] = display_text
    out["language"] = detected_lang
    out["reply_language"] = detected_lang
    log.info(
        "Chat turn done | route=%s | engine=%s | reply_language=%s | router_ms=%.1f | provider_ms=%.1f | writer_ms=%.1f | total_ms=%.1f",
        (out.get("router_output") or {}).get("route"),
        out.get("engine"),
        detected_lang,
        out.get("router_ms", 0.0),
        out.get("provider_ms", 0.0),
        writer_ms,
        total_ms,
    )
    return out


async def _process_chat_turn_raw(body: ChatIn, current_mid: str) -> dict:
    history_dicts = [h.model_dump(by_alias=True) for h in body.history]
    with session_scope() as s:
        if body.member_id is not None:
            auth.require_owned(s, Member, body.member_id, current_mid)
        m = auth.require_owned(s, Member, current_mid, current_mid)
        member_p = member_dict(m)

    # 1. Router classification (fastpath for exact greetings/chips, Gemini otherwise)
    t_router = time.perf_counter()
    route_dec = await router.route_chat_message(
        member_id=current_mid,
        text=body.text,
        member_profile=member_p,
        history=history_dicts,
    )
    router_ms = round((time.perf_counter() - t_router) * 1000, 1)
    router_out = route_dec.model_dump()
    reply_lang = voice.detect_user_language(
        body.text,
        language_hint=body.language,
        history=history_dicts,
        router_language=route_dec.reply_language,
    )

    ext_payload = {**router_out, "reply_language": reply_lang}

    # 2. Deterministic/code-computed path for live_search, smalltalk, out_of_scope,
    #    and structured account questions (bookings, budget, limit, why, settings).
    is_limit_query = route_dec.route == "account_question" and any(
        w in body.text.lower() for w in ("limit", "लिमिट", "ceiling", "cap", "सीमा", "rebook")
    )
    det_intent = chat._detect_intent(body.text)
    is_deterministic_account = (
        route_dec.route == "account_question"
        and det_intent in ("bookings", "budget", "limit", "why", "settings")
    )
    if (
        route_dec.route in ("live_search", "smalltalk", "out_of_scope")
        or is_limit_query
        or is_deterministic_account
    ):
        t_prov = time.perf_counter()
        aug_text = body.text
        if route_dec.route == "live_search" and route_dec.origin and route_dec.destination:
            aug_text = f"from {route_dec.origin} to {route_dec.destination} {route_dec.mode or 'transport'} {route_dec.date or ''}"
        res = await asyncio.to_thread(_run_chat_reply_sync, current_mid, aug_text, history_dicts, ext_payload)
        provider_ms = round((time.perf_counter() - t_prov) * 1000, 1)
        return dict(
            reply=res["reply"],
            details=res.get("details"),
            structured_data=res.get("structured_data"),
            actions=[],
            suggestions=res.get("suggestions", chat.SUGGESTIONS),
            engine="live" if route_dec.route == "live_search" else "rules",
            router_output=router_out,
            router_language=reply_lang,
            already_localized=bool(res.get("already_localized")),
            router_ms=router_ms,
            provider_ms=provider_ms,
        )

    # 3. Full agent for open-ended account reasoning, alternatives, trip planning, or proposals
    if chat_agent.available():
        t_agent = time.perf_counter()
        try:
            out = await chat_agent.ask(current_mid, body.text, history=history_dicts)
            return dict(
                reply=out["reply"],
                details=out.get("details"),
                actions=out.get("actions", []),
                suggestions=chat.SUGGESTIONS,
                engine="adk",
                agent_wrote_final=True,
                router_output=router_out,
                router_language=reply_lang,
                router_ms=router_ms,
                provider_ms=round((time.perf_counter() - t_agent) * 1000, 1),
            )
        except Exception as e:
            log.warning("Agent chat failed, using rules fallback: %s", e)

    t_prov = time.perf_counter()
    res = await asyncio.to_thread(_run_chat_reply_sync, current_mid, body.text, history_dicts, ext_payload)
    return dict(
        reply=res["reply"],
        details=res.get("details"),
        structured_data=res.get("structured_data"),
        actions=[],
        suggestions=res.get("suggestions", chat.SUGGESTIONS),
        engine=res.get("engine", "rules"),
        router_output=router_out,
        router_language=reply_lang,
        router_ms=router_ms,
        provider_ms=round((time.perf_counter() - t_prov) * 1000, 1),
    )


@app.post("/api/chat", dependencies=[Depends(ratelimit.rate_limit("chat", 20, 60))])
async def chat_reply(body: ChatIn, current_mid: str = Depends(auth.current_member_id)):
    """Direct fast-path chat response."""
    return await _process_chat_turn(body, current_mid)


@app.post("/api/chat/stream", dependencies=[Depends(ratelimit.rate_limit("chat", 20, 60))])
async def chat_stream(body: ChatIn, current_mid: str = Depends(auth.current_member_id)):
    """Server-Sent Events streaming chat response for real-time typing UI."""
    if body.member_id is not None:
        with session_scope() as s:
            auth.require_owned(s, Member, body.member_id, current_mid)

    async def event_generator():
        t0 = time.perf_counter()
        ttft_logged = False
        yield 'event: progress\ndata: {"name": "Waypoint is thinking..."}\n\n'
        try:
            raw = await asyncio.wait_for(
                _process_chat_turn(body, current_mid, raw_only=True),
                timeout=config.CHAT_REQUEST_DEADLINE_S,
            )
            detected_lang = raw.get("router_language") or "en-IN"
            actions = raw.get("actions", [])
            details = raw.get("details")
            engine = raw.get("engine", "rules")
            suggestions = raw.get("suggestions", chat.SUGGESTIONS)
            sdata = raw.get("structured_data")

            # Emit deterministic table/cards immediately as soon as data arrives
            if isinstance(sdata, dict) and sdata.get("kind") in voice._STRUCTURED_KINDS:
                early_disp = voice.build_structured_display_text(sdata)
                if early_disp:
                    ttft_ms = round((time.perf_counter() - t0) * 1000, 1)
                    ttft_logged = True
                    log.info("Stream TTFT (table) | ttft_ms=%.1f | lang=%s", ttft_ms, detected_lang)
                    yield f'event: display\ndata: {json.dumps({"display_text": early_disp, "details": details})}\n\n'
                    yield 'event: progress\ndata: {"name": "Writing summary..."}\n\n'

            t_writer = time.perf_counter()
            if raw.get("already_localized") and not sdata:
                display_text = (raw.get("reply") or "").strip() or voice._short_fixed_fallback(detected_lang)
                speech_text = voice._sanitize_speech_text(display_text) or voice._short_fixed_fallback(detected_lang)
            else:
                rem = max(3.0, config.CHAT_REQUEST_DEADLINE_S - (time.perf_counter() - t0))
                display_text, speech_text = await asyncio.wait_for(
                    voice.write_dual_reply(
                        user_message=body.text,
                        reply_language=detected_lang,
                        structured_data=sdata,
                        fallback_text=raw.get("reply", ""),
                        agent_display_text=raw.get("reply", "") if raw.get("agent_wrote_final") else "",
                    ),
                    timeout=rem,
                )

            if voice.looks_like_raw_json(speech_text):
                speech_text = voice._short_fixed_fallback(detected_lang)

            writer_ms = round((time.perf_counter() - t_writer) * 1000, 1)
            total_ms = round((time.perf_counter() - t0) * 1000, 1)
            if not ttft_logged:
                log.info(
                    "Stream TTFT | ttft_ms=%.1f | router_ms=%.1f | provider_ms=%.1f | writer_ms=%.1f | total_ms=%.1f | lang=%s",
                    total_ms,
                    raw.get("router_ms", 0.0),
                    raw.get("provider_ms", 0.0),
                    writer_ms,
                    total_ms,
                    detected_lang,
                )
            else:
                log.info(
                    "Stream done | router_ms=%.1f | provider_ms=%.1f | writer_ms=%.1f | total_ms=%.1f | lang=%s",
                    raw.get("router_ms", 0.0),
                    raw.get("provider_ms", 0.0),
                    writer_ms,
                    total_ms,
                    detected_lang,
                )
            yield f'event: token\ndata: {{"content": {json.dumps(speech_text)}}}\n\n'

            complete_payload = {
                "display_text": display_text,
                "speech_text": speech_text,
                "reply": display_text,
                "reply_text": display_text,
                "details": details,
                "actions": actions,
                "engine": engine,
                "suggestions": suggestions,
                "language": detected_lang,
                "reply_language": detected_lang,
            }
            yield f'event: complete\ndata: {json.dumps(complete_payload)}\n\n'
        except Exception as e:
            log.exception("Error in chat stream: %s", e)
            yield 'event: error\ndata: {"message": "Unable to process your message right now. Please try again."}\n\n'

    return StreamingResponse(event_generator(), media_type="text/event-stream")


class SpeakIn(BaseModel):
    member_id: str | None = Field(default=None, min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=8000)
    language: str | None = Field(default=None, max_length=32)
    voice: str | None = Field(default=None, max_length=40)


def _verify_optional_member_id(member_id: str | None, current_mid: str) -> None:
    if member_id is not None:
        with session_scope() as s:
            auth.require_owned(s, Member, member_id, current_mid)


@app.post("/api/transcribe", dependencies=[Depends(ratelimit.rate_limit("voice_stt", 20, 60))])
async def transcribe_voice(
    audio_file: UploadFile = File(...),
    member_id: str | None = Form(default=None),
    language_code: str = Form(voice.DEFAULT_STT_LANGUAGE),
    current_mid: str = Depends(auth.current_member_id),
):
    """Transcribe a WAV audio clip (max 30s / 10 MB) via Gnani Prisma v3.0."""
    _verify_optional_member_id(member_id, current_mid)
    audio_bytes = await audio_file.read(voice.MAX_AUDIO_BYTES + 1)
    if len(audio_bytes) > voice.MAX_AUDIO_BYTES:
        raise HTTPException(413, "Audio file is too large (max 10 MB).")
    try:
        return await voice.transcribe_audio(
            audio_bytes,
            filename=audio_file.filename or "recording.wav",
            language_code=language_code,
        )
    except voice.VoiceError as e:
        raise HTTPException(e.status_code, str(e))


@app.post("/api/speak", dependencies=[Depends(ratelimit.rate_limit("voice_tts", 30, 60))])
async def speak_voice(body: SpeakIn, current_mid: str = Depends(auth.current_member_id)):
    """Synthesize speech from a bot reply via Gnani Timbre v3.0."""
    _verify_optional_member_id(body.member_id, current_mid)
    try:
        audio_bytes, media_type = await voice.synthesize_speech(
            body.text,
            language=body.language,
            voice=body.voice,
        )
        return Response(content=audio_bytes, media_type=media_type, headers={"Cache-Control": "no-store"})
    except voice.VoiceError as e:
        raise HTTPException(e.status_code, str(e))


@app.post("/api/speak/stream", dependencies=[Depends(ratelimit.rate_limit("voice_tts", 30, 60))])
async def speak_voice_stream(body: SpeakIn, current_mid: str = Depends(auth.current_member_id)):
    """Stream TTS audio chunks via SSE from Gnani Timbre v3.0."""
    _verify_optional_member_id(body.member_id, current_mid)
    # Validate text, language, and key upfront so HTTP 400/422/503 are returned before streaming
    if not (body.text or "").strip():
        raise HTTPException(400, "Nothing to speak.")
    try:
        voice.normalize_tts_language(body.language)
    except voice.VoiceError as e:
        raise HTTPException(e.status_code, str(e))
    if not voice.config.GNANI_API_KEY:
        raise HTTPException(503, "Voice playback is not configured (missing GNANI_API_KEY).")

    return StreamingResponse(
        voice.stream_speech(body.text, language=body.language, voice=body.voice),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store, no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ------------------------------------------------------------------ payments (PayPal sandbox)
def payment_dict(p: Payment) -> dict:
    return dict(id=p.id, booking_id=p.booking_id, trip_id=p.trip_id, status=p.status,
                amount_inr=p.amount_inr, amount_usd=p.amount_usd, order_id=p.order_id,
                approve_url=p.approve_url if p.status == "CREATED" else None)


def _pay(fn, *args, owner_mid: str | None = None, booking_id: str | None = None, payment_id: int | None = None):
    """Run one payment step. The real reason goes to the server log, never to the browser."""
    try:
        with session_scope() as s:
            if owner_mid is not None and booking_id is not None:
                auth.require_owned(s, Booking, booking_id, owner_mid)
            if owner_mid is not None and payment_id is not None:
                auth.require_owned(s, Payment, payment_id, owner_mid)
            return payment_dict(fn(s, *args))
    except PayPalError as e:
        log.warning("PayPal step failed: %s", e)
        raise HTTPException(400, "Payment could not be completed. Please try again.")


class PayStartIn(BaseModel):
    booking_id: str = Field(min_length=1, max_length=30)


class PayOrderIn(BaseModel):
    order_id: str = Field(min_length=8, max_length=40, pattern=r"^[A-Za-z0-9\-]+$")


@app.post("/api/payments/start", dependencies=[Depends(ratelimit.rate_limit("payments", 10, 60))])
def pay_start(body: PayStartIn, current_mid: str = Depends(auth.current_member_id)):
    return _pay(payments.start_payment, body.booking_id, owner_mid=current_mid, booking_id=body.booking_id)


@app.post("/api/payments/authorize-by-order", dependencies=[Depends(ratelimit.rate_limit("payments", 10, 60))])
def pay_authorize_by_order(body: PayOrderIn, current_mid: str = Depends(auth.current_member_id)):
    """The PayPal return page only knows the order id (the token in the URL)."""
    with session_scope() as s:
        p = s.scalar(select(Payment).where(Payment.order_id == body.order_id))
        if p is None:
            raise HTTPException(404, "Unknown payment")
        auth.require_owned(s, Payment, p.id, current_mid)
        pid = p.id
    return _pay(payments.authorize, pid, owner_mid=current_mid, payment_id=pid)


@app.post("/api/payments/{payment_id}/capture", dependencies=[Depends(ratelimit.rate_limit("payments", 10, 60))])
def pay_capture(payment_id: int, current_mid: str = Depends(auth.current_member_id)):
    return _pay(payments.capture, payment_id, owner_mid=current_mid, payment_id=payment_id)


@app.get("/api/payments/by-booking/{booking_id}")
def pay_for_booking(booking_id: str, current_mid: str = Depends(auth.current_member_id)):
    with session_scope() as s:
        auth.require_owned(s, Booking, booking_id, current_mid)
        rows = s.scalars(select(Payment).where(Payment.booking_id == booking_id).order_by(Payment.id)).all()
        return [payment_dict(p) for p in rows]


@app.post("/api/members/{member_id}/paypal/setup", dependencies=[Depends(ratelimit.rate_limit("paypal_setup", 10, 60))])
def paypal_setup(member_id: str, current_mid: str = Depends(auth.current_member_id)):
    try:
        with session_scope() as s:
            auth.require_owned(s, Member, member_id, current_mid)
            return payments.start_vault_setup(s, member_id)
    except PayPalError as e:
        log.warning("PayPal setup failed: %s", e)
        raise HTTPException(400, "Could not start PayPal setup. Please try again.")


class PaySetupDoneIn(BaseModel):
    setup_id: str = Field(min_length=8, max_length=40, pattern=r"^[A-Za-z0-9\-]+$")


@app.post("/api/members/{member_id}/paypal/complete", dependencies=[Depends(ratelimit.rate_limit("paypal_setup", 10, 60))])
def paypal_complete(member_id: str, body: PaySetupDoneIn, current_mid: str = Depends(auth.current_member_id)):
    try:
        with session_scope() as s:
            auth.require_owned(s, Member, member_id, current_mid)
            auth.require_owned(s, VaultSetup, body.setup_id, current_mid)
            return payments.complete_vault_setup(s, member_id, body.setup_id)
    except PayPalError as e:
        log.warning("PayPal complete failed: %s", e)
        raise HTTPException(400, "Could not save PayPal. Please try again.")


@app.get("/api/members/{member_id}/paypal")
def paypal_status(member_id: str, current_mid: str = Depends(auth.current_member_id)):
    """Is PayPal saved for this member? Never returns the token itself."""
    with session_scope() as s:
        auth.require_owned(s, Member, member_id, current_mid)
        return {"saved": payments.has_saved_paypal(s, member_id)}


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    if not auth.is_allowed_ws_origin(websocket.headers.get("origin")):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        frame = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
        member_id = auth.authenticate_ws_frame(frame)
    except Exception:
        await websocket.close(code=1008)
        return

    hub.add(websocket, member_id)
    await websocket.send_json({"type": "auth_ok", "member_id": member_id})
    try:
        while True:
            await websocket.receive_text()  # keep-alive; the UI never needs to send
    except WebSocketDisconnect:
        hub.discard(websocket)
    except Exception:
        hub.discard(websocket)