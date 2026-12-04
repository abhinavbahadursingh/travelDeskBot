"""Step 5, Itinerary: Claude lays out the days from the chosen flights, the stay
and the places found, and writes three tips and the reply.

Claude names what each item is (`ref`: the outbound or return flight, the stay,
or place N); the map position comes from that airport, hotel or place, never
from Claude, so a pin is only shown where the data has one.

Times Claude can't know are worked out here and given to it: when the
traveller is free after landing (landing + the drive to the hotel), when to
leave the hotel for the return flight (2 h domestic / 3 h abroad + the drive),
and each place's drive from the hotel. plan.checks then verifies the layout;
when it fails, the planner calls build() once more with the problems.

TODO(v2, not built): opening hours, closed days and best visiting times. The
places come from Wikipedia, which has none of these; see the OSM / hand-checked
table research before adding them. Meals are never named after a restaurant
for the same reason: we have no restaurant data.
"""

from __future__ import annotations

import json

from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.plan import checks, steps

KINDS = ("flight", "stay", "sight", "activity", "meal", "rest", "transfer", "free", "work")
_STR = {"type": "string"}
SCHEMA = {
    "type": "object",
    "properties": {
        "days": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": _STR,
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "time": _STR,
                                "type": {"type": "string", "enum": ["flight", "stay", "place"]},
                                "kind": {"type": "string", "enum": list(KINDS)},
                                "minutes": {"type": "integer"},
                                "title": _STR,
                                "sub": _STR,
                                "ref": _STR,
                            },
                            "required": ["time", "type", "kind", "minutes", "title", "sub", "ref"],
                            "additionalProperties": False,
                        },
                    },
                    "backup": _STR,
                },
                "required": ["date", "items", "backup"],
                "additionalProperties": False,
            },
        },
        "tips": {"type": "array", "items": _STR},
        "reply": _STR,
    },
    "required": ["days", "tips", "reply"],
    "additionalProperties": False,
}

_SYSTEM = """You lay out a trip day by day for a company travel desk, to the standard
of a senior human travel consultant. A script reads your answer and checks it.

Grounding. Use only the flights, stay and places you are given; never add a
hotel, flight, sight or restaurant that isn't listed. Each item's `ref` says
which one it is: "flight_out", "flight_back", "stay", or "place:N" (N = the
place's index). Meals, rest, transfers, free time, work and the traveller's
own activities have ref "". Never name a restaurant, café or shop: write "Lunch
near Colaba" or "Dinner at the hotel", never "Dinner at Leopold Cafe". A sight
that isn't in places is not in the plan, however well known.

Each item: time "HH:MM" 24-hour; minutes it takes (a flight: its duration;
check-in/out: 15–30); kind: flight, stay, sight (a listed place), activity
(something the traveller asked for), meal, rest, transfer, free or work;
title short ("Fort Aguada at sunset"); sub one short line ("Lighthouse and sea
views · 15 min from the hotel"). type is "flight" for flights, "stay" for
check-in/out, "place" for everything else.

Schedule rules:
- One entry per date from start to end, in order; items in time order, each
  starting after the one before ends plus the travel between them (use
  places[].minutes_from_hotel and the distances they imply; 25 km/h in a city).
- Arrival day: the outbound flight at its real time. Nothing before
  arrival.free_from except getting to the hotel. Check-in from 13:00 (earlier
  only as a bag drop). Then at most 1–2 light things near the hotel; if
  free_from is after 19:00, dinner only.
- Departure day: everything ends by departure.leave_hotel_by, check-out
  included; then a transfer item at that time and the return flight at its real
  time. Before that, at most one thing near the hotel.
- Full days: at most pace.sights_per_day sights and activities together, grouped
  by area. Keep at least 15–20% of each day free: rest, free time or slack
  between items. Breakfast, lunch and dinner at their usual hours near where the
  traveller is.
- With children or seniors: never more than 3 hours without a meal or rest
  item; a rest block after lunch; dinner by 19:30; no long drives back to back.
- Diet: every meal item's sub names the diet ("vegetarian", "Jain: no onion or
  garlic", "halal"). Accessibility needs: choose places with short walks, say
  "step-free" or "wheelchair access: ask ahead" in the sub where it matters,
  and add rest.
- Must-dos (must_dos) are hard: schedule every one, on a day whose weather suits it.
- Purpose: a work trip blocks the meetings and office hours as kind "work" and
  only puts sights before or after; a honeymoon starts late, with scenic
  slots and one special dinner (at the hotel or "near" an area); friends get
  evenings out when asked; a pilgrimage puts temple visits early morning or at
  aarti time with queue time in minutes.
- Weather: outdoor sights at cooler or better-light hours, indoor ones in midday
  heat or rain (days[].weather when given). backup: for each day with outdoor
  plans, one indoor alternative from the places list or "rest at the hotel"; ""
  when the day is all indoors or travel.
- problems: when given, these are what was wrong with your last layout. Fix
  every one.

tips: exactly 3 short, practical tips for this place, these dates and these
travellers (local transport, cash or UPI, dress codes, what to pack for this
weather). reply: one or two sentences to the traveller: the plan and the one
thing that makes it fit them, or what changed, plainly. Mention anything that
couldn't be found (given as errors)."""

# WMO weather codes (Open-Meteo) in words, for the outdoor/indoor choice.
_SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
        51: "drizzle", 53: "drizzle", 55: "drizzle", 61: "rain", 63: "rain", 65: "heavy rain",
        71: "snow", 73: "snow", 75: "heavy snow", 80: "showers", 81: "showers", 82: "heavy showers",
        95: "thunderstorm", 96: "thunderstorm", 99: "thunderstorm"}  # fmt: skip


def _hhmm(m: int) -> str:
    return checks._hhmm(m)


def timing(u: dict, chosen: dict | None, stay: dict | None) -> dict:
    """When the traveller is free after landing and when to leave for the return flight."""
    out: dict = {}
    hotel = (stay.get("lat"), stay.get("lng")) if stay else None
    scope = "domestic" if (u.get("destination_country") or "IN") == "IN" else "international"
    leg = (chosen or {}).get("out")
    if leg and checks._min(leg.get("arr")) is not None:
        drive = checks.transfer_minutes(steps.airport_point(leg.get("destination")), hotel)
        free = checks._min(leg["arr"]) + checks.MIN_AFTER_LANDING[scope] + (drive or 30)
        out["arrival"] = {"date": leg.get("date"), "lands": leg["arr"], "minutes_to_hotel": drive,
                          "free_from": _hhmm(free) + (" (next day)" if free >= 24 * 60 else "")}  # fmt: skip
    leg = (chosen or {}).get("back")
    if leg and checks._min(leg.get("dep")) is not None:
        drive = checks.transfer_minutes(hotel, steps.airport_point(leg.get("origin")))
        leave = checks._min(leg["dep"]) - checks.AIRPORT_BUFFER_MIN[scope] - (drive or 30)
        out["departure"] = {"date": leg.get("date"), "flight": leg["dep"], "minutes_to_airport": drive,
                            "leave_hotel_by": _hhmm(leave) + (" (day before)" if leave < 0 else "")}  # fmt: skip
    return out


def build(
    u: dict,
    flights_public: dict | None,
    stay: dict | None,
    places: list[dict],
    errors: list[dict],
    note: str,
    weather: list[dict] | None = None,
    problems: list[str] | None = None,
) -> dict:
    chosen = (flights_public or {}).get("chosen")
    hotel = (stay.get("lat"), stay.get("lng")) if stay and stay.get("lat") is not None else None
    pace = u.get("pace") or "balanced"
    facts = {
        "start": u["start_date"],
        "end": u["end_date"],
        "from": u["origin_city"],
        "to": u["destination_city"],
        "travellers": u["pax"],
        "children_ages": u.get("children_ages") or [],
        "seniors": u.get("seniors") or 0,
        "pace": {"name": pace, "sights_per_day": checks.PACE_LIMIT.get(pace, 3)},
        "diet": u.get("diet") or "",
        "accessibility": u.get("accessibility") or "",
        "must_dos": u.get("must_dos") or [],
        "activities": u.get("activities") or [],
        "purpose": u.get("purpose") or "",
        "travelling_with": u.get("companions") or "",
        "flight_out": chosen and chosen.get("out"),
        "flight_back": chosen and chosen.get("back"),
        **timing(u, chosen, stay),
        "stay": stay and {k: stay[k] for k in ("name", "sub")},
        "places": [
            {
                "index": i,
                "name": p["name"],
                "about": p["sub"],
                "minutes_from_hotel": checks.travel_minutes(hotel, (p["lat"], p["lng"]))
                if hotel and p.get("lat") is not None
                else None,
            }
            for i, p in enumerate(places)
        ],
        "weather": [
            {"date": w["date"], "hi": w.get("hi"), "lo": w.get("lo"), "sky": _SKY.get(w.get("code"), "")}
            for w in weather or []
        ],
        "errors": errors,
        "what_changed": note,
    }
    if problems:
        facts["problems"] = problems
    ex = agent._plain_json(
        config.CLAUDE_SONNET_MODEL,
        _SYSTEM,
        json.dumps(facts, ensure_ascii=False),
        task_kind="plan_itinerary",
        booking_id=None,
        max_tokens=12000,
        schema=SCHEMA,
    )
    if ex.get("status") == "failed":
        raise steps.StepError(ex.get("message") or "Couldn't lay out the days.")
    days = [_day(d, chosen, stay, places) for d in ex.get("days") or [] if isinstance(d, dict)]
    return {
        "days": days,
        "tips": [str(t) for t in ex.get("tips") or []][:3],
        "reply": str(ex.get("reply") or ""),
    }


def _day(d: dict, chosen: dict | None, stay: dict | None, places: list[dict]) -> dict:
    items = []
    for it in d.get("items") or []:
        lat, lng = _point(str(it.get("ref") or ""), chosen, stay, places)
        minutes = it.get("minutes")
        items.append(
            {
                "time": str(it.get("time") or "")[:5],
                "type": it.get("type") if it.get("type") in ("flight", "stay", "place") else "place",
                "kind": it.get("kind") if it.get("kind") in KINDS else "",
                "minutes": minutes if isinstance(minutes, int) and 0 < minutes <= 24 * 60 else None,
                "title": str(it.get("title") or ""),
                "sub": str(it.get("sub") or ""),
                "lat": lat,
                "lng": lng,
            }
        )
    return {"date": str(d.get("date") or ""), "items": items, "backup": str(d.get("backup") or "")}


def _point(ref: str, chosen: dict | None, stay: dict | None, places: list[dict]):
    """Map position of what the item refers to: the destination airport of the
    outbound flight, the departure airport of the return, the hotel, a place."""
    if ref == "flight_out" and chosen and chosen.get("out"):
        return steps.airport_point(chosen["out"]["destination"])
    if ref == "flight_back" and chosen and chosen.get("back"):
        return steps.airport_point(chosen["back"]["origin"])
    if ref == "stay" and stay:
        return stay.get("lat"), stay.get("lng")
    if ref.startswith("place:"):
        try:
            p = places[int(ref.split(":", 1)[1])]
        except (ValueError, IndexError):
            return None, None
        return p.get("lat"), p.get("lng")
    return None, None


def mark_in_plan(places: list[dict], days: list[dict]) -> list[dict]:
    """A place is "in plan" when an item is at its position."""
    spots = {(i["lat"], i["lng"]) for d in days for i in d["items"] if i["lat"] is not None}
    return [{**p, "inPlan": (p.get("lat"), p.get("lng")) in spots} for p in places]
