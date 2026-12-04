"""Festival and holiday warnings for a plan (system prompt v2, section 2), from
the `holidays` package: national public holidays, India's optional (restricted)
holidays such as Holi, and the destination state's own holidays.

Dates that follow the moon (Eid, Muharram, Milad-un-Nabi) are estimates in the
package: they are shown as "expected around", never as a fixed date.

Not covered: events that aren't holidays (concerts, conferences, Sunburn),
long-weekend demand, and closures they cause. Those need another source.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import holidays

log = logging.getLogger("traveldesk.plan")

ESTIMATED = "(estimated)"  # the package's suffix for moon-dependent dates


def _country(code: str):
    try:
        return holidays.country_holidays(code)
    except NotImplementedError:
        return None


def subdivisions(country: str) -> tuple[str, ...]:
    h = _country(country or "IN")
    return tuple(getattr(h, "subdivisions", ()) or ())


def _calendar(country: str, region: str | None, years: list[int], category: str):
    kw = {"years": years, "categories": (category,)}
    if region and region in subdivisions(country):
        kw["subdiv"] = region
    try:
        return holidays.country_holidays(country, **kw)
    except (NotImplementedError, ValueError):
        return {}


def found(country: str, region: str | None, start: str, end: str) -> list[dict]:
    """The holidays on the trip's dates: [{date, name, kind, estimated}], by date.
    kind: public (national), state, optional."""
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        return []
    country = country or "IN"
    if _country(country) is None:
        return []
    years = sorted({a.year, b.year})
    national = _calendar(country, None, years, "public")
    regional = _calendar(country, region, years, "public") if region else {}
    optional = _calendar(country, region, years, "optional") if country == "IN" else {}
    out = []
    day = a
    while day <= b:
        seen = set()
        for cal, kind in ((national, "public"), (regional, "state"), (optional, "optional")):
            for name in str(cal.get(day) or "").split("; ") if cal.get(day) else []:
                if name in seen:
                    continue
                seen.add(name)
                est = ESTIMATED in name
                out.append({"date": day.isoformat(), "name": name.replace(ESTIMATED, "").strip(),
                            "kind": kind, "estimated": est})  # fmt: skip
        day += timedelta(days=1)
    return out


def _when(h: dict) -> str:
    d = date.fromisoformat(h["date"])
    text = f"{d:%a} {d.day} {d:%b}"
    return f"expected around {text}" if h["estimated"] else f"on {text}"


_KIND = {"public": "public holiday", "state": "state holiday", "optional": "festival, a restricted holiday"}


def warnings(u: dict) -> list[str]:
    """One heads-up line for the holidays during the trip, or none."""
    try:
        hits = found(u.get("destination_country") or "IN", u.get("destination_region") or None,
                     u.get("start_date"), u.get("end_date"))  # fmt: skip
    except Exception:  # noqa: BLE001 — a warning must never break a plan
        log.exception("holiday lookup failed")
        return []
    if not hits:
        return []
    parts = [f"{h['name']} {_when(h)} ({_KIND[h['kind']]})" for h in hits[:4]]
    more = f" and {len(hits) - 4} more" if len(hits) > 4 else ""
    moon = " Moon-dependent dates can shift by a day." if any(h["estimated"] for h in hits) else ""
    return [
        "Holidays during your trip: " + "; ".join(parts) + more
        + ". Expect crowds, higher prices and some closures." + moon
    ]  # fmt: skip
