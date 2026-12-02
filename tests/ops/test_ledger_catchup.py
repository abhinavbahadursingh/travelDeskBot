"""Completed bot bookings missed by the ledger (no FX rate at ticket time) are recorded later."""

import json

from sqlalchemy import func, select

from traveldesk import config
from traveldesk.ops import legacy
from traveldesk.ops.models import Booking
from traveldesk.storage import db


def completed_eur_row(ref):
    rid, _ = db.new_request("UEMP1", "DEL to CDG", "claude")
    status = {"status": "completed", "pnr": "PNRX", "charged_amount": 200.0, "currency": "EUR"}
    db.update(rid, status="completed", booking_ref=ref, pnr="PNRX", price=200.0, currency="EUR",
              charged_amount=200.0, details=json.dumps(status))  # fmt: skip
    return rid


def test_catch_up_records_what_was_missed_once(ops_session, fx_api):
    fx_api["fail"] = True
    rid = completed_eur_row("BK-EUR-1")
    assert legacy.mirror_legacy_id(rid) is None  # no rate at ticket time
    fx_api["fail"], fx_api["rate"] = False, 90.0
    assert legacy.catch_up(config.DATABASE_PATH) == 1
    with ops_session() as s:
        b = s.scalars(select(Booking).where(Booking.supplier_ref == "BK-EUR-1")).one()
        assert b.fare_paise == 1_800_000 and b.original_currency == "EUR"
    assert legacy.catch_up(config.DATABASE_PATH) == 0  # already recorded
    with ops_session() as s:
        assert (
            s.scalar(select(func.count()).select_from(Booking).where(Booking.supplier_ref == "BK-EUR-1")) == 1
        )
    db.update(rid, status="cancelled")


def test_catch_up_still_offline_records_nothing(ops_session, fx_api):
    fx_api["fail"] = True
    rid = completed_eur_row("BK-EUR-2")
    assert legacy.catch_up(config.DATABASE_PATH) == 0
    db.update(rid, status="cancelled")


def test_pending_non_inr_booking_gets_a_converted_debit(ops_session, fx_api):
    fx_api["rate"] = 84.0
    rid, _ = db.new_request("UEMP1", "DEL to JFK", "claude")
    db.update(rid, status="booking_started", booking_ref="BK-USD-P", price=500.0, currency="USD",
              details={"price": 500.0, "currency": "USD", "origin": "DEL", "destination": "JFK"})  # fmt: skip
    bid = legacy.track_legacy_id(rid, "pending")
    with ops_session() as s:
        b = s.get(Booking, bid)
        assert b.fare_paise == 4_200_000 and b.original_currency == "USD"
    db.update(rid, status="cancelled")
