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

Closed days come from plan.sights, a hand-checked table with official sources:
a place on it is never laid out on a closed day. Every other sight says "Check
timings".

TODO(v2, not built by decision, 2026-12-04): opening hours and named
restaurants. Wikipedia (the places source) has neither, and OpenStreetMap is too
thin to fill them in (within 8 km of the centre, Overpass, 4 Dec 2026):
opening_hours on 8–17% of restaurants in Mumbai, Delhi, Bengaluru, Chennai,
Goa and Jaipur (27% London, 3% of 31 in Port Blair); on 0–25% of sights and
under 4% of places of worship. Restaurants tagged vegetarian: 304 Bengaluru,
141 Delhi, 69 Mumbai, 35 Chennai, 20–37 Goa and Jaipur, 1 Port Blair. So meals
stay unnamed ("Lunch near Colaba") and sights say "Check timings".
"""

from __future__ import annotations

import json
import re

from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.plan import checks, sights, steps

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
        "not_done": _STR,
    },
    "required": ["days", "tips", "reply", "not_done"],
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
- Closed days: never put a place on a date in its closed_on list. Where a place
  has timings, keep its visit inside them.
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

Changes. traveller_requests are the traveller's own instructions about the
layout ("dinner at 20:30", "drop Fort Aguada", "swap day 2 and day 3"): follow
every one. They win over the meal-hour, pace and free-time rules above, never
over flight times, arrival/departure times or closed days. When `change` is
given, the traveller just asked for it in their own words: apply it exactly.
change.previous_days is the plan they were looking at: keep every day and item
the change doesn't touch as it was (same times, order and titles), unless new
flights, a new stay or new dates force a move. Dropping a sight removes it;
fill the gap with free time or rest, not with another sight unless asked.
not_done: "" when everything asked for is in the layout; otherwise one short
sentence on what you couldn't do and why ("Fort Aguada isn't in the places
found, so it couldn't be added."). Never claim in reply a change that isn't
in days.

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
    change: str = "",
    previous_days: list[dict] | None = None,
) -> dict:
    """Lay out the days. On a change, `change` is what the traveller said and
    `previous_days` the layout they saw, so only what the change touches moves."""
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
                "timings": sights.timing_note(sights.find(p["name"])),
                "closed_on": [d for d in _trip_dates(u) if sights.closed_on(sights.find(p["name"]), d)],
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
        "traveller_requests": u.get("layout_requests") or [],
    }
    if change:
        facts["change"] = {"said": change, "previous_days": _compact(previous_days or [])}
    if problems:
        facts["problems"] = problems
    ex = agent._plain_json(
        config.CLAUDE_HAIKU_MODEL,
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
        "notDone": str(ex.get("not_done") or "").strip(),
    }


def _compact(days: list[dict]) -> list[dict]:
    """The layout the traveller saw, without map positions."""
    return [
        {
            "date": d.get("date"),
            "items": [
                {k: i.get(k) for k in ("time", "kind", "minutes", "title", "sub")}
                for i in d.get("items") or []
            ],
        }
        for d in days
    ]


def _trip_dates(u: dict) -> list[str]:
    return checks._dates(u.get("start_date"), u.get("end_date"))


def _with_timings(item: dict, ref: str, places: list[dict]) -> str:
    """A sight's sub ends with its checked rule, or "Check timings" when we have none."""
    sub = str(item.get("sub") or "")
    if item.get("kind") not in ("sight",) or "timing" in sub.lower():
        return sub
    name = str(item.get("title") or "")
    if ref.startswith("place:"):
        try:
            name = places[int(ref.split(":", 1)[1])]["name"]
        except (ValueError, IndexError):
            pass
    row = sights.find(name) or sights.find(str(item.get("title") or ""))
    note = "Check timings" if not row or row["status"] == "unverified" else ""
    return f"{sub} · {note}" if sub and note else (sub or note)


def _day(d: dict, chosen: dict | None, stay: dict | None, places: list[dict]) -> dict:
    items = []
    for it in d.get("items") or []:
        lat, lng = _point(str(it.get("ref") or ""), chosen, stay, places)
        it = it | {"sub": _with_timings(it, str(it.get("ref") or ""), places)}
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


# --- a change to the days: edits applied to the plan, never a new layout ----------------

EDIT_OPS = ("set", "remove", "add", "swap_days")
_INT = {"type": "integer"}
EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": list(EDIT_OPS)},
                    "day": _INT,
                    "item": _INT,
                    "to_day": _INT,
                    "time": _STR,
                    "minutes": _INT,
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "title": _STR,
                    "sub": _STR,
                    "ref": _STR,
                },
                "required": ["op", "day", "item", "to_day", "time", "minutes", "kind", "title", "sub", "ref"],
                "additionalProperties": False,
            },
        },
        "reply": _STR,
        "not_done": _STR,
    },
    "required": ["edits", "reply", "not_done"],
    "additionalProperties": False,
}

_EDIT_SYSTEM = """You change a traveller's day-by-day trip plan for a company travel desk.
You get the plan as they see it (days and items numbered from 1) and the change
they just asked for. Answer with the smallest list of edits that does exactly
what they asked. A script applies your edits to the plan; every item you don't
edit stays exactly as it is. Never rebuild the plan, never tidy up other items.

Edits (all day and item numbers refer to the plan as given):
- set: change item `item` of day `day`. Give the new time ("HH:MM", 24-hour),
  minutes, kind, title and sub; repeat the current value for anything that
  doesn't change. to_day: the day to move it to, or 0 to keep it on its day.
- remove: drop item `item` of day `day` (other fields: 0 or "").
- add: a new item on day `day` (item 0) with time, minutes, kind, title, sub
  and ref: "place:N" for one of the places given (N = its index), else "".
- swap_days: swap everything on day `day` with day `to_day` (dates stay).

Rules:
- Only what was asked. "Move dinner to 18:30" with no day named means dinner on
  every day that has one; with a day named, only that day.
- When an edit makes the next item overlap, move only that next item, as
  little as needed, and only on the same day.
- Never edit flight items: their times come from the ticket. If the change
  needs that, say so in not_done.
- A sight to add must be one of the places given; otherwise say so in not_done.
  Don't name restaurants ("Dinner near Calangute", not a restaurant's name).
- Dropping something leaves free time; don't fill it unless asked.
- traveller_requests are earlier instructions of theirs: don't undo them.
- reply: one short sentence on what changed ("Dinner moved to 18:30 on all
  three days."). not_done: "" when everything asked was done; else one short
  sentence on what you couldn't do and why."""

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def edit(
    u: dict,
    days: list[dict],
    change: str,
    flights_public: dict | None,
    stay: dict | None,
    places: list[dict],
) -> dict:
    """Apply what the traveller asked to the days they have: Claude names the
    edits, this code makes them. Untouched items stay exactly as they were."""
    facts = {
        "change": change,
        "plan": [
            {
                "day": n,
                "date": d.get("date"),
                "items": [
                    {"item": i, **{k: it.get(k) for k in ("time", "kind", "minutes", "title", "sub")}}
                    for i, it in enumerate(d.get("items") or [], 1)
                ],
            }
            for n, d in enumerate(days, 1)
        ],
        "places": [
            {"index": i, "name": p["name"], "about": p.get("sub") or ""} for i, p in enumerate(places)
        ],
        "traveller_requests": u.get("layout_requests") or [],
        "travellers": u.get("pax"),
        "diet": u.get("diet") or "",
        **timing(u, (flights_public or {}).get("chosen"), stay),
    }
    ex = agent._plain_json(
        config.CLAUDE_HAIKU_MODEL,
        _EDIT_SYSTEM,
        json.dumps(facts, ensure_ascii=False),
        task_kind="plan_edit",
        booking_id=None,
        max_tokens=4000,
        schema=EDIT_SCHEMA,
    )
    if ex.get("status") == "failed":
        raise steps.StepError(ex.get("message") or "Couldn't change the days.")
    new_days, skipped = apply_edits(
        days, ex.get("edits") or [], (flights_public or {}).get("chosen"), stay, places
    )
    not_done = str(ex.get("not_done") or "").strip()
    if skipped and not not_done:
        not_done = skipped
    changed = new_days != days
    if not changed and not not_done:
        not_done = "I couldn't tell what to change in the days. Say which day and item, like “dinner on day 2 at 19:00”."
    return {
        "days": new_days,
        "reply": str(ex.get("reply") or "").strip() if changed else "",
        "notDone": not_done,
    }


def apply_edits(
    days: list[dict], edits: list[dict], chosen: dict | None, stay: dict | None, places: list[dict]
) -> tuple[list[dict], str]:
    """The days with the edits made (each day re-sorted by time), and a note on
    edits that couldn't be made ("" when none). The input is never changed."""
    n_days = len(days)
    out = [{**d, "items": [dict(i) for i in d.get("items") or []]} for d in days]
    keep: list[list[dict | None]] = [list(d["items"]) for d in out]
    moved: list[list[dict]] = [[] for _ in out]
    skipped: list[str] = []

    def day_ok(n) -> bool:
        return isinstance(n, int) and 1 <= n <= n_days

    def item_ok(d, i) -> bool:
        return day_ok(d) and isinstance(i, int) and 1 <= i <= len(days[d - 1].get("items") or [])

    for e in edits:
        if not isinstance(e, dict):
            continue
        op, d, i = e.get("op"), e.get("day"), e.get("item")
        if op in ("set", "remove"):
            if not item_ok(d, i) or keep[d - 1][i - 1] is None:
                continue
            old = days[d - 1]["items"][i - 1]
            if old.get("type") == "flight" or old.get("kind") == "flight":
                skipped.append("Flight times come from the ticket: switch flights to change them.")
                continue
            if op == "remove":
                keep[d - 1][i - 1] = None
                continue
            new = dict(old)
            if _HHMM.match(str(e.get("time") or "")):
                new["time"] = e["time"]
            if isinstance(e.get("minutes"), int) and 0 < e["minutes"] <= 24 * 60:
                new["minutes"] = e["minutes"]
            if e.get("kind") in KINDS and e["kind"] != "flight":
                new["kind"] = e["kind"]
            for k in ("title", "sub"):
                if str(e.get(k) or "").strip():
                    new[k] = str(e[k]).strip()
            to = e.get("to_day")
            if day_ok(to) and to != d:
                keep[d - 1][i - 1] = None
                moved[to - 1].append(new)
            else:
                keep[d - 1][i - 1] = new
        elif op == "add":
            if (
                not day_ok(d)
                or not _HHMM.match(str(e.get("time") or ""))
                or not str(e.get("title") or "").strip()
            ):
                continue
            ref = str(e.get("ref") or "")
            if ref.startswith("place:"):
                n = ref.split(":", 1)[1]
                if not (n.isdigit() and int(n) < len(places)):
                    ref = ""
            lat, lng = _point(ref, chosen, stay, places)
            kind = e.get("kind") if e.get("kind") in KINDS and e.get("kind") != "flight" else "activity"
            item = {
                "time": e["time"],
                "type": "place",
                "kind": kind,
                "minutes": e["minutes"]
                if isinstance(e.get("minutes"), int) and 0 < e["minutes"] <= 24 * 60
                else None,
                "title": str(e["title"]).strip(),
                "sub": _with_timings({"kind": kind, "title": e["title"], "sub": e.get("sub")}, ref, places),
                "lat": lat,
                "lng": lng,
            }
            moved[d - 1].append(item)

    for n in range(n_days):
        out[n]["items"] = sorted(
            [i for i in keep[n] if i is not None] + moved[n],
            key=lambda i: checks._min(i.get("time")) if checks._min(i.get("time")) is not None else 24 * 60,
        )
    for e in edits:
        if (
            isinstance(e, dict)
            and e.get("op") == "swap_days"
            and day_ok(e.get("day"))
            and day_ok(e.get("to_day"))
        ):
            a, b = e["day"] - 1, e["to_day"] - 1
            if any(i.get("type") == "flight" for i in out[a]["items"] + out[b]["items"]):
                skipped.append("Travel days can't be swapped: the flights are fixed to their dates.")
                continue
            out[a]["items"], out[b]["items"] = out[b]["items"], out[a]["items"]
            out[a]["backup"], out[b]["backup"] = out[b].get("backup", ""), out[a].get("backup", "")
    return out, " ".join(dict.fromkeys(skipped))
