"""Checks a finished plan before it is shown (system prompt v2, section 7).

run(u, plan) → [{id, group, label, ok, detail}], ok None when a check doesn't
apply (no budget, no flight, …). The planner re-lays the days once when an
itinerary check fails, then shows whatever still fails as a heads-up line.

What is checked here is what the plan's own data can prove. Not checked, for
lack of data (see the TODO in itinerary.py): opening hours and closed days,
festivals and closures, visas and permits.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta

PACE_LIMIT = {"relaxed": 2, "balanced": 3, "packed": 5}
SLACK_SHARE = 0.15  # each full day keeps this share of its span free
CITY_KMH = 25  # door to door by cab or metro in an Indian city
AIRPORT_BUFFER_MIN = {"domestic": 120, "international": 180}
# Landing to walking out: bags and the cab rank (+ immigration abroad).
MIN_AFTER_LANDING = {"domestic": 30, "international": 60}
TOLERANCE_MIN = 10  # a plan may run this close to a limit
DEFAULT_ITEM_MIN = 60  # an item without a duration (older plans)

# Items that are not sights: they never count towards the pace and need no source.
_GENERIC = re.compile(
    r"\b(breakfast|brunch|lunch|dinner|meal|snack|coffee|chai|tea break|rest|nap|siesta|free time|"
    r"relax|leisure|unwind|check[- ]?in|check[- ]?out|transfer|cab|taxi|drive|head (back|to)|"
    r"back to (the )?hotel|airport|pack|freshen|pool|spa|work|meeting|office|hotel)\b",
    re.I,
)
_MEAL = re.compile(r"\b(breakfast|brunch|lunch|dinner|meal|snack)\b", re.I)
_NAMED_AT = re.compile(r"\b(?:at|in)\s+((?:[A-Z][\w'&-]*\s?){1,5})")
_DIET_WORDS = {
    "veg": ("veg", "vegetarian"),
    "vegetarian": ("veg", "vegetarian"),
    "vegan": ("vegan", "plant"),
    "jain": ("jain",),
    "halal": ("halal",),
}


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def travel_minutes(a: tuple[float, float], b: tuple[float, float]) -> int:
    """By road in the city: straight-line km × 1.3 for the roads, at CITY_KMH."""
    return round(km(a, b) * 1.3 / CITY_KMH * 60)


def transfer_minutes(a, b) -> int | None:
    """Airport ↔ hotel: the drive plus 15 minutes to get a cab and load bags."""
    if not a or not b or None in (*a, *b) or km(a, b) > 150:
        return None  # unknown, or an airport that isn't this hotel's
    return travel_minutes(a, b) + 15


def _min(hhmm: str) -> int | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hhmm or "").strip())
    return int(m[1]) * 60 + int(m[2]) if m and int(m[1]) < 24 and int(m[2]) < 60 else None


def _text(item: dict) -> str:
    return f"{item.get('title') or ''} {item.get('sub') or ''}"


def is_generic(item: dict) -> bool:
    kind = item.get("kind")
    if kind:
        return kind in ("meal", "rest", "transfer", "free", "work")
    return item.get("type") == "place" and bool(_GENERIC.search(_text(item)))


def is_sight(item: dict) -> bool:
    if item.get("kind"):
        return item["kind"] in ("sight", "activity")
    return item.get("type") == "place" and not is_generic(item)


def _dates(start: str | None, end: str | None) -> list[str]:
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        return []
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def _check(id_: str, group: str, label: str, ok: bool | None, detail: str = "") -> dict:
    return {"id": id_, "group": group, "label": label, "ok": ok, "detail": detail}


# --- the checks --------------------------------------------------------------------


def run(u: dict, plan: dict) -> list[dict]:
    ctx = _Ctx(u, plan)
    return [
        _budget(ctx),
        _trip_match(ctx),
        _must_dos(ctx),
        _needs(ctx),
        _times(ctx),
        _flight_times(ctx),
        _arrival_departure(ctx),
        _travel_gaps(ctx),
        _pace(ctx),
        _closed_days(ctx),
        _slack(ctx),
        _grounded(ctx),
        _prices_labelled(ctx),
        _weather(ctx),
        _assumptions(ctx),
        _documents(ctx),
    ]


def failed(results: list[dict]) -> list[dict]:
    return [r for r in results if r["ok"] is False]


# Checks a new layout of the days can fix (the planner re-lays them once).
ITINERARY_CHECKS = {
    "trip_match", "must_dos", "needs", "times", "flight_times", "arrival_departure",
    "travel_gaps", "pace", "slack", "grounded", "closed_days",
}  # fmt: skip


class _Ctx:
    def __init__(self, u: dict, plan: dict):
        self.u, self.plan = u, plan
        self.days = plan.get("days") or []
        self.flight = (plan.get("flights") or {}).get("chosen")
        self.stay = plan.get("stay")
        self.places = plan.get("places") or []
        self.errors = plan.get("errors") or []
        self.heads = " ".join(plan.get("headsUp") or []).lower()
        self.intl = (u.get("destination_country") or "IN") != "IN"
        dates = _dates(u.get("start_date"), u.get("end_date"))
        self.first, self.last = (dates[0], dates[-1]) if dates else (None, None)
        self.pace = u.get("pace") or "balanced"

    def items(self):
        for d in self.days:
            for it in d.get("items") or []:
                yield d, it

    def failed_step(self, step: str) -> bool:
        return any(e.get("step") == step for e in self.errors)


def _budget(c: _Ctx) -> dict:
    budget = c.u.get("budget")
    label = "Total within budget"
    if not budget:
        return _check("budget", "hard", label, None, "No budget given.")
    costs = c.plan.get("costs") or {}
    if costs:
        total = costs.get("compared") if costs.get("compared") is not None else costs.get("total")
    else:
        total = c.plan.get("total")  # older plans: flights + stay only
    if total is None:
        return _check("budget", "hard", label, None, "No prices to add up.")
    if total <= budget:
        return _check("budget", "hard", label, True, f"₹{total:,.0f} of ₹{budget:,.0f}.")
    stated = "budget" in c.heads and bool(costs.get("fixes"))
    detail = f"₹{total:,.0f} is ₹{total - budget:,.0f} over ₹{budget:,.0f}" + (
        "; stated, with fixes." if stated else "; not stated with fixes."
    )
    return _check("budget", "hard", label, stated, detail)


def _trip_match(c: _Ctx) -> dict:
    label = "Dates, nights and travellers match"
    t = c.plan.get("trip") or {}
    bad = []
    if t.get("start") != c.u.get("start_date") or t.get("end") != c.u.get("end_date"):
        bad.append("trip dates differ from the request")
    if (t.get("pax") or 1) != (c.u.get("pax") or 1):
        bad.append("traveller count differs")
    want = _dates(c.u.get("start_date"), c.u.get("end_date"))
    got = [d.get("date") for d in c.days]
    if want and got != want:
        bad.append(f"days {got[:1]}…{got[-1:]} ≠ {want[0]}…{want[-1]}" if got else "no days laid out")
    if c.stay and c.stay.get("nights") is not None and want and c.stay["nights"] != len(want) - 1:
        bad.append(f"hotel is {c.stay['nights']} nights for a {len(want) - 1}-night trip")
    return _check("trip_match", "hard", label, not bad, "; ".join(bad))


def _mentions(c: _Ctx, words: tuple[str, ...]) -> bool:
    text = " ".join(_text(it) for _, it in c.items()).lower()
    text += " " + " ".join(c.plan.get("tips") or []).lower() + " " + c.heads
    return any(re.search(rf"\b{re.escape(w)}", text) for w in words)


def _must_dos(c: _Ctx) -> dict:
    label = "Every must-do is scheduled"
    wanted = c.u.get("must_dos") or []
    if not wanted:
        return _check("must_dos", "hard", label, None, "No must-dos.")
    missing = [m for m in wanted if not _scheduled(c, m)]
    return _check(
        "must_dos", "hard", label, not missing, ", ".join(missing) and f"Not scheduled: {', '.join(missing)}"
    )


def _scheduled(c: _Ctx, wish: str) -> bool:
    words = [
        w
        for w in re.findall(r"[a-z]{4,}", wish.lower())
        if w not in ("visit", "trip", "some", "with", "from")
    ]
    if not words:
        return True
    text = " ".join(_text(it) for _, it in c.items()).lower()
    hits = sum(1 for w in words if w[:5] in text)
    return hits >= max(1, math.ceil(len(words) / 2))


def _needs(c: _Ctx) -> dict:
    label = "Diet and accessibility needs met"
    bad, checked = [], False
    diet = str(c.u.get("diet") or "").lower()
    if diet and diet != "none":
        checked = True
        words = next((w for k, w in _DIET_WORDS.items() if k in diet), (diet,))
        meals = [it for _, it in c.items() if _MEAL.search(_text(it)) or it.get("kind") == "meal"]
        if not meals or not all(any(w in _text(m).lower() for w in words) for m in meals):
            if not _mentions(c, words):
                bad.append(f"{diet} food isn't mentioned in the meals")
            elif meals:
                bad.append(f"not every meal says {diet}")
    access = str(c.u.get("accessibility") or "").strip()
    if access:
        checked = True
        if c.pace == "packed":
            bad.append("packed pace with accessibility needs")
        if not _mentions(
            c, ("step-free", "wheelchair", "accessible", "lift", "ramp", "fewer stairs", "short walk")
        ):
            bad.append("accessibility isn't reflected in the days")
    if not checked:
        return _check("needs", "hard", label, None, "No diet or accessibility needs.")
    return _check("needs", "hard", label, not bad, "; ".join(bad))


def _times(c: _Ctx) -> dict:
    bad = []
    for d, it in c.items():
        if _min(it.get("time")) is None:
            bad.append(f"{d['date']}: “{it.get('title')}” has no time")
    for d in c.days:
        ts = [_min(it.get("time")) for it in d.get("items") or []]
        ts = [t for t in ts if t is not None]
        if ts != sorted(ts):
            bad.append(f"{d['date']}: items out of order")
    return _check("times", "feasibility", "Each day runs in time order", not bad, "; ".join(bad[:3]))


def _flight_items(c: _Ctx):
    return [(d, it) for d, it in c.items() if it.get("type") == "flight"]


def _flight_times(c: _Ctx) -> dict:
    label = "Flights shown at their real times"
    if not c.flight:
        return _check("flight_times", "grounding", label, None, "No flight in the plan.")
    legs = [(c.flight.get("out"), "out"), (c.flight.get("back"), "back")]
    bad = []
    for leg, name in legs:
        if not leg:
            continue
        match = [
            it
            for d, it in _flight_items(c)
            if d["date"] == leg.get("date") and it.get("time") == leg.get("dep")
        ]
        if not match:
            bad.append(f"{name} flight {leg.get('date')} {leg.get('dep')} isn't in the days")
    return _check("flight_times", "grounding", label, not bad, "; ".join(bad))


def _arrival_departure(c: _Ctx) -> dict:
    label = "Arrival and departure days allow transfers and airport time"
    if not c.flight:
        return _check("arrival_departure", "feasibility", label, None, "No flight in the plan.")
    bad = []
    stay_pt = (c.stay.get("lat"), c.stay.get("lng")) if c.stay else None
    # The hotel's position, or (no hotel found) none: then only the airport buffer counts.
    out, back = c.flight.get("out"), c.flight.get("back")
    from traveldesk.plan.steps import airport_point  # local: steps imports heavier modules

    scope = "international" if c.intl else "domestic"
    if out and _min(out.get("arr")) is not None:
        arr = _min(out["arr"]) + (24 * 60 if _min(out["arr"]) < (_min(out.get("dep")) or 0) else 0)
        landed = arr + MIN_AFTER_LANDING[scope]
        airport = airport_point(out.get("destination"))
        day = next((d for d in c.days if d.get("date") == out.get("date")), None)
        for it in (day or {}).get("items") or []:
            t = _min(it.get("time"))
            if it.get("type") == "flight" or it.get("kind") == "transfer" or t is None:
                continue  # the ride from the airport may start at landing
            drive = transfer_minutes(airport, (it.get("lat"), it.get("lng"))) or 0
            if t + TOLERANCE_MIN < landed + drive:
                bad.append(
                    f"arrival day: “{it.get('title')}” at {it['time']} is before landing + transfer ({_hhmm(landed + drive)})"
                )
                break
    if back and _min(back.get("dep")) is not None:
        buffer = AIRPORT_BUFFER_MIN[scope]
        transfer = transfer_minutes(stay_pt, airport_point(back.get("origin"))) or 0
        latest = _min(back["dep"]) - buffer - transfer
        day = next((d for d in c.days if d.get("date") == back.get("date")), None)
        for it in (day or {}).get("items") or []:
            t = _min(it.get("time"))
            if it.get("type") == "flight" or t is None or t > _min(back["dep"]):
                continue
            leaving = (
                it.get("type") == "stay" or it.get("kind") == "transfer" or "airport" in _text(it).lower()
            )
            end = t if leaving else t + int(it.get("minutes") or DEFAULT_ITEM_MIN)
            if end > latest + TOLERANCE_MIN:
                bad.append(
                    f"departure day: “{it.get('title')}” ends {_hhmm(end)}, leave for the airport by {_hhmm(latest)}"
                )
                break
    return _check("arrival_departure", "feasibility", label, not bad, "; ".join(bad))


def _hhmm(m: int) -> str:
    m %= 24 * 60
    return f"{m // 60:02d}:{m % 60:02d}"


def _travel_gaps(c: _Ctx) -> dict:
    bad = []
    for d in c.days:
        prev = None
        for it in d.get("items") or []:
            t = _min(it.get("time"))
            here = (it.get("lat"), it.get("lng"))
            if it.get("type") == "flight":
                prev = None
                continue
            if prev and t is not None and None not in here and prev[1] is not None and None not in prev[1]:
                dist = km(prev[1], here)
                if dist > 1:
                    gap = t - prev[0] - prev[2]
                    need = travel_minutes(prev[1], here)
                    if gap + 10 < need:
                        bad.append(f"{d['date']}: {gap} min to reach “{it.get('title')}”, {need} min needed")
            if t is not None:
                prev = (
                    t,
                    here if None not in here else (prev[1] if prev else None),
                    int(it.get("minutes") or DEFAULT_ITEM_MIN),
                )
    return _check(
        "travel_gaps", "feasibility", "Travel times between items are realistic", not bad, "; ".join(bad[:3])
    )


def _full_days(c: _Ctx) -> list[dict]:
    return [d for d in c.days if d.get("date") not in (c.first, c.last)]


def _pace(c: _Ctx) -> dict:
    limit = PACE_LIMIT.get(c.pace, 3)
    bad = []
    for d in c.days:
        n = sum(1 for it in d.get("items") or [] if is_sight(it))
        cap = limit if d.get("date") not in (c.first, c.last) else min(limit, 2)
        if n > cap:
            bad.append(f"{d['date']}: {n} sights (pace {c.pace}: {cap})")
    return _check("pace", "feasibility", f"No day exceeds the {c.pace} pace", not bad, "; ".join(bad[:3]))


def _closed_days(c: _Ctx) -> dict:
    """No sight on a day its official page says it's shut (plan.sights)."""
    from traveldesk.plan import sights

    bad = []
    for d, it in c.items():
        if it.get("type") != "place":
            continue
        row = sights.find(it.get("title") or "")
        if sights.closed_on(row, d.get("date") or ""):
            bad.append(f"{d['date']}: {row['name']} is closed that day ({sights.timing_note(row)})")
    return _check("closed_days", "feasibility", "No sight on its closed day", not bad, "; ".join(bad))


def _slack(c: _Ctx) -> dict:
    label = f"Each full day keeps {round(SLACK_SHARE * 100)}% free"
    days = _full_days(c)
    if not days:
        return _check("slack", "feasibility", label, None, "No full days.")
    bad = []
    for d in days:
        items = [it for it in d.get("items") or [] if _min(it.get("time")) is not None]
        if not items:
            continue
        if not all(it.get("minutes") for it in items):
            bad.append(f"{d['date']}: no durations, so free time can't be shown")
            continue
        start = _min(items[0]["time"])
        end = max(_min(it["time"]) + int(it["minutes"]) for it in items)
        busy = sum(int(it["minutes"]) for it in items if it.get("kind") not in ("rest", "free"))
        span = max(1, end - start)
        if (span - busy) / span < SLACK_SHARE:
            bad.append(f"{d['date']}: {round(100 * (span - busy) / span)}% free")
    return _check("slack", "feasibility", label, not bad, "; ".join(bad[:3]))


def _grounded(c: _Ctx) -> dict:
    """Every named flight, hotel and sight comes from the data; meals are not named
    after restaurants we have no data for."""
    known = {str(p.get("name") or "").lower() for p in c.places}
    if c.stay:
        known.add(str(c.stay.get("name") or "").lower())
    wished = " ".join(c.u.get("activities") or []).lower() + " " + " ".join(c.u.get("must_dos") or []).lower()
    bad = []
    for d, it in c.items():
        if it.get("type") != "place":
            continue
        if _MEAL.search(_text(it)) or it.get("kind") == "meal":
            m = _NAMED_AT.search(it.get("title") or "")
            name = m[1].strip().lower() if m else ""
            if (
                name
                and not any(name in k or k in name for k in known if k)
                and not re.match(r"(the )?hotel\b", name)
            ):
                bad.append(f"{d['date']}: “{it['title']}” names a place we have no data for")
            continue
        if it.get("lat") is not None or is_generic(it):
            continue
        title = str(it.get("title") or "").lower()
        if any(w in title for w in re.findall(r"[a-z]{5,}", wished)):
            continue  # something the traveller asked for, not a sight we picked
        bad.append(f"{d['date']}: “{it.get('title')}” isn't one of the places found")
    return _check(
        "grounded",
        "grounding",
        "Every flight, hotel and sight comes from the data",
        not bad,
        "; ".join(bad[:3]),
    )


def _prices_labelled(c: _Ctx) -> dict:
    label = "Full trip cost shown, every price live or labelled an estimate"
    costs = c.plan.get("costs")
    if not costs or not costs.get("lines"):
        return _check("prices_labelled", "grounding", label, False, "Only flights and hotel are priced.")
    bad = [ln["item"] for ln in costs["lines"] if not ln.get("source")]
    s = sum(ln.get("total") or 0 for ln in costs["lines"])
    if costs.get("total") is not None and abs(s - costs["total"]) > 1:
        bad.append("lines don't add up to the total")
    return _check("prices_labelled", "grounding", label, not bad, "; ".join(bad))


def _weather(c: _Ctx) -> dict:
    label = "Weather is a forecast or labelled typical"
    if c.failed_step("destination"):
        return _check("weather", "grounding", label, True, "Weather couldn't be fetched; the plan says so.")
    have = {w.get("date") for w in c.plan.get("weather") or []}
    want = set(_dates(c.u.get("start_date"), c.u.get("end_date")))
    if want <= have or c.plan.get("weatherNote"):
        return _check("weather", "grounding", label, True)
    return _check("weather", "grounding", label, False, f"No forecast or note for {len(want - have)} day(s).")


_COST_FACTS = ("origin", "dates", "pax", "budget", "trip_type")


def _assumptions(c: _Ctx) -> dict:
    label = "Assumptions that change cost or schedule are shown to confirm"
    assumed = [f for f in c.plan.get("facts") or [] if not f.get("said") and f.get("key") in _COST_FACTS]
    if not assumed:
        return _check("assumptions", "context", label, None, "Nothing assumed that changes cost.")
    shown = "assum" in c.heads or "confirm" in c.heads
    return _check(
        "assumptions",
        "context",
        label,
        shown,
        "" if shown else "Assumed: " + ", ".join(f["label"] for f in assumed),
    )


def _documents(c: _Ctx) -> dict:
    label = "International trip says visa and entry rules aren't checked"
    if not c.intl:
        return _check("documents", "context", label, None, "Domestic trip.")
    ok = "visa" in c.heads
    return _check("documents", "context", label, ok, "" if ok else "No visa note.")


def heads_up(results: list[dict]) -> list[str]:
    """Failed checks as short heads-up lines for the traveller."""
    return [f"{r['label']}: not met. {r['detail']}".strip() for r in failed(results)]


def as_of() -> str:
    return datetime.now().isoformat(timespec="seconds")
