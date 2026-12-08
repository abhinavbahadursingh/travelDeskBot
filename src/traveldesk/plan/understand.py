"""Step 1, Understand: Claude reads the request (and any answers or changes)
into trip fields, each marked said or assumed, through the bot's own Claude
client and structured output (agents.claude_agent._plain_json).

A missing field that changes the price (origin, destination, the dates) is a
question (up to 3 in one turn); anything else is assumed, shown as a dashed chip
and, when it changes cost or schedule, listed in the plan's heads-up to confirm.

TODO(v2, not built): the traveller's nationality and visa rules are not read
here. There is no visa data source; an international plan says visas aren't
checked (plan.service heads-up) instead of guessing."""

from __future__ import annotations

import json
from datetime import date, timedelta

from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.booking import trip

FLIGHT_PREFS = ("best", "cheapest", "nonstop", "fastest")
STAY_STYLES = ("any", "budget", "mid", "upscale")
PACES = ("relaxed", "balanced", "packed")
BUDGET_COVERS = ("all", "travel_and_stay")
FACT_KEYS = (
    "origin", "destination", "dates", "pax", "budget", "trip_type",
    "return_time", "flights", "stay", "activities", "purpose", "companions",
    "pace", "diet", "access", "must_dos", "budget_covers", "red_eye", "bags",
)  # fmt: skip
MAX_QUESTIONS = 3

_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "origin_city": _STR,
        "destination_city": _STR,
        "destination_lat": {"type": ["number", "null"]},
        "destination_lng": {"type": ["number", "null"]},
        "destination_country": _STR,
        "destination_region": _STR,
        "start_date": _NSTR,
        "end_date": _NSTR,
        "pax": {"type": "integer"},
        "budget": {"type": ["number", "null"]},
        "round_trip": {"type": "boolean"},
        "return_time_pref": {"type": "string", "enum": list(trip.TIME_PREFS)},
        "flight_pref": {"type": "string", "enum": list(FLIGHT_PREFS)},
        "stay_near": _STR,
        "stay_style": {"type": "string", "enum": list(STAY_STYLES)},
        "activities": {"type": "array", "items": _STR},
        "purpose": _STR,
        "companions": _STR,
        "children_ages": {"type": "array", "items": {"type": "integer"}},
        "seniors": {"type": "integer"},
        "pace": {"type": "string", "enum": list(PACES)},
        "diet": _STR,
        "accessibility": _STR,
        "must_dos": {"type": "array", "items": _STR},
        "budget_covers": {"type": "string", "enum": list(BUDGET_COVERS)},
        "red_eye_ok": {"type": ["boolean", "null"]},
        "checked_bags": {"type": ["integer", "null"]},
        "rooms": {"type": ["integer", "null"]},
        "layout_requests": {"type": "array", "items": _STR},
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "enum": list(FACT_KEYS)},
                    "label": _STR,
                    "said": {"type": "boolean"},
                },
                "required": ["key", "label", "said"],
                "additionalProperties": False,
            },
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": _STR, "options": {"type": "array", "items": _STR}},
                "required": ["text", "options"],
                "additionalProperties": False,
            },
        },
        "redo": {"type": "array", "items": {"type": "string", "enum": ["flights", "stays", "destination"]}},
        "reply": _STR,
    },
    "required": [
        "origin_city",
        "destination_city",
        "destination_lat",
        "destination_lng",
        "destination_country",
        "destination_region",
        "start_date",
        "end_date",
        "pax",
        "budget",
        "round_trip",
        "return_time_pref",
        "flight_pref",
        "stay_near",
        "stay_style",
        "activities",
        "purpose",
        "companions",
        "children_ages",
        "seniors",
        "pace",
        "diet",
        "accessibility",
        "must_dos",
        "budget_covers",
        "red_eye_ok",
        "checked_bags",
        "rooms",
        "layout_requests",
        "facts",
        "questions",
        "redo",
        "reply",
    ],  # fmt: skip
    "additionalProperties": False,
}


def _system(today: date) -> str:
    return f"""You read a traveller's trip request for a company travel desk and turn it
into trip fields. A script reads your answer; nobody chats with you.

Today is {today:%A} {today.isoformat()} (Asia/Kolkata). The next 14 days:
{agent._calendar(today)}

Rules:
- Cities: English city names ("Mumbai", "Goa", "Baku"). origin_city is where they
  fly from. Leave a city "" when the request doesn't say and you can't tell.
- destination_lat, destination_lng: the approximate centre of where they'll stay
  (Goa → 15.50, 73.83; Manali → 32.24, 77.19; Dubai → 25.20, 55.27), null when
  there's no destination. destination_country: its ISO 3166 two-letter code
  ("IN", "AE", "ID"), "" when there's no destination. Weather is looked up there.
- destination_region: the state or region's ISO 3166-2 code without the country
  part ("MH" Mumbai, "GA" Goa, "TN" Chennai, "AN" Port Blair, "DL" Delhi, "KA"
  Bengaluru, "ENG" London), "" if unsure. State holidays are looked up with it.
- Dates: start_date is the outbound day, end_date the last day (the return flight
  day on a round trip). "3 days in Goa" from the 16th is 16th–18th. A date
  without a year is its next one on or after today ("12 January" said in December
  is next January). If only the length is missing, assume 2 nights and mark the
  dates fact as assumed.
- pax: travellers, children and seniors included (1 if not said). budget: the
  whole trip in INR for everyone, null if not said ("40k" = 40000, "1.5 lakh" = 150000).
- budget_covers: "travel_and_stay" only when they say the budget is just for
  flights and hotel; else "all" (food and local transport included). Add a
  budget_covers fact, said=false unless they said it.
- children_ages: ages of children travelling ([] if none or not said).
  seniors: how many travellers are 60 or older (0 if not said).
- round_trip: true unless the request is clearly one way.
- flight_pref: "cheapest" when they ask for cheaper or cheapest flights, "nonstop"
  for direct/nonstop, "fastest" for quickest, else "best".
- stay_near: where they want to stay ("the beach", "Candolim"), "" if not said.
  stay_style: budget / mid / upscale when they say so (4★ or 5★ = upscale), else any.
- activities: things they want to do or add ("a spa day", "water sports"), and
  interests they name ("beaches, food & cafés").
- purpose: what the trip is for, in a few words ("holiday", "work trip",
  "honeymoon", "visiting family", "pilgrimage", "wedding"), "" if not said.
- companions: who travels, in a few words ("solo", "couple", "family with kids",
  "friends", "colleagues"), "" if not said.
- pace: "relaxed" (2 sights a day), "balanced" (3) or "packed" (4+). When not
  said, infer it: relaxed for a honeymoon, seniors, small children or
  accessibility needs; packed only when asked; else balanced. Add a pace fact,
  said=false when inferred.
- diet: "vegetarian", "vegan", "jain", "halal", or what they said ("no beef");
  "" if not said. accessibility: mobility or medical needs in a few words
  ("wheelchair user", "can't climb stairs"), "" if none said.
- must_dos: things they must do or see, named by them ("Siddhivinayak temple",
  "a sunset cruise"). These are hard: the plan must schedule each. Interests
  that aren't musts ("beaches, food") go in activities, not here.
- red_eye_ok: false when they rule out night flights, true when they accept
  them, else null. checked_bags: checked bags per traveller when said, else null.
- rooms: hotel rooms when they say how many ("2 rooms", "a room each" = pax), else null.
- layout_requests: the traveller's instructions about the day-by-day plan that
  no field above holds: a time ("dinner at 20:30 every day"), moving, swapping,
  adding or dropping an item or a sight ("drop Fort Aguada", "swap day 2 and
  day 3", "beach on the morning of day 2", "nothing before 10:00", "more free
  time on the last day"). One short, standalone instruction each, naming the
  day when they did. Keep every earlier one the new message doesn't change;
  rewrite one it changes; remove one it takes back. A sight to add that they
  must see also goes in must_dos; a sight to drop comes out of must_dos.
- facts: one chip per thing you understood, short labels for a chip:
  "Goa", "From Mumbai", "2 people", "16–18 Jan", "Under ₹40,000", "Round trip",
  "Nonstop flights", "Near the beach", "Honeymoon", "Family with kids". said=true only for what the traveller
  actually said; false for what you assumed.
- questions: at most 3, only when origin, destination or the travel dates are
  unknown and can't be assumed, or when the return time was asked for but is
  unclear. One question per unknown, in this order: origin, destination, dates;
  then, only alongside one of those, budget and who is travelling if not said.
  Each has 2–3 short options that fit the place (no "beach" for Manali).
  A vague destination ("somewhere with beaches", "somewhere cool in June"):
  ask which one, name 3 real places that fit in the question text with a
  few words on why each ("Goa: beaches and shacks; Gokarna: quieter beaches;
  Pondicherry: French quarter by the sea"), and give the 3 names as options.
  No prices in the question. When nothing must be asked, questions [].
- redo: on a change, the parts to search again even if no field above changed:
  "flights" for other or cheaper flights, "stays" for another hotel, else [].
- reply: one short sentence back to the traveller about what you understood or
  changed ("Looking for cheaper flights; keeping your stay."). No questions in it.

When an earlier reading is given, the new message changes or answers it: keep
every field the message doesn't change, and keep each field's said flag.
If they say "just plan it" or similar, ask nothing that can be assumed."""


def understand(conversation: list[str], previous: dict | None = None) -> dict:
    """The trip fields for the whole conversation so far (request, answers, changes).
    Adds `missing` (fields that must be asked) and a question when one is needed."""
    parts = []
    if previous:
        kept = {
            k: v
            for k, v in previous.items()
            if k in SCHEMA["properties"] and k not in ("questions", "redo", "reply")
        }
        parts.append("Earlier reading:\n" + json.dumps(kept, ensure_ascii=False))
        parts.append("New message from the traveller:\n" + conversation[-1])
    else:
        parts.append("Request:\n" + "\n".join(conversation))
    ex = agent._plain_json(
        config.CLAUDE_HAIKU_MODEL,
        _system(trip.today()),
        "\n\n".join(parts),
        task_kind="plan_understand",
        booking_id=None,
        max_tokens=4000,
        schema=SCHEMA,
    )
    if ex.get("status") == "failed":
        raise UnderstandError(ex.get("message") or "Couldn't read the request.")
    return _checked(ex)


class UnderstandError(RuntimeError):
    pass


def _checked(ex: dict) -> dict:
    """Normalise the answer and enforce the question rule in code."""
    out = {k: ex.get(k) for k in SCHEMA["properties"]}
    out["origin_city"] = str(out["origin_city"] or "").strip()
    out["destination_city"] = str(out["destination_city"] or "").strip()
    lat, lng = out.get("destination_lat"), out.get("destination_lng")
    if not (
        isinstance(lat, (int, float))
        and isinstance(lng, (int, float))
        and -90 <= lat <= 90
        and -180 <= lng <= 180
    ):
        out["destination_lat"] = out["destination_lng"] = None
    country = str(out.get("destination_country") or "").strip().upper()
    out["destination_country"] = country if len(country) == 2 and country.isalpha() else ""
    region = str(out.get("destination_region") or "").strip().upper()
    out["destination_region"] = region if 1 < len(region) <= 3 and region.isalnum() else ""
    out["pax"] = max(1, min(int(out["pax"] or 1), 9))
    out["start_date"], out["end_date"] = _date(out["start_date"]), _date(out["end_date"])
    if out["start_date"] and (not out["end_date"] or out["end_date"] < out["start_date"]):
        out["end_date"] = (date.fromisoformat(out["start_date"]) + timedelta(days=2)).isoformat()
    if out["start_date"] and date.fromisoformat(out["start_date"]) < trip.today():
        out["start_date"] = out["end_date"] = None  # a past date: ask again
    qs = ex.get("questions")
    if qs is None and ex.get("question"):  # an answer in the older one-question shape
        qs = [{"text": ex["question"], "options": ex.get("options") or []}]
    out["questions"] = [
        {"text": str(q["text"]).strip(), "options": [str(o) for o in q.get("options") or []][:3]}
        for q in qs or []
        if isinstance(q, dict) and str(q.get("text") or "").strip()
    ][:MAX_QUESTIONS]
    out["pace"] = out.get("pace") if out.get("pace") in PACES else "balanced"
    out["budget_covers"] = out.get("budget_covers") if out.get("budget_covers") in BUDGET_COVERS else "all"
    out["diet"] = str(out.get("diet") or "").strip()
    out["accessibility"] = str(out.get("accessibility") or "").strip()
    out["must_dos"] = [str(m).strip() for m in out.get("must_dos") or [] if str(m).strip()]
    out["children_ages"] = [
        int(a) for a in out.get("children_ages") or [] if isinstance(a, int) and 0 <= a < 18
    ]
    out["seniors"] = max(0, int(out.get("seniors") or 0))
    out["red_eye_ok"] = out.get("red_eye_ok") if isinstance(out.get("red_eye_ok"), bool) else None
    bags = out.get("checked_bags")
    out["checked_bags"] = bags if isinstance(bags, int) and 0 <= bags <= 3 else None
    rooms = out.get("rooms")
    # LetsFG: one to five rooms, each with at least one adult.
    out["rooms"] = (
        min(rooms, 5, out["pax"])
        if isinstance(rooms, int) and not isinstance(rooms, bool) and rooms >= 1
        else None
    )
    out["layout_requests"] = [
        str(r).strip()[:200] for r in out.get("layout_requests") or [] if str(r).strip()
    ][:20]
    out["redo"] = [r for r in out.get("redo") or [] if r in ("flights", "stays", "destination")]
    out["facts"] = [f for f in out.get("facts") or [] if isinstance(f, dict) and f.get("label")]
    missing = [
        k
        for k, v in (
            ("destination", out["destination_city"]),
            ("origin", out["origin_city"]),
            ("dates", out["start_date"]),
        )
        if not v
    ]
    out["missing"] = missing
    if missing and not out["questions"]:
        text, options = _fallback_question(missing[0])
        out["questions"] = [{"text": text, "options": options}]
    # The first question in the older single-question fields (Slack, /api/plan).
    first = out["questions"][0] if out["questions"] else {"text": "", "options": []}
    out["question"], out["options"] = first["text"], first["options"]
    return out


def _fallback_question(field: str) -> tuple[str, list[str]]:
    return {
        "destination": ("Where would you like to go?", []),
        "origin": ("Which city are you flying from?", []),
        "dates": ("When do you want to travel?", ["This weekend", "Next weekend", "Next month"]),
    }[field]


def _date(value) -> str | None:
    try:
        return date.fromisoformat(str(value)).isoformat() if value else None
    except ValueError:
        return None


# Which planning steps a change of each field affects (refine re-runs only those).
AFFECTS = {
    "origin_city": {"flights"},
    "destination_city": {"flights", "stays", "destination"},
    "destination_lat": {"destination"},
    "destination_lng": {"destination"},
    "destination_region": set(),  # holiday warnings only
    "start_date": {"flights", "stays", "destination"},
    "end_date": {"flights", "stays", "destination"},
    "pax": {"flights", "stays"},
    "budget": {"stays"},
    "round_trip": {"flights"},
    "return_time_pref": {"flights"},
    "flight_pref": {"flights"},
    "stay_near": {"stays"},
    "stay_style": {"stays"},
    "activities": set(),  # the itinerary only
    "purpose": set(),
    "companions": set(),
    "children_ages": set(),
    "seniors": set(),
    "pace": set(),  # the itinerary only
    "diet": set(),
    "accessibility": set(),
    "must_dos": set(),
    "budget_covers": {"stays"},  # what's left for the hotel changes
    # TODO(item 5): flight ranking will use these; until then no new search.
    "red_eye_ok": set(),
    "checked_bags": set(),
    "rooms": {"stays"},
    "layout_requests": set(),  # the itinerary only
}


def changed_steps(before: dict, after: dict) -> set[str]:
    out: set[str] = set(after.get("redo") or [])
    for field, steps in AFFECTS.items():
        if before.get(field) != after.get(field):
            out |= steps
    return out
