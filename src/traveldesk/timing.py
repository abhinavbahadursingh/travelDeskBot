"""Stage timings for one flight search, and a timing log in the project folder.

Measurement only: nothing here changes what a search does. A search thread
calls `start()`, the search path calls `mark(stage)` at each boundary (a no-op
when no timer is running, e.g. in the ops flow or tests), and the thread calls
`save()` at the end. One row per search lands in `request_timings`.

A stage's `<stage>_ms` is the time from the previous mark to that mark. When a
stage repeats (the Sonnet retry on a wrong airport code runs extract + search
twice) its durations are added up and `retried` is set, so the stage columns
always add up to total_ms.

  received                  query reached the bot (Slack event / web POST)
  ai_parse_done             Claude extracted origin, destination and dates
  supplier_search_started   LetsFG search request about to be sent
  first_results             LetsFG answered (it sends every offer in one reply)
  all_results               offers parsed and filtered
  ai_rank_summary_done      Claude picked one offer (Slack only; the web shows all)
  response_sent             Slack: card/message posted. Web: first page poll that got the results
"""

from __future__ import annotations

import logging
import threading
import time
from logging.handlers import RotatingFileHandler

log = logging.getLogger("traveldesk.timing")

STAGES = (
    "ai_parse_done",
    "supplier_search_started",
    "first_results",
    "all_results",
    "ai_rank_summary_done",
    "response_sent",
)

_local = threading.local()


class RequestTimer:
    def __init__(self, channel: str, query_text: str, *, request_id: str, received: float | None = None):
        self.channel = channel
        self.query_text = query_text
        self.request_id = request_id
        self.received = received or time.time()
        self.booking_id: int | None = None
        self.outcome: str | None = None
        self.ack_ms: int | None = None
        self.ai_calls = 0
        self.supplier_calls = 0
        self.offers_found: int | None = None
        self.retried = False
        self.offers_posted_ms: int | None = None
        self._last = self.received
        self._ms: dict[str, int] = {}
        self._seen: set[str] = set()
        self._done = False
        self._lock = threading.Lock()

    def mark(self, stage: str) -> None:
        with self._lock:
            if self._done:
                return
            now = time.time()
            if stage in self._seen and stage == "ai_parse_done":
                self.retried = True
            self._seen.add(stage)
            self._ms[stage] = self._ms.get(stage, 0) + int((now - self._last) * 1000)
            self._last = now
            if stage == "response_sent":
                self._done = True

    def offers_posted(self) -> None:
        """Slack showed the top offers (before the AI pick): ms since received, not a stage."""
        self.offers_posted_ms = int((time.time() - self.received) * 1000)

    @property
    def total_ms(self) -> int | None:
        return int((self._last - self.received) * 1000) if "response_sent" in self._seen else None

    def row(self) -> dict:
        return {
            "request_id": self.request_id,
            "channel": self.channel,
            "query_text": self.query_text,
            "booking_id": self.booking_id,
            "outcome": self.outcome,
            "ack_ms": self.ack_ms,
            **{f"{s}_ms": self._ms.get(s) for s in STAGES},
            "total_ms": self.total_ms,
            "offers_posted_ms": self.offers_posted_ms,
            "ai_calls": self.ai_calls,
            "supplier_calls": self.supplier_calls,
            "offers_found": self.offers_found,
            "retried": int(self.retried),
        }

    def save(self) -> None:
        """Write (or update) this search's row. Never raises: timing must not break a search."""
        try:
            from traveldesk.storage import db

            db.save_request_timing(self.row())
        except Exception as e:  # noqa: BLE001
            log.warning("request_timings write failed: %s", type(e).__name__)
        r = self.row()
        log.info(
            "search channel=%s id=%s outcome=%s total_ms=%s %s",
            self.channel,
            self.request_id,
            self.outcome,
            r["total_ms"],
            " ".join(f"{s}={r[f'{s}_ms']}" for s in STAGES),
        )


def start(channel: str, query_text: str, *, request_id: str, received: float | None = None) -> RequestTimer:
    """Start timing a search on this thread."""
    t = RequestTimer(channel, query_text, request_id=request_id, received=received)
    _local.timer = t
    return t


def current() -> RequestTimer | None:
    return getattr(_local, "timer", None)


def clear() -> None:
    _local.timer = None


def mark(stage: str) -> None:
    if t := current():
        t.mark(stage)


def ai_call() -> None:
    if t := current():
        t.ai_calls += 1


def supplier_call() -> None:
    if t := current():
        t.supplier_calls += 1


_file_log_ready = False


def setup_file_log() -> str:
    """Send timing and supplier log lines to <project>/logs/timing.log as well,
    so they are kept whatever launchd does with stdout. Safe to call twice."""
    global _file_log_ready
    from traveldesk import config

    path = config.BASE / "logs" / "timing.log"
    if _file_log_ready:
        return str(path)
    path.parent.mkdir(exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for name in ("traveldesk.timing", "traveldesk.ops.supplier"):
        lg = logging.getLogger(name)
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
    _file_log_ready = True
    return str(path)
