"""Old confirmation cards re-price instead of booking a stale fare, and bookings
that hit POLL_MAX_MINUTES ('timeout') keep being checked until LetsFG settles them."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from traveldesk import config
from traveldesk.slack import app as bot_app
from traveldesk.storage import db
from traveldesk.web import booking as web_booking
from traveldesk.web.errors import BookingError

USER = "UEMP1"
PICK = {
    "status": "picked",
    "search_id": "S1",
    "offer_id": "O1",
    "summary": "QP 1101 DEL→BOM",
    "price": 5200,
    "currency": "INR",
    "origin": "DEL",
    "destination": "BOM",
    "depart_date": "2026-12-05",
    "signature": [["QP", "1101", "DEL", "BOM", "2026-12-05T07:10"]],
}


@pytest.fixture
def client():
    c = MagicMock()
    c.conversations_open.side_effect = lambda users: {"channel": {"id": f"D-{users}"}}
    c.chat_postMessage.return_value = {"ts": "5.0"}
    return c


@pytest.fixture
def threads(monkeypatch):
    started = []
    monkeypatch.setattr(
        bot_app.threading,
        "Thread",
        lambda target=None, args=(), kwargs=None, **_k: SimpleNamespace(
            start=lambda: started.append((target, args, kwargs or {}))
        ),
    )
    return started


@pytest.fixture(autouse=True)
def no_passenger_form(monkeypatch):
    monkeypatch.setattr(bot_app, "_request_passenger_details", lambda *a, **k: False)
    monkeypatch.setattr(config, "CONFIRM_CARD_MINUTES", 20.0)


def card_row(minutes_old: float) -> int:
    rid, _ = db.new_request(USER, "DEL to BOM", "claude")
    db.update(rid, status="awaiting_confirm", price=5200, currency="INR", details=PICK)
    quoted = (datetime.now() - timedelta(minutes=minutes_old)).isoformat(timespec="seconds")
    db.update(rid, quoted_at=quoted)
    return rid


def click(client, rid):
    body = {
        "user": {"id": USER},
        "channel": {"id": "D-UEMP1"},
        "container": {"channel_id": "D-UEMP1", "message_ts": "9.0"},
        "message": {"ts": "9.0", "blocks": [{"type": "actions"}]},
    }
    bot_app._handle_decision(body, client, {"value": json.dumps({"row": rid})}, "confirmed")


def texts(client):
    return [c.kwargs.get("text", "") for c in client.chat_postMessage.call_args_list]


# --- stale confirmation cards --------------------------------------------------


def test_new_card_records_when_the_fare_was_quoted():
    rid, _ = db.new_request(USER, "DEL to BOM", "claude")
    assert db.get(rid)["quoted_at"] is None
    db.update(rid, status="awaiting_confirm", details=PICK)
    age = db.quote_age_minutes(db.get(rid))
    assert age is not None and age < 1


def test_fresh_card_books(client, threads):
    rid = card_row(5)
    click(client, rid)
    assert db.get(rid)["status"] == "confirmed"
    assert threads[0][0] is bot_app.run_booking


def test_stale_card_reprices_instead_of_booking(client, threads):
    rid = card_row(45)
    click(client, rid)
    assert db.get(rid)["status"] == "expired"
    target, _args, kwargs = threads[0]
    assert target is bot_app.reprice_and_reconfirm and kwargs == {"retry": False, "stale": True}
    assert all(t[0] is not bot_app.run_booking for t in threads)
    assert any("re-checking the price" in t for t in texts(client))
    card = client.chat_update.call_args.kwargs
    assert "Fare too old" in json.dumps(card["blocks"])


def test_stale_card_double_click_reprices_once(client, threads):
    rid = card_row(45)
    click(client, rid)
    click(client, rid)
    assert [t[0] for t in threads] == [bot_app.reprice_and_reconfirm]


def test_card_expiry_can_be_turned_off(client, threads, monkeypatch):
    monkeypatch.setattr(config, "CONFIRM_CARD_MINUTES", 0)
    rid = card_row(600)
    click(client, rid)
    assert threads[0][0] is bot_app.run_booking


def test_reprice_of_a_stale_card_says_why(client, monkeypatch):
    rid = card_row(45)
    same = {
        "id": "O-NEW",
        "price_total": 5200,
        "currency": "INR",
        "owner_airline": "QP",
        "outbound": {
            "segments": [
                {
                    "airline": "QP",
                    "airline_name": "Akasa Air",
                    "flight_no": "1101",
                    "origin": "DEL",
                    "destination": "BOM",
                    "departure": "2026-12-05T07:10:00",
                    "arrival": "2026-12-05T09:20:00",
                }
            ]
        },
    }
    monkeypatch.setattr(
        bot_app.letsfg_rest,
        "search_flights",
        lambda *a, **k: {"status": "ok", "search_id": "S2", "offers": [same], "currency": "INR"},
    )
    bot_app.reprice_and_reconfirm(client, rid, USER, "D-UEMP1", PICK, {}, retry=False, stale=True)
    posted = json.dumps([c.kwargs.get("blocks") for c in client.chat_postMessage.call_args_list])
    assert "too old to book" in posted and "saved passport details" not in posted


def test_web_confirm_refuses_a_stale_card():
    rid = card_row(45)
    with pytest.raises(BookingError) as e:
        web_booking.confirm_on_web(rid, USER)
    assert e.value.status == 409 and "re-check the price" in e.value.message
    assert db.get(rid)["status"] == "awaiting_confirm"
    db.update(rid, status="cancelled")


# --- timed-out bookings keep being checked ---------------------------------------


class Agent:
    answer: dict = {}
    calls: list = []

    @classmethod
    def booking_status(cls, booking_ref, **_kw):
        cls.calls.append(booking_ref)
        return dict(cls.answer)


@pytest.fixture
def agent(monkeypatch):
    Agent.calls = []
    monkeypatch.setattr(bot_app.agent_factory, "get_agent", lambda: Agent)
    monkeypatch.setattr(bot_app, "_mirror_to_ops", lambda *a, **k: None)
    monkeypatch.setattr(bot_app, "_track_in_ops", lambda *a, **k: None)
    return Agent


def timed_out_row(ref: str, hours_old: float = 1) -> int:
    rid, _ = db.new_request(USER, f"DEL to BOM {ref}", "claude")
    created = (datetime.now() - timedelta(hours=hours_old)).isoformat(timespec="seconds")
    db.update(rid, status="timeout", booking_ref=ref, details=PICK, created_at=created)
    return rid


def test_ticket_issued_after_timeout_is_recorded(client, agent):
    rid = timed_out_row("BK-LATE")
    agent.answer = {"status": "completed", "pnr": "PNR123", "total": 5200, "currency": "INR"}
    assert bot_app.recheck_timed_out(client) >= 1
    row = db.get(rid)
    assert row["status"] == "completed" and row["pnr"] == "PNR123" and row["payment_status"] == "paid"
    assert any("PNR123" in t for t in texts(client))
    # Settled: the next sweep leaves it alone.
    agent.calls.clear()
    bot_app.recheck_timed_out(client)
    assert "BK-LATE" not in agent.calls


def test_timed_out_booking_still_in_progress_stays_timeout(client, agent):
    rid = timed_out_row("BK-SLOW")
    agent.answer = {"status": "booking_in_progress"}
    bot_app.recheck_timed_out(client)
    assert db.get(rid)["status"] == "timeout"
    assert "BK-SLOW" in agent.calls
    db.update(rid, status="cancelled")


def test_failure_after_timeout_is_reported(client, agent):
    rid = timed_out_row("BK-FAIL")
    agent.answer = {"status": "failed", "message": "airline refused"}
    bot_app.recheck_timed_out(client)
    assert db.get(rid)["status"] == "failed"
    assert any("airline refused" in t for t in texts(client))


def test_old_timed_out_booking_is_no_longer_checked(client, agent, monkeypatch):
    monkeypatch.setattr(config, "TIMEOUT_RECHECK_HOURS", 72)
    rid = timed_out_row("BK-OLD", hours_old=100)
    agent.answer = {"status": "completed", "pnr": "X"}
    bot_app.recheck_timed_out(client)
    assert "BK-OLD" not in agent.calls and db.get(rid)["status"] == "timeout"
    db.update(rid, status="cancelled")


def test_timeout_message_says_it_keeps_checking(client, agent, monkeypatch):
    monkeypatch.setattr(config, "POLL_MAX_MINUTES", 0)
    rid = timed_out_row("BK-WAIT")
    db.update(rid, status="booking_started")
    bot_app.watch_booking(client, rid, "D-UEMP1", "BK-WAIT")
    assert db.get(rid)["status"] == "timeout"
    assert any("keep checking" in t for t in texts(client))
    db.update(rid, status="cancelled")


def test_web_page_keeps_polling_a_timed_out_booking():
    rid = timed_out_row("BK-PAGE")
    out = web_booking.booking_status(rid, USER)
    assert not out["final"] and "Still checking" in out["message"]
    db.update(rid, status="cancelled")
