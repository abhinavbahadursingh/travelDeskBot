"""Trips and their event log, in the bot's SQLite file (config.DATABASE_PATH).

  trips        one row per planned trip: the public plan JSON, the private state
               (understanding, raw offers, ids needed to book), status, owner
  trip_events  everything that happened to a trip, in order: the planning steps
               streamed to the page, questions, refinements, holds, price drops,
               bookings. The page's SSE stream reads this table, so a stream
               opened in another process (the Slack bot plans, the web service
               streams) still sees every event.

Tables are created on first use, like storage.db does for bookings.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from datetime import datetime

from traveldesk import config

_lock = threading.Lock()
_changed = threading.Condition()  # wakes this process's streams when an event is added

# Trip statuses
PLANNING, QUESTION, PLANNED, FAILED = "planning", "question", "planned", "failed"
BOOKING, BOOKED = "booking", "booked"
LOCKED = "locked"  # final: no changes until unlocked; the cart is what gets booked

_TRIP_COLUMNS = [
    ("id", "TEXT PRIMARY KEY"),
    ("user_id", "TEXT NOT NULL"),  # Slack member id, as everywhere else
    ("status", "TEXT NOT NULL"),
    ("source", "TEXT NOT NULL"),  # web | slack
    ("request", "TEXT NOT NULL"),  # what the traveller asked, answers included
    ("plan_json", "TEXT"),  # the public plan (plan.shape.Plan)
    ("state_json", "TEXT"),  # private: understanding, raw offers, booking ids
    ("run", "INTEGER NOT NULL DEFAULT 0"),  # planning runs so far (start, answer, refine)
    ("slack_channel", "TEXT"),
    ("slack_ts", "TEXT"),  # the trip's Slack thread, when it came from Slack
    ("created_at", "TEXT NOT NULL"),
    ("updated_at", "TEXT NOT NULL"),
]
_EVENT_COLUMNS = [
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("trip_id", "TEXT NOT NULL"),
    ("run", "INTEGER NOT NULL"),
    ("kind", "TEXT NOT NULL"),
    ("data_json", "TEXT"),
    ("created_at", "TEXT NOT NULL"),
]


def _conn():
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    for table, cols in (("trips", _TRIP_COLUMNS), ("trip_events", _EVENT_COLUMNS)):
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (" + ", ".join(f"{n} {t}" for n, t in cols) + ")")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trips_user ON trips(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trip_events_trip ON trip_events(trip_id, id)")
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row(r) -> dict | None:
    if r is None:
        return None
    out = dict(r)
    out["plan"] = json.loads(out.pop("plan_json") or "null")
    out["state"] = json.loads(out.pop("state_json") or "{}")
    return out


def create(user_id: str, request: str, source: str = "web") -> dict:
    trip_id = secrets.token_urlsafe(9)
    now = _now()
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO trips (id, user_id, status, source, request, state_json, run, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (trip_id, user_id, PLANNING, source, request, "{}", 0, now, now),
        )
    return get(trip_id)


def get(trip_id: str) -> dict | None:
    with _lock, _conn() as c:
        return _row(c.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())


def update(trip_id: str, **fields) -> None:
    if "plan" in fields:
        fields["plan_json"] = json.dumps(fields.pop("plan"), ensure_ascii=False)
    if "state" in fields:
        fields["state_json"] = json.dumps(fields.pop("state"), ensure_ascii=False, default=str)
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _conn() as c:
        c.execute(f"UPDATE trips SET {cols} WHERE id = ?", (*fields.values(), trip_id))


def claim_run(trip_id: str, from_statuses: tuple[str, ...]) -> int | None:
    """Start a planning run if the trip is in one of `from_statuses`: the new run
    number, or None when another run (or a booking) has it."""
    marks = ",".join("?" * len(from_statuses))
    with _lock, _conn() as c:
        cur = c.execute(
            f"UPDATE trips SET status = ?, run = run + 1, updated_at = ? WHERE id = ? AND status IN ({marks})",
            (PLANNING, _now(), trip_id, *from_statuses),
        )
        if cur.rowcount != 1:
            return None
        return c.execute("SELECT run FROM trips WHERE id = ?", (trip_id,)).fetchone()["run"]


def by_slack_thread(user_id: str, channel: str, ts: str) -> dict | None:
    with _lock, _conn() as c:
        return _row(
            c.execute(
                "SELECT * FROM trips WHERE user_id = ? AND slack_channel = ? AND slack_ts = ?",
                (user_id, channel, ts),
            ).fetchone()
        )


def watched() -> list[dict]:
    """Trips whose price is being watched (a hold) or whose stay waits to be booked."""
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT * FROM trips WHERE status IN (?,?,?,?) ORDER BY updated_at",
            (PLANNED, LOCKED, BOOKING, BOOKED),
        ).fetchall()
    out = [_row(r) for r in rows]
    return [
        t for t in out if (t["state"].get("hold") or {}).get("watching") or t["state"].get("stay_booking")
    ]


# --- events -----------------------------------------------------------------------


def add_event(trip_id: str, run: int, kind: str, data: dict | None = None) -> int:
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO trip_events (trip_id, run, kind, data_json, created_at) VALUES (?,?,?,?,?)",
            (trip_id, run, kind, json.dumps(data or {}, ensure_ascii=False, default=str), _now()),
        )
        event_id = cur.lastrowid
    with _changed:
        _changed.notify_all()
    return event_id


def events(trip_id: str, *, after: int = 0, run: int | None = None) -> list[dict]:
    q, args = "SELECT * FROM trip_events WHERE trip_id = ? AND id > ?", [trip_id, after]
    if run is not None:
        q += " AND run >= ?"
        args.append(run)
    with _lock, _conn() as c:
        rows = c.execute(q + " ORDER BY id", args).fetchall()
    return [
        {"id": r["id"], "run": r["run"], "kind": r["kind"], "data": json.loads(r["data_json"] or "{}")}
        for r in rows
    ]


def wait_for_events(timeout: float) -> None:
    """Block until an event is added in this process, or `timeout` passes (events
    added by another process are found by the caller's next read)."""
    with _changed:
        _changed.wait(timeout)
