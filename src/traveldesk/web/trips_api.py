"""/api/trips and /api/join: saved & shared trips (traveldesk.trips.service does the work).

Signed in (X-User-Session), like /api/book and /api/plan:
  GET    /api/trips                              → {mine, shared}
  POST   /api/trips                              {from_plan: <planner trip id>}
                                                 | {from_search: <search id>, offer: <offer id>}
                                                 | {title, destination?, start_date?, end_date?} → 201 trip
                                                 an expired /book search → 410 code search_expired
  GET    /api/trips/<id>                         the trip: items (votes, comment counts), members, your role
  PATCH  /api/trips/<id>                         {title?, destination?, start_date?, end_date?, status?}  owner
  POST   /api/trips/<id>/items                   {type, day?, status?, payload: {title, …}}  owner, editor
  PATCH  /api/trips/<id>/items/<item>            {type?, day?, status?, payload?}            owner, editor
  DELETE /api/trips/<id>/items/<item>                                                        owner, editor
  POST   /api/trips/<id>/items/<item>/vote       {vote: 1 | -1 | 0}                          members
  GET    /api/trips/<id>/comments?item_id=                                                   members
  POST   /api/trips/<id>/comments                {body, item_id?}                            members
  POST   /api/trips/<id>/share                   {role?, expires_in_days?, max_uses?, invite?} → 201 {url, token, …}
  GET    /api/trips/<id>/share                   the trip's links                            owner
  DELETE /api/trips/<id>/share/<token>           revoke                                      owner
  GET    /api/trips/<id>/members                                                             members
  PATCH  /api/trips/<id>/members/<member>        {role: editor | viewer}                     owner
  DELETE /api/trips/<id>/members/<member>                                                    owner

Open, rate-limited per client and per token:
  GET    /api/join/<token>                       read-only preview (no sign-in)
  POST   /api/join/<token>                       signed in: join with the link's role
"""

from __future__ import annotations

import re
from collections.abc import Callable

from traveldesk.trips import service
from traveldesk.trips.ratelimit import RateLimiter
from traveldesk.web import user_auth
from traveldesk.web.errors import BookingError

Response = tuple[int, dict | list]

_TRIP = r"([A-Za-z0-9_-]{8,24})"
_TOKEN = r"([A-Za-z0-9_-]{1,64})"  # a malformed token gets the same 404 as an unknown one
JOIN = re.compile(rf"^/api/join/{_TOKEN}$")

# /api/join: the token is the secret, so guessing is slowed per client and per token.
JOIN_PER_CLIENT = RateLimiter(limit=30, window_seconds=60)
JOIN_PER_TOKEN = RateLimiter(limit=60, window_seconds=60)


def handles(path: str) -> bool:
    return path == "/api/trips" or path.startswith(("/api/trips/", "/api/join/"))


def _user(body: dict, headers) -> str:
    """The signed-in traveller. With WEB_LOGIN_REQUIRED=false (tests), body.user."""
    if user_auth.REQUIRED:
        return user_auth.require(headers)
    user = str(body.get("user") or "")
    if not user:
        raise BookingError(401, "Please sign in.", sign_in=True)
    return user


def _int_id(s: str) -> int:
    return int(s)


def routes(searches) -> list[tuple[str, re.Pattern, Callable]]:
    """(method, pattern, fn(match, body, user)). `searches`: the /book SearchStore."""

    def create(_m, body, user):
        if body.get("from_plan"):
            return 201, service.save_plan(user, str(body["from_plan"])[:64])
        if body.get("from_search"):
            job = searches.get(str(body["from_search"])[:64])
            return 201, service.save_search(user, job, str(body.get("offer") or "")[:200])
        return 201, service.create(user, body)

    def comments(m, body, user):
        raw = str(body.get("item_id") or "").strip()
        if raw and not raw.isdigit():
            raise BookingError(400, "item_id must be a number.", field="item_id")
        return 200, service.comments(m.group(1), user, int(raw) if raw else None)

    t = rf"^/api/trips/{_TRIP}"
    return [
        ("GET", re.compile(r"^/api/trips$"), lambda m, b, u: (200, service.list_trips(u))),
        ("POST", re.compile(r"^/api/trips$"), create),
        ("GET", re.compile(t + "$"), lambda m, b, u: (200, service.get(m.group(1), u))),
        ("PATCH", re.compile(t + "$"), lambda m, b, u: (200, service.update_trip(m.group(1), u, b))),
        ("POST", re.compile(t + "/items$"), lambda m, b, u: (201, service.add_item(m.group(1), u, b))),
        (
            "PATCH",
            re.compile(t + r"/items/(\d{1,10})$"),
            lambda m, b, u: (200, service.update_item(m.group(1), _int_id(m.group(2)), u, b)),
        ),
        (
            "DELETE",
            re.compile(t + r"/items/(\d{1,10})$"),
            lambda m, b, u: (200, service.delete_item(m.group(1), _int_id(m.group(2)), u)),
        ),
        (
            "POST",
            re.compile(t + r"/items/(\d{1,10})/vote$"),
            lambda m, b, u: (200, service.vote(m.group(1), _int_id(m.group(2)), u, b)),
        ),
        ("GET", re.compile(t + "/comments$"), comments),
        ("POST", re.compile(t + "/comments$"), lambda m, b, u: (201, service.add_comment(m.group(1), u, b))),
        ("POST", re.compile(t + "/share$"), lambda m, b, u: (201, service.create_link(m.group(1), u, b))),
        ("GET", re.compile(t + "/share$"), lambda m, b, u: (200, service.links(m.group(1), u))),
        (
            "DELETE",
            re.compile(t + rf"/share/{_TOKEN}$"),
            lambda m, b, u: (200, service.revoke_link(m.group(1), m.group(2), u)),
        ),
        ("GET", re.compile(t + "/members$"), lambda m, b, u: (200, service.members(m.group(1), u))),
        (
            "PATCH",
            re.compile(t + r"/members/(\d{1,10})$"),
            lambda m, b, u: (200, service.update_member(m.group(1), _int_id(m.group(2)), u, b)),
        ),
        (
            "DELETE",
            re.compile(t + r"/members/(\d{1,10})$"),
            lambda m, b, u: (200, service.remove_member(m.group(1), _int_id(m.group(2)), u)),
        ),
    ]


def handle(searches, method: str, path: str, body: dict, headers, client: str = "") -> Response:
    try:
        if m := JOIN.match(path):
            return _join(method, m.group(1), body, headers, client)
        for verb, pattern, fn in routes(searches):
            if verb == method and (m := pattern.match(path)):
                return fn(m, body, _user(body, headers))
    except BookingError as e:
        return e.status, {"error": e.message, **e.extra}
    return 404, {"error": "Not found"}


def _join(method: str, token: str, body: dict, headers, client: str) -> Response:
    if method not in ("GET", "POST"):
        return 404, {"error": "Not found"}
    if not JOIN_PER_CLIENT.allow(client or "?") or not JOIN_PER_TOKEN.allow(token):
        return 429, {"error": "Too many tries. Wait a minute and try again.", "code": "rate_limited"}
    if method == "GET":
        return 200, service.preview(token)
    return 200, service.join(token, _user(body, headers))
