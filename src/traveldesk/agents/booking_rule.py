"""BOOKING_RULE in plain Python: picks the offer itself when the request is clear,
so no model is asked. claude_agent._choose_one calls pick_offer first; when it
returns no offer_id (no_match or uncertain: …) the pick goes on as before (local
model if enabled, else Sonnet).

The rule this file implements is RULE_TEXT. BOOKING_RULE lives in .env: CHANGING
THAT TEXT REQUIRES UPDATING THIS FILE. Until then pick_offer answers "uncertain:
BOOKING_RULE changed" for every request, so the models apply the new text.

How the rule is read:
- "the requested time window": morning / afternoon / evening (trip.TIME_WINDOWS,
  also used for the return time), said in English or Hinglish. Words before the
  return clause are the outbound window, words in it the return window (the
  return clause as trip.parse_depart finds it). "night", two windows, clock times
  ("after 6 pm") and other wishes (airline, cabin, bags, …) are left to the model.
- "nonstop": every leg of the offer has one segment.
- "economy": no segment says another cabin; asking for business etc. is uncertain.
- "one-stop … under 6 hours": every leg has at most one stop and takes under 6
  hours, first departure to last arrival.
- "cheapest": lowest price; a tie between different flights is uncertain.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from traveldesk import config
from traveldesk.booking import flight_scope, trip

RULE_TEXT = (
    "Pick the cheapest nonstop economy flight inside the requested time window. "
    "If there is no nonstop, pick the cheapest one-stop flight with total journey under 6 hours."
)

# The windows the rest of the bot uses (hours, local departure, [start, end)).
NAMED_WINDOWS: dict[str, tuple[int, int]] = dict(trip.TIME_WINDOWS)
_WINDOW_WORDS = {
    "morning": "morning",
    "subah": "morning",
    "afternoon": "afternoon",
    "dopahar": "afternoon",
    "dophar": "afternoon",
    "evening": "evening",
    "shaam": "evening",
    "sham": "evening",
}
_WINDOW_RE = re.compile(r"\b(" + "|".join(_WINDOW_WORDS) + r")\b", re.I)
MAX_ONE_STOP_SECONDS = 6 * 3600

# Wishes the rule text doesn't cover: the model reads these.
_UNCERTAIN = [
    ("night", re.compile(r"\b(night|tonight|raat|overnight|red[\s-]?eye|midnight)\b", re.I)),
    ("clock time", re.compile(r"\d\s*(am|pm|baje|hrs?)\b|\b\d{1,2}[:.]\d{2}\b|\bnoon\b", re.I)),
    (
        "time limit",
        re.compile(r"\b(before|after|until|till|latest|earliest|early|late|around|between)\b", re.I),
    ),
    ("cabin", re.compile(r"\b(business|first[\s-]?class|premium)\b", re.I)),
    ("stops", re.compile(r"\b(non[\s-]?stop|direct|via|layover|stop[\s-]?over|connecting|stops?)\b", re.I)),
    ("speed", re.compile(r"\b(fastest|quickest|shortest)\b", re.I)),
    ("fare terms", re.compile(r"\b(refundable|bags?|baggage|luggage|meal|seat)\b", re.I)),
    (
        "airline",
        re.compile(
            r"\b(indigo|6e|air\s*india|ai\s*express|akasa|spicejet|vistara|emirates|qatar|etihad|"
            r"lufthansa|british\s*airways|singapore\s*airlines|airline|avoid|except|prefer|only)\b",
            re.I,
        ),
    ),
]


@dataclass(frozen=True)
class RulePick:
    """offer_id set: the rule decided. Else reason is 'no_match' or 'uncertain: …'."""

    offer_id: str | None
    reason: str
    message: str = ""  # no_match: the reason for the traveller
    window: str = ""  # no_match: the window(s) read from the request, for the log


def _uncertain(why: str) -> RulePick:
    return RulePick(None, f"uncertain: {why}")


class _Unsure(Exception):
    pass


# --- reading a LetsFG offer (the shape claude_agent._compact_offer reads) -------------


def _legs(offer: dict) -> list[list[dict]]:
    """Segments per direction: [outbound] or [outbound, inbound]. A one-way leg of a
    split round trip is an offer with only an outbound. Some shapes put the
    segments at the top level: then one leg."""
    legs = []
    for key in ("outbound", "inbound"):
        part = offer.get(key)
        segs = (
            [s for s in (part.get("segments") or []) if isinstance(s, dict)] if isinstance(part, dict) else []
        )
        if segs:
            legs.append(segs)
    if not legs and (segs := [s for s in offer.get("segments") or [] if isinstance(s, dict)]):
        legs.append(segs)
    return legs


def _stops(segs: list[dict]) -> int:
    return len(segs) - 1


def _local(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text or "")[:19])
    except ValueError:
        return None


def _leg_seconds(offer: dict, index: int, segs: list[dict]) -> float | None:
    """First departure to last arrival, layovers included. LetsFG's
    total_duration_seconds when given, else from the airports' local times."""
    key = ("outbound", "inbound")[index] if index < 2 else None
    part = offer.get(key) if key else None
    total = part.get("total_duration_seconds") if isinstance(part, dict) else None
    if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0:
        return float(total)
    dep, arr = _local(segs[0].get("departure")), _local(segs[-1].get("arrival"))
    tz_dep, tz_arr = (
        flight_scope.airport_tz(segs[0].get("origin")),
        flight_scope.airport_tz(segs[-1].get("destination")),
    )
    if not (dep and arr and tz_dep and tz_arr):
        return None
    seconds = (arr.replace(tzinfo=tz_arr) - dep.replace(tzinfo=tz_dep)).total_seconds()
    return seconds if seconds > 0 else None


def _dep_minute(segs: list[dict]) -> int | None:
    """Local departure time of the leg, in minutes after midnight."""
    dep = _local(segs[0].get("departure"))
    return dep.hour * 60 + dep.minute if dep else None


def _economy(offer: dict) -> bool:
    cabins = {str(s.get("cabin_class") or "").strip().lower() for s in flight_scope.segments(offer)} - {""}
    return all("economy" in c and "premium" not in c for c in cabins)


# --- the request -----------------------------------------------------------------


def _window(text: str) -> str | None:
    names = {_WINDOW_WORDS[w.lower()] for w in _WINDOW_RE.findall(text or "")}
    if len(names) > 1:
        raise _Unsure
    return names.pop() if names else None


def _in_window(segs: list[dict], name: str | None) -> bool:
    if name is None:
        return True
    minute = _dep_minute(segs)
    if minute is None:
        raise _Unsure
    start, end = NAMED_WINDOWS[name]
    return start * 60 <= minute < end * 60


# --- the rule --------------------------------------------------------------------


def pick_offer(request: str, offers: list[dict], leg: str = "") -> RulePick:
    """The offer RULE_TEXT picks, or why it doesn't decide.

    leg: "" for a one-way or a combined round-trip fare, "outbound" / "return" for
    the one-way legs of a split round trip (as claude_agent._choose_one)."""
    if " ".join(str(config.BOOKING_RULE).split()) != RULE_TEXT:
        return _uncertain("BOOKING_RULE changed")
    if not offers:
        return RulePick(None, "no_match", "The search found no flights.", "not read")
    for why, rx in _UNCERTAIN:
        if rx.search(request or ""):
            return _uncertain(why)
    returning = " ".join(m.group(0) for m in trip._RETURN_CLAUSE.finditer(request or ""))
    try:
        out_window = _window(trip._RETURN_CLAUSE.sub(" ", request or ""))
        back_window = _window(returning)
    except _Unsure:
        return _uncertain("more than one time window")
    windows = {"outbound": [out_window], "return": [back_window]}.get(leg, [out_window, back_window])
    labels = {"outbound": ["leaving"], "return": ["coming back"]}.get(leg, ["leaving", "coming back"])

    nonstop, one_stop = [], []
    for offer in offers:
        legs = _legs(offer)
        price = flight_scope.offer_price(offer)
        if not legs or price is None:
            return _uncertain(f"can't read offer {offer.get('id')}")
        if not _economy(offer):
            continue
        try:
            if not all(
                _in_window(segs, w) for segs, w in zip(legs, windows + [None] * len(legs), strict=False)
            ):
                continue
        except _Unsure:
            return _uncertain(f"no departure time on offer {offer.get('id')}")
        stops = [_stops(s) for s in legs]
        if max(stops) == 0:
            nonstop.append(offer)
        elif max(stops) == 1:
            one_stop.append((offer, legs))

    if nonstop:
        return _cheapest(nonstop, "Cheapest nonstop economy flight in the window.")
    fits = []
    for offer, legs in one_stop:
        secs = [_leg_seconds(offer, i, s) for i, s in enumerate(legs)]
        if any(x is None for x in secs):
            return _uncertain(f"journey time unknown on offer {offer.get('id')}")
        if max(secs) < MAX_ONE_STOP_SECONDS:
            fits.append(offer)
    if fits:
        return _cheapest(fits, "No nonstop: cheapest one-stop flight under 6 hours.")
    return _no_match([(label, w) for label, w in zip(labels, windows, strict=True) if w])


def _no_match(said: list[tuple[str, str]]) -> RulePick:
    """'No nonstop flight leaving in the morning (05:00–12:00), and no one-stop under 6 hours.'"""

    def hours(w: str) -> str:
        start, end = NAMED_WINDOWS[w]
        return f"{start:02d}:00–" + (f"{end:02d}:00" if end < 24 else "midnight")

    where = " and ".join(f"{label} in the {w} ({hours(w)})" for label, w in said)
    return RulePick(
        None,
        "no_match",
        f"No nonstop flight{' ' + where if where else ''}, and no one-stop under 6 hours.",
        ", ".join(f"{label} {w}" for label, w in said) or "none",
    )


def _cheapest(offers: list[dict], message: str) -> RulePick:
    if len({str(o.get("currency") or "") for o in offers}) > 1:
        return _uncertain("prices in more than one currency")
    low = min(flight_scope.offer_price(o) for o in offers)
    best = [o for o in offers if flight_scope.offer_price(o) == low]
    if len({flight_scope.signature(o) for o in best}) > 1:
        return _uncertain("price tie between different flights")
    return RulePick(str(best[0]["id"]), "picked", message)
