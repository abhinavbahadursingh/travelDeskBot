"""Supplier protocol: the only door to an airline/consolidator API.

Nothing outside `traveldesk.ops.supplier` may call LetsFG/TBO directly. Every
call goes through `logged_call`, which writes one log line with the trace_id,
operation, duration and outcome.

The value types here are supplier-neutral. Callers read an offer's `legs`,
`conditions`, `fare_paise`, `adults` and `currency`. Only the adapter that made an
offer's `raw` may read `raw` (its shape is that supplier's own). Code that still
needs the old LetsFG-shaped dict goes through `compat.as_offer_dict` for now.

How a supplier is paid is not part of `Supplier`: `payment_mode(supplier)` says
"pay_link" (the supplier hands back a pay page) or "wallet" (it draws on a prepaid
agency balance, and the supplier also implements `Prepaid`).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

log = logging.getLogger("traveldesk.ops.supplier")

T = TypeVar("T")


class SupplierError(RuntimeError):
    """The supplier refused or failed. `retryable` = safe to try again later with the same key.

    code "allowance": the account's search quota is used up for now (LetsFG answers HTTP 402
    or 429); round trips stop the extra one-way searches for a while (fare_choice.note_search).
    `http_status`: the supplier's HTTP status, when the failure had one."""

    def __init__(
        self, message: str, *, code: str = "error", retryable: bool = False, http_status: int | None = None
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.http_status = http_status


class SupplierUnsupported(NotImplementedError):
    """This supplier has no such operation (e.g. LetsFG has no hold or cancel API)."""


def new_trace_id() -> str:
    return uuid.uuid4().hex


def logged_call[T](supplier: str, op: str, trace_id: str, fn: Callable[[], T], **ctx: Any) -> T:
    """Run one supplier call and log it. Context values must not contain passenger PII."""
    start = time.monotonic()
    try:
        result = fn()
    except SupplierUnsupported:
        log.info("supplier=%s op=%s trace_id=%s outcome=unsupported %s", supplier, op, trace_id, ctx)
        raise
    except Exception as e:
        ms = int((time.monotonic() - start) * 1000)
        log.warning(
            "supplier=%s op=%s trace_id=%s outcome=error ms=%d error=%s %s",
            supplier,
            op,
            trace_id,
            ms,
            type(e).__name__,
            ctx,
        )
        raise
    ms = int((time.monotonic() - start) * 1000)
    log.info("supplier=%s op=%s trace_id=%s outcome=ok ms=%d %s", supplier, op, trace_id, ms, ctx)
    return result


# --- value types (supplier-neutral; money in paise, times aware UTC) --------


@dataclass(frozen=True)
class SearchQuery:
    origin: str
    destination: str
    depart_date: date
    return_date: date | None = None
    adults: int = 1
    cabin: str = "economy"


RuleLevel = Literal["allowed", "allowed_with_fee", "not_allowed", "unknown"]
BagLevel = Literal["included", "not_included", "unknown"]


@dataclass(frozen=True)
class Segment:
    """One flight. depart_at/arrive_at are aware UTC (None when the airport's zone is unknown);
    depart_local/arrive_local are the airport-local times as the supplier wrote them."""

    origin: str  # IATA
    destination: str
    depart_at: datetime | None = None
    arrive_at: datetime | None = None
    depart_local: str | None = None  # "2026-12-22T22:55:00"
    arrive_local: str | None = None
    carrier: str | None = None  # IATA airline code
    carrier_name: str | None = None
    flight_no: str | None = None  # None when the supplier gave none
    cabin: str | None = None
    duration_s: int | None = None
    # The city the supplier says each airport serves (for the wrong-airport-code check).
    origin_city: str | None = None
    destination_city: str | None = None


@dataclass(frozen=True)
class Leg:
    """One direction of a trip (outbound, or the return of a round-trip fare)."""

    segments: tuple[Segment, ...] = ()
    duration_s: int | None = None  # door to door, when the supplier says

    @property
    def stops(self) -> int:
        return max(len(self.segments) - 1, 0)


@dataclass(frozen=True)
class FareConditions:
    """The fare's rules. "unknown" = the supplier didn't say (never guessed)."""

    refund: RuleLevel = "unknown"  # before departure
    change: RuleLevel = "unknown"
    refund_penalty_paise: int | None = None
    change_fee_paise: int | None = None
    checked_bag: BagLevel = "unknown"
    carry_on: BagLevel = "unknown"
    fare_family: str | None = None
    self_transfer: bool = False  # separate tickets: bags collected and checked in again
    seller: str | None = None


@dataclass(frozen=True)
class Offer:
    supplier: str
    offer_id: str
    search_id: str | None
    route: str  # "DEL-BOM"
    depart_at: datetime | None
    arrive_at: datetime | None
    fare_paise: int  # INR paise, for all `adults` travellers
    carrier: str | None = None
    flight_no: str | None = None
    refundable: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    legs: tuple[Leg, ...] = ()
    conditions: FareConditions = FareConditions()
    adults: int = 1
    currency: str = "INR"  # what the supplier quoted in; fare_paise is always INR

    @property
    def segments(self) -> tuple[Segment, ...]:
        return tuple(s for leg in self.legs for s in leg.segments)

    def signature(self) -> tuple[tuple[str, str, str, str, str], ...]:
        """Same shape as booking.flight_scope.signature: identifies the same flights across
        two searches (offer ids differ). (carrier, flight_no, origin, destination, local dep[:16])."""
        return tuple(
            (s.carrier or "", s.flight_no or "", s.origin, s.destination, (s.depart_local or "")[:16])
            for s in self.segments
        )


@dataclass(frozen=True)
class SearchResult:
    """One search's offers, plus what the search said about all of them. Iterates, indexes
    and counts like its offers, so code that took the old list[Offer] still works.

    search_id: the supplier's id for the search (None when it has none); every offer also
    carries it. currency: what the supplier quoted in (fare_paise is always INR)."""

    offers: tuple[Offer, ...] = ()
    search_id: str | None = None
    currency: str = "INR"

    def __iter__(self) -> Iterator[Offer]:
        return iter(self.offers)

    def __len__(self) -> int:
        return len(self.offers)

    def __getitem__(self, i: int) -> Offer:
        return self.offers[i]


def _ts(v: Any) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _segment_to_json(s: Segment) -> dict[str, Any]:
    return {
        "origin": s.origin,
        "destination": s.destination,
        "depart_at": _iso(s.depart_at),
        "arrive_at": _iso(s.arrive_at),
        "depart_local": s.depart_local,
        "arrive_local": s.arrive_local,
        "carrier": s.carrier,
        "carrier_name": s.carrier_name,
        "flight_no": s.flight_no,
        "cabin": s.cabin,
        "duration_s": s.duration_s,
        "origin_city": s.origin_city,
        "destination_city": s.destination_city,
    }


def _segment_from_json(d: dict[str, Any]) -> Segment:
    return Segment(
        origin=d["origin"],
        destination=d["destination"],
        depart_at=_ts(d.get("depart_at")),
        arrive_at=_ts(d.get("arrive_at")),
        depart_local=d.get("depart_local"),
        arrive_local=d.get("arrive_local"),
        carrier=d.get("carrier"),
        carrier_name=d.get("carrier_name"),
        flight_no=d.get("flight_no"),
        cabin=d.get("cabin"),
        duration_s=d.get("duration_s"),
        origin_city=d.get("origin_city"),
        destination_city=d.get("destination_city"),
    )


def _conditions_to_json(c: FareConditions) -> dict[str, Any]:
    return {
        "refund": c.refund,
        "change": c.change,
        "refund_penalty_paise": c.refund_penalty_paise,
        "change_fee_paise": c.change_fee_paise,
        "checked_bag": c.checked_bag,
        "carry_on": c.carry_on,
        "fare_family": c.fare_family,
        "self_transfer": c.self_transfer,
        "seller": c.seller,
    }


def _conditions_from_json(d: dict[str, Any] | None) -> FareConditions:
    if not d:
        return FareConditions()
    return FareConditions(
        refund=d.get("refund") or "unknown",
        change=d.get("change") or "unknown",
        refund_penalty_paise=d.get("refund_penalty_paise"),
        change_fee_paise=d.get("change_fee_paise"),
        checked_bag=d.get("checked_bag") or "unknown",
        carry_on=d.get("carry_on") or "unknown",
        fare_family=d.get("fare_family"),
        self_transfer=bool(d.get("self_transfer")),
        seller=d.get("seller"),
    )


def offer_to_json(o: Offer) -> dict[str, Any]:
    """Offer → JSON-safe dict, stored on the booking so the watchdog can re-check it later."""
    return {
        "supplier": o.supplier,
        "offer_id": o.offer_id,
        "search_id": o.search_id,
        "route": o.route,
        "depart_at": _iso(o.depart_at),
        "arrive_at": _iso(o.arrive_at),
        "fare_paise": o.fare_paise,
        "carrier": o.carrier,
        "flight_no": o.flight_no,
        "refundable": o.refundable,
        "raw": o.raw,
        "legs": [
            {"segments": [_segment_to_json(s) for s in leg.segments], "duration_s": leg.duration_s}
            for leg in o.legs
        ],
        "conditions": _conditions_to_json(o.conditions),
        "adults": o.adults,
        "currency": o.currency,
    }


def offer_from_json(d: dict[str, Any]) -> Offer:
    """Also loads offer_json rows stored before legs/conditions/adults/currency existed."""
    return Offer(
        supplier=d["supplier"],
        offer_id=d["offer_id"],
        search_id=d.get("search_id"),
        route=d["route"],
        depart_at=_ts(d.get("depart_at")),
        arrive_at=_ts(d.get("arrive_at")),
        fare_paise=int(d["fare_paise"]),
        carrier=d.get("carrier"),
        flight_no=d.get("flight_no"),
        refundable=d.get("refundable"),
        raw=d.get("raw") or {},
        legs=tuple(
            Leg(
                segments=tuple(_segment_from_json(s) for s in leg.get("segments") or []),
                duration_s=leg.get("duration_s"),
            )
            for leg in d.get("legs") or []
        ),
        conditions=_conditions_from_json(d.get("conditions")),
        adults=int(d.get("adults") or 1),
        currency=d.get("currency") or "INR",
    )


@dataclass(frozen=True)
class PriceQuote:
    available: bool
    fare_paise: int | None
    depart_at: datetime | None = None
    arrive_at: datetime | None = None
    offer: Offer | None = None  # the bookable offer at this price, when the supplier returns one


@dataclass(frozen=True)
class TravelerDetails:
    """What a supplier needs to issue a ticket. Built from the profile right before booking."""

    slack_id: str
    given_name: str
    family_name: str
    email: str
    phone: str
    extra: dict[str, Any] = field(default_factory=dict, repr=False)  # DOB, passport, address… (PII)


@dataclass(frozen=True)
class BookingResult:
    """Outcome of book()/get_booking().

    state: ticketed | held | pending (accepted, ticket not issued yet) |
           awaiting_payment (pay link given, nothing charged) | failed | cancelled
    """

    state: str
    supplier_ref: str | None
    pnr: str | None = None
    fare_paise: int | None = None
    depart_at: datetime | None = None
    arrive_at: datetime | None = None
    pay_url: str | None = None
    pay_expires_at: datetime | None = None  # when the pay link stops working, if the supplier says
    message: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    hold_expires_at: datetime | None = None  # state "held": when the supplier drops the hold
    invoice_no: str | None = None  # from the supplier, when its booking API returns one
    invoice_amount_paise: int | None = None
    gst_no: str | None = None  # GSTIN the invoice is billed to


@dataclass(frozen=True)
class CancelResult:
    cancelled: bool
    refund_paise: int | None = None
    message: str = ""
    pending: bool = False  # accepted, but the supplier settles it later (poll for the refund)
    supplier_ref: str | None = None  # the cancellation's own reference, when the supplier gives one


@runtime_checkable
class Supplier(Protocol):
    name: str
    supports_hold: bool

    def search(self, q: SearchQuery, *, trace_id: str) -> SearchResult:
        """Raises SupplierError when the search itself failed (code "allowance": out of quota)."""
        ...

    def price_check(self, offer: Offer, *, trace_id: str, exact: bool = False) -> PriceQuote:
        """Current price for this flight, with a fresh bookable `offer` when the supplier has one.

        exact=True: only the same carrier, flight number(s) and departure time (for booking).
        exact=False: may also return the same flight numbers at a new time (the watchdog uses that
        to notice schedule changes).
        """
        ...

    def hold(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        """Reserve without ticketing. Raise SupplierUnsupported if `supports_hold` is False."""
        ...

    def book(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        """Book and ticket. Same idempotency_key twice must never create two bookings."""
        ...

    def requote_hold(self, supplier_ref: str, offer: Offer, *, trace_id: str) -> BookingResult:
        """Move a held booking to the fare in `offer` (same flight, lower price).

        Returns the held booking at its new fare. SupplierUnsupported where holds don't exist.
        """
        ...

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> BookingResult:
        """Current state. depart_at/arrive_at are set when the supplier reports schedule times."""
        ...

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult: ...


PaymentMode = Literal["pay_link", "wallet"]


@runtime_checkable
class Prepaid(Protocol):
    """A supplier that books against a prepaid agency balance (payment_mode "wallet")."""

    def wallet_balance_paise(self, *, trace_id: str) -> int: ...


def payment_mode(supplier: object) -> str:
    """How bookings with this supplier are paid: "pay_link" (the default) or "wallet"."""
    return getattr(supplier, "payment_mode", "pay_link")
