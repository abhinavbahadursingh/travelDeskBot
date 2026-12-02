"""Mirror the legacy bot's ticketed bookings into the ops tables.

The legacy flow (Slack confirm → LetsFG → poll) is unchanged. When it reaches
`completed` with a PNR, `mirror_legacy_row` writes ops_requests → ops_bookings →
ops_ledger debit in one transaction. Safe to call any number of times per row.

Backfill existing rows:  python -m traveldesk.ops.legacy backfill
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any

from traveldesk.booking import flight_scope
from traveldesk.ops import db as ops_db
from traveldesk.ops import fx
from traveldesk.ops.models import Booking, BookingStatus
from traveldesk.ops.records import (
    booking_by_ref,
    create_request,
    record_booking,
    upsert_traveler,
    void_booking,
)
from traveldesk.ops.supplier.base import BookingResult
from traveldesk.ops.supplier.letsfg import offer_from_pick
from traveldesk.ops.units import IST, parse_local, to_paise, utcnow

log = logging.getLogger("traveldesk.ops.legacy")

# Facts from the legacy pick record worth keeping as the parsed request (no PII).
_PARSED_KEYS = (
    "origin",
    "destination",
    "return_from",
    "depart_date",
    "depart_at",
    "airline",
    "airline_name",
    "summary",
    "fare_type",
    "domestic",
    "airports",
    "search_id",
    "offer_id",
    "model",
    "signature",
)


def _details(row: dict) -> dict:
    d = row.get("details")
    if isinstance(d, dict):
        return d
    try:
        return json.loads(d) if d else {}
    except (TypeError, ValueError):
        return {}


def _legacy_created_at(value: Any) -> datetime | None:
    # The bot writes naive *machine-local* time (datetime.now()); astimezone() reads it that way.
    try:
        return datetime.fromisoformat(str(value)).astimezone(UTC)
    except (TypeError, ValueError):
        return None


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _booking_day(row: dict) -> date:
    """The booking's date in IST (its FX rate day): when the request was made."""
    created = _legacy_created_at(row.get("created_at"))
    return (created or utcnow()).astimezone(IST).date()


def _to_paise(row: dict, amount: Any, currency: str) -> tuple[int, fx.Conversion | None]:
    """INR paise for the ledger (+ the conversion when it wasn't INR). Raises fx.FxUnavailable."""
    if currency == "INR":
        return to_paise(amount), None
    conv = fx.to_inr(amount, currency, _booking_day(row))
    return conv.paise, conv


def mirror_legacy_row(row: dict, profile: dict | None = None, *, pick: dict | None = None) -> int | None:
    """Mirror one legacy `bookings` row. Returns the ops booking id, or None when not mirrorable yet.

    Only rows that are `completed` with a PNR and a LetsFG booking ref are mirrored.
    `pick` is the pick record (route, depart_at…). On completion the bot overwrites
    `details` with the poll status, so the caller passes the pick it read just before;
    without it, `details` is used (route/time may then be unknown).
    `profile` is the traveller profile (traveller_profile.load) — optional; without it the
    traveller row is created from the Slack id alone.
    """
    if row.get("status") != "completed" or not row.get("pnr") or not row.get("booking_ref"):
        return None
    status_details = _details(row)
    d = {**status_details, **(pick or {})}
    if "charged_amount" in status_details:
        d["charged_amount"] = status_details["charged_amount"]
    amount = row.get("charged_amount")
    if amount in (None, ""):
        amount = d.get("charged_amount")
    if amount not in (None, ""):
        # What LetsFG charged is in the status answer's currency (a pay link can charge
        # in another currency than the fare was shown in).
        currency = status_details.get("currency") or d.get("currency") or row.get("currency")
    else:
        amount = row.get("price") or d.get("price")
        currency = (pick or {}).get("currency") or row.get("currency") or d.get("currency")
    if amount in (None, ""):
        log.warning("legacy booking %s has no amount; not mirrored", row.get("id"))
        return None
    currency = str(currency or "INR").upper()
    try:
        fare, conv = _to_paise(row, amount, currency)
    except fx.FxUnavailable as e:
        log.warning("legacy booking %s not mirrored yet (the catch-up job retries): %s", row.get("id"), e)
        return None

    result = BookingResult(
        state="ticketed",
        supplier_ref=str(row["booking_ref"]),
        pnr=str(row["pnr"]),
        fare_paise=fare,
    )
    return _write(row, profile, d, result, conv)


def _write(
    row: dict, profile: dict | None, d: dict, result: BookingResult, conv: fx.Conversion | None = None
) -> int:
    """request → traveller → booking (+ debit as its state requires), in one transaction."""
    origin = str(d.get("origin") or (d.get("airports") or [""])[0] or "").upper()
    depart_tz = IST if d.get("domestic") else flight_scope.airport_tz(origin)
    route = (
        "-".join(d.get("airports") or []) or "-".join(x for x in (origin, d.get("destination")) if x) or "?"
    )

    depart_at = parse_local(d.get("depart_at"), tz=depart_tz) if depart_tz else None

    with ops_db.session_scope() as s:
        req = create_request(
            s,
            slack_user=row.get("slack_user") or "?",
            raw_text=row.get("request") or "",
            parsed={k: d[k] for k in _PARSED_KEYS if k in d},
            legacy_booking_id=int(row["id"]),
            created_at=_legacy_created_at(row.get("created_at")),
        )
        traveler = None
        if row.get("slack_user"):
            p = profile or {}
            name = " ".join(x for x in (p.get("given_name"), p.get("family_name")) if x) or row["slack_user"]
            traveler = upsert_traveler(
                s,
                slack_id=row["slack_user"],
                name=name,
                email=p.get("email"),
                phone=p.get("phone"),
                passport_number=p.get("passport_number"),
                passport_exp=_parse_date(p.get("passport_expiry")),
                meal_pref=p.get("meal_pref"),
                seat_pref=p.get("seat_pref"),
            )
        b: Booking = record_booking(
            s,
            req,
            supplier="letsfg",
            result=result,
            offer=offer_from_pick(d, route=route, depart_at=depart_at, fare_paise=result.fare_paise),
            traveler=traveler,
            route=route,
            depart_at=depart_at,
        )
        # Booked in INR → no conversion (and none left over from an earlier non-INR quote).
        b.original_currency = conv.currency if conv else None
        b.original_amount = conv.amount if conv else None
        b.fx_rate = conv.rate if conv else None
        b.fx_rate_date = conv.rate_date if conv else None
        return b.id


def _parse_utc(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)) if dt else None


def track_legacy_row(
    row: dict, state: str, profile: dict | None = None, *, pick: dict | None = None, reason: str = ""
) -> int | None:
    """Keep a single (bot) booking in step before its ticket, from the moment LetsFG accepts it.

    state: pending          — LetsFG accepted (and charged): booking + pending debit
           awaiting_payment — LetsFG gave a pay link: booking with the link and its expiry, no debit
           failed/cancelled — ended before a ticket: booking failed/cancelled, any pending debit void
    The ticket itself is recorded by mirror_legacy_row (same booking ref → the same debit, confirmed).
    Returns the ops booking id, or None when there's nothing to track.
    """
    ref = row.get("booking_ref")
    if not ref:
        return None
    if state in ("failed", "cancelled"):
        with ops_db.session_scope() as s:
            b = booking_by_ref(s, "letsfg", str(ref))
            if b is None:
                return None
            void_booking(s, b, status=BookingStatus(state), reason=reason)
            return b.id
    if state not in ("pending", "awaiting_payment"):
        raise ValueError(f"unknown state {state!r}")
    d = {**_details(row), **(pick or {})}
    amount = row.get("price") or d.get("price")
    if amount in (None, ""):
        log.warning("legacy booking %s has no price; not tracked", row.get("id"))
        return None
    currency = str((pick or {}).get("currency") or row.get("currency") or d.get("currency") or "INR").upper()
    try:
        fare, conv = _to_paise(row, amount, currency)
    except fx.FxUnavailable as e:
        log.warning("legacy booking %s not tracked (recorded at the ticket instead): %s", row.get("id"), e)
        return None
    result = BookingResult(
        state=state,
        supplier_ref=str(ref),
        fare_paise=fare,
        pay_url=(row.get("pay_url") or d.get("pay_url") or d.get("approve_url"))
        if state == "awaiting_payment"
        else None,
        pay_expires_at=_parse_utc(row.get("pay_expires_at")) if state == "awaiting_payment" else None,
    )
    return _write(row, profile, d, result, conv)


def track_legacy_id(row_id: int, state: str, *, pick: dict | None = None, reason: str = "") -> int | None:
    """Called by the bot (guarded) when LetsFG accepts, asks for payment, or ends a booking."""
    from traveldesk.booking import traveller_profile
    from traveldesk.storage import db as legacy_db

    row = legacy_db.get(row_id)
    if not row:
        return None
    profile = None
    if state in ("pending", "awaiting_payment") and row.get("slack_user"):
        profile = traveller_profile.load(row["slack_user"])
    return track_legacy_row(row, state, profile, pick=pick, reason=reason)


def mirror_legacy_id(row_id: int, *, pick: dict | None = None) -> int | None:
    """Called by the bot right after it marks a row completed. Loads the row and profile itself."""
    from traveldesk.booking import traveller_profile
    from traveldesk.storage import db as legacy_db

    row = legacy_db.get(row_id)
    if not row:
        return None
    profile = traveller_profile.load(row["slack_user"]) if row.get("slack_user") else None
    return mirror_legacy_row(row, profile, pick=pick)


def catch_up(sqlite_path: str, days: int = 30) -> int:
    """Record completed bot bookings from the last `days` that aren't in the ledger yet
    (e.g. no FX rate when the ticket came). Returns how many were recorded."""
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM bookings WHERE status = 'completed' AND pnr IS NOT NULL "
                "AND booking_ref IS NOT NULL AND created_at >= ? ORDER BY id",
                (since,),
            )
        ]
    except sqlite3.OperationalError:  # no bot table in this database
        rows = []
    finally:
        conn.close()
    with ops_db.session_scope() as s:
        todo = [r for r in rows if booking_by_ref(s, "letsfg", str(r["booking_ref"])) is None]
    done = 0
    for r in todo:
        try:
            if mirror_legacy_id(int(r["id"])) is not None:
                done += 1
        except Exception:  # noqa: BLE001 — one row must not stop the rest
            log.exception("ledger catch-up failed for booking %s", r["id"])
    if done:
        log.info("ledger catch-up recorded %d booking(s)", done)
    return done


def backfill(sqlite_path: str) -> tuple[int, int]:
    """Mirror every completed legacy row. Returns (mirrored, skipped). No profiles: names = Slack ids."""
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [
            dict(r) for r in conn.execute("SELECT * FROM bookings WHERE status = 'completed' ORDER BY id")
        ]
    finally:
        conn.close()
    done = skipped = 0
    for r in rows:
        if mirror_legacy_row(r) is None:
            skipped += 1
        else:
            done += 1
    return done, skipped


def main(argv: list[str] | None = None) -> None:
    from traveldesk.ops.settings import get_settings

    ap = argparse.ArgumentParser(prog="python -m traveldesk.ops.legacy")
    ap.add_argument("command", choices=["backfill"])
    args = ap.parse_args(argv)
    if args.command == "backfill":
        url = get_settings().database_url
        if not url.startswith("sqlite:///"):
            raise SystemExit("backfill reads the legacy SQLite file; set DATABASE_PATH")
        done, skipped = backfill(url.removeprefix("sqlite:///"))
        print(f"mirrored {done} completed booking(s), skipped {skipped}")


if __name__ == "__main__":
    main()
