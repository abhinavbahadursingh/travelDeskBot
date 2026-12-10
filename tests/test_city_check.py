"""Airport-code check after a search: codes first, then city names with aliases.

Measured 2026-12-02: every BLR search re-extracted with Sonnet and searched
LetsFG twice, because LetsFG says "Bengaluru" and the model "Bangalore"."""

from __future__ import annotations

import pytest

from traveldesk.booking import city_names
from traveldesk.clients import letsfg_rest


@pytest.mark.parametrize(
    "old, new",
    [
        ("Bangalore", "Bengaluru"),
        ("Bombay", "Mumbai"),
        ("Madras", "Chennai"),
        ("Calcutta", "Kolkata"),
        ("Gurgaon", "Gurugram"),
        ("Gurgaon", "New Delhi"),
        ("Delhi", "New Delhi"),
        ("Trivandrum", "Thiruvananthapuram"),
        ("Cochin", "Kochi"),
        ("Poona", "Pune"),
    ],
)
def test_old_and_new_names_are_the_same_city(old, new):
    assert city_names.same_city(old, new) and city_names.same_city(new, old)


def test_different_cities_differ():
    assert not city_names.same_city("Baku", "Şanlıurfa")
    assert not city_names.same_city("Mumbai", "Chennai")
    assert not city_names.same_city("", "Delhi")


def test_airports_by_any_name():
    assert city_names.airports("Bangalore") == city_names.airports("Bengaluru") == ("BLR",)
    assert "BOM" in city_names.airports("Bombay")
    assert city_names.airports("Atlantis") == ()


def _offer(origin, origin_city, dest, dest_city, oid="O1", price=5000):
    seg = {"origin": origin, "destination": dest, "origin_city": origin_city, "destination_city": dest_city}
    return {"id": oid, "price_total": price, "outbound": {"segments": [seg]}}


def _ex(origin, origin_city, dest, dest_city):
    return {
        "status": "ok",
        "origin": origin,
        "destination": dest,
        "origin_city": origin_city,
        "destination_city": dest_city,
        "date_from": "2026-12-18",
        "return_from": None,
        "passengers": 1,
    }


def _search(*offers):
    return {"status": "ok", "search_id": "S", "offers": list(offers), "currency": "INR"}


def test_renamed_city_is_not_a_wrong_airport():
    from traveldesk.agents import claude_agent as a

    ex = _ex("BLR", "Bangalore", "BOM", "Bombay")
    found = _search(_offer("BLR", "Bengaluru", "BOM", "Mumbai"))
    assert a._wrong_airports(ex, found, "bangalore to bombay 18 dec") == []


def test_code_the_traveller_typed_is_trusted():
    from traveldesk.agents import claude_agent as a

    ex = _ex("IXZ", "Port Blair", "DEL", "Delhi")
    found = _search(_offer("IXZ", "Sri Vijaya Puram", "DEL", "New Delhi"))
    assert a._wrong_airports(ex, found, "ixz to del 18 dec") == []
    assert a._wrong_airports(ex, found, "port blair to delhi") != []  # unlisted rename, not typed


def test_wrong_code_for_a_listed_city_is_still_caught():
    from traveldesk.agents import claude_agent as a

    ex = _ex("DEL", "Delhi", "GNY", "Baku")
    found = _search(_offer("DEL", "New Delhi", "GNY", "Şanlıurfa"))
    (w,) = a._wrong_airports(ex, found, "delhi to baku")
    assert (w["code"], w["letsfg_city"]) == ("GNY", "Şanlıurfa")


@pytest.fixture
def blr(monkeypatch):
    """Bangalore → Delhi where LetsFG names the city Bengaluru; counts searches and AI calls."""
    from traveldesk import agents

    a = agents.get_agent()
    monkeypatch.setattr(a.config, "MAX_PRICE", None)
    calls = {"search": 0, "ai": []}

    def search(*_a, **_k):
        calls["search"] += 1
        return _search(_offer("BLR", "Bengaluru", "DEL", "New Delhi"))

    def plain_json(model, system, prompt, **k):
        calls["ai"].append((k.get("task_kind"), model))
        if k.get("task_kind") == "extract":
            return _ex("BLR", "Bangalore", "DEL", "Delhi")
        return {"status": "picked", "offer_id": "O1", "summary": "6E BLR-DEL"}

    monkeypatch.setattr(letsfg_rest, "search_flights", search)
    monkeypatch.setattr(a, "_plain_json", plain_json)
    return a, calls


def test_slack_pick_searches_once_for_bangalore(blr):
    a, calls = blr
    out = a.pick("Bangalore to Delhi 18 Dec", {}, booking_id=None)
    assert out["status"] == "picked"
    assert calls["search"] == 1
    assert [k for k, _ in calls["ai"]] == ["extract", "pick"]  # no Sonnet re-extract


def test_web_search_searches_once_for_bangalore(blr, monkeypatch):
    from traveldesk.web import searches

    a, calls = blr
    monkeypatch.setattr(searches, "agent", a)
    out = searches.find_offers("Bangalore to Delhi 18 Dec")
    assert out["status"] == "ok"
    assert calls["search"] == 1
    assert [k for k, _ in calls["ai"]] == ["extract"]
