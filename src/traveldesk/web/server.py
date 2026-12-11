"""JSON HTTP API for the /book page (stdlib only). Run: python -m traveldesk.web

  POST /api/book/login                 {username, password, user?} → {session, user, username}
                                       sign in as a traveller (web/user_auth.py); send the token
                                       as header X-User-Session on every other /api/book call
  POST /api/book/logout
  GET  /api/book/travellers            people in travellers.json (+ `username`: their Slack name)
  GET  /api/book/limits                {group_max}  most travellers one group booking may cover
                                       (GROUP_MAX in .env); the page's traveller picker uses it
  POST /api/book/searches              {user, text, trip?, hotel?} → 202 {id, status: "running"}
                                       trip: {trip_type, return_date | return_in_days,
                                       return_time_pref, flex_days}; set fields win over the text
  GET  /api/book/searches/<id>         status, picks and all bookable flights
  POST /api/book/searches/<id>/reply   {user, text}        → 202 new search (original text + reply),
                                       only while the search's `can_reply` is true
  POST /api/book/requests              {user, search, offer}           → 201 {booking_id}  (Slack card)
  POST /api/book/bookings              {user, search, offer, details?} → 201 {booking_id}  (confirm here)
  POST /api/book/group-bookings        {user, search, offer, travellers: [ids]} → 201 {bookings: [...]}
                                       travel admins only: one booking per traveller (booked or invited)
  GET  /api/book/bookings/<id>?user=   stage, pay_url while payable, PNR / ticket; poll until `final`
  POST /api/book/bookings/<id>/documents {user, details?}  LetsFG asked for more details (need_documents):
                                       no details → 409 `needs`; details → 200, the bot retries the booking
  POST /api/book/requests/<id>/confirm {user, details?}                → 200 {booking_id, status}

Admin panel (sign in, then send header X-Admin-Session; see web/admin.py, admin_auth.py):
  POST   /api/admin/login               {username, password}                 → {session, username}
  POST   /api/admin/logout
  GET    /api/admin/travellers          everyone, contact fields + which details are on file
  POST   /api/admin/travellers          {id, set: {field: value}}            → 201
  GET    /api/admin/travellers/<id>
  PUT    /api/admin/travellers/<id>     {set: {field: value}, clear: [field]}
  DELETE /api/admin/travellers/<id>
  GET|PUT|DELETE /api/admin/draft       autosaved Add-traveller form {id, values}

Trip planner (Plan a trip): /api/plan…, see web/plan_api.py.

Packages (open, read-only): GET /api/packages?type=&tags=&destination=&month=,
GET /api/packages/<slug>. See web/packages_api.py.

Saved & shared trips: /api/trips…, and the open share-link preview /api/join/<token>
(rate-limited). See web/trips_api.py.

Hotels page: /api/hotel-search and /api/hotel-bookings (search, rooms, book a stay). See
web/hotel_search_api.py.

Hotel details popup: GET /api/hotels/<hotelId>/details?plan=|trip=|token=, with the same
permission as the page the hotel is shown in. See web/hotels_api.py.

Travel policy (admins, checked on the server): /api/policy…, see web/policy_api.py. Badges
(`policy` on each flight / hotel) come with the searches, plans, trips and hotel details.

Activity (admin): GET /api/admin/activity?after=&before=&kind=&level=&service=&process=&q=&limit=
  → {events (newest first), latest, last_hour (per service), processes}. See traveldesk/activity.py.

ID's page: GET|POST /api/ids, PUT|DELETE /api/ids/<id> — the signed-in traveller's
own ID documents, encrypted; numbers never come back. See web/user_ids.py.
Uploaded copies: POST /api/ids/<id>/files, GET|DELETE /api/ids/<id>/files/<fid>
(owner only, ≤5 MB, PDF/JPEG/PNG/WebP). See web/user_id_files.py.

Verification page (DigiLocker): /api/digilocker/{status,link,callback} and
GET|POST /api/fetch-ids, POST /api/fetch-ids/save. See web/digilocker.py.

A 409 with `needs` means passenger details are missing: `needs.fields` is the form
to show; send the typed values back as `details`. A 422 has `field_errors`.

Binds to 127.0.0.1 by default: the page reaches it through the UI's dev/preview
server proxy. Booking calls act as the signed-in traveller (the `user` field must
match the session, or be left out); the default password is 0000, so don't
expose it beyond a trusted machine.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from traveldesk import activity, config, timing
from traveldesk.booking import trip
from traveldesk.plan import service as plan_service
from traveldesk.web import (
    admin,
    admin_auth,
    admin_drafts,
    booking,
    digilocker,
    hotel_search_api,
    hotels_api,
    packages_api,
    places_api,
    plan_api,
    policy_api,
    trips_api,
    user_auth,
    user_id_files,
    user_ids,
)
from traveldesk.web.searches import FOLLOW_UP_STATUSES, SearchStore, follow_up_text

log = logging.getLogger("traveldesk.web")
_timing_log = logging.getLogger("traveldesk.timing")

_MAX_BODY = 16 * 1024
_MAX_TEXT = 300
_MAX_FOLLOW_UP = 3 * _MAX_TEXT  # the original request plus a few replies

Response = tuple[int, dict | list]


class Api:
    """Routes → handlers. Handlers take (match, body) and return (status, json)."""

    def __init__(self, searches: SearchStore | None = None, slack_client=None):
        self.searches = searches or SearchStore()
        self.slack_client = slack_client
        self.routes: list[tuple[str, re.Pattern, Callable[..., Response]]] = [
            ("GET", re.compile(r"^/api/book/travellers$"), self.list_travellers),
            ("GET", re.compile(r"^/api/book/limits$"), self.limits),
            ("POST", re.compile(r"^/api/book/login$"), self.user_login),
            ("POST", re.compile(r"^/api/book/searches$"), self.start_search),
            ("GET", re.compile(r"^/api/book/searches/([\w-]+)$"), self.get_search),
            ("POST", re.compile(r"^/api/book/searches/([\w-]+)/reply$"), self.reply_to_search),
            ("POST", re.compile(r"^/api/book/requests$"), self.send_request),
            ("POST", re.compile(r"^/api/book/bookings$"), self.book_here),
            ("GET", re.compile(r"^/api/book/bookings/(\d+)$"), self.get_booking),
            ("POST", re.compile(r"^/api/book/group-bookings$"), self.book_group),
            ("POST", re.compile(r"^/api/book/bookings/(\d+)/documents$"), self.add_documents),
            ("POST", re.compile(r"^/api/book/requests/(\d+)/confirm$"), self.confirm_request),
            ("POST", re.compile(r"^/api/book/bookings/(\d+)/return-leg$"), self.return_leg),
            ("POST", re.compile(r"^/api/admin/login$"), self.admin_login),
            ("GET", _ADMIN_LIST, self.admin_list),
            ("GET", re.compile(r"^/api/admin/activity$"), self.admin_activity),
            ("POST", _ADMIN_LIST, self.admin_create),
            ("GET", _ADMIN_ONE, self.admin_get),
            ("PUT", _ADMIN_ONE, self.admin_update),
            ("DELETE", _ADMIN_ONE, self.admin_delete),
            *plan_api.routes(),
            *packages_api.routes(),
        ]

    def handle(self, method: str, path: str, body: dict, headers=None, client: str = "") -> Response:
        """`client`: the caller's address, for rate limits (web/trips_api.py /api/join)."""
        if method == "POST" and path == "/api/admin/logout":
            return 200, admin_auth.logout(headers)
        if method == "POST" and path == "/api/book/logout":
            return 200, user_auth.logout(headers)
        if path == "/api/admin/draft":
            return self._draft(method, body, headers)
        if path == "/api/ids" or path.startswith("/api/ids/"):
            return self._ids(method, path, body, headers)
        if trips_api.handles(path):
            return trips_api.handle(self.searches, method, path, body, headers, client)
        if hotel_search_api.handles(path):
            return hotel_search_api.handle(method, path, body, headers)
        if hotels_api.handles(path):
            return hotels_api.handle(method, path, body, headers, client)
        if places_api.handles(path):
            return places_api.handle(method, path, body, client)
        if policy_api.handles(path):
            return policy_api.handle(method, path, body, headers)
        if digilocker.handles(path):
            return digilocker.handle(method, path, body, headers)
        for m, pattern, fn in self.routes:
            if (match := pattern.match(path)) and m == method:
                try:
                    who = None
                    if path.startswith("/api/admin/") and path != "/api/admin/login":
                        who = admin_auth.require(headers)
                    if (path.startswith("/api/book/") and path not in _OPEN_BOOK_PATHS) or (
                        path == "/api/plan" or path.startswith("/api/plan/")
                    ):
                        body = _as_signed_in(body, headers)
                    result = fn(match, body)
                    if who and fn == self.admin_create:
                        admin_drafts.delete(who)  # the traveller is saved: the draft is done
                    return result
                except booking.BookingError as e:
                    return e.status, {"error": e.message, **e.extra}
        return 404, {"error": "Not found"}

    def _draft(self, method: str, body: dict, headers) -> Response:
        """Autosaved Add-traveller form of the signed-in admin."""
        try:
            who = admin_auth.require(headers)
            if method == "GET":
                return 200, admin_drafts.get(who)
            if method == "PUT":
                return 200, admin_drafts.save(who, body)
            if method == "DELETE":
                return 200, admin_drafts.delete(who)
        except booking.BookingError as e:
            return e.status, {"error": e.message, **e.extra}
        return 404, {"error": "Not found"}

    def _ids(self, method: str, path: str, body: dict, headers) -> Response:
        """The ID's page: always the signed-in traveller's own IDs."""
        for m, pattern, fn in (*user_ids.routes(), *user_id_files.routes()):
            if (match := pattern.match(path)) and m == method:
                try:
                    return fn(match, body, headers)
                except booking.BookingError as e:
                    return e.status, {"error": e.message, **e.extra}
        return 404, {"error": "Not found"}

    def list_travellers(self, _m, _body) -> Response:
        return 200, booking.travellers()

    def limits(self, _m, _body) -> Response:
        return 200, {"group_max": config.GROUP_MAX}

    def user_login(self, _m, body) -> Response:
        return 200, user_auth.login(body)

    def start_search(self, _m, body) -> Response:
        user, text = str(body.get("user") or ""), str(body.get("text") or "").strip()
        if not text or len(text) > _MAX_TEXT:
            return 400, {"error": f"Describe the trip in 1–{_MAX_TEXT} characters."}
        trip_fields, err = _trip_fields(body.get("trip"))
        if err:
            return 400, {"error": err}
        booking.require_traveller(user)
        return 202, self.searches.start(user, text, trip_fields, hotel=bool(body.get("hotel"))).to_json()

    def get_search(self, m, body) -> Response:
        job = self.searches.get(m.group(1))
        if not job:
            return 404, {"error": "Search not found or expired. Search again."}
        if body.get("user") and job.user != body["user"]:
            return 403, {"error": "This search belongs to someone else."}
        if job.status != "running":
            job.delivered()
        return 200, job.to_json()

    def reply_to_search(self, m, body) -> Response:
        """Like a Slack thread reply under a stopped search: add or correct details
        (e.g. the missing date) and search again without retyping the request."""
        user, reply = str(body.get("user") or ""), str(body.get("text") or "").strip()
        if not reply or len(reply) > _MAX_TEXT:
            return 400, {"error": f"Reply in 1–{_MAX_TEXT} characters."}
        job = self.searches.get(m.group(1))
        if not job:
            return 404, {"error": "Search not found or expired. Search again."}
        if job.user != user:
            return 403, {"error": "This search belongs to someone else."}
        if job.status not in FOLLOW_UP_STATUSES:
            return 409, {
                "error": "Only a search that stopped for missing details or no flights takes a reply."
            }
        text = follow_up_text(job.text, reply)
        if len(text) > _MAX_FOLLOW_UP:
            return 400, {"error": "Too many replies. Start a new search with the whole trip."}
        booking.require_traveller(user)
        return 202, self.searches.start(user, text, job.trip_overrides, hotel=job.hotel).to_json()

    def send_request(self, _m, body) -> Response:
        job = self.searches.get(str(body.get("search") or ""))
        if not job:
            return 404, {"error": "Search not found or expired. Search again."}
        row_id = booking.send_to_slack(
            job, str(body.get("offer") or ""), str(body.get("user") or ""), self.slack_client
        )
        return 201, {"booking_id": row_id}

    def book_here(self, _m, body) -> Response:
        job = self.searches.get(str(body.get("search") or ""))
        if not job:
            return 404, {"error": "Search not found or expired. Search again."}
        user, offer = str(body.get("user") or ""), str(body.get("offer") or "")
        return 201, {
            "booking_id": booking.confirm_and_book(
                job, offer, user, _details(body), self.slack_client, policy_reason=_reason(body)
            )
        }

    def book_group(self, _m, body) -> Response:
        job = self.searches.get(str(body.get("search") or ""))
        if not job:
            return 404, {"error": "Search not found or expired. Search again."}
        members = body.get("travellers")
        if not isinstance(members, list):
            return 400, {"error": "`travellers` must be a list of traveller IDs."}
        out = booking.book_group(
            job,
            str(body.get("offer") or ""),
            str(body.get("user") or ""),
            members,
            self.slack_client,
            policy_reason=_reason(body),
        )
        return 201, {"bookings": out}

    def get_booking(self, m, body) -> Response:
        return 200, booking.booking_status(int(m.group(1)), str(body.get("user") or ""))

    def add_documents(self, m, body) -> Response:
        return 200, booking.submit_documents(int(m.group(1)), str(body.get("user") or ""), _details(body))

    def confirm_request(self, m, body) -> Response:
        return 200, booking.confirm_on_web(
            int(m.group(1)),
            str(body.get("user") or ""),
            _details(body),
            self.slack_client,
            policy_reason=_reason(body),
        )

    def return_leg(self, m, body) -> Response:
        """Return leg of two tickets failed: retry | alternative | cancel_outbound (alerts ops)."""
        return 200, booking.return_leg_action(
            int(m.group(1)), str(body.get("user") or ""), str(body.get("action") or ""), self.slack_client
        )

    def admin_login(self, _m, body) -> Response:
        return 200, admin_auth.login(body)

    def admin_activity(self, _m, body) -> Response:
        """The /activity page: API calls, model calls and logged steps (traveldesk/activity.py)."""
        return 200, activity.read(body)

    def admin_list(self, _m, _body) -> Response:
        return 200, admin.list_travellers()

    def admin_create(self, _m, body) -> Response:
        return 201, admin.create_traveller(body)

    def admin_get(self, m, _body) -> Response:
        return 200, admin.get_traveller(m.group(1))

    def admin_update(self, m, body) -> Response:
        return 200, admin.update_traveller(m.group(1), body)

    def admin_delete(self, m, _body) -> Response:
        return 200, admin.delete_traveller(m.group(1))


_OPEN_BOOK_PATHS = {"/api/book/travellers", "/api/book/login"}


def _reason(body: dict) -> str | None:
    """Why an out-of-policy booking is needed (travel policy, require_reason mode)."""
    r = body.get("policy_reason")
    return r if isinstance(r, str) else None


def _as_signed_in(body: dict, headers) -> dict:
    """Booking calls act as the signed-in traveller: `user` is filled in from the
    session, and a different `user` is refused (switching needs a new sign-in)."""
    if not user_auth.REQUIRED:
        return body
    who = user_auth.require(headers)
    asked = str(body.get("user") or "")
    if asked and asked != who:
        raise booking.BookingError(
            403, "You're signed in as someone else. Sign in as this traveller first.", sign_in=True
        )
    return {**body, "user": who}


_ADMIN_LIST = re.compile(r"^/api/admin/travellers$")
_ADMIN_ONE = re.compile(r"^/api/admin/travellers/([A-Za-z0-9]+)$")


_TRIP_KEYS = ("trip_type", "depart_date", "return_date", "return_in_days", "return_time_pref", "flex_days")


def _trip_fields(raw) -> tuple[dict | None, str | None]:
    """The page's trip fields, checked for shape (the dates are checked against the
    request once it is read). (fields or None, error or None)."""
    if raw in (None, {}):
        return None, None
    if not isinstance(raw, dict):
        return None, "trip must be an object."
    out = {k: raw[k] for k in _TRIP_KEYS if raw.get(k) not in (None, "")}
    if out.get("trip_type") not in (None, *trip.BOOKABLE):
        return None, "Trip type must be one_way or round_trip (multi-city isn't available yet)."
    if out.get("return_time_pref") not in (None, *trip.TIME_PREFS):
        return None, "Return time must be any, morning, afternoon or evening."
    for k in ("depart_date", "return_date"):
        if k in out:
            try:
                out[k] = date.fromisoformat(str(out[k])).isoformat()
            except ValueError:
                return None, f"{k} must be a date like 2026-12-15."
    for k, allowed in (("flex_days", trip.FLEX_DAYS), ("return_in_days", range(0, 366))):
        if k in out:
            try:
                out[k] = int(out[k])
            except (TypeError, ValueError):
                return None, f"{k} must be a whole number."
            if out[k] not in allowed:
                return None, f"{k} is out of range."
    if out.get("depart_date") and out.get("return_date") and out["return_date"] < out["depart_date"]:
        return None, "The return date must be on or after the departure date."
    if out.get("trip_type") == trip.ONE_WAY:
        out.pop("return_date", None)
        out.pop("return_in_days", None)
    return out or None, None


def _details(body: dict) -> dict | None:
    """Typed passenger details: strings only."""
    d = body.get("details")
    return {str(k): v for k, v in d.items() if isinstance(v, str)} if isinstance(d, dict) else None


def make_handler(api: Api) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload, extra: dict | None = None) -> None:
            self._status = status
            data = b"" if status in (301, 302, 303) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():  # Location, Set-Cookie (web/digilocker.py)
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _stream_plan(self, trip_id: str, query: str) -> None:
            """SSE for one trip (plan_api.stream). Signed in like every /api/plan call."""
            q = {k: v[0] for k, v in parse_qs(query).items()}
            try:
                body = _as_signed_in(q, self.headers)
                plan_service.view(trip_id, body.get("user"))  # 404 for an unknown trip
            except booking.BookingError as e:
                return self._send(e.status, {"error": e.message, **e.extra})
            try:
                after = int(self.headers.get("Last-Event-ID") or q.get("after") or 0)
            except ValueError:
                after = 0
            self._status = 200
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def write(chunk: str) -> None:
                self.wfile.write(chunk.encode())
                self.wfile.flush()

            try:
                plan_api.stream(trip_id, after, q.get("follow") in ("1", "true"), write)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the page went away
            self.close_connection = True

        def _dispatch(self, method: str) -> None:
            path, _, query = self.path.partition("?")
            if method == "GET" and (m := plan_api.STREAM.match(path)):
                return self._stream_plan(m.group(1), query)
            body: dict = {}
            if method == "GET":  # ?user=… on GET routes
                body = {k: v[0] for k, v in parse_qs(query).items()}
            if method in ("POST", "PUT", "PATCH"):
                length = int(self.headers.get("Content-Length") or 0)
                limit = _MAX_BODY
                if method == "POST" and user_id_files.UPLOAD.match(path):
                    # ID document uploads are bigger: allowed only for a signed-in traveller,
                    # checked before the body is read.
                    if not user_auth.current(self.headers):
                        return self._send(401, {"error": "Please sign in.", "sign_in": True})
                    limit = user_id_files.MAX_UPLOAD_BODY
                if length > limit:
                    return self._send(413, {"error": "Request too large"})
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return self._send(400, {"error": "Invalid JSON"})
                if not isinstance(body, dict):
                    return self._send(400, {"error": "Expected a JSON object"})
            extra: dict = {}
            try:
                status, payload, *rest = api.handle(method, path, body, self.headers, self._client())
                extra = rest[0] if rest else {}
            except Exception:  # noqa: BLE001 — never leak a traceback to the page
                log.exception("web API %s %s failed", method, path)  # path only: the query can hold a code
                status, payload = 500, {"error": "Something went wrong. Check the web service log."}
            self._send(status, payload, extra)

        def _client(self) -> str:
            """The caller's IP. Behind the UI's local proxy (loopback) it is X-Forwarded-For's first hop."""
            peer = self.client_address[0] if self.client_address else ""
            if peer in ("127.0.0.1", "::1"):
                fwd = str(self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                return fwd[:64] or peer
            return peer

        def _timed(self, method: str) -> None:
            """Request timing: method, path (query left out: it can hold a user id), status, ms."""
            start = time.monotonic()
            self._status = None
            try:
                self._dispatch(method)
            finally:
                path = self.path.partition("?")[0]
                if not path.startswith("/api/admin/activity"):  # the page's own polling would drown the feed
                    status = self._status or 0
                    activity.record(
                        "http_in",
                        service="Web service",
                        method=method,
                        target=path,
                        status=self._status,
                        ms=int((time.monotonic() - start) * 1000),
                        level="ERROR" if status >= 500 else "WARNING" if status >= 400 else "INFO",
                        message=f"{method} {path} → {self._status}",
                    )
                _timing_log.info(
                    "http method=%s path=%s status=%s ms=%d",
                    method,
                    self.path.partition("?")[0],
                    self._status,
                    int((time.monotonic() - start) * 1000),
                )

        def do_GET(self):  # noqa: N802 — http.server naming
            self._timed("GET")

        def do_POST(self):  # noqa: N802
            self._timed("POST")

        def do_PUT(self):  # noqa: N802
            self._timed("PUT")

        def do_DELETE(self):  # noqa: N802
            self._timed("DELETE")

        def do_PATCH(self):  # noqa: N802
            self._timed("PATCH")

        def log_message(self, fmt, *args):
            if args and isinstance(args[0], str) and "/api/digilocker/" in args[0]:
                # The DigiLocker callback's query holds the authorization code: leave it out.
                args = (re.sub(r"\?\S*", "", args[0]), *args[1:])
            log.info("%s %s", self.address_string(), fmt % args)

    return Handler


def main() -> None:
    host = os.environ.get("TRAVELDESK_WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("TRAVELDESK_WEB_PORT", "8787"))
    timing.setup_file_log()
    activity.install("web service")
    server = ThreadingHTTPServer((host, port), make_handler(Api()))
    server.daemon_threads = True  # open plan streams never hold up shutdown
    plan_service.start_watcher()  # held trips: price re-checks; queued stays: booking
    log.info("Wayvik web service on http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
