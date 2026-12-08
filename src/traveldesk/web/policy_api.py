"""/api/policy: the travel policy (traveldesk.policy does the work).

  GET  /api/policy/me                      signed in   → {admin, grade, policy: {mode, version} | null}
  GET  /api/policy                         admin       → {live (the policy or null), defaults}
  PUT  /api/policy                         admin       {name, mode, settings, rules, note}
                                                       → 201 the new version (400 field_errors)
  GET  /api/policy/versions                admin       → [{id, version, mode, note, created_by, live}]
  GET  /api/policy/versions/<id>           admin       → that version, read-only
  GET  /api/policy/report?from=YYYY-MM&to=YYYY-MM  admin → out-of-policy and can't-check bookings by person and month

Admins are checked here, on the server: a signed-in admin-panel account (X-Admin-Session, the
/admin console), or a signed-in traveller with travellers.json "admin": true or in
TRAVEL_ADMIN_SLACK_IDS.
Saving never changes a version: it adds the next one, which goes live.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from traveldesk.policy import rules as R
from traveldesk.policy import service
from traveldesk.web import admin_auth, trips_api
from traveldesk.web.errors import BookingError

Response = tuple[int, dict | list]

_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def handles(path: str) -> bool:
    return path == "/api/policy" or path.startswith("/api/policy/")


def _panel_admin(headers) -> str | None:
    """The admin-panel account signed in on this request, if any."""
    if not admin_auth._token(headers):
        return None
    try:
        return admin_auth.require(headers)
    except BookingError:
        return None


def _admin(body: dict, headers) -> str:
    if panel := _panel_admin(headers):
        return panel
    user = trips_api._user(body, headers)  # signed in (401 otherwise)
    if not service.is_admin(user):
        raise BookingError(403, "Only travel admins can see or change the travel policy.", code="not_admin")
    return user


def me(_m, body, headers) -> Response:
    snap = service.live()
    if panel := _panel_admin(headers):
        return 200, {
            "admin": True,
            "grade": R.DEFAULT_GRADE,
            "policy": {"mode": snap["mode"], "version": snap["version"]} if snap else None,
            "panel": panel,
        }
    user = trips_api._user(body, headers)
    return 200, {
        "admin": service.is_admin(user),
        "grade": service.grade_of(user),
        "policy": {"mode": snap["mode"], "version": snap["version"]} if snap else None,
    }


def get_policy(_m, body, headers) -> Response:
    _admin(body, headers)
    return 200, {"live": service.live(), "defaults": service.defaults()}


def put_policy(_m, body, headers) -> Response:
    user = _admin(body, headers)
    payload = {k: v for k, v in body.items() if k != "user"}
    try:
        return 201, service.save(user, payload)
    except R.Invalid as e:
        raise BookingError(400, "Some fields need fixing.", field_errors=e.errors) from e


def list_versions(_m, body, headers) -> Response:
    _admin(body, headers)
    return 200, service.versions()


def get_version(m, body, headers) -> Response:
    _admin(body, headers)
    v = service.version(int(m.group(1)))
    if not v:
        raise BookingError(404, "No such policy version.")
    return 200, v


def get_report(_m, body, headers) -> Response:
    _admin(body, headers)
    start, end = str(body.get("from") or ""), str(body.get("to") or "")
    for key, v in (("from", start), ("to", end)):
        if v and not _MONTH.match(v):
            raise BookingError(400, f"{key} must be a month like 2026-12.", field=key)
    if start and end and start > end:
        raise BookingError(400, "from must be on or before to.", field="from")
    return 200, service.report(start or None, end or None)


def routes() -> list[tuple[str, re.Pattern, Callable[..., Response]]]:
    return [
        ("GET", re.compile(r"^/api/policy/me$"), me),
        ("GET", re.compile(r"^/api/policy$"), get_policy),
        ("PUT", re.compile(r"^/api/policy$"), put_policy),
        ("GET", re.compile(r"^/api/policy/versions$"), list_versions),
        ("GET", re.compile(r"^/api/policy/versions/(\d{1,9})$"), get_version),
        ("GET", re.compile(r"^/api/policy/report$"), get_report),
    ]


def handle(method: str, path: str, body: dict, headers) -> Response:
    try:
        for verb, pattern, fn in routes():
            if verb == method and (m := pattern.match(path)):
                return fn(m, body, headers)
    except BookingError as e:
        return e.status, {"error": e.message, **e.extra}
    return 404, {"error": "Not found"}
