"""Web /book round trips: the page's trip fields, return flights on cards, the
hotel nights recorded on the booking."""

from __future__ import annotations

import time

import pytest

from tests.test_fare_choice import EXTRACT, fake_claude, fake_letsfg, rt_offer
from tests.test_need_info_flow import client  # noqa: F401 — fixture
from traveldesk import config
from traveldesk.storage import db
from traveldesk.web import offers, server
from traveldesk.web.booking import send_to_slack
from traveldesk.web.searches import Search, SearchStore, find_offers

USER = "UEMP1"
TRIP = {
    "trip_type": "round_trip",
    "depart_date": "2026-12-12",
    "return_date": "2026-12-15",
    "return_time_pref": "evening",
    "flex_days": 0,
}
ROUTE = {
    "origin": "DEL",
    "destination": "BOM",
    "date_from": "2026-12-12",
    "return_from": "2026-12-15",
    "passengers": 1,
    "trip": TRIP,
    "overridden": ["return_time_pref"],
}


def wait(store, job_id):
    for _ in range(200):
        job = store.get(job_id)
        if job.status != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("search did not finish")


@pytest.mark.parametrize(
    "trip,error",
    [
        ({"trip_type": "multi_city"}, "multi-city"),
        ({"return_time_pref": "night"}, "Return time"),
        ({"return_date": "15/12/2026"}, "return_date"),
        ({"flex_days": 5}, "flex_days"),
        ({"depart_date": "2026-12-12", "return_date": "2026-12-10"}, "on or after"),
        ("round trip", "object"),
    ],
)
def test_api_refuses_bad_trip_fields(trip, error):
    api = server.Api(searches=SearchStore(runner=lambda *a: {"status": "ok"}))
    status, body = api.handle("POST", "/api/book/searches", {"user": USER, "text": "DEL BOM", "trip": trip})
    assert status == 400 and error in body["error"]


def test_api_passes_trip_fields_and_hotel_to_the_search():
    seen = []
    store = SearchStore(runner=lambda text, trip=None: seen.append(trip) or {"status": "ok", "route": ROUTE})
    api = server.Api(searches=store)
    status, body = api.handle(
        "POST",
        "/api/book/searches",
        {
            "user": USER,
            "text": "DEL to BOM 12 Dec",
            "hotel": True,
            "trip": {"trip_type": "round_trip", "return_in_days": "3", "return_time_pref": "evening"},
        },
    )
    assert status == 202
    job = wait(store, body["id"])
    assert seen == [{"trip_type": "round_trip", "return_in_days": 3, "return_time_pref": "evening"}]
    out = job.to_json()
    assert out["trip_summary"] == "Back Tue 15 Dec evening · 3 nights"
    assert out["hotel"] == {"check_in": "2026-12-12", "check_out": "2026-12-15", "nights": 3}
    assert out["overridden"] == ["return_time_pref"]


def test_one_way_drops_return_fields():
    fields, err = server._trip_fields(
        {"trip_type": "one_way", "return_date": "2026-12-15", "return_in_days": 2}
    )
    assert err is None and fields == {"trip_type": "one_way"}


def test_find_offers_applies_page_fields_and_return_time(monkeypatch):
    monkeypatch.setattr(config, "MAX_PRICE", None)
    fake_letsfg(
        monkeypatch,
        rt=[rt_offer("AM", 9000, "2026-12-15T07:00:00"), rt_offer("PM", 9500)],
        out=[],
        ret=[],
        calls=[],
    )
    fake_claude(monkeypatch, {**EXTRACT, "return_from": None, "trip_type": "one_way"})
    out = find_offers(
        "DEL to BOM 12 Dec",
        {"trip_type": "round_trip", "return_date": "2026-12-15", "return_time_pref": "evening"},
    )
    assert out["status"] == "ok" and [o["id"] for o in out["offers"]] == ["PM"]
    assert out["route"]["return_from"] == "2026-12-15"
    assert out["route"]["overridden"] == ["return_date", "return_time_pref", "trip_type"]


def test_find_offers_round_trip_without_return_says_so(monkeypatch):
    fake_claude(monkeypatch, {**EXTRACT, "return_from": None})
    out = find_offers("round trip DEL to BOM 12 Dec")
    assert out["status"] == "need_info" and out["need_return"] is True


def test_card_shows_the_return_flight():
    c = offers.card(rt_offer("RT", 9000, "2026-12-15T19:10:00"))
    assert c["return_leg"]["origin"] == "BOM" and c["return_leg"]["dep"] == "19:10"
    assert offers.card({"id": "X", "price_total": 1, "outbound": {"segments": []}})["return_leg"] is None


def test_web_booking_records_trip_and_hotel_nights(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("traveldesk.slack.app._post_confirmation_card", lambda *a: None)
    search = Search(
        id="s9",
        user=USER,
        text="web: DEL to BOM 12 Dec back 15th, hotel",
        status="ok",
        route=ROUTE,
        search_id="S-RT",
        offers=[rt_offer("RT", 9000)],
        found=1,
        hotel=True,
    )
    row_id = send_to_slack(search, "RT", USER, client)
    row = db.get(row_id)
    assert (row["trip_type"], row["return_date"], row["return_time_pref"]) == (
        "round_trip",
        "2026-12-15",
        "evening",
    )
    assert (row["hotel_check_in"], row["hotel_check_out"]) == ("2026-12-12", "2026-12-15")
    db.update(row_id, status="cancelled")
