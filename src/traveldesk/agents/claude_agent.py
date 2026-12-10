"""Claude provider with intelligent Haiku/Sonnet routing.

Model selection
---------------
Every task is routed to the smallest capable model:

* **Haiku** — routine work: intent/complexity classification, airport lookup,
  data extraction, formatting, booking-status lookup.
* **Sonnet** — complex work: picking a flight from a ranked list, multi-city
  or ambiguous requests, retrying/recovering from a failed Haiku attempt.

Routing is driven by `_classify_complexity` (a fast Haiku call) on the
free-text request, with simple heuristics as a cheap fast-path. Every API
call records its model, task kind, token counts and estimated USD cost in
the ``ai_usage`` table via :func:`db.record_ai_usage`.

Claude never calls LetsFG itself: Python searches via the LetsFG REST API,
Claude reads the request and chooses one offer, and booking is deterministic
Python (see letsfg_booking).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import NamedTuple

import anthropic

from traveldesk import config, timing
from traveldesk.agents import booking_rule, local_llm
from traveldesk.booking import city_names, fare_choice, flight_scope, letsfg_booking, trip
from traveldesk.ops.supplier import compat as supplier_compat
from traveldesk.storage import db

log = logging.getLogger("claude_agent")

_PROVIDER = "claude"
_client_singleton: anthropic.Anthropic | None = None


def _client() -> anthropic.Anthropic:
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = anthropic.Anthropic()
    return _client_singleton


# ---------------------------------------------------------------------------
# Model routing
# ---------------------------------------------------------------------------

# Task kinds that are always cheap-model (Haiku). Anything not listed
# defaults to the complex-model (Sonnet).
_HAIKU_TASKS = frozenset(
    {
        "classify",
        "intent",
        "extract",
        "status",
        "format",
    }
)

# Heuristics: these words strongly suggest a complex request and force
# Sonnet regardless of the classifier.
_COMPLEX_SIGNALS = re.compile(
    r"\b(multi[-\s]?city|open[-\s]?jaw|stop[\s-]?over|layover|"
    r"cheapest.*via|route.*via|business|first\s*class|"
    r"flexible|anywhere|or\b.*or\b|alternative|compare)\b",
    re.IGNORECASE,
)


def _classify_complexity(request: str, booking_id: int | None = None) -> str:
    """Return 'simple' or 'complex' for the raw Slack request text."""
    # Fast heuristic: multi-city / vague / business class → complex.
    if _COMPLEX_SIGNALS.search(request or ""):
        return "complex"
    # Short, clearly-structured one-way or round-trip → simple.
    if len(request) <= 80 and re.search(r"\b[A-Z]{3}\b.*\b(to|->|→)\b", request, re.IGNORECASE):
        return "simple"

    system = (
        "You are a request router. Given a one-line travel request, answer "
        "with the single word 'simple' or 'complex'. "
        "'simple' = a direct point-to-point one-way or return flight. "
        "'complex' = multi-city, ambiguous dates/destinations, flexible "
        "search, or needing significant interpretation."
    )
    try:
        start = time.monotonic()
        resp = _client().messages.create(
            model=config.CLAUDE_HAIKU_MODEL,
            max_tokens=4,
            system=system,
            messages=[{"role": "user", "content": request or ""}],
        )
        _record_usage(
            resp,
            task_kind="classify",
            model=config.CLAUDE_HAIKU_MODEL,
            booking_id=booking_id,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        text = "".join(getattr(b, "text", "") for b in resp.content if b.type == "text").strip().lower()
        if "complex" in text:
            return "complex"
        return "simple"
    except Exception as e:  # noqa: BLE001
        log.warning("classifier failed, defaulting to complex: %s", e)
        return "complex"


def pick_model_for(task_kind: str, request: str = "", booking_id: int | None = None) -> str:
    """Return the Anthropic model id to use for this task.

    Payment-affecting work (confirm / book) always runs on Sonnet. Short,
    one-shot tasks in ``_HAIKU_TASKS`` always run on Haiku. For ``pick`` we
    currently also return Sonnet, because Haiku's smaller context is fragile
    with LetsFG's long ranked offer lists; the classifier stays available
    for future expansion but is not called on the hot path (it would be
    pure overhead when the decision is pre-determined).
    """
    if task_kind in _HAIKU_TASKS:
        return config.CLAUDE_HAIKU_MODEL
    return config.CLAUDE_SONNET_MODEL


# ---------------------------------------------------------------------------
# Low-level Claude call + usage tracking
# ---------------------------------------------------------------------------


def _record_usage(
    resp, *, task_kind: str, model: str, booking_id: int | None, duration_ms: int | None = None
) -> None:
    """Pull token usage off a Messages response and log it to ai_usage."""
    timing.ai_call()
    if duration_ms is not None:
        log.info("ai task=%s model=%s ms=%d", task_kind, model, duration_ms)
    usage = getattr(resp, "usage", None)
    if usage is None:
        return
    input_tokens = getattr(usage, "input_tokens", 0) or 0
    output_tokens = getattr(usage, "output_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_creation = getattr(usage, "cache_creation_input_tokens", 0) or 0
    try:
        db.record_ai_usage(
            booking_id=booking_id,
            provider=_PROVIDER,
            model=model,
            task_kind=task_kind,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            duration_ms=duration_ms,
        )
    except Exception as e:  # noqa: BLE001 — never let logging kill the task
        log.warning("ai_usage insert failed: %s", e)


def _extract_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return {"status": "failed", "message": f"Claude gave no result: {text[:300]}"}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"status": "failed", "message": f"Could not read Claude's result: {text[:300]}"}


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


class LocalCall(NamedTuple):
    """How to ask the local model for one task. `accept(text)` turns its answer into
    the dict the Anthropic call would have returned, or raises local_llm.LocalError."""

    system: str
    prompt: str
    max_tokens: int
    accept: Callable[[str], dict]


def _local_on(task_kind: str) -> bool:
    return config.LOCAL_LLM_ENABLED and task_kind in config.LOCAL_LLM_TASKS


def _try_local(task_kind: str, booking_id: int | None, local: LocalCall) -> dict | None:
    """The local model's checked answer, or None to fall back to Anthropic. Never raises.
    Every attempt gets an ai_usage row: provider 'local', cost 0, and fallback_reason
    set when its answer was not used."""
    start = time.monotonic()
    out, usage, reason, detail = None, {}, None, None
    try:
        text, usage = local_llm.chat(
            local.system,
            local.prompt,
            base_url=config.LOCAL_LLM_BASE_URL,
            model=config.LOCAL_LLM_MODEL,
            max_tokens=local.max_tokens,
            timeout_s=config.LOCAL_LLM_TIMEOUT_S,
        )
        out = local.accept(text)
    except local_llm.LocalError as e:
        reason, detail = e.reason, e.detail
    except Exception as e:  # noqa: BLE001 — the local model must never fail a request
        reason = f"error:{type(e).__name__}"
    ms = int((time.monotonic() - start) * 1000)
    timing.ai_call()
    if reason:
        log.info("ai task=%s local fallback reason=%s detail=%s ms=%d", task_kind, reason, detail, ms)
    else:
        log.info("ai task=%s model=%s ms=%d", task_kind, config.LOCAL_LLM_MODEL, ms)
    try:
        db.record_ai_usage(
            booking_id=booking_id,
            provider="local",
            model=config.LOCAL_LLM_MODEL,
            task_kind=task_kind,
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            duration_ms=ms,
            fallback_reason=reason,
            fallback_detail=detail,
        )
    except Exception as e:  # noqa: BLE001 — never let logging kill the task
        log.warning("ai_usage insert failed: %s", e)
    return None if reason else out


def _plain_json(
    model: str,
    system: str,
    prompt: str,
    *,
    task_kind: str,
    booking_id: int | None,
    max_tokens: int = 2000,
    schema: dict | None = None,
    local: LocalCall | None = None,
) -> dict:
    """Tool-free Claude call that ends in one JSON object. With `schema`, the
    answer is constrained to it (structured output), not just asked for.

    With `local`, and LOCAL_LLM_ENABLED with task_kind in LOCAL_LLM_TASKS, the
    local model is asked first; Claude only when its answer can't be used."""
    if local is not None and _local_on(task_kind):
        out = _try_local(task_kind, booking_id, local)
        if out is not None:
            return out
    start = time.monotonic()
    extra = {"output_config": {"format": {"type": "json_schema", "schema": schema}}} if schema else {}
    resp = _client().messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": prompt}],
        **extra,
    )
    _record_usage(
        resp,
        task_kind=task_kind,
        model=model,
        booking_id=booking_id,
        duration_ms=int((time.monotonic() - start) * 1000),
    )
    text = "".join(getattr(b, "text", "") for b in resp.content if b.type == "text")
    out = _extract_json(text)
    if out.get("status") == "failed" and getattr(resp, "stop_reason", None) == "max_tokens":
        return {
            "status": "failed",
            "message": f"Claude's {task_kind} answer was cut off at {max_tokens} tokens.",
        }
    return out


_IATA = re.compile(r"^[A-Z]{3}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _offer_price(offer: dict) -> float | None:
    for k in ("price_total", "price"):
        v = offer.get(k)
        if isinstance(v, (int, float)):
            return float(v)
    return None


def _flight_no(seg: dict) -> str:
    """'AI 512' whether LetsFG gives '512' or 'AI 512'; just 'AI' when it gives none."""
    code, no = str(seg.get("airline") or "").strip(), str(seg.get("flight_no") or "").strip()
    if code and no.upper().startswith(code.upper()):
        return no
    return f"{code} {no}".strip()


def _leg(segs: list[dict], total_seconds=None) -> dict:
    """One direction of a trip: times are the airports' local times, as LetsFG gives them."""
    first, last = segs[0], segs[-1]
    if not (isinstance(total_seconds, (int, float)) and total_seconds > 0):
        total_seconds = sum(s.get("duration_seconds") or 0 for s in segs) or None
    return {
        "flights": [_flight_no(s) for s in segs],
        "depart": f"{first.get('origin')} {str(first.get('departure') or '')[:16]}",
        "arrive": f"{last.get('destination')} {str(last.get('arrival') or '')[:16]}",
        "stops": len(segs) - 1,
        "via": [s.get("destination") for s in segs[:-1]],
        "duration_min": round(total_seconds / 60) if total_seconds else None,
    }


def _compact_offer(offer: dict) -> dict:
    """Only what choosing by BOOKING_RULE needs: ~1/10 of a raw LetsFG offer.

    The raw offer carries booking/unlock/checkout URLs, source metadata and
    empty fields; sending all of it made the pick prompt ~29k tokens."""
    legs = []
    for key in ("outbound", "inbound"):
        leg = offer.get(key)
        segs = (
            [s for s in (leg.get("segments") or []) if isinstance(s, dict)] if isinstance(leg, dict) else []
        )
        if segs:
            legs.append(_leg(segs, leg.get("total_duration_seconds")))
    if not legs and (segs := flight_scope.segments(offer)):
        legs.append(_leg(segs))
    names = [s.get("airline_name") or s.get("airline") for s in flight_scope.segments(offer)]
    c = offer.get("conditions") if isinstance(offer.get("conditions"), dict) else {}
    out = {
        "id": offer.get("id"),
        "price": _offer_price(offer),
        "currency": offer.get("currency"),
        "airline": " / ".join(dict.fromkeys(n for n in names if n)) or offer.get("owner_airline"),
        "outbound": legs[0] if legs else None,
        "return": legs[1] if len(legs) > 1 else None,
        "baggage": {"checked": c.get("checked_bag"), "cabin": c.get("carry_on")},
        "refundable": c.get("refund_before_departure"),
        "changes": c.get("change_before_departure"),
    }
    if str(c.get("self_transfer") or "").lower() in ("self_transfer", "true", "yes"):
        out["separate_tickets"] = True  # bags collected and checked in again at the connection
    return _drop_empty(out)


def _drop_empty(value):
    if isinstance(value, dict):
        kept = {k: _drop_empty(v) for k, v in value.items()}
        return {k: v for k, v in kept.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_drop_empty(v) for v in value]
    return value


def _extract_route(request: str, model: str, booking_id: int | None, wrong: list | None = None) -> dict:
    """The model's route: origin/destination codes and the cities they are in, dates."""
    correction = ""
    if wrong:
        lines = "\n".join(f"- {w['code']} is in {w['letsfg_city']}, not {w['model_city']}." for w in wrong)
        correction = f"\nAn earlier answer used the wrong airport code:\n{lines}\nUse the correct code.\n"
    system = f"""Today is {trip.today():%A} {trip.today().isoformat()} (Asia/Kolkata).
The next 14 days, for "tomorrow", "next Monday", "this weekend" and the like:
{_calendar(trip.today())}
Extract the flight search from the request.
International trips are fully supported. A city with no country named is in
India; a city or country outside India that the request names (e.g. Baku,
Azerbaijan; Dubai) is a valid destination — never refuse or question a trip
for being international.
Airport codes: if a city has no commercial airport of its own, use the nearest
major commercial airport in the same country — e.g. Ghaziabad, Noida, Gurugram,
Faridabad → DEL; Thane → BOM; Navi Mumbai has its own airport NMI. Never swap a
city for an airport in a different country.
Return need_info only when the origin, destination or date can't be worked out,
and say which one is missing.{correction}
Final JSON keys:
origin, destination: IATA airport codes,
origin_city, destination_city: English name of the city each of those airports
is in (e.g. DEL → "New Delhi", GYD → "Baku"),
date_from: YYYY-MM-DD departure date, return_from: YYYY-MM-DD or null,
trip_type: "round_trip" if the request asks to come back (a return date, "back in
3 days", "round trip", "DEL⇄BOM"), else "one_way"; a round trip whose return day
isn't said has return_from null,
return_time_pref: "morning", "afternoon", "evening" if the return flight's time of
day is said ("back 15th evening"), else "any",
flex_days: 1 or 2 if the request says the dates are flexible by that many days, else 0,
passengers: how many travellers or tickets the request asks for (1 if not said),
status: "ok" or "need_info", message: short reason if need_info"""
    # A retry after a wrong airport code is the Sonnet recovery: never the local model.
    local = None if wrong else _local_route_call(request)
    ex = _plain_json(
        model, system, request, task_kind="extract", booking_id=booking_id, schema=_ROUTE_SCHEMA, local=local
    )
    timing.mark("ai_parse_done")
    return {
        **ex,
        "origin": str(ex.get("origin") or "").upper(),
        "destination": str(ex.get("destination") or "").upper(),
        "date_from": str(ex.get("date_from") or ""),
        "return_from": ex.get("return_from") or None,
        "passengers": _passengers(ex.get("passengers")),
    }


# The local model's extract prompt (LOCAL_LLM_*). Kept apart from the Claude prompt above.
_LOCAL_EXTRACT_SYSTEM = """/no_think
You turn one flight request into JSON. Output ONLY one JSON object: no other text, no code fence.
Today is {today_name} {today} (Asia/Kolkata). Calendar, one day per line:
{calendar}
For today, aaj, आज, tomorrow, kal, kl, कल and weekday words ("monday", "next friday") copy the date from this calendar; never count days yourself. A weekday on its own or with "next" is the first such day after today, except: today's weekday without "next" and with a time of day still ahead today (see "Now" at the end, "saturday evening") is today.
Keys:
"origin", "destination": the IATA airport code, or null if you are not sure of it. Never guess a code.
"origin_city", "destination_city": the English name of the city (always fill it in when the request names a place, even when the code is null).
"date_from": departure date YYYY-MM-DD, or null if not said.
"return_from": return date YYYY-MM-DD, or null if not said.
"trip_type": "round_trip" if the request asks to come back ("return", "back on", "round trip"), else "one_way".
"return_time_pref": "morning", "afternoon" or "evening" if the return flight's time of day is said, else "any".
"flex_days": 1 or 2 if the request says the dates are flexible by that many days, else 0.
"passengers": number of travellers or tickets asked for, 1 if not said.
A city with no country named is in India. A city with no airport of its own uses the nearest major airport in the same country: Gurugram, Noida, Ghaziabad, Faridabad -> DEL; Thane -> BOM.
Example: "Bangalore to Delhi on 12 Jan, back 15th evening" ->
{{"origin": "BLR", "destination": "DEL", "origin_city": "Bengaluru", "destination_city": "New Delhi", "date_from": "{example_from}", "return_from": "{example_back}", "trip_type": "round_trip", "return_time_pref": "evening", "flex_days": 0, "passengers": 1}}
Now: {now}"""

_LOCAL_EXTRACT_MAX_TOKENS = 200


def _local_route_call(request: str) -> LocalCall:
    today_ = trip.today()
    jan = date(today_.year + (today_.month > 1 or today_.day > 12), 1, 12)
    system = _LOCAL_EXTRACT_SYSTEM.format(
        today_name=f"{today_:%A}",
        today=today_.isoformat(),
        now=f"{_now_local():%H:%M}",
        calendar=_local_calendar(today_),
        example_from=jan.isoformat(),
        example_back=(jan + timedelta(days=3)).isoformat(),
    )
    return LocalCall(
        system, request, _LOCAL_EXTRACT_MAX_TOKENS, lambda text: _accept_local_route(text, request)
    )


def _local_calendar(today_: date, days: int = 14) -> str:
    """'Sat 2026-12-05 (today)', 'Sun 2026-12-06 (tomorrow)', … one line per day."""
    names = {0: " (today)", 1: " (tomorrow)"}
    return "\n".join(
        f"{d:%a} {d.isoformat()}{names.get(k, '')}"
        for k, d in ((k, today_ + timedelta(days=k)) for k in range(days + 1))
    )


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_WORD = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\b", re.IGNORECASE)
_DEVANAGARI = "\u0900-\u097f"
_TOMORROW = re.compile(rf"\b(tomorrow|kal|kl)\b|(?<![{_DEVANAGARI}])कल(?![{_DEVANAGARI}])", re.IGNORECASE)
_TODAY = re.compile(rf"\b(today|aaj)\b|(?<![{_DEVANAGARI}])आज(?![{_DEVANAGARI}])", re.IGNORECASE)


# Time-of-day words → the hour (IST) that part of the day ends.
_DAY_PART_END = {
    "morning": 12, "subah": 12, "afternoon": 17, "dopahar": 17, "dophar": 17,
    "evening": 21, "shaam": 21, "sham": 21, "night": 24, "tonight": 24, "raat": 24,
}  # fmt: skip
_DAY_PART = re.compile(r"\b(" + "|".join(_DAY_PART_END) + r")\b", re.IGNORECASE)


def _now_local() -> datetime:
    return datetime.now(trip.TZ)


def _check_local_day(depart: date, request: str) -> None:
    """The local model miscounts weekdays ("next monday" → a Tuesday): its date_from
    must fit the day words in the request, else Claude answers instead.

    Today's weekday: "next saturday" is today + 7; "saturday evening" is today while
    the evening hasn't passed; otherwise today + 7."""
    today_ = trip.today()
    days = {_WEEKDAYS.index(m.lower()) for m in _WEEKDAY_WORD.findall(request or "")}
    if days == {today_.weekday()}:
        named = _WEEKDAYS[today_.weekday()]
        part = _DAY_PART.search(request or "")
        still_ahead = part and _now_local().hour < _DAY_PART_END[part.group(1).lower()]
        nxt = re.search(rf"\bnext\s+{named}\b", request or "", re.IGNORECASE)
        if depart != (today_ if still_ahead and not nxt else today_ + timedelta(days=7)):
            raise local_llm.LocalError("date_weekday_mismatch", depart.isoformat())
    if (
        (days and depart.weekday() not in days)
        or (_TOMORROW.search(request or "") and depart != today_ + timedelta(days=1))
        or (_TODAY.search(request or "") and depart != today_)
    ):
        raise local_llm.LocalError("date_weekday_mismatch", depart.isoformat())


def _real_date(value, field: str) -> date:
    if not (isinstance(value, str) and _DATE.match(value)):
        raise local_llm.LocalError(f"bad_{field}")
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise local_llm.LocalError(f"bad_{field}") from e


def _accept_local_route(text: str, request: str) -> dict:
    """The local extract, checked in Python, in the shape of _ROUTE_SCHEMA. Anything
    missing, unsure or inconsistent raises LocalError: Claude then answers instead
    (also for requests that really lack a field: Claude writes the need_info)."""
    match = re.search(r"\{.*\}", text, re.S)
    try:
        raw = json.loads(match.group(0)) if match else None
    except json.JSONDecodeError:
        raw = None
    if not isinstance(raw, dict):
        raise local_llm.LocalError("invalid_json")
    out = {}
    for side in ("origin", "destination"):
        code, city = raw.get(side), raw.get(f"{side}_city")
        if not (isinstance(code, str) and _IATA.match(code.strip().upper())):
            raise local_llm.LocalError(f"no_{side}_code")
        code = code.strip().upper()
        if not (isinstance(city, str) and city.strip()):
            raise local_llm.LocalError(f"no_{side}_city")
        # The airport-code check the LetsFG results get (_code_is_right), before the
        # search: a code that is not one of a listed city's airports is not accepted.
        # Cities not listed in city_names are checked after the search (_wrong_airports).
        if city_names.airports(city) and not _code_is_right(code, city, request):
            raise local_llm.LocalError("airport_code")
        out[side], out[f"{side}_city"] = code, city.strip()
    if out["origin"] == out["destination"]:
        raise local_llm.LocalError("same_airport")
    depart = _real_date(raw.get("date_from"), "date_from")
    if depart < trip.today():
        raise local_llm.LocalError("past_date")
    _check_local_day(depart, request)
    back = raw.get("return_from")
    if back is not None and _real_date(back, "return_from") < depart:
        raise local_llm.LocalError("return_before_departure")
    trip_type = raw.get("trip_type") or (trip.ROUND_TRIP if back else trip.ONE_WAY)
    if trip_type not in trip.BOOKABLE or (trip_type == trip.ONE_WAY and back):
        raise local_llm.LocalError("trip_type")
    pref = raw.get("return_time_pref") or "any"
    flex = raw.get("flex_days") or 0
    passengers = raw.get("passengers") or 1
    if pref not in trip.TIME_PREFS:
        raise local_llm.LocalError("return_time_pref")
    if isinstance(flex, bool) or flex not in trip.FLEX_DAYS:
        raise local_llm.LocalError("flex_days")
    if not (isinstance(passengers, int) and not isinstance(passengers, bool) and 1 <= passengers <= 9):
        raise local_llm.LocalError("passengers")
    return {
        **out,
        "date_from": depart.isoformat(),
        "return_from": back,
        "trip_type": trip_type,
        "return_time_pref": pref,
        "flex_days": flex,
        "passengers": passengers,
        "status": "ok",
        "message": "",
    }


def _calendar(today_: date, days: int = 14) -> str:
    return ", ".join(
        f"{d:%a} {d.isoformat()}" for d in (today_ + timedelta(days=k) for k in range(1, days + 1))
    )


def extract_trip(
    request: str, model: str, booking_id: int | None, wrong: list | None = None, overrides: dict | None = None
) -> dict:
    """_extract_route, then apply_trip."""
    return apply_trip(_extract_route(request, model, booking_id, wrong=wrong), request, overrides)


_NULLABLE_STR = {"type": ["string", "null"]}
_ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "origin": {"type": "string"},
        "destination": {"type": "string"},
        "origin_city": {"type": "string"},
        "destination_city": {"type": "string"},
        "date_from": {"type": "string"},
        "return_from": _NULLABLE_STR,
        "trip_type": {"type": "string", "enum": list(trip.BOOKABLE)},
        "return_time_pref": {"type": "string", "enum": list(trip.TIME_PREFS)},
        "flex_days": {"type": "integer", "enum": list(trip.FLEX_DAYS)},
        "passengers": {"type": "integer"},
        "status": {"type": "string", "enum": ["ok", "need_info"]},
        "message": {"type": "string"},
    },
    "required": [
        "origin",
        "destination",
        "origin_city",
        "destination_city",
        "date_from",
        "return_from",
        "trip_type",
        "return_time_pref",
        "flex_days",
        "passengers",
        "status",
        "message",
    ],
    "additionalProperties": False,
}


def _relative_departure(ex: dict, request: str) -> dict:
    """ "Tomorrow", "next Monday", "kal": the departure worked out in Python wins over
    the model's. It also fills a date the model missed, when the route is complete."""
    when = trip.parse_depart(request, trip.today())
    if when is None or ex.get("date_from") == when.isoformat():
        return ex
    if ex.get("status") == "need_info":
        if not (_IATA.match(str(ex.get("origin") or "")) and _IATA.match(str(ex.get("destination") or ""))):
            return ex
        ex = {**ex, "status": "ok", "message": ""}
    log.info("departure from the text: %s (model: %s)", when, ex.get("date_from") or "-")
    return {**ex, "date_from": when.isoformat()}


def apply_trip(ex: dict, request: str, overrides: dict | None = None) -> dict:
    """Settle the trip: the model's reading, then return phrases worked out in
    Python (trip.parse_hints: they win on dates), then fields the traveller set
    in a form or with a button (`overrides`: they win over everything).

    Adds ex["trip"] (Trip.to_json()) and keeps ex["return_from"] in step, or sets
    status need_info with ex["need_return"] = True when a round trip's return
    day can't be told (Slack then offers One-way / +2d / +3d / Pick date)."""
    ex = _relative_departure(ex, request)
    if ex.get("status") == "need_info" or not _DATE.match(str(ex.get("date_from") or "")):
        return ex
    raw = {
        "depart_date": ex["date_from"],
        "trip_type": ex.get("trip_type") or None,
        "return_date": ex.get("return_from"),
        "return_time_pref": ex.get("return_time_pref") or "any",
        "flex_days": ex.get("flex_days") or 0,
    }
    # "Back in 3 days" counts from the departure actually searched (the page's, if set).
    depart_for_hints = (overrides or {}).get("depart_date") or ex["date_from"]
    try:
        hints = trip.parse_hints(request, date.fromisoformat(str(depart_for_hints)))
    except ValueError:
        hints = trip.parse_hints(request, date.fromisoformat(ex["date_from"]))
    raw |= {k: v for k, v in hints.items() if k in raw}
    if hints.get("trip_type") == trip.ONE_WAY:
        raw["return_date"] = None
    if hints.get("ambiguous"):
        raw["return_date"] = None
    overridden = []
    for k, v in (overrides or {}).items():
        if k in raw and v not in (None, "") and raw.get(k) != v:
            overridden.append(k)
            raw[k] = v
    if (overrides or {}).get("trip_type") == trip.ONE_WAY:
        raw["return_date"] = None
    if (overrides or {}).get("return_in_days") not in (None, ""):
        raw["return_date"] = None
        raw["return_in_days"] = overrides["return_in_days"]
        overridden.append("return_date")
    out = {**ex, "overridden": sorted(set(overridden))}
    if raw["trip_type"] == trip.ROUND_TRIP and not raw.get("return_date") and "return_in_days" not in raw:
        return {
            **out,
            "status": "need_info",
            "need_return": True,
            "message": hints.get("reason") or "Round trip: when do you want to come back?",
        }
    try:
        t = trip.from_json(raw)
    except trip.TripError as e:
        return {
            **out,
            "status": "need_info",
            "need_return": raw["trip_type"] == trip.ROUND_TRIP,
            "message": str(e),
        }
    tj = t.to_json()
    # A departure set in the page's options is the one searched, too.
    return {**out, "trip": tj, "date_from": tj["depart_date"], "return_from": tj["return_date"]}


def _passengers(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 1
    return n if 1 <= n <= 9 else 1


def _route_error(ex: dict) -> dict | None:
    ret = ex["return_from"]
    if ex.get("status") == "need_info" or not (
        _IATA.match(ex["origin"])
        and _IATA.match(ex["destination"])
        and _DATE.match(ex["date_from"])
        and (ret is None or _DATE.match(str(ret)))
    ):
        return {
            "status": "need_info",
            "message": ex.get("message") or "Couldn't work out origin, destination and date.",
            "extracted": {k: ex.get(k) for k in ("origin", "destination", "date_from", "return_from")},
            **({"need_return": True} if ex.get("need_return") else {}),
        }
    return None


def _search(ex: dict) -> dict:
    timing.mark("supplier_search_started")
    out = supplier_compat.search_flights(
        ex["origin"], ex["destination"], ex["date_from"], return_from=ex["return_from"]
    )
    timing.mark("all_results")
    if (t := timing.current()) and out.get("status") == "ok":
        t.offers_found = len(out.get("offers") or [])
    return out


def _code_is_right(code: str, meant_city: str, request: str) -> bool:
    """Codes first: the traveller typed this code, or it is a known airport of
    the city the model named (any spelling: Bangalore and Bengaluru are BLR)."""
    if request and re.search(rf"\b{re.escape(code)}\b", request, re.IGNORECASE):
        return True
    return code in city_names.airports(meant_city)


def _wrong_airports(ex: dict, search: dict, request: str = "") -> list[dict]:
    """Codes that are not an airport of the city the model meant.

    Codes are compared first (_code_is_right). Otherwise the code's city in
    LetsFG's results must match the model's city, where old and new names are
    the same city (city_names.ALIASES) and matching is loose ("Delhi" fits
    "New Delhi"). Checked only where both sides name a city; an empty city
    never counts as a mismatch."""
    if search.get("status") != "ok":
        return []
    seen: dict[str, set] = {}
    for o in search.get("offers") or []:
        if not isinstance(o, dict):
            continue
        for seg in flight_scope.segments(o):
            for side in ("origin", "destination"):
                code = str(seg.get(side) or "").upper()
                city = str(seg.get(f"{side}_city") or "").strip()
                if code and city:
                    seen.setdefault(code, set()).add(city)
    wrong = []
    for side in ("origin", "destination"):
        code, meant = ex[side], str(ex.get(f"{side}_city") or "").strip()
        cities = seen.get(code)
        if not meant or not cities or _code_is_right(code, meant, request):
            continue
        if not any(city_names.same_city(meant, c) for c in cities if city_names.city_key(c)):
            wrong.append({"side": side, "code": code, "model_city": meant, "letsfg_city": sorted(cities)[0]})
    return wrong


def _mismatch_message(wrong: list[dict]) -> str:
    parts = [f"{w['code']} is {w['letsfg_city']}, not {w['model_city']}" for w in wrong]
    return (
        f"I couldn't find the right airport code ({'; '.join(parts)}). "
        "Reply with the airport codes, e.g. `DEL to GYD 29 Nov`."
    )


def _choose_one(request: str, offers: list[dict], booking_id: int | None, *, leg: str = "") -> dict:
    """Sonnet picks one of `offers` by BOOKING_RULE; Python checks the id is real.
    Returns {"status": "picked", "chosen", "choice", "model", "shown"} or an outcome.

    booking_rule decides first, in Python; the models only see what it leaves open."""
    rule = booking_rule.pick_offer(request, offers, leg=leg)
    ruled = next((o for o in offers if rule.offer_id and str(o["id"]) == rule.offer_id), None)
    if ruled is not None:
        _record_rule(booking_id, None)
        choice = {
            "status": "picked",
            "offer_id": rule.offer_id,
            "summary": _offer_summary(ruled),
            "message": rule.message,
        }
        return {
            "model": _RULE_MODEL,
            "shown": len(offers),
            "status": "picked",
            "chosen": ruled,
            "choice": choice,
        }
    shortlist = _pick_shortlist(offers)
    if rule.reason == "no_match" or not shortlist:  # nothing for a model to choose from
        by_rule = rule.reason == "no_match"
        _record_rule(booking_id, "rule_no_match", None if by_rule else rule.reason)
        log.info(
            "pick no_match without a model: request=%r window=%s offers=%d reason=%s",
            request, rule.window if by_rule else "not read", len(offers), rule.reason,
        )  # fmt: skip
        message = (
            rule.message
            if by_rule
            else "No nonstop or one-stop flight in the search results."
            if offers
            else "The search found no flights."
        )
        return {"model": _RULE_MODEL, "shown": len(shortlist), "status": "no_match", "message": message}
    _record_rule(booking_id, rule.reason)
    model = pick_model_for("pick", request, booking_id=booking_id)
    what = {
        "": "",
        "outbound": "\nThese are one-way flights for the OUTBOUND leg of a round trip only.",
        "return": "\nThese are one-way flights for the RETURN leg of a round trip only.",
    }[leg]
    choose_system = f"""Choose ONE offer for the request using this rule: {config.BOOKING_RULE}{what}
Reply with the JSON object only — no reasoning or other text before or after it.
Final JSON keys:
status: "picked" or "no_match"
offer_id: the chosen offer's "id", copied exactly
message: reason in under 20 words"""
    lines, round_trip, ids = _local_offer_lines(shortlist, _PICK_MAX_NONSTOP + _PICK_MAX_ONE_STOP)
    shown = len(ids)
    prompt = (
        f"Request: {request}\nOffers, one per line, cheapest first "
        f"({_offer_columns(round_trip)}; times local, prices totals):\n" + "\n".join(lines)
    )
    local = _local_pick_call(request, offers, what) if _local_on("pick") else None
    choice = _plain_json(model, choose_system, prompt, task_kind="pick", booking_id=booking_id, local=local)
    if "_local_shown" in choice:  # the local model answered
        model, shown = config.LOCAL_LLM_MODEL, choice.pop("_local_shown")
    out = {"model": model, "shown": shown}
    if choice.get("status") == "failed":
        return {
            **out,
            "status": "failed",
            "message": choice.get("message") or "Couldn't read Claude's choice.",
        }
    if choice.get("status") != "picked":
        return {**out, "status": "no_match", "message": choice.get("message") or "No offer matched the rule."}
    chosen = next((o for o in offers if str(o["id"]) == str(choice.get("offer_id"))), None)
    if chosen is None:
        return {
            **out,
            "status": "failed",
            "message": "Model chose an offer that is not in the search results.",
        }
    choice["summary"] = _offer_summary(chosen)  # never the model's: it doesn't see flight numbers
    return {**out, "status": "picked", "chosen": chosen, "choice": choice}


_RULE_MODEL = "booking_rule"  # ai_usage.model and the pick's "model" when Python picked


def _record_rule(booking_id: int | None, fallback_reason: str | None, detail: str | None = None) -> None:
    """One ai_usage row per rule check: provider 'rule', no tokens, cost 0;
    fallback_reason says why the models were asked (uncertain: …), or rule_no_match
    when no model was asked and the answer is no match (detail: the rule's reason
    when the shortlist was empty)."""
    try:
        db.record_ai_usage(
            booking_id=booking_id,
            provider="rule",
            model=_RULE_MODEL,
            task_kind="pick",
            duration_ms=0,
            fallback_reason=fallback_reason,
            fallback_detail=detail,
        )
    except Exception as e:  # noqa: BLE001 — never let logging kill the task
        log.warning("ai_usage insert failed: %s", e)


# The local model's pick prompt (LOCAL_LLM_*). Kept apart from the Claude prompt above.
_LOCAL_PICK_SYSTEM = """/no_think
Choose ONE flight offer for the request using this rule: {rule}{what}
Each line below is one offer: {columns}
Times are local. Prices are totals.
Output ONLY the chosen offer's id, copied exactly, or NONE if no offer fits. No other text."""

_LOCAL_PICK_MAX_TOKENS = 80
_LOCAL_PICK_MAX_OFFERS = 120  # cheapest first; keeps the prompt to a few thousand tokens
_PICK_MAX_NONSTOP = 30  # the Anthropic pick, same line format: the cheapest 30 nonstop
_PICK_MAX_ONE_STOP = 15  # and the cheapest 15 one-stop offers


def _pick_shortlist(offers: list[dict]) -> list[dict]:
    """The offers the Anthropic pick sees: cheapest nonstop and one-stop, so a nonstop
    the rule wants isn't crowded out by cheaper connections. Stops: the most on any leg."""
    ranked = sorted(offers, key=lambda o: (_offer_price(o) is None, _offer_price(o) or 0.0))
    groups: dict[int, list[dict]] = {0: [], 1: []}
    for o in ranked:
        c = _compact_offer(o)
        stops = max((leg.get("stops", 0) for leg in (c.get("outbound"), c.get("return")) if leg), default=0)
        if stops in groups:
            groups[stops].append(o)
    return groups[0][:_PICK_MAX_NONSTOP] + groups[1][:_PICK_MAX_ONE_STOP]


def _local_leg_cells(leg: dict | None) -> list[str]:
    leg = leg or {}
    return [
        str(leg.get("depart") or "").replace("T", " "),
        str(leg.get("arrive") or "").replace("T", " "),
        str(leg.get("stops", "")),
        str(leg.get("duration_min") or ""),
    ]


def _local_offer_lines(
    offers: list[dict], limit: int = _LOCAL_PICK_MAX_OFFERS
) -> tuple[list[str], bool, list[str]]:
    """One line per offer, cheapest first: id|airline|dep|arr|stops|duration_min|price
    currency, then the return leg's dep|arr|stops|duration_min for a round trip.
    Returns (lines, round_trip, ids shown)."""
    ranked = sorted(offers, key=lambda o: (_offer_price(o) is None, _offer_price(o) or 0.0))
    compact = [_compact_offer(o) for o in ranked[:limit]]
    round_trip = any(c.get("return") for c in compact)
    lines = []
    for c in compact:
        price = c.get("price")
        cells = [
            str(c.get("id")),
            str(c.get("airline") or ""),
            *_local_leg_cells(c.get("outbound")),
            f"{price:.0f} {c.get('currency') or ''}".strip() if price is not None else "",
        ]
        if round_trip:
            cells += _local_leg_cells(c.get("return"))
        lines.append("|".join(x.replace("|", "/") for x in cells))
    return lines, round_trip, [str(c.get("id")) for c in compact]


def _offer_columns(round_trip: bool) -> str:
    return "id|airline|depart|arrive|stops|duration_min|price" + (
        "|return_depart|return_arrive|return_stops|return_duration_min" if round_trip else ""
    )


def _local_pick_call(request: str, offers: list[dict], what: str) -> LocalCall:
    lines, round_trip, ids = _local_offer_lines(offers)
    system = _LOCAL_PICK_SYSTEM.format(
        rule=config.BOOKING_RULE, what=what, columns=_offer_columns(round_trip)
    )
    prompt = f"Request: {request}\nOffers:\n" + "\n".join(lines)
    by_id = {str(o.get("id")): o for o in offers}
    return LocalCall(
        system,
        prompt,
        _LOCAL_PICK_MAX_TOKENS,
        lambda text: _accept_local_pick(text, {i: by_id[i] for i in ids if i in by_id}),
    )


def _accept_local_pick(text: str, shown: dict[str, dict]) -> dict:
    """The local pick in the shape of the Claude pick JSON. The id must be one of the
    offers shown (as _choose_one checks). NONE also falls back: Claude decides a no_match."""
    answer = text.strip().strip("`\"' ").splitlines()[0].strip().strip("`\"' ") if text.strip() else ""
    if not answer:
        raise local_llm.LocalError("empty")
    if answer.upper() == "NONE":
        raise local_llm.LocalError("none")
    if answer not in shown:
        raise local_llm.LocalError("unknown_offer_id")
    return {
        "status": "picked",
        "offer_id": answer,
        "summary": _offer_summary(shown[answer]),
        "message": "Matches the booking rule.",
        "_local_shown": len(shown),
    }


def _summary_leg(leg: dict) -> str:
    """'24 Nov 06:05 DEL → 08:25 BOM · nonstop' from a _leg() dict."""

    def when(text: str, fmt: str) -> tuple[str, str]:
        code, _, ts = str(text or "").partition(" ")
        try:
            return code, f"{datetime.fromisoformat(ts):{fmt}}"
        except ValueError:
            return code, ts

    o, dep = when(leg.get("depart"), "%d %b %H:%M")
    d, arr = when(leg.get("arrive"), "%H:%M")
    stops = leg.get("stops") or 0
    return f"{dep} {o} → {arr} {d} · " + ("nonstop" if not stops else f"{stops} stop{'s' * (stops > 1)}")


def _offer_summary(offer: dict) -> str:
    """The one-line summary the Claude pick writes, made in Python for a local pick:
    'IndiGo 6E 6218 · 24 Nov 06:05 DEL → 08:25 BOM · nonstop'."""
    c = _compact_offer(offer)
    out = c.get("outbound")
    if not out:
        return str(offer.get("id"))
    head = " ".join(x for x in (c.get("airline"), ", ".join(out.get("flights") or [])) if x)
    text = f"{head} · {_summary_leg(out)}" if head else _summary_leg(out)
    if ret := c.get("return"):
        text += f" · back {_summary_leg(ret)}"
    return text


def _pick_record(chosen: dict, choice: dict, search_id: str, currency: str, origin: str, dest: str) -> dict:
    """What a booking needs about one picked offer."""
    dep = str(flight_scope.depart_at(chosen) or "")[:10] or None
    return {
        "summary": choice.get("summary") or str(chosen["id"]),
        "price": _offer_price(chosen),
        "currency": chosen.get("currency") or currency,
        "search_id": search_id,
        "offer_id": chosen["id"],
        # Route + flight facts: domestic India decides which passenger details
        # are needed; the rest lets us re-price, find alternatives and learn
        # which airlines/fares ask for passport details.
        **flight_scope.offer_details(chosen),
        "origin": origin,
        "destination": dest,
        "depart_date": dep,
        "last_flight_date": flight_scope.last_flight_date(chosen) or dep,
        "offer_link": chosen.get("booking_url"),
        "message": choice.get("message", ""),
        # The raw offer, for the travel policy check at Confirm (policy/picks.py).
        "policy_offer": chosen,
    }


def _bookable(offers) -> list[dict]:
    out = [o for o in offers or [] if isinstance(o, dict) and o.get("id")]
    if config.MAX_PRICE:
        out = [o for o in out if (p := _offer_price(o)) is not None and p <= config.MAX_PRICE]
    return out


def _start_split_searches(pool: ThreadPoolExecutor, ex: dict) -> dict | None:
    """Round trip: the one-way searches for both legs (± flex days), started now so
    they run beside the combined search. None when split fares are off."""
    t = ex.get("trip") or {}
    if t.get("trip_type") != trip.ROUND_TRIP or not config.SPLIT_SEARCH or fare_choice.allowance_low():
        return None
    flex = int(t.get("flex_days") or 0)
    dep, ret = date.fromisoformat(t["depart_date"]), date.fromisoformat(t["return_date"])

    def one_way(o, d, day):
        return pool.submit(supplier_compat.search_flights, o, d, day.isoformat())

    return {
        "outbound": [one_way(ex["origin"], ex["destination"], d) for d in trip.flex_dates(dep, flex)],
        "return": [
            one_way(ex["destination"], ex["origin"], d)
            for d in trip.flex_dates(ret, flex, today_=dep)  # never before the outbound day
        ],
    }


def _leg_offers(futures: list) -> list[dict]:
    """Bookable one-way offers from several date searches, each tagged with its search_id."""
    offers = []
    for f in futures:
        try:
            res = f.result()
        except Exception as e:  # noqa: BLE001 — one failed date search just drops out
            log.warning("split search failed: %s", type(e).__name__)
            continue
        fare_choice.note_search(res)
        if res.get("status") != "ok":
            continue
        offers += [{**o, "_search_id": res["search_id"]} for o in _bookable(res.get("offers"))]
    return offers


def _split_picks(request, split, ex, booking_id, pool) -> tuple[dict | None, dict | None, list]:
    """Pick the outbound and the return one-way, in parallel. (out, ret, notes)."""
    pref = (ex.get("trip") or {}).get("return_time_pref", "any")
    out_offers = _leg_offers(split["outbound"])
    ret_offers = fare_choice.filter_time(_leg_offers(split["return"]), pref, "outbound")
    if not (out_offers and ret_offers):
        return None, None, ["no one-way pair found"]
    jobs = {
        "outbound": pool.submit(_choose_one, request, out_offers, booking_id, leg="outbound"),
        "return": pool.submit(_choose_one, request, ret_offers, booking_id, leg="return"),
    }
    picks = {}
    for leg, job in jobs.items():
        res = job.result()
        if res["status"] != "picked":
            return None, None, [f"{leg}: {res.get('message')}"]
        chosen = res["chosen"]
        o, d = (ex["origin"], ex["destination"]) if leg == "outbound" else (ex["destination"], ex["origin"])
        picks[leg] = {
            **_pick_record(chosen, res["choice"], chosen["_search_id"], config.CURRENCY, o, d),
            "leg": leg,
            "model": res["model"],
        }
    return picks["outbound"], picks["return"], []


def _pick_rest(
    request: str, traveller: dict, booking_id: int | None, on_offers=None, trip_overrides: dict | None = None
) -> dict:
    """REST backend: Haiku extracts the route, Python searches, Sonnet chooses,
    Python validates the choice. IDs come from the REST search so they can be
    booked via REST /flights/book.

    Round trip: the combined fare and the two one-way legs are searched at once;
    fare_choice decides which to book (the combined fare unless the split saves
    SPLIT_MIN_SAVINGS)."""
    base = {"provider": _PROVIDER, "backend": "rest"}
    ex = extract_trip(request, config.CLAUDE_HAIKU_MODEL, booking_id, overrides=trip_overrides)
    route_err = _route_error(ex)
    if route_err:
        return {**base, **route_err, "trip": ex.get("trip")}
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="rt-search") as pool:
        split = _start_split_searches(pool, ex)
        search = _search(ex)
        wrong = _wrong_airports(ex, search, request)
        if wrong:
            # The model's code is an airport somewhere else (seen: Baku → GNY,
            # Şanlıurfa). Ask Sonnet once, saying which code was wrong.
            log.warning("extract: airport code mismatch %s; retrying with Sonnet", wrong)
            split = None  # searched with the wrong code: combined fare only this time
            ex = extract_trip(
                request, config.CLAUDE_SONNET_MODEL, booking_id, wrong=wrong, overrides=trip_overrides
            )
            route_err = _route_error(ex)
            if route_err:
                return {**base, **route_err, "trip": ex.get("trip")}
            search = _search(ex)
            wrong = _wrong_airports(ex, search, request)
        return _pick_from(request, ex, search, wrong, split, base, booking_id, on_offers, pool)


def _pick_from(request, ex, search, wrong, split, base, booking_id, on_offers, pool) -> dict:
    origin, dest, dep, ret = ex["origin"], ex["destination"], ex["date_from"], ex["return_from"]
    t = ex.get("trip") or {}
    # Every outcome from here on records what was searched.
    base = {
        **base,
        "origin": origin,
        "destination": dest,
        "depart_date": dep,
        "return_from": ret,
        "trip": t,
        "overridden": ex.get("overridden") or [],
        # Asked for, not booked: search and booking are for one traveller.
        "passengers_requested": ex["passengers"],
    }
    if wrong:
        return {**base, "status": "need_info", "message": _mismatch_message(wrong)}

    fare_choice.note_search(search)
    if search["status"] != "ok":
        return {**base, **search}
    route = f"{origin} → {dest} on {dep}" + (f", back {ret}" if ret else "")
    all_offers = [o for o in search["offers"] if isinstance(o, dict) and o.get("id")]
    if not all_offers:
        return {
            **base,
            "status": "no_match",
            "message": f"LetsFG found no flights for {route}. If those airport codes "
            "look wrong, try again with codes, e.g. `/traveldesk DEL to BOM 22 Nov`.",
        }
    offers = _bookable(all_offers)
    if not offers:
        cheapest = min((p for o in all_offers if (p := _offer_price(o)) is not None), default=None)
        cheapest_txt = f" Cheapest found: {cheapest:.0f} {search['currency']}." if cheapest else ""
        return {
            **base,
            "status": "no_match",
            "message": f"All {len(all_offers)} flights for {route} are above MAX_PRICE "
            f"({config.MAX_PRICE:.0f} {config.CURRENCY}).{cheapest_txt}",
        }
    notes = []
    pref = t.get("return_time_pref", "any")
    if ret and pref != "any":
        timed = fare_choice.filter_time(offers, pref, "inbound")
        if timed:
            offers = timed
        else:
            notes.append(f"No return flight in the {pref}; any time shown.")

    if on_offers:
        # Show the offers before the AI pick (Slack posts a top 5); never let that stop the pick.
        try:
            on_offers(
                offers,
                {
                    "origin": origin,
                    "destination": dest,
                    "depart_date": dep,
                    "return_from": ret,
                    # For the travel policy's in-policy pick (policy/slack_pick.py).
                    "search_id": search["search_id"],
                    "currency": search.get("currency") or config.CURRENCY,
                    "passengers": ex.get("passengers"),
                    "trip": ex.get("trip") or {},
                },
            )
        except Exception as e:  # noqa: BLE001
            log.warning("on_offers callback failed: %s", type(e).__name__)
    split_job = pool.submit(_split_picks, request, split, ex, booking_id, pool) if split else None
    res = _choose_one(request, offers, booking_id)
    timing.mark("ai_rank_summary_done")
    base = {**base, "offers_found": len(offers), "offers_shown": res["shown"], "model": res["model"]}
    rt_pick = None
    if res["status"] == "picked":
        rt_pick = {
            **_pick_record(
                res["chosen"], res["choice"], search["search_id"], search["currency"], origin, dest
            ),
            "depart_date": dep,
            "return_from": ret,
            "last_flight_date": flight_scope.last_flight_date(res["chosen"]) or ret or dep,
        }
    out_pick = ret_pick = None
    if split_job:
        out_pick, ret_pick, why = split_job.result()
        notes += why
    if not ret:
        if rt_pick is None:
            return {**base, "status": res["status"], "message": res["message"]}
        return {
            **base,
            **rt_pick,
            "status": "picked",
            "message": " ".join([rt_pick["message"], *notes]).strip(),
        }

    currency = (rt_pick or out_pick or {}).get("currency") or search["currency"]
    choice = fare_choice.choose(res.get("chosen"), out_pick, ret_pick, currency)
    base = {**base, "fare_choice": choice.to_json()}
    if choice.winner == fare_choice.SPLIT and out_pick and ret_pick:
        return {
            **base,
            "status": "picked",
            "fare_kind": fare_choice.SPLIT,
            # The outbound ticket is booked first; legs[1] (the return) only after it is issued.
            "legs": [out_pick, ret_pick],
            "summary": f"{out_pick['summary']}\n{ret_pick['summary']}",
            "price": out_pick["price"] + ret_pick["price"],
            "currency": currency,
            "domestic": bool(out_pick.get("domestic")) and bool(ret_pick.get("domestic")),
            "depart_date": dep,
            "last_flight_date": ret_pick.get("last_flight_date") or ret,
            "message": " ".join(["Two one-way tickets: cheaper than the round-trip fare.", *notes]).strip(),
        }
    if rt_pick is None:
        return {**base, "status": res["status"], "message": res["message"]}
    return {
        **base,
        **rt_pick,
        "status": "picked",
        "fare_kind": fare_choice.ROUND_TRIP,
        "message": " ".join([rt_pick["message"], *notes]).strip(),
    }


def pick(
    request: str,
    traveller: dict,
    booking_id: int | None = None,
    on_offers=None,
    trip_overrides: dict | None = None,
) -> dict:
    """Search and pick only. Never books, regardless of DRY_RUN.

    on_offers(offers, route): called once with the bookable offers, before the AI pick.
    trip_overrides: trip fields set by a form or a button; they win over the text."""
    return _pick_rest(request, traveller, booking_id, on_offers=on_offers, trip_overrides=trip_overrides)


def confirm(picked: dict, traveller: dict, booking_id: int | None = None) -> dict:
    """Book the already-picked offer. No-op in DRY_RUN.

    Booking is deterministic Python: we call LetsFG's REST `book` endpoint
    directly with the real passenger payload instead of delegating to an
    LLM. Payment-affecting work never touches a model, even Sonnet.

    Idempotency: if the DB row for this booking already carries a
    `booking_ref`, we return the existing record untouched. Otherwise we
    atomically transition `confirmed → booking_started` before issuing the
    booking call, so a Slack retry or process restart cannot double-book.
    """
    if config.DRY_RUN:
        return {**picked, "status": "picked", "message": "DRY_RUN is on: not booking.", "provider": _PROVIDER}

    search_id = picked.get("search_id")
    offer_id = picked.get("offer_id")
    if not (search_id and offer_id):
        return {
            "status": "failed",
            "message": "Missing search_id/offer_id from the pick step.",
            "provider": _PROVIDER,
        }

    err = letsfg_booking.validate_traveller(traveller)
    if err:
        return {**picked, "status": "need_info", "message": err, "provider": _PROVIDER}

    # Idempotency guard — never call book_flight twice for the same row.
    if booking_id is not None:
        existing = db.get(booking_id) or {}
        if existing.get("booking_ref"):
            return {
                **picked,
                "status": existing.get("status") or "awaiting_approval",
                "booking_ref": existing["booking_ref"],
                "message": "booking already issued; skipping duplicate book_flight call",
                "provider": _PROVIDER,
            }
        # confirmed → booking_started atomically. If the row isn't in
        # 'confirmed' any more, someone else is handling it.
        if not db.claim_booking_start(booking_id):
            latest = db.get(booking_id) or {}
            return {
                **picked,
                "status": latest.get("status") or "failed",
                "booking_ref": latest.get("booking_ref"),
                "message": "another handler is already booking this row",
                "provider": _PROVIDER,
            }

    out = letsfg_booking.book(picked, traveller, booking_id)
    merged = {**picked, **out, "provider": _PROVIDER, "model": config.CLAUDE_SONNET_MODEL}
    return merged


def booking_status(booking_ref: str, booking_id: int | None = None) -> dict:
    """Deterministic status poll on the backend that made the booking. No LLM call."""
    out = letsfg_booking.status(booking_ref, booking_id)
    out["provider"] = _PROVIDER
    return out


def book(request: str, traveller: dict, booking_id: int | None = None) -> dict:
    """Legacy convenience: pick then confirm. Kept for provider parity."""
    picked = pick(request, traveller, booking_id=booking_id)
    if picked.get("status") != "picked":
        return picked
    return confirm(picked, traveller, booking_id=booking_id)
