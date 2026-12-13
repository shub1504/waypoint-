"""Proactive backup option preparation and offer lifecycle (never holds seats or locks prices)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import agent, config, explore, guardrail, journey
from app.models import Booking, BookingBackup, Member, Payment, Trip, utcnow

log = logging.getLogger("waypoint.backups")

OFFER_TTL_MINUTES = 15
_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


def _extract_travel_date(booking: Booking, trip: Trip) -> str:
    """Pull YYYY-MM-DD from booking label or trip title if in the future, else tomorrow."""
    today = date.today()
    for text in (booking.label or "", trip.title or ""):
        m = _DATE_RE.search(text)
        if m:
            try:
                parsed = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                if parsed >= today:
                    return parsed.isoformat()
            except ValueError:
                pass
    return (today + timedelta(days=1)).isoformat()


def _option_time(option: dict, kind: str) -> str:
    dep = str(option.get("departure") or "").strip()
    if dep:
        return dep
    if kind == "HOTEL":
        return "14:00"
    hrs = option.get("depart_in_h")
    if hrs is not None:
        dt = utcnow() + timedelta(hours=float(hrs))
        return dt.strftime("%H:%M")
    return "09:00"


def _service_matches_booked(option_label: str, booked_label: str) -> bool:
    ol = (option_label or "").strip().lower()
    bl = (booked_label or "").strip().lower()
    if not ol or not bl:
        return False
    if ol == bl:
        return True
    base_opt = ol.split(" (")[0].split("→")[0].strip()
    return bool(base_opt and base_opt in bl)


def _live_candidates(session: Session, booking: Booking, trip: Trip, member: Member, travel_date: str) -> list[dict]:
    """Optional single live lookup when API keys are configured. Never raises on provider failures."""
    if booking.kind not in ("TRAIN", "FLIGHT") or not booking.origin or not booking.destination:
        return []
    committed = agent._committed_others(session, trip.id, booking.id)
    out: list[dict] = []

    if booking.kind == "TRAIN" and config.RAILRADAR_API_KEY:
        trains = journey.fetch_live_trains(booking.origin, booking.destination, travel_date)
        for t in trains:
            t_name = str(t.get("name") or f"Train {t.get('train_no', '')}").strip()
            if _service_matches_booked(t_name, booking.label):
                continue
            avail_cls = [c for c in t.get("classes", []) if not c["availability"].startswith("WL") and c.get("available", True)]
            if not avail_cls:
                continue
            pick_cls = min(avail_cls, key=lambda c: float(c["fare"]))
            cost = float(pick_cls["fare"])
            v = guardrail.evaluate(
                cost, booking.baseline_amount, booking.payment_type, member.budget_level,
                trip.pool_credit, committed, trip.envelope, member.consent_autorebook,
            ).as_dict()
            out.append({
                "kind": "TRAIN",
                "origin": booking.origin,
                "destination": booking.destination,
                "label": f"{t_name} ({pick_cls['cls']}) {travel_date} {booking.origin}\u2192{booking.destination}",
                "total_cost": cost,
                "departure": t.get("departure") or "09:00",
                "duration_h": round((t.get("duration_minutes") or 480) / 60.0, 1),
                "depart_in_h": 6.0,
                "seats": 5,
                "via": "same route",
                "source": "live",
                "verdict": v,
            })

    elif booking.kind == "FLIGHT" and config.HASDATA_API_KEY:
        res = journey.fetch_live_flights(booking.origin, booking.destination, travel_date, budget=max(booking.baseline_amount * 2, 10_000.0))
        if res.get("is_live"):
            for f in res.get("flights", []):
                f_name = str(f.get("name") or "").strip()
                if _service_matches_booked(f_name, booking.label):
                    continue
                cost = float(f["fare"])
                v = guardrail.evaluate(
                    cost, booking.baseline_amount, booking.payment_type, member.budget_level,
                    trip.pool_credit, committed, trip.envelope, member.consent_autorebook,
                ).as_dict()
                out.append({
                    "kind": "FLIGHT",
                    "origin": booking.origin,
                    "destination": booking.destination,
                    "label": f"{f_name} {travel_date} {booking.origin}\u2192{booking.destination}",
                    "total_cost": cost,
                    "departure": f.get("departure") or "10:00",
                    "duration_h": round((f.get("duration_minutes") or 120) / 60.0, 1),
                    "depart_in_h": 4.0,
                    "seats": 5,
                    "via": "same route",
                    "source": "live",
                    "verdict": v,
                })

    if out:
        agent._score(out, booking.kind)
    return out


def _pick_best_option(booking: Booking, opts: list[dict]) -> dict | None:
    """Pick best available option: never booked service, prefer same route / same hotel area and within limit."""
    clean = [o for o in opts if not _service_matches_booked(o.get("label", ""), booking.label)]
    if not clean:
        return None

    if booking.kind == "HOTEL":
        target_area = (booking.hotel_area or "").strip().lower()
        if target_area:
            same_area = [o for o in clean if (o.get("area") or "").strip().lower() == target_area]
            pool = same_area or clean
        else:
            pool = clean
    else:
        same_route = [
            o for o in clean
            if o.get("via") == "same route"
            or (o.get("kind") == booking.kind and o.get("origin") == booking.origin and o.get("destination") == booking.destination)
        ]
        pool = same_route or clean

    allowed = [o for o in pool if o.get("verdict", {}).get("allowed")]
    if allowed:
        return max(allowed, key=lambda o: o.get("score") or 0.0)
    return min(pool, key=lambda o: float(o["total_cost"]))


def _search_best_for_booking(session: Session, booking: Booking, trip: Trip, member: Member) -> tuple[dict | None, str, str]:
    """Return (best_option_or_none, travel_date, source)."""
    travel_date = _extract_travel_date(booking, trip)

    # 1. Optional live lookup when provider keys exist
    try:
        live_opts = _live_candidates(session, booking, trip, member, travel_date)
    except Exception as exc:
        log.warning("Live backup search failed for %s: %s", booking.id, exc)
        live_opts = []

    if live_opts:
        best_live = _pick_best_option(booking, live_opts)
        if best_live is not None:
            return best_live, travel_date, "live"

    # 2. Reuse existing explore.build_options + guardrail + agent._score (simulated estimate)
    _, _, _, sim_opts = explore.build_options(session, booking.id)
    best_sim = _pick_best_option(booking, sim_opts)
    return best_sim, travel_date, "simulated"


def prepare_backup(
    session: Session,
    booking_id: str,
    *,
    force_refresh: bool = False,
    for_offer: bool = False,
    decision_id: int | None = None,
) -> BookingBackup | None:
    """Create or refresh a proactive backup for `booking_id`. Never raises or fails the caller."""
    booking = session.get(Booking, booking_id)
    if booking is None:
        return None
    trip = session.get(Trip, booking.trip_id)
    if trip is None:
        return None
    member = session.get(Member, trip.member_id)
    if member is None:
        return None

    existing = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == booking.id))
    if existing is not None and not force_refresh and existing.status in ("READY", "OFFERED"):
        return existing

    now = utcnow()
    prev_price = existing.price if existing is not None else None

    try:
        with session.begin_nested():
            best, travel_date, src = _search_best_for_booking(session, booking, trip, member)
    except Exception as exc:
        log.warning("Proactive backup search failed for %s: %s", booking.id, exc)
        row = existing or BookingBackup(
            booking_id=booking.id,
            member_id=member.id,
            trip_id=trip.id,
            paypal_request_key=uuid.uuid4().hex,
        )
        row.status = "OFFERED" if for_offer else "FAILED"
        row.option_label = None
        row.option_json = None
        row.price = None
        row.previous_price = prev_price
        row.within_limit = False
        row.limit_reason = "No available alternative could be retrieved right now."
        row.provider_error = "Backup provider temporarily unavailable"
        row.source = "simulated"
        row.decision_id = decision_id if decision_id is not None else row.decision_id
        row.checked_at = now
        row.expires_at = (now + timedelta(minutes=OFFER_TTL_MINUTES)) if for_offer else None
        session.add(row)
        session.flush()
        return row

    row = existing or BookingBackup(
        booking_id=booking.id,
        member_id=member.id,
        trip_id=trip.id,
        paypal_request_key=uuid.uuid4().hex,
    )
    if force_refresh or not row.paypal_request_key:
        row.paypal_request_key = uuid.uuid4().hex
    if decision_id is not None:
        row.decision_id = decision_id
    row.checked_at = now
    row.provider_error = None
    row.previous_price = prev_price

    if best is None:
        row.status = "UNAVAILABLE"
        row.option_label = None
        row.option_json = None
        row.travel_date = travel_date
        row.departure_time = None
        row.price = None
        row.within_limit = False
        row.limit_reason = "No available rebooking options found right now."
        row.source = src
        row.expires_at = (now + timedelta(minutes=OFFER_TTL_MINUTES)) if for_offer else None
    else:
        verdict = best.get("verdict") or {}
        row.status = "OFFERED" if for_offer else "READY"
        row.option_label = best["label"][:200]
        row.option_json = json.dumps(best)
        row.travel_date = travel_date
        row.departure_time = _option_time(best, booking.kind)
        row.price = float(best["total_cost"])
        row.source = best.get("source") or src
        row.within_limit = bool(verdict.get("allowed", False))
        row.limit_reason = str(verdict.get("reason") or "")
        row.expires_at = (now + timedelta(minutes=OFFER_TTL_MINUTES)) if for_offer else None

    session.add(row)
    session.flush()
    return row


def ensure_backup(session: Session, booking_id: str) -> BookingBackup | None:
    """Create backup lazily for existing bookings that do not have one yet."""
    row = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == booking_id))
    if row is not None:
        return row
    return prepare_backup(session, booking_id)


def backup_dict(row: BookingBackup | None, booking: Booking | None = None, session: Session | None = None) -> dict | None:
    if row is None:
        return None
    now = utcnow()
    expired = bool(row.expires_at and now > row.expires_at and row.status == "OFFERED")
    price_changed = bool(
        row.price is not None
        and row.previous_price is not None
        and abs(float(row.price) - float(row.previous_price)) > 0.01
    )
    opt = json.loads(row.option_json) if row.option_json else {}
    out = {
        "id": row.id,
        "booking_id": row.booking_id,
        "trip_id": row.trip_id,
        "status": "EXPIRED" if expired else row.status,
        "available": row.option_json is not None and row.status in ("READY", "OFFERED") and not expired,
        "option_label": row.option_label,
        "kind": opt.get("kind") or (booking.kind if booking else None),
        "payment_type": booking.payment_type if booking else None,
        "date": row.travel_date,
        "time": row.departure_time,
        "price": row.price,
        "previous_price": row.previous_price,
        "price_changed": price_changed,
        "source": row.source,
        "source_label": "live" if row.source == "live" else "simulated estimate",
        "within_limit": row.within_limit,
        "over_limit": bool(row.option_json is not None and not row.within_limit),
        "limit_reason": row.limit_reason,
        "provider_error": row.provider_error,
        "decision_id": row.decision_id,
        "rebooked_booking_id": row.rebooked_booking_id,
        "checked_at": row.checked_at.isoformat() + "Z" if row.checked_at else None,
        "expires_at": row.expires_at.isoformat() + "Z" if row.expires_at else None,
        "expired": expired,
    }
    if session is not None and booking is not None:
        from app import payments
        out["paypal_saved"] = payments.has_saved_paypal(session, row.member_id)
        out["paypal_configured"] = bool(config.USE_PAYPAL)
        out["manual_old_booking"] = bool(
            booking.payment_type == "PREPAID"
            and session.scalar(select(Payment.id).where(Payment.booking_id == booking.id)) is None
        )
    return out


def sync_offer_from_disruption(session: Session, decision, booking: Booking) -> BookingBackup | None:
    """Attach/sync a single rebook offer when a disruption occurs without auto-rebooking (Q2)."""
    trip = session.get(Trip, booking.trip_id)
    if trip is None:
        return None
    now = utcnow()
    existing = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == booking.id))
    prev_price = existing.price if existing is not None else None

    opt = None
    if decision.chosen_json:
        opt = json.loads(decision.chosen_json)
    elif decision.options_json:
        opts = json.loads(decision.options_json)
        if opts:
            allowed = [o for o in opts if o.get("allowed") or o.get("within_guardrail")]
            opt = min(allowed, key=lambda o: float(o["total_cost"])) if allowed else min(opts, key=lambda o: float(o["total_cost"]))

    if opt is None:
        return prepare_backup(session, booking.id, force_refresh=True, for_offer=True, decision_id=decision.id)

    verdict = opt.get("verdict") or {}
    allowed_flag = verdict.get("allowed")
    if allowed_flag is None:
        allowed_flag = opt.get("allowed")
    if allowed_flag is None:
        allowed_flag = opt.get("within_guardrail", False)
    reason_text = str(verdict.get("reason") or opt.get("guardrail_note") or opt.get("note") or "")
    travel_date = _extract_travel_date(booking, trip)

    row = existing or BookingBackup(
        booking_id=booking.id,
        member_id=decision.member_id,
        trip_id=booking.trip_id,
        paypal_request_key=uuid.uuid4().hex,
    )
    row.paypal_request_key = uuid.uuid4().hex
    row.decision_id = decision.id
    row.status = "OFFERED"
    row.option_label = str(opt.get("label") or decision.chosen_label or "")[:200]
    row.option_json = json.dumps(opt)
    row.travel_date = travel_date
    row.departure_time = _option_time(opt, opt.get("kind") or booking.kind)
    row.price = float(opt["total_cost"])
    row.previous_price = prev_price
    row.source = opt.get("source") or "simulated"
    row.within_limit = bool(allowed_flag)
    row.limit_reason = reason_text
    row.provider_error = None
    row.checked_at = now
    row.expires_at = now + timedelta(minutes=OFFER_TTL_MINUTES)
    session.add(row)
    session.flush()
    return row


def get_or_refresh_offer(session: Session, booking_id: str, *, force_refresh: bool = False) -> BookingBackup | None:
    """Return an active offer for a cancelled/disrupted booking, re-checking if missing or expired."""
    row = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == booking_id))
    now = utcnow()
    needs_refresh = (
        force_refresh
        or row is None
        or row.status in ("READY", "DECLINED", "EXPIRED", "FAILED")
        or (row.status == "OFFERED" and row.expires_at is not None and now > row.expires_at)
    )
    if needs_refresh and (row is None or row.status != "ACCEPTED"):
        return prepare_backup(session, booking_id, force_refresh=True, for_offer=True)
    return row


def decline_offer(session: Session, booking_id: str) -> BookingBackup | None:
    """Mark offer declined on 'No, keep it cancelled' or box close (never books or charges)."""
    row = session.scalar(select(BookingBackup).where(BookingBackup.booking_id == booking_id))
    if row is None or row.status == "ACCEPTED":
        return row
    row.status = "DECLINED"
    session.flush()
    return row


def main_leg_booking(bookings: list[Booking]) -> Booking | None:
    """Q1 whole-trip cancel: offer rebooking for the main flight/train leg only."""
    return (
        next((b for b in bookings if b.kind == "FLIGHT"), None)
        or next((b for b in bookings if b.kind == "TRAIN"), None)
    )
