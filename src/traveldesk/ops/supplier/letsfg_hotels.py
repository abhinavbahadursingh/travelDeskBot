"""LetsFG hotels: adapts the REST client (traveldesk.clients.letsfg_rest) to `HotelSupplier`.

What LetsFG has: POST /hotels/destinations (city), /hotels/search, /hotels/book and
GET /hotels/booking/{job}. No cancel API. A searched rate keeps its price for 6 hours.
A flight and a stay for the same traveller are sold at least 24 hours apart: book() then
answers `blocked` with `available_from`.

book() sends exactly the body plan/service._book_stay sends today, so either path books
the same way.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from traveldesk.ops.supplier.base import CancelResult, SupplierError, SupplierUnsupported, logged_call
from traveldesk.ops.supplier.hotel_base import (
    City,
    Hotel,
    HotelBookingRequest,
    HotelBookingResult,
    HotelQuery,
    HotelSearchResult,
    RoomRate,
)
from traveldesk.ops.units import IST, as_utc, to_paise

# plan/steps.RATE_HOLD_HOURS: LetsFG keeps a searched hotel rate's price this long.
RATE_HOLD = timedelta(hours=6)

_STATE = {
    "succeeded": "confirmed",
    "failed": "failed",
    "attention": "needs_attention",
    "in_progress": "pending",
}


def _rest():
    # Imported lazily: letsfg_rest imports traveldesk.config, which needs the bot's secrets.
    from traveldesk.clients import letsfg_rest

    return letsfg_rest


def _num(v: Any) -> float | None:
    """A number as LetsFG sent it (an int stays an int, so stored and shown values don't change)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _text(v: Any) -> str | None:
    """Text as LetsFG sent it (not trimmed: the plan shows it as before); blank → None."""
    s = str(v) if v is not None else ""
    return s if s.strip() else None


def _utc(value: Any, *, naive_tz=None) -> datetime | None:
    """ISO text → aware UTC. Without an offset: read in `naive_tz`, else None (never guessed)."""
    try:
        dt = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        return as_utc(dt, naive_tz=naive_tz) if naive_tz else None
    return as_utc(dt)


def _city_body(city: City) -> dict[str, Any]:
    """Back to the dict letsfg_rest.hotel_city returned (LetsFG's city id is an integer)."""
    cid: Any = int(city.city_id) if city.city_id.isdigit() else city.city_id
    return {"city_id": cid, "city_name": city.name}


def _rate(o: dict, i: int, *, hotel_code: Any, city: dict, searched_at: int, currency: str) -> RoomRate:
    occupancy = o.get("max_occupancy")
    return RoomRate(
        supplier="letsfg",
        rate_id=str(o.get("combination_id_v2") or o.get("combination_id") or f"{hotel_code}-{i}"),
        room=_text(o.get("room")),
        board=_text(o.get("board")),
        total_paise=to_paise(o["price"]),
        currency=str(o.get("currency") or currency),
        refundable=o.get("refundable") if isinstance(o.get("refundable"), bool) else None,
        free_cancel_until=_utc(o.get("free_cancellation_until")),
        cancellation_policy=_text(o.get("cancellation_policy")),
        bed=_text(o.get("bed")),
        max_occupancy=occupancy if isinstance(occupancy, int) and not isinstance(occupancy, bool) else None,
        room_size_m2=_num(o.get("room_size_m2")),
        room_view=_text(o.get("room_view")),
        expires_at=datetime.fromtimestamp(searched_at, UTC) + RATE_HOLD,
        raw={**o, "hotel_code": hotel_code, "city": city, "searched_at": searched_at},
    )


def _hotel(h: dict, *, city: dict, searched_at: int, currency: str) -> Hotel:
    code = h["hotel_code"]
    priced = [o for o in h.get("offers") or [] if isinstance(o, dict) and _num(o.get("price")) is not None]
    reviews = h.get("review_count")
    return Hotel(
        supplier="letsfg",
        hotel_id=str(code),
        name=_text(h.get("name")) or "",
        stars=_num(h.get("stars")),
        address=_text(h.get("address")),
        city=_text(h.get("city")),
        country=_text(h.get("country")),
        lat=_num(h.get("lat")),
        lon=_num(h.get("lon")),
        guest_rating=_num(h.get("guest_rating")),
        review_count=reviews if isinstance(reviews, int) and not isinstance(reviews, bool) else None,
        chain=_text(h.get("chain")),
        amenities=tuple(str(a) for a in h.get("amenities") or [] if a),
        images=tuple(str(p) for p in h.get("images") or [] if isinstance(p, str)),
        rates=tuple(
            _rate(o, i, hotel_code=code, city=city, searched_at=searched_at, currency=currency)
            for i, o in enumerate(priced)
        ),
        raw={k: v for k, v in h.items() if k != "offers"},
    )


def book_body(req: HotelBookingRequest) -> dict[str, Any]:
    """The /hotels/book body, key for key as plan/service._book_stay builds it (None values dropped)."""
    o, q = req.rate.raw, req.query
    body = {
        "session_id": o["session_id"],
        "hotel_code": o["hotel_code"],
        "combination_id": o.get("combination_id"),
        "combination_id_v2": o["combination_id_v2"],
        "expected_price": o["price"],
        "expected_cost": o.get("expected_cost", 0),
        "currency": o.get("currency") or req.rate.currency,
        "fx_rate": o.get("fx_rate"),
        "hotel_name": req.hotel.raw.get("name") if req.hotel.raw else (req.hotel.name or None),
        **o["city"],
        "check_in": q.check_in.isoformat(),
        "check_out": q.check_out.isoformat(),
        "adults": len(req.guests),
        "guests": [
            {
                "title": g.title,
                "first_name": g.first_name,
                "last_name": g.last_name,
                "date_of_birth": g.date_of_birth,
            }
            for g in req.guests
        ],
        "email": req.email,
        "phone": req.phone,
        "room_name": o.get("room"),
        "board": o.get("board"),
        "refundable": o.get("refundable"),
        "free_cancellation_until": o.get("free_cancellation_until"),
        "searched_at": o["searched_at"],
        "idempotency_key": req.idempotency_key,
    }
    return {k: v for k, v in body.items() if v is not None}


def _book_result(r: dict) -> HotelBookingResult:
    status = r.get("status")
    message = str(r.get("message") or "")
    if status == "started":
        return HotelBookingResult("pending", supplier_ref=_text(r.get("job_id")), message=message, raw=r)
    if status == "blocked":
        return HotelBookingResult(
            "blocked",
            available_from=_utc(r.get("available_from"), naive_tz=IST),  # LetsFG writes IST, no offset
            message=message,
            raw=r,
        )
    if status == "price_changed":
        now = _num((r.get("change") or {}).get("now"))
        return HotelBookingResult(
            "price_changed",
            new_total_paise=to_paise(now) if now is not None else None,
            message=message,
            raw=r,
        )
    return HotelBookingResult("failed", message=message or "The stay couldn't be booked.", raw=r)


class LetsFGHotels:
    name = "letsfg"
    payment_mode = "pay_link"

    def find_city(self, name: str, *, trace_id: str) -> City | None:
        def call() -> City | None:
            r = _rest().hotel_city(name)
            return City("letsfg", str(r["city_id"]), str(r.get("city_name") or name)) if r else None

        return logged_call(self.name, "hotel_city", trace_id, call)

    def search(self, q: HotelQuery, *, trace_id: str) -> HotelSearchResult:
        def call() -> HotelSearchResult:
            city = _city_body(q.city)
            found = _rest().search_hotels(
                city,
                q.check_in.isoformat(),
                q.check_out.isoformat(),
                adults=q.adults,
                rooms=q.rooms,
                near=q.near,
                max_total_price=q.max_total_paise / 100 if q.max_total_paise else None,
            )
            if found.get("status") != "ok":
                raise SupplierError(
                    str(found.get("message") or "hotel search failed"),
                    code=str(found.get("status")),
                    retryable=bool(found.get("allowance")),
                )
            searched_at = int(found["searched_at"])
            currency = str(found.get("currency") or "INR")
            hotels = tuple(
                _hotel(h, city=city, searched_at=searched_at, currency=currency)
                for h in found.get("hotels") or []
                if isinstance(h, dict) and h.get("hotel_code") is not None
            )
            return HotelSearchResult(
                query=q,
                hotels=hotels,
                searched_at=datetime.fromtimestamp(searched_at, UTC),
                caveats=tuple(str(c) for c in found.get("caveats") or []),
                currency=currency,
            )

        return logged_call(self.name, "hotel_search", trace_id, call, city=q.city.city_id)

    def book(self, req: HotelBookingRequest, *, trace_id: str) -> HotelBookingResult:
        def call() -> HotelBookingResult:
            # letsfg_rest.book_hotel retries with the same idempotency_key: never two bookings.
            return _book_result(_rest().book_hotel(book_body(req)))

        return logged_call(
            self.name, "hotel_book", trace_id, call, hotel=req.hotel.hotel_id, key=req.idempotency_key
        )

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> HotelBookingResult:
        def call() -> HotelBookingResult:
            r = _rest().get_hotel_booking(supplier_ref)
            if r.get("transient"):
                raise SupplierError(
                    "hotel booking status temporarily unavailable", code="transient", retryable=True
                )
            return HotelBookingResult(
                _STATE.get(str(r.get("status")), "pending"),
                supplier_ref=supplier_ref,
                confirmation=_text(r.get("confirmation")),
                hotel_name=_text(r.get("hotel")),
                room=_text(r.get("room")),
                message=str(r.get("error") or ""),  # LetsFG says why a booking failed in `error`
                raw=r,
            )

        return logged_call(self.name, "hotel_get_booking", trace_id, call, ref=supplier_ref)

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult:
        def call() -> CancelResult:
            raise SupplierUnsupported("LetsFG has no hotel-cancel API; cancel on letsfg.co")

        return logged_call(self.name, "hotel_cancel", trace_id, call, ref=supplier_ref)
