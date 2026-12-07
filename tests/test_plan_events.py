"""Holiday warnings (plan.events, `holidays` package) and the hand-checked
closed-days table (plan.sights) in plans."""

from __future__ import annotations

import json

from tests.test_plan_v2 import GOOD, _by_id, _plan, it
from traveldesk.plan import checks, events, itinerary, sights


def _u(**over):
    return {"destination_country": "IN", "destination_region": "", "start_date": "2026-12-18",
            "end_date": "2026-12-26"} | over  # fmt: skip


def test_state_holidays_count_only_in_their_state():
    goa = {h["name"]: h for h in events.found("IN", "GA", "2026-12-18", "2026-12-26")}
    assert goa["Goa Liberation Day"] == {"date": "2026-12-19", "name": "Goa Liberation Day", "kind": "state",
                                         "estimated": False}  # fmt: skip
    assert goa["Christmas"]["kind"] == "public"
    mumbai = {h["name"] for h in events.found("IN", "MH", "2026-12-18", "2026-12-26")}
    assert "Goa Liberation Day" not in mumbai and "Christmas" in mumbai


def test_optional_festivals_are_included():
    names = {h["name"]: h["kind"] for h in events.found("IN", "", "2026-03-03", "2026-03-05")}
    assert names.get("Holi") == "optional"


def test_moon_dates_are_expected_around():
    [line] = events.warnings(_u(start_date="2026-03-20", end_date="2026-03-22"))
    assert "Id-ul-Fitr expected around Sat 21 Mar" in line and "(estimated)" not in line
    assert "Moon-dependent dates can shift" in line


def test_a_warning_line_and_none_without_holidays():
    [line] = events.warnings(_u(destination_region="GA"))
    assert line.startswith("Holidays during your trip: Goa Liberation Day on Sat 19 Dec (state holiday)")
    assert "Christmas on Fri 25 Dec (public holiday)" in line
    assert events.warnings(_u(start_date="2026-12-08", end_date="2026-12-10")) == []


def test_abroad_uses_that_country_and_unknown_countries_are_quiet():
    [line] = events.warnings(_u(destination_country="GB", destination_region="ENG"))
    assert "Christmas Day on Fri 25 Dec" in line and "Boxing Day on Sat 26 Dec" in line
    assert events.warnings(_u(destination_country="XX")) == []


# --- closed days ------------------------------------------------------------------------


def test_every_row_has_a_source_or_is_listed_for_a_hand_check():
    original = sights.SIGHTS[:20]  # Lalbagh's row was checked again on PILGRIM_ADDED
    for r in original:
        if r["status"] == "unverified":
            assert not r["source"] and r["note"] and not r["verified"]
        else:
            assert r["source"].startswith("https://") and r["by"] and r["quote"] and r["verified"]
    pilgrim = sights.SIGHTS[20:]
    assert len(pilgrim) == 13
    for r in pilgrim:  # candidate times only: each one names where to check it
        assert not r["verified"] and r["note"]
        assert r["source"].startswith("https://") or r["status"] == "unverified"
        if r["hours"]:
            assert "TODO-VERIFY" in r["note"]
    assert len(sights.unverified()) == 12 + 13  # Lalbagh is now checked
    assert sights.timing_note(sights.find("Lalbagh")) == "Open daily"


def test_unverified_times_never_reach_the_plan():
    kashi = sights.find("Kashi Vishwanath darshan")
    assert kashi["hours"] and not kashi["verified"]
    assert sights.timing_note(kashi) == "Check timings"
    shut = {**sights.find("Elephanta Caves"), "verified": False}
    assert not sights.closed_on(shut, "2026-12-14")  # a Monday, but not checked
    checked = {**kashi, "verified": True}
    assert sights.timing_note(checked).startswith("Mangala aarti") and "Shravan" in sights.timing_note(
        checked
    )


def test_find_and_closed_on():
    row = sights.find("Boat to the Elephanta Caves")
    assert row["name"] == "Elephanta Caves"
    assert sights.closed_on(row, "2026-12-14")  # a Monday
    assert not sights.closed_on(row, "2026-12-15")
    assert sights.timing_note(row) == "Closed Mondays"
    assert sights.timing_note(sights.find("Gateway of India")) == "Check timings"
    assert sights.timing_note(None) == "Check timings"
    assert sights.find("Siddhivinayak darshan")["status"] == "open_daily"


def test_a_sight_on_its_closed_day_fails_the_check():
    days = json.loads(json.dumps(GOOD))
    days[1]["date"] = "2026-12-14"  # a Monday
    days[1]["items"].append(it("16:00", "Elephanta Caves", kind="sight"))
    u, plan = _plan(days)
    r = _by_id(checks.run(u, plan))["closed_days"]
    assert r["ok"] is False and "Elephanta Caves is closed" in r["detail"]


def test_sights_without_checked_timings_say_check_timings():
    places = [{"name": "Gateway of India", "sub": "", "lat": 18.92, "lng": 72.83},
              {"name": "Haji Ali Dargah", "sub": "", "lat": 18.98, "lng": 72.81}]  # fmt: skip
    day = itinerary._day({"date": "2026-12-16", "items": [
        {"time": "10:00", "type": "place", "kind": "sight", "minutes": 60, "title": "Gateway of India", "sub": "Harbour views", "ref": "place:0"},
        {"time": "12:00", "type": "place", "kind": "sight", "minutes": 60, "title": "Haji Ali", "sub": "", "ref": "place:1"},
        {"time": "13:30", "type": "place", "kind": "meal", "minutes": 60, "title": "Lunch near Worli", "sub": "", "ref": ""},
    ]}, None, None, places)  # fmt: skip
    subs = [i["sub"] for i in day["items"]]
    assert subs == ["Harbour views · Check timings", "", ""]
