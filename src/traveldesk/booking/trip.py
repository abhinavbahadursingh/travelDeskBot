"""The trip a request asks for: one way or round trip, and when the traveller comes back.

One shape for the web form, the Slack parser and the booking row:

    trip_type         "one_way" | "round_trip" | "multi_city" (multi_city: not bookable yet)
    depart_date       date
    return_date       date | None   (round_trip needs it; one_way has none)
    return_time_pref  "any" | "morning" | "afternoon" | "evening"
    flex_days         0 | 1 | 2     (searches the one-way legs ± this many days, at most
                                     MAX_SEARCH_FLEX of them)

Only return_date is stored. "Back in 3 days" is an input shortcut: return = depart + 3.
Dates are Asia/Kolkata calendar days, whatever the server's own time zone.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ONE_WAY, ROUND_TRIP, MULTI_CITY = "one_way", "round_trip", "multi_city"
TRIP_TYPES = (ONE_WAY, ROUND_TRIP, MULTI_CITY)
BOOKABLE = (ONE_WAY, ROUND_TRIP)
TIME_PREFS = ("any", "morning", "afternoon", "evening")
FLEX_DAYS = (0, 1, 2)
# Each flex day adds two searches per leg (~40 s each at LetsFG), so the search
# side never goes past ±1 whatever was asked.
MAX_SEARCH_FLEX = 1

TZ = ZoneInfo("Asia/Kolkata")

# Local departure hour [start, end) for each preference. Night flights (00–05) fit "any" only.
TIME_WINDOWS = {"morning": (5, 12), "afternoon": (12, 17), "evening": (17, 24)}


class TripError(ValueError):
    """The trip can't be booked as given; the message says why, for the traveller."""


def today() -> date:
    """Today in India: a 1 a.m. IST request on a UTC server is still 'today' here."""
    return datetime.now(TZ).date()


@dataclass(frozen=True)
class Trip:
    depart_date: date
    trip_type: str = ONE_WAY
    return_date: date | None = None
    return_time_pref: str = "any"
    flex_days: int = 0

    @property
    def is_round_trip(self) -> bool:
        return self.trip_type == ROUND_TRIP

    @property
    def nights(self) -> int | None:
        return (self.return_date - self.depart_date).days if self.return_date else None

    def to_json(self) -> dict:
        return {
            "trip_type": self.trip_type,
            "depart_date": self.depart_date.isoformat(),
            "return_date": self.return_date.isoformat() if self.return_date else None,
            "return_time_pref": self.return_time_pref,
            "flex_days": self.flex_days,
        }


def _date(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise TripError(f"{field} must be a date like 2026-12-15, not {value!r}.") from None


def return_after(depart: date, days: int) -> date:
    """The "back in N days" shortcut: return = depart + N (N = 0 is a same-day return)."""
    if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 365:
        raise TripError("Days until return must be a whole number from 0 to 365.")
    return depart + timedelta(days=days)


def from_json(data: dict | None, *, today_: date | None = None, check_past: bool = True) -> Trip:
    """Checked Trip from a request, form or stored row.

    Old data has no trip_type: it is one_way, unless it carries a return date
    (requests stored before this field existed recorded round trips that way)."""
    data = data or {}
    depart = _date(data.get("depart_date") or data.get("date_from"), "depart_date")
    if depart is None:
        raise TripError("A departure date is needed.")
    ret = _date(data.get("return_date") or data.get("return_from"), "return_date")
    if data.get("return_in_days") not in (None, "") and ret is None:
        try:
            ret = return_after(depart, int(data["return_in_days"]))
        except (TypeError, ValueError):
            raise TripError("Days until return must be a whole number.") from None
    trip_type = data.get("trip_type") or (ROUND_TRIP if ret else ONE_WAY)
    pref = data.get("return_time_pref") or "any"
    try:
        flex = int(data.get("flex_days") or 0)
    except (TypeError, ValueError):
        flex = -1
    return validate(
        Trip(depart, trip_type, ret, pref, flex),
        today_=today_,
        check_past=check_past,
    )


def validate(t: Trip, *, today_: date | None = None, check_past: bool = True) -> Trip:
    if t.trip_type not in TRIP_TYPES:
        raise TripError(f"Trip type must be one of {', '.join(TRIP_TYPES)}.")
    if t.trip_type == MULTI_CITY:
        raise TripError("Multi-city trips aren't supported yet. Book each flight as a one-way trip.")
    if t.return_time_pref not in TIME_PREFS:
        raise TripError(f"Return time must be one of {', '.join(TIME_PREFS)}.")
    if t.flex_days not in FLEX_DAYS:
        raise TripError("Flexible days must be 0, 1 or 2.")
    if check_past and t.depart_date < (today_ or today()):
        raise TripError(f"The departure date {t.depart_date:%d %b %Y} is in the past.")
    if t.trip_type == ONE_WAY:
        # A one-way trip has no return, whatever else came with it.
        return Trip(t.depart_date, ONE_WAY, None, "any", t.flex_days)
    if t.return_date is None:
        raise TripError("A round trip needs a return date.")
    if t.return_date < t.depart_date:
        raise TripError(
            f"The return date {t.return_date:%d %b} is before the departure date {t.depart_date:%d %b}."
        )
    return t


def summary(t: Trip) -> str:
    """'Back Mon 15 Dec · 3 nights', or 'One way'."""
    if not t.return_date:
        return "One way"
    n = t.nights or 0
    stay = "same day" if n == 0 else f"{n} night{'s' if n != 1 else ''}"
    when = "" if t.return_time_pref == "any" else f" {t.return_time_pref}"
    return f"Back {t.return_date:%a} {t.return_date.day} {t.return_date:%b}{when} · {stay}"


def hotel_stay(t: Trip) -> dict | None:
    """Check-in = departure, check-out = return; None for a one-way or same-day trip.
    Recorded only: hotels are not booked."""
    if not t.return_date or t.return_date <= t.depart_date:
        return None
    return {"check_in": t.depart_date.isoformat(), "check_out": t.return_date.isoformat(), "nights": t.nights}


def fits_time(local_departure: str | None, pref: str) -> bool:
    """Does a departure at this local time ('2026-12-15T18:40…') suit the preference?
    A flight with no time given suits any preference (we can't tell)."""
    if pref == "any" or not local_departure:
        return True
    m = re.match(r"\d{4}-\d{2}-\d{2}[T ](\d{2})", str(local_departure))
    if not m:
        return True
    start, end = TIME_WINDOWS[pref]
    return start <= int(m.group(1)) < end


def flex_dates(d: date, flex: int, *, today_: date | None = None) -> list[date]:
    """d, then d-1, d+1, … within ±min(flex, MAX_SEARCH_FLEX); never a past day."""
    n = min(flex, MAX_SEARCH_FLEX)
    first = today_ or today()
    out = [d]
    for k in range(1, n + 1):
        out += [x for x in (d - timedelta(days=k), d + timedelta(days=k)) if x >= first]
    return out


# ---------------------------------------------------------------------------
# Return hints in free text (Slack, the web box). Claude reads the whole
# request; these phrases are worked out here too, because date arithmetic is
# where a model slips ("back in 3 days" from the 30th, "the 15th" next month).
# Where a hint is found it wins over the model's dates.
# ---------------------------------------------------------------------------

_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10}
_NUM = r"(\d{1,3}|a|one|two|three|four|five|six|seven|ten)"
_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MONTH_RE = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_TIME_RE = r"\b(morning|afternoon|evening|night)\b"

_ROUND = re.compile(r"\bround[\s-]?trip\b|\breturn (ticket|flight)\b|⇄|↔|<->|<=>|\bboth ways\b", re.I)
_ONE_WAY = re.compile(r"\bone[\s-]?way\b|\bno return\b|\bsingle\b", re.I)
_BACK = r"(?:back|return(?:ing)?|come back|coming back|fly back|flying back)"
_IN_DAYS = re.compile(rf"\b{_BACK}\s+(?:in|after)\s+{_NUM}\s+(day|night|week)s?\b", re.I)
# "3 days later", "a week later", "2 nights" (a 2-night stay returns depart + 2).
_DAYS_LATER = re.compile(rf"\b{_NUM}\s+(?:(day|week)s?\s+later|(night)s?)\b", re.I)
_PLUS = re.compile(r"(?:^|\s)\+(\d{1,2})\s*(d|w)\b", re.I)
_SAME_DAY = re.compile(rf"\b{_BACK}\s+(?:the\s+)?same\s+day\b|\bsame[\s-]day\s+return\b|\bday\s+trip\b", re.I)
_BACK_DAY = re.compile(
    rf"\b{_BACK}\s+(?:on\s+)?(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+(?:of\s+)?{_MONTH_RE})?\b", re.I
)
_BACK_MONTH_FIRST = re.compile(rf"\b{_BACK}\s+(?:on\s+)?{_MONTH_RE}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)
_BACK_NEXT_DAY = re.compile(rf"\b{_BACK}\s+(?:on\s+)?(?:the\s+)?(?:next|following)\s+day\b", re.I)
_BACK_WEEKDAY = re.compile(rf"\b{_BACK}\s+(?:on\s+)?(?:next\s+)?(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b", re.I)
_BACK_TIME = re.compile(rf"\b{_BACK}\b[^.;]*?{_TIME_RE}", re.I)


def _n(word: str) -> int:
    return int(word) if word.isdigit() else _WORDS[word.lower()]


def _day_on_or_after(start: date, day: int, month: int | None = None) -> date | None:
    """'Back 15th': the first date on or after `start` with that day of the month
    ('back 2nd' from 28 Dec is 2 Jan; a 31st skips shorter months).
    With a month ('back 10 Dec'): that date in the month's next occurrence, which
    may be before `start` (10 Dec from 12 Dec) — the caller reports that."""
    if month:
        y = start.year + (1 if month < start.month else 0)
        return date(y, month, day) if day <= calendar.monthrange(y, month)[1] else None
    y, m = start.year, start.month
    for _ in range(13):
        if day <= calendar.monthrange(y, m)[1] and (d := date(y, m, day)) >= start:
            return d
        m, y = (1, y + 1) if m == 12 else (m + 1, y)
    return None


def parse_hints(text: str, depart: date | None) -> dict:
    """What the text says about the return, worked out from `depart`.

    Returns any of: trip_type, return_date (date), return_time_pref, ambiguous
    (True: a round trip is asked for but its return date can't be told), reason
    (why, when the text gives a return before the departure)."""
    t = text or ""
    out: dict = {}
    if _ONE_WAY.search(t):
        return {"trip_type": ONE_WAY}
    round_asked = bool(_ROUND.search(t))
    ret: date | None = None
    if depart is not None:
        if m := _IN_DAYS.search(t):
            ret = depart + timedelta(days=_n(m.group(1)) * (7 if m.group(2).lower() == "week" else 1))
        elif m := _DAYS_LATER.search(t):
            unit = (m.group(2) or m.group(3)).lower()
            ret = depart + timedelta(days=_n(m.group(1)) * (7 if unit == "week" else 1))
        elif m := _PLUS.search(t):
            ret = depart + timedelta(days=int(m.group(1)) * (7 if m.group(2).lower() == "w" else 1))
        elif _SAME_DAY.search(t):
            ret = depart
        elif _BACK_NEXT_DAY.search(t):
            ret = depart + timedelta(days=1)
        elif m := _BACK_MONTH_FIRST.search(t):
            ret = _day_on_or_after(depart, int(m.group(2)), _MONTHS[m.group(1).lower()[:3]])
        elif m := _BACK_DAY.search(t):
            month = _MONTHS[m.group(2).lower()[:3]] if m.group(2) else None
            ret = _day_on_or_after(depart, int(m.group(1)), month)
        elif m := _BACK_WEEKDAY.search(t):
            want = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(m.group(1).lower()[:3])
            ahead = (want - depart.weekday()) % 7 or 7
            ret = depart + timedelta(days=ahead)
    if m := _BACK_TIME.search(t):
        word = m.group(1).lower()
        out["return_time_pref"] = "evening" if word == "night" else word
    if ret is not None and ret < depart:
        out |= {
            "trip_type": ROUND_TRIP,
            "ambiguous": True,
            "reason": f"The return date {ret:%d %b} is before the departure date {depart:%d %b}.",
        }
    elif ret is not None:
        out |= {"trip_type": ROUND_TRIP, "return_date": ret}
    elif round_asked or re.search(rf"\b{_BACK}\b", t, re.I):
        out |= {"trip_type": ROUND_TRIP, "ambiguous": True}
    return out


# ---------------------------------------------------------------------------
# Departure day in free text: "tomorrow", "next day", "next Monday", "in 3 days",
# "kal", "parso", "agle somvar", "कल". Worked out from today (IST), because the
# weekday arithmetic is where a model slips. Found → it wins over the model's date.
# ---------------------------------------------------------------------------

_DAY_NAMES = (
    ("monday", "mon", "somvar", "somwar", "सोमवार"),
    ("tuesday", "tue", "tues", "mangalvar", "mangalwar", "मंगलवार"),
    ("wednesday", "wed", "budhvar", "budhwar", "बुधवार"),
    (
        "thursday",
        "thu",
        "thur",
        "thurs",
        "guruvar",
        "guruwar",
        "brihaspativar",
        "veervar",
        "गुरुवार",
        "बृहस्पतिवार",
    ),
    ("friday", "fri", "shukravar", "shukrawar", "शुक्रवार"),
    ("saturday", "sat", "shanivar", "shaniwar", "शनिवार"),
    ("sunday", "sun", "ravivar", "raviwar", "रविवार", "इतवार"),
)
_DAY_INDEX = {name: i for i, names in enumerate(_DAY_NAMES) for name in names}
_DAY_ALT = "|".join(sorted(_DAY_INDEX, key=len, reverse=True))
# \b does not work around Devanagari marks, so words are bounded by "not a letter".
_L, _R = r"(?<![^\W\d_])", r"(?![^\W\d_])"
_WEEKDAY = re.compile(
    rf"{_L}(?:(next|this|coming|upcoming|on|agle|agla|is|iss|अगले|इस)\s+)?({_DAY_ALT}){_R}"
    rf"(?:\s+(next\s+week|agle\s+hafte|अगले\s+हफ्ते))?",
    re.I,
)
_NEXT_WEEK_FIRST = re.compile(rf"{_L}next\s+week\s+(?:on\s+)?({_DAY_ALT}){_R}", re.I)
_RELATIVE = (
    (
        re.compile(
            rf"{_L}(?:(?:the\s+)?day\s+after\s+(?:tomorrow|tomorow|tommorow|tmrw|tmr)|parso|parson|parsoon|परसों){_R}",
            re.I,
        ),
        2,
    ),
    (
        re.compile(
            rf"{_L}(?:tomorrow|tomorow|tommorow|tommorrow|tmrw|tmrow|tmr|(?:the\s+)?next\s+day|kal|कल){_R}",
            re.I,
        ),
        1,
    ),
    (re.compile(rf"{_L}(?:today|tonight|aaj|आज){_R}", re.I), 0),
)
_IN_N_DAYS = re.compile(
    rf"\b(?:in|after)\s+{_NUM}\s+(day|week)s?\b|\b{_NUM}\s+(day|week)s?\s+from\s+(?:now|today)\b", re.I
)
# A date written out ("15 Dec", "Dec 15", "15th", "2026-12-15", "15/12"): the model reads those.
_ABSOLUTE = re.compile(
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_RE}\b|\b{_MONTH_RE}\s+\d{{1,2}}\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/.-]\d{1,2}\b",
    re.I,
)
# The return clause ("back next Friday", "return in 3 days", "+3d", "3 nights") is not the departure.
_RETURN_CLAUSE = re.compile(
    rf"(?:\b{_BACK}\b|\bwapas\b|\bvapas\b|वापस)[^,.;\n]*|{_PLUS.pattern}|{_DAYS_LATER.pattern}", re.I
)


def parse_depart(text: str, today_: date) -> date | None:
    """The departure day a relative phrase names, or None (none, or more than one).

    Weekdays mean the next one after today ("next Monday" said on a Wednesday is in
    5 days; said on a Monday, in 7); "Monday next week" is the Monday of the
    following calendar week. Not used when the text also writes out a date."""
    t = _RETURN_CLAUSE.sub(" ", text or "")
    if _ABSOLUTE.search(t):
        return None
    found: set[date] = set()
    for rx, days in _RELATIVE:
        if rx.search(t):
            found.add(today_ + timedelta(days=days))
            t = rx.sub(" ", t)  # "day after tomorrow" is not also "tomorrow"
    if m := _IN_N_DAYS.search(t):
        num, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        found.add(today_ + timedelta(days=_n(num) * (7 if unit.lower() == "week" else 1)))
    for m in _NEXT_WEEK_FIRST.finditer(t):
        found.add(_in_next_week(today_, _DAY_INDEX[m.group(1).lower()]))
    t = _NEXT_WEEK_FIRST.sub(" ", t)
    for m in _WEEKDAY.finditer(t):
        want = _DAY_INDEX[m.group(2).lower()]
        if m.group(3):
            found.add(_in_next_week(today_, want))
        else:
            found.add(today_ + timedelta(days=(want - today_.weekday()) % 7 or 7))
    return found.pop() if len(found) == 1 else None


def _in_next_week(today_: date, weekday: int) -> date:
    monday = today_ + timedelta(days=7 - today_.weekday())
    return monday + timedelta(days=weekday)
