"""Relative departure days ("tomorrow", "next day", "next Monday", "kal") are worked
out in Python from today in IST and win over the model's date."""

from __future__ import annotations

from datetime import date

import pytest

from traveldesk.agents import claude_agent
from traveldesk.booking import trip

WED = date(2026, 12, 2)  # a Wednesday


@pytest.mark.parametrize(
    "text, want",
    [
        ("DEL to BOM tomorrow", date(2026, 12, 3)),
        ("DEL to BOM tmrw morning", date(2026, 12, 3)),
        ("DEL to BOM next day", date(2026, 12, 3)),
        ("DEL to BOM today", WED),
        ("DEL to BOM day after tomorrow", date(2026, 12, 4)),
        ("DEL to BOM in 3 days", date(2026, 12, 5)),
        ("DEL to BOM 2 days from now", date(2026, 12, 4)),
        ("DEL to BOM in a week", date(2026, 12, 9)),
        ("DEL to BOM next Monday", date(2026, 12, 7)),
        ("DEL to BOM on monday", date(2026, 12, 7)),
        ("DEL to BOM this Friday", date(2026, 12, 4)),
        ("DEL to BOM coming sat", date(2026, 12, 5)),
        ("DEL to BOM Wednesday", date(2026, 12, 9)),  # today is Wednesday: the next one
        ("DEL to BOM Monday next week", date(2026, 12, 7)),
        ("DEL to BOM next week Friday", date(2026, 12, 11)),
        # Hindi, romanized and Devanagari
        ("delhi se mumbai kal", date(2026, 12, 3)),
        ("parso pune jana hai", date(2026, 12, 4)),
        ("agle somvar delhi se mumbai", date(2026, 12, 7)),
        ("दिल्ली से मुंबई कल", date(2026, 12, 3)),
        ("अगले शुक्रवार मुंबई", date(2026, 12, 4)),
        # the return clause is not the departure
        ("DEL to BOM tomorrow, back next friday", date(2026, 12, 3)),
        ("DEL to BOM next Monday, return in 3 days", date(2026, 12, 7)),
        ("DEL to BOM friday +2d", date(2026, 12, 4)),
        # nothing for Python to settle: the model's reading stands
        ("DEL to BOM 15 Dec", None),
        ("DEL to BOM tomorrow 15th", None),  # a written date as well
        ("DEL to BOM tomorrow or friday", None),  # two different days
        ("DEL to BOM, back friday", None),  # only a return day
        ("Kalyan to Pune", None),
        ("I want to go to Mumbai", None),
    ],
)
def test_parse_depart(text, want):
    assert trip.parse_depart(text, WED) == want


def test_a_sunday_next_monday_is_tomorrow():
    assert trip.parse_depart("next monday", date(2026, 12, 6)) == date(2026, 12, 7)


def test_a_monday_next_monday_is_in_a_week():
    assert trip.parse_depart("next monday", date(2026, 12, 7)) == date(2026, 12, 14)


def test_back_next_day_is_the_day_after_departure():
    assert trip.parse_hints("DEL to BOM 12 Dec, back next day", date(2026, 12, 12)) == {
        "trip_type": trip.ROUND_TRIP,
        "return_date": date(2026, 12, 13),
    }


def _ex(**kw):
    return {
        "status": "ok",
        "origin": "DEL",
        "destination": "BOM",
        "date_from": "2026-12-08",  # the model slipped by a day
        "return_from": None,
        "trip_type": "one_way",
        "return_time_pref": "any",
        "flex_days": 0,
        "passengers": 1,
        **kw,
    }


@pytest.fixture(autouse=True)
def wednesday(monkeypatch):
    monkeypatch.setattr(trip, "today", lambda: WED)


def test_the_text_wins_over_the_model():
    ex = claude_agent.apply_trip(_ex(), "DEL to BOM next Monday")
    assert ex["date_from"] == "2026-12-07" and ex["trip"]["depart_date"] == "2026-12-07"


def test_return_counts_from_the_corrected_departure():
    ex = claude_agent.apply_trip(_ex(trip_type="round_trip"), "DEL to BOM tomorrow, back in 3 days")
    assert (ex["date_from"], ex["return_from"]) == ("2026-12-03", "2026-12-06")


def test_a_missing_date_is_filled_when_the_route_is_complete():
    ex = claude_agent.apply_trip(
        _ex(status="need_info", date_from="", message="date missing"), "DEL to BOM agle somvar"
    )
    assert ex["status"] == "ok" and ex["date_from"] == "2026-12-07"


def test_need_info_about_the_route_stays():
    ex = claude_agent.apply_trip(_ex(status="need_info", destination="", message="where to?"), "DEL tomorrow")
    assert ex["status"] == "need_info"


def test_the_page_departure_still_wins():
    ex = claude_agent.apply_trip(_ex(), "DEL to BOM tomorrow", {"depart_date": "2026-12-10"})
    assert ex["date_from"] == "2026-12-10"


def test_the_prompt_lists_the_next_two_weeks(monkeypatch):
    seen = {}

    def plain_json(model, system, prompt, **k):
        seen["system"] = system
        return _ex()

    monkeypatch.setattr(claude_agent, "_plain_json", plain_json)
    claude_agent._extract_route("DEL to BOM next Monday", "m", None)
    assert "Wednesday 2026-12-02" in seen["system"]
    assert "Mon 2026-12-07" in seen["system"] and "Wed 2026-12-16" in seen["system"]


# --- Thu 3 Dec 2026 in IST, around midnight ------------------------------------------------
# Rule (same on the /book page, traveldeskbot-UI src/lib/trip.ts departFromText):
# "Friday" and "next Friday" = the next Friday after today; "next week" alone names no day.

THU = date(2026, 12, 3)
_REAL_TODAY = trip.today  # taken at import: the autouse fixture above replaces trip.today


@pytest.mark.parametrize(
    "text, want",
    [
        ("DEL to patna next friday", date(2026, 12, 4)),
        ("DEL to patna friday", date(2026, 12, 4)),
        ("DEL to patna tomorrow", date(2026, 12, 4)),
        ("DEL to patna next week", None),  # no day named: left to the model
        ("DEL to patna friday next week", date(2026, 12, 11)),
    ],
)
def test_relative_days_on_a_thursday(text, want):
    assert trip.parse_depart(text, THU) == want


@pytest.mark.parametrize(
    "utc, today_ist",
    [
        ("2026-12-02T18:29:00+00:00", date(2026, 12, 2)),  # 23:59 IST Wednesday
        ("2026-12-02T18:30:00+00:00", date(2026, 12, 3)),  # 00:00 IST Thursday
        ("2026-12-02T18:31:00+00:00", date(2026, 12, 3)),  # 00:01 IST
    ],
)
def test_today_is_the_ist_day_around_midnight(monkeypatch, utc, today_ist):
    from datetime import datetime

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(utc).astimezone(tz)

    monkeypatch.setattr(trip, "datetime", Frozen)
    assert _REAL_TODAY() == today_ist
    # "next friday" just before midnight (Wed) and just after (Thu) is the same Friday.
    assert trip.parse_depart("DEL to patna next friday", _REAL_TODAY()) == date(2026, 12, 4)
