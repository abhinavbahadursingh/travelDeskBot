"""Check one flight or one hotel room against a policy's rules. Pure: no I/O, no LLM.

Everything the check needs comes in through `Context` (rules, settings, today, an INR rate
lookup and an airport lookup), so the same input always gives the same answer.

Result:
  {"status": "in" | "out" | "unknown",
   "violations": [{"rule", "message", "actual", "limit"}],   a broken rule
   "unchecked":  [{"rule", "message"}],                        a rule the data can't answer
   "preferred": bool,                                          preferred airline / chain
   "policy_id", "version", "mode",
   "excess_inr": int}                                          spent over the caps (whole booking)

"out" when any rule is broken; else "unknown" when any rule couldn't be checked (missing data is
never treated as in policy); else "in". A preference is never a violation.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from traveldesk.policy import rules as R


@dataclass(frozen=True)
class Context:
    rules: dict  # the rules of one kind (flight or hotel) for the traveller's grade
    settings: dict = field(default_factory=dict)
    today: date = field(default_factory=date.today)
    # INR per 1 unit of a currency, or None when no rate is known.
    fx: Callable[[str], float | None] = lambda c: 1.0 if c.upper() == "INR" else None
    # IATA code → {"country", "lat", "lon", "tz"} or None.
    airport: Callable[[str], dict | None] = lambda code: None
    policy_id: int | None = None
    version: int | None = None
    mode: str = R.DEFAULT_MODE


class _Out:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.violations: list[dict] = []
        self.unchecked: list[dict] = []
        self.excess = 0.0
        self.preferred = False

    def broke(self, rule: str, message: str, actual, limit) -> None:
        self.violations.append({"rule": rule, "message": message, "actual": actual, "limit": limit})

    def cant(self, rule: str, message: str) -> None:
        if not any(u["rule"] == rule and u["message"] == message for u in self.unchecked):
            self.unchecked.append({"rule": rule, "message": message})

    def result(self) -> dict:
        status = "out" if self.violations else "unknown" if self.unchecked else "in"
        return {
            "status": status,
            "violations": self.violations,
            "unchecked": self.unchecked,
            "preferred": self.preferred,
            "policy_id": self.ctx.policy_id,
            "version": self.ctx.version,
            "mode": self.ctx.mode,
            "excess_inr": int(round(self.excess)),
        }


def rupees(v: float) -> str:
    return f"₹{v:,.0f}"


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _inr(out: _Out, amount: float, currency: str | None, rule: str) -> float | None:
    rate = out.ctx.fx(str(currency or "INR").upper())
    if rate is None or rate <= 0:
        out.cant(rule, "Can't check: currency")
        return None
    return amount * rate


# --- flights -------------------------------------------------------------------------------

_CABIN = {
    "y": "economy",
    "m": "economy",
    "economy": "economy",
    "w": "premium_economy",
    "premium": "premium_economy",
    "premium economy": "premium_economy",
    "premium_economy": "premium_economy",
    "c": "business",
    "j": "business",
    "business": "business",
    "f": "first",
    "first": "first",
}
_CABIN_LABEL = {
    "economy": "Economy",
    "premium_economy": "Premium economy",
    "business": "Business class",
    "first": "First class",
}


def _segs(part) -> list[dict]:
    segs = part.get("segments") if isinstance(part, dict) else None
    return [s for s in segs or [] if isinstance(s, dict)]


def _price(offer: dict) -> float | None:
    for key in ("price_total", "price"):
        if (p := _num(offer.get(key))) is not None:
            return p
    return None


def is_split(offer: dict) -> bool:
    """Two one-way tickets ({"id", "outbound": offer, "return": offer}), not a round-trip fare."""
    ob, rt = offer.get("outbound"), offer.get("return")
    return isinstance(ob, dict) and isinstance(rt, dict) and "segments" not in ob


@dataclass
class _Direction:
    label: str  # "" for a one-way trip, else "out" / "back"
    segs: list[dict]
    duration: float | None  # seconds, as LetsFG gave it
    price_pp: float | None  # per person, this direction, in `currency`
    approx: bool
    currency: str | None
    conditions: dict


def _directions(offer: dict, pax: int, price: float | None) -> list[_Direction]:
    pax = max(1, int(pax or 1))
    if is_split(offer):
        out = []
        for label, t in (("out", offer["outbound"]), ("back", offer["return"])):
            p = _price(t)
            out.append(
                _Direction(
                    label,
                    _segs(t.get("outbound")) or [s for s in t.get("segments") or [] if isinstance(s, dict)],
                    _num((t.get("outbound") or {}).get("total_duration_seconds")),
                    p / pax if p is not None else None,
                    False,
                    t.get("currency"),
                    t.get("conditions") if isinstance(t.get("conditions"), dict) else {},
                )
            )
        return out
    total = price if price is not None else _price(offer)
    cond = offer.get("conditions") if isinstance(offer.get("conditions"), dict) else {}
    ob, ib = offer.get("outbound"), offer.get("inbound")
    out_segs = _segs(ob) or (
        [s for s in offer.get("segments") or [] if isinstance(s, dict)] if not ib else []
    )
    back_segs = _segs(ib)
    parts = [("out", ob, out_segs)] + ([("back", ib, back_segs)] if back_segs else [])
    # A slice's own price (whole party, that direction), when LetsFG gives one.
    slice_prices = [_num((p or {}).get("price")) if isinstance(p, dict) else None for _, p, _ in parts]
    have_slices = price is None and all(sp is not None for sp in slice_prices)
    dirs = []
    for (label, part, segs), sp in zip(parts, slice_prices, strict=True):
        if have_slices:
            pp, approx = sp / pax, False
        elif total is None:
            pp, approx = None, False
        else:
            pp, approx = total / pax / len(parts), len(parts) > 1
        dirs.append(
            _Direction(
                label if len(parts) > 1 else "",
                segs,
                _num((part or {}).get("total_duration_seconds")) if isinstance(part, dict) else None,
                pp,
                approx,
                offer.get("currency"),
                cond,
            )
        )
    return dirs


def _where(d: _Direction) -> str:
    return f" ({d.label})" if d.label else ""


def _haversine_km(a: dict, b: dict) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def band(segs: list[dict], ctx: Context) -> str | None:
    """domestic_short | domestic_long | international, or None when an airport is unknown."""
    if not segs:
        return None
    a = ctx.airport(str(segs[0].get("origin") or ""))
    b = ctx.airport(str(segs[-1].get("destination") or ""))
    if not a or not b or not a.get("country") or not b.get("country"):
        return None
    if a["country"] != "IN" or b["country"] != "IN":
        return "international"
    if None in (a.get("lat"), a.get("lon"), b.get("lat"), b.get("lon")):
        return None
    short = int(ctx.settings.get("short_haul_km") or R.DEFAULT_SHORT_HAUL_KM)
    return "domestic_short" if _haversine_km(a, b) < short else "domestic_long"


_BAND_LABEL = {
    "domestic_short": "domestic short",
    "domestic_long": "domestic long",
    "international": "international",
}


def _fare(out: _Out, d: _Direction, pax: int) -> None:
    r = out.ctx.rules
    caps = r.get("max_fare_by_band") or {}
    absolute = r.get("max_fare_inr")
    if not absolute and not any(caps.get(b) for b in R.BANDS):
        return
    b = band(d.segs, out.ctx) if any(caps.get(x) for x in R.BANDS) else None
    cap, which = (caps.get(b), _BAND_LABEL[b]) if b and caps.get(b) else (absolute, "")
    if not cap:
        if b is None and any(caps.get(x) for x in R.BANDS):
            out.cant("max_fare", "Can't check the fare cap: airport not known")
        return
    if d.price_pp is None:
        out.cant("max_fare", "Can't check: fare not given")
        return
    inr = _inr(out, d.price_pp, d.currency, "max_fare")
    if inr is None:
        return
    if round(inr) > cap:
        note = (" " + which + " cap") if which else " cap"
        out.broke(
            "max_fare",
            f"Fare {rupees(inr)} > {rupees(cap)}{note}{_where(d)}" + (" (approx)" if d.approx else ""),
            round(inr),
            cap,
        )
        out.excess += (inr - cap) * max(1, pax)


def _cabins(out: _Out, dirs: list[_Direction]) -> None:
    allowed = out.ctx.rules.get("allowed_cabins") or []
    if not allowed:
        return
    seen: list[str] = []
    for d in dirs:
        if not d.segs:
            out.cant("allowed_cabins", "Can't check: cabin class not given")
            return
        for s in d.segs:
            c = _CABIN.get(str(s.get("cabin_class") or s.get("cabin") or "").strip().lower())
            if not c:
                out.cant("allowed_cabins", "Can't check: cabin class not given")
                return
            seen.append(c)
    for c in dict.fromkeys(seen):
        if c not in allowed:
            out.broke("allowed_cabins", f"{_CABIN_LABEL[c]} not allowed", c, allowed)


def _local(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)[:19])
    except ValueError:
        return None


def _advance(out: _Out, dirs: list[_Direction]) -> None:
    need = out.ctx.rules.get("min_advance_days")
    if need is None:
        return
    first = dirs[0].segs[0] if dirs and dirs[0].segs else {}
    dep = _local(first.get("departure"))
    if dep is None:
        out.cant("min_advance_days", "Can't check: departure date not given")
        return
    days = (dep.date() - out.ctx.today).days
    if days < need:
        out.broke(
            "min_advance_days",
            f"Booked {days} day{'s' if days != 1 else ''} ahead, policy needs {need}",
            days,
            need,
        )


def _stops(out: _Out, dirs: list[_Direction]) -> None:
    most = out.ctx.rules.get("max_stops")
    if most is None:
        return
    for d in dirs:
        if not d.segs:
            out.cant("max_stops", "Can't check: flight segments not given")
            continue
        n = len(d.segs) - 1
        if n > most:
            out.broke(
                "max_stops",
                f"{n} stop{'s' if n != 1 else ''}{_where(d)}, policy allows {most}",
                n,
                most,
            )


def _seconds(d: _Direction, ctx: Context) -> float | None:
    if d.duration and d.duration > 0:
        return d.duration
    if not d.segs:
        return None
    first, last = d.segs[0], d.segs[-1]
    dep, arr = _local(first.get("departure")), _local(last.get("arrival"))
    a = ctx.airport(str(first.get("origin") or "")) or {}
    b = ctx.airport(str(last.get("destination") or "")) or {}
    if not dep or not arr or not a.get("tz") or not b.get("tz"):
        return None
    try:
        span = arr.replace(tzinfo=ZoneInfo(b["tz"])) - dep.replace(tzinfo=ZoneInfo(a["tz"]))
    except ZoneInfoNotFoundError:
        return None
    return span.total_seconds() if span.total_seconds() > 0 else None


def _hm(seconds: float) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h}h {m:02d}m" if m else f"{h}h"


def _duration(out: _Out, dirs: list[_Direction]) -> None:
    hours = out.ctx.rules.get("max_duration_hours")
    if hours is None:
        return
    for d in dirs:
        s = _seconds(d, out.ctx)
        if s is None:
            out.cant("max_duration_hours", "Can't check: journey time not given")
            continue
        if s > hours * 3600:
            out.broke(
                "max_duration_hours",
                f"Takes {_hm(s)}{_where(d)}, policy allows {hours}h",
                round(s / 3600, 1),
                hours,
            )


def _refund_level(value) -> int | None:
    """None: not given; 0: not refundable; 1: with a fee; 2: free."""
    v = str(value or "").strip().lower()
    if not v or v in ("unknown", "none", "null"):
        return None
    if "not" in v or v in ("no", "false", "non_refundable", "non-refundable"):
        return 0
    if "fee" in v:
        return 1
    if "allowed" in v or "free" in v or v in ("yes", "true", "refundable"):
        return 2
    return None


def _refundable(out: _Out, dirs: list[_Direction]) -> None:
    if not out.ctx.rules.get("refundable_required"):
        return
    tickets = list({id(d.conditions): d for d in dirs}.values())  # a round-trip fare: one set of conditions
    for d in tickets:
        level = _refund_level(d.conditions.get("refund_before_departure"))
        if level is None:
            out.cant("refundable_required", "Can't check: fare conditions not given")
        elif level == 0:
            where = _where(d) if len(tickets) > 1 else ""
            out.broke(
                "refundable_required", f"Non-refundable fare{where}, policy needs refundable", False, True
            )


def _carriers(d: _Direction) -> list[tuple[str, str]] | None:
    out = []
    for s in d.segs:
        code = str(s.get("airline") or s.get("marketing_carrier") or "").strip().upper()
        name = str(s.get("airline_name") or "").strip()
        if not code and not name:
            return None
        out.append((code, name))
    return out or None


def _matches(code: str, name: str, wanted: list[str]) -> str | None:
    for w in wanted:
        ws = w.strip()
        if not ws:
            continue
        if code and ws.upper() == code:
            return ws
        if name and ws.lower() == name.lower():
            return ws
    return None


def _airlines(out: _Out, dirs: list[_Direction], offer: dict) -> None:
    r = out.ctx.rules
    blocked = r.get("blocked_airlines") or []
    preferred = r.get("preferred_airlines") or []
    carriers: list[tuple[str, str]] = []
    unknown = False
    for d in dirs:
        c = _carriers(d)
        if c is None:
            unknown = True
        else:
            carriers += c
    owner = str(offer.get("owner_airline") or "").strip().upper()
    if blocked:
        if unknown:
            out.cant("blocked_airlines", "Can't check: airline not given")
        hits = list(
            dict.fromkeys(
                (name or code)
                for code, name in carriers + ([(owner, "")] if owner else [])
                if _matches(code, name, blocked)
            )
        )
        for h in hits:
            out.broke("blocked_airlines", f"{h} is a blocked airline", h, blocked)
    if preferred and carriers and not unknown:
        out.preferred = all(_matches(code, name, preferred) for code, name in carriers)


def evaluate_flight(offer: dict, ctx: Context, *, pax: int = 1, price: float | None = None) -> dict:
    """One flight offer (one way, a round-trip fare, or two tickets) for `pax` travellers.
    `price`: the whole party's fare when it was re-checked after the search."""
    out = _Out(ctx)
    if not isinstance(offer, dict):
        out.cant("offer", "Can't check: flight details not kept")
        return out.result()
    dirs = _directions(offer, pax, price)
    if not dirs or not any(d.segs for d in dirs):
        out.cant("offer", "Can't check: flight segments not given")
    for d in dirs:
        _fare(out, d, pax)
    _cabins(out, dirs)
    _advance(out, dirs)
    _stops(out, dirs)
    _duration(out, dirs)
    _refundable(out, dirs)
    _airlines(out, dirs, offer if not is_split(offer) else {})
    return out.result()


# --- hotels --------------------------------------------------------------------------------


def tier_of(city: str | None, settings: dict) -> tuple[int, bool]:
    """(tier, listed): a city not on the list is tier 2 (DEFAULT_TIER), listed False."""
    tiers = settings.get("city_tiers") or {}
    t = tiers.get(R.city_key(city))
    if t in (1, 2, 3):
        return t, True
    return R.DEFAULT_TIER, False


def evaluate_stay(
    offer: dict,
    hotel: dict,
    ctx: Context,
    *,
    nights: int | None,
    rooms: int | None = None,
    city: str | None = None,
) -> dict:
    """One hotel rate. `rooms`: how many rooms its price covers; None (not known) counts as
    1 room and the reason says "(assumed 1 room)". `offer`: the room ({"price" (whole stay), "currency", "refundable"…});
    `hotel`: {"name", "stars", "chain", "city"…}; `city`: the trip's destination (tiers are by
    city, and a hotel's own `city` is often a suburb), else the hotel's city."""
    out = _Out(ctx)
    r = ctx.rules
    offer = offer if isinstance(offer, dict) else {}
    hotel = hotel if isinstance(hotel, dict) else {}
    where = city or hotel.get("city")
    assumed = not (isinstance(rooms, int) and rooms >= 1)
    rooms = 1 if assumed else rooms

    caps = r.get("max_per_night_inr") or {}
    if any(caps.get(t) for t in R.TIERS):
        tier, listed = tier_of(where, ctx.settings)
        cap = caps.get(f"tier{tier}")
        price = _num(offer.get("price"))
        if not cap:
            pass
        elif price is None:
            out.cant("max_per_night", "Can't check: room price not given")
        elif not nights or nights <= 0:
            out.cant("max_per_night", "Can't check: number of nights not known")
        else:
            inr = _inr(out, price, offer.get("currency"), "max_per_night")
            if inr is not None:
                per = inr / nights / rooms
                if round(per) > cap:
                    tier_note = (
                        f"tier {tier} city"
                        if listed
                        else f"{where or 'city'} not on the city list, tier {R.DEFAULT_TIER} used"
                    )
                    out.broke(
                        "max_per_night",
                        f"{rupees(per)}/night > {rupees(cap)} cap ({tier_note})"
                        + (" (assumed 1 room)" if assumed else ""),
                        round(per),
                        cap,
                    )
                    out.excess += (per - cap) * nights * rooms

    most = r.get("max_stars")
    if most is not None:
        stars = _num(hotel.get("stars"))
        if stars is None:
            out.cant("max_stars", "Can't check: star rating not given")
        elif stars > most:
            out.broke("max_stars", f"{stars:g}★ hotel, policy allows up to {most}★", stars, most)

    if r.get("free_cancellation_required"):
        refundable = offer.get("refundable")
        if refundable is True:
            pass
        elif refundable is False:
            out.broke(
                "free_cancellation_required",
                "Non-refundable rate, policy needs free cancellation",
                False,
                True,
            )
        else:
            out.cant("free_cancellation_required", "Can't check: cancellation terms not given")

    chains = r.get("preferred_chains") or []
    if chains:
        chain = str(hotel.get("chain") or "").lower()
        name = str(hotel.get("name") or "").lower()
        out.preferred = any(c.lower() == chain or (c.lower() in name) for c in chains if c.strip())
    return out.result()
