"""Trip shape: checks, the "N days" shortcut, return phrases, and how the parts combine."""

from datetime import date

import pytest

from traveldesk.agents import claude_agent
from traveldesk.booking import trip
from traveldesk.booking.trip import ONE_WAY, ROUND_TRIP, TripError

D = date(2026, 12, 12)  # a Saturday


# --- schema -----------------------------------------------------------------


def test_round_trip_ok_and_serialises():
    t = trip.from_json({"trip_type": "round_trip", "depart_date": "2026-12-12", "return_date": "2026-12-15"})
    assert t.nights == 3
    assert t.to_json() == {
        "trip_type": "round_trip",
        "depart_date": "2026-12-12",
        "return_date": "2026-12-15",
        "return_time_pref": "any",
        "flex_days": 0,
    }


def test_round_trip_needs_return_date():
    with pytest.raises(TripError, match="needs a return date"):
        trip.from_json({"trip_type": "round_trip", "depart_date": "2026-12-12"})


def test_return_before_departure_refused():
    with pytest.raises(TripError, match="before the departure"):
        trip.from_json({"trip_type": "round_trip", "depart_date": "2026-12-12", "return_date": "2026-12-11"})


def test_same_day_return_allowed():
    t = trip.from_json({"trip_type": "round_trip", "depart_date": "2026-12-12", "return_date": "2026-12-12"})
    assert t.nights == 0
    assert trip.summary(t) == "Back Sat 12 Dec · same day"
    assert trip.hotel_stay(t) is None


def test_one_way_forces_return_null():
    t = trip.from_json(
        {
            "trip_type": "one_way",
            "depart_date": "2026-12-12",
            "return_date": "2026-12-15",
            "return_time_pref": "evening",
        }
    )
    assert (t.return_date, t.return_time_pref) == (None, "any")


def test_old_requests_without_trip_type():
    assert trip.from_json({"date_from": "2026-12-12"}).trip_type == ONE_WAY
    # Stored before trip_type existed: a return date meant a round trip.
    assert trip.from_json({"date_from": "2026-12-12", "return_from": "2026-12-14"}).trip_type == ROUND_TRIP


def test_past_departure_refused():
    with pytest.raises(TripError, match="in the past"):
        trip.from_json({"depart_date": "2026-10-31"})


@pytest.mark.parametrize(
    "field,value",
    [
        ("trip_type", "open_jaw"),
        ("return_time_pref", "night"),
        ("flex_days", 3),
        ("depart_date", "12/12/2026"),
    ],
)
def test_bad_values_refused(field, value):
    data = {"trip_type": "round_trip", "depart_date": "2026-12-12", "return_date": "2026-12-15", field: value}
    with pytest.raises(TripError):
        trip.from_json(data)


def test_multi_city_kept_in_enum_but_not_bookable():
    assert "multi_city" in trip.TRIP_TYPES
    with pytest.raises(TripError, match="Multi-city"):
        trip.from_json({"trip_type": "multi_city", "depart_date": "2026-12-12"})


# --- N days → date ------------------------------------------------------------


def test_return_after_days():
    assert trip.return_after(D, 3) == date(2026, 12, 15)
    assert trip.return_after(date(2026, 12, 30), 3) == date(2027, 1, 2)  # year rollover
    assert trip.return_after(D, 0) == D
    with pytest.raises(TripError):
        trip.return_after(D, -1)


def test_return_in_days_field_is_a_shortcut_only():
    t = trip.from_json({"trip_type": "round_trip", "depart_date": "2026-12-12", "return_in_days": 7})
    assert t.return_date == date(2026, 12, 19)
    assert "return_in_days" not in t.to_json()


def test_summary_and_hotel_stay():
    t = trip.from_json(
        {
            "trip_type": "round_trip",
            "depart_date": "2026-12-12",
            "return_date": "2026-12-15",
            "return_time_pref": "evening",
        }
    )
    assert trip.summary(t) == "Back Tue 15 Dec evening · 3 nights"
    assert trip.hotel_stay(t) == {"check_in": "2026-12-12", "check_out": "2026-12-15", "nights": 3}


def test_time_windows():
    assert trip.fits_time("2026-12-15T18:40:00", "evening")
    assert not trip.fits_time("2026-12-15T11:59:00", "afternoon")
    assert trip.fits_time("2026-12-15T12:00:00", "afternoon")
    assert not trip.fits_time("2026-12-15T02:00:00", "morning")
    assert trip.fits_time(None, "morning")  # no time given: can't tell, keep it


def test_flex_dates_capped_and_not_in_the_past():
    assert trip.flex_dates(D, 2, today_=date(2026, 12, 1)) == [D, date(2026, 12, 11), date(2026, 12, 13)]
    assert trip.flex_dates(D, 1, today_=D) == [D, date(2026, 12, 13)]
    assert trip.flex_dates(D, 0) == [D]


# --- return phrases -----------------------------------------------------------


@pytest.mark.parametrize(
    "text,depart,expected",
    [
        ("DEL to BOM 12 Dec back in 3 days", D, {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 15)}),
        (
            "DEL to BOM 12 Dec, return 15th evening",
            D,
            {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 15), "return_time_pref": "evening"},
        ),
        ("round trip DEL BOM 12 Dec", D, {"trip_type": ROUND_TRIP, "ambiguous": True}),
        ("DEL⇄BOM 12 Dec", D, {"trip_type": ROUND_TRIP, "ambiguous": True}),
        # month rollover
        (
            "DEL to BOM 28 Dec back 2nd",
            date(2026, 12, 28),
            {"trip_type": ROUND_TRIP, "return_date": date(2027, 1, 2)},
        ),
        (
            "BLR to DEL 30 Dec back in 3 days",
            date(2026, 12, 30),
            {"trip_type": ROUND_TRIP, "return_date": date(2027, 1, 2)},
        ),
        (
            "DEL to BOM 5 Nov back 31st",
            date(2026, 11, 5),
            {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 31)},
        ),
        ("return Jan 5", D, {"trip_type": ROUND_TRIP, "return_date": date(2027, 1, 5)}),
        # same-day return
        ("DEL to BOM 12 Dec back same day", D, {"trip_type": ROUND_TRIP, "return_date": D}),
        ("day trip to Mumbai 12 Dec", D, {"trip_type": ROUND_TRIP, "return_date": D}),
        # return before departure (a past date for this trip)
        (
            "DEL to BOM 12 Dec back 10th Dec",
            D,
            {
                "trip_type": ROUND_TRIP,
                "ambiguous": True,
                "reason": "The return date 10 Dec is before the departure date 12 Dec.",
            },
        ),
        ("back in a week", D, {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 19)}),
        ("Mumbai 12 Dec, 3 nights", D, {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 15)}),
        (
            "back on Monday morning",
            D,
            {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 14), "return_time_pref": "morning"},
        ),
        (
            "coming back friday night",
            D,
            {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 18), "return_time_pref": "evening"},
        ),
        ("DEL to BOM 12 Dec +3d", D, {"trip_type": ROUND_TRIP, "return_date": date(2026, 12, 15)}),
        ("DEL to BOM 12 Dec one way", D, {"trip_type": ONE_WAY}),
        ("DEL to BOM 12 Dec", D, {}),
    ],
)
def test_parse_hints(text, depart, expected):
    assert trip.parse_hints(text, depart) == expected


# --- model reading + hints + form fields (claude_agent.apply_trip) -------------


def _ex(**kw):
    return {
        "status": "ok",
        "origin": "DEL",
        "destination": "BOM",
        "date_from": "2026-12-12",
        "return_from": None,
        "trip_type": "one_way",
        "return_time_pref": "any",
        "flex_days": 0,
        "passengers": 1,
        **kw,
    }


def test_hint_dates_win_over_the_model():
    # The model slipped on the arithmetic; "back in 3 days" is worked out in Python.
    ex = claude_agent.apply_trip(
        _ex(trip_type="round_trip", return_from="2026-12-16"), "DEL BOM 12 Dec back in 3 days"
    )
    assert ex["trip"]["return_date"] == "2026-12-15" == ex["return_from"]


def test_round_trip_without_return_asks():
    ex = claude_agent.apply_trip(_ex(trip_type="round_trip"), "round trip DEL to BOM 12 Dec")
    assert ex["status"] == "need_info" and ex["need_return"] is True
    err = claude_agent._route_error(ex)
    assert err["need_return"] is True


def test_form_fields_override_the_text_and_are_listed():
    ex = claude_agent.apply_trip(
        _ex(trip_type="round_trip", return_from="2026-12-15"),
        "DEL BOM 12 Dec back 15th",
        {"trip_type": "round_trip", "return_date": "2026-12-18", "return_time_pref": "evening"},
    )
    assert ex["trip"]["return_date"] == "2026-12-18"
    assert ex["trip"]["return_time_pref"] == "evening"
    assert ex["overridden"] == ["return_date", "return_time_pref"]


def test_one_way_button_clears_the_return():
    ex = claude_agent.apply_trip(
        _ex(trip_type="round_trip"), "round trip DEL BOM 12 Dec", {"trip_type": "one_way"}
    )
    assert ex["trip"]["trip_type"] == "one_way" and ex["return_from"] is None


def test_plus_days_button():
    ex = claude_agent.apply_trip(
        _ex(trip_type="round_trip"), "round trip DEL BOM 12 Dec", {"return_in_days": 2}
    )
    assert ex["trip"]["return_date"] == "2026-12-14"


def test_extraction_sends_a_json_schema(monkeypatch):
    seen = {}

    def plain_json(*a, **k):
        seen.update(k)
        return _ex()

    monkeypatch.setattr(claude_agent, "_plain_json", plain_json)
    claude_agent._extract_route("DEL to BOM 12 Dec", "m", None)
    schema = seen["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert schema["properties"]["trip_type"]["enum"] == ["one_way", "round_trip"]


def test_page_departure_is_the_one_searched():
    ex = claude_agent.apply_trip(
        _ex(), "DEL BOM 12 Dec", {"trip_type": "round_trip", "depart_date": "2026-12-13", "return_in_days": 2}
    )
    assert (ex["date_from"], ex["return_from"]) == ("2026-12-13", "2026-12-15")
    assert "depart_date" in ex["overridden"]
