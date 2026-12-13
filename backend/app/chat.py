"""Chat tab: answers a member's questions from their own data and live providers.

Plain keyword intents (English + Hinglish) and live search handling.
Every number in a database reply comes straight from the database and cannot be invented.
Live train and flight schedules are queried from live providers.
"""
import re
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config, guardrail, live_providers, voice
from app.models import Booking, Decision, Member, Trip

SUGGESTIONS = ["How much budget is left?", "What is my auto-rebook limit?", "Why did you pick that?", "Show my bookings"]

INTENTS = {
    "out_of_scope": ("poem", "poetry", "write code", "python", "javascript", "essay", "recipe", "math", "sing a song"),
    "planning": ("ghumne", "suggest", "kuch suggest", "koi bhi trip", "trip plan", "plan a trip", "itinerary", "vacation"),
    "bookings": ("my booking", "my bookings", "meri booking", "meri bookings", "active booking", "show booking", "show my booking"),
    "budget": ("budget", "spent", "left", "kitna", "bacha", "envelope", "pool", "paisa", "paise"),
    "limit": ("limit", "ceiling", "cap", "maximum"),
    "why": ("why", "kyun", "kyu", "reason", "explain", "samjha", "kaise"),
    "settings": ("consent", "permission", "setting", "auto", "alert", "channel", "preference"),
    "train_status": ("is late", "late?", "running late", "running status", "train status"),
    "live_flight": ("flight", "airline", "fly", "flihgt", "plane"),
    "live_train": ("train", "railway", "gaadi", "gadi"),
}


def _inr(x: float) -> str:
    return f"₹{x:,.0f}"


def _detect_intent(text: str) -> str:
    t = text.lower()
    # Check 5-digit train number with late/status
    if re.search(r"\b\d{5}\b", t) and ("late" in t or "status" in t or "running" in t):
        return "train_status"

    for name, words in INTENTS.items():
        if any(w in t for w in words):
            return name

    # Travel movement like "go from ... to ..." or "... to ..." with city names
    if re.search(r"(?:go\s+)?from\s+[a-zA-Z\s]+\s+(?:to|se)\s+[a-zA-Z\s]+", t) or re.search(r"[a-zA-Z\s]+\s+(?:to|se)\s+[a-zA-Z\s]+", t):
        return "live_train"

    return "help"


def _format_train_reply(
    trains: list[dict],
    orig: str,
    dest: str,
    date_display: str,
    lang: str,
) -> tuple[str, bool]:
    """Format RailRadar trains using fast, zero-LLM templates for en-IN, hi-IN, and hi-en."""
    total = len(trains)
    sample = trains[:8]
    shown = len(sample)

    if lang == "hi-IN":
        date_part = f"{date_display} को " if date_display else ""
        count_part = f"{total} में से {shown}" if total > 8 else f"{total}"
        header = f"{date_part}{orig.title()} से {dest.title()} के लिए ये {count_part} trains मिल रही हैं (सबसे पहले वाली ऊपर है):"
        lines = []
        for t in sample:
            day_hi = f" ({t['day_str'].strip('()')})" if t.get("day_str") else ""
            dist_hi = f" (distance {t['distance_label']})" if t.get("distance_label") else ""
            lines.append(
                f"• {t.get('title', t.get('name', 'Train'))}: {t.get('origin', orig)} से {t.get('departure_time', 'N/A')} पर departure है, "
                f"और {t.get('arrival_time', 'N/A')}{day_hi} पर {t.get('destination', dest)} arrival है। Total time {t.get('duration', 'N/A')}{dist_hi}।"
            )
        note = "\n\nNote: Live schedule और delay के लिए RailRadar check कर सकते हैं। Ticket का fare और seat availability IRCTC पर ही confirm करनी होगी।"
        return header + "\n" + "\n".join(lines) + note, True

    if lang == "hi-en":
        date_part = f"{date_display} ko " if date_display else ""
        count_part = f"{total} mein se {shown}" if total > 8 else f"{total}"
        header = f"{date_part}{orig.title()} se {dest.title()} ke liye ye {count_part} trains mil rahi hain (pehle wali upar hai):"
        lines = []
        for t in sample:
            day_hn = f" ({t['day_str'].strip('()')})" if t.get("day_str") else ""
            dist_hn = f" (distance {t['distance_label']})" if t.get("distance_label") else ""
            lines.append(
                f"• {t.get('title', t.get('name', 'Train'))}: {t.get('origin', orig)} se {t.get('departure_time', 'N/A')} par departure hai, "
                f"aur {t.get('arrival_time', 'N/A')}{day_hn} par {t.get('destination', dest)} arrival hai. Total time {t.get('duration', 'N/A')}{dist_hn}."
            )
        note = "\n\nNote: Live schedule aur delay ke liye aap RailRadar check kar sakte hain. Ticket ka fare aur seat availability IRCTC par hi confirm karni padegi."
        return header + "\n" + "\n".join(lines) + note, True

    date_label = f" on {date_display}" if date_display else ""
    count_hdr = f"showing 8 of {total} trains" if total > 8 else f"found {total} train{'s' if total > 1 else ''}"
    header = f"Trains from {orig.title()} to {dest.title()}{date_label} ({count_hdr}, soonest first):"
    lines = [f"• {t['summary_line']}" for t in sample]
    note = "\n\nNote: RailRadar provides live schedules and delays. Fares and seat availability must be verified on IRCTC."
    return header + "\n" + "\n".join(lines) + note, lang == "en-IN"


def _format_flight_reply(
    flights: list[dict],
    orig: str,
    dest: str,
    date_display: str,
    lang: str,
) -> tuple[str, bool]:
    """Format HasData flights using fast, zero-LLM templates for en-IN, hi-IN, and hi-en."""
    total = len(flights)
    sample = flights[:8]
    shown = len(sample)

    if lang == "hi-IN":
        date_part = f"{date_display} को " if date_display else ""
        count_part = f"{total} में से {shown}" if total > 8 else f"{total}"
        header = f"{date_part}{orig.title()} से {dest.title()} के लिए ये {count_part} flights मिल रही हैं (सबसे पहले वाली ऊपर है):"
        lines = []
        for f in sample:
            price_part = f" - ₹{f['price']:,.0f}" if f.get("price") else ""
            lines.append(
                f"• {f['name']}: {f.get('departure_time', 'N/A')} पर departure है, "
                f"और {f.get('arrival_time', 'N/A')} पर arrival है ({f.get('duration', 'N/A')}, {f.get('stops_label', '')}){price_part}।"
            )
        return header + "\n" + "\n".join(lines), True

    if lang == "hi-en":
        date_part = f"{date_display} ko " if date_display else ""
        count_part = f"{total} mein se {shown}" if total > 8 else f"{total}"
        header = f"{date_part}{orig.title()} se {dest.title()} ke liye ye {count_part} flights mil rahi hain (pehle wali upar hai):"
        lines = []
        for f in sample:
            price_part = f" - ₹{f['price']:,.0f}" if f.get("price") else ""
            lines.append(
                f"• {f['name']}: {f.get('departure_time', 'N/A')} par departure hai, "
                f"aur {f.get('arrival_time', 'N/A')} par arrival hai ({f.get('duration', 'N/A')}, {f.get('stops_label', '')}){price_part}."
            )
        return header + "\n" + "\n".join(lines), True

    date_label = f" on {date_display}" if date_display else ""
    count_hdr = f"showing 8 of {total} flights" if total > 8 else f"found {total} flight{'s' if total > 1 else ''}"
    header = f"Flights from {orig.title()} to {dest.title()}{date_label} ({count_hdr}, soonest first):"
    lines = []
    for f in sample:
        dep = f.get("departure_time", "N/A")
        arr = f.get("arrival_time", "N/A")
        price_part = f" - ₹{f['price']:,.0f}" if f.get("price") else ""
        lines.append(f"• {f['name']}: departs {dep}, arrives {arr} ({f['duration']}, {f['stops_label']}){price_part}")
    return header + "\n" + "\n".join(lines), lang == "en-IN"


def reply(session: Session, member_id: str, text: str, history: Optional[List[Dict[str, Any]]] = None, extracted: Optional[dict] = None) -> dict:
    member = session.get(Member, member_id)
    if member is None:
        raise ValueError("Unknown member")
    trips = session.scalars(select(Trip).where(Trip.member_id == member_id)).all()
    active = session.scalars(
        select(Booking).where(Booking.trip_id.in_([t.id for t in trips] or [""]), Booking.status == "ACTIVE")
    ).all()
    first = member.name.split()[0]
    ext = extracted or {}
    reply_lang = ext.get("reply_language") or "en-IN"
    if ext.get("train_number"):
        intent = "train_status"
    elif ext.get("route") == "live_search":
        intent = "live_flight" if ext.get("mode") == "flight" else "live_train"
    elif ext.get("route") == "account_question" and any(w in text.lower() for w in ("limit", "लिमिट", "ceiling", "cap", "सीमा", "rebook")):
        intent = "limit"
    elif ext.get("route") == "account_question" and any(w in text.lower() for w in ("booking", "bookings", "बुकिंग")):
        intent = "bookings"
    else:
        intent = _detect_intent(text)

    if intent == "out_of_scope":
        return dict(
            reply="I am Waypoint, your travel disruption concierge. I can only assist with trips, trains, flights, hotels, and disruption rebooking.",
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "planning":
        return dict(
            reply=f"Hi {first}! Looking for a trip? Great budget destinations from your home city {member.home_city} include Jaipur, Agra, Ujjain (temples), and Goa. You can configure and save your new trip in Profile > New trip.",
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "train_status":
        m = re.search(r"\b\d{5}\b", text)
        train_num = ext.get("train_number") or (m.group(0) if m else "")
        if not train_num:
            return dict(
                reply="Please share the 5-digit train number so I can check its live status.",
                suggestions=SUGGESTIONS,
                engine="live",
            )
        res = live_providers.train_live_status(train_num)
        if res.get("error"):
            return dict(
                reply=f"Train {train_num}: {res.get('error')}. You can track live running status directly on NTES/IRCTC.",
                suggestions=SUGGESTIONS,
                engine="live",
            )
        delay_min = res.get("delay_min", 0)
        station = res.get("current_station", "In transit")
        t_name = res.get("train_name") or f"Train {train_num}"
        status = res.get("status", "running")
        delay_text = "running on time" if delay_min == 0 else f"running late by {delay_min} min"
        rep = f"Train {train_num} ({t_name}) is {delay_text}. Currently near {station} (Status: {status})."
        details = {
            "title": f"Train {train_num} ({t_name})",
            "items": [{"label": status, "sub": f"Near {station} · {delay_text}"}],
        }
        return dict(
            reply=rep,
            details=details,
            structured_data={"kind": "train_status", "train_number": train_num, "train_name": t_name, "status": status, "delay_min": delay_min, "current_station": station},
            suggestions=SUGGESTIONS,
            engine="live",
        )

    if intent in ("live_train", "live_flight") or re.search(r"(?:from\s+)?[a-zA-Z\s]+\s+(?:to|se)\s+[a-zA-Z\s]+", text, re.IGNORECASE):
        entities = {} if (ext.get("origin") or ext.get("destination")) else live_providers.extract_travel_entities(text)
        orig = (ext.get("origin") or entities.get("origin") or "").strip()
        dest = (ext.get("destination") or entities.get("destination") or "").strip()
        date_iso = ext.get("date") or entities.get("date") or ""
        date_display = ext.get("date") or entities.get("date_display") or ""
        mode = ext.get("mode") or entities.get("mode") or ("flight" if intent == "live_flight" else "train")
        if mode == "any":
            mode = "train"

        if not orig and not dest:
            return dict(
                reply="Please tell me your origin city, destination city, and travel date.",
                suggestions=SUGGESTIONS,
                engine="live",
            )
        if not orig:
            return dict(
                reply=f"Which city are you travelling from to {dest.title()}?",
                suggestions=SUGGESTIONS,
                engine="live",
            )
        if not dest:
            return dict(
                reply=f"Which city or station would you like to travel to from {orig.title()}?",
                suggestions=SUGGESTIONS,
                engine="live",
            )

        if orig and dest:
            date_label = f" on {date_display}" if date_display else ""

            if mode == "flight":
                res = live_providers.search_flights_live(orig, dest, date_iso)
                flights = res.get("flights", [])
                if flights:
                    rep, is_loc = _format_flight_reply(flights, orig, dest, date_display, reply_lang)
                    details = {
                        "title": f"Flights: {orig.title()} to {dest.title()}" + (f" ({date_display})" if date_display else ""),
                        "items": [
                            {
                                "label": f["name"],
                                "sub": f"{f.get('departure_time', 'N/A')} → {f.get('arrival_time', 'N/A')} · {f.get('duration', '')} · {f.get('stops_label', '')}",
                                "right": _inr(f["price"]) if f.get("price") else "",
                            }
                            for f in flights[:8]
                        ],
                    }
                    return dict(
                        reply=rep,
                        details=details,
                        structured_data={
                            "kind": "live_flights",
                            "origin": orig,
                            "destination": dest,
                            "date": date_display or date_iso,
                            "sort_by": "best / lowest fare",
                            "total_count": len(flights),
                            "flights": flights[:8],
                        },
                        suggestions=SUGGESTIONS,
                        engine="live",
                        already_localized=is_loc,
                    )
                else:
                    err_msg = res.get("error") or f"No flights found from {orig.title()} to {dest.title()}{date_label}."
                    return dict(reply=err_msg, suggestions=SUGGESTIONS, engine="live")

            else:
                # Train search
                res = live_providers.search_trains_live(orig, dest, date_iso)
                trains = res.get("trains", [])
                if trains:
                    rep, is_loc = _format_train_reply(trains, orig, dest, date_display, reply_lang)
                    details = {
                        "title": f"Trains: {orig.title()} to {dest.title()}" + (f" ({date_display})" if date_display else ""),
                        "items": [
                            {
                                "label": t.get("title", t.get("name", "Train")),
                                "sub": f"{t.get('origin', orig)} {t.get('departure_time', '')} → {t.get('destination', dest)} {t.get('arrival_time', '')}{t.get('day_str', '')} · {t.get('duration', '')}",
                                "right": t.get("distance_label", ""),
                            }
                            for t in trains[:8]
                        ],
                        "note": "Check IRCTC for live fares and seat availability.",
                    }
                    return dict(
                        reply=rep,
                        details=details,
                        structured_data={
                            "kind": "live_trains",
                            "origin": orig,
                            "destination": dest,
                            "date": date_display or date_iso,
                            "sort_by": "earliest departure",
                            "total_count": len(trains),
                            "trains": trains[:8],
                        },
                        suggestions=SUGGESTIONS,
                        engine="live",
                        already_localized=is_loc,
                    )
                else:
                    if res.get("had_404"):
                        reply_msg = f"No trains found from {orig.title()} to {dest.title()}{date_label} on RailRadar. Please check alternative dates or verify directly on IRCTC."
                    elif res.get("error"):
                        reply_msg = f"Train search could not be completed ({res['error']}). Please check live train schedules directly on IRCTC."
                    else:
                        reply_msg = f"No trains found from {orig.title()} to {dest.title()}{date_label}. Please verify on IRCTC."
                    return dict(reply=reply_msg, suggestions=SUGGESTIONS, engine="live")

        return dict(
            reply=f"For live travel schedules, please mention origin and destination (e.g. 'trains from delhi to mumbai tomorrow' or 'mumbai se delhi flight friday').",
            suggestions=SUGGESTIONS,
            engine="live",
        )

    if intent == "budget":
        lines = []
        budget_trips = []
        for t in trips:
            spent = sum(b.amount for b in active if b.trip_id == t.id)
            rem = max(0.0, (t.envelope or 0.0) - spent)
            pool = f", {_inr(t.pool_credit)} saved in your trip pool" if t.pool_credit else ""
            lines.append(f"{t.title}: {_inr(spent)} committed against an original budget of {_inr(t.envelope)}{pool}.")
            budget_trips.append({
                "title": t.title,
                "spent_inr": round(spent),
                "envelope_inr": round(t.envelope or 0),
                "remaining_inr": round(rem),
                "pool_credit_inr": round(t.pool_credit or 0),
            })
        return dict(
            reply="\n".join(lines) or "You have no trips yet.",
            structured_data={"kind": "budget", "trips": budget_trips},
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "limit":
        prepaid_mult = guardrail.PREPAID_MULT[member.budget_level]
        pay_later_mult = guardrail.PAY_AFTER_MULT
        trip_by_id = {t.id: t for t in trips}

        booking_limits = []
        detail_items = []
        for b in active:
            t = trip_by_id.get(b.trip_id)
            pool = t.pool_credit if t else 0.0
            lim = guardrail.ceiling_for(b.baseline_amount, b.payment_type, member.budget_level) + pool
            mult = pay_later_mult if b.payment_type == "PAY_AFTER" else prepaid_mult
            booking_limits.append({
                "kind": b.kind.lower(),
                "label": voice._clean_booking_label(b.label),
                "origin": b.origin,
                "destination": b.destination,
                "payment": "pay later" if b.payment_type == "PAY_AFTER" else "prepaid",
                "paid_amount_inr": round(b.amount),
                "auto_rebook_limit_inr": round(lim),
            })
            detail_items.append({
                "label": f"{b.label} ({b.id})",
                "sub": f"{'Pay later' if b.payment_type == 'PAY_AFTER' else 'Prepaid'} · {mult:g}x of {_inr(b.baseline_amount)}",
                "right": _inr(lim),
            })

        structured = {
            "kind": "auto_rebook_limit",
            "auto_rebook_allowed": bool(member.consent_autorebook),
            "budget_level": member.budget_level,
            "prepaid_multiplier": prepaid_mult,
            "pay_later_multiplier": pay_later_mult,
            "bookings": booking_limits,
        }

        if not member.consent_autorebook:
            if reply_lang == "hi-IN":
                fb = "आपकी auto-rebooking अभी off है। कोई भी rebooking करने से पहले हम आपसे पूछेंगे।"
            elif reply_lang == "hi-en":
                fb = "Aapki auto-rebooking abhi off hai. Koi bhi rebooking karne se pehle hum aapse poochenge."
            else:
                fb = "Your auto-rebooking is currently off. We will ask you before making any rebooking."
        elif not booking_limits:
            if reply_lang == "hi-IN":
                fb = f"अभी आपकी कोई active booking नहीं है। Rule के हिसाब से prepaid bookings पर {prepaid_mult:g}x और pay-later पर {pay_later_mult:g}x तक auto-rebooking की limit मिलती है।"
            elif reply_lang == "hi-en":
                fb = f"Abhi aapki koi active booking nahi hai. Rule ke hisaab se prepaid bookings par {prepaid_mult:g}x aur pay-later par {pay_later_mult:g}x tak auto-rebooking ki limit milti hai."
            else:
                fb = f"You have no active bookings right now. With your profile, prepaid bookings can auto-rebook up to {prepaid_mult:g}x the price and pay-later bookings up to {pay_later_mult:g}x."
        else:
            parts_en = [f"{x['label'] or x['kind']} up to {_inr(x['auto_rebook_limit_inr'])}" for x in booking_limits]
            if reply_lang == "hi-IN":
                fb = "आपकी auto-rebooking limit: " + ", ".join(parts_en) + "।"
            elif reply_lang == "hi-en":
                fb = "Aapki auto-rebooking limit: " + ", ".join(parts_en) + "."
            else:
                fb = "Your auto-rebooking limits are " + ", ".join(parts_en) + "."

        details = {"title": "Auto-rebook limits", "items": detail_items} if detail_items else None
        return dict(
            reply=fb,
            details=details,
            structured_data=structured,
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "why":
        d = session.scalar(select(Decision).where(Decision.member_id == member_id).order_by(Decision.id.desc()))
        if d is None:
            return dict(
                reply="Nothing has been disrupted yet, so there is nothing to explain.",
                structured_data={"kind": "decision", "has_decision": False},
                suggestions=SUGGESTIONS,
                engine="rules",
            )
        return dict(
            reply=f"About '{d.chosen_label or d.kind.lower()}': {d.reasoning}",
            structured_data={
                "kind": "decision",
                "has_decision": True,
                "decision_kind": d.kind.lower(),
                "chosen_label": d.chosen_label or d.kind.lower(),
                "chosen_amount_inr": round(d.chosen_amount) if d.chosen_amount is not None else None,
                "reasoning": d.reasoning,
            },
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "bookings":
        include_cost = voice.user_asked_about_cost(text)
        trips_payload = [
            {
                "title": t.title,
                "bookings": [
                    {
                        "kind": b.kind,
                        "label": b.label,
                        "origin": b.origin,
                        "destination": b.destination,
                        "amount": b.amount,
                        "payment_type": "Pay later" if b.payment_type == "PAY_AFTER" else "Prepaid",
                        "auto_rebook_limit_inr": round(
                            guardrail.ceiling_for(b.baseline_amount, b.payment_type, member.budget_level) + (t.pool_credit or 0.0)
                        ),
                        "nights": b.nights,
                        "hotel_area": b.hotel_area,
                    }
                    for b in active
                    if b.trip_id == t.id
                ],
            }
            for t in trips
        ]
        summary_txt = voice.build_bookings_speech_text(
            trips_payload,
            reply_language=reply_lang,
            include_cost=include_cost,
        )
        if not active:
            return dict(
                reply=summary_txt,
                suggestions=SUGGESTIONS,
                engine="rules",
            )
        details = {
            "title": "Your active bookings",
            "items": [
                {
                    "label": f"{b.label} ({b.id})",
                    "sub": f"{b.kind.title()} · {'Prepaid' if b.payment_type == 'PREPAID' else 'Pay at checkout'} · Auto-rebook limit {_inr(guardrail.ceiling_for(b.baseline_amount, b.payment_type, member.budget_level))}",
                    "right": _inr(b.amount),
                }
                for b in active
            ],
        }
        return dict(
            reply=summary_txt,
            details=details,
            structured_data={"kind": "bookings", "trips": trips_payload, "include_cost": include_cost},
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    if intent == "settings":
        return dict(
            reply=(f"Auto-rebook is {'ON' if member.consent_autorebook else 'OFF'}, budget comfort is {member.budget_level}, "
                   f"alerts go by {member.alert_channel}. You can change these in Profile > Preferences."),
            structured_data={
                "kind": "settings",
                "auto_rebook": bool(member.consent_autorebook),
                "budget_level": member.budget_level,
                "alert_channel": member.alert_channel,
            },
            suggestions=SUGGESTIONS,
            engine="rules")

    if not text.isascii():
        return dict(
            reply="Sorry, I couldn't understand that clearly. Please try again with your travel question.",
            suggestions=SUGGESTIONS,
            engine="rules",
        )

    return dict(
        reply=(f"Hi {first}, I'm Waypoint. I watch your trips and step in when a flight, train or hotel is disrupted. "
               "Ask me about live trains, live flights, your budget, your limits, your bookings, or why I chose something."),
        suggestions=SUGGESTIONS,
        engine="rules")
