# Supplier context pack: traveldesk

Collected 2026-12-10 from branch `feature/travel-policy` (HEAD `db7e253`). Read only: no code was changed.
This is input for designing supplier-neutral models and a hotel supplier interface. It records what exists. It proposes no design.

Paths are relative to the repo root. Line numbers are as of this commit.

---

## 1. Source

### 1.1 `src/traveldesk/ops/supplier/base.py` (verbatim)

`src/traveldesk/ops/supplier/base.py`

```python
"""Supplier protocol: the only door to an airline/consolidator API.

Nothing outside `traveldesk.ops.supplier` may call LetsFG/TBO directly. Every
call goes through `logged_call`, which writes one log line with the trace_id,
operation, duration and outcome.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol, TypeVar, runtime_checkable

log = logging.getLogger("traveldesk.ops.supplier")

T = TypeVar("T")


class SupplierError(RuntimeError):
    """The supplier refused or failed. `retryable` = safe to try again later with the same key."""

    def __init__(self, message: str, *, code: str = "error", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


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


@dataclass(frozen=True)
class Offer:
    supplier: str
    offer_id: str
    search_id: str | None
    route: str  # "DEL-BOM"
    depart_at: datetime | None
    arrive_at: datetime | None
    fare_paise: int
    carrier: str | None = None
    flight_no: str | None = None
    refundable: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


def offer_to_json(o: Offer) -> dict[str, Any]:
    """Offer → JSON-safe dict, stored on the booking so the watchdog can re-check it later."""
    return {
        "supplier": o.supplier,
        "offer_id": o.offer_id,
        "search_id": o.search_id,
        "route": o.route,
        "depart_at": o.depart_at.isoformat() if o.depart_at else None,
        "arrive_at": o.arrive_at.isoformat() if o.arrive_at else None,
        "fare_paise": o.fare_paise,
        "carrier": o.carrier,
        "flight_no": o.flight_no,
        "refundable": o.refundable,
        "raw": o.raw,
    }


def offer_from_json(d: dict[str, Any]) -> Offer:
    def ts(v: Any) -> datetime | None:
        return datetime.fromisoformat(v) if v else None

    return Offer(
        supplier=d["supplier"],
        offer_id=d["offer_id"],
        search_id=d.get("search_id"),
        route=d["route"],
        depart_at=ts(d.get("depart_at")),
        arrive_at=ts(d.get("arrive_at")),
        fare_paise=int(d["fare_paise"]),
        carrier=d.get("carrier"),
        flight_no=d.get("flight_no"),
        refundable=d.get("refundable"),
        raw=d.get("raw") or {},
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


@dataclass(frozen=True)
class CancelResult:
    cancelled: bool
    refund_paise: int | None = None
    message: str = ""


@runtime_checkable
class Supplier(Protocol):
    name: str
    supports_hold: bool

    def search(self, q: SearchQuery, *, trace_id: str) -> list[Offer]: ...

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
```

### 1.2 `src/traveldesk/ops/supplier/__init__.py` (verbatim)

`src/traveldesk/ops/supplier/__init__.py`

```python
"""Supplier layer. `get_supplier()` picks the implementation from SUPPLIER (letsfg | tbo)."""

from __future__ import annotations

from traveldesk.ops.settings import get_settings
from traveldesk.ops.supplier.base import (
    BookingResult,
    CancelResult,
    Offer,
    PriceQuote,
    SearchQuery,
    Supplier,
    SupplierError,
    SupplierUnsupported,
    TravelerDetails,
    new_trace_id,
)

__all__ = [
    "BookingResult",
    "CancelResult",
    "Offer",
    "PriceQuote",
    "SearchQuery",
    "Supplier",
    "SupplierError",
    "SupplierUnsupported",
    "TravelerDetails",
    "get_supplier",
    "new_trace_id",
]


def get_supplier(name: str | None = None) -> Supplier:
    name = (name or get_settings().supplier).lower()
    if name == "letsfg":
        from traveldesk.ops.supplier.letsfg import LetsFGSupplier

        return LetsFGSupplier()
    if name == "tbo":
        from traveldesk.ops.supplier.tbo import TBOSupplier

        return TBOSupplier()
    raise ValueError(f"unknown SUPPLIER {name!r} (letsfg | tbo)")
```

### 1.3 `src/traveldesk/ops/supplier/tbo.py` (verbatim)

`src/traveldesk/ops/supplier/tbo.py`

```python
"""TBO Air API supplier — stub until credentials arrive.

Same interface as LetsFGSupplier, so switching is a SUPPLIER=tbo env change
once these are implemented.

TODO(TBO) — what TBO unlocks that LetsFG cannot do today:
- hold(): TBO "Book" without "Ticket" creates a held PNR (time-limited). Phase 2's
  "held + fare dropped ≥ ₹500 → re-quote" only becomes real with this; on LetsFG no
  booking is ever in `held`.
- Re-quote a held PNR: TBO FareQuote/FareRule on the held itinerary, then release the
  old hold and re-book at the lower fare (needs the hold time limit from the Book response).
- cancel(): TBO SendChangeRequest (cancellation) + GetChangeRequestStatus → refund amount.
  Drives ops_bookings.status ticketed → refund_pending → refunded and a ledger `refund` row.
- Wallet / agency balance: TBO deducts from a prepaid agency balance. Need a balance check
  before book() and a low-balance alert; ledger `debit` should carry TBO's invoice number.
- Invoices + GST: TBO returns invoice number and the GSTIN the ticket was billed under; map
  them into ops_ledger.invoice_no / gst_no (Phase 3 leakage digest relies on these).
- Auth: TBO token from Authenticate (valid for the day) — cache it, refresh on 401.
- Timezones: TBO returns airport-local times; convert with each airport's tz, not IST.
"""

from __future__ import annotations

from traveldesk.ops.supplier.base import (
    BookingResult,
    CancelResult,
    Offer,
    PriceQuote,
    SearchQuery,
    TravelerDetails,
)

_MSG = "TBO Air API is not integrated yet (no credentials). See TODO(TBO) in traveldesk/ops/supplier/tbo.py."


class TBOSupplier:
    name = "tbo"
    supports_hold = True  # TBO supports held PNRs; flip only matters once implemented

    def search(self, q: SearchQuery, *, trace_id: str) -> list[Offer]:
        raise NotImplementedError(_MSG)

    def price_check(self, offer: Offer, *, trace_id: str, exact: bool = False) -> PriceQuote:
        raise NotImplementedError(_MSG)

    def hold(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        raise NotImplementedError(_MSG)

    def book(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        raise NotImplementedError(_MSG)

    def requote_hold(self, supplier_ref: str, offer: Offer, *, trace_id: str) -> BookingResult:
        # TODO(TBO): FareQuote on the new result index; if lower, release the old hold and Book
        # (no Ticket) at the new fare before the old hold's time limit; return the new held ref.
        raise NotImplementedError(_MSG)

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> BookingResult:
        # TODO(TBO): GetBookingDetails → segments' DepTime/ArrTime (airport-local; convert per airport
        # tz) so the watchdog sees schedule changes directly instead of via re-search.
        raise NotImplementedError(_MSG)

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult:
        raise NotImplementedError(_MSG)
```

### 1.4 `src/traveldesk/ops/supplier/letsfg.py` (verbatim)

This file wasn't on the list, but it's the only adapter that implements `Supplier` today. It shows how LetsFG dicts become `Offer` and `BookingResult`.

`src/traveldesk/ops/supplier/letsfg.py`

```python
"""LetsFG supplier: adapts the existing REST client (traveldesk.clients.letsfg_rest) to `Supplier`.

What LetsFG's REST API has: search, book, get_booking. So:
- price_check = re-search the same route/date and find the same flight by signature.
- hold / cancel = SupplierUnsupported (see TODO(TBO) in tbo.py).

LetsFG returns airport-local times with no offset. Times at Indian airports are
read as IST; other airports use their time zone from the airportsdata table
(flight_scope.airport_tz). An airport not in it is left as None rather than
stored wrong.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from traveldesk.ops.supplier.base import (
    BookingResult,
    CancelResult,
    Offer,
    PriceQuote,
    SearchQuery,
    SupplierError,
    SupplierUnsupported,
    TravelerDetails,
    logged_call,
)
from traveldesk.ops.units import IST, as_utc, to_paise

log = logging.getLogger("traveldesk.ops.supplier.letsfg")

_CABIN = {"economy": "M", "premium_economy": "W", "business": "C", "first": "F"}


def _rest():
    # Imported lazily: letsfg_rest imports traveldesk.config, which needs the bot's secrets.
    from traveldesk.clients import letsfg_rest

    return letsfg_rest


def _scope():
    from traveldesk.booking import flight_scope

    return flight_scope


def _segment_time(seg: dict, key: str, side: str) -> datetime | None:
    raw = str(seg.get(key) or "")[:19]
    if not raw:
        return None
    try:
        naive = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if naive.tzinfo is not None:
        return as_utc(naive)
    if _scope().airport_country(seg, side) == "IN":
        return as_utc(naive, naive_tz=IST)
    tz = _scope().airport_tz(seg.get(side))
    return as_utc(naive, naive_tz=tz) if tz else None  # unknown airport: offset unknown


def offer_from_raw(raw: dict, search_id: str | None) -> Offer | None:
    """LetsFG offer dict → Offer. None when it has no id or no usable price."""
    scope = _scope()
    price = scope.offer_price(raw)
    offer_id = raw.get("id") or raw.get("offer_id")
    if price is None or not offer_id:
        return None
    segs = scope.segments(raw)
    ob = raw.get("outbound")
    out_segs = (
        [s for s in (ob.get("segments") or []) if isinstance(s, dict)] if isinstance(ob, dict) else segs
    )
    first, last_out = (out_segs[0], out_segs[-1]) if out_segs else ({}, {})
    route = "-".join(scope.airports(raw)) or "?"
    conditions = raw.get("conditions") if isinstance(raw.get("conditions"), dict) else {}
    refund_rule = str(conditions.get("refund_before_departure") or "").lower()
    refundable = None if not refund_rule else ("not" not in refund_rule)
    return Offer(
        supplier="letsfg",
        offer_id=str(offer_id),
        search_id=search_id,
        route=route,
        depart_at=_segment_time(first, "departure", "origin") if first else None,
        arrive_at=_segment_time(last_out, "arrival", "destination") if last_out else None,
        fare_paise=to_paise(price),
        carrier=first.get("airline"),
        flight_no=first.get("flight_no"),
        refundable=refundable,
        raw=raw,
    )


def _legs(raw: dict) -> tuple[list[dict], list[dict]]:
    ob, ib = raw.get("outbound"), raw.get("inbound")
    if isinstance(ob, dict):
        out = [s for s in ob.get("segments") or [] if isinstance(s, dict)]
        back = [s for s in (ib.get("segments") or [] if isinstance(ib, dict) else []) if isinstance(s, dict)]
        return out, back
    return _scope().segments(raw), []  # flat shape (e.g. rebuilt from a stored signature): one way


def _trip(raw: dict) -> tuple[str, str, str, str | None]:
    """(origin, destination, outbound date, return date) for a re-search, from the segments."""
    out, back = _legs(raw)
    if not out:
        raise SupplierError("offer has no segments to re-check", code="bad_offer")
    origin = str(out[0].get("origin") or "").upper()
    destination = str(out[-1].get("destination") or "").upper()
    date_from = str(out[0].get("departure") or "")[:10]
    return_from = str(back[0].get("departure") or "")[:10] if back else None
    if not (origin and destination and date_from):
        raise SupplierError("offer segments lack airports/dates", code="bad_offer")
    return origin, destination, date_from, return_from or None


def _same_flight(want: tuple, raw: dict) -> bool:
    """Same segments at the same times. A blank flight number on either side matches any."""
    got = _scope().signature(raw)
    if len(got) != len(want):
        return False
    return all(
        (w[0], w[2], w[3], w[4]) == (g[0], g[2], g[3], g[4]) and (not w[1] or not g[1] or w[1] == g[1])
        for w, g in zip(want, got, strict=True)
    )


def _same_flight_numbers(want: tuple, raw: dict) -> bool:
    """Same airline + flight number on every segment (times may differ). Needs flight numbers."""
    got = _scope().signature(raw)
    if len(got) != len(want) or not all(w[1] for w in want):
        return False
    return all((w[0], w[1], w[2], w[3]) == (g[0], g[1], g[2], g[3]) for w, g in zip(want, got, strict=True))


def raw_from_signature(signature: list) -> dict:
    """A minimal LetsFG-shaped offer from the bot's stored pick signature, enough to re-check it."""
    return {
        "segments": [
            {"airline": a, "flight_no": f, "origin": o, "destination": d, "departure": dep}
            for a, f, o, d, dep in (tuple(s) for s in signature or [] if len(s) == 5)
        ]
    }


def offer_from_pick(pick: dict, *, route: str, depart_at: datetime | None, fare_paise: int) -> Offer | None:
    """An Offer from the bot's pick record (search_id, offer_id, flight signature). None without a signature.

    Bookable (search_id + offer_id) and re-checkable (signature) — what the group flow and the
    legacy mirror store.
    """
    raw = raw_from_signature(pick.get("signature") or [])
    if not raw["segments"]:
        return None
    first = raw["segments"][0]
    return Offer(
        supplier="letsfg",
        offer_id=str(pick.get("offer_id") or ""),
        search_id=pick.get("search_id"),
        route=route,
        depart_at=depart_at,
        arrive_at=None,
        fare_paise=fare_paise,
        carrier=first["airline"] or None,
        flight_no=first["flight_no"] or None,
        raw=raw,
    )


_AWAITING_PAYMENT = ("payment_link", "awaiting_payment", "awaiting_approval")
_ENDED = ("need_info", "needs_attention", "not_started", "approval_expired", "expired", "failed")


def _epoch_utc(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), UTC) if value not in (None, "") else None
    except (TypeError, ValueError, OverflowError):
        return None


def _result_from_rest(out: dict, *, ref: str | None) -> BookingResult:
    """letsfg_rest's status dict → BookingResult.

    payment_link / awaiting_payment = LetsFG gave a secure pay page and nothing is charged yet;
    paying it starts the booking under `booking_ref`. Everything still in progress = pending.
    """
    status = out.get("status")
    charged = out.get("charged_amount")
    fare = to_paise(charged) if charged not in (None, "") else None
    if status == "completed":
        state = "ticketed"
    elif status == "cancelled":
        state = "cancelled"
    elif status in _ENDED:
        state = "failed"
    elif status in _AWAITING_PAYMENT:
        state = "awaiting_payment"
    else:
        state = "pending"  # booking_in_progress, authorised, card_issued, awaiting_settlement…
    awaiting = state == "awaiting_payment"
    return BookingResult(
        state=state,
        supplier_ref=out.get("booking_ref") or ref,
        pnr=out.get("pnr"),
        fare_paise=fare,
        pay_url=(out.get("pay_url") or out.get("approve_url")) if awaiting else None,
        pay_expires_at=_epoch_utc(out.get("pay_valid_until")) if awaiting else None,
        message=str(out.get("message") or ""),
        raw={k: v for k, v in out.items() if k != "error_detail"},
    )


class LetsFGSupplier:
    name = "letsfg"
    supports_hold = False

    def search(self, q: SearchQuery, *, trace_id: str) -> list[Offer]:
        def call() -> list[Offer]:
            out = _rest().search_flights(
                origin=q.origin,
                destination=q.destination,
                date_from=q.depart_date.isoformat(),
                return_from=q.return_date.isoformat() if q.return_date else None,
                adults=q.adults,
                cabin_class=_CABIN.get(q.cabin, "M"),
            )
            if out.get("status") != "ok":
                raise SupplierError(str(out.get("message") or "search failed"), code=str(out.get("status")))
            sid = out.get("search_id")
            return [o for o in (offer_from_raw(r, sid) for r in out.get("offers") or []) if o]

        return logged_call(self.name, "search", trace_id, call, route=f"{q.origin}-{q.destination}")

    def price_check(self, offer: Offer, *, trace_id: str, exact: bool = False) -> PriceQuote:
        """Re-search the trip and find the same flight.

        1. Same flights at the same times → current price.
        2. Else the same flight numbers at other times → the schedule moved; the quote carries
           the new times (LetsFG's booking status has no times, so this is how drift shows up).
        3. Else → not available.
        """

        def call() -> PriceQuote:
            want = _scope().signature(offer.raw)
            if not want:
                raise SupplierError("offer has no segments to re-check", code="bad_offer")
            origin, destination, date_from, return_from = _trip(offer.raw)
            out = _rest().search_flights(
                origin=origin, destination=destination, date_from=date_from, return_from=return_from
            )
            if out.get("status") != "ok":
                raise SupplierError(
                    str(out.get("message") or "search failed"), code="search_failed", retryable=True
                )
            raws = out.get("offers") or []
            for matcher in (_same_flight,) if exact else (_same_flight, _same_flight_numbers):
                hits = [
                    o
                    for o in (offer_from_raw(r, out.get("search_id")) for r in raws if matcher(want, r))
                    if o
                ]
                if hits:
                    best = min(hits, key=lambda o: o.fare_paise)
                    return PriceQuote(True, best.fare_paise, best.depart_at, best.arrive_at, best)
            return PriceQuote(available=False, fare_paise=None)

        return logged_call(self.name, "price_check", trace_id, call, offer_id=offer.offer_id, exact=exact)

    def requote_hold(self, supplier_ref: str, offer: Offer, *, trace_id: str) -> BookingResult:
        def call() -> BookingResult:
            raise SupplierUnsupported("LetsFG has no held bookings to re-quote")

        return logged_call(self.name, "requote_hold", trace_id, call, ref=supplier_ref)

    def hold(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        def call() -> BookingResult:
            raise SupplierUnsupported("LetsFG has no hold API")

        return logged_call(self.name, "hold", trace_id, call)

    def book(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        if not offer.search_id:
            raise SupplierError("LetsFG needs the search_id the offer came from", code="bad_offer")
        passenger: dict[str, Any] = {
            "given_name": traveler.given_name,
            "family_name": traveler.family_name,
            "email": traveler.email,
            "phone": traveler.phone,
            **traveler.extra,
        }

        def call() -> BookingResult:
            out = _rest().book_flight(offer.search_id, offer.offer_id, passenger, idempotency_key)
            return _result_from_rest(out, ref=None)

        return logged_call(self.name, "book", trace_id, call, offer_id=offer.offer_id, key=idempotency_key)

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> BookingResult:
        def call() -> BookingResult:
            out = _rest().get_booking(supplier_ref)
            if out.get("transient"):
                raise SupplierError(str(out.get("message")), code="transient", retryable=True)
            return _result_from_rest(out, ref=supplier_ref)

        return logged_call(self.name, "get_booking", trace_id, call, ref=supplier_ref)

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult:
        def call() -> CancelResult:
            raise SupplierUnsupported("LetsFG has no flight-cancel API; cancel on letsfg.co")

        return logged_call(self.name, "cancel", trace_id, call, ref=supplier_ref)
```

### 1.5 `src/traveldesk/clients/letsfg_rest.py` (public API)

693 lines, which is over the ~600 threshold. So this section gives every public name's full signature and docstring, plus the module constants and the error class.

**Request/response dataclasses or TypedDicts: none.** Every function takes and returns plain `dict`s. The return shapes are documented only in docstrings and in the code. Section 2 shows them with examples.

Module docstring, imports and constants (lines 1–45):

`src/traveldesk/clients/letsfg_rest.py:1-45`

```python
"""LetsFG Developer REST API client (X-API-Key auth).

Base: config.LETSFG_API_BASE (https://letsfg.co/developers/api/v1)
  POST /flights/search
  POST /flights/book
  GET  /flights/bookings/{booking_id}
  POST /hotels/destinations, /hotels/search, /hotels/book;  GET /hotels/booking/{job}
       (used by the trip planner, traveldesk.plan)

/agents/register and /agents/connect-payment are deliberately not called:
both open or fund a billing account and must be done by a human.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from traveldesk import config, timing

log = logging.getLogger("letsfg_rest")
# Same line shape as ops.supplier.logged_call, kept in logs/timing.log.
_timing_log = logging.getLogger("traveldesk.timing")


def _op_name(method: str, path: str) -> str:
    if path == "/flights/search":
        return "search"
    if path == "/flights/book":
        return "book"
    if path.startswith("/flights/bookings/"):
        return "get_booking"
    if path.startswith("/hotels/"):
        return "hotel_" + path.split("/")[2]  # hotel_destinations / _search / _book / _booking
    return f"{method} {path}"


TERMINAL_STATES = ("completed", "failed", "needs_attention")
_RETRYABLE_HTTP = (429, 502, 503, 504)

_http_singleton: httpx.Client | None = None
```

Exception class (lines 63–76), verbatim:

`src/traveldesk/clients/letsfg_rest.py:63-76`

```python
class RestError(RuntimeError):
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self.body = body if isinstance(body, dict) else {}
        code = self.body.get("error") or self.body.get("detail") or ""
        super().__init__(f"LetsFG HTTP {status_code} {code}".strip())

    @property
    def code(self) -> str:
        return str(self.body.get("error") or self.body.get("detail") or "")

    @property
    def text(self) -> str:
        return str(self.body.get("message") or self.body.get("detail") or self.body.get("error") or "")
```

Public functions: signature and docstring (with no docstring, the signature only). Extracted from the file with `ast`:

`src/traveldesk/clients/letsfg_rest.py: public functions`

```python
# line 129
def search_flights(
    origin: str,
    destination: str,
    date_from: str,
    *,
    return_from: str | None = None,
    adults: int = 1,
    cabin_class: str = "M",
    limit: int = 30,
) -> dict:
    """Returns {"status": "ok", "search_id", "offers", "currency"} or an error dict."""


# line 194
def map_passenger(traveller: dict) -> dict:
    """Validated traveller profile → LetsFG REST passenger object."""


# line 221
def book_flight(
    search_id: str, offer_id: str, traveller: dict, idempotency_key: str
) -> dict: ...  # no docstring


# line 279
def payment_link(data: dict, *, booking_id=None, kind: str = "payment_declined") -> dict:
    """A LetsFG answer that says: pay on this secure page and the booking
    starts by itself (status "payment_link"). Works on the 402 book body,
    a failed status with `retry`, and an awaiting_payment status.

    `booking_ref` is the booking that paying starts — poll that one; never
    call /flights/book again for the request."""


# line 324
def get_booking(booking_id: str) -> dict: ...  # no docstring


# line 435
def parse_missing_fields(body) -> list:
    """Exactly which fields LetsFG says are missing, in order, de-duplicated."""


# line 486
def passport_required_for_everyone(message) -> bool:
    """True if LetsFG says a passport is needed for every traveller."""


# line 590
def hotel_city(name: str) -> dict | None:
    """{"city_id", "city_name"} for a place name, or None. Free (not a search)."""


# line 603
def search_hotels(
    city: dict,
    check_in: str,
    check_out: str,
    *,
    adults: int = 1,
    rooms: int | None = None,
    near: str | None = None,
    max_total_price: float | None = None,
    limit: int = 30,
) -> dict:
    """{"status": "ok", "hotels", "currency", "searched_at"} or {"status": "failed", "message"}.
    Prices are in config.CURRENCY, for the whole stay and every room. Without `rooms` LetsFG
    searches one room for the whole party; with 2+ the adults are spread over them."""


# line 648
def room_split(adults: int, rooms: int | None) -> list[int]:
    """Adults per room: as even as possible, one to five rooms, never an empty room."""


# line 655
def book_hotel(body: dict) -> dict:
    """POST /hotels/book. {"status": "started", "job_id", ...} or a refusal:
    {"status": "blocked", "available_from"} (24-hour rule), {"status": "price_changed",
    "change"}, {"status": "failed", "message"}. Retried safely (idempotency_key)."""


# line 685
def get_hotel_booking(job_id: str) -> dict:
    """status: in_progress | succeeded | failed | attention (the last three are final)."""
```

The private helpers that shape every result: `_request` (79–123, HTTP and retries), `_state_to_status` (362–371), `_status_message` (374–386), `_search_error` (491–511), `_error_result` (514–581). The error mappers are copied verbatim in §2.9.

---

## 2. Data shapes LetsFG returns

There are no saved raw HTTP captures in the repo. Each example below comes from a test or fixture; the source is named each time. Long lists are trimmed to 2 items.

### 2.1 Flight search: `search_flights()` return and one offer

Wrapper return (`letsfg_rest.search_flights`, line 166):

```python
{"status": "ok", "search_id": "<str>", "offers": [<raw offer dict>, ...], "currency": "INR"}
# or an error dict, see §2.9: {"status": "failed" | "setup_required", "message", "allowance"?, "http_status"}
```

One raw offer, as it appears inside `offers`. Source: `tests/test_compact_offers.py:26`, `raw_offer()`. Its docstring says: *"Shaped like a real LetsFG /flights/search offer (2026-12-02, DEL-DXB return)."*

```python
{
    "id": "wo_1",
    "price": 44920.0,
    "price_total": 44920.0,
    "currency": "INR",
    "price_formatted": "44920.00 INR",
    "outbound": {
        "segments": [
            {
                "airline": "AI",
                "airline_name": "Air India",
                "flight_no": "AI 512",
                "origin": "DEL",
                "destination": "TRV",
                "origin_city": "x",
                "destination_city": "y",
                "departure": "2026-12-22T22:55:00",
                "arrival": "2026-12-23T02:20:00",
                "duration_seconds": 3600,
                "cabin_class": "",
                "aircraft": "",
                "starlink": None,
            },
            {
                "airline": "AI",
                "airline_name": "Air India",
                "flight_no": "AI 933",
                "origin": "TRV",
                "destination": "DXB",
                "origin_city": "x",
                "destination_city": "y",
                "departure": "2026-12-23T09:00:00",
                "arrival": "2026-12-23T11:35:00",
                "duration_seconds": 3600,
                "cabin_class": "",
                "aircraft": "",
                "starlink": None,
            },
        ],
        "total_duration_seconds": 51000,
        "stopovers": 1,
    },
    "inbound": {
        "segments": [
            {
                "airline": "AI",
                "airline_name": "Air India",
                "flight_no": "",
                "origin": "DXB",
                "destination": "DEL",
                "origin_city": "x",
                "destination_city": "y",
                "departure": "2026-12-29T13:10:00",
                "arrival": "2026-12-29T18:20:00",
                "duration_seconds": 13200,
                "cabin_class": "",
                "aircraft": "",
                "starlink": None,
            },
        ],
        "total_duration_seconds": 13200,
        "stopovers": 0,
    },
    "conditions": {
        "refund_before_departure": "not_allowed",
        "change_before_departure": "allowed_with_fee",
        "checked_bag": "included",
        "carry_on": "included",
        "booking_provider": "Trip.com",
    },
    "booking_url": "https://letsfg.co/en?stage=results&sid=ws_x&offer=wo_1",
    "checkout_url": "https://letsfg.co/en?stage=results&sid=ws_x&offer=wo_1",
    "unlock_url": "https://letsfg.co/developers/api/v1/bookings/unlock",
    "book_url": "https://letsfg.co/developers/api/v1/flights/book",
    "source": "skyscanner_meta",
    "fetched_at": "2026-12-02T10:04:54.187640",
}
```

Notes, taken from the code that reads offers:
- **Times** are airport-local with no offset (see `ops/supplier/letsfg.py` docstring and `flight_scope.airport_tz`).
- **Price** is read as `price_total`, then `price` (`flight_scope.offer_price`). It is per adult: every search is sent with `adults=1` (`policy/service.py:34-37`, `plan/costs.py:9-10`). The planner's `_search_again` is the exception; it passes `adults=passengers`.
- **Segments**: a one-way offer may carry them flat at the top level as `segments` (`flight_scope.segments`, line 74). `raw_from_signature` builds that shape.
- **Other `conditions` keys** the code reads: `fare_family`, `fare_type`, `seller_label`, `self_transfer`, `personal_item`, `seat`, `no_show` / `no_show_policy`, `refund_penalty_amount`, `change_penalty_amount`, `change_fee_amount`.
- **Other offer and segment keys** the code reads: `owner_airline`, `airlines`, `marketing_carrier`, `cabin`, and the country keys in `flight_scope._COUNTRY_KEYS`.

The Supplier-layer form of the same offer, `ops.supplier.base.Offer`, built by `letsfg.offer_from_raw`. Source: `tests/ops/test_supplier.py:14` and `:59-64`:

```python
RAW = {
    "id": "wo_1",
    "price": 10428.0,
    "outbound": {
        "segments": [
            {
                "airline": "6E",
                "flight_no": "6E2001",
                "origin": "DEL",
                "destination": "BOM",
                "departure": "2026-12-01T06:05:00",
                "arrival": "2026-12-01T08:25:00",
            }
        ]
    },
    "conditions": {"refund_before_departure": "allowed with fee"},
}
offer_from_raw(RAW, "ws_1")
# Offer(supplier="letsfg", offer_id="wo_1", search_id="ws_1", route="DEL-BOM",
#       depart_at=datetime(2026,12,1,0,35,tzinfo=UTC), arrive_at=datetime(2026,12,1,2,55,tzinfo=UTC),
#       fare_paise=1_042_800, carrier="6E", flight_no="6E2001", refundable=True, raw=RAW)
```

### 2.2 Price check

LetsFG has no price-check endpoint. `LetsFGSupplier.price_check` re-runs `search_flights` for the same route and dates and matches the offer by `flight_scope.signature` (see §1.4). It returns `PriceQuote`. Source: `tests/ops/test_supplier.py:94-108`.

```python
# same flight found in the new search (a cheaper offer "wo_2" in search "ws_2"):
PriceQuote(available=True, fare_paise=980_000, depart_at=<UTC>, arrive_at=<UTC>,
           offer=Offer(offer_id="wo_2", search_id="ws_2", ...))
# not found:
PriceQuote(available=False, fare_paise=None)
```

Outside the supplier layer, the bot re-prices by calling `search_flights` directly and matching signatures itself:
- `slack/app.py:2647` `_search_same_route`
- `plan/service.py:607` `_search_again`, then `_signature` at 599, which matches on (flight_no, departure[:16]) only.

### 2.3 Hold

**None.** LetsFG has no hold API:
- `LetsFGSupplier.hold` raises `SupplierUnsupported("LetsFG has no hold API")`.
- `requote_hold` raises `SupplierUnsupported("LetsFG has no held bookings to re-quote")`.
- `supports_hold = False`.

The planner's "hold" (`plan/service.py:618`) is not a supplier hold. It re-searches the fare and watches its price. Hotel rates keep LetsFG's 6-hour price hold from search time (`steps.RATE_HOLD_HOURS`).

`/hotels/book` returns a `held` field. `book_hotel` passes it through (line 681), and nothing reads it.

### 2.4 Flight booking: `book_flight()` and `get_booking()`

**Raw `POST /flights/book` success body** (HTTP 202). Source: `tests/test_letsfg_rest.py:111-123`.

```python
{"ok": True, "booking_id": "BKG-1", "state": "authorised", "charged": 0}
```

**Wrapper return of `book_flight`.** One of these shapes, from lines 246–276 and §2.9:

```python
{"status": "booking_in_progress", "booking_ref": "BKG-1", "approve_url": None, "message": ""}  # accepted
{"status": "payment_link", "payment_kind": "payment_required" | "payment_declined", "booking_ref": ...,
 "declined_booking_ref": ..., "pay_url": ..., "pay_valid_until": <epoch float | None>,
 "pay_amount": ..., "pay_currency": ..., "decline_reason": ..., "decline_message": ...,
 "decline_advice": ..., "message": ...}                                                       # pay link
{"status": "need_info", "missing_fields": [...], "message": ..., "error_detail": {...}}         # more fields
{"status": "failed" | "setup_required" | "payment_blocked", "message": ..., "price_changed"?: True,
 "offer_expired"?: True, "payment_declined"?: True, "error_detail": {...}}                      # refused
```

`error_detail` is stripped off by `letsfg_booking._rest_call` (line 143) before anything stores the result:
`{"http_status", "error", "fields", "server_message", "server_message_full"}`, with passenger values redacted.

**Raw `GET /flights/bookings/{id}` body, and the wrapper's mapping.** Source: `tests/test_letsfg_rest.py:200-225`.

| raw body | wrapper `status` | `pnr` | `charged_amount` |
|---|---|---|---|
| `{"state": "completed", "pnr": "PNR123", "charged_amount": 5234.5, "held_amount": 5300, "currency": "INR"}` | `completed` | `PNR123` | `5234.5` |
| `{"state": "completed", "pnr": None, "charged_amount": 5234.5}` | `needs_attention` | None | None |
| `{"state": "booking_in_progress", "held_amount": 5300}` | `booking_in_progress` | None | None |
| `{"state": "card_issued"}` | `booking_in_progress` | None | None |
| `{"state": "failed", "failure_reason": "fare gone"}` | `failed` | None | None |
| `{"state": "needs_attention", "question": "Confirm name spelling"}` | `needs_attention` | None | None |
| `{"state": "awaiting_payment", "pay_url": "https://letsfg.co/pay/x"}` | `awaiting_payment` (`approve_url` set) | None | None |
| HTTP 503 | `booking_in_progress` + `"transient": True` | None | None |
| `{"state": "failed", "retry": {"booking_id": "dev_1_3ds", "pay_url": ...}}` | `payment_link` (`tests/test_payment_link.py:182`) | n/a | n/a |

Full wrapper dict (`get_booking`, lines 346–359):

```python
{
    "status",
    "state",
    "pnr",
    "charged_amount",
    "currency",
    "approve_url",
    "terminal",
    "failure_reason",
    "decline_reason",
    "message",
    "total",
}  # total == charged_amount
```

**Supplier-layer form** (`letsfg._result_from_rest`). Source: `tests/ops/test_supplier.py:111-118`.

```python
sup.book(...)  # BookingResult(state="pending", supplier_ref="bk_9", ...)
sup.get_booking("bk_9")  # BookingResult(state="ticketed", pnr="XYZ789", fare_paise=1_042_800, ...)
```

Wrapper `status` → `BookingResult.state`:

| wrapper `status` | `state` |
|---|---|
| `completed` | `ticketed` |
| `cancelled` | `cancelled` |
| `need_info`, `needs_attention`, `not_started`, `approval_expired`, `expired`, `failed` | `failed` |
| `payment_link`, `awaiting_payment`, `awaiting_approval` | `awaiting_payment` |
| anything else | `pending` |

### 2.5 Cancel

**None.** LetsFG has no flight-cancel API. `LetsFGSupplier.cancel` raises `SupplierUnsupported("LetsFG has no flight-cancel API; cancel on letsfg.co")`.

There's also no hotel-cancel call in `letsfg_rest`.

The interface's return type is `CancelResult(cancelled: bool, refund_paise: int | None, message: str)` (§1.1). No adapter returns one today.

### 2.6 Hotel search: `hotel_city()` and `search_hotels()`

**Raw `POST /hotels/destinations` body, and the wrapper's result.** Source: `tests/test_trip_planner.py:500-522`.

```python
{"results": [{"Id": 5, "Name": "Goa, India"}]}
# hotel_city("Goa") -> {"city_id": 5, "city_name": "Goa, India"}    (None if no result)
```

**Wrapper return of `search_hotels`** (lines 639–645):

```python
{"status": "ok", "hotels": [<hotel dict with "offers": [...]>, ...], "currency": "INR",
 "searched_at": <epoch int, set locally>, "caveats": [...]}
# or {"status": "failed" | "setup_required", "message", "allowance"?}  (_search_error)
```

**One hotel inside `hotels`.** Source: `tests/test_hotel_details.py:29-58`, with the hotel's `offers` list set to two of that file's rooms, as `test_stays_step_keeps_every_room` does at line 238:

```python
{
    "hotel_code": 1197806,
    "name": "Ramada by Wyndham Goa Arpora",
    "stars": 4,
    "address": "No 18 1, Bardez Goa 403516",
    "city": "Arpora",
    "country": "India",
    "lat": 15.5605,
    "lon": 73.7707,
    "guest_rating": 4.8,
    "review_count": 3053,
    "chain": "Ramada",
    "amenities": ["wifi", "pool"],
    "images": ["https://i.travelapi.com/a.jpg", "https://i.travelapi.com/b.jpg"],
    "offers": [
        {
            "room": "De Luxe - Pool View",
            "board": "Room Only",
            "price": 8032.3,
            "currency": "INR",
            "refundable": True,
            "free_cancellation_until": "2027-01-11T23:59:59+00:00",
            "refund_pct": 97,
            "session_id": "sess-1",
            "combination_id_v2": "c2",
        },
        {
            "room": "Deluxe room with balcony",
            "board": "Room Only",
            "price": 6540.22,
            "currency": "INR",
            "refundable": False,
            "free_cancellation_until": None,
            "cancellation_policy": "Non-Refundable",
            "bed": "1 x King bed",
            "session_id": "sess-1",
            "combination_id_v2": "c1",
        },
    ],
}
```

- **Price** is for the whole stay and every room, in `config.CURRENCY` (docstring, line 614).
- **Other room keys** the code reads (`plan/steps.ROOM_KEYS`, `_book_stay`): `max_occupancy`, `room_size_m2`, `room_view`, `combination_id`, `expected_cost`, `fx_rate`.

**The planner's stored form** splits each hotel into `{"hotel": <hotel minus offers>, "offer": <its cheapest room>}` (`plan/steps._rates`, line 268). Source: `tests/fixtures/plan/hotels/goa.json`, with `rates` trimmed to 2:

```json
{"source": "LetsFG hotel search saved by the planner, traveldesk.db trips.id=fj17PpjFp8zf",
 "searched_at": 1796296430, "city": {"city_id": 119805, "city_name": "Goa, Goa, India"},
 "check_in": "2026-12-05", "check_out": "2026-12-06", "adults": 2, "currency": "INR",
 "rates": [
  {"hotel": {"hotel_code": 1085382, "name": "Spazio Leisure Resort", "stars": 3,
             "address": "Near Starco Junction, Dmello Vaddo,", "city": "Anjuna", "country": "India",
             "lat": 15.587565, "lon": 73.741924, "guest_rating": 4.4, "review_count": 2336,
             "chain": "Independent", "amenities": ["air_conditioning", "bar"],
             "images": ["https://i.travelapi.com/lodging/5000000/4420000/4417200/4417166/e6bbb990_z.jpg"]},
   "offer": {"room": "Courtyard View Room,2 Twin Beds", "board": "Breakfast", "price": 4491.32,
             "currency": "INR", "refundable": false, "free_cancellation_until": null, "refund_pct": null,
             "cancellation_policy": "Non-Refundable", "max_occupancy": 3, "bed": "2 x Twin bed",
             "session_id": "cf49ed58-5690-4360-86cd-f754d6e6c195",
             "combination_id_v2": "21c2275fe008b154b1487a1684a82b7f"}},
  {"hotel": {"hotel_code": 1085375, "name": "La Oasis by Meraden", "stars": 3, "...": "..."},
   "offer": {"room": "Standard Room", "board": "Room Only", "price": 4819.21, "...": "..."}}
 ]}
```

### 2.7 Hotel booking: `book_hotel()`

**Request body**, built in `plan/service._book_stay` (lines 1044–1074). The keys are LetsFG's:

```python
{"session_id", "hotel_code", "combination_id", "combination_id_v2", "expected_price", "expected_cost",
 "currency", "fx_rate", "hotel_name", "city_id", "city_name", "check_in", "check_out", "adults": 1,
 "guests": [{"title": "Mr" | "Ms", "first_name", "last_name", "date_of_birth"}],
 "email", "phone", "room_name", "board", "refundable", "free_cancellation_until",
 "searched_at", "idempotency_key": "plan-<trip id>-stay"}
```

**Raw success body.** No raw capture exists in the repo. The wrapper reads `booking_job_id`, `booking_id` and `held` from it (lines 678–682).

**Wrapper returns:**

```python
{"status": "started", "job_id": <booking_job_id>, "booking_id": ..., "held": ...}
{"status": "blocked", "available_from": "2027-01-17T10:00", "message": ""}     # 24-hour rule
{"status": "price_changed", "change": {"now": ...}, "message": ...}
{"status": "failed", "message": "LetsFG hotel booking refused (<http> <code>): <text>"}
```

The `blocked` example comes from `tests/test_trip_planner.py:510-528`. The raw 409 body there is `{"error": "package_blocked", "code": "one_service_per_visit", "available_from": "2027-01-17T10:00"}`. A test that stubs `book_hotel` gets `{"status": "started", "job_id": "J1"}` (`tests/test_trip_planner.py:467`).

### 2.8 Hotel status: `get_hotel_booking()`

`get_hotel_booking` returns the raw body unchanged, with this docstring: *"status: in_progress | succeeded | failed | attention (the last three are final)."* On HTTP 0/429/5xx it returns `{"status": "in_progress", "transient": True}`. On other errors it returns `{"status": "attention", "error": <text>}`.

Example from a test stub (`tests/test_trip_planner.py:472-476`). No raw capture exists:

```python
{"status": "succeeded", "confirmation": "C-9", "hotel": "Casa"}
```

`plan/service.advance_stay` (lines 998–1011) reads these fields: `status`, `confirmation`, `hotel`, `room`, `error`.

### 2.9 Errors and exception classes

**Exception classes**
- `letsfg_rest.RestError(RuntimeError)`, lines 63–76 (§1.5). It carries `status_code` (0 = transport error or retries exhausted) and `body`, and has two properties:
  - `.code` = `body["error"]`, else `body["detail"]`
  - `.text` = `message`, else `detail`, else `error`

  It's raised only inside `_request`. Every public function catches it and returns an error dict, so **no public `letsfg_rest` function raises on HTTP errors**.
- `ops.supplier.base.SupplierError(RuntimeError)`: `code: str`, `retryable: bool`. Raised by `LetsFGSupplier` for:
  - a non-ok search: `code` = the wrapper's status
  - a failed price-check search: `code="search_failed"`, `retryable=True`
  - a transient status: `code="transient"`, `retryable=True`
  - an unusable offer: `code="bad_offer"`
- `ops.supplier.base.SupplierUnsupported(NotImplementedError)`: the operation doesn't exist for this supplier.
- `TBOSupplier` raises plain `NotImplementedError` (with the message in §1.3).

**Raw error bodies seen in tests**

| source | HTTP | body | wrapper result |
|---|---|---|---|
| `test_letsfg_rest.py:159` | 400 | `{"error": "missing_fields", "missing_fields": ["passport_number", "born_on"]}` | `need_info`, `missing_fields=["passport_number", "date_of_birth"]` |
| `test_letsfg_rest.py:180` | 402 | `{"error": "payment_method_required"}` | `setup_required` |
| `test_letsfg_rest.py:187` | 402 | `{"error": "payment_declined", "message": "Card declined"}` | `failed`, `payment_declined=True` |
| `test_payment_link.py:31` | 402 | `declined_body()`, shown below | `payment_link` |
| `test_payment_link.py:159` | 409 | `{"error": "too_many_attempts", "message": "declined 5 times"}` | `payment_blocked` |
| `test_letsfg_rest.py:144` | 503 → 202 | `{"error": "temporarily_unavailable"}`, then success | retried with the same idempotency key |
| `test_letsfg_rest.py:551` | 402/429 on search | `{"detail": "Free searches used up. Searches are now priced at $0.01."}` | `failed`, `allowance=True`, `http_status` |
| `test_letsfg_rest.py:568` | 409 on search | `{"error": "search_in_progress"}` | `failed` (not `price_changed`) |
| `test_letsfg_rest.py:575` | 400 | `{"error": "price_changed"}` | `failed`, `price_changed=True` |
| `test_trip_planner.py:510` | 409 on hotel book | `{"error": "package_blocked", "code": "one_service_per_visit", "available_from": ...}` | `blocked` |

The 402 decline body with a pay link (`tests/test_payment_link.py:31-45`):

```python
{
    "error": "payment_declined",
    "booking_id": "dev_1",
    "decline_reason": "law_violation",
    "decline_message": "Your payment was declined.",
    "decline_advice": "Pay another way on the secure page.",
    "pay_url": "https://checkout.revolut.com/payment-link/abc",
    "retry_booking_id": "dev_1_3ds",
    "retry": {
        "booking_id": "dev_1_3ds",
        "pay_url": "https://checkout.revolut.com/payment-link/abc",
        "amount": 116.0,
        "currency": "USD",
        "valid_until": 1795000000,
    },
    "message": "Your payment was declined (law violation). ...",
}
# -> {"status": "payment_link", "payment_kind": "payment_declined", "booking_ref": "dev_1_3ds",
#     "declined_booking_ref": "dev_1", "pay_url": ..., "pay_valid_until": 1795000000.0,
#     "pay_amount": 116.0, "pay_currency": "USD", ...}
```

The error mappers, verbatim (`letsfg_rest.py` 491–581):

`src/traveldesk/clients/letsfg_rest.py:491-581`

```python
def _search_error(e: RestError) -> dict:
    """A failed /flights/search. A search has no offer yet, so it is never a price
    change or an expired offer (the booking mapping below would say so for a 402
    whose text mentions pricing, or any 409)."""
    if e.status_code in (402, 429):
        log.warning("LetsFG search refused (HTTP %s): %s", e.status_code, e.text[:300])
        said = f" LetsFG says: {e.text}" if e.text else ""
        return {
            "status": "failed",
            "allowance": True,
            "message": (
                f"LetsFG isn't taking searches on this account right now (HTTP {e.status_code}). "
                f"Nothing was booked.{said}"
            )[:500],
        }
    if e.status_code == 401:
        return {
            "status": "setup_required",
            "message": "LetsFG rejected the API key (401). Check LETSFG_API_KEY.",
        }
    return {"status": "failed", "message": f"LetsFG search failed ({e.status_code} {e.code}): {e.text}"[:400]}


def _error_result(e: RestError, *, phase: str) -> dict:
    code = e.code
    # The machine-readable code only: `detail` may be a sentence ("…pricing…").
    error_code = str(e.body.get("error") or "")
    missing = parse_missing_fields(e.body)
    if e.status_code in (400, 422) and (missing or code == "need_info"):
        return {
            "status": "need_info",
            "missing_fields": missing,
            "message": "LetsFG needs more passenger details: "
            + (", ".join(missing) or "unspecified fields")
            + ".",
        }
    if e.status_code == 402 and (e.body.get("pay_url") or isinstance(e.body.get("retry"), dict)):
        kind = "payment_required" if code == "payment_method_required" else "payment_declined"
        return payment_link(e.body, kind=kind)
    if e.status_code == 402 and code == "payment_declined":
        return {
            "status": "failed",
            "payment_declined": True,
            "message": _status_message(e.body, "failed") or "The payment was declined. Nothing was charged.",
        }
    if e.status_code == 409 and code == "too_many_attempts":
        return {
            "status": "payment_blocked",
            "message": e.text
            or "The payment was declined 5 times for this booking attempt. Nothing was charged.",
        }
    if e.status_code == 409 or "price" in error_code.lower():
        return {"status": "failed", "price_changed": True, "message": "The fare's price changed on LetsFG."}
    if e.status_code == 410 or "expired" in error_code.lower():
        return {
            "status": "failed",
            "offer_expired": True,
            "message": "Search or offer expired on LetsFG. Run /traveldesk again.",
        }
    if e.status_code == 400 and e.body.get("invalid_fields"):
        fields = e.body["invalid_fields"]
        if isinstance(fields, dict):
            fields = list(fields)
        names = ", ".join(map(str, fields)) if isinstance(fields, list) else "passenger details"
        # Field names only: the server's message may echo the submitted value.
        out = {"status": "need_info", "message": f"LetsFG rejected these traveller details: {names}."}
        if isinstance(fields, list) and "gender" in map(_normalize_field, fields):
            out["message"] += (
                " If your passport shows sex X, this seller or airline may not accept X yet: "
                "ask the travel admin to book it with the airline directly."
            )
        return out
    if e.status_code == 401:
        return {
            "status": "setup_required",
            "message": "LetsFG rejected the API key (401). Check LETSFG_API_KEY.",
        }
    if e.status_code == 402 and code == "payment_method_required":
        return {
            "status": "setup_required",
            "message": "LetsFG account has no payment method. An admin must "
            "connect one (POST /agents/connect-payment) — the bot never does this.",
        }
    if e.status_code == 404:
        return {
            "status": "failed",
            "offer_expired": True,
            "message": "Search or offer expired on LetsFG. Run /traveldesk again.",
        }
    msg = e.text or str(e)
    return {"status": "failed", "message": f"LetsFG {phase} failed ({e.status_code} {code}): {msg}"[:400]}
```

`book_hotel` has its own error mapping, inline at lines 661–676 (§1.5). `get_booking` maps errors at 329–337: HTTP 0/429/502/503/504 → transient `booking_in_progress`, anything else → `needs_attention`.

**Status and error strings callers branch on**
- **Wrapper status:** `ok`, `failed`, `setup_required`, `need_info`, `payment_link`, `payment_blocked`, `booking_in_progress`, `awaiting_payment`, `awaiting_approval`, `completed`, `needs_attention`, `cancelled`, `expired`, `approval_expired`, `not_started`.
- **Hotel:** `started`, `blocked`, `price_changed`, `in_progress`, `succeeded`, `attention`.
- **Flags:** `price_changed`, `offer_expired`, `payment_declined`, `allowance`, `transient`, `escalate`, `passport_required_everywhere`.
- **Machine codes:** `need_info`, `missing_fields`, `invalid_fields`, `payment_method_required`, `payment_declined`, `too_many_attempts`, `package_blocked`, `one_service_per_visit`, `price_changed`.

---

## 3. Direct call sites of the LetsFG client

Search used: `grep -rn "letsfg_rest\b" src` plus every `from traveldesk.clients import letsfg_rest`. These are the only modules that import the client: `agents/claude_agent.py`, `slack/app.py`, `booking/letsfg_booking.py`, `plan/service.py`, `plan/steps.py`, and `ops/supplier/letsfg.py` (the adapter, lazy import at line 39).

**`policy/service.py` has no call.** The match there is a comment at line 36 (`# (letsfg_rest.search_flights adults=1, ...)`). That comment explains the `FARE_PAX = 1` constant. My earlier count listed this file as a call site; that was wrong.

| file:line | function | call | response fields read (directly or by the code it hands the result to) |
|---|---|---|---|
| `agents/claude_agent.py:723` | `_search` | `search_flights(origin, destination, date_from, return_from=)` | `status`, `offers` (count). Then: `_wrong_airports` (735) reads `status`, `offers[]` segments' `origin`, `destination`, `origin_city`, `destination_city`; `fare_choice.note_search` reads `http_status`; `web/searches._round_trip_result` (133) reads `status`, `offers[].id`, `search_id`, `currency`, price |
| `agents/claude_agent.py:1053` | `_start_split_searches` → `one_way` | `search_flights(o, d, day)` (thread pool) | `_leg_offers` (1064): `status`, `search_id`, `offers[]` (`id`, price via `price_total`/`price`), `http_status` |
| `agents/claude_agent.py:1331` | `confirm` | `letsfg_booking.book(...)` → `book_flight` | merges the whole result into the pick (`{**picked, **out}`) |
| `agents/claude_agent.py:1338` | `booking_status` | `letsfg_booking.status(...)` → `get_booking` | returns the result unchanged |
| `booking/letsfg_booking.py:140` | `_rest_call` | `book_flight(search_id, offer_id, passenger, idempotency_key)` | `status`, `missing_fields`, `error_detail.{http_status, error, fields, server_message, server_message_full}`, `booking_ref`, `declined_booking_ref`, `payment_kind`, `message`, `passport_required_everywhere` |
| `booking/letsfg_booking.py:221,222` | `_note_passport_rule` | `passport_required_for_everyone(message)` | n/a (text match on the need_info message) |
| `booking/letsfg_booking.py:268` | `status` | `get_booking(booking_ref)` | returns the result unchanged |
| `slack/app.py:2651` | `_search_same_route` | `search_flights(origin, dest, depart_date, return_from=)` | used by re-price: `status`, `search_id`, `currency`, `offers[]`. `_picked_from_offer` (2656) reads `id`, `currency`, `booking_url`, plus `flight_scope.offer_details` / `offer_price` fields |
| `slack/app.py:2005, 2230, 2258` | `_start_payment_link`, `_close_payment`, `_payment_blocked` | `_scrub(text, {})` (private helper, log redaction only) | n/a |
| `plan/service.py:609` | `_search_again` | `search_flights(origin, destination, date_from, return_from=, adults=passengers)` | `_recheck_fare` (635): `status`, `message`, `offers[]`, `search_id`, offer `id`, segments' `flight_no` and `departure`. The price-watch at 813: `status`, `offers[]`, `search_id`, price, stops |
| `plan/service.py:998` | `advance_stay` | `get_hotel_booking(job_id)` | `status`, `confirmation`, `hotel`, `room`, `error` |
| `plan/service.py:1075` | `_book_stay` | `book_hotel(body)` | `status`, `job_id`, `available_from`, `message`, `change.now` |
| `plan/steps.py:210` | `stays` | `hotel_city(destination_city)` | `city_id`, `city_name` (spread into the search and booking bodies) |
| `plan/steps.py:215` | `stays` | `room_split(pax, rooms)` | n/a (pure helper) |
| `plan/steps.py:216` | `stays` | `search_hotels(city, start, end, adults=, rooms=, near=)` | `status`, `message`, `hotels[]`, `searched_at`, `currency`; per hotel `hotel_code`, `offers[]`; per offer `price`, `board`, plus `ROOM_KEYS` |
| `ops/supplier/letsfg.py:223, 252, 301, 308` | `LetsFGSupplier.search / price_check / book / get_booking` | `search_flights`, `book_flight`, `get_booking` | §1.4 |

**Indirect callers.** These go through `letsfg_booking`, `claude_agent` or `web/searches`, not `letsfg_rest`:
- **Booking and status:** `slack/app.py:2637` `letsfg_booking.book`, and `slack/app.py:545, 2360` `letsfg_booking.passport_restriction`.
- **Searches:** `web/searches.find_offers` (43) calls `agent._search` and `agent._start_split_searches`. `plan/steps.flights` (55) calls `searches.find_offers`.
- **Status polling:** `slack/app.watch_booking` (1735), `watch_payment` (2031) and `_record_final_status` (1777) all call `_call_agent_status` → `claude_agent.booking_status`.

**Callers of the `Supplier` interface:**
- `ops/scheduler.py:39` `run_watchdog(get_supplier(), ...)`
- `ops/scheduler.py:53` `poll_pending(get_supplier(), ...)`
- `ops/group.py:145-149` group booking
- `ops/legacy.py` doesn't call it, but uses `offer_from_pick` from the LetsFG adapter.

---

## 4. Code that reads LetsFG-specific fields

| area | file → function | exact fields / codes it depends on |
|---|---|---|
| **Fare choice** | `booking/fare_choice.py` → `note_search` | `result["http_status"]` in (402, 429) |
| | → `_first_departure` | `offer[leg]["segments"][0]["departure"]` for `outbound`/`inbound`; else `flight_scope.segments` |
| | → `_price` / `choose` | `flight_scope.offer_price` → `price_total`, `price` |
| **Flight scope** | `booking/flight_scope.py` → `segments` | `outbound.segments`, `inbound.segments`, top-level `segments` |
| | → `airport_country` | segment `origin_country`, `origin_country_code`, `departure_country`, `destination_country`, `destination_country_code`, `arrival_country`; else `origin` / `destination` IATA in `INDIA_AIRPORTS` |
| | → `airport_tz` | none from LetsFG; maps IATA codes because LetsFG times have no offset |
| | → `offer_price` | `price_total`, `price` |
| | → `signature` | segment `airline`, `flight_no`, `origin`, `destination`, `departure[:16]` |
| | → `last_flight_date` / `depart_at` | segment `arrival`, `departure` |
| | → `fare_conditions` | `conditions.{fare_family, refund_before_departure, refund_penalty_amount, change_before_departure, change_penalty_amount, change_fee_amount, no_show, no_show_policy, checked_bag, carry_on, personal_item, seat, self_transfer, seller_label}`; `currency`. Rule values: `allowed`, `allowed_with_fee`, `not_allowed`, `unknown`; `self_transfer == "self_transfer"` |
| | → `offer_details` | `owner_airline`, `airlines[0]`, segment `airline`, `airline_name`, `conditions.fare_type`, `outbound.segments`; output keys `domestic`, `airports`, `last_flight_date`, `depart_at`, `airline`, `airline_name`, `fare_type`, `fare_conditions`, `signature`, `auto_summary` (stored on every pick record) |
| Offer cards (shared by /book, planner and saved trips) | `web/offers.py` → `card`, `split_card`, `_leg_view`, `_segment`, `duration_seconds`, `stops`, `flexibility`, `_bags`, `_fare_rules`, `self_transfer`, `pick_record`, `split_record` | `id`, `currency`, `owner_airline`, `booking_url`, `outbound`/`inbound` `.segments`, `.total_duration_seconds`; segment `origin`, `destination`, `airline`, `airline_name`, `flight_no`, `departure`, `arrival`, `duration_seconds`, `cabin_class`; `conditions.{refund_before_departure, change_before_departure, checked_bag, carry_on, fare_family, seller_label, self_transfer}`. `_allowance` parses text: `"not"` → 0, `"fee"` → 1, `"allowed"` / `"free"` → 2. `_bags`: `"included"`, `"unknown"`. `pick_record` keeps the raw offer as `policy_offer`. Split offers keep `_search_id` |
| Chat agent pick | `agents/claude_agent.py` → `_offer_price`, `_flight_no`, `_leg`, `_compact_offer`, `_bookable`, `_wrong_airports` | `price_total`, `price`, `id`, `currency`, `owner_airline`, `outbound` / `inbound` `.segments`, `.total_duration_seconds`; segment `airline`, `airline_name`, `flight_no`, `origin`, `destination`, `origin_city`, `destination_city`, `departure`, `arrival`, `duration_seconds`; `conditions.{checked_bag, carry_on, refund_before_departure, change_before_departure, self_transfer}` |
| **Plan costs** | `plan/costs.py` → `table`, `flight_cost`, `fixes` | reads the planner's views, not raw offers: flight view `price`, `name`; stay view `price`, `name`, `lat`, `lng`; rates `hotel.guest_rating`, `offer.price`. Assumes the flight `price` is one adult's fare (`flight_cost = fare × pax`, docstring lines 9–10) and the stay `price` is the whole stay. Source labels say `"LetsFG live fare"` / `"LetsFG live rate"` |
| Planner stays | `plan/steps.py` → `stays`, `room_options`, `_rates`, `choose_stay`, `stay_view` | `hotel_code`, `offers[].price` (must be a number), `board` (`"breakfast"` substring), `guest_rating`, `stars`, `address`, `city`, `name`, `lat`, `lon`, `images[0]`, `refundable`, `currency`, `ROOM_KEYS` = `room, board, price, currency, refundable, free_cancellation_until, refund_pct, cancellation_policy, bed, max_occupancy, room_size_m2, room_view` |
| Planner stay booking | `plan/service.py` → `_book_stay` | `offer.{session_id, combination_id, combination_id_v2, price, expected_cost, currency, fx_rate, room, board, refundable, free_cancellation_until}`, `hotel.{hotel_code, name}`, `city.{city_id, city_name}`, `found.searched_at` |
| **Policy badges** | `policy/badges.py` → `search_cards`, `plan`, `trip_item`, `hotel_rooms`, `_room_offer` | offer `id` (to match cards), `split["id"]`; trip payload `_offer` / `_rate`; room `price_total`, `currency`, `refundable`. All checks are delegated to `policy/service.flight/rate/stay` → `policy/evaluate.py` |
| Policy evaluation | `policy/evaluate.py` → `_price`, `is_split`, `_directions` | `price_total`, `price`, `currency`, `conditions`; `outbound` / `inbound` `.segments`, `.total_duration_seconds`, `.price` (slice price); split shape `{"id", "outbound": offer, "return": offer}` (no `segments` on `outbound`) |
| | → `band`, `_advance`, `_seconds`, `_stops` | segment `origin`, `destination`, `departure`, `arrival` |
| | → `_cabins` | segment `cabin_class`, `cabin` |
| | → `_refund_level` | `conditions.refund_before_departure`: `unknown` / `none` / `null` → not given; contains `"not"` or `no` / `false` / `non_refundable` / `non-refundable` → 0; `"fee"` → 1; `allowed` / `free` / `yes` / `true` / `refundable` → 2 |
| | → `_carriers`, `_airlines` | segment `airline`, `marketing_carrier`, `airline_name`; `owner_airline` |
| | → `evaluate_stay` | `hotel.{city, stars, chain, name}`, `offer.{price, currency, refundable}` |
| Policy at Confirm | `policy/picks.py` → `raw_offer`, `evaluate` | pick `policy_offer`, `legs[].policy_offer`, `price`; raw `price_total` / `price` |
| Policy fare basis | `policy/service.py` | `FARE_PAX = 1`: one LetsFG fare = one adult (lines 34–37) |
| **Trip snapshots** | `trips/snapshot.py` → `from_plan` | plan `flights.chosen.{id, name, sub, price, currency, bags, out, back}`, `state.flights.private.offers[].id`, `private.split.id`; stores the raw LetsFG offer as `_offer` and the hotel rate as `_rate` (from `state.stay.rate`) |
| | → `from_search` | `web/offers.card` fields (`airline`, `origin`, `destination`, `dep`, `arr`, `duration`, `price`, `currency`, `bags`, `depart_at`, `return_leg`); stores `_offer`, `_offer_id`, `_search_id` |
| Hotel details popup | `hotels/details.py` → `hotel_id_of`, `_room`, `normalize` | `hotel.{hotel_code, lat, lon, address, city, country, guest_rating, review_count, amenities, images, name, stars, chain}`; room `refundable`, `cancellation_policy`, `free_cancellation_until`, `room`, `board`, `bed`, `max_occupancy`, `room_size_m2`, `room_view`, `price`, `currency` |
| GST | `ops/gst.py` → `cabin_of` | the first `cabin_class` / `cabin` anywhere in the offer |
| **Passenger mapping** | `clients/letsfg_rest.py` → `map_passenger` | profile `given_name`, `middle_name` (folded into `given_name`), `family_name`, `email`, `phone_number` / `phone` → `phone_number`, `born_on` / `date_of_birth` / `dob` → `born_on`, `gender` → `m` / `f` / `x`, `passenger_type: "adult"`, plus `_OPTIONAL_PASSENGER_FIELDS` (nationality, phone_country, passport_*, address_*) |
| | → `parse_missing_fields`, `_normalize_field`, `_FIELD_ALIASES` | body keys `missing_fields`, `required_fields`, `fields_required`, `missing`, `needed_fields`, `fields_needed`, `fields` (with `need_info`); nested in `detail`, `error_details`, `data`; `passengers[0].x` paths; alias table lines 393–417 |
| | → `passport_required_for_everyone` | regex on the message: `passport is (needed\|required) for (every\|each\|all) travellers` |
| | `ops/supplier/letsfg.py` → `LetsFGSupplier.book` | `TravelerDetails.{given_name, family_name, email, phone}` + `extra` → `book_flight` passenger dict |
| | `booking/letsfg_booking.py` → `_book_rest`, `_is_document_field`, `passport_restriction` | need_info `missing_fields`; the document-field test is a substring match on `passport`, `nationality`, `document`, `identity`; restriction stored under `PROVIDER = "letsfg"` |
| | `booking/traveller_profile.py` | field sets `SEARCH_REQUIRED`, `BOOKING_ONLY_REQUIRED`, `DOMESTIC_REQUIRED`, `ON_REQUEST_FIELDS` (lines 36–71); `saved_fields` splits "fields LetsFG asked for" into have / need |
| Ledger mirror | `ops/legacy.py` → `mirror_legacy_row`, `track_legacy_row`, `_write` | legacy row `booking_ref`, `pnr`, `charged_amount`, `price`, `currency`; pick `airports`, `origin`, `destination`, `depart_at`, `domestic`, `signature`, `search_id`, `offer_id`; status details `currency`, `pay_url`, `approve_url`; `supplier="letsfg"` hard-coded in `_write` (line 179) and `track_legacy_row` (line 218) |

---

## 5. Payment and checkout flow

### 5.1 How a pay link is created
1. The booking call is `letsfg_booking.book` → `letsfg_rest.book_flight`.
2. LetsFG answers in one of two ways:
   - **HTTP 402** with a `pay_url` or a `retry` object (card declined, or no card saved). `_error_result` → `payment_link()` gives `status="payment_link"`, `booking_ref` = the retry booking, `declined_booking_ref`, `pay_url`, `pay_valid_until` (epoch), `pay_amount`, `pay_currency`.
   - **HTTP 202** with `state="awaiting_payment"` and a `pay_url`, handled by `payment_link(kind="payment_required")`.
3. A status poll can also produce a pay link: `get_booking` with `state="failed"` plus a `retry.pay_url` returns `payment_link` (lines 341–344).
4. `slack/app._handle_book_result` (1485) routes `payment_link` to `_start_payment_link` (1959). It:
   - sets `pay_expires_at` to `pay_valid_until`, or now + `PAY_LINK_TIMEOUT_MINUTES` if LetsFG gave none
   - sends the link to `PAYMENT_APPROVER_SLACK_IDS`, or the traveller if that's empty
   - updates the legacy row: `status="awaiting_payment"`, `payment_status="awaiting_payment"`, `pay_url`, `booking_ref`, `declined_booking_ref`, `pay_started_at`, `pay_expires_at`, `pay_approvers`
   - calls `_track_in_ops(row_id, "awaiting_payment")` → ops booking `awaiting_payment` with `pay_url` / `pay_expires_at`, and no debit
5. `letsfg_booking.book` refuses to book again while a pay link is open (lines 40–50).

### 5.2 How it's confirmed
`slack/app.watch_payment` (2031) polls `get_booking(booking_ref)` every `POLL_SECONDS`. It resumes from the DB row after a restart.
- **Reminder:** at half the link's lifetime it sends one reminder. At `PAY_ESCALATE_AT` of the lifetime it sends the link to backups and the ops channel (`_escalate_unpaid_link`).
- **Paid:** any status other than `transient`, `awaiting_payment` or a closing status counts as paid. The row becomes `status="booking_in_progress"`, `payment_status="held"`, and `_track_in_ops(row_id, "pending")` adds a pending ops debit. Then `watch_booking` polls until the ticket.
- **Closed:** `failed`, `payment_link`, `approval_expired`, `expired`, `not_started` or `cancelled` → `_close_payment` → row `expired`/`failed`, `payment_status="unpaid"`; ops booking `failed`, debit void.
- **Needs a human:** `needs_attention` → row `needs_attention`, approvers told.
- **Ticket:** `_record_final_status` (1777) on `completed` with a PNR sets row `status="completed"`, `pnr`, `payment_status="paid"`, `charged_amount` (`charged_amount`, else `total`). Then `_mirror_to_ops` → `ops/legacy.mirror_legacy_row` → `record_booking(state="ticketed")`, which confirms the debit at the charged amount.

### 5.3 How it's reconciled
- **Ledger catch-up:** `ops/scheduler.ledger_catchup_job` → `ops/legacy.catch_up` re-mirrors completed legacy rows from the last `LEDGER_CATCHUP_DAYS` days that weren't recorded (for example, no FX rate yet).
- **Group bookings:** `ops/group.poll_pending` (630), run by `group_poll_job`, polls `Supplier.get_booking` for pending group travellers.
- **Leakage digest:** `ops/digest.py`, at `DIGEST_TIME_IST`, flags these:
  - a pending debit with no ticket after `TICKET_TIMEOUT` ("Charged, no ticket")
  - a ticket with no ledger debit, or a debit with no invoice number ("unbilled")
  - a pay link unpaid after `AWAITING_PAYMENT_ALERT`
  - `refund_pending` older than `REFUND_PENDING_MAX_DAYS`
  - an invoice amount different from the debit
  - an invoice billed to a GSTIN other than `COMPANY_GSTIN`
- **Invoices:** LetsFG sends invoices by email, not API (`ops/invoices.py:1`). `records.attach_invoice` (332) puts `invoice_no`, `gst_no` and `invoice_amount_paise` on the debit by hand.
- **Late tickets:** a booking still not ticketed after `POLL_MAX_MINUTES` becomes row `timeout`. It's re-checked every `TIMEOUT_RECHECK_MINUTES` for `TIMEOUT_RECHECK_HOURS`.

### 5.4 Planner checkout (lock → cart → checkout)
- **Flight:** `plan/service.book` (859) needs the trip `locked`. It books the flight through `web_booking.confirm_and_book`, which is the same legacy-row flow as above, and sets the trip to `booking`.
- **Stay:** queued in `state.stay_booking` and moved along by `advance_stay` (958):
  - `queued` until the flight row is `completed`
  - then `waiting` for `PLAN_HOTEL_GAP_HOURS`
  - then `_book_stay` → `book_hotel` → `booking` (poll `get_hotel_booking`) → `booked` / `failed`
  - side states: `needs_you`, `dry_run`, `cancelled`
- **No payment for the stay:** the stay has no pay link or ledger step. A stay for more than one guest isn't booked; it returns `needs_you` (line 1025).

### 5.5 Ledger and booking models (`src/traveldesk/ops/models.py`)

Money is integer **paise**. **The ledger has no currency column.** Everything is stored in INR paise. A non-INR booking keeps `original_currency`, `original_amount`, `fx_rate` and `fx_rate_date` on `ops_bookings`.

Statuses and the forward-only progress map (models.py 99–144):

`src/traveldesk/ops/models.py:99-144`

```python
class RequestStatus(enum.StrEnum):
    RECEIVED = "received"
    BOOKING = "booking"
    BOOKED = "booked"  # every traveller booked
    PARTIAL = "partial"  # group: some booked, some need action
    FAILED = "failed"
    CANCELLED = "cancelled"


class BookingStatus(enum.StrEnum):
    AWAITING_PAYMENT = "awaiting_payment"  # supplier gave a pay link; nothing charged yet
    PENDING = "pending"  # supplier accepted (and charged); ticket not issued yet
    HELD = "held"
    TICKETED = "ticketed"
    FAILED = "failed"  # ended before ticketing (refused, link expired); any pending debit is void
    CANCELLED = "cancelled"
    REFUND_PENDING = "refund_pending"
    REFUNDED = "refunded"


# A booking only moves forward through these (a late/stale supplier answer never moves it back).
BOOKING_PROGRESS = {
    BookingStatus.AWAITING_PAYMENT: 0,
    BookingStatus.PENDING: 1,
    BookingStatus.HELD: 2,
    BookingStatus.TICKETED: 3,
}


class ItcStatus(enum.StrEnum):
    NA = "na"  # no company GSTIN, or the category isn't ITC-eligible
    PENDING = "pending"
    CLAIMED = "claimed"


class LedgerType(enum.StrEnum):
    DEBIT = "debit"
    REFUND = "refund"
    FEE = "fee"
    CREDIT_NOTE = "credit_note"


class LedgerStatus(enum.StrEnum):
    PENDING = "pending"  # charged at booking, ticket not issued yet
    CONFIRMED = "confirmed"  # ticket issued (or not a booking-time entry)
    VOID = "void"  # booking ended before ticketing; not money spent
```

`ops_bookings` and `ops_ledger` (models.py 184–288), verbatim:

`src/traveldesk/ops/models.py:184-288`

```python
class Booking(Base):
    __tablename__ = "ops_bookings"
    __table_args__ = (
        UniqueConstraint("supplier", "supplier_ref", name="uq_ops_bookings_supplier_ref"),
        CheckConstraint("fare_paise >= 0", name="fare_nonneg"),
        Index("ix_ops_bookings_status_depart", "status", "depart_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("ops_requests.id"), index=True)
    traveler_id: Mapped[int | None] = mapped_column(ForeignKey("ops_travelers.id"), index=True)
    supplier: Mapped[str] = mapped_column(String(32))
    supplier_ref: Mapped[str] = mapped_column(String(128))
    pnr: Mapped[str | None] = mapped_column(String(16))
    route: Mapped[str] = mapped_column(String(64))  # "DEL-BOM" or "DEL-BOM-DEL"
    depart_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    arrive_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    fare_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[BookingStatus] = mapped_column(_enum(BookingStatus, "booking_status"))
    ticketed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # When `status` last changed (set automatically): ages refund_pending in the digest.
    status_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    refundable: Mapped[bool | None] = mapped_column(Boolean)  # None = supplier didn't say
    # The offer as booked (supplier.base.offer_to_json): what the watchdog re-checks.
    offer_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # awaiting_payment: the supplier's secure pay page and when it stops working (if it says).
    pay_url: Mapped[str | None] = mapped_column(Text)
    pay_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    # GST (traveldesk.ops.gst). Amounts in paise. total_gst = the invoice's figure once one is
    # attached (else computed); gst_mismatch = it differs from computed_gst by more than ₹1.
    category: Mapped[str | None] = mapped_column(String(16))  # flight | hotel | service_fee
    taxable_value_paise: Mapped[int | None] = mapped_column(BigInteger)
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))  # percent
    cgst_paise: Mapped[int | None] = mapped_column(BigInteger)
    sgst_paise: Mapped[int | None] = mapped_column(BigInteger)
    igst_paise: Mapped[int | None] = mapped_column(BigInteger)
    total_gst_paise: Mapped[int | None] = mapped_column(BigInteger)
    computed_gst_paise: Mapped[int | None] = mapped_column(BigInteger)
    gst_mismatch: Mapped[bool | None] = mapped_column(Boolean)
    supplier_gstin: Mapped[str | None] = mapped_column(String(15))
    supplier_state: Mapped[str | None] = mapped_column(String(2))
    invoice_no: Mapped[str | None] = mapped_column(String(64))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    invoice_url: Mapped[str | None] = mapped_column(Text)
    itc_eligible: Mapped[bool | None] = mapped_column(Boolean)
    itc_status: Mapped[ItcStatus | None] = mapped_column(_enum(ItcStatus, "itc_status"))

    # Booked in another currency: what was charged, and the INR rate used for fare_paise
    # (traveldesk.ops.fx, the booking date's rate). NULL = booked in INR.
    original_currency: Mapped[str | None] = mapped_column(String(3))
    original_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 3))
    fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))  # INR per 1 unit of original_currency
    fx_rate_date: Mapped[date | None] = mapped_column(Date)  # the published rate's date (weekends: Friday's)

    @validates("status")
    def _stamp_status_change(self, _key, value):
        new = BookingStatus(value)
        if self.status != new:
            self.status_changed_at = utcnow()
        return new

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    request: Mapped[Request] = relationship(back_populates="bookings")
    traveler: Mapped[Traveler | None] = relationship(back_populates="bookings")
    snapshots: Mapped[list[SegmentSnapshot]] = relationship(back_populates="booking")
    ledger: Mapped[list[LedgerEntry]] = relationship(back_populates="booking")
    events: Mapped[list[Event]] = relationship(back_populates="booking")


class SegmentSnapshot(Base):
    __tablename__ = "ops_segments_snapshot"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("ops_bookings.id"), index=True)
    depart_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    arrive_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    fare_paise: Mapped[int | None] = mapped_column(BigInteger)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    booking: Mapped[Booking] = relationship(back_populates="snapshots")


class LedgerEntry(Base):
    __tablename__ = "ops_ledger"
    __table_args__ = (CheckConstraint("amount_paise >= 0", name="amount_nonneg"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("ops_bookings.id"), index=True)
    type: Mapped[LedgerType] = mapped_column(_enum(LedgerType, "ledger_type"))
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    invoice_no: Mapped[str | None] = mapped_column(String(64))
    # Total on the supplier's invoice; the digest flags it when it differs from the debit.
    invoice_amount_paise: Mapped[int | None] = mapped_column(BigInteger)
    # GSTIN the invoice is billed to (should be the company's, for input tax credit). 15 chars.
    gst_no: Mapped[str | None] = mapped_column(String(15))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    status: Mapped[LedgerStatus] = mapped_column(
        _enum(LedgerStatus, "ledger_status"), default=LedgerStatus.CONFIRMED, server_default="confirmed"
    )

    booking: Mapped[Booking] = relationship(back_populates="ledger")
```

Group roster status (models.py 305–313):

`src/traveldesk/ops/models.py:305-313`

```python
class RosterStatus(enum.StrEnum):
    READY = "ready"  # passed checks, waiting for Confirm
    NEEDS_ACTION = "needs_action"  # failed a check or the booking; `reason` says why
    BOOKING = "booking"  # supplier call in flight (claimed; blocks double clicks)
    PENDING = "pending"  # supplier accepted, ticket not issued yet
    BOOKED = "booked"  # ticketed/held; booking_id set
    DRY_RUN = "dry_run"  # would have booked (DRY_RUN=true)
    PRICE_CHANGED = "price_changed"  # fresh fare too far from the shown one; waits for [Book at ₹X]
    CANCELLED = "cancelled"
```

The debit lifecycle, `ops/records.py` docstring (lines 1–12):

`src/traveldesk/ops/records.py:1-12`

```python
"""Write path for the ops tables. Every booking goes requests → bookings → ledger debit.

Debit lifecycle (one row per supplier booking, key `debit:{supplier}:{supplier_ref}`):
  supplier accepts (charged)   → booking `pending`,          debit `pending`
  supplier gives a pay link    → booking `awaiting_payment`, no debit (nothing charged)
  ticket issued                → booking `ticketed`,         debit `confirmed` (created if missing)
  ends before ticketing        → booking `failed`/`cancelled`, debit `void` (if there was one)

All functions take an open Session and never commit; the caller's
`session_scope()` makes the whole chain one transaction, so a booking can't
land without its debit (or vice versa). Every write is idempotent.
"""
```

`record_booking` (records.py 155–240) is the single write path for bookings and debits. It accepts `RECORDABLE = ("awaiting_payment", "pending", "held", "ticketed")` and takes `invoice_no` / `gst_no` kwargs. No caller passes them today. `void_booking` (275) moves `awaiting_payment` / `pending` to `failed` / `cancelled` and voids the debit.

**What's absent from the ledger:**
- **Refund write path: none.** `refund_pending`, `refunded`, `LedgerType.REFUND` and `CREDIT_NOTE` exist as enum values, but no code path creates them from a supplier, since there's no cancel API.
- **Wallet or agency balance: none.**

### 5.6 The legacy `bookings` table (`src/traveldesk/storage/db.py`)

This is the bot's own SQLite table: one row per request, from search to PNR. The payment columns are at lines 28–66:
- `status`
- `booking_ref`
- `pnr`
- `price`, `currency`
- `details` (JSON text: the pick record merged with results)
- `request_key` (idempotency key)
- `payment_status`: `unpaid` / `awaiting_payment` / `paid` / `failed`, plus `held` (set in `watch_payment`)
- `charged_amount`: set only on completed + PNR
- `pay_url`
- `declined_booking_ref`
- `pay_started_at`, `pay_expires_at`, `pay_reminded_at`, `pay_escalated_at`
- `pay_approvers`
- `leg`, `pair_id` (two-ticket round trips)

`status` is free text. Values written by the code: `searching`, `picked`, `awaiting_confirm`, `policy_choice`, `confirmed`, `web_confirmed` (`db.WEB_CONFIRMED`), `web_docs_ready` (`db.WEB_DOCS_READY`), `booking_started`, `booking_in_progress`, `awaiting_payment`, `awaiting_approval`, `need_documents`, `completed`, `failed`, `expired`, `timeout`, `needs_attention`, `payment_blocked`, `cancelled`, `superseded`, `replaced`, `no_match`, `setup_required`. The web page's text for each stage is in `web/booking._STAGE_TEXT` (lines 358–372).

Planner trip statuses (`plan/store.py` 27–30): `planning`, `question`, `planned`, `failed`, `locked`, `booking`, `booked`.

---

## 6. Settings

### 6.1 `src/traveldesk/ops/settings.py`, the `OpsSettings` class (pydantic-settings), verbatim

`src/traveldesk/ops/settings.py`

```python
"""Ops settings from the environment (and the project's .env), via pydantic-settings.

Same project root rule as traveldesk.config: TRAVELDESK_HOME, else the cwd.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_duration(value: object) -> timedelta:
    """'2h', '90m', '1h30m', '45' (minutes), or a timedelta → timedelta."""
    if isinstance(value, timedelta):
        return value
    s = str(value).strip().lower()
    if re.fullmatch(r"\d+", s):
        return timedelta(minutes=int(s))
    m = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?", s)
    if not s or not m or not any(m.groups()):
        raise ValueError(f"not a duration: {value!r} (use e.g. 2h, 90m, 1h30m)")
    return timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))


def project_root() -> Path:
    return Path(os.getenv("TRAVELDESK_HOME") or Path.cwd()).resolve()


class OpsSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(project_root() / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # SQLAlchemy URL. Empty = the bot's SQLite file (DATABASE_PATH, relative to the project root),
    # so ops_* tables sit next to the legacy tables. Postgres: postgresql+psycopg://user@host/db
    ops_database_url: str = ""
    database_path: str = "traveldesk.db"

    display_tz: str = "Asia/Kolkata"
    supplier: str = "letsfg"  # letsfg | tbo

    # Slack (the scheduler posts with the bot's token; the bot itself handles button clicks)
    slack_bot_token: str = ""
    ops_slack_channel: str = ""  # e.g. #travel-ops or its channel ID (C…)

    # Non-INR bookings are converted at the booking date's ECB rate from this API (ops.fx).
    # FX_API_BASE in .env; the UI's dashboard (server/api.ts) reads the same setting from this .env.
    # (api.frankfurter.app now only redirects here, and httpx doesn't follow redirects.)
    fx_api_base: str = "https://api.frankfurter.dev/v1"
    # The ledger catch-up job records completed bookings that couldn't be recorded at the time
    # (e.g. no FX rate yet), looking back this many days.
    ledger_catchup_days: int = 30

    # Phase 2 — watchdog
    watchdog_interval_hours: float = 3.0
    fare_drop_threshold_paise: int = 50_000  # ₹500
    schedule_drift_minutes: int = 20
    # Skip a booking re-checked more recently than this (restarted / overlapping runs).
    watchdog_min_recheck_minutes: int = 150

    # Phase 3 — end-of-day leakage digest
    digest_time_ist: str = "19:00"  # HH:MM, Asia/Kolkata
    refund_pending_max_days: int = 7
    company_gstin: str = ""  # invoices must be billed to this GSTIN; empty = only check it's valid
    # GST: company's state code (e.g. "27"); empty = the GSTIN's first two digits. Same state as the
    # supplier → CGST+SGST, else IGST. No COMPANY_GSTIN → GST still computed, ITC status "na".
    company_state_code: str = ""
    digest_max_items_per_bucket: int = 10  # upper bound; lowered automatically to fit Slack's 50 blocks
    # e.g. http://mac-mini.local:5173 → [Open booking] links to /dashboard?booking=<id>
    dashboard_url: str = ""

    # Ledger: a booking-time (pending) debit with no ticket after this → "Charged, no ticket".
    # Also when a pending group traveller is moved to "needs action".
    ticket_timeout: timedelta = timedelta(hours=2)
    # An unpaid supplier pay link older than this → digest "Awaiting payment".
    awaiting_payment_alert: timedelta = timedelta(minutes=30)

    # Phase 4 — group booking
    # per_traveller: re-search the same flight before each traveller and book a fresh offer.
    # shared: book the one picked offer for everyone (only if the supplier allows offer reuse).
    group_offer_mode: Literal["per_traveller", "shared"] = "per_traveller"
    # A re-priced fare may rise this much (and stay ≤ MAX_PRICE) and still book without asking.
    price_tolerance_pct: float = 5.0

    @field_validator("ticket_timeout", "awaiting_payment_alert", mode="before")
    @classmethod
    def _duration(cls, v: object) -> timedelta:
        return parse_duration(v)

    @property
    def database_url(self) -> str:
        if self.ops_database_url:
            return self.ops_database_url
        path = Path(self.database_path)
        if not path.is_absolute():
            path = project_root() / path
        return f"sqlite:///{path}"


@lru_cache(maxsize=1)
def get_settings() -> OpsSettings:
    return OpsSettings()
```

### 6.2 `src/traveldesk/config.py`: supplier and payment settings (module-level constants, read from `.env` with `_opt`)

`src/traveldesk/config.py (matching lines, with line numbers)`

```python
  58  # LETSFG_TOKEN is still accepted as the key for existing .env files.
  59  LETSFG_API_BASE = _opt("LETSFG_API_BASE", "https://letsfg.co/developers/api/v1").rstrip("/")
  60  LETSFG_API_KEY = _opt("LETSFG_API_KEY") or _opt("LETSFG_TOKEN")
  61  if not LETSFG_API_KEY:
  62      raise SystemExit("Missing LETSFG_API_KEY (or LETSFG_TOKEN) in .env")
  64  CURRENCY = _opt("CURRENCY", "INR")
  69  _cap = _opt("MAX_PRICE")
  70  MAX_PRICE = float(_cap) if _cap else None
  71  DRY_RUN = _opt("DRY_RUN", "true").lower() in ("1", "true", "yes")
  75  TRAVEL_ADMINS = [u.strip() for u in _opt("TRAVEL_ADMIN_SLACK_IDS").split(",") if u.strip()]
  78  PAYMENT_APPROVERS = [u.strip() for u in _opt("PAYMENT_APPROVER_SLACK_IDS").split(",") if u.strip()]
  80  PAY_LINK_TIMEOUT_MINUTES = int(_opt("PAY_LINK_TIMEOUT_MINUTES", "60"))
  84  PAYMENT_BACKUP_APPROVERS = [
  85      u.strip() for u in _opt("PAYMENT_BACKUP_APPROVER_SLACK_IDS").split(",") if u.strip()
  87  PAY_ESCALATE_AT = float(_opt("PAY_ESCALATE_AT", "0.8"))
  91  POLL_SECONDS = int(_opt("POLL_SECONDS", "45"))
  92  POLL_MAX_MINUTES = int(_opt("POLL_MAX_MINUTES", "30"))
  93  # A booking still not ticketed after POLL_MAX_MINUTES ('timeout') is re-checked
  94  # every TIMEOUT_RECHECK_MINUTES for TIMEOUT_RECHECK_HOURS after the request (0 = off).
  95  TIMEOUT_RECHECK_MINUTES = float(_opt("TIMEOUT_RECHECK_MINUTES", "15"))
  96  TIMEOUT_RECHECK_HOURS = float(_opt("TIMEOUT_RECHECK_HOURS", "72"))
 102  # DRY_RUN off, a complete profile and a fare under MAX_PRICE.
 103  AUTO_BOOK_SECONDS = max(0, int(_opt("AUTO_BOOK_SECONDS", "0")))
 105  # when that saves at least SPLIT_MIN_SAVINGS_INR or SPLIT_MIN_SAVINGS_PCT % of
 107  # fare is preferred. SPLIT_SEARCH=false searches the combined fare only.
 108  SPLIT_SEARCH = _opt("SPLIT_SEARCH", "true").lower() in ("1", "true", "yes")
 109  SPLIT_MIN_SAVINGS_INR = float(_opt("SPLIT_MIN_SAVINGS_INR", "1000"))
 110  SPLIT_MIN_SAVINGS_PCT = float(_opt("SPLIT_MIN_SAVINGS_PCT", "10"))
 113  SPLIT_PAUSE_MINUTES = float(_opt("SPLIT_PAUSE_MINUTES", "60"))
 116  DRY_RUN_FAIL_RETURN = DRY_RUN and _opt("DRY_RUN_FAIL_RETURN", "false").lower() in ("1", "true", "yes")
 126  PLAN_DROP_MIN_INR = float(_opt("PLAN_DROP_MIN_INR", "300"))
 129  PLAN_HOTEL_GAP_HOURS = float(_opt("PLAN_HOTEL_GAP_HOURS", "24"))
```

- **TBO settings: none.** No credentials, endpoint, agency/member ID or staging/live switch exists in `config.py`, `OpsSettings` or `.env.example`.
- **Payment-gateway settings: none.** Payment happens on LetsFG's own pages.
- **`LETSFG_API_KEY` is required at import:** `config.py` calls `SystemExit` if it's missing (lines 61–62).

### 6.3 `.env.example`: supplier and payment entries (verbatim)

`.env.example:17-69`

```bash
# ── LetsFG Developer REST API key (letsfg.co → developers) ───────────
# LETSFG_TOKEN is also accepted for existing setups.
LETSFG_API_KEY=letsfg_REPLACE_ME

# ── Booking rules ────────────────────────────────────────────────────
CURRENCY=INR
BOOKING_RULE=Pick the cheapest nonstop economy flight inside the requested time window. If there is no nonstop, pick the cheapest one-stop flight with total journey under 6 hours.
# Hard cap per person; leave empty for no cap
MAX_PRICE=15000
# true = search and pick only, never actually book (use for testing)
DRY_RUN=true

# Slack member IDs (comma-separated) told when a booking needs a human, e.g.
# LetsFG still refuses after the traveller added passport details.
TRAVEL_ADMIN_SLACK_IDS=
# Travel admins are also the only people who can book for others
# (/traveldesk … for @asha @ravi — the group booking flow).
# Most travellers one group booking may cover, in Slack and on /book (one ticket each).
GROUP_MAX=12
# Who gets the "Pay now" link when the card is declined and LetsFG offers a
# secure payment page (Slack member IDs, comma-separated). Empty = traveller.
PAYMENT_APPROVER_SLACK_IDS=
# Fallback lifetime of a pay link when LetsFG doesn't say (minutes)
PAY_LINK_TIMEOUT_MINUTES=60
# "I don't have a passport": show other flights departing within ± this many hours
ALT_WINDOW_HOURS=3

# Pay link still unpaid at this share of its lifetime (after the reminder at half):
# send it to these backups (empty = TRAVEL_ADMIN_SLACK_IDS) and tell OPS_SLACK_CHANNEL. 0 = off
PAYMENT_BACKUP_APPROVER_SLACK_IDS=
PAY_ESCALATE_AT=0.8

# How long to keep checking for the ticket after booking starts
POLL_SECONDS=45
POLL_MAX_MINUTES=30
# Still not ticketed after that ('timeout'): re-check every N minutes, for up to N hours (0 = off)
TIMEOUT_RECHECK_MINUTES=15
TIMEOUT_RECHECK_HOURS=72
# A confirmation card older than this re-checks the price on Confirm instead of booking (0 = off)
CONFIRM_CARD_MINUTES=20
# Slack: book this many seconds after the card unless Edit / Cancel (0 = always wait
# for Confirm). Only with DRY_RUN=false, MAX_PRICE set and the fare under it, and a
# complete traveller profile.
AUTO_BOOK_SECONDS=0
# Round trips: also price two one-way tickets; book them only if they save at least
# SPLIT_MIN_SAVINGS_INR or SPLIT_MIN_SAVINGS_PCT % of the round-trip fare (the higher).
SPLIT_SEARCH=true
SPLIT_MIN_SAVINGS_INR=1000
SPLIT_MIN_SAVINGS_PCT=10
# After LetsFG refuses a search for allowance (402/429): round-trip fare only, this long
SPLIT_PAUSE_MINUTES=60
# Testing only (needs DRY_RUN=true): the return leg of two one-way tickets "fails"
DRY_RUN_FAIL_RETURN=false
```

`.env.example:91-130`

```bash
# --- Ops layer (traveldesk.ops) ---
# SQLAlchemy URL for the ops_* tables. Empty = the SQLite file above (DATABASE_PATH),
# next to the bot's own tables. Later: postgresql+psycopg://user:pass@host/traveldesk
OPS_DATABASE_URL=
# Booking supplier behind the Supplier interface: letsfg (live) | tbo (stub until credentials)
SUPPLIER=letsfg
# Channel for ops alerts and the daily digest (name like #travel-ops, or its ID C…).
# Invite the bot to it: /invite @TravelDesk
OPS_SLACK_CHANNEL=#travel-ops
# Watchdog: how often it runs, and what counts as worth telling someone
WATCHDOG_INTERVAL_HOURS=3
FARE_DROP_THRESHOLD_PAISE=50000
SCHEDULE_DRIFT_MINUTES=20
# Exchange rates (Frankfurter, ECB daily rates, no key). One setting for both:
#  - the ops ledger: non-INR bookings converted to INR at the booking date's rate
#  - the UI dashboard (traveldeskbot-UI server/api.ts): AI cost in rupees; it reads this file
FX_API_BASE=https://api.frankfurter.dev/v1
# The ledger catch-up job records completed bookings it missed (e.g. no FX rate yet) this far back
LEDGER_CATCHUP_DAYS=30

# End-of-day leakage digest (posted to OPS_SLACK_CHANNEL)
DIGEST_TIME_IST=19:00
REFUND_PENDING_MAX_DAYS=7
# Your company's GSTIN: invoices billed to any other GSTIN are flagged (empty = only check validity)
COMPANY_GSTIN=
# GST: your state code (e.g. 27); empty = first two digits of COMPANY_GSTIN. Same state as the supplier
# → CGST+SGST, else IGST. Without COMPANY_GSTIN, GST is still computed but ITC shows "n/a".
COMPANY_STATE_CODE=
# Dashboard base URL for [Open booking] buttons (empty = no button), e.g. http://mac-mini.local:5173
DASHBOARD_URL=
# Ledger: a booking-time (charged) debit with no ticket after this → digest "Charged, no ticket"
# (also when a pending group traveller is moved to "needs action"). e.g. 90m, 2h, 1h30m
TICKET_TIMEOUT=2h
# An unpaid supplier pay link older than this → digest "Awaiting payment"
AWAITING_PAYMENT_ALERT=30m
# Group booking: per_traveller = re-search and book a fresh offer per traveller (default);
# shared = book the one picked offer for everyone (only once LetsFG confirms offers can be reused)
GROUP_OFFER_MODE=per_traveller
# A re-priced fare may rise this much (%) and stay within MAX_PRICE and still book without asking
PRICE_TOLERANCE_PCT=5
```

`.env.example:136-141`

```bash
# Trip planner (/plan). Each price re-check of a held trip is one LetsFG search.
PLAN_WATCH_HOURS=6
PLAN_DROP_MIN_INR=300
# LetsFG books a traveller's flight and stay at least 24 hours apart.
PLAN_HOTEL_GAP_HOURS=24
PLAN_STEP_TIMEOUT=150
```

---

## 7. Tests and fixtures

**Supplier layer** (`tests/ops/`):
- `test_supplier.py`: the protocol, the LetsFG adapter with the REST client stubbed, and the TBO stub
- `fakes.py`: `FakeSupplier` and `make_offer`, an in-memory `Supplier`
- `conftest.py`
- `test_watchdog.py`: uses `FakeSupplier`, including "a supplier that reports schedule times in get_booking (TBO)" at line 150
- `test_group.py`, `test_group_pricing.py`, `test_records.py`, `test_debit_lifecycle.py`, `test_legacy.py`, `test_ledger_catchup.py`, `test_digest.py`

**LetsFG client and the code that wraps it:**
- `tests/test_letsfg_rest.py`: HTTP via `httpx.MockTransport`, with a `FakeAPI` class at line 35
- `tests/test_payment_link.py`
- `tests/test_letsfg_booking.py`
- `tests/test_need_info_flow.py`
- `tests/test_passport_restriction.py`
- `tests/test_domestic_flow.py`
- `tests/test_hotel_details.py`
- `tests/test_trip_planner.py`: hotel HTTP at line 498
- `tests/test_compact_offers.py`: realistic raw offer at line 26
- `tests/test_travel_policy.py`: monkeypatches `letsfg_rest` at lines 402, 415, 431, 829
- `tests/test_traveller_profile.py`

**Fixtures:**
- `tests/fixtures/plan/flights/*.json`: 7 routes. These are pick records saved from `bookings.details`, not raw offers.
- `tests/fixtures/plan/hotels/*.json`: 4 cities, in the planner's `rates` form (§2.6)
- `tests/fixtures/plan/destination/*.json`
- `tests/plan_fixtures.py`: rebuilds LetsFG-shaped offers from the flight fixtures
- `tests/eval/plan_cases.json`

**Example test 1**, `tests/ops/test_supplier.py:68-118` (adapter with the client stubbed):

`tests/ops/test_supplier.py:68-118`

```python
@pytest.fixture
def rest(monkeypatch):
    """Stub the LetsFG REST client the adapter imports lazily."""
    from traveldesk.clients import letsfg_rest

    calls = []

    def search_flights(**kw):
        calls.append(("search", kw))
        cheaper = {**RAW, "id": "wo_2", "price": 9800.0}
        return {"status": "ok", "search_id": "ws_2", "offers": [cheaper]}

    def book_flight(search_id, offer_id, passenger, key):
        calls.append(("book", (search_id, offer_id, key)))
        return {"status": "booking_in_progress", "booking_ref": "bk_9"}

    def get_booking(ref):
        calls.append(("get", ref))
        return {"status": "completed", "pnr": "XYZ789", "charged_amount": 10428.0}

    monkeypatch.setattr(letsfg_rest, "search_flights", search_flights)
    monkeypatch.setattr(letsfg_rest, "book_flight", book_flight)
    monkeypatch.setattr(letsfg_rest, "get_booking", get_booking)
    return calls


def test_letsfg_price_check_finds_same_flight_by_signature(rest):
    q = LetsFGSupplier().price_check(offer_from_raw(RAW, "ws_1"), trace_id="t")
    assert q.available and q.fare_paise == 980_000
    assert q.offer.offer_id == "wo_2" and q.offer.search_id == "ws_2"
    assert rest[0][1]["date_from"] == "2026-12-01"


def test_letsfg_price_check_flight_gone(rest, monkeypatch):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(
        letsfg_rest, "search_flights", lambda **kw: {"status": "ok", "search_id": "s", "offers": []}
    )
    q = LetsFGSupplier().price_check(offer_from_raw(RAW, "ws_1"), trace_id="t")
    assert not q.available and q.fare_paise is None


def test_letsfg_book_and_get_booking(rest):
    sup = LetsFGSupplier()
    td = TravelerDetails("U1", "A", "B", "a@example.com", "+91")
    r = sup.book(offer_from_raw(RAW, "ws_1"), td, idempotency_key="k1", trace_id="t")
    assert (r.state, r.supplier_ref) == ("pending", "bk_9")
    assert rest[-1] == ("book", ("ws_1", "wo_1", "k1"))
    g = sup.get_booking("bk_9", trace_id="t")
    assert (g.state, g.pnr, g.fare_paise) == ("ticketed", "XYZ789", 1_042_800)
```

**Example test 2**, `tests/test_letsfg_rest.py:35-72` + `111-141` (HTTP-level, no network):

`tests/test_letsfg_rest.py:35-72`

```python
class FakeAPI:
    """Scripted LetsFG API. `routes` maps (method, path) → list of (status, body)."""

    def __init__(self, routes):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path.replace("/developers/api/v1", ""))
        script = self.routes.get(key)
        if not script:
            raise AssertionError(f"unexpected call {key}")
        status, body = script.pop(0) if len(script) > 1 else script[0]
        return httpx.Response(status, json=body)

    def bodies(self, path):
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith(path) and r.content]


@pytest.fixture
def api(monkeypatch):
    def install(routes):
        fake = FakeAPI(routes)
        client = httpx.Client(
            base_url="https://letsfg.co/developers/api/v1",
            headers={"X-API-Key": "dev-key-test"},
            transport=httpx.MockTransport(fake.handler),
        )
        monkeypatch.setattr(letsfg_rest, "_http_singleton", client)
        monkeypatch.setattr(letsfg_rest.time, "sleep", lambda _s: None)
        return fake

    yield install
    letsfg_rest._http_singleton = None


# --- search ----------------------------------------------------------------
```

`tests/test_letsfg_rest.py:111-141`

```python
def test_book_maps_passenger_and_sends_idempotency_key(api):
    fake = api(
        {
            ("POST", "/flights/book"): [
                (
                    202,
                    {
                        "ok": True,
                        "booking_id": "BKG-1",
                        "state": "authorised",
                        "charged": 0,
                    },
                )
            ]
        }
    )
    out = letsfg_rest.book_flight("SRCH-1", "OFF-1", TRAVELLER, "td-7-abc")
    assert out["status"] == "booking_in_progress"
    assert out["booking_ref"] == "BKG-1"
    assert "pnr" not in out  # nothing claimed at book time

    body = fake.bodies("/flights/book")[0]
    assert body["search_id"] == "SRCH-1" and body["offer_id"] == "OFF-1"
    assert body["idempotency_key"] == "td-7-abc"
    assert body["contact_email"] == "raj@example.com"
    p = body["passengers"][0]
    assert p["given_name"] == "Raj" and p["family_name"] == "Gupta"
    assert p["phone_number"] == "+919800000000"
    assert "phone" not in p
    assert p["gender"] == "m"
    assert p["born_on"] == "1990-01-02"
```

---

## 8. Python, model style, lint and type checks

- **Python:** `requires-python = ">=3.12,<3.13"` (`pyproject.toml`). `.python-version` = `3.12`. Code uses 3.12 syntax, for example PEP 695 generics in `base.logged_call[T]`.
- **Models, by layer:**
  - **Supplier value types:** `@dataclass(frozen=True)` in `ops/supplier/base.py`. Money is `int` paise, times are aware UTC `datetime`, raw supplier data is kept in `raw: dict[str, Any]` (excluded from compare and repr).
  - **Mutable dataclasses** elsewhere: `fare_choice.Choice` (frozen), `traveller_profile.ValidationResult`, `web/searches.Search`, `policy/evaluate._Direction`, and in `ops/{digest,flow,fx,group,gst,gst_report,watchdog}.py`. There are 26 `@dataclass` uses in `src`.
  - **Persistence:** SQLAlchemy 2.0 declarative (`Mapped[...]`, `mapped_column`) in `ops/models.py` and `policy/models.py`. Enums are `enum.StrEnum`, stored as VARCHAR + CHECK. Migrations use Alembic with `ops_alembic_version`.
  - **Pydantic:** used only for settings (`pydantic-settings` `BaseSettings` in `ops/settings.py`). **No pydantic `BaseModel` anywhere in `src`.**
  - **TypedDict:** only `plan/shape.py`, the plan page's shape.
  - **Plain dicts:** everything that comes from or goes to LetsFG, and the pick record.
  - **`Protocol`:** `ops.supplier.base.Supplier` is `@runtime_checkable`.
- **Lint:** ruff `0.17.5` (`pyproject.toml [tool.ruff]`). `target-version = "py312"`, `line-length = 110`, select `E, W, F, I, UP, B, BLE`, ignore `E501`. Tests also ignore `B011, BLE001, F811`. isort first-party: `traveldesk`, `tests`.
- **Pre-commit** (`.pre-commit-config.yaml`):
  - ruff-check, ruff-format `--check`
  - end-of-file-fixer, trailing-whitespace, check-yaml, check-toml, check-added-large-files, detect-private-key
  - a local hook that refuses `.env`, `travellers.json` and `*.db` files
- **Type checking: none.** No mypy, pyright or pyre config or dependency exists. Type hints are present throughout but aren't checked.
- **Tests:** pytest 8, `testpaths = ["tests"]`, `pythonpath = ["src", "."]`, `addopts = "-q"`.
