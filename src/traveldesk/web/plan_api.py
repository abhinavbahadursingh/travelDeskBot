"""/api/plan: the trip planner's HTTP API (traveldesk.plan.service does the work).

  POST /api/plan/understand         {text, package_slug?} → 200 {heard, said, facts}: what the request says, read
                                    the same way as planning, but nothing is searched. The page shows
                                    it to confirm, asks only what's missing, then POSTs /api/plan.
  POST /api/plan                    {text, tripId?, package_slug?}  → 202 {tripId}; with tripId it
                                    is a refine. package_slug: start from that package (traveldesk/
                                    packages.py): its request and settings are merged with the text,
                                    the traveller's words winning; the text may then be empty.
  GET  /api/plan/<id>               the plan (shape.Plan) with booking progress, for reloads and links
  GET  /api/plan/<id>/stream        SSE: understood, flights, stays, destination, question, plan,
                                    error (then hold, price_drop, booking with ?follow=1).
                                    ?after=<event id> resumes; the Last-Event-ID header does too.
  POST /api/plan/<id>/answer        {answer}                  → 202, resumes after a question
  POST /api/plan/<id>/refine        {text} | {flightId} | {keep: true}
                                    text: re-runs only the parts it changes; flightId: switch to an
                                    alternative or the cheaper fare the watch found; keep: dismiss it
  POST /api/plan/<id>/hold          → {heldUntil, watching, message, plan}
  POST /api/plan/<id>/lock          → {plan, message}: final; re-checks the fare, plan.cart is set
  POST /api/plan/<id>/unlock        → {plan, message}: changes allowed again, the cart goes away
  POST /api/plan/<id>/cart          {item: "stay", included} → {plan, message}
  POST /api/plan/<id>/book          {details?, policy_reason?} → {booking}: checks out the cart of a locked plan;
                                    409 `needs` = passenger form, as /api/book

Calls act as the signed-in traveller (X-User-Session), like /api/book. Anyone
signed in may read a plan (shared links); only its owner may change or book it.
TODO(security): GET /api/plan/<id> lets any signed-in traveller read any plan whose id they
have. That is acceptable only while every account is a trusted travellers.json person; lock it
down to the owner (+ saved-trip members, traveldesk/trips) before any other kind of account
can sign in. Sharing with companions goes through saved trips (/api/trips, share links).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

from traveldesk.plan import service, store

STREAM = re.compile(r"^/api/plan/([\w-]+)/stream$")
_ONE = re.compile(r"^/api/plan/([\w-]+)$")
_ACTION = re.compile(r"^/api/plan/([\w-]+)/(answer|refine|hold|lock|unlock|cart|book)$")

HEARTBEAT_SECONDS = 15
STREAM_SECONDS = 10 * 60  # the page reconnects with ?after= past this
FOLLOW_SECONDS = 30 * 60

Response = tuple[int, dict | list]


def routes() -> list[tuple[str, re.Pattern, Callable]]:
    return [
        ("POST", re.compile(r"^/api/plan/understand$"), understand_only),
        ("POST", re.compile(r"^/api/plan$"), create),
        ("GET", _ONE, get_plan),
        ("POST", _ACTION, action),
    ]


def create(_m, body) -> Response:
    user, text = str(body.get("user") or ""), body.get("text")
    if body.get("tripId"):
        return 202, service.refine(str(body["tripId"]), user, text)
    from traveldesk.web import booking

    booking.require_traveller(user)  # the same checks as a /book search
    return 202, service.start(user, text, package=_package(body))


def _package(body: dict) -> dict | None:
    """The package a new trip starts from (body.package_slug), or None. 404 if it's unknown."""
    slug = str(body.get("package_slug") or "").strip()
    if not slug:
        return None
    from traveldesk import packages
    from traveldesk.web import booking

    try:
        return packages.for_planner(slug)
    except packages.PackageError as e:
        raise booking.BookingError(404, "That package isn't available. Pick another one.") from e


# What the page needs from a reading to confirm it and ask only the rest.
HEARD_KEYS = (
    "origin_city", "destination_city", "start_date", "end_date", "pax", "budget", "round_trip",
    "flight_pref", "stay_near", "stay_style", "activities", "purpose", "companions",
)  # fmt: skip


def understand_only(_m, body) -> Response:
    """Reads a spoken or typed request without planning it (one Claude call, no searches)."""
    from traveldesk.plan import understand as und
    from traveldesk.web import booking

    booking.require_traveller(str(body.get("user") or ""))
    package = _package(body)
    if package:
        from traveldesk import packages

        raw = str(body.get("text") or "").strip()
        conversation = packages.conversation(package, service._text(raw) if raw else "")
    else:
        conversation = [service._text(body.get("text"))]
    try:
        u = und.understand(conversation)
    except und.UnderstandError as e:
        raise booking.BookingError(502, f"Couldn't read that: {e}") from e
    if package:
        u = packages.apply_settings(u, package["settings"])
    said = sorted({f["key"] for f in u["facts"] if f.get("said") and f.get("key")})
    return 200, {"heard": {k: u.get(k) for k in HEARD_KEYS}, "said": said, "facts": u["facts"]}


def get_plan(m, body) -> Response:
    return 200, service.view(m.group(1), str(body.get("user") or "") or None)


def action(m, body) -> Response:
    trip_id, what, user = m.group(1), m.group(2), str(body.get("user") or "")
    if what == "answer":
        return 202, service.answer(trip_id, user, body.get("answer"))
    if what == "refine":
        if body.get("flightId"):
            return 202, service.choose_flight(trip_id, user, str(body["flightId"]))
        if body.get("keep"):
            return 200, {"plan": service.keep_fare(trip_id, user)}
        return 202, service.refine(trip_id, user, body.get("text"))
    if what == "hold":
        return 200, service.hold(trip_id, user)
    if what == "lock":
        return 200, service.lock(trip_id, user)
    if what == "unlock":
        return 200, service.unlock(trip_id, user)
    if what == "cart":
        return 200, service.cart_item(trip_id, user, str(body.get("item") or ""), bool(body.get("included")))
    details = body.get("details")
    details = (
        {str(k): v for k, v in details.items() if isinstance(v, str)} if isinstance(details, dict) else None
    )
    reason = body.get("policy_reason")
    return 201, service.book(
        trip_id, user, details, policy_reason=reason if isinstance(reason, str) else None
    )


def stream(trip_id: str, after: int, follow: bool, write: Callable[[str], None]) -> None:
    """Write the trip's events as SSE until the planning run ends (or, following,
    until FOLLOW_SECONDS). With after=0 it starts at the latest run, so a page that
    opens the stream late still gets every step of the run it is waiting for."""
    t = service.get(trip_id)
    run = None if after else t["run"]
    last, ended = after, False
    started = beat = time.monotonic()
    limit = FOLLOW_SECONDS if follow else STREAM_SECONDS
    write("retry: 3000\n\n")
    while time.monotonic() - started < limit:
        events = store.events(trip_id, after=last, run=run)
        run = None
        for e in events:
            write(f"id: {e['id']}\nevent: {e['kind']}\ndata: {json.dumps(e['data'], ensure_ascii=False)}\n\n")
            last = e["id"]
            if e["kind"] in service.TERMINAL:
                ended = True
        if ended and not follow:
            return
        if not events and not follow and store.get(trip_id)["status"] != store.PLANNING:
            return  # nothing running and nothing new: the page has it all
        if time.monotonic() - beat >= HEARTBEAT_SECONDS:
            write(": keep-alive\n\n")
            beat = time.monotonic()
        store.wait_for_events(1.0)
