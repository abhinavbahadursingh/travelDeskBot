"""Hotel supplier protocol and its supplier-neutral value types.

Same rules as the flight side (base.py): money in INR paise, times aware UTC, every call
through `logged_call`, and only the adapter that made a `raw` dict may read it. Ids are
strings whatever the supplier uses (LetsFG's city and hotel codes are integers).

How a hotel supplier is paid is not part of the protocol either: see base.payment_mode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from traveldesk.ops.supplier.base import CancelResult


@dataclass(frozen=True)
class City:
    supplier: str
    city_id: str
    name: str


@dataclass(frozen=True)
class HotelQuery:
    city: City
    check_in: date
    check_out: date
    adults: int = 1
    rooms: int | None = None  # None = the supplier's default (LetsFG: one room for everyone)
    near: str | None = None  # a landmark or area to search around
    max_total_paise: int | None = None  # whole stay, every room


@dataclass(frozen=True)
class RoomRate:
    supplier: str
    rate_id: str
    room: str | None
    board: str | None
    total_paise: int  # INR paise for the whole stay and every room
    currency: str = "INR"  # what the supplier quoted in
    refundable: bool | None = None  # None = the supplier didn't say
    free_cancel_until: datetime | None = None  # aware UTC
    cancellation_policy: str | None = None
    bed: str | None = None
    max_occupancy: int | None = None
    room_size_m2: float | None = None
    room_view: str | None = None
    expires_at: datetime | None = None  # the supplier stops holding this price after this (UTC)
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Hotel:
    supplier: str
    hotel_id: str
    name: str
    stars: float | None = None
    address: str | None = None
    city: str | None = None
    country: str | None = None
    lat: float | None = None
    lon: float | None = None
    guest_rating: float | None = None
    review_count: int | None = None
    chain: str | None = None
    amenities: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    rates: tuple[RoomRate, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def cheapest(self) -> RoomRate | None:
        """The lowest total; on a tie, a rate with breakfast (as plan/steps._rates chooses)."""
        if not self.rates:
            return None
        return min(self.rates, key=lambda r: (r.total_paise, "breakfast" not in (r.board or "").lower()))


@dataclass(frozen=True)
class HotelSearchResult:
    query: HotelQuery
    hotels: tuple[Hotel, ...]
    searched_at: datetime  # aware UTC
    caveats: tuple[str, ...] = ()
    currency: str = "INR"  # what the supplier quoted in; every total_paise is INR


@dataclass(frozen=True)
class Guest:
    title: str  # Mr / Ms / Mx …
    first_name: str = field(repr=False)
    last_name: str = field(repr=False)
    date_of_birth: str | None = field(default=None, repr=False)  # ISO date


@dataclass(frozen=True)
class HotelBookingRequest:
    hotel: Hotel
    rate: RoomRate
    query: HotelQuery
    guests: tuple[Guest, ...]
    email: str = field(repr=False)
    phone: str = field(repr=False)
    idempotency_key: str


HotelBookingState = Literal[
    "pending",
    "confirmed",
    "failed",
    "needs_attention",
    "blocked",
    "price_changed",
    "awaiting_payment",
    "cancelled",
]


@dataclass(frozen=True)
class HotelBookingResult:
    """state:
    pending          accepted, not confirmed yet: poll get_booking(supplier_ref)
    confirmed        booked; `confirmation` is the supplier's confirmation number
    failed           refused or ended; nothing booked
    needs_attention  the supplier wants a human
    blocked          not sellable yet (LetsFG's 24-hour flight/hotel rule): retry at `available_from`
    price_changed    the rate moved; `new_total_paise` is the new total. Nothing booked
    awaiting_payment a pay page must be used first
    cancelled
    """

    state: HotelBookingState
    supplier_ref: str | None = None
    confirmation: str | None = None
    hotel_name: str | None = None
    room: str | None = None
    total_paise: int | None = None
    new_total_paise: int | None = None
    available_from: datetime | None = None  # aware UTC
    message: str = ""
    invoice_no: str | None = None
    invoice_amount_paise: int | None = None
    gst_no: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@runtime_checkable
class HotelSupplier(Protocol):
    name: str

    def find_city(self, name: str, *, trace_id: str) -> City | None:
        """The supplier's city for a place name, or None when it lists no hotels there."""
        ...

    def search(self, q: HotelQuery, *, trace_id: str) -> HotelSearchResult: ...

    def book(self, req: HotelBookingRequest, *, trace_id: str) -> HotelBookingResult:
        """Book the rate. The same req.idempotency_key twice must never create two bookings."""
        ...

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> HotelBookingResult: ...

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult: ...
