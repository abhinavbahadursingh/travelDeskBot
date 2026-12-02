"""Background search jobs: free text → route → LetsFG offers.

The route extraction and airport-code check are the Slack bot's own steps
(agents.claude_agent), so a web search understands requests the same way.
Only Claude's single "pick by BOOKING_RULE" step is left out: on the web the
traveller chooses from the picks instead.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from traveldesk import config, timing
from traveldesk.agents import claude_agent as agent
from traveldesk.booking import fare_choice, ticket_policy, trip
from traveldesk.web import offers as offer_logic

log = logging.getLogger("traveldesk.web.searches")

# Outcomes a reply can answer, as for a Slack thread reply under a stopped search
# (slack.app._FOLLOW_UP_STATUSES): the original text plus the reply is searched again.
FOLLOW_UP_STATUSES = ("need_info", "no_match")


def follow_up_text(original: str, reply: str) -> str:
    """Same joining as the Slack bot's thread follow-up."""
    return f"{original} — {reply}"


def find_offers(text: str, trip_overrides: dict | None = None) -> dict:
    """Same route handling as agent.pick (incl. the Sonnet retry on a wrong
    airport code) and the same MAX_PRICE filter, without choosing an offer.
    `trip_overrides`: the page's trip fields; they win over the text.

    Returns {"status": "ok", "route", "search_id", "offers", "found"} or
    {"status": "need_info" | "no_match" | "failed", "message", ...}."""
    ex = agent.extract_trip(text, config.CLAUDE_HAIKU_MODEL, None, overrides=trip_overrides)
    if err := agent._route_error(ex):
        return {**err, "overridden": ex.get("overridden") or []}
    search = agent._search(ex)
    wrong = agent._wrong_airports(ex, search, text)
    if wrong:
        log.warning("web search: airport code mismatch %s; retrying with Sonnet", wrong)
        ex = agent.extract_trip(text, config.CLAUDE_SONNET_MODEL, None, wrong=wrong, overrides=trip_overrides)
        if err := agent._route_error(ex):
            return {**err, "overridden": ex.get("overridden") or []}
        search = agent._search(ex)
        wrong = agent._wrong_airports(ex, search, text)
    route = {k: ex[k] for k in ("origin", "destination", "date_from", "return_from", "passengers")}
    route |= {"trip": ex.get("trip") or {}, "overridden": ex.get("overridden") or []}
    if wrong:
        return {"status": "need_info", "message": agent._mismatch_message(wrong), "route": route}
    if search["status"] != "ok":
        return {**search, "route": route}

    found = [o for o in search["offers"] if isinstance(o, dict) and o.get("id")]
    bookable = found
    if config.MAX_PRICE:
        bookable = [o for o in found if (p := offer_logic.price(o)) is not None and p <= config.MAX_PRICE]
    where = f"{route['origin']} → {route['destination']} on {route['date_from']}"
    if not found:
        return {"status": "no_match", "message": f"No flights found for {where}.", "route": route}
    if not bookable:
        cheapest = min((p for o in found if (p := offer_logic.price(o)) is not None), default=None)
        return {
            "status": "no_match",
            "message": f"All {len(found)} flights for {where} are above the trip budget "
            f"({config.MAX_PRICE:.0f} {config.CURRENCY})."
            + (f" Cheapest found: {cheapest:.0f} {search['currency']}." if cheapest else ""),
            "route": route,
        }
    pref = route["trip"].get("return_time_pref", "any")
    if route["return_from"] and pref != "any":
        # Round trip with a preferred return time: keep the fares whose return fits it.
        timed = fare_choice.filter_time(bookable, pref, "inbound")
        if not timed:
            return {
                "status": "no_match",
                "message": f"No round trip for {where} comes back in the {pref}. Try another return time.",
                "route": route,
            }
        bookable = timed
    return {
        "status": "ok",
        "route": route,
        "search_id": search["search_id"],
        "offers": bookable,
        "found": len(found),
    }


@dataclass
class Search:
    id: str
    user: str
    text: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    status: str = "running"  # running | ok | need_info | no_match | failed
    message: str = ""
    route: dict = field(default_factory=dict)
    search_id: str | None = None
    offers: list = field(default_factory=list)  # raw bookable offers, cheapest first
    found: int = 0
    timer: timing.RequestTimer | None = field(default=None, repr=False)
    trip_overrides: dict | None = None  # the page's trip fields (one way / round trip, return…)
    hotel: bool = False  # "Book hotel for these nights": recorded on the booking, not booked
    need_return: bool = False  # round trip asked for, return day unknown

    def delivered(self) -> None:
        """The page has received this finished search: the end of its timing."""
        if self.timer and self.finished is not None:
            self.timer.mark("response_sent")
            self.timer.save()
            self.timer = None

    def hotel_stay(self) -> dict | None:
        """Check-in / check-out for "Book hotel for these nights" (recorded only)."""
        if not self.hotel or not self.route.get("trip"):
            return None
        try:
            return trip.hotel_stay(trip.from_json(self.route["trip"], check_past=False))
        except trip.TripError:
            return None

    def offer(self, offer_id: str) -> dict | None:
        return next((o for o in self.offers if str(o.get("id")) == str(offer_id)), None)

    def to_json(self) -> dict:
        """What the page sees: picks + every bookable flight as cards."""
        out = {
            "id": self.id,
            "status": self.status,
            "message": self.message,
            "text": self.text,
            "route": self.route,
            "started": self.started,
            "finished": self.finished,
            "max_price": config.MAX_PRICE or None,
            "currency": config.CURRENCY,
            "can_reply": self.status in FOLLOW_UP_STATUSES,
            # More tickets asked for than this traveller may book: warn before they confirm.
            "ticket_warning": ticket_policy.multi_ticket_warning(self.user, self.route.get("passengers")),
            "trip": self.route.get("trip") or None,
            "trip_summary": _trip_summary(self.route.get("trip")),
            # Fields the page set that differ from what the text said: the page shows a note.
            "overridden": self.route.get("overridden") or [],
            "need_return": self.need_return,
            "hotel": self.hotel_stay(),
        }
        if self.status == "ok":
            picks = offer_logic.rank(self.offers)
            out |= {
                "found": self.found,
                "picks": [offer_logic.card(o, tag) for tag, o in picks],
                "all": [offer_logic.card(o) for o in self.offers],
            }
        return out


def _trip_summary(t: dict | None) -> str | None:
    if not t:
        return None
    try:
        return trip.summary(trip.from_json(t, check_past=False))
    except trip.TripError:
        return None


class SearchStore:
    """In-memory search jobs, run on a small thread pool and kept for `ttl` seconds.

    One process holds the jobs; run one web service instance (or swap this for a
    shared store) if the service is ever scaled out."""

    def __init__(
        self,
        runner: Callable[[str], dict] = find_offers,
        *,
        ttl: float = 30 * 60,
        max_jobs: int = 200,
        workers: int | None = None,
    ):
        self._runner = runner
        self._ttl = ttl
        self._max = max_jobs
        self._jobs: OrderedDict[str, Search] = OrderedDict()
        self._lock = threading.Lock()
        self.workers = workers or config.SEARCH_WORKERS
        self._pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="web-search")

    def start(self, user: str, text: str, trip_overrides: dict | None = None, hotel: bool = False) -> Search:
        job = Search(
            id=secrets.token_urlsafe(9), user=user, text=text, trip_overrides=trip_overrides, hotel=hotel
        )
        with self._lock:
            self._evict()
            self._jobs[job.id] = job
        self._pool.submit(self._run, job)
        return job

    def get(self, job_id: str) -> Search | None:
        with self._lock:
            self._evict()
            return self._jobs.get(job_id)

    def _run(self, job: Search) -> None:
        timer = timing.start("web", job.text, request_id=f"web-{job.id}", received=job.started)
        try:
            result = (
                self._runner(job.text, job.trip_overrides) if job.trip_overrides else self._runner(job.text)
            )
        except Exception as e:  # noqa: BLE001 — reported to the page
            log.exception("web search %s failed", job.id)
            result = {"status": "failed", "message": f"Search failed: {type(e).__name__}"}
        offers = sorted(result.get("offers") or [], key=lambda o: offer_logic.price(o) or 0.0)
        job.route = result.get("route") or {}
        if result.get("overridden") and not job.route.get("overridden"):
            job.route = {**job.route, "overridden": result["overridden"]}
        job.need_return = bool(result.get("need_return"))
        job.search_id = result.get("search_id")
        job.offers = offers
        job.found = int(result.get("found") or len(offers))
        job.message = result.get("message") or ""
        job.finished = time.time()
        timer.outcome = result.get("status") or "failed"
        timer.save()  # saved now in case the page never polls again; response_sent comes later
        timing.clear()
        job.timer = timer
        job.status = result.get("status") or "failed"  # last: readers poll on status

    def _evict(self) -> None:
        now = time.time()
        for jid in [j for j, s in self._jobs.items() if s.finished and now - s.finished > self._ttl]:
            del self._jobs[jid]
        while len(self._jobs) > self._max:
            self._jobs.popitem(last=False)
