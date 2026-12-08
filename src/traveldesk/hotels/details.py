"""One hotel's full details for the "View details" popup, from what the server already holds.

LetsFG's public REST API has no hotel details call: POST /hotels/search is the only source,
and it already returns everything it knows per hotel (address, lat/lon, Google rating and
review count, amenity ids, photos, and every room rate with its cancellation terms). So the
details come from the server's own copy of that search, never from the browser:

  plan   the planner trip's stored stay search (plan/store.py state.stay)       signed in
  trip   a saved trip's hotel item (its private `_rate` snapshot)               trip members
  share  a saved trip's hotel item, through a valid share link (/t/<token>)    the token

LetsFG gives no phone number, check-in/out times or review highlights: those come back as
null / [] and are listed in `missing`, so the page can say "not available".
TODO(phone): a cached lookup by name + coordinates (e.g. Google Places) is proposed and waits
for the user's OK; PHONE_LOOKUP is the hook for it.

Details are cached in memory for CACHE_SECONDS per (source, hotel id). The permission check
runs on every call, before the cache.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select

from traveldesk import config
from traveldesk.ops import db as ops_db
from traveldesk.ops.models import SavedTrip, TripItem, TripItemType
from traveldesk.plan import steps
from traveldesk.plan import store as plan_store
from traveldesk.policy import badges as policy_badges
from traveldesk.trips import service as trips_service
from traveldesk.trips.access import Action
from traveldesk.web.errors import BookingError

CACHE_SECONDS = 6 * 3600
CACHE_MAX = 500
# A planner stay search older than this has prices LetsFG no longer holds (steps.RATE_HOLD_HOURS).
SEARCH_TTL_SECONDS = steps.RATE_HOLD_HOURS * 3600
MAX_PHOTOS = 20

# The planner's chosen stay, for plans saved before stay views carried hotelId.
CHOSEN_STAY = "stay"

# (hotel: the LetsFG hotel dict) -> phone string or None. None = no lookup (see TODO above).
PHONE_LOOKUP: Callable[[dict], str | None] | None = None

AMENITY_LABELS = {
    "wifi": "Wi-Fi",
    "parking": "Parking",
    "pool": "Swimming pool",
    "gym": "Gym",
    "spa": "Spa",
    "restaurant": "Restaurant",
    "bar": "Bar",
    "breakfast": "Breakfast available",
    "air_conditioning": "Air conditioning",
    "pet_friendly": "Pet friendly",
    "laundry": "Laundry",
    "accessibility": "Accessible",
    "business": "Business facilities",
    "family": "Family friendly",
    "entertainment": "Entertainment",
    "outdoor": "Outdoor space",
    "shuttle": "Shuttle",
    "safety": "Safety features",
}

_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cached(key: tuple, build: Callable[[], dict]) -> dict:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    value = build()
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[: CACHE_MAX // 10 or 1]:
                del _cache[k]
        _cache[key] = (now, value)
    return value


def hotel_id_of(rate: dict | None) -> str | None:
    code = ((rate or {}).get("hotel") or {}).get("hotel_code")
    return str(code) if code not in (None, "") else None


# --- sources ---------------------------------------------------------------------------------


def for_plan(plan_id: str, hotel_id: str) -> dict:
    t = plan_store.get(plan_id)
    if t is None:
        raise BookingError(404, "Plan not found.")
    stay = (t.get("state") or {}).get("stay") or {}
    found = stay.get("found") or {}
    if hotel_id == CHOSEN_STAY:
        rate = stay.get("rate")
    else:
        rate = next((r for r in found.get("rates") or [] if hotel_id_of(r) == hotel_id), None)
    if not rate:
        raise BookingError(404, "This hotel isn't in this plan.", code="not_found")
    searched_at = found.get("searched_at")
    booked = t.get("status") in (plan_store.BOOKING, plan_store.BOOKED)
    if not booked and (not searched_at or time.time() - searched_at > SEARCH_TTL_SECONDS):
        raise BookingError(410, "This hotel search has expired. Please search again.", code="search_expired")
    hid = hotel_id_of(rate) or hotel_id
    u = (t.get("state") or {}).get("understanding") or {}

    def build() -> dict:
        rooms = (found.get("rooms") or {}).get(hid) or steps.room_options([rate.get("offer") or {}])
        return normalize(
            rate,
            rooms,
            priced_at=datetime.fromtimestamp(searched_at, UTC).isoformat(timespec="seconds"),
            check_in=u.get("start_date"),
            check_out=u.get("end_date"),
        )

    out = _cached(("plan", plan_id, searched_at, hid), build)
    # Travel policy per room, for the plan's owner, against the live policy (never cached).
    return policy_badges.hotel_rooms(out, rate, t.get("user_id"), city=u.get("destination_city"))


def _hotel_items(s, trip_id: str) -> list[TripItem]:
    return list(
        s.scalars(
            select(TripItem)
            .where(TripItem.trip_id == trip_id, TripItem.type == TripItemType.HOTEL)
            .order_by(TripItem.id)
        )
    )


def _from_items(trip: SavedTrip, items: list[TripItem], hotel_id: str, source: str) -> dict:
    item = next((i for i in items if hotel_id_of((i.payload or {}).get("_rate")) == hotel_id), None)
    if item is None:
        raise BookingError(404, "This hotel isn't in this trip.", code="not_found")
    payload = item.payload or {}
    rate = payload["_rate"]

    def build() -> dict:
        return normalize(
            rate,
            steps.room_options([rate.get("offer") or {}]),
            priced_at=payload.get("priced_at"),
            check_in=trip.start_date.isoformat() if trip.start_date else None,
            check_out=trip.end_date.isoformat() if trip.end_date else None,
        )

    out = _cached((source, trip.id, item.id, payload.get("priced_at"), hotel_id), build)
    if source == "share":  # the open preview shows no company policy
        return out
    return policy_badges.hotel_rooms(out, rate, trip.owner_id, city=trip.destination)


def for_trip(trip_id: str, user: str, hotel_id: str) -> dict:
    with ops_db.session_scope() as s:
        trip, _role = trips_service._trip_for(s, trip_id, user, Action.VIEW)
        return _from_items(trip, _hotel_items(s, trip.id), hotel_id, "trip")


def for_share(token: str, hotel_id: str) -> dict:
    with ops_db.session_scope() as s:
        link = trips_service._usable_link(s, token)
        trip = s.get(SavedTrip, link.trip_id)
        return _from_items(trip, _hotel_items(s, trip.id), hotel_id, "share")


# --- the normalized shape ------------------------------------------------------------------


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _text(v: Any) -> str | None:
    s = str(v).strip() if v is not None else ""
    return s or None


def _nights(check_in: str | None, check_out: str | None) -> int | None:
    try:
        n = (date.fromisoformat(str(check_out)[:10]) - date.fromisoformat(str(check_in)[:10])).days
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _room(o: dict) -> dict:
    refundable = o.get("refundable")
    terms = _text(o.get("cancellation_policy"))
    if not terms and refundable is False:
        terms = "Non-refundable"
    if not terms and refundable and o.get("free_cancellation_until"):
        terms = f"Free cancellation until {o['free_cancellation_until']}"
    return {
        "name": _text(o.get("room")) or "Room",
        "board": _text(o.get("board")),
        "beds": _text(o.get("bed")),
        "max_occupancy": o.get("max_occupancy") if isinstance(o.get("max_occupancy"), int) else None,
        "size_m2": _num(o.get("room_size_m2")),
        "view": _text(o.get("room_view")),
        "price_total": _num(o.get("price")),
        "currency": _text(o.get("currency")) or config.CURRENCY,
        "refundable": refundable if isinstance(refundable, bool) else None,
        "free_cancellation_until": _text(o.get("free_cancellation_until")),
        "cancellation_terms": terms,
    }


def normalize(
    rate: dict,
    rooms: list[dict],
    *,
    priced_at: str | None,
    check_in: str | None,
    check_out: str | None,
) -> dict:
    """The popup's shape. Unknown values are null (or []), and named in `missing`."""
    h = rate.get("hotel") or {}
    lat, lng = _num(h.get("lat")), _num(h.get("lon"))
    address = ", ".join(
        p for p in (_text(h.get("address")), _text(h.get("city")), _text(h.get("country"))) if p
    )
    phone = None
    if PHONE_LOOKUP is not None:
        try:
            phone = _text(PHONE_LOOKUP(h))
        except Exception:  # noqa: BLE001 — a failed lookup is "not available", not an error
            phone = None
    score, count = _num(h.get("guest_rating")), h.get("review_count")
    amenities = [
        {"id": str(a), "label": AMENITY_LABELS.get(str(a), str(a).replace("_", " ").capitalize())}
        for a in h.get("amenities") or []
        if a
    ]
    photos = [str(p) for p in h.get("images") or [] if isinstance(p, str) and p.startswith("https://")]
    out = {
        "hotel_id": hotel_id_of(rate),
        "name": _text(h.get("name")) or "Hotel",
        "stars": _num(h.get("stars")),
        "chain": _text(h.get("chain")),
        "address": address or None,
        "lat": lat,
        "lng": lng,
        "phone": phone,
        "photos": photos[:MAX_PHOTOS],
        "amenities": amenities,
        "rooms": [_room(o) for o in rooms],
        "check_in_date": _text(check_in),
        "check_out_date": _text(check_out),
        "nights": _nights(check_in, check_out),
        "check_in_time": None,  # LetsFG's REST search has no check-in/out times
        "check_out_time": None,
        "reviews": {
            "score": score,
            "scale": 5,
            "count": count if isinstance(count, int) else None,
            "source": "Google" if score is not None else None,
            "highlights": [],  # LetsFG returns no review text
        },
        "price_as_of": _text(priced_at),
    }
    checks = {
        "stars": out["stars"] is None,
        "address": out["address"] is None,
        "location": lat is None or lng is None,
        "phone": phone is None,
        "photos": not photos,
        "amenities": not amenities,
        "rooms": not out["rooms"],
        "check_in_time": True,
        "check_out_time": True,
        "review_score": score is None,
        "review_highlights": True,
        "price_as_of": out["price_as_of"] is None,
    }
    out["missing"] = [k for k, gone in checks.items() if gone]
    return out
