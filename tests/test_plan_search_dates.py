"""Regression: every planner flight search on 3–4 Dec 2026 failed with
"Departure date not specified". The planner searched with text that had no date
("Delhi to Mumbai") and the date only in the trip fields; the search reads the
text first and stopped at need_info before the fields were applied
(agents.claude_agent.apply_trip). The planner's text now carries the dates.

Claude's extraction is faked with what it did on 3–4 Dec: no date in the text →
need_info. Everything after it (apply_trip, the trip fields) is the real code."""

from __future__ import annotations

import re

import pytest

from tests.test_trip_planner import reading
from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.plan import steps

START, END = "2026-12-15", "2026-12-17"


@pytest.fixture
def claude_reads_dates_from_text_only(monkeypatch):
    def extract(request, model, booking_id, wrong=None):
        dates = re.findall(r"\d{4}-\d{2}-\d{2}", request)
        base = {"origin": "DEL", "destination": "BOM", "return_from": None, "trip_type": None}
        if not dates:
            return base | {"status": "need_info", "date_from": "",
                           "message": "Departure date not specified; assumed tomorrow (2026-12-04)"}  # fmt: skip
        return base | {
            "status": "ok",
            "date_from": dates[0],
            "return_from": dates[1] if len(dates) > 1 else None,
        }

    monkeypatch.setattr(agent, "_extract_route", extract)


def _extract(text, fields):
    return agent.extract_trip(text, config.CLAUDE_HAIKU_MODEL, None, overrides=fields)


def test_the_old_dateless_text_stops_before_the_trip_fields(claude_reads_dates_from_text_only):
    u = reading(origin_city="Delhi", destination_city="Mumbai", start_date=START, end_date=END)
    _, fields = steps.flight_request(u)
    ex = _extract("Delhi to Mumbai", fields)  # what the planner sent on 3–4 Dec
    assert ex["status"] == "need_info" and "not specified" in ex["message"]


def test_the_planner_text_now_reaches_a_dated_search(claude_reads_dates_from_text_only):
    u = reading(origin_city="Delhi", destination_city="Mumbai", start_date=START, end_date=END)
    text, fields = steps.flight_request(u)
    ex = _extract(text, fields)
    assert ex.get("status") != "need_info"
    assert agent._route_error(ex) is None
    assert (ex["date_from"], ex["return_from"]) == (START, END)


def test_repeated_search_failures_log_and_alert_once(monkeypatch, caplog):
    posted = []
    monkeypatch.setattr(steps, "_ops_alert", posted.append)
    monkeypatch.setattr(
        steps.searches, "find_offers", lambda text, fields: {"status": "need_info", "message": "no date"}
    )
    steps.search_ok()
    u = reading(start_date=START, end_date=END)
    for _ in range(5):
        with pytest.raises(steps.StepError):
            steps.flights(u)
    assert len(posted) == 1 and "3 flight searches in a row failed" in posted[0]
    assert any(r.levelname == "ERROR" and "5 in a row" in r.getMessage() for r in caplog.records)


def test_no_flights_found_is_not_a_failure_and_success_resets(monkeypatch):
    posted = []
    monkeypatch.setattr(steps, "_ops_alert", posted.append)
    steps.search_ok()
    monkeypatch.setattr(
        steps.searches, "find_offers", lambda text, fields: {"status": "no_match", "message": "none"}
    )
    for _ in range(4):
        with pytest.raises(steps.StepError):
            steps.flights(reading(start_date=START, end_date=END))
    assert posted == [] and steps._fails["count"] == 0
