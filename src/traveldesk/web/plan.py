"""POST /api/plan: the Plan a trip page, typed or spoken.

  POST /api/plan  {text, input_mode: "voice" | "text", session_id, lang?: "en-IN" | "hi-IN"}
                  → 200 {session_id, trip, facts, question, days, flights, reply,
                         speech_summary, action, input_mode}

Typed and spoken requests take this one path: speech is turned into text in the
browser, and the traveller checks the words before they're sent. `input_mode`
says which it was. A spoken request gets a short `speech_summary` for the page
to read aloud. A spoken "book it" gets `action: "book"`, so the page asks the
traveller to confirm before anything is booked.

`session_id` ties a change ("make it 4 days instead") to the plan it changes:
the texts of a session are joined like Slack thread replies and read again by
the bot's own trip extraction (agents.claude_agent.extract_trip), so the page,
Slack and voice understand a request the same way.

What the plan holds is only what was understood: route, dates, travellers,
trip length. No itinerary, flights or prices are made up here: `days` and
`flights` stay empty, and Book a trip searches the real fares.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, timedelta

from traveldesk import config
from traveldesk.booking import trip
from traveldesk.web.searches import follow_up_text

log = logging.getLogger("traveldesk.web.plan")

Response = tuple[int, dict]

MAX_TEXT = 300
MAX_SESSION_TEXT = 3 * MAX_TEXT  # the first request plus a few changes
SESSION_TTL_S = 6 * 3600
MAX_SESSIONS = 500
INPUT_MODES = ("voice", "text")
LANGS = ("en-IN", "hi-IN")
_SESSION_ID = re.compile(r"^[\w-]{8,64}$")

# --- trip length: "3 day trip", "4 days", "2 din ka", "3 nights", "२ दिन" ---------------

_NUM_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "ek": 1,
    "do": 2,
    "teen": 3,
    "char": 4,
    "chaar": 4,
    "paanch": 5,
    "panch": 5,
    "chhe": 6,
    "che": 6,
    "saat": 7,
    "aath": 8,
    "एक": 1,
    "दो": 2,
    "तीन": 3,
    "चार": 4,
    "पांच": 5,
    "पाँच": 5,
    "छह": 6,
    "छः": 6,
    "सात": 7,
    "आठ": 8,
}
_NUM = r"\d{1,2}|" + "|".join(sorted(map(re.escape, _NUM_WORDS), key=len, reverse=True))
_DAY_UNITS = r"days?|din|दिन"
_NIGHT_UNITS = r"nights?|raat(?:ein|en)?|रातें|रात"
# Not "in 3 days" / "after 3 days" / "3 days later": those say when, not how long.
_LENGTH = re.compile(
    rf"(?<![\wऀ-ॿ])(?<!in )(?<!after )(?<!within )({_NUM})\s*-?\s*({_DAY_UNITS}|{_NIGHT_UNITS})"
    r"(?![a-z])(?!\s+(?:(?:later|baad|me|mein)\b|बाद|से|में))",
    re.IGNORECASE,
)
_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def trip_length(text: str) -> tuple[int, str] | None:
    """The last length said wins ("3 day trip … — make it 4 days instead" → 4 days).
    Returns (n, "days" | "nights"), or None."""
    found = None
    for m in _LENGTH.finditer(text.translate(_DEVANAGARI_DIGITS)):
        raw = m.group(1).lower()
        n = int(raw) if raw.isdigit() else _NUM_WORDS.get(raw) or _NUM_WORDS.get(m.group(1))
        if n and 1 <= n <= 60:
            found = (n, "nights" if re.match(_NIGHT_UNITS, m.group(2), re.IGNORECASE) else "days")
    return found


_TRAVELLERS_SAID = re.compile(
    r"\b(?:people|persons?|pax|adults?|travell?ers?|passengers?|tickets?|log|logon|of us)\b|लोग|यात्री|"
    r"\bfor (?:\d+|two|three|four|five|six|seven|eight|nine|ten|me and)\b|\b(?:couple|family|solo|alone|akela)\b",
    re.IGNORECASE,
)

# "Book it", "book karo", "बुक करो": asking to book the plan as it stands (not a new search).
_BOOK_IT = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|yes|haan|ha|theek hai|ठीक है|हाँ|हां)[,\s]+)?(?:please\s+)?"
    r"(?:book(?:\s+(?:it|this|that|the trip|this trip|the plan|now|karo|kar do|kardo|kar dijiye))?|go ahead and book(?: it)?"
    r"|बुक\s*(?:करो|कर दो|कीजिए|कर दीजिए)?|confirm(?: the)? booking)"
    r"(?:\s+(?:please|now|for me|for us))*\s*[.!]?\s*$",
    re.IGNORECASE,
)

_MONTHS_EN = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]
_MONTHS_HI = ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"]


def _extract(text: str, overrides: dict | None) -> dict:
    """The bot's own reading of a request (Claude): route codes, cities, dates, travellers."""
    from traveldesk.agents import claude_agent as agent  # the SDK client is only built when used

    ex = agent.extract_trip(text, config.CLAUDE_HAIKU_MODEL, None, overrides=overrides)
    if err := agent._route_error(ex):
        return {**ex, **err}
    return ex


class PlanStore:
    """Planning sessions, in memory (a plan is a draft until Book a trip books it)."""

    def __init__(self, extract: Callable[[str, dict | None], dict] | None = None, clock=time.monotonic):
        self._extract = extract or _extract
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, dict] = OrderedDict()

    # --- sessions ---

    def _session(self, sid: str) -> dict:
        now = self._clock()
        with self._lock:
            for old in [k for k, s in self._sessions.items() if now - s["at"] > SESSION_TTL_S]:
                del self._sessions[old]
            s = self._sessions.pop(sid, None) or {"texts": [], "plan": None}
            s["at"] = now
            self._sessions[sid] = s
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
            return s

    # --- the endpoint ---

    def handle(self, body: dict) -> Response:
        text = re.sub(r"\s+", " ", str(body.get("text") or "")).strip()
        if not text or len(text) > MAX_TEXT:
            return 400, {"error": f"Describe the trip in 1–{MAX_TEXT} characters."}
        mode = str(body.get("input_mode") or "text")
        if mode not in INPUT_MODES:
            return 400, {"error": 'input_mode must be "voice" or "text".'}
        lang = str(body.get("lang") or "en-IN")
        lang = lang if lang in LANGS else "en-IN"
        sid = str(body.get("session_id") or "")
        if sid and not _SESSION_ID.match(sid):
            return 400, {"error": "session_id must be 8–64 letters, digits, - or _."}
        sid = sid or secrets.token_urlsafe(12)
        session = self._session(sid)
        log.info("plan session=%s mode=%s lang=%s turn=%d", sid[:8], mode, lang, len(session["texts"]) + 1)

        if _BOOK_IT.match(text):
            return 200, self._book_it(sid, session, mode, lang)

        joined = text
        for earlier in reversed(session["texts"]):
            joined = follow_up_text(earlier, joined)
        if len(joined) > MAX_SESSION_TEXT:
            return 400, {
                "error": "That's a lot of changes to one plan. Start a new trip and say it all in one go."
            }

        length = trip_length(joined)
        # A length decides the return day here, so the extraction mustn't ask "back when?".
        overrides = {"trip_type": trip.ONE_WAY} if length else None
        try:
            ex = self._extract(joined, overrides)
        except Exception:  # noqa: BLE001 — Claude down, timeout, bad key: the page shows a plain message
            log.exception("plan: extraction failed")
            return 500, {"error": "The trip planner couldn't read that just now. Try again in a moment."}

        session["texts"].append(text)
        out = self._answer(sid, ex, joined, length, mode, lang)
        if not out["question"]:
            session["plan"] = out
        return 200, out

    # --- answers ---

    def _book_it(self, sid: str, session: dict, mode: str, lang: str) -> dict:
        plan = session.get("plan")
        if not plan:
            q = "There's no plan to book yet. Where do you want to go, and when?"
            return {
                **_empty(sid, mode),
                "question": {"text": q, "options": []},
                "reply": q,
                "speech_summary": _spoken(
                    mode, q if lang == "en-IN" else "अभी बुक करने के लिए कोई प्लान नहीं है। कहाँ और कब जाना है?"
                ),
            }
        en = "Check the booking card, then press Confirm. Nothing is booked until you do."
        hi = "बुकिंग कार्ड देख लीजिए, फिर Confirm दबाइए। उसके बिना कुछ बुक नहीं होगा।"
        return {
            **plan,
            "input_mode": mode,
            "action": "book",
            "reply": en,
            "speech_summary": _spoken(mode, en if lang == "en-IN" else hi),
        }

    def _answer(
        self, sid: str, ex: dict, joined: str, length: tuple[int, str] | None, mode: str, lang: str
    ) -> dict:
        base = _empty(sid, mode)
        if ex.get("status") == "need_info":
            q = str(ex.get("message") or "Where from, where to, and when?")
            options = ["Back in 2 days", "Back in 3 days", "One way"] if ex.get("need_return") else []
            return {
                **base,
                "question": {"text": q, "options": options},
                "reply": q,
                "speech_summary": _spoken(mode, q),
            }

        start = date.fromisoformat(ex["date_from"])
        end, nights = start, None
        if length:
            n, unit = length
            end = start + timedelta(days=n if unit == "nights" else n - 1)
            nights = (end - start).days
        elif ex.get("return_from"):
            end = date.fromisoformat(str(ex["return_from"]))
            nights = (end - start).days
        travellers = int(ex.get("passengers") or 1)
        origin = str(ex.get("origin_city") or ex.get("origin") or "")
        dest = str(ex.get("destination_city") or ex.get("destination") or "")

        # The extraction sometimes fills in a departure city nobody said ("Jaipur ka trip"):
        # show it as assumed, so the traveller sees it and can change it.
        origin_said = _origin_said(joined, origin, str(ex.get("origin") or ""))
        route = (
            [{"label": f"{origin} → {dest}", "said": True}]
            if origin_said
            else [{"label": f"From {origin}", "said": False}, {"label": f"To {dest}", "said": True}]
        )
        facts = [
            *route,
            {"label": _date_label(start) + (f" – {_date_label(end)}" if end != start else ""), "said": True},
        ]
        if length:
            facts.append(
                {"label": f"{length[0]} {length[1] if length[0] > 1 else length[1][:-1]}", "said": True}
            )
        said_who = bool(_TRAVELLERS_SAID.search(joined)) or travellers > 1
        facts.append(
            {"label": f"{travellers} traveller" + ("s" if travellers != 1 else ""), "said": said_who}
        )

        days_n = (end - start).days + 1
        en = (
            f"{origin} to {dest}, {start:%A} {start.day} {_MONTHS_EN[start.month - 1]}"
            + (f", {days_n} days" if days_n > 1 else "")
            + f", {travellers} traveller{'s' if travellers != 1 else ''}."
        )
        hi = (
            f"{origin} से {dest}, {start.day} {_MONTHS_HI[start.month - 1]}"
            + (f", {days_n} दिन" if days_n > 1 else "")
            + f", {travellers} यात्री।"
        )
        if not origin_said:
            en += f" I've assumed you leave from {origin}."
            hi += f" रवानगी {origin} से मानी है।"
        reply = en + " Say what to change, or book it."
        spoken = (
            en + " Tell me what to change, or say book it."
            if lang == "en-IN"
            else hi + " कुछ बदलना हो तो बताइए, या कहिए बुक करो।"
        )
        return {
            **base,
            "trip": {
                "id": sid,
                "origin": origin,
                "destination": dest,
                "origin_code": ex.get("origin"),
                "destination_code": ex.get("destination"),
                "start": start.isoformat(),
                "end": end.isoformat(),
                "travellers": travellers,
                "nights": nights,
            },
            "facts": facts,
            "reply": reply,
            "speech_summary": _spoken(mode, spoken),
        }


_FROM = re.compile(r"\bfrom\b|\bse\b|से", re.IGNORECASE)


def _origin_said(text: str, city: str, code: str) -> bool:
    """Whether the request names where the trip starts: the city (any word of it),
    its airport code, or a "from" / "se" / "से" phrase (a city in another script)."""
    low = text.casefold()
    if code and re.search(rf"\b{re.escape(code.casefold())}\b", low):
        return True
    if any(len(w) >= 3 and w in low for w in re.findall(r"[^\W\d_]+", city.casefold())):
        return True
    return bool(_FROM.search(text))


def _empty(sid: str, mode: str) -> dict:
    return {
        "session_id": sid,
        "trip": {"id": sid},
        "facts": [],
        "question": None,
        "days": [],
        "flights": [],
        "reply": "",
        "speech_summary": "",
        "action": None,
        "input_mode": mode,
    }


def _spoken(mode: str, text: str) -> str:
    """Only spoken requests are answered aloud."""
    return text if mode == "voice" else ""


def _date_label(d: date) -> str:
    return f"{d:%a} {d.day} {_MONTHS_EN[d.month - 1][:3]}"
