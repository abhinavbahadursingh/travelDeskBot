"""Steps 2–4 of planning, run side by side: flights (LetsFG, the same search and
checks as the /book page), stays (LetsFG hotels) and the destination
(Open-Meteo weather, Wikipedia places).

Each returns {"public": what the page shows, "private": what booking needs}
or raises StepError with a sentence for the page."""

from __future__ import annotations

import logging
import statistics
import threading
from datetime import date, datetime, timedelta

from traveldesk import config
from traveldesk.booking import flight_scope, trip
from traveldesk.clients import open_data
from traveldesk.ops.supplier import SupplierError, get_hotel_supplier, hotel_store, new_trace_id
from traveldesk.ops.supplier.hotel_base import Hotel, HotelQuery, RoomRate
from traveldesk.web import offers as offer_logic
from traveldesk.web import searches

log = logging.getLogger("traveldesk.plan")

RATE_HOLD_HOURS = 6  # LetsFG keeps a searched hotel rate's price this long


class StepError(RuntimeError):
    pass


# --- flights ---------------------------------------------------------------------


def flight_request(u: dict) -> tuple[str, dict]:
    """The understood trip as a /book search: text + the page's trip fields."""
    people = f" for {u['pax']} people" if u["pax"] > 1 else ""
    # The dates go in the text too: the search reads the text first and stops at
    # "no departure date" before the trip fields below are applied (apply_trip).
    when = f" on {u['start_date']}" if u.get("start_date") else ""
    back = f" returning {u['end_date']}" if u["round_trip"] and u.get("end_date") else ""
    text = f"{u['origin_city']} to {u['destination_city']}{when}{back}{people}"
    fields = {
        "trip_type": trip.ROUND_TRIP if u["round_trip"] else trip.ONE_WAY,
        "depart_date": u["start_date"],
    }
    if u["round_trip"] and u["end_date"]:
        fields["return_date"] = u["end_date"]
        fields["return_time_pref"] = u.get("return_time_pref") or "any"
    return text, fields


# TODO(v2, not built): trains, buses and road trips as alternatives to flying.
# There is no rail or bus data source behind the planner (LetsFG sells flights
# and hotels only), and v2 rule 1 forbids inventing a train. Flights only until
# a real source (e.g. an IRCTC partner API) is wired in.
def flights(u: dict, prefer=None) -> dict:
    """`prefer`: reorders the ranked options (policy/rank.py: in-policy first), or None."""
    text, fields = flight_request(u)
    try:
        result = searches.find_offers(text, fields)
    except Exception as e:
        search_failed(f"{type(e).__name__}: {e}", text)
        raise
    if result.get("status") in ("need_info", "failed"):
        search_failed(result.get("message") or result["status"], text)
    elif result.get("status") == "ok":
        search_ok()
    if result.get("status") != "ok":
        raise StepError(result.get("message") or "No flights found.")
    offers = result.get("offers") or []
    split = result.get("split")
    chosen, alternatives = choose_flights(offers, split, u.get("flight_pref") or "best", prefer)
    if not chosen:
        raise StepError("No flights found for these dates.")
    return {
        "public": {
            "chosen": flight_view(chosen, split),
            "alternatives": [flight_view(o, split) for o in alternatives],
        },
        "private": {
            "route": result["route"],
            "search_id": result.get("search_id"),
            "found": result.get("found") or len(offers),
            "offers": [chosen, *alternatives],
            "split": split,
            "chosen_id": str(chosen.get("id")),
            "request": text,
        },
    }


def choose_flights(
    offers: list[dict], split: dict | None, pref: str, prefer=None
) -> tuple[dict | None, list[dict]]:
    """The chosen flight and up to 2 alternatives, by the traveller's preference.
    "best" is the /book page's best value; a two-ticket split is chosen when it
    saves enough (fare_choice) and they want best value or the cheapest.
    `prefer(order) -> order`: the travel policy's reordering (in-policy first)."""
    priced = sorted(
        (o for o in offers if offer_logic.price(o) is not None),
        key=lambda o: (offer_logic.price(o), str(o.get("id"))),
    )
    if pref == "cheapest":
        pool = priced
    elif pref == "nonstop":
        pool = [o for o in priced if offer_logic.stops(o) == 0] or priced
    elif pref == "fastest":
        pool = sorted(priced, key=lambda o: (offer_logic.duration_seconds(o) or 10**9, offer_logic.price(o)))
    else:
        pool = [o for _, o in offer_logic.top_offers(priced, n=5)]
    ranked = list(pool) + [o for o in priced if o not in pool]
    order = ([split] if split and pref in ("best", "cheapest") else []) + ranked
    if prefer:
        order = prefer(order)
    if not order:
        return (split, []) if split else (None, [])
    return order[0], [o for o in order[1:] if o is not split][:2]


def _leg(view: dict | None) -> dict | None:
    if not view:
        return None
    return {k: view.get(k) for k in ("origin", "destination", "dep", "arr", "stops", "duration")} | {
        "date": str(view.get("depart_at") or "")[:10] or None
    }


# --- repeated search failures -------------------------------------------------------
# A planner search that can't run (need_info, failed, an exception) is a fault,
# unlike one that finds no flights. On 3–4 Dec every planner search failed with
# "Departure date not specified" and nothing said so: now the third failure in a
# row is logged as an error and posted once to OPS_SLACK_CHANNEL.

FAIL_ALERT_AT = 3
_fails = {"count": 0, "alerted": False}
_fails_lock = threading.Lock()


def search_failed(reason: str, request: str) -> None:
    with _fails_lock:
        _fails["count"] += 1
        count, alert = _fails["count"], _fails["count"] >= FAIL_ALERT_AT and not _fails["alerted"]
        if alert:
            _fails["alerted"] = True
    log.warning("planner flight search failed (%d in a row): %s · %r", count, reason, request)
    if count >= FAIL_ALERT_AT:
        log.error("planner flight searches failing: %d in a row, last: %s", count, reason)
    if alert:
        _ops_alert(f":rotating_light: Trip planner: {count} flight searches in a row failed. Last: {reason}")


def search_ok() -> None:
    with _fails_lock:
        if _fails["alerted"]:
            log.info("planner flight searches work again after %d failures", _fails["count"])
        _fails["count"], _fails["alerted"] = 0, False


def _ops_alert(text: str) -> None:
    if not config.OPS_SLACK_CHANNEL:
        return
    try:
        from traveldesk.web import slack_out

        slack_out.client().chat_postMessage(channel=config.OPS_SLACK_CHANNEL, text=text)
    except Exception as e:  # noqa: BLE001 — an alert must never break planning
        log.warning("ops channel alert failed: %s", type(e).__name__)


def flight_view(offer: dict, split: dict | None = None) -> dict:
    is_split = bool(split) and offer is split
    c = offer_logic.split_card(offer) if is_split else offer_logic.card(offer)
    out = _leg(c)
    back = _leg(c.get("return_leg"))
    sub = f"Out {c['dep']} → {c['arr']}" + (f" · Back {back['dep']} → {back['arr']}" if back else "")
    return {
        "id": c["id"],
        "name": c["airline"],
        "sub": sub,
        "price": c["price"],
        "currency": c["currency"],
        "bags": c["bags"],
        "fareRules": c["fare_rules"],
        "out": out,
        "back": back,
        "twoTickets": is_split,
    }


def airport_point(code: str) -> tuple[float | None, float | None]:
    a = _airports().get(code or "")
    return (a["lat"], a["lon"]) if a else (None, None)


_AIRPORTS: dict | None = None


def _airports() -> dict:
    global _AIRPORTS
    if _AIRPORTS is None:
        import airportsdata

        _AIRPORTS = airportsdata.load("IATA")
    return _AIRPORTS


# --- stays -----------------------------------------------------------------------


def stays(u: dict) -> dict:
    """The hotel search for the trip, in the stored form (ops/supplier/hotel_store)."""
    hotels = get_hotel_supplier()
    city = hotels.find_city(u["destination_city"], trace_id=new_trace_id())
    if not city:
        raise StepError(f"LetsFG has no hotels listed for {u['destination_city']}.")
    # The rooms searched: what the traveller asked for, else LetsFG's default of one room for
    # everyone. Kept on each rate: the travel policy's per-night cap is per room.
    # (LetsFG spreads the party over one to five rooms, never one without an adult.)
    rooms = max(1, min(u.get("rooms") or 1, 5, max(1, u["pax"])))
    q = HotelQuery(
        city=city,
        check_in=date.fromisoformat(u["start_date"]),
        check_out=date.fromisoformat(u["end_date"]),
        adults=u["pax"],
        rooms=rooms,
        near=u.get("stay_near") or None,
    )
    try:
        found = hotels.search(q, trace_id=new_trace_id())
    except SupplierError as e:
        raise StepError(str(e) or "The hotel search failed.") from e
    rates = _rates(found.hotels, rooms)
    if not rates:
        raise StepError(f"No hotel rooms found in {u['destination_city']} for these dates.")
    # Every room of each hotel, for the "View details" popup (hotels/details.py).
    options = {h.hotel_id: room_options(h.rates) for h in found.hotels}
    return hotel_store.found_dict(found, rates=rates, rooms=options, rooms_searched=rooms)


# Keys a room keeps from a LetsFG offer: its booking ids stay out of `rooms`.
ROOM_KEYS = (
    "room",
    "board",
    "price",
    "currency",
    "refundable",
    "free_cancellation_until",
    "refund_pct",
    "cancellation_policy",
    "bed",
    "max_occupancy",
    "room_size_m2",
    "room_view",
)
MAX_ROOMS = 20


def room_options(rates) -> list[dict]:
    """A hotel's rooms trimmed to ROOM_KEYS, cheapest first (the details popup's rooms).
    `rates`: RoomRates, or stored offer dicts (a saved trip's)."""
    out = []
    for r in rates:
        if isinstance(r, dict):
            try:
                r = hotel_store.read_rate({"offer": r})[1]
            except ValueError:
                continue
        o = hotel_store.offer_dict(r)
        out.append((r.total_paise, {k: o[k] for k in ROOM_KEYS if o.get(k) is not None}))
    return [room for _, room in sorted(out, key=lambda x: x[0])][:MAX_ROOMS]


def _rates(hotels, rooms: int | None = None) -> list[dict]:
    """One stored rate per hotel: its cheapest (breakfast rates first on a tie)."""
    return [hotel_store.rate_dict(h, best, rooms) for h in hotels if (best := h.cheapest())]


def _read(rate: dict) -> tuple[Hotel, RoomRate]:
    return hotel_store.read_rate(rate, currency=config.CURRENCY)


def _price(rate: dict) -> float:
    """The stay's total in rupees, as the stored offer gives it."""
    return _read(rate)[1].total_paise / 100


# TODO(v2, not built): weighting ratings towards recent reviews and dropping
# hotels with recent cleanliness or safety complaints. LetsFG returns one
# overall guest_rating and a review_count, no dated reviews, so there is
# nothing to weight; the overall rating is used as is.
def choose_stay(rates: list[dict], style: str, budget_left: float | None) -> dict | None:
    """Within what the budget leaves after flights (when there is a budget):
    budget → cheapest; upscale → most stars, then rating; otherwise the best-rated
    of the cheaper half (the median price and below)."""
    read = {id(r): _read(r) for r in rates}
    price = lambda r: read[id(r)][1].total_paise  # noqa: E731
    rating = lambda r: read[id(r)][0].guest_rating or 0  # noqa: E731
    pool = [r for r in rates if budget_left is None or price(r) / 100 <= budget_left] or (
        [] if budget_left is not None else rates
    )
    if not pool:
        return None
    if style == "budget":
        return min(pool, key=price)
    if style == "upscale":
        return max(pool, key=lambda r: (read[id(r)][0].stars or 0, rating(r), -price(r)))
    median = statistics.median_high(price(r) for r in pool)
    return max((r for r in pool if price(r) <= median), key=lambda r: (rating(r), -price(r)))


def stay_view(rate: dict, u: dict, searched_at: int) -> dict:
    h, r = _read(rate)
    bits = [
        h.address or h.city,
        r.board,
        "Free cancellation" if r.refundable else "Non-refundable",
    ]
    nights = _nights(u)
    return {
        "hotelId": h.hotel_id or None,
        "name": h.name or "Hotel",
        "sub": " · ".join(str(b) for b in bits if b),
        "price": hotel_store.offer_dict(r)["price"],
        "currency": r.currency,
        "nights": nights,
        "stars": h.stars,
        "rating": h.guest_rating,
        "lat": h.lat,
        "lng": h.lon,
        "photoUrl": (h.images or (None,))[0],
        "refundable": r.refundable,
        "rateHeldUntil": datetime.fromtimestamp(searched_at + RATE_HOLD_HOURS * 3600).isoformat(
            timespec="minutes"
        ),
    }


def _nights(u: dict) -> int | None:
    try:
        return (date.fromisoformat(u["end_date"]) - date.fromisoformat(u["start_date"])).days
    except (TypeError, ValueError):
        return None


# --- destination -----------------------------------------------------------------


def destination(u: dict) -> dict:
    lat, lng = u.get("destination_lat"), u.get("destination_lng")
    near = (lat, lng) if lat is not None and lng is not None else None
    point = open_data.geocode(u["destination_city"], near=near, country=u.get("destination_country") or None)
    if not point or point.get("lat") is None:
        raise StepError(f"Couldn't find {u['destination_city']} on the map for weather and places.")
    weather = open_data.forecast(
        point["lat"], point["lng"], u["start_date"], u["end_date"], today=trip.today()
    )
    places = open_data.places(point["lat"], point["lng"])
    return {"point": point, "weather": weather, "places": places}


def forecast_note(u: dict, weather: list[dict]) -> str | None:
    """Why some days have no weather: Open-Meteo forecasts 16 days ahead."""
    if not u.get("start_date") or not u.get("end_date"):
        return None
    last = trip.today() + timedelta(days=open_data.FORECAST_DAYS - 1)
    if date.fromisoformat(u["end_date"]) <= last:
        return None
    if date.fromisoformat(u["start_date"]) > last:
        return "The forecast appears 16 days before you travel."
    return f"The forecast goes up to {last:%-d %b}; the later days appear nearer the time."


def depart_date(offer: dict) -> str | None:
    return str(flight_scope.depart_at(offer) or "")[:10] or None
