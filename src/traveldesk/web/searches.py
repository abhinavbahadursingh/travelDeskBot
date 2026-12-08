"""Background search jobs: free text → route → LetsFG offers.

The route extraction and airport-code check are the Slack bot's own steps
(agents.claude_agent), so a web search understands requests the same way.
Only Claude's single "pick by BOOKING_RULE" step is left out: on the web the
traveller chooses from the picks instead.
"""

from __future__ import annotations

import inspect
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
from traveldesk.policy import badges as policy_badges
from traveldesk.web import offers as offer_logic

log = logging.getLogger("traveldesk.web.searches")

# Outcomes a reply can answer, as for a Slack thread reply under a stopped search
# (slack.app._FOLLOW_UP_STATUSES): the original text plus the reply is searched again.
FOLLOW_UP_STATUSES = ("need_info", "no_match")


def follow_up_text(original: str, reply: str) -> str:
    """Same joining as the Slack bot's thread follow-up."""
    return f"{original} — {reply}"


# The one-way searches of round trips (two per search, more with flex days).
_SPLIT_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="web-split")


def find_offers(
    text: str, trip_overrides: dict | None = None, progress: Callable[[dict], None] | None = None
) -> dict:
    """Same route handling as agent.pick (incl. the Sonnet retry on a wrong
    airport code) and the same MAX_PRICE filter, without choosing an offer.
    `trip_overrides`: the page's trip fields; they win over the text.

    Round trip: the two one-way legs are searched beside the combined fare (up to
    3 searches). `progress` gets the route once known, then the round-trip fares
    while the one-way fares are still being compared.

    Returns {"status": "ok", "route", "search_id", "offers", "found", "split"} or
    {"status": "need_info" | "no_match" | "failed", "message", ...}."""
    ex = agent.extract_trip(text, config.CLAUDE_HAIKU_MODEL, None, overrides=trip_overrides)
    if err := agent._route_error(ex):
        return {**err, "overridden": ex.get("overridden") or []}
    _tell(progress, {"route": _route(ex)})
    split = agent._start_split_searches(_SPLIT_POOL, ex)
    search = agent._search(ex)
    wrong = agent._wrong_airports(ex, search, text)
    if wrong:
        log.warning("web search: airport code mismatch %s; retrying with Sonnet", wrong)
        split = None  # searched with the wrong code
        ex = agent.extract_trip(text, config.CLAUDE_SONNET_MODEL, None, wrong=wrong, overrides=trip_overrides)
        if err := agent._route_error(ex):
            return {**err, "overridden": ex.get("overridden") or []}
        search = agent._search(ex)
        wrong = agent._wrong_airports(ex, search, text)
    route = _route(ex)
    if wrong:
        return {"status": "need_info", "message": agent._mismatch_message(wrong), "route": route}
    fare_choice.note_search(search)
    rt = _round_trip_result(search, route)
    if not split:
        return rt
    if rt["status"] == "ok":
        _tell(progress, {**rt, "comparing": True})
    return _with_split(rt, split, route, search.get("currency") or config.CURRENCY)


def _route(ex: dict) -> dict:
    route = {k: ex[k] for k in ("origin", "destination", "date_from", "return_from", "passengers")}
    return route | {"trip": ex.get("trip") or {}, "overridden": ex.get("overridden") or []}


def _tell(progress, part: dict) -> None:
    if progress:
        try:
            progress(part)
        except Exception as e:  # noqa: BLE001 — showing early never stops the search
            log.warning("search progress callback failed: %s", type(e).__name__)


def _with_split(rt: dict, split: dict, route: dict, currency: str) -> dict:
    """Add the two-one-way option when it saves SPLIT_MIN_SAVINGS against the
    cheapest round-trip fare (or there is no round-trip fare). Both prices are logged."""
    pref = route["trip"].get("return_time_pref", "any")
    outs = agent._leg_offers(split["outbound"])
    backs = fare_choice.filter_time(agent._leg_offers(split["return"]), pref, "outbound")
    by_price = lambda o: (offer_logic.price(o) or 0.0, str(o.get("id")))  # noqa: E731
    out = min(outs, key=by_price, default=None)
    back = min(backs, key=by_price, default=None)
    if (
        out
        and back
        and config.MAX_PRICE
        and offer_logic.price(out) + offer_logic.price(back) > config.MAX_PRICE
    ):
        out = back = None  # each leg fits the budget, the two together don't
    cheapest_rt = min(rt.get("offers") or [], key=by_price, default=None)
    choice = fare_choice.choose(cheapest_rt, out, back, currency)
    result = {**rt, "fare_compare": choice.to_json()}
    if choice.winner != fare_choice.SPLIT or not (out and back):
        return result
    pair = {"id": offer_logic.SPLIT_ID_PREFIX + secrets.token_urlsafe(6), "outbound": out, "return": back}
    pair["choice"] = choice.to_json()
    if rt["status"] == "ok":
        return {**result, "split": pair}
    # No round-trip fare to show: the two tickets are the result.
    return {
        "status": "ok",
        "route": route,
        "search_id": out["_search_id"],
        "offers": [],
        "found": 0,
        "split": pair,
        "fare_compare": choice.to_json(),
    }


def _round_trip_result(search: dict, route: dict) -> dict:
    """The combined (or one-way) search as the page's result."""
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
    comparing: bool = False  # round-trip fares shown; the one-way fares are still being compared
    split: dict | None = None  # {"id", "outbound", "return", "choice"}: two one-way tickets
    fare_compare: dict | None = None  # fare_choice.Choice.to_json(): both prices, the saving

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

    def is_split(self, offer_id: str) -> bool:
        return bool(self.split) and str(offer_id) == self.split["id"]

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
            "comparing": self.comparing,
            "fare_compare": self.fare_compare,
        }
        if self.status == "ok":
            picks = [offer_logic.card(o, tag) for tag, o in offer_logic.rank(self.offers)]
            every = [offer_logic.card(o) for o in self.offers]
            if self.split:
                # It saves enough to be preferred (fare_choice): first.
                two = offer_logic.split_card(self.split)
                picks, every = [two, *picks][:3], [two, *every]
            # Travel policy: each card's badge, worked out now from the raw offer (policy/badges.py).
            policy_badges.search_cards([*picks, *every], self.offers, self.split, self.user)
            out |= {"found": self.found + (2 if self.split else 0), "picks": picks, "all": every}
        out["policy"] = policy_badges.summary()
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
        kwargs = {"progress": lambda part: self._progress(job, part)} if self._takes_progress() else {}
        try:
            result = (
                self._runner(job.text, job.trip_overrides, **kwargs)
                if job.trip_overrides or kwargs
                else self._runner(job.text)
            )
        except Exception as e:  # noqa: BLE001 — reported to the page
            log.exception("web search %s failed", job.id)
            result = {"status": "failed", "message": f"Search failed: {type(e).__name__}"}
        self._apply(job, result)
        job.split = result.get("split")
        job.fare_compare = result.get("fare_compare")
        job.comparing = False
        timer.outcome = result.get("status") or "failed"
        timer.save()  # saved now in case the page never polls again; response_sent comes later
        timing.clear()
        job.timer = timer
        job.status = result.get("status") or "failed"  # last: readers poll on status

    def _takes_progress(self) -> bool:
        try:
            return "progress" in inspect.signature(self._runner).parameters
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _apply(job: Search, result: dict) -> None:
        offers = sorted(result.get("offers") or [], key=lambda o: offer_logic.price(o) or 0.0)
        job.route = result.get("route") or job.route or {}
        if result.get("overridden") and not job.route.get("overridden"):
            job.route = {**job.route, "overridden": result["overridden"]}
        job.need_return = bool(result.get("need_return"))
        job.search_id = result.get("search_id")
        job.offers = offers
        job.found = int(result.get("found") or len(offers))
        job.message = result.get("message") or ""
        # Prices date from the first fares shown (kept when the comparison adds the split).
        job.finished = job.finished if job.comparing and job.finished else time.time()

    def _progress(self, job: Search, part: dict) -> None:
        """The route as soon as it is known; then the round-trip fares, shown while
        the one-way fares are still being compared."""
        if part.get("status") == "ok":
            self._apply(job, part)
            job.comparing = bool(part.get("comparing"))
            job.status = "ok"  # last: readers poll on status
        elif part.get("route"):
            job.route = part["route"]

    def _evict(self) -> None:
        now = time.time()
        for jid in [j for j, s in self._jobs.items() if s.finished and now - s.finished > self._ttl]:
            del self._jobs[jid]
        while len(self._jobs) > self._max:
            self._jobs.popitem(last=False)
