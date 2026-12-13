"""Database tables. Flat on purpose so Tableau can read them without joins gymnastics."""
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Member(Base):
    __tablename__ = "members"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    auth_user_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True, nullable=True)
    name: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(20))
    home_city: Mapped[str] = mapped_column(String(60))
    budget_level: Mapped[str] = mapped_column(String(10))  # low | medium | high
    alert_channel: Mapped[str] = mapped_column(String(10))  # SMS | Email | Push
    consent_autorebook: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_history: Mapped[bool] = mapped_column(Boolean, default=False)


class Trip(Base):
    __tablename__ = "trips"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    member_id: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(120))
    purpose_type: Mapped[str] = mapped_column(String(30))  # temple | business | monument
    purpose_place: Mapped[str] = mapped_column(String(80))
    destination_city: Mapped[str] = mapped_column(String(60))
    envelope: Mapped[float] = mapped_column(Float)  # original total budget
    pool_credit: Mapped[float] = mapped_column(Float, default=0.0)  # savings released so far


class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[str] = mapped_column(String(30), primary_key=True)
    trip_id: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(10))  # FLIGHT | TRAIN | HOTEL | BUS
    payment_type: Mapped[str] = mapped_column(String(12))  # PREPAID | PAY_AFTER
    amount: Mapped[float] = mapped_column(Float)
    # What the very first booking cost. Ceilings are always derived from this, so a chain of
    # rebookings can never creep upward one step at a time.
    baseline_amount: Mapped[float] = mapped_column(Float)
    origin: Mapped[str | None] = mapped_column(String(20), nullable=True)
    destination: Mapped[str | None] = mapped_column(String(20), nullable=True)
    label: Mapped[str] = mapped_column(String(160))
    hotel_area: Mapped[str | None] = mapped_column(String(60), nullable=True)
    distance_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_per_night: Mapped[float | None] = mapped_column(Float, nullable=True)
    nights: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="ACTIVE")  # ACTIVE | REBOOKED
    replaces_id: Mapped[str | None] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BookingHistory(Base):
    """Past stays — this is what Tableau analyses to learn where a member likes to stay."""
    __tablename__ = "booking_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = mapped_column(String(20))
    city: Mapped[str] = mapped_column(String(60))
    purpose_type: Mapped[str] = mapped_column(String(30))
    purpose_place: Mapped[str] = mapped_column(String(80))
    hotel_name: Mapped[str] = mapped_column(String(120))
    hotel_area: Mapped[str] = mapped_column(String(60))
    distance_km: Mapped[float] = mapped_column(Float)
    price_per_night: Mapped[float] = mapped_column(Float)
    stayed_on: Mapped[str] = mapped_column(String(10))


class DisruptionEvent(Base):
    __tablename__ = "disruption_events"
    event_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    type: Mapped[str] = mapped_column(String(30))
    member_id: Mapped[str] = mapped_column(String(20))
    trip_id: Mapped[str] = mapped_column(String(20))
    booking_id: Mapped[str] = mapped_column(String(30))
    delay_hours: Mapped[float] = mapped_column(Float, default=0.0)
    demand_spike: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(20), default="simulator")
    detected_at: Mapped[datetime] = mapped_column(DateTime)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Decision(Base):
    __tablename__ = "decisions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(40))
    member_id: Mapped[str] = mapped_column(String(20))
    trip_id: Mapped[str] = mapped_column(String(20))
    booking_id: Mapped[str] = mapped_column(String(30))
    event_type: Mapped[str] = mapped_column(String(30))
    # AUTO_BOOKED | NEEDS_APPROVAL | FALLBACK_OPTIONS | USER_APPROVED | USER_CHOSE | DECLINED
    status: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(10))
    payment_type: Mapped[str] = mapped_column(String(12))
    original_amount: Mapped[float] = mapped_column(Float)
    ceiling: Mapped[float] = mapped_column(Float)
    pool_credit_used: Mapped[float] = mapped_column(Float, default=0.0)
    chosen_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    chosen_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    chosen_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    options_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    notification: Mapped[str] = mapped_column(Text, default="")
    channel: Mapped[str] = mapped_column(String(10), default="Push")
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class Payment(Base):
    """One PayPal payment for one prepaid booking. Amounts always come from the booking row."""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    booking_id: Mapped[str] = mapped_column(String(30))
    trip_id: Mapped[str] = mapped_column(String(20))
    member_id: Mapped[str] = mapped_column(String(20))
    request_key: Mapped[str] = mapped_column(String(40))  # idempotency key for PayPal retries
    amount_inr: Mapped[float] = mapped_column(Float)
    amount_usd: Mapped[float] = mapped_column(Float)
    # CREATED | AUTHORIZED | CAPTURED | VOIDED | REFUNDED
    status: Mapped[str] = mapped_column(String(20), default="CREATED")
    order_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    authorization_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    capture_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    approve_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class PaymentRefund(Base):
    """Every time money went back to the member: a refund of a capture, or a released hold."""
    __tablename__ = "payment_refunds"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_id: Mapped[int] = mapped_column(Integer)
    booking_id: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(10))  # REFUND | VOID
    amount_inr: Mapped[float] = mapped_column(Float)
    amount_usd: Mapped[float] = mapped_column(Float)
    paypal_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="COMPLETED")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class VaultToken(Base):
    """A member's saved PayPal (consent for auto-rebooking). The token is a secret: it never goes into an API response or a log."""
    __tablename__ = "vault_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = mapped_column(String(20))
    vault_id: Mapped[str] = mapped_column(String(80))
    paypal_customer_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class VaultSetup(Base):
    """Remembers which member started a PayPal save, so the return page can't be abused."""
    __tablename__ = "vault_setups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    setup_id: Mapped[str] = mapped_column(String(80))
    member_id: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(12), default="PENDING")  # PENDING | DONE
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ChatThread(Base):
    """Binds a travel-agent / chat thread_id permanently to the member who created it."""
    __tablename__ = "chat_threads"
    thread_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    member_id: Mapped[str] = mapped_column(String(20), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BookingBackup(Base):
    """Proactive rebooking backup option prepared per booking (never a held seat or locked price)."""
    __tablename__ = "booking_backups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    booking_id: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    member_id: Mapped[str] = mapped_column(String(20), index=True)
    trip_id: Mapped[str] = mapped_column(String(20), index=True)
    # READY | OFFERED | PROCESSING | ACCEPTED | DECLINED | EXPIRED | UNAVAILABLE | FAILED
    status: Mapped[str] = mapped_column(String(20), default="READY")
    option_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    option_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    travel_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    departure_time: Mapped[str | None] = mapped_column(String(20), nullable=True)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="simulated")  # live | simulated
    within_limit: Mapped[bool] = mapped_column(Boolean, default=True)
    limit_reason: Mapped[str] = mapped_column(Text, default="")
    provider_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    paypal_request_key: Mapped[str] = mapped_column(String(48))
    decision_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rebooked_booking_id: Mapped[str | None] = mapped_column(String(30), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)