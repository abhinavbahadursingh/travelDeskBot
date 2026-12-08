"""/api/hotels: the "View details" popup (traveldesk.hotels.details does the work).

  GET /api/hotels/<hotelId>/details?plan=<planner trip id>    signed in (like GET /api/plan/<id>)
  GET /api/hotels/<hotelId>/details?trip=<saved trip id>      a member of that trip
  GET /api/hotels/<hotelId>/details?token=<share token>       open, a valid share link (/t/<token>),
                                                              rate-limited like /api/join

hotelId is the LetsFG hotel_code (`hotelId` on the planner's stay, `hotel_id` on trip items);
`stay` with ?plan= means the plan's chosen stay. The hotel must be in that plan's search or
that trip: the server reads its own copy and never takes hotel data from the browser.
→ 200 the details (details.normalize), 404 not in this plan/trip, 403 not a member,
410 code search_expired when the planner's hotel search is past its price hold.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from traveldesk.hotels import details
from traveldesk.web import trips_api
from traveldesk.web.errors import BookingError

Response = tuple[int, dict | list]

DETAILS = re.compile(r"^/api/hotels/([A-Za-z0-9_-]{1,32})/details$")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def handles(path: str) -> bool:
    return path.startswith("/api/hotels/")


def routes() -> list[tuple[str, re.Pattern, Callable[..., Response]]]:
    return [("GET", DETAILS, get_details)]


def _ref(body: dict, key: str) -> str:
    v = str(body.get(key) or "").strip()
    if v and not _ID.match(v):
        raise BookingError(400, f"{key} isn't valid.", field=key)
    return v


def get_details(m, body: dict, headers, client: str) -> Response:
    hotel_id = m.group(1)
    plan_id, trip_id, token = _ref(body, "plan"), _ref(body, "trip"), _ref(body, "token")
    if sum(map(bool, (plan_id, trip_id, token))) != 1:
        raise BookingError(400, "Say where the hotel is shown: one of plan, trip or token.")
    if token:
        if not trips_api.JOIN_PER_CLIENT.allow(client or "?") or not trips_api.JOIN_PER_TOKEN.allow(token):
            raise BookingError(429, "Too many tries. Wait a minute and try again.", code="rate_limited")
        return 200, details.for_share(token, hotel_id)
    user = trips_api._user(body, headers)  # signed in (401 otherwise)
    if trip_id:
        return 200, details.for_trip(trip_id, user, hotel_id)
    return 200, details.for_plan(plan_id, hotel_id)


def handle(method: str, path: str, body: dict, headers, client: str = "") -> Response:
    try:
        for verb, pattern, fn in routes():
            if verb == method and (m := pattern.match(path)):
                return fn(m, body, headers, client)
    except BookingError as e:
        return e.status, {"error": e.message, **e.extra}
    return 404, {"error": "Not found"}
