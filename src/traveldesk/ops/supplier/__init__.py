"""Supplier layer.

`get_supplier()` picks the flight implementation from SUPPLIER (letsfg | tbo);
`get_hotel_supplier()` picks the hotel one from HOTEL_SUPPLIER, falling back to SUPPLIER.
"""

from __future__ import annotations

from traveldesk.ops.settings import get_settings
from traveldesk.ops.supplier.base import (
    BookingResult,
    CancelResult,
    FareConditions,
    Leg,
    Offer,
    PaymentMode,
    Prepaid,
    PriceQuote,
    SearchQuery,
    SearchResult,
    Segment,
    Supplier,
    SupplierError,
    SupplierUnsupported,
    TravelerDetails,
    new_trace_id,
    payment_mode,
)
from traveldesk.ops.supplier.hotel_base import (
    City,
    Guest,
    Hotel,
    HotelBookingRequest,
    HotelBookingResult,
    HotelQuery,
    HotelSearchResult,
    HotelSupplier,
    RoomRate,
)

__all__ = [
    "BookingResult",
    "CancelResult",
    "City",
    "FareConditions",
    "Guest",
    "Hotel",
    "HotelBookingRequest",
    "HotelBookingResult",
    "HotelQuery",
    "HotelSearchResult",
    "HotelSupplier",
    "Leg",
    "Offer",
    "PaymentMode",
    "Prepaid",
    "PriceQuote",
    "RoomRate",
    "SearchQuery",
    "SearchResult",
    "Segment",
    "Supplier",
    "SupplierError",
    "SupplierUnsupported",
    "TravelerDetails",
    "get_hotel_supplier",
    "get_supplier",
    "new_trace_id",
    "payment_mode",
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


def get_hotel_supplier(name: str | None = None) -> HotelSupplier:
    if not name:
        settings = get_settings()
        name = settings.hotel_supplier or settings.supplier
    name = name.lower()
    if name == "letsfg":
        from traveldesk.ops.supplier.letsfg_hotels import LetsFGHotels

        return LetsFGHotels()
    if name == "tbo":
        from traveldesk.ops.supplier.tbo_hotels import TBOHotels

        return TBOHotels()
    raise ValueError(f"unknown HOTEL_SUPPLIER {name!r} (letsfg | tbo)")
