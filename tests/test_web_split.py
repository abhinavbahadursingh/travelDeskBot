"""Web /book round trips with two one-way tickets: the comparison beside the
round-trip fare, fares shown before it finishes, booking both tickets from the
page, and the page's choices when the return fails. LetsFG, Claude and Slack are
faked; the booking runs under DRY_RUN, as the real bot would first."""

from __future__ import annotations

import threading
import time

import pytest

from tests.test_fare_choice import EXTRACT, fake_claude, fake_letsfg, ow_offer, rt_offer
from tests.test_round_trip_slack import TRAVELLER, client  # noqa: F401 — fixture
from traveldesk import config
from traveldesk.slack import app as bot_app
from traveldesk.storage import db
from traveldesk.web import booking, offers
from traveldesk.web.errors import BookingError
from traveldesk.web.searches import Search, SearchStore, find_offers

USER = "UWEBSPLIT"
OUT = ow_offer("O1", 3000, "DEL", "BOM", "2026-12-12T08:00:00")
BACK = ow_offer("R1", 3500, "BOM", "DEL", "2026-12-15T19:00:00")


@pytest.fixture(autouse=True)
def _no_cap(monkeypatch):
    monkeypatch.setattr(config, "MAX_PRICE", None)
    monkeypatch.setattr(config, "SPLIT_SEARCH", True)


def search_with(monkeypatch, rt, out=(OUT,), back=(BACK,), progress=None):
    fake_letsfg(monkeypatch, rt=list(rt), out=list(out), ret=list(back), calls=[])
    fake_claude(monkeypatch, EXTRACT)
    return find_offers("DEL to BOM 12 Dec back 15 Dec", progress=progress)


def test_split_offered_when_it_saves_enough_and_fares_shown_first(monkeypatch):
    seen = []
    res = search_with(monkeypatch, [rt_offer("RT", 12000)], progress=seen.append)
    assert res["status"] == "ok" and res["split"]["outbound"]["id"] == "O1"
    assert res["fare_compare"]["winner"] == "split" and res["fare_compare"]["saving"] == 5500
    # The route first, then the round-trip fares while the one-way fares were compared.
    assert seen[0]["route"]["return_from"] == "2026-12-15"
    assert seen[1]["comparing"] is True and [o["id"] for o in seen[1]["offers"]] == ["RT"]


def test_no_split_below_the_threshold(monkeypatch):
    res = search_with(monkeypatch, [rt_offer("RT", 7000)])  # saves 500 < ₹1,000
    assert "split" not in res and res["fare_compare"]["reason"] == "below_threshold"


def test_split_alone_when_there_is_no_round_trip_fare(monkeypatch):
    res = search_with(monkeypatch, [])
    assert res["status"] == "ok" and res["offers"] == [] and res["split"]
    assert res["search_id"] == "S-OUT-2026-12-12"


def test_split_dropped_when_the_pair_is_over_budget(monkeypatch):
    monkeypatch.setattr(config, "MAX_PRICE", 6000)  # each leg fits, both don't
    res = search_with(monkeypatch, [rt_offer("RT", 5900)])
    assert "split" not in res


def test_split_card_leads_the_picks():
    split = {"id": "split-x", "outbound": OUT, "return": BACK, "choice": {"saving": 5500}}
    job = Search(
        id="j", user=USER, text="t", status="ok", route={}, offers=[rt_offer("RT", 12000)], split=split
    )
    out = job.to_json()
    card = out["picks"][0]
    assert card["id"] == "split-x" and card["fare_kind"] == "split" and card["price"] == 6500
    assert card["leg_prices"] == [3000, 3500] and card["saving"] == 5500
    assert card["return_leg"]["origin"] == "BOM" and card["return_leg"]["dep"] == "19:00"
    assert out["picks"][1]["fare_kind"] == "round_trip" and out["all"][0]["id"] == "split-x"


def test_card_flags_self_transfer():
    o = {**rt_offer("ST", 9000), "conditions": {"self_transfer": "self_transfer"}}
    assert offers.card(o)["separate_tickets"] is True
    assert offers.card(rt_offer("RT", 9000))["separate_tickets"] is False


def test_store_shows_round_trip_fares_while_comparing():
    release = threading.Event()

    def runner(text, trip=None, progress=None):
        progress({"route": {"origin": "DEL"}})
        progress(
            {"status": "ok", "route": {"origin": "DEL"}, "offers": [rt_offer("RT", 9000)], "comparing": True}
        )
        release.wait(5)
        return {
            "status": "ok",
            "route": {"origin": "DEL"},
            "offers": [rt_offer("RT", 9000)],
            "search_id": "S",
        }

    store = SearchStore(runner=runner)
    job = store.start(USER, "DEL BOM back 15th")
    for _ in range(200):
        if job.status == "ok":
            break
        time.sleep(0.01)
    early = job.to_json()
    assert early["comparing"] is True and [c["id"] for c in early["picks"]] == ["RT"]
    first_prices = job.finished
    release.set()
    for _ in range(200):
        if not job.comparing and job.search_id:
            break
        time.sleep(0.01)
    assert job.to_json()["comparing"] is False
    assert job.finished == first_prices  # the fares' age counts from when they were shown


# --- booking both tickets from the page, and a failed return ------------------


def booked_split(client, monkeypatch):  # noqa: F811
    """Confirm & book the split on the page; the bot books it (DRY_RUN, return fails)."""
    monkeypatch.setitem(config.TRAVELLERS, USER, dict(TRAVELLER))
    monkeypatch.setattr(booking, "_ready_to_book", lambda *a: False)
    monkeypatch.setattr(config, "DRY_RUN", True)
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", True)
    split = {
        "id": "split-b",
        "outbound": {**OUT, "_search_id": "S-O"},
        "return": {**BACK, "_search_id": "S-R"},
    }
    route = {
        "origin": "DEL",
        "destination": "BOM",
        "date_from": "2026-12-12",
        "return_from": "2026-12-15",
        "passengers": 1,
        "trip": {"trip_type": "round_trip", "depart_date": "2026-12-12", "return_date": "2026-12-15"},
    }
    job = Search(
        id="sb",
        user=USER,
        text=f"web split {time.time()}",
        status="ok",
        route=route,
        search_id="S",
        split=split,
    )
    out_id = booking.confirm_and_book(job, "split-b", USER)
    picked = db.get(out_id)
    assert '"legs"' in picked["details"] and picked["price"] == 6500
    bot_app.start_web_confirmed(client)
    out = db.get(out_id)
    back = db.get(out["pair_id"])
    return out, back


def test_page_books_outbound_then_return_and_reports_the_failure(client, monkeypatch):  # noqa: F811
    out, back = booked_split(client, monkeypatch)
    assert (out["leg"], out["status"]) == ("outbound", "picked")
    assert (back["leg"], back["status"], back["pair_id"]) == ("return", "failed", out["id"])
    assert back["confirmed_via"] == db.WEB_ONLY  # reported on the page, not in the traveller's Slack
    ops = [
        c.kwargs["text"] for c in client.chat_postMessage.call_args_list if c.kwargs.get("channel") == "COPS"
    ]
    assert any("Round trip half booked" in t for t in ops)


def test_page_cancel_outbound_only_alerts_ops(client, monkeypatch):  # noqa: F811
    out, back = booked_split(client, monkeypatch)
    client.chat_postMessage.reset_mock()
    res = booking.return_leg_action(back["id"], USER, "cancel_outbound", client)
    assert res == {"booking_id": back["id"], "status": "cancelled", "ops_told": True}
    ops = [
        c.kwargs["text"] for c in client.chat_postMessage.call_args_list if c.kwargs.get("channel") == "COPS"
    ]
    assert any("CANCEL the outbound" in t and "Nothing was cancelled automatically" in t for t in ops)
    assert db.get(out["id"])["status"] == "picked"  # the outbound itself is untouched
    with pytest.raises(BookingError) as e:  # decided once
        booking.return_leg_action(back["id"], USER, "retry", client)
    assert e.value.status == 409


def test_page_retry_books_the_return_again(client, monkeypatch):  # noqa: F811
    _out, back = booked_split(client, monkeypatch)
    assert booking.return_leg_action(back["id"], USER, "retry")["status"] == db.WEB_CONFIRMED
    monkeypatch.setattr(config, "DRY_RUN_FAIL_RETURN", False)
    bot_app.start_web_confirmed(client)
    assert db.get(back["id"])["status"] == "picked"


def test_page_alternative_hands_back_a_one_way_search(client, monkeypatch):  # noqa: F811
    _out, back = booked_split(client, monkeypatch)
    res = booking.return_leg_action(back["id"], USER, "alternative")
    assert res["status"] == "replaced" and res["search_text"] == "BOM to DEL 2026-12-15 one way"


def test_return_leg_action_checks_owner_and_leg(client, monkeypatch):  # noqa: F811
    out, back = booked_split(client, monkeypatch)
    with pytest.raises(BookingError) as e:
        booking.return_leg_action(back["id"], "USOMEONE", "retry")
    assert e.value.status == 403
    with pytest.raises(BookingError) as e:
        booking.return_leg_action(out["id"], USER, "retry")
    assert e.value.status == 409
    with pytest.raises(BookingError) as e:
        booking.return_leg_action(back["id"], USER, "delete")
    assert e.value.status == 400


def test_group_refuses_two_separate_tickets(monkeypatch):
    monkeypatch.setattr(config, "TRAVEL_ADMINS", [USER])
    job = Search(id="g", user=USER, text="t", status="ok", search_id="S", split={"id": "split-g"})
    with pytest.raises(BookingError) as e:
        booking.book_group(job, "split-g", USER, [USER])
    assert "group" in e.value.message
