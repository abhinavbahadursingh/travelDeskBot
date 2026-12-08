"""Saved LetsFG responses for planner tests and the planner eval (no live searches).

tests/fixtures/plan/hotels/<city>.json   full hotel rate lists the planner saved
                                        (traveldesk.db trips → stay.found)
tests/fixtures/plan/flights/<A>-<B>.json offers the /book flow saved
                                        (traveldesk.db bookings → details + alternatives)

They were saved for other dates and party sizes, so replaying them derives a
few things. Every derived value is listed here and nowhere else:

- Dates: a saved flight keeps its clock times and moves to the requested day.
  A saved hotel rate keeps its price per night per room.
- Party size: flight prices are per traveller (all saved /book searches were for
  one adult) × travellers; hotel rooms = travellers ÷ the saved search's adults,
  rounded up.
- Arrival time: when the saved summary has none, the route's block time from
  saved offers that do (BLOCK_MINUTES); one stop adds CONNECTION_MINUTES.
- Return legs: nothing was saved, so a round trip's return is the outbound
  flight's clock times on the return day, reversed. No return fare is added:
  saved /book prices were one way, so a round trip costs 2 × the one-way price.

Not covered by any saved response (the step reports it like a failed search):
flights other than the routes in flights/, hotels other than the cities in hotels/.
"""

from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timedelta
from pathlib import Path

DIR = Path(__file__).resolve().parent / "fixtures" / "plan"

# Minutes gate to gate, from saved offers with an arrival time (local clocks, so
# zones are included: DEL 05:55 → LHR 11:30 is 5h35 on the clock, 11h05 flown).
BLOCK_MINUTES = {
    "DEL-BOM": 140,  # 06:05 → 08:25 (saved, booking 24/25)
    "DEL-LHR": 335,  # 05:55 → 11:30 local (saved, booking 38)
    "DEL-GYD": 215,  # 04:15 → 07:50 local (saved, booking 35)
    "DEL-BLR": 175,  # 23:30 → 02:25 (saved, booking 42)
    "DEL-GOI": 150,  # no saved arrival: assumed, the shortest nonstop time IndiGo schedules
}
CONNECTION_MINUTES = 120
AIRPORT = {"Delhi": "DEL", "New Delhi": "DEL", "Mumbai": "BOM", "Goa": "GOI", "London": "LHR",
           "Baku": "GYD", "Bengaluru": "BLR", "Bangalore": "BLR", "Chennai": "MAA",
           "Port Blair": "IXZ", "New York": "JFK", "Tokyo": "NRT"}  # fmt: skip


def _load(kind: str, name: str) -> dict | None:
    p = DIR / kind / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else None


def has_flights(origin_city: str, dest_city: str) -> bool:
    return _route(origin_city, dest_city) is not None


def _route(origin_city: str, dest_city: str) -> dict | None:
    a, b = AIRPORT.get(origin_city), AIRPORT.get(dest_city)
    return _load("flights", f"{a}-{b}") if a and b else None


def _seg(airline, name, fno, org, dst, dep: datetime, arr: datetime) -> dict:
    return {
        "airline": airline,
        "airline_name": name,
        "flight_no": fno,
        "origin": org,
        "destination": dst,
        "departure": dep.isoformat(timespec="seconds"),
        "arrival": arr.isoformat(timespec="seconds"),
        "cabin_class": "economy",
    }


def _leg(o: dict, org: str, dst: str, day: str, block: int, back: bool) -> dict:
    dep = datetime.fromisoformat(f"{day}T{o['depart_at'][11:16]}")
    if o.get("arrive_time") and not back:
        arr = datetime.fromisoformat(f"{day}T{o['arrive_time']}")
        arr += timedelta(days=1) if arr <= dep else timedelta()
    else:
        arr = dep + timedelta(minutes=block + CONNECTION_MINUTES * o["stops"])
    stops = [org, *o.get("via", [])[: o["stops"]], dst]
    if back:
        stops = stops[::-1]
    if len(stops) == 2:
        segs = [
            _seg(
                o["airline"],
                o["airline_name"],
                f"{o['airline']}{o['offer_id'][-3:]}",
                stops[0],
                stops[1],
                dep,
                arr,
            )
        ]
    else:
        mid = dep + (arr - dep) / 2
        segs = [
            _seg(
                o["airline"],
                o["airline_name"],
                f"{o['airline']}{o['offer_id'][-3:]}{i}",
                s,
                stops[i + 1],
                dep if i == 0 else mid + timedelta(minutes=60),
                mid if i == 0 else arr,
            )
            for i, s in enumerate(stops[:-1])
        ]
    return {"segments": segs, "total_duration_seconds": None}


def flight_offers(origin_city: str, dest_city: str, depart: str, ret: str | None, pax: int) -> list[dict]:
    """The saved offers on this route as LetsFG offers on the requested days."""
    r = _route(origin_city, dest_city)
    if not r:
        return []
    a, b = AIRPORT[origin_city], AIRPORT[dest_city]
    block = BLOCK_MINUTES[f"{a}-{b}"]
    out = []
    for o in r["offers"]:
        offer = {
            "id": o["offer_id"],
            # One adult's fare, as the planner's LetsFG search (adults=1) returns it.
            "price_total": round(o["price"] * (2 if ret else 1), 2),
            "currency": o["currency"],
            "owner_airline": o["airline"],
            "outbound": _leg(o, a, b, depart, block, back=False),
            "conditions": {},
            "booking_url": f"https://letsfg.co/?offer={o['offer_id']}",
            "_fixture": f"booking {o['booking_id']} · {o['search_id']}",
        }
        if ret:
            offer["inbound"] = _leg(o, a, b, ret, block, back=True)
        out.append(offer)
    return out


def find_offers(u: dict):
    """A stand-in for web.searches.find_offers that replays the saved offers."""

    def fake(text: str, fields: dict) -> dict:
        offers = flight_offers(
            u["origin_city"],
            u["destination_city"],
            fields["depart_date"],
            fields.get("return_date"),
            u["pax"],
        )
        if not offers:
            return {
                "status": "no_match",
                "message": "No saved LetsFG flight search for this route (offline run).",
            }
        return {
            "status": "ok",
            "route": {
                "origin": AIRPORT[u["origin_city"]],
                "destination": AIRPORT[u["destination_city"]],
                "date_from": fields["depart_date"],
                "return_from": fields.get("return_date"),
                "passengers": u["pax"],
                "trip": {},
            },
            "search_id": "saved",
            "offers": offers,
            "found": len(offers),
            "split": None,
        }

    return fake


def hotel_rates(dest_city: str, check_in: str, check_out: str, pax: int) -> dict | None:
    """The saved rate list for this city, priced for the requested nights and party."""
    name = dest_city.lower().replace(" ", "_")
    h = _load("hotels", name)
    if not h:
        return None
    saved_nights = (date.fromisoformat(h["check_out"]) - date.fromisoformat(h["check_in"])).days or 1
    nights = (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days or 1
    rooms = math.ceil(pax / max(1, h["adults"]))
    rates = []
    for r in h["rates"]:
        o = dict(r["offer"])
        o["price"] = round(o["price"] / saved_nights * nights * rooms, 2)
        rates.append({"hotel": r["hotel"], "offer": o})
    return {"city": h["city"], "rates": rates, "searched_at": int(time.time()), "currency": h["currency"]}
