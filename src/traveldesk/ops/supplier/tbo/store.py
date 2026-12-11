"""DB tables for the flight booking sessions, TBO tokens, the TBO API log and the sector cache.

All ops_* so Alembic manages them (migration 0011). Money in paise, times aware UTC.
Passenger details are stored encrypted (TRAVELDESK_DATA_KEY, the same key as secure_store).
"""

from __future__ import annotations

import enum
import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from traveldesk.ops.models import Base, UTCDateTime, _enum
from traveldesk.ops.units import utcnow


class FlightState(enum.StrEnum):
    SEARCHED = "searched"
    QUOTED = "quoted"
    HOLDING = "holding"  # Book call in flight (may take 300 s; never retried)
    HELD = "held"  # PNR on hold until LastTicketDate
    PAYMENT_CAPTURED = "payment_captured"
    TICKETING = "ticketing"  # Ticket call in flight or outcome being reconciled
    PRICE_CHANGED = "price_changed"  # TBO changed the price at Book/Ticket: the user must accept
    TICKETED = "ticketed"
    FAILED = "failed"
    NEEDS_MANUAL_REVIEW = "needs_manual_review"
    RELEASED = "released"  # hold released (ReleasePNRRequest)
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    REISSUED = "reissued"  # replaced by a reissue session (same PNR, new BookingId)


class FlightSession(Base):
    """One booking through one PNR. A domestic normal return is two sessions (OB, IB) that share
    `trip_key`. Created before any booking call, with a unique idempotency key."""

    __tablename__ = "ops_flight_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    provider: Mapped[str] = mapped_column(String(16), default="tbo")
    trip_key: Mapped[str] = mapped_column(String(64), index=True)
    direction: Mapped[str] = mapped_column(String(4), default="ALL")  # OB | IB | ALL
    request_id: Mapped[int | None] = mapped_column(ForeignKey("ops_requests.id"), index=True)
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("ops_bookings.id"), index=True)
    org_id: Mapped[int | None] = mapped_column(Integer)
    user_ref: Mapped[str | None] = mapped_column(String(64))  # who asked (Slack id, web user…)
    channel: Mapped[str | None] = mapped_column(String(16))  # slack | web | whatsapp | cli

    state: Mapped[FlightState] = mapped_column(
        _enum(FlightState, "flight_state"), default=FlightState.SEARCHED
    )
    state_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    journey_type: Mapped[int] = mapped_column(Integer)
    is_lcc: Mapped[bool | None] = mapped_column(Boolean)
    is_ndc: Mapped[bool | None] = mapped_column(Boolean)
    is_international: Mapped[bool] = mapped_column(Boolean, default=False)
    airline_code: Mapped[str | None] = mapped_column(String(3))
    route: Mapped[str] = mapped_column(String(64))  # "DEL-BOM"
    depart_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    search_json: Mapped[dict[str, Any]] = mapped_column(JSON)  # neutral FlightSearch, to re-run
    signature_json: Mapped[list[Any]] = mapped_column(JSON)  # the chosen flight(s), for re-matching
    pax_key: Mapped[str] = mapped_column(String(64))  # hash of names + types (duplicate check)

    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    trace_created_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    result_index: Mapped[str | None] = mapped_column(Text)  # special return: "OB,IB"
    quote_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # requirements + fares
    ssr_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # chosen SSRs (no PII)
    pax_enc: Mapped[str | None] = mapped_column(Text)  # encrypted passenger list

    published_fare_paise: Mapped[int | None] = mapped_column(BigInteger)
    offered_fare_paise: Mapped[int | None] = mapped_column(BigInteger)
    commission_paise: Mapped[int | None] = mapped_column(BigInteger)
    plb_paise: Mapped[int | None] = mapped_column(BigInteger)
    incentive_paise: Mapped[int | None] = mapped_column(BigInteger)
    additional_txn_fee_paise: Mapped[int | None] = mapped_column(BigInteger)
    tds_paise: Mapped[int | None] = mapped_column(BigInteger)
    gst_paise: Mapped[int | None] = mapped_column(BigInteger)
    net_payable_paise: Mapped[int | None] = mapped_column(BigInteger)
    ssr_total_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    markup_paise: Mapped[int] = mapped_column(BigInteger, default=0)
    customer_price_paise: Mapped[int | None] = mapped_column(BigInteger)
    margin_paise: Mapped[int | None] = mapped_column(BigInteger)
    airline_remark: Mapped[str | None] = mapped_column(String(300))
    # What the user agreed to pay (and the payment source authorised); TBO must not exceed it.
    authorised_paise: Mapped[int | None] = mapped_column(BigInteger)
    pending_price_paise: Mapped[int | None] = mapped_column(BigInteger)  # PRICE_CHANGED: TBO's new total
    price_change_accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    payment_source: Mapped[str | None] = mapped_column(String(32))
    payment_ref: Mapped[str | None] = mapped_column(String(128))

    tbo_booking_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    pnr: Mapped[str | None] = mapped_column(String(16), index=True)
    last_ticket_date: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ticket_numbers: Mapped[list[Any] | None] = mapped_column(JSON)
    book_calls: Mapped[int] = mapped_column(Integer, default=0)
    ticket_calls: Mapped[int] = mapped_column(Integer, default=0)
    call_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # in-flight Book/Ticket
    outcome_unknown: Mapped[bool] = mapped_column(Boolean, default=False)  # timed out: reconcile
    last_error: Mapped[str | None] = mapped_column(Text)
    review_reason: Mapped[str | None] = mapped_column(Text)

    change_request_id: Mapped[int | None] = mapped_column(BigInteger)
    refund_paise: Mapped[int | None] = mapped_column(BigInteger)
    cancellation_charge_paise: Mapped[int | None] = mapped_column(BigInteger)
    reissued_from_id: Mapped[int | None] = mapped_column(ForeignKey("ops_flight_sessions.id"))

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    transitions: Mapped[list[FlightTransition]] = relationship(back_populates="session")


class FlightTransition(Base):
    __tablename__ = "ops_flight_transitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("ops_flight_sessions.id"), index=True)
    from_state: Mapped[str | None] = mapped_column(String(32))
    to_state: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(300), default="")
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    session: Mapped[FlightSession] = relationship(back_populates="transitions")


class TboToken(Base):
    """One TokenId per calendar day, shared by every process. `generation` moves on only when TBO
    rejects the token (ErrorCode 6). A row in status "pending" is a lease: one process is
    authenticating and the others wait for it."""

    __tablename__ = "ops_tbo_tokens"
    __table_args__ = (UniqueConstraint("day", "generation", name="uq_ops_tbo_tokens_day_generation"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[date] = mapped_column(Date)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | ok | invalid
    token_id: Mapped[str | None] = mapped_column(String(128))
    agency_id: Mapped[int | None] = mapped_column(BigInteger)
    member_id: Mapped[int | None] = mapped_column(BigInteger)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TboApiLog(Base):
    """Every TBO request/response, secrets and passenger PII redacted."""

    __tablename__ = "ops_tbo_api_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("ops_flight_sessions.id"), index=True)
    method: Mapped[str] = mapped_column(String(40))
    trace_id: Mapped[str | None] = mapped_column(String(64), index=True)
    tbo_booking_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    pnr: Mapped[str | None] = mapped_column(String(16))
    request_json: Mapped[str | None] = mapped_column(Text)
    response_json: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(String(16))  # ok | error | timeout | network
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TboSector(Base):
    """GetAirlineSectorList cache (refreshed daily)."""

    __tablename__ = "ops_tbo_sectors"
    __table_args__ = (
        UniqueConstraint("airline_code", "origin", "destination", name="uq_ops_tbo_sectors_route"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    airline_code: Mapped[str] = mapped_column(String(3))
    origin: Mapped[str] = mapped_column(String(3))
    destination: Mapped[str] = mapped_column(String(3))
    refreshed_on: Mapped[date] = mapped_column(Date)


# --- passenger encryption -------------------------------------------------------------------


def encrypt_json(value: Any) -> str:
    from traveldesk.storage.secure_store import _fernet

    return _fernet().encrypt(json.dumps(value, default=str).encode()).decode()


def decrypt_json(token: str | None) -> Any:
    if not token:
        return None
    from traveldesk.storage.secure_store import _fernet

    return json.loads(_fernet().decrypt(token.encode()))
