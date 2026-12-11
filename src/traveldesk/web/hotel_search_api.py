"""/api/hotel-search and /api/hotel-bookings: the /hotels page (hotels/search.py does the work).

  POST /api/hotel-search                        search now {city, near?, check_in, check_out, adults?, rooms?}
  GET  /api/hotel-search/<id>                   a search again (the page reloaded)
  GET  /api/hotel-search/<id>/hotels/<hotelId>  one hotel's details and rooms (each with its `key`)
  POST /api/hotel-search/<id>/book              {hotel, room (key), policy_reason?} → {booking, warning}
  GET  /api/hotel-bookings                      my stay bookings, newest first
  GET  /api/hotel-bookings/<n>                  one booking; asks the supplier while it's in progress

All signed in (the /book traveller sign-in); a search or booking is only ever its owner's.
Searches cost a supplier call, so they are rate-limited per traveller.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from traveldesk.hotels import search as hotel_search
from traveldesk.trips.ratelimit import RateLimiter
from traveldesk.web import trips_api
from traveldesk.web.errors import BookingError

Response = tuple[int, dict | list]

SEARCHES_PER_USER = RateLimiter(limit=12, window_seconds=60)
BOOKS_PER_USER = RateLimiter(limit=6, window_seconds=60)

_SID = r"([A-Za-z0-9_-]{8,32})"
_HID = r"([A-Za-z0-9_-]{1,32})"


def handles(path: str) -> bool:
    return path in ("/api/hotel-search", "/api/hotel-bookings") or path.startswith(
        ("/api/hotel-search/", "/api/hotel-bookings/")
    )


def _search(m, body, user) -> Response:
    if not SEARCHES_PER_USER.allow(user):
        raise BookingError(429, "Too many searches. Wait a minute and try again.", code="rate_limited")
    return 200, hotel_search.search(user, body)


def _get(m, body, user) -> Response:
    return 200, hotel_search.get_search(m.group(1), user)


def _hotel(m, body, user) -> Response:
    return 200, hotel_search.hotel(m.group(1), m.group(2), user)


def _book(m, body, user) -> Response:
    if not BOOKS_PER_USER.allow(user):
        raise BookingError(429, "Too many tries. Wait a minute and try again.", code="rate_limited")
    return 200, hotel_search.book(user, m.group(1), body)


def _list(m, body, user) -> Response:
    return 200, {"bookings": hotel_search.list_bookings(user)}


def _status(m, body, user) -> Response:
    return 200, hotel_search.booking_status(int(m.group(1)), user)


def routes() -> list[tuple[str, re.Pattern, Callable[..., Response]]]:
    return [
        ("POST", re.compile(r"^/api/hotel-search$"), _search),
        ("GET", re.compile(rf"^/api/hotel-search/{_SID}$"), _get),
        ("GET", re.compile(rf"^/api/hotel-search/{_SID}/hotels/{_HID}$"), _hotel),
        ("POST", re.compile(rf"^/api/hotel-search/{_SID}/book$"), _book),
        ("GET", re.compile(r"^/api/hotel-bookings$"), _list),
        ("GET", re.compile(r"^/api/hotel-bookings/(\d{1,9})$"), _status),
    ]


def handle(method: str, path: str, body: dict, headers) -> Response:
    try:
        for verb, pattern, fn in routes():
            if verb == method and (m := pattern.match(path)):
                user = trips_api._user(body, headers)  # signed in (401 otherwise)
                return fn(m, body, user)
    except BookingError as e:
        return e.status, {"error": e.message, **e.extra}
    return 404, {"error": "Not found"}
