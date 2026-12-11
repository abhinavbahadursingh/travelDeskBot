"""Hotels on their own: the /hotels page's search and booking (web/hotel_search_api.py).

The planner books a stay as part of a trip (plan/service._book_stay). This is the same hotel
supplier (get_hotel_supplier: LetsFG or TBO) used directly: search a city for dates, look at a
hotel's rooms, book one. The search is kept on the server (hotel_searches) and a booking only
ever names a hotel and a room by their place in that stored search, so prices and booking ids
never come from the browser.

  hotel_searches  one row per search: the query and the stored result (hotel_store's form,
                  plus every hotel's rooms as bookable rates under "offers")
  hotel_bookings  one row per booking attempt, with the supplier's job id and final state

Rules, as the planner keeps them:
- A search's prices are held for steps.RATE_HOLD_HOURS; after that, booking asks for a new search.
- One guest per booking (the signed-in traveller, from their profile): a party needs every
  guest's name, which this page doesn't collect yet.
- The travel policy is checked again just before the booking call (policy/guard.py).
- DRY_RUN stops before the supplier is called.
- LetsFG doesn't sell a stay within 24 hours of a flight for the same traveller: the booking
  comes back "blocked" with the time it can be booked from.

Tables are created on first use, like plan/store.py.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from datetime import UTC, date, datetime, timedelta

from traveldesk import config
from traveldesk.booking import traveller_profile, trip
from traveldesk.hotels import details as hotel_details
from traveldesk.ops.supplier import (
    SupplierError,
    get_hotel_supplier,
    hotel_store,
    new_trace_id,
)
from traveldesk.ops.supplier.hotel_base import Guest, HotelBookingRequest, HotelQuery
from traveldesk.plan import steps
from traveldesk.policy import badges as policy_badges
from traveldesk.policy import guard as policy_guard
from traveldesk.policy import service as policy_service
from traveldesk.web.errors import BookingError

MAX_NIGHTS = 30
MAX_ADULTS = 9
MAX_ROOMS = 5
MAX_AHEAD_DAYS = 365
MAX_TEXT = 80
MAX_HOTELS = 40
MAX_ROOMS_PER_HOTEL = steps.MAX_ROOMS
HOLD_SECONDS = steps.RATE_HOLD_HOURS * 3600

# Booking states the page shows
BOOKING, BOOKED, FAILED, BLOCKED, PRICE_CHANGED, DRY_RUN, ATTENTION = (
    "booking",
    "booked",
    "failed",
    "blocked",
    "price_changed",
    "dry_run",
    "attention",
)
FINAL = {BOOKED, FAILED, BLOCKED, PRICE_CHANGED, DRY_RUN, ATTENTION}

_lock = threading.Lock()

_SEARCH_COLUMNS = [
    ("id", "TEXT PRIMARY KEY"),
    ("user_id", "TEXT NOT NULL"),
    ("query_json", "TEXT NOT NULL"),
    ("found_json", "TEXT NOT NULL"),
    ("created_at", "TEXT NOT NULL"),
]
_BOOKING_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("user_id", "TEXT NOT NULL"),
    ("search_id", "TEXT NOT NULL"),
    ("hotel_id", "TEXT NOT NULL"),
    ("room", "INTEGER NOT NULL"),
    ("idempotency_key", "TEXT NOT NULL"),
    ("supplier", "TEXT NOT NULL"),
    ("status", "TEXT NOT NULL"),
    ("job_id", "TEXT"),
    ("confirmation", "TEXT"),
    ("message", "TEXT NOT NULL DEFAULT ''"),
    ("summary_json", "TEXT NOT NULL"),  # hotel name, room, price, dates: what the page lists
    ("policy_reason", "TEXT"),
    ("created_at", "TEXT NOT NULL"),
    ("updated_at", "TEXT NOT NULL"),
]


def _conn():
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    for table, cols in (("hotel_searches", _SEARCH_COLUMNS), ("hotel_bookings", _BOOKING_COLUMNS)):
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (" + ", ".join(f"{n} {t}" for n, t in cols) + ")")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hotel_searches_user ON hotel_searches(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_hotel_bookings_user ON hotel_bookings(user_id, id)")
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --- the query ---------------------------------------------------------------------------------


def _text(body: dict, key: str, *, required: bool = False) -> str:
    v = " ".join(str(body.get(key) or "").split())
    if required and len(v) < 2:
        raise BookingError(400, "Say which city or area to stay in.", field=key)
    if len(v) > MAX_TEXT or any(c in v for c in "<>{}[]|\\"):
        raise BookingError(400, f"{key} isn't valid.", field=key)
    return v


def _day(body: dict, key: str, label: str) -> date:
    try:
        return date.fromisoformat(str(body.get(key) or "")[:10])
    except ValueError:
        raise BookingError(400, f"Pick a {label} date.", field=key) from None


def _count(body: dict, key: str, lo: int, hi: int, default: int) -> int:
    v = body.get(key, default)
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise BookingError(400, f"{key} isn't a number.", field=key) from None
    if isinstance(v, bool) or not lo <= n <= hi:
        raise BookingError(400, f"{key} must be {lo} to {hi}.", field=key)
    return n


def clean_query(body: dict) -> dict:
    city = _text(body, "city", required=True)
    near = _text(body, "near")
    check_in, check_out = _day(body, "check_in", "check-in"), _day(body, "check_out", "check-out")
    today = trip.today()
    if check_in < today:
        raise BookingError(400, "Check-in can't be in the past.", field="check_in")
    if check_in > today + timedelta(days=MAX_AHEAD_DAYS):
        raise BookingError(400, "Check-in must be within a year.", field="check_in")
    nights = (check_out - check_in).days
    if nights < 1:
        raise BookingError(400, "Check-out must be after check-in.", field="check_out")
    if nights > MAX_NIGHTS:
        raise BookingError(400, f"Stays of up to {MAX_NIGHTS} nights only.", field="check_out")
    adults = _count(body, "adults", 1, MAX_ADULTS, 1)
    rooms = _count(body, "rooms", 1, MAX_ROOMS, 1)
    if rooms > adults:
        raise BookingError(400, "Every room needs at least one adult.", field="rooms")
    return {
        "city": city,
        "near": near,
        "check_in": check_in.isoformat(),
        "check_out": check_out.isoformat(),
        "nights": nights,
        "adults": adults,
        "rooms": rooms,
    }


# --- search ------------------------------------------------------------------------------------


def search(user: str, body: dict) -> dict:
    """Run the search now and keep it. → the page's view (see view())."""
    q = clean_query(body)
    hotels = get_hotel_supplier()
    try:
        city = hotels.find_city(q["city"], trace_id=new_trace_id())
    except SupplierError as e:
        raise BookingError(502, str(e) or "The hotel search failed. Try again.") from e
    if not city:
        raise BookingError(404, f"No hotels are listed for “{q['city']}”. Try a nearby city.", code="no_city")
    hq = HotelQuery(
        city=city,
        check_in=date.fromisoformat(q["check_in"]),
        check_out=date.fromisoformat(q["check_out"]),
        adults=q["adults"],
        rooms=q["rooms"],
        near=q["near"] or None,
    )
    try:
        res = hotels.search(hq, trace_id=new_trace_id())
    except SupplierError as e:
        raise BookingError(502, str(e) or "The hotel search failed. Try again.") from e
    found_hotels = [h for h in res.hotels if h.rates][:MAX_HOTELS]
    # Every room of each hotel, cheapest first, as rates that can be booked.
    offers = {
        h.hotel_id: [
            hotel_store.rate_dict(h, r, q["rooms"])
            for r in sorted(h.rates, key=lambda r: r.total_paise)[:MAX_ROOMS_PER_HOTEL]
        ]
        for h in found_hotels
    }
    found = hotel_store.found_dict(
        res,
        rates=[o[0] for o in offers.values() if o],
        rooms={},
        rooms_searched=q["rooms"],
    )
    found["offers"] = offers
    found["caveats"] = list(res.caveats)
    found["supplier"] = hotels.name
    found["city_name"] = city.name
    sid = secrets.token_urlsafe(12)
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO hotel_searches (id, user_id, query_json, found_json, created_at) VALUES (?,?,?,?,?)",
            (sid, user, json.dumps(q), json.dumps(found), _now()),
        )
    return view({"id": sid, "user_id": user, "query": q, "found": found}, user)


def _load(search_id: str, user: str) -> dict:
    with _conn() as c:
        r = c.execute("SELECT * FROM hotel_searches WHERE id = ?", (search_id,)).fetchone()
    if r is None or r["user_id"] != user:  # someone else's search reads as missing
        raise BookingError(404, "Search not found. Search again.", code="not_found")
    return {
        "id": r["id"],
        "user_id": r["user_id"],
        "query": json.loads(r["query_json"]),
        "found": json.loads(r["found_json"]),
    }


def _expires_at(found: dict) -> int:
    return int(found.get("searched_at") or 0) + HOLD_SECONDS


def _expired(found: dict) -> bool:
    return time.time() > _expires_at(found)


def _card(rates: list[dict], q: dict, user: str) -> dict | None:
    if not rates:
        return None
    best = rates[0]
    h, o = best.get("hotel") or {}, best.get("offer") or {}
    price = hotel_details._num(o.get("price"))
    photos = [p for p in h.get("images") or [] if isinstance(p, str) and p.startswith("https://")]
    amenities = [
        hotel_details.AMENITY_LABELS.get(str(a), str(a).replace("_", " ").capitalize())
        for a in h.get("amenities") or []
        if a
    ]
    address = ", ".join(p for p in (h.get("address"), h.get("city")) if isinstance(p, str) and p.strip())
    return {
        "hotel_id": hotel_details.hotel_id_of(best),
        "name": str(h.get("name") or "Hotel"),
        "stars": hotel_details._num(h.get("stars")),
        "rating": hotel_details._num(h.get("guest_rating")),
        "review_count": h.get("review_count") if isinstance(h.get("review_count"), int) else None,
        "address": address or None,
        "chain": h.get("chain") or None,
        "lat": hotel_details._num(h.get("lat")),
        "lng": hotel_details._num(h.get("lon")),
        "photo": photos[0] if photos else None,
        "photos": len(photos),
        "amenities": amenities[:8],
        "price": price,
        "per_night": round(price / q["nights"], 2) if price is not None and q.get("nights") else None,
        "currency": o.get("currency") or config.CURRENCY,
        "room": o.get("room"),
        "board": o.get("board"),
        "refundable": o.get("refundable") if isinstance(o.get("refundable"), bool) else None,
        "free_cancellation_until": o.get("free_cancellation_until"),
        "room_count": len(rates),
        "policy": policy_service.rate(best, user, nights=q.get("nights"), city=q.get("city")),
    }


def view(s: dict, user: str) -> dict:
    q, found = s["query"], s["found"]
    cards = [c for rates in (found.get("offers") or {}).values() if (c := _card(rates, q, user))]
    cards.sort(key=lambda c: (c["price"] is None, c["price"] or 0))
    return {
        "id": s["id"],
        "query": q,
        "city": found.get("city_name") or q["city"],
        "currency": found.get("currency") or config.CURRENCY,
        "searched_at": found.get("searched_at"),
        "expires_at": _expires_at(found),
        "expired": _expired(found),
        "caveats": found.get("caveats") or [],
        "hotels": cards,
        "can_book": q["adults"] == 1,
        "policy": policy_badges.summary(),
    }


def get_search(search_id: str, user: str) -> dict:
    return view(_load(search_id, user), user)


def _rates_of(s: dict, hotel_id: str) -> list[dict]:
    rates = (s["found"].get("offers") or {}).get(hotel_id)
    if not rates:
        raise BookingError(404, "This hotel isn't in this search.", code="not_found")
    return rates


def hotel(search_id: str, hotel_id: str, user: str) -> dict:
    """The "View details" shape (hotels/details.normalize), each room with its `key` to book it
    and its travel-policy badge."""
    s = _load(search_id, user)
    if _expired(s["found"]):
        raise BookingError(410, "These prices have expired. Please search again.", code="search_expired")
    rates, q = _rates_of(s, hotel_id), s["query"]
    out = hotel_details.normalize(
        rates[0],
        [r.get("offer") or {} for r in rates],
        priced_at=datetime.fromtimestamp(int(s["found"].get("searched_at") or 0), UTC).isoformat(
            timespec="seconds"
        ),
        check_in=q["check_in"],
        check_out=q["check_out"],
    )
    out["rooms"] = [{**room, "key": i} for i, room in enumerate(out["rooms"])]
    return policy_badges.hotel_rooms(out, rates[0], user, city=q.get("city"))


# --- booking -----------------------------------------------------------------------------------


def _booking_view(r: sqlite3.Row | dict) -> dict:
    r = dict(r)
    return {
        "id": r["id"],
        "search_id": r["search_id"],
        "hotel_id": r["hotel_id"],
        "room_key": r["room"],
        "status": r["status"],
        "final": r["status"] in FINAL,
        "confirmation": r["confirmation"],
        "message": r["message"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        **json.loads(r["summary_json"] or "{}"),
    }


def _get_booking_row(booking_id: int, user: str) -> sqlite3.Row:
    with _conn() as c:
        r = c.execute("SELECT * FROM hotel_bookings WHERE id = ?", (booking_id,)).fetchone()
    if r is None or r["user_id"] != user:
        raise BookingError(404, "Booking not found.", code="not_found")
    return r


def _update(booking_id: int, **fields) -> None:
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _conn() as c:
        c.execute(f"UPDATE hotel_bookings SET {cols} WHERE id = ?", (*fields.values(), booking_id))


def _money(paise: int | None) -> str:
    return f"₹{paise / 100:,.0f}" if paise is not None else "a new price"


def _guest(user: str) -> tuple[Guest, str, str]:
    p = traveller_profile.load(user) or {}
    missing = [k for k in ("given_name", "family_name", "email", "phone") if not p.get(k)]
    if missing:
        nice = {"given_name": "first name", "family_name": "last name", "email": "email", "phone": "phone"}
        raise BookingError(
            409,
            "Your traveller profile needs your "
            + ", ".join(nice[m] for m in missing)
            + " before a stay can be booked. Ask a travel admin to add it.",
            code="profile_incomplete",
        )
    title = {"m": "Mr", "f": "Ms"}.get(
        str(p.get("gender") or "").lower()[:1], "Mx" if p.get("gender") else "Mr"
    )
    return Guest(title, p["given_name"], p["family_name"], p.get("date_of_birth")), p["email"], p["phone"]


def book(user: str, search_id: str, body: dict) -> dict:
    """Book one room of one hotel from a stored search. → (booking view, policy warning or None)."""
    s = _load(search_id, user)
    q, found = s["query"], s["found"]
    hotel_id = str(body.get("hotel") or "")
    rates = _rates_of(s, hotel_id)
    try:
        key = int(body.get("room", 0))
    except (TypeError, ValueError):
        raise BookingError(400, "room isn't valid.", field="room") from None
    if not 0 <= key < len(rates):
        raise BookingError(400, "That room isn't in this search.", field="room")
    if q["adults"] != 1:
        raise BookingError(
            409,
            "Booking here is for one guest. For more guests, ask the travel desk to book it with every guest's name.",
            code="party_not_supported",
        )
    if _expired(found):
        raise BookingError(410, "These prices have expired. Please search again.", code="search_expired")
    rate = rates[key]
    # The travel policy, again, now: the badge the page showed is never trusted.
    ev = policy_service.rate(rate, user, nights=q["nights"], city=q.get("city"))
    reason = policy_guard.clean_reason(body.get("policy_reason"))
    warning = policy_guard.check(ev, reason, what="This stay")
    idem = f"hotel-{search_id}-{hotel_id}-{key}"
    with _conn() as c:
        prior = c.execute(
            "SELECT * FROM hotel_bookings WHERE idempotency_key = ? AND user_id = ? AND status NOT IN (?, ?) ORDER BY id DESC",
            (idem, user, FAILED, PRICE_CHANGED),
        ).fetchone()
    if prior is not None:  # pressed twice: the same booking, never a second one
        return {"booking": _booking_view(prior), "warning": warning}
    guest, email, phone = _guest(user)
    supplier = hotel_store.supplier_of(rate)
    hotel_, room = hotel_store.read_rate(rate, found, currency=config.CURRENCY)
    summary = {
        "hotel_name": hotel_.name or "Hotel",
        "room_name": room.room or "Room",
        "board": room.board,
        "price": room.total_paise / 100,
        "currency": config.CURRENCY,
        "city": found.get("city_name") or q["city"],
        "check_in": q["check_in"],
        "check_out": q["check_out"],
        "nights": q["nights"],
        "refundable": room.refundable,
        "photo": next((p for p in hotel_.images if p.startswith("https://")), None),
        "policy_status": ev["status"] if ev else None,
    }
    now = _now()
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO hotel_bookings (user_id, search_id, hotel_id, room, idempotency_key, supplier, status,"
            " message, summary_json, policy_reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (user, search_id, hotel_id, key, idem, supplier, BOOKING, "Booking the stay…", json.dumps(summary),
             reason or None, now, now),
        )  # fmt: skip
        booking_id = cur.lastrowid
    if config.DRY_RUN:
        _update(booking_id, status=DRY_RUN, message="DRY_RUN is on: nothing was booked or charged.")
        return {"booking": _booking_view(_get_booking_row(booking_id, user)), "warning": warning}
    req = HotelBookingRequest(
        hotel=hotel_,
        rate=room,
        query=HotelQuery(
            city=hotel_store.city_from_stored(found.get("city") or {}, supplier),
            check_in=date.fromisoformat(q["check_in"]),
            check_out=date.fromisoformat(q["check_out"]),
            adults=1,
        ),
        guests=(guest,),
        email=email,
        phone=phone,
        idempotency_key=idem,
    )
    try:
        r = get_hotel_supplier(supplier).book(req, trace_id=new_trace_id())
    except SupplierError as e:
        _update(
            booking_id, status=FAILED, message=str(e) or "The stay couldn't be booked. Nothing was charged."
        )
        return {"booking": _booking_view(_get_booking_row(booking_id, user)), "warning": warning}
    _apply(booking_id, r)
    return {"booking": _booking_view(_get_booking_row(booking_id, user)), "warning": warning}


def _apply(booking_id: int, r) -> None:
    """A supplier answer (HotelBookingResult) → the booking row."""
    if r.state == "pending":
        _update(booking_id, status=BOOKING, job_id=r.supplier_ref, message="Booking the stay…")
    elif r.state == "confirmed":
        _update(
            booking_id,
            status=BOOKED,
            job_id=r.supplier_ref,
            confirmation=r.confirmation,
            message="Stay booked." + (f" Confirmation {r.confirmation}." if r.confirmation else ""),
        )
    elif r.state == "blocked":
        when = r.available_from.astimezone().strftime("%d %b, %H:%M") if r.available_from else None
        _update(
            booking_id,
            status=BLOCKED,
            message=(f"This stay can be booked from {when}" if when else "This stay can't be booked yet")
            + " (the supplier sells a stay 24 hours after a flight). Nothing was charged.",
        )
    elif r.state == "price_changed":
        _update(
            booking_id,
            status=PRICE_CHANGED,
            message=f"The price changed to {_money(r.new_total_paise)}. Nothing was booked: search again to see it.",
        )
    elif r.state == "needs_attention":
        _update(
            booking_id,
            status=ATTENTION,
            message=r.message or "The supplier needs the travel desk to look at this booking.",
        )
    else:
        _update(
            booking_id,
            status=FAILED,
            message=r.message or "The stay couldn't be booked. Nothing was charged.",
        )


def booking_status(booking_id: int, user: str) -> dict:
    """The booking, asking the supplier again while it's still in progress."""
    r = _get_booking_row(booking_id, user)
    if r["status"] == BOOKING and r["job_id"]:
        try:
            res = get_hotel_supplier(r["supplier"]).get_booking(r["job_id"], trace_id=new_trace_id())
        except SupplierError as e:
            if not e.retryable:
                raise BookingError(502, str(e) or "Couldn't read the booking's status.") from e
            res = None  # asked again on the next poll
        if res is not None and res.state != "pending":
            _apply(booking_id, res)
            r = _get_booking_row(booking_id, user)
    return _booking_view(r)


def list_bookings(user: str, limit: int = 20) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM hotel_bookings WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user, limit)
        ).fetchall()
    return [_booking_view(r) for r in rows]
