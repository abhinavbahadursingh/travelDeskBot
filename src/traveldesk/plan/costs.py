"""The whole-trip cost table (system prompt v2, section 6).

Flights and the hotel are live LetsFG prices. Everything else is an estimate
from ESTIMATES: one table by city type and plan level, each row with the
source it was worked out from, so any number on the page can be traced back.

    table(u, flight, stay, airport_pt) → {lines, total, perPerson, compared, budget, overBy, fixes, …}

A flight's `price` is one traveller's fare: the planner's LetsFG search is for one adult
(LetsFG prices per person), so the Flights line is that fare × travellers. The hotel's
`price` is the whole stay, for every room.
"""

from __future__ import annotations

import math

from traveldesk.plan.checks import km

BUFFER_SHARE = 0.08  # v2 asks 8–10%; the low end, since flights and hotel are live prices
LEVELS = ("budget", "mid", "upscale")
CHECKED = "2026-12-04"

# City types. Indian cities not listed are "india_other"; abroad, HIGH_COST
# countries are "intl_high", the rest "intl_mid".
METROS = {"mumbai", "delhi", "new delhi", "bengaluru", "bangalore", "chennai", "kolkata",
          "hyderabad", "pune", "ahmedabad", "gurugram", "noida"}  # fmt: skip
HIGH_COST = {"GB", "US", "JP", "SG", "AE", "CH", "FR", "DE", "AU", "NL", "IE", "NO", "DK",
             "SE", "CA", "NZ", "HK", "IL", "QA", "IT", "ES", "BE", "AT", "KR"}  # fmt: skip

NUMBEO = "https://www.numbeo.com/cost-of-living/in/{}?displayCurrency=INR"

# Numbeo averages in INR, read on CHECKED (pages last updated 3–4 Dec 2026).
# inexp = "Meal at an Inexpensive Restaurant"; mid2 = "Meal for Two at a Mid-Range
# Restaurant (Three Courses)"; ticket = "One-Way Ticket (Local Transport)";
# taxi_start / taxi_km = "Taxi Start" / "Taxi 1 km (Standard Tariff)".
ANCHORS = {
    "Mumbai": {"inexp": 500, "mid2": 2500, "ticket": 20, "taxi_start": 33, "taxi_km": 30},
    "Bangalore": {"inexp": 300, "mid2": 1800, "ticket": 50, "taxi_start": 100, "taxi_km": 30},
    "Goa": {"inexp": 267, "mid2": 1500, "ticket": 25, "taxi_start": 300, "taxi_km": 26},
    "Jaipur": {"inexp": 350, "mid2": 1200, "ticket": 20, "taxi_start": 150, "taxi_km": 50},
    "London": {"inexp": 2411, "mid2": 9645, "ticket": 374, "taxi_start": 530, "taxi_km": 309},
    "Baku": {"inexp": 820, "mid2": 3827, "ticket": 33, "taxi_start": 164, "taxi_km": 55},
    "Bangkok": {"inexp": 275, "mid2": 3298, "ticket": 107, "taxi_start": 96, "taxi_km": 110},
}
CITY_TYPE_ANCHORS = {
    "india_metro": ("Mumbai", "Bangalore"),
    "india_other": ("Goa", "Jaipur"),
    "intl_high": ("London",),
    "intl_mid": ("Baku", "Bangkok"),
}

# How a day is spent, by plan level. These are our assumptions (not from a source):
# meals: breakfast at half an inexpensive meal, then lunch + dinner at the level's price;
# transport: transit rides + cab km per day, a cab shared by two travellers.
DAY = {
    "budget": {"meal": "inexp", "rides": 4, "cab_km": 10},
    "mid": {"meal": "mid", "rides": 2, "cab_km": 25},
    "upscale": {"meal": "upscale", "rides": 0, "cab_km": 50},
}
UPSCALE_MEAL_X = 2  # an upscale meal = 2 × a mid-range one (assumption)
CAB_SHARED_BY = 2
CAB_SEATS = 4  # an airport cab per 4 travellers
ROAD_FACTOR = 1.3  # road km per straight-line km
MAX_TRANSFER_KM = 150  # farther than this, the airport and hotel don't belong together

# Entry fees and activities per traveller per day. No published source yet:
# an allowance until sight prices are in the data (TODO: items 5–7 research).
ENTRY_ALLOWANCE = {
    "india_metro": {"budget": 200, "mid": 500, "upscale": 1000},
    "india_other": {"budget": 200, "mid": 500, "upscale": 1000},
    "intl_high": {"budget": 2000, "mid": 3500, "upscale": 6000},
    "intl_mid": {"budget": 800, "mid": 1500, "upscale": 3000},
}


def _avg(city_type: str, key: str) -> float:
    names = CITY_TYPE_ANCHORS[city_type]
    return sum(ANCHORS[n][key] for n in names) / len(names)


def _row(city_type: str, level: str) -> dict:
    a = {k: _avg(city_type, k) for k in ("inexp", "mid2", "ticket", "taxi_start", "taxi_km")}
    d = DAY[level]
    meal = {"inexp": a["inexp"], "mid": a["mid2"] / 2, "upscale": a["mid2"] / 2 * UPSCALE_MEAL_X}[d["meal"]]
    food = 0.5 * a["inexp"] + 2 * meal
    cab = (a["taxi_start"] + d["cab_km"] * a["taxi_km"]) if d["cab_km"] else 0
    local = d["rides"] * a["ticket"] + cab / CAB_SHARED_BY
    names = " + ".join(CITY_TYPE_ANCHORS[city_type])
    links = " ".join(NUMBEO.format(n) for n in CITY_TYPE_ANCHORS[city_type])
    meal_note = {
        "inexp": "lunch + dinner at an inexpensive restaurant",
        "mid": "lunch + dinner at half a mid-range meal for two",
        "upscale": f"lunch + dinner at {UPSCALE_MEAL_X}× a mid-range meal (assumed)",
    }[d["meal"]]
    return {
        "city_type": city_type,
        "level": level,
        "food": round(food, -1),
        "local": round(local, -1),
        "entry": ENTRY_ALLOWANCE[city_type][level],
        "taxi_start": a["taxi_start"],
        "taxi_km": a["taxi_km"],
        "source": f"Numbeo {names}, checked {CHECKED}: {links}",
        "notes": (
            f"Food = breakfast at ½ inexpensive meal ({a['inexp']:.0f}) + {meal_note}. "
            f"Local = {d['rides']} transit rides × {a['ticket']:.0f} + a {d['cab_km']} km cab "
            f"({a['taxi_start']:.0f} + {a['taxi_km']:.0f}/km) shared by {CAB_SHARED_BY}. "
            "Entry fees: our allowance, no source yet."
        ),
    }


# The table: one row per city type and plan level, per traveller per day (INR).
ESTIMATES = {(t, lv): _row(t, lv) for t in CITY_TYPE_ANCHORS for lv in LEVELS}


def city_type(city: str, country: str) -> str:
    if (country or "IN") == "IN":
        return "india_metro" if city.strip().lower() in METROS else "india_other"
    return "intl_high" if country in HIGH_COST else "intl_mid"


def level(u: dict) -> str:
    style = u.get("stay_style") or "any"
    return style if style in LEVELS else "mid"


def _days(u: dict) -> int:
    from datetime import date

    try:
        return (date.fromisoformat(u["end_date"]) - date.fromisoformat(u["start_date"])).days + 1
    except (KeyError, TypeError, ValueError):
        return 1


def transfer_cost(row: dict, airport_pt, hotel_pt, pax: int) -> tuple[float, str]:
    """Airport ↔ hotel, both ways, by cab: the real distance at the type's taxi rate."""
    straight = (
        km(airport_pt, hotel_pt) if airport_pt and hotel_pt and None not in (*airport_pt, *hotel_pt) else None
    )
    if straight is not None and straight <= MAX_TRANSFER_KM:
        dist = straight * ROAD_FACTOR
        how = f"{dist:.0f} road km airport ↔ hotel"
    else:
        dist = 20.0
        how = "20 km assumed (no hotel position)"
    cabs = math.ceil(pax / CAB_SEATS)
    one_way = row["taxi_start"] + dist * row["taxi_km"]
    return 2 * one_way * cabs, f"{how}, {cabs} cab(s) each way at the city's taxi rate"


def estimates(u: dict, airport_pt=None, hotel_pt=None) -> dict:
    """The estimated lines for the whole party: food, local transport, entries, transfers."""
    pax = u.get("pax") or 1
    ctype = city_type(u.get("destination_city") or "", u.get("destination_country") or "IN")
    row = ESTIMATES[(ctype, level(u))]
    days = _days(u)
    transfer, how = transfer_cost(row, airport_pt, hotel_pt, pax)
    return {
        "row": row,
        "days": days,
        "food": row["food"] * days * pax,
        "local": row["local"] * days * pax + transfer,
        "local_note": f"{row['local']:,.0f}/day per traveller + airport transfers ({how})",
        "entry": row["entry"] * days * pax,
    }


def _line(item: str, total: float | None, pax: int, source: str, estimate: bool, note: str = "") -> dict:
    return {
        "item": item,
        "perPerson": None if total is None else round(total / pax),
        "total": None if total is None else round(total),
        "source": source,
        "estimate": estimate,
        "note": note,
    }


def table(
    u: dict, flight: dict | None, stay: dict | None, airport_pt=None, alternatives=None, rates=None
) -> dict:
    pax = u.get("pax") or 1
    hotel_pt = (stay.get("lat"), stay.get("lng")) if stay else None
    e = estimates(u, airport_pt, hotel_pt)
    row = e["row"]
    lines = []
    if flight and flight.get("price") is not None:
        note = flight.get("name") or ""
        if pax > 1:
            note = f"{flight['price']:,.0f} per traveller × {pax}" + (" · " + note if note else "")
        lines.append(
            _line("Flights", flight_cost(flight["price"], pax), pax, "LetsFG live fare", False, note)
        )
    if stay and stay.get("price") is not None:
        lines.append(_line("Stay", stay["price"], pax, "LetsFG live rate", False, stay.get("name") or ""))
    where = f"{row['city_type'].replace('_', ' ')}, {row['level']} level"
    lines.append(
        _line("Local transport", e["local"], pax, row["source"], True, e["local_note"] + f" · {where}")
    )
    lines.append(_line("Food", e["food"], pax, row["source"], True,
                       f"{row['food']:,.0f}/day per traveller × {e['days']} days · {where}"))  # fmt: skip
    lines.append(_line("Entry fees and activities", e["entry"], pax, "Traveldesk allowance (no published source yet)",
                       True, f"{row['entry']:,.0f}/day per traveller · {where}"))  # fmt: skip
    subtotal = sum(ln["total"] for ln in lines)
    buffer = subtotal * BUFFER_SHARE
    lines.append(_line("Buffer", buffer, pax, f"{round(BUFFER_SHARE * 100)}% of the above", True))
    total = sum(ln["total"] for ln in lines)
    covers = u.get("budget_covers") or "all"
    live = sum(ln["total"] for ln in lines if not ln["estimate"])
    compared = total if covers == "all" else live
    budget = u.get("budget")
    over = (compared - budget) if budget and compared > budget else 0
    return {
        "lines": lines,
        "total": round(total),
        "perPerson": round(total / pax),
        "compared": round(compared),
        "covers": covers,
        "budget": budget,
        "overBy": round(over),
        "fixes": fixes(u, flight, stay, alternatives or [], rates or [], e) if over else [],
        "missing": [n for n, v in (("Flights", flight), ("Stay", stay)) if not v],
    }


def flight_cost(fare: float, pax: int) -> float:
    """The party's flights: one traveller's fare × travellers."""
    return fare * max(1, pax)


def other_costs(u: dict, airport_pt=None, hotel_pt=None) -> float:
    """Everything but flights and the hotel, with the buffer: what a budget must
    leave free when it covers the whole trip (used to pick the hotel)."""
    e = estimates(u, airport_pt, hotel_pt)
    return e["food"] + e["local"] + e["entry"]


def fixes(u: dict, flight, stay, alternatives: list[dict], rates: list[dict], e: dict) -> list[dict]:
    """The cheapest changes that bring the total down, from data we have: a cheaper
    flight from the search, a cheaper hotel from the search (rated 3.8+), a lower plan level."""
    out = []
    if flight and flight.get("price") is not None:
        cheaper = [a for a in alternatives if a.get("price") is not None and a["price"] < flight["price"]]
        if cheaper:
            a = min(cheaper, key=lambda x: x["price"])
            out.append(
                {
                    "text": f"Take {a['name']} ({a['sub']})",
                    "saves": round(flight_cost(flight["price"] - a["price"], u.get("pax") or 1)),
                }
            )
    if stay and stay.get("price") is not None:
        ok = [
            r
            for r in rates
            if (r["hotel"].get("guest_rating") or 0) >= 3.8 and r["offer"]["price"] < stay["price"]
        ]
        if ok:
            r = min(ok, key=lambda x: x["offer"]["price"])
            out.append({"text": f"Stay at {r['hotel'].get('name')} (rated {r['hotel'].get('guest_rating')})",
                        "saves": round(stay["price"] - r["offer"]["price"])})  # fmt: skip
    lv = level(u)
    if lv != "budget":
        lower = LEVELS[LEVELS.index(lv) - 1]
        cheap = estimates(u | {"stay_style": lower})
        saves = (e["food"] + e["local"] + e["entry"]) - (cheap["food"] + cheap["local"] + cheap["entry"])
        if saves > 0:
            out.append({"text": f"Eat and get around at {lower} level", "saves": round(saves)})
    out.sort(key=lambda f: -f["saves"])
    return out[:3]
