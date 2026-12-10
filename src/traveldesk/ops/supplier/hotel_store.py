"""The planner's stored hotel search ↔ the hotel_base types.

Trips keep a hotel search in their state (plan/steps.stays) in the form LetsFG answered it,
and saved trips and tests/fixtures/plan/hotels/*.json have it in that form too:

    found = {"city": {"city_id", "city_name"}, "rates": [rate, ...], "rooms": {hotel_id: [...]},
             "rooms_searched": int, "searched_at": int (epoch s), "currency": str}
    rate  = {"hotel": {hotel fields}, "offer": {room offer fields, "price" in rupees}, "rooms": int}

Readers outside the planner (hotels/details, policy, plan/costs, trips/snapshot) read those
dicts, so the form stays. This module writes it from a HotelSearchResult and reads a rate back
as (Hotel, RoomRate) for choosing, showing and booking.

- A LetsFG rate is stored exactly as before: its hotel and offer dicts as LetsFG sent them.
- Another supplier's rate is stored in the same keys, with "supplier" on the rate and the
  supplier's rate id in offer["rate_id"]. Any rate without "supplier" is LetsFG's.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from traveldesk.ops.supplier import letsfg_hotels
from traveldesk.ops.supplier.hotel_base import City, Hotel, HotelSearchResult, RoomRate

# Keys letsfg_hotels adds to a rate's raw offer for booking; they are not LetsFG's.
_ADDED = ("hotel_code", "city", "searched_at")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def _rupees(paise: int) -> int | float:
    return paise // 100 if paise % 100 == 0 else paise / 100


def supplier_of(rate: dict | None) -> str:
    return str((rate or {}).get("supplier") or "letsfg")


def city_dict(city: City) -> dict[str, Any]:
    """found["city"]: LetsFG's own city dict for LetsFG."""
    if city.supplier == "letsfg":
        return letsfg_hotels._city_body(city)
    return {"city_id": city.city_id, "city_name": city.name}


def city_from_stored(city: dict, supplier: str = "letsfg") -> City:
    return City(supplier, str(city.get("city_id")), str(city.get("city_name") or ""))


def hotel_dict(h: Hotel) -> dict[str, Any]:
    if h.supplier == "letsfg":
        return dict(h.raw)
    return {
        "hotel_code": h.hotel_id,
        "name": h.name,
        "stars": h.stars,
        "address": h.address,
        "city": h.city,
        "country": h.country,
        "lat": h.lat,
        "lon": h.lon,
        "guest_rating": h.guest_rating,
        "review_count": h.review_count,
        "chain": h.chain,
        "amenities": list(h.amenities),
        "images": list(h.images),
    }


def offer_dict(r: RoomRate) -> dict[str, Any]:
    if r.supplier == "letsfg":
        return {k: v for k, v in r.raw.items() if k not in _ADDED}
    out = {
        "rate_id": r.rate_id,
        "room": r.room,
        "board": r.board,
        "price": _rupees(r.total_paise),
        "currency": r.currency,
        "refundable": r.refundable,
        "free_cancellation_until": _iso(r.free_cancel_until),
        "cancellation_policy": r.cancellation_policy,
        "bed": r.bed,
        "max_occupancy": r.max_occupancy,
        "room_size_m2": r.room_size_m2,
        "room_view": r.room_view,
    }
    return {k: v for k, v in out.items() if v is not None}


def rate_dict(h: Hotel, r: RoomRate, rooms: int | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"hotel": hotel_dict(h), "offer": offer_dict(r)}
    if h.supplier != "letsfg":
        out["supplier"] = h.supplier
    if rooms is not None:
        out["rooms"] = rooms
    return out


def found_dict(res: HotelSearchResult, *, rates: list[dict], rooms: dict, rooms_searched: int) -> dict:
    return {
        "city": city_dict(res.query.city),
        "rates": rates,
        "rooms": rooms,
        "rooms_searched": rooms_searched,
        "searched_at": int(res.searched_at.timestamp()),
        "currency": res.currency,
    }


def read_rate(rate: dict, found: dict | None = None, *, currency: str = "INR") -> tuple[Hotel, RoomRate]:
    """A stored rate → (Hotel, RoomRate). `found`: the stored search it came from (its city,
    searched_at and currency); without it the rate still reads, with no city or rate hold."""
    found = found or {}
    supplier = supplier_of(rate)
    h, o = dict(rate.get("hotel") or {}), dict(rate.get("offer") or {})
    searched_at = int(found.get("searched_at") or 0)
    cur = str(found.get("currency") or currency)
    if supplier == "letsfg":
        code = h.get("hotel_code")
        hotel = letsfg_hotels._hotel(
            {**h, "hotel_code": code, "offers": [o]},
            city=found.get("city") or {},
            searched_at=searched_at,
            currency=cur,
        )
        if not hotel.rates:
            raise ValueError("stored rate has no price")
        if code is None:
            hotel = replace(hotel, hotel_id="")
        rate_ = hotel.rates[0]
        return hotel, rate_ if searched_at else _no_hold(rate_)
    total = o.get("price")
    if not isinstance(total, (int, float)) or isinstance(total, bool):
        raise ValueError("stored rate has no price")
    r = RoomRate(
        supplier=supplier,
        rate_id=str(o.get("rate_id") or ""),
        room=o.get("room"),
        board=o.get("board"),
        total_paise=letsfg_hotels.to_paise(total),
        currency=str(o.get("currency") or cur),
        refundable=o.get("refundable") if isinstance(o.get("refundable"), bool) else None,
        free_cancel_until=letsfg_hotels._utc(o.get("free_cancellation_until")),
        cancellation_policy=o.get("cancellation_policy"),
        bed=o.get("bed"),
        max_occupancy=o.get("max_occupancy"),
        room_size_m2=o.get("room_size_m2"),
        room_view=o.get("room_view"),
        expires_at=(datetime.fromtimestamp(searched_at, UTC) + letsfg_hotels.RATE_HOLD)
        if searched_at
        else None,
        raw=o,
    )
    hotel = Hotel(
        supplier=supplier,
        hotel_id=str(h.get("hotel_code") or ""),
        name=str(h.get("name") or ""),
        stars=h.get("stars"),
        address=h.get("address"),
        city=h.get("city"),
        country=h.get("country"),
        lat=h.get("lat"),
        lon=h.get("lon"),
        guest_rating=h.get("guest_rating"),
        review_count=h.get("review_count"),
        chain=h.get("chain"),
        amenities=tuple(h.get("amenities") or ()),
        images=tuple(h.get("images") or ()),
        rates=(r,),
        raw=h,
    )
    return hotel, r


def _no_hold(r: RoomRate) -> RoomRate:
    return replace(r, expires_at=None)
