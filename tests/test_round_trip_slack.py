"""Round trips in Slack: the return question, two one-way tickets booked in order,
the partial-failure choices and the countdown. Slack, Claude and LetsFG are faked;
the dry-run tests run with DRY_RUN on, as the real bot would first."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from traveldesk import config
from traveldesk.agents import claude_agent
from traveldesk.slack import app as bot_app
from traveldesk.slack import round_trip as rt
from traveldesk.storage import db

TRAVELLER = {"given_name": "Test", "family_name": "User", "email": "t@e.st", "phone": "+910000000000"}
TRIP = {
    "trip_type": "round_trip",
    "depart_date": "2026-12-12",
    "return_date": "2026-12-15",
    "return_time_pref": "any",
    "flex_days": 0,
}


def leg(name, o, d, day, price, pnr_ref):
    return {
        "leg": name,
        "summary": f"6E {name} {o}→{d} {day}",
        "price": price,
        "currency": "INR",
        "search_id": f"S-{name}",
        "offer_id": f"O-{name}",
        "origin": o,
        "destination": d,
        "depart_date": day,
        "last_flight_date": day,
        "domestic": True,
        "_ref": pnr_ref,
    }


SPLIT_PICK = {
    "status": "picked",
    "provider": "claude",
    "fare_kind": "split",
    "trip": TRIP,
    "origin": "DEL",
    "destination": "BOM",
    "depart_date": "2026-12-12",
    "domestic": True,
    "legs": [
        leg("outbound", "DEL", "BOM", "2026-12-12", 6000, "BK-OUT"),
        leg("return", "BOM", "DEL", "2026-12-15", 6000, "BK-RET"),
    ],
    "summary": "6E outbound\n6E return",
    "price": 12000,
    "currency": "INR",
    "fare_choice": {
        "winner": "split",
        "reason": "saves_enough",
        "round_trip_price": 14200,
        "split_price": 12000,
        "saving": 2200,
        "threshold": 1420,
        "currency": "INR",
    },
}


class Agent:
    """pick returns `pick_result`; confirm/booking_status follow `outcomes`."""

    pick_result: dict = {}
    booked: list = []
    statuses: dict = {}

    @classmethod
    def pick(cls, request, traveller, **kw):
        cls.pick_kwargs = kw
        return dict(cls.pick_result)

    @classmethod
    def confirm(cls, picked, traveller, **kw):
        if config.DRY_RUN:
            return claude_agent.confirm(picked, traveller, **kw)
        cls.booked.append(picked["offer_id"])
        return {**picked, "status": "booking_in_progress", "booking_ref": picked["_ref"]}

    @classmethod
    def booking_status(cls, ref, **kw):
        return cls.statuses[ref]


class RunNow:
    """threading.Thread stand-in: the target runs on start(), in the test's thread."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **_):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture
def client(monkeypatch):
    Agent.booked, Agent.statuses = [], {}
    monkeypatch.setattr(bot_app.agent_factory, "get_agent", lambda: Agent)
    monkeypatch.setattr(bot_app.threading, "Thread", RunNow)
    monkeypatch.setattr(config, "POLL_SECONDS", 0)
    monkeypatch.setattr(config, "POLL_MAX_MINUTES", 1)
    monkeypatch.setattr(config, "OPS_SLACK_CHANNEL", "COPS")
    monkeypatch.setattr(config, "TRAVEL_ADMINS", ["UADMIN"])
    c = MagicMock()
    c.conversations_open.return_value = {"channel": {"id": "CDM"}}
    c.chat_postMessage.return_value = {"ts": "1.0", "channel": "CDM"}
    return c


def body(user="UEMP1", blocks=None):
    return {
        "user": {"id": user},
        "channel": {"id": "CDM"},
        "trigger_id": None,
        "container": {"channel_id": "CDM", "message_ts": "9.0"},
        "message": {"ts": "9.0", "blocks": blocks or [{"type": "actions"}]},
    }


def posts(client):
    return [c.kwargs for c in client.chat_postMessage.call_args_list]


def texts(client):
    return "\n".join(p.get("text", "") for p in posts(client))


def search(client, pick):
    Agent.pick_result = pick
    bot_app.run_search(client, "CDM", "1.0", "UEMP1", "DEL to BOM 12 Dec back 15th", TRAVELLER)
    with db._conn() as c:
        return c.execute("SELECT max(id) FROM bookings WHERE slack_user='UEMP1'").fetchone()[0]


def confirm(client, row_id):
    bot_app._handle_decision(body(), client, {"value": json.dumps({"row": row_id})}, "confirmed")


def legs_rows(out_id):
    out = db.get(out_id)
    return out, db.get(out["pair_id"]) if out.get("pair_id") else None


# --- the return question ------------------------------------------------------


def test_round_trip_without_return_asks_with_buttons(client, monkeypatch):
    row_id = search(
        client,
        {
            "status": "need_info",
            "need_return": True,
            "message": "When are you back?",
            "extracted": {"date_from": "2026-12-12"},
        },
    )
    card = next(p for p in posts(client) if p.get("blocks"))
    actions = next(b for b in card["blocks"] if b["type"] == "actions")
    ids = [e["action_id"] for e in actions["elements"]]
    assert ids == ["trip_one_way", "trip_plus_days_2", "trip_plus_days_3", "trip_pick_date"]
    assert actions["elements"][1]["text"]["text"] == "+2 days (14 Dec)"
    assert actions["elements"][3]["initial_date"] == "2026-12-13"
    assert db.get(row_id)["status"] == "need_info"

    started = []
    monkeypatch.setattr(bot_app, "start_request", lambda *a, **k: started.append((a, k)))
    bot_app.on_trip_plus_days(lambda: None, body(), client, actions["elements"][1])
    ((args, kwargs),) = started
    assert args[2] == "DEL to BOM 12 Dec back 15th — back in 2 days"
    assert kwargs["trip_overrides"] == {"trip_type": "round_trip", "return_in_days": 2}
    assert db.get(row_id)["status"] == "superseded"


def test_picked_date_before_departure_is_refused(client, monkeypatch):
    row_id = search(
        client,
        {
            "status": "need_info",
            "need_return": True,
            "message": "?",
            "extracted": {"date_from": "2026-12-12"},
        },
    )
    started = []
    monkeypatch.setattr(bot_app, "start_request", lambda *a, **k: started.append(k))
    action = {"action_id": rt.PICK_DATE, "block_id": f"trip_return_{row_id}", "selected_date": "2026-12-10"}
    bot_app.on_trip_pick_date(lambda: None, body(), client, action)
    assert started == [] and "on or after the departure" in client.chat_postEphemeral.call_args.kwargs["text"]
    action["selected_date"] = "2026-12-16"
    bot_app.on_trip_pick_date(lambda: None, body(), client, action)
    assert started == [{"trip_overrides": {"trip_type": "round_trip", "return_date": "2026-12-16"}}]


def test_only_the_traveller_can_answer(client, monkeypatch):
    search(client, {"status": "need_info", "need_return": True, "message": "?", "extracted": {}})
    started = []
    monkeypatch.setattr(bot_app, "start_request", lambda *a, **k: started.append(k))
    with db._conn() as c:
        row_id = c.execute("SELECT max(id) FROM bookings").fetchone()[0]
    bot_app.on_trip_one_way(lambda: None, body("UOTHER"), client, {"value": json.dumps({"row": row_id})})
    assert started == []


# --- the card -----------------------------------------------------------------


def test_split_card_shows_trip_and_both_prices(client):
    row_id = search(client, SPLIT_PICK)
    card = next(p for p in posts(client) if p.get("blocks"))
    flat = json.dumps(card["blocks"], ensure_ascii=False)
    assert "Round trip DEL⇄BOM 12→15 Dec" in flat
    assert "Two one-way tickets ₹12,000 instead of the round-trip fare ₹14,200" in flat
    row = db.get(row_id)
    assert (row["trip_type"], row["return_date"], row["return_time_pref"]) == (
        "round_trip",
        "2026-12-15",
        "any",
    )


# --- two one-way tickets under DRY_RUN ---------------------------------------


def test_dry_run_split_books_outbound_then_return(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    out, ret = legs_rows(out_id)
    assert out["leg"] == "outbound" and ret["leg"] == "return" and ret["pair_id"] == out_id
    assert json.loads(ret["details"])["offer_id"] == "O-return"
    t = texts(client)
    assert "outbound would be booked" in t and "both tickets would be booked" in t
    assert "*Outbound* 6E outbound DEL→BOM" in t and "*Return* 6E return BOM→DEL" in t


def test_dry_run_return_failure_offers_three_choices(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", True)
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    _, ret = legs_rows(out_id)
    assert ret["status"] == "failed"
    msg = next(p for p in posts(client) if "return flight was not" in p.get("text", ""))
    assert "PNR DRYRUN" in msg["text"]
    buttons = next(b for b in msg["blocks"] if b["type"] == "actions")["elements"]
    assert [b["text"]["text"] for b in buttons] == [
        "Retry return",
        "Find another return flight",
        "Cancel outbound (alerts ops)",
    ]
    assert "Nothing is cancelled automatically" in buttons[2]["confirm"]["text"]["text"]
    assert any(p.get("channel") == "COPS" and "half booked" in p["text"] for p in posts(client))


def test_cancel_outbound_only_alerts_ops(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", True)
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    _, ret = legs_rows(out_id)
    client.chat_postMessage.reset_mock()
    bot_app.on_cancel_outbound(lambda: None, body(), client, {"value": json.dumps({"row": ret["id"]})})
    t = texts(client)
    assert "CANCEL the outbound" in t and "Nothing was cancelled automatically" in t
    assert "It is *not* cancelled yet" in t
    assert db.get(ret["id"])["status"] == "cancelled"
    assert db.get(out_id)["status"] != "cancelled"  # the outbound row is untouched


def test_retry_return_books_again(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", True)
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    _, ret = legs_rows(out_id)
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", False)
    bot_app.on_retry_return(lambda: None, body(), client, {"value": json.dumps({"row": ret["id"]})})
    assert "both tickets would be booked" in texts(client)


# --- two one-way tickets, booking path with LetsFG faked (DRY_RUN off) --------


def test_split_real_path_sends_both_tickets_in_one_message(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    Agent.statuses = {
        "BK-OUT": {
            "status": "completed",
            "pnr": "OUT111",
            "total": 6000,
            "currency": "INR",
            "ticket_url": "https://t/OUT111",
        },
        "BK-RET": {
            "status": "completed",
            "pnr": "RET222",
            "total": 6000,
            "currency": "INR",
            "ticket_url": "https://t/RET222",
        },
    }
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    assert Agent.booked == ["O-outbound", "O-return"]  # return only after the outbound
    out, ret = legs_rows(out_id)
    assert (out["status"], out["pnr"], ret["status"], ret["pnr"]) == (
        "completed",
        "OUT111",
        "completed",
        "RET222",
    )
    final = [p["text"] for p in posts(client) if "Both tickets issued" in p.get("text", "")]
    assert len(final) == 1
    assert "*Outbound DEL → BOM*" in final[0] and "OUT111" in final[0] and "https://t/OUT111" in final[0]
    assert "*Return BOM → DEL*" in final[0] and "RET222" in final[0]
    assert "Total for both: ₹12,000" in final[0]


def test_split_real_path_return_fails_not_silent(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    Agent.statuses = {
        "BK-OUT": {"status": "completed", "pnr": "OUT111", "total": 6000, "currency": "INR"},
        "BK-RET": {"status": "failed", "message": "Fare no longer available."},
    }
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    _, ret = legs_rows(out_id)
    assert ret["status"] == "failed"
    t = texts(client)
    assert "outbound ticket is booked (PNR OUT111) but the return flight was not" in t
    assert "Both tickets issued" not in t


def test_outbound_failure_never_books_return(client, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    Agent.statuses = {"BK-OUT": {"status": "failed", "message": "Declined."}}
    out_id = search(client, SPLIT_PICK)
    confirm(client, out_id)
    out, ret = legs_rows(out_id)
    assert Agent.booked == ["O-outbound"] and ret is None and out["status"] == "failed"


# --- auto-book countdown ------------------------------------------------------


@pytest.fixture
def auto(monkeypatch):
    monkeypatch.setattr(config, "AUTO_BOOK_SECONDS", 30)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "MAX_PRICE", 20000.0)
    monkeypatch.setattr(bot_app, "_validate_for_trip", lambda p, k: type("R", (), {"ok": True})())


ONE_TICKET = {
    **{k: v for k, v in SPLIT_PICK.items() if k not in ("legs", "fare_choice")},
    "fare_kind": "round_trip",
    "backend": "rest",
    "search_id": "S",
    "offer_id": "O",
    "_ref": "BK-1",
    "summary": "6E DEL⇄BOM",
    "price": 9000,
}


@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, 30),
        ({"DRY_RUN": True}, 0),
        ({"MAX_PRICE": None}, 0),
        ({"MAX_PRICE": 5000.0}, 0),
        ({"AUTO_BOOK_SECONDS": 0}, 0),
    ],
)
def test_auto_book_gate(auto, monkeypatch, change, expected):
    for k, v in change.items():
        monkeypatch.setattr(config, k, v)
    assert bot_app._auto_book_seconds("UEMP1", ONE_TICKET) == expected


def test_auto_book_card_and_timer(auto, client, monkeypatch):
    timers = []

    class Timer:
        def __init__(self, seconds, fn, args):
            timers.append((seconds, fn, args))
            self.daemon = False

        def start(self):
            pass

    monkeypatch.setattr(bot_app.threading, "Timer", Timer)
    Agent.statuses = {"BK-1": {"status": "completed", "pnr": "RT999", "total": 9000, "currency": "INR"}}
    row_id = search(client, ONE_TICKET)
    card = next(p for p in posts(client) if p.get("blocks"))
    flat = json.dumps(card["blocks"], ensure_ascii=False)
    assert "Round trip DEL⇄BOM 12→15 Dec, booking in 30s" in flat
    assert [e["text"]["text"] for e in card["blocks"][-1]["elements"]] == ["Confirm & book", "Edit", "Cancel"]
    ((seconds, fn, args),) = timers
    assert seconds == 30
    fn(*args)  # the countdown runs out
    row = db.get(row_id)
    assert row["status"] == "completed" and row["approver"] == "UEMP1"
    assert "one ticket covers both flights" in texts(client)


def test_edit_stops_the_countdown(auto, client, monkeypatch):
    timers = []
    monkeypatch.setattr(bot_app.threading, "Timer", lambda s, fn, args: timers.append(args) or MagicMock())
    row_id = search(client, ONE_TICKET)
    bot_app.on_auto_book_edit(lambda: None, body(), client, {"value": json.dumps({"row": row_id})})
    assert db.get(row_id)["auto_book_at"] is None
    bot_app._auto_book(*timers[0])
    assert db.get(row_id)["status"] == "awaiting_confirm"  # not booked
    assert Agent.booked == []
