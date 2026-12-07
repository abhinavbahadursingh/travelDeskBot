"""SQLite log of every request, confirmation, booking, and AI call.

Schema is created on first connect and migrated in place; existing rows are kept.

Two tables:
  * bookings  — one row per Slack request, from search through PNR.
  * ai_usage  — one row per Claude API call, with token counts
                and estimated USD cost, linked back to a booking.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime

from traveldesk import config

_lock = threading.Lock()

# bookings columns. If a legacy DB lacks any of these, add them.
# Older column names (approver / manager_message_ts / manager_channel /
# approval_ts) are kept for backward compatibility with existing DBs and are
# reused by the employee-confirmation flow: approver=confirming employee,
# manager_message_ts=confirmation card ts, manager_channel=employee DM channel.
_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("created_at", "TEXT"),
    ("slack_user", "TEXT"),
    ("request", "TEXT"),
    ("status", "TEXT"),
    ("booking_ref", "TEXT"),
    ("pnr", "TEXT"),
    ("price", "REAL"),
    ("currency", "TEXT"),
    ("details", "TEXT"),
    ("request_key", "TEXT"),  # idempotency key
    ("approver", "TEXT"),  # employee who confirmed (same as slack_user)
    ("approval_ts", "TEXT"),  # ISO timestamp of confirm/cancel click
    ("payment_status", "TEXT"),  # unpaid / awaiting_payment / paid / failed
    ("manager_message_ts", "TEXT"),  # Slack ts of the confirmation card
    ("manager_channel", "TEXT"),  # DM channel the card lives in
    ("provider", "TEXT"),  # ai provider used (claude)
    ("charged_amount", "REAL"),  # actual amount charged; set only on completed + PNR
    # pay-by-link (card declined → LetsFG secure payment page)
    ("pay_url", "TEXT"),  # secure payment page; booking_ref = the booking it starts
    ("declined_booking_ref", "TEXT"),  # the declined attempt
    ("pay_started_at", "TEXT"),  # ISO UTC
    ("pay_expires_at", "TEXT"),  # ISO UTC: LetsFG valid_until, else the fallback timeout
    ("pay_reminded_at", "TEXT"),  # ISO UTC of the one reminder
    ("pay_approvers", "TEXT"),  # comma-separated Slack IDs the link went to
    ("slack_thread_ts", "TEXT"),  # ts of the "Searching flights…" message; replies there are follow-ups
    # Cancelled from the web dashboard (approver='dashboard'): when the bot told the traveller.
    ("cancel_notified_at", "TEXT"),
    # 'web' when the traveller confirmed on the web page; empty for a Slack Confirm click.
    ("confirmed_via", "TEXT"),
    # When the row last became awaiting_confirm: the time the fare on its card was quoted.
    ("quoted_at", "TEXT"),
    # ISO UTC: when an unpaid pay link went to the backup approvers / ops channel.
    ("pay_escalated_at", "TEXT"),
    # The trip asked for (booking.trip). Rows from before these existed are one way,
    # unless their details carry a return_from.
    ("trip_type", "TEXT"),  # one_way / round_trip / multi_city
    ("return_date", "TEXT"),  # ISO date; NULL for one way
    ("return_time_pref", "TEXT"),  # any / morning / afternoon / evening
    ("flex_days", "INTEGER"),
    # Round trip booked as two one-way tickets: each leg is its own row.
    ("leg", "TEXT"),  # outbound / return; NULL = the whole trip on one ticket
    ("pair_id", "INTEGER"),  # the other leg's row
    # "Book hotel for these nights" (web): recorded only, no hotel is booked.
    ("hotel_check_in", "TEXT"),
    ("hotel_check_out", "TEXT"),
    # ISO UTC: Slack books the card by itself at this time unless Edit / Cancel (AUTO_BOOK_SECONDS).
    ("auto_book_at", "TEXT"),
]

# `approver` values the web UI writes when it cancels a request:
DASHBOARD = "dashboard"  # Cancel on the bookings dashboard
WEB_CHANGE = "web_change"  # "Change flight" on the /book page (the request is replaced)
WEB_CANCELLERS = (DASHBOARD, WEB_CHANGE)
# Status the /book page writes when the traveller confirms there; the Slack bot
# picks it up, moves it to 'confirmed' and books it like a Slack Confirm click.
WEB_CONFIRMED = "web_confirmed"

_AI_USAGE_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("created_at", "TEXT"),
    ("booking_id", "INTEGER"),  # nullable; FK to bookings.id
    ("provider", "TEXT"),  # claude, local (LOCAL_LLM_*) or rule (booking_rule); the last two cost 0
    ("model", "TEXT"),  # exact model id used
    ("task_kind", "TEXT"),  # classify / pick / confirm / status / ...
    ("input_tokens", "INTEGER"),
    ("output_tokens", "INTEGER"),
    ("cache_read_tokens", "INTEGER"),
    ("cache_creation_tokens", "INTEGER"),
    ("est_cost_usd", "REAL"),
    ("duration_ms", "INTEGER"),  # wall time of the API call; NULL on rows from before it was recorded
    # provider='local' rows only: why the local answer was not used (the Anthropic call
    # that replaced it has its own row). NULL = the local answer was used.
    ("fallback_reason", "TEXT"),
    ("fallback_detail", "TEXT"),  # what the local model answered, e.g. its date_from
]

# One row per flight search: how long each stage took (see traveldesk.timing).
_REQUEST_TIMING_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("request_id", "TEXT UNIQUE"),  # slack-<bookings.id> or web-<search id>
    ("channel", "TEXT"),  # slack / web
    ("query_text", "TEXT"),
    ("created_at", "TEXT"),
    ("booking_id", "INTEGER"),
    ("outcome", "TEXT"),  # picked / ok / need_info / no_match / failed
    ("ack_ms", "INTEGER"),  # received → "Searching…" posted (Slack)
    ("ai_parse_done_ms", "INTEGER"),
    ("supplier_search_started_ms", "INTEGER"),
    ("first_results_ms", "INTEGER"),
    ("all_results_ms", "INTEGER"),
    ("ai_rank_summary_done_ms", "INTEGER"),
    ("response_sent_ms", "INTEGER"),
    ("total_ms", "INTEGER"),
    ("offers_posted_ms", "INTEGER"),  # received → top offers posted (Slack), before the AI pick
    ("ai_calls", "INTEGER"),
    ("supplier_calls", "INTEGER"),
    ("offers_found", "INTEGER"),
    ("retried", "INTEGER"),  # 1 = wrong airport code, extract + search ran twice
]


def _conn():
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("CREATE TABLE IF NOT EXISTS bookings (" + ", ".join(f"{n} {t}" for n, t in _COLUMNS) + ")")
    existing = {row[1] for row in conn.execute("PRAGMA table_info(bookings)")}
    for name, coltype in _COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE bookings ADD COLUMN {name} {coltype}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_request_key ON bookings(request_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_slack_user ON bookings(slack_user)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status)")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS ai_usage (" + ", ".join(f"{n} {t}" for n, t in _AI_USAGE_COLUMNS) + ")"
    )
    existing_usage = {row[1] for row in conn.execute("PRAGMA table_info(ai_usage)")}
    for name, coltype in _AI_USAGE_COLUMNS:
        if name not in existing_usage:
            conn.execute(f"ALTER TABLE ai_usage ADD COLUMN {name} {coltype}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_booking ON ai_usage(booking_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_usage_model ON ai_usage(model)")

    conn.execute(
        "CREATE TABLE IF NOT EXISTS request_timings ("
        + ", ".join(f"{n} {t}" for n, t in _REQUEST_TIMING_COLUMNS)
        + ")"
    )
    existing_timing = {row[1] for row in conn.execute("PRAGMA table_info(request_timings)")}
    for name, coltype in _REQUEST_TIMING_COLUMNS:
        if name not in existing_timing:
            conn.execute(f"ALTER TABLE request_timings ADD COLUMN {name} {coltype.replace(' UNIQUE', '')}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_request_timings_created ON request_timings(created_at)")
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_request(
    slack_user: str, request: str, provider: str, thread_ts: str | None = None
) -> tuple[int, str]:
    """Create a new row and return (row_id, request_key)."""
    key = secrets.token_urlsafe(10)
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO bookings (created_at, slack_user, request, status, request_key, provider,"
            " payment_status, slack_thread_ts) VALUES (?,?,?,?,?,?,?,?)",
            (_now(), slack_user, request, "searching", key, provider, "unpaid", thread_ts),
        )
        return cur.lastrowid, key


def by_thread(slack_user: str, thread_ts: str) -> dict | None:
    """The user's request whose Slack thread starts at `thread_ts`, if any."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        row = c.execute(
            "SELECT * FROM bookings WHERE slack_user=? AND slack_thread_ts=? ORDER BY id DESC LIMIT 1",
            (slack_user, thread_ts),
        ).fetchone()
        return dict(row) if row else None


def update(row_id: int, **fields) -> None:
    """Write fields to a row. A 'cancelled' status is final: a later status
    write is ignored (the other fields are still recorded), so a background
    step that finishes after a cancel can't bring the request back to life."""
    if fields.get("status") == "awaiting_confirm" and "quoted_at" not in fields:
        fields["quoted_at"] = _now()  # a new card: its fare's age counts from now
    if "details" in fields and not isinstance(fields["details"], str):
        fields["details"] = json.dumps(fields["details"], ensure_ascii=False)
    cols = ", ".join(
        "status=CASE WHEN status='cancelled' THEN status ELSE ? END" if k == "status" else f"{k}=?"
        for k in fields
    )
    with _lock, _conn() as c:
        c.execute(f"UPDATE bookings SET {cols} WHERE id=?", (*fields.values(), row_id))


def is_cancelled(row_id: int) -> bool:
    """True once the row is cancelled (Slack Cancel button or the web dashboard)."""
    with _lock, _conn() as c:
        row = c.execute("SELECT status FROM bookings WHERE id=?", (row_id,)).fetchone()
        return bool(row) and row[0] == "cancelled"


def dashboard_cancellations() -> list[dict]:
    """Rows cancelled from the web UI whose traveller hasn't been told yet."""
    marks = ",".join("?" for _ in WEB_CANCELLERS)
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            f"SELECT * FROM bookings WHERE status='cancelled' AND approver IN ({marks}) "
            "AND cancel_notified_at IS NULL ORDER BY id",
            WEB_CANCELLERS,
        ).fetchall()
        return [dict(r) for r in rows]


WEB_DOCS_READY = "web_docs_ready"  # need_documents → details added on the web; the bot retries the booking
WEB_ONLY = "web_only"  # confirmed_via: booked from the page, reported only there (no Slack to the traveller)


def confirm_from_web(row_id: int, slack_user: str, via: str = "web") -> bool:
    """awaiting_confirm → web_confirmed, only for the requester. True if this call did it.
    `via` = WEB_ONLY when the booking stays on the web page from start to ticket."""
    with _lock, _conn() as c:
        cur = c.execute(
            "UPDATE bookings SET status=?, approver=?, approval_ts=?, confirmed_via=? "
            "WHERE id=? AND slack_user=? AND status='awaiting_confirm'",
            (WEB_CONFIRMED, slack_user, _now(), via, row_id, slack_user),
        )
        return cur.rowcount == 1


def web_confirmed(status: str = WEB_CONFIRMED) -> list[dict]:
    """Rows confirmed on the /book page that the Slack bot hasn't started booking
    (or, with status=WEB_DOCS_READY, rows whose missing details were added there)."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT * FROM bookings WHERE status=? ORDER BY id", (status,)).fetchall()
        return [dict(r) for r in rows]


def mark_cancel_notified(row_id: int) -> None:
    update(row_id, cancel_notified_at=_now())


def get(row_id: int) -> dict | None:
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM bookings WHERE id=?", (row_id,)).fetchone()
        return dict(row) if row else None


def by_request_key(key: str) -> dict | None:
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM bookings WHERE request_key=?", (key,)).fetchone()
        return dict(row) if row else None


def claim_decision(row_id: int, actor: str, decision: str) -> bool:
    """Atomically transition a row from 'awaiting_confirm' to the decision.

    The valid decisions are 'confirmed' or 'cancelled'. Returns True if this
    call made the change (first click wins); False if the row was already
    decided, preventing double-booking from repeated button clicks, Slack
    event retries, or race conditions.
    """
    assert decision in ("confirmed", "cancelled")
    with _lock, _conn() as c:
        cur = c.execute(
            "UPDATE bookings SET status=?, approver=?, approval_ts=? "
            "WHERE id=? AND status='awaiting_confirm'",
            (decision, actor, _now(), row_id),
        )
        return cur.rowcount == 1


def claim_booking_start(row_id: int) -> bool:
    """Atomically transition a row from 'confirmed' → 'booking_started'.

    Returns True if this call made the change. Used by `agent.confirm()` to
    guarantee that even if two threads race (restart + resume, Slack retry
    after a lost ack, etc.) only one of them will actually call
    LetsFG's `book_flight`. If the row already has a `booking_ref` this
    returns False and the caller must skip booking and reuse the ref.
    """
    with _lock, _conn() as c:
        cur = c.execute(
            "UPDATE bookings SET status='booking_started' "
            "WHERE id=? AND status='confirmed' AND booking_ref IS NULL",
            (row_id,),
        )
        return cur.rowcount == 1


def transition(row_id: int, from_status: str, to_status: str) -> bool:
    """Atomic status change; True only for the caller that made it (no booking_ref yet)."""
    with _lock, _conn() as c:
        cur = c.execute(
            "UPDATE bookings SET status=? WHERE id=? AND status=? AND booking_ref IS NULL",
            (to_status, row_id, from_status),
        )
        return cur.rowcount == 1


def claim_status(row_id: int, from_statuses, to_status: str) -> bool:
    """Atomic status change from any of `from_statuses`; True only for the caller that made it."""
    froms = tuple(from_statuses)
    marks = ",".join("?" for _ in froms)
    with _lock, _conn() as c:
        cur = c.execute(
            f"UPDATE bookings SET status=? WHERE id=? AND status IN ({marks})",
            (to_status, row_id, *froms),
        )
        return cur.rowcount == 1


# --- need_info log: which airlines / fares ask for which passenger fields ----

_DOC_WORDS = ("passport", "nationality", "document", "identity")


def _ensure_need_info(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS need_info_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, booking_id INTEGER, "
        "airline TEXT, airline_name TEXT, fare_type TEXT, route TEXT, domestic INTEGER, "
        "price REAL, currency TEXT, fields TEXT, http_status INTEGER, error TEXT)"
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_need_info_airline ON need_info_log(airline)")


def log_need_info(
    *,
    booking_id,
    airline,
    airline_name,
    fare_type,
    route,
    domestic,
    price,
    currency,
    fields,
    http_status=None,
    error=None,
) -> None:
    """One row per LetsFG need_info answer. Field NAMES only, never values."""
    with _lock, _conn() as c:
        _ensure_need_info(c)
        c.execute(
            "INSERT INTO need_info_log (created_at, booking_id, airline, airline_name, fare_type, "
            "route, domestic, price, currency, fields, http_status, error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                _now(),
                booking_id,
                airline,
                airline_name,
                fare_type,
                route,
                None if domestic is None else int(bool(domestic)),
                price,
                currency,
                json.dumps(sorted(set(map(str, fields)))),
                http_status,
                error,
            ),
        )


def passport_history(airline: str | None, fare_type: str | None = None) -> str | None:
    """Has this airline asked for passport/document fields before?

    "fare" = same airline and fare type, "airline" = same airline (other or
    unknown fare type), None = never seen."""
    if not airline:
        return None
    with _lock, _conn() as c:
        _ensure_need_info(c)
        rows = c.execute("SELECT fare_type, fields FROM need_info_log WHERE airline=?", (airline,)).fetchall()
    seen = None
    for ft, fields in rows:
        try:
            names = json.loads(fields or "[]")
        except ValueError:
            names = []
        if not any(w in str(n).lower() for n in names for w in _DOC_WORDS):
            continue
        if fare_type and ft == fare_type:
            return "fare"
        seen = "airline"
    return seen


# --- provider restrictions per traveller -------------------------------------

PASSPORT_REQUIRED = "passport_required"


def _ensure_restrictions(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS provider_restrictions ("
        "slack_user TEXT NOT NULL, provider TEXT NOT NULL, restriction TEXT NOT NULL, "
        "fields TEXT, source TEXT, created_at TEXT, updated_at TEXT, "
        "PRIMARY KEY (slack_user, provider, restriction))"
    )


def record_restriction(slack_user, provider, restriction, *, fields=(), source="") -> None:
    """Remember a provider rule for one traveller (field NAMES only)."""
    if not slack_user:
        return
    now = _now()
    with _lock, _conn() as c:
        _ensure_restrictions(c)
        c.execute(
            "INSERT INTO provider_restrictions (slack_user, provider, restriction, fields, source, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(slack_user, provider, restriction) DO UPDATE SET "
            "fields=excluded.fields, source=excluded.source, updated_at=excluded.updated_at",
            (
                slack_user,
                provider,
                restriction,
                json.dumps(list(dict.fromkeys(map(str, fields)))),
                source,
                now,
                now,
            ),
        )


def get_restriction(slack_user, provider, restriction) -> dict | None:
    if not slack_user:
        return None
    with _lock, _conn() as c:
        _ensure_restrictions(c)
        r = c.execute(
            "SELECT fields, source, created_at FROM provider_restrictions "
            "WHERE slack_user=? AND provider=? AND restriction=?",
            (slack_user, provider, restriction),
        ).fetchone()
    if not r:
        return None
    try:
        fields = json.loads(r[0] or "[]")
    except ValueError:
        fields = []
    return {"fields": fields, "source": r[1], "created_at": r[2]}


def passport_airlines_for_user(slack_user) -> set:
    """Distinct airlines whose need_info asked this traveller for passport fields."""
    return set(passport_requests_for_user(slack_user))


def passport_requests_for_user(slack_user) -> dict:
    """airline → field names it asked this traveller for (passport requests only)."""
    with _lock, _conn() as c:
        _ensure_need_info(c)
        rows = c.execute(
            "SELECT n.airline, n.fields FROM need_info_log n JOIN bookings b ON b.id = n.booking_id "
            "WHERE b.slack_user=?",
            (slack_user,),
        ).fetchall()
    out: dict = {}
    for airline, fields in rows:
        try:
            names = json.loads(fields or "[]")
        except ValueError:
            names = []
        if airline and any("passport" in str(n).lower() for n in names):
            seen = out.setdefault(airline, [])
            seen += [n for n in names if n not in seen]
    return out


def unfinished_bookings() -> list[dict]:
    """Rows with a booking_ref but no terminal status — used on startup to
    resume polling after a restart."""
    terminal = (
        "completed",
        "failed",
        "cancelled",
        "timeout",
        "approval_expired",
        "needs_attention",
        "not_started",
        "expired",
        "payment_blocked",
    )
    placeholders = ",".join("?" for _ in terminal)
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            f"SELECT * FROM bookings WHERE booking_ref IS NOT NULL AND status NOT IN ({placeholders})",
            terminal,
        ).fetchall()
        return [dict(r) for r in rows]


def quote_age_minutes(row: dict) -> float | None:
    """Minutes since the fare on the row's confirmation card was quoted (None if unknown).
    Rows from before quoted_at existed fall back to created_at."""
    stamp = row.get("quoted_at") or row.get("created_at")
    try:
        return (datetime.now() - datetime.fromisoformat(stamp)).total_seconds() / 60
    except (TypeError, ValueError):
        return None


def timed_out_bookings(within_hours: float) -> list[dict]:
    """Rows that stopped polling at 'timeout' (a booking_ref, no final status from
    LetsFG yet), created in the last `within_hours`: re-checked until LetsFG settles them."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT * FROM bookings WHERE status='timeout' AND booking_ref IS NOT NULL "
            "AND datetime(created_at) > datetime('now', 'localtime', ?) ORDER BY id",
            (f"-{float(within_hours)} hours",),
        ).fetchall()
        return [dict(r) for r in rows]


def recent_pending_for(slack_user: str, request: str, within_seconds: int = 300) -> dict | None:
    """Look for a near-duplicate still in flight. Used by duplicate-request protection."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        row = c.execute(
            "SELECT * FROM bookings WHERE slack_user=? AND request=? "
            "AND status IN ('searching','awaiting_confirm','web_confirmed','confirmed','booking_started',"
            "'web_docs_ready','awaiting_approval','awaiting_payment') "
            "AND datetime(created_at) > datetime('now', ?) "
            "ORDER BY id DESC LIMIT 1",
            (slack_user, request, f"-{within_seconds} seconds"),
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# AI usage tracking
# ---------------------------------------------------------------------------


# Approximate public pricing in USD per 1M tokens, for cost estimation only.
# These are intentionally conservative; update if your billing diverges.
# USD per million tokens, Claude API list prices (platform.claude.com/pricing), checked 2026-12-05.
# cache_write is the 5-minute write (1.25x input). Matched on the model id, most specific first, so
# claude-sonnet-5-5 isn't priced as claude-sonnet-5. A model not listed has no known price.
def _p(i, o, cr, cw):
    return {"input": i, "output": o, "cache_read": cr, "cache_write": cw}


_PRICING_PER_MTOK = (
    ("claude-fable-5-2", _p(8.00, 40.00, 0.20, 10.00)),
    ("claude-fable-5-1", _p(10.00, 50.00, 0.25, 12.50)),
    ("claude-fable-5", _p(10.00, 50.00, 1.00, 12.50)),
    ("claude-opus-5-5", _p(4.00, 20.00, 0.20, 5.00)),
    ("claude-opus-5", _p(5.00, 25.00, 0.50, 6.25)),
    ("claude-opus-4-8", _p(5.00, 25.00, 0.50, 6.25)),
    ("claude-opus-4-7", _p(5.00, 25.00, 0.50, 6.25)),
    ("claude-opus-4-6", _p(5.00, 25.00, 0.50, 6.25)),
    ("claude-sonnet-5-5", _p(2.00, 10.00, 0.10, 2.50)),
    ("claude-sonnet-5", _p(2.00, 10.00, 0.20, 2.50)),
    ("claude-sonnet-4-6", _p(3.00, 15.00, 0.30, 3.75)),
    ("claude-haiku-5-5", _p(0.10, 0.50, 0.01, 0.125)),
    ("claude-haiku-4-5", _p(1.00, 5.00, 0.10, 1.25)),
)
# Claude Haiku 5.5 has a second rate card for prompts over 100K tokens.
_LONG_PROMPT = {"claude-haiku-5-5": (100_000, _p(0.50, 2.50, 0.05, 0.625))}


def _price_key(model: str) -> str | None:
    m = (model or "").lower()
    m = m[m.find("claude-") :] if "claude-" in m else m  # anthropic.claude-…, us.anthropic.claude-…
    for key, _ in _PRICING_PER_MTOK:
        if m.startswith(key):
            return key
    return None


def _price_tier(model: str) -> dict | None:
    key = _price_key(model)
    return dict(_PRICING_PER_MTOK)[key] if key else None


def price_known(model: str) -> bool:
    """True when estimate_cost_usd has a list price for this model (else it returns 0.0)."""
    return _price_key(model) is not None


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> float:
    key = _price_key(model)
    if not key:
        return 0.0
    tier = dict(_PRICING_PER_MTOK)[key]
    long = _LONG_PROMPT.get(key)
    if long and input_tokens + cache_read_tokens + cache_creation_tokens > long[0]:
        tier = long[1]
    cost = (
        input_tokens * tier["input"]
        + output_tokens * tier["output"]
        + cache_read_tokens * tier["cache_read"]
        + cache_creation_tokens * tier["cache_write"]
    ) / 1_000_000.0
    return round(cost, 6)


def record_ai_usage(
    *,
    booking_id: int | None,
    provider: str,
    model: str,
    task_kind: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    duration_ms: int | None = None,
    fallback_reason: str | None = None,
    fallback_detail: str | None = None,
) -> int:
    """Insert one row into ai_usage. Returns the new row id."""
    est = estimate_cost_usd(
        model,
        input_tokens,
        output_tokens,
        cache_read_tokens,
        cache_creation_tokens,
    )
    if provider in ("local", "rule"):
        est = 0.0  # LOCAL_LLM_* model on this machine, or booking_rule in Python
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO ai_usage ("
            "created_at, booking_id, provider, model, task_kind, "
            "input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, "
            "est_cost_usd, duration_ms, fallback_reason, fallback_detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                _now(),
                booking_id,
                provider,
                model,
                task_kind,
                int(input_tokens or 0),
                int(output_tokens or 0),
                int(cache_read_tokens or 0),
                int(cache_creation_tokens or 0),
                est,
                duration_ms,
                fallback_reason,
                fallback_detail,
            ),
        )
        row_id = cur.lastrowid
    from traveldesk import activity  # it imports this module

    activity.record_ai(
        provider=provider,
        model=model,
        task_kind=task_kind,
        input_tokens=int(input_tokens or 0),
        output_tokens=int(output_tokens or 0),
        duration_ms=duration_ms,
        fallback_reason=fallback_reason,
        fallback_detail=fallback_detail,
        cache_read_tokens=int(cache_read_tokens or 0),
        cache_creation_tokens=int(cache_creation_tokens or 0),
        cost_usd=est if provider == "local" or price_known(model) else None,
    )
    return row_id


def save_request_timing(row: dict) -> None:
    """Insert or update one search's stage timings, keyed by request_id."""
    cols = [n for n, _ in _REQUEST_TIMING_COLUMNS if n not in ("id", "created_at")]
    values = [row.get(n) for n in cols]
    updates = ", ".join(f"{n}=excluded.{n}" for n in cols if n != "request_id")
    with _lock, _conn() as c:
        c.execute(
            f"INSERT INTO request_timings (created_at, {', '.join(cols)}) "
            f"VALUES (?, {', '.join('?' for _ in cols)}) "
            f"ON CONFLICT(request_id) DO UPDATE SET {updates}",
            [_now(), *values],
        )


def usage_for_booking(booking_id: int) -> list[dict]:
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT * FROM ai_usage WHERE booking_id=? ORDER BY id",
            (booking_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def usage_totals() -> dict:
    """Aggregate totals across all AI calls, for quick cost reporting."""
    with _lock, _conn() as c:
        c.row_factory = sqlite3.Row
        row = c.execute(
            "SELECT COUNT(*) AS calls, "
            "COALESCE(SUM(input_tokens),0) AS input_tokens, "
            "COALESCE(SUM(output_tokens),0) AS output_tokens, "
            "COALESCE(SUM(est_cost_usd),0) AS est_cost_usd "
            "FROM ai_usage"
        ).fetchone()
        return dict(row)
