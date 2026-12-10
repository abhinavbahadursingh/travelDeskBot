"""Search timing instrumentation: one request_timings row per search, stages add up
to the total, and ai_usage.duration_ms is filled. Claude, LetsFG and Slack are stubbed."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from traveldesk import agents, config, timing
from traveldesk.clients import letsfg_rest
from traveldesk.slack import app as bot_app
from traveldesk.storage import db
from traveldesk.web.searches import SearchStore

STAGES = [f"{s}_ms" for s in timing.STAGES]
OFFER = {"id": "O1", "price": 5000, "currency": "INR"}


def _rows(request_id):
    with sqlite3.connect(config.DATABASE_PATH) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM request_timings WHERE request_id=?", (request_id,))]


@pytest.fixture
def stub_ai_and_search(monkeypatch):
    # The module run_search will use (other tests reload claude_agent).
    claude_agent = agents.get_agent()
    replies = iter(
        [
            '{"origin":"DEL","destination":"BOM","date_from":"2026-12-15","return_from":null,"status":"ok"}',
            '{"status":"picked","offer_id":"O1","summary":"6E 1 DEL-BOM","message":"cheapest"}',
        ]
    )

    def create(**_kw):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=next(replies))],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            stop_reason="end_turn",
        )

    monkeypatch.setattr(
        claude_agent, "_client", lambda: SimpleNamespace(messages=SimpleNamespace(create=create))
    )

    def search(*_a, **_kw):
        timing.mark("first_results")
        return {"status": "ok", "search_id": "S1", "offers": [OFFER], "currency": "INR"}

    monkeypatch.setattr(letsfg_rest, "search_flights", search)


def test_slack_search_writes_one_timing_row(stub_ai_and_search):
    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "1.0"}
    bot_app.run_search(client, "D1", "1.0", "UEMP1", "DEL to BOM 15 Dec", {}, ack_ms=12)
    row = _rows_for_channel("slack")[-1]
    assert row["outcome"] == "picked"
    assert row["ack_ms"] == 12
    assert row["ai_calls"] == 2
    assert row["offers_found"] == 1
    assert all(row[s] is not None for s in STAGES)
    assert sum(row[s] for s in STAGES) == pytest.approx(row["total_ms"], abs=len(STAGES))
    usage = db.usage_for_booking(row["booking_id"])
    # booking_rule logs its check too (provider 'rule'), before the model pick
    assert [(u["task_kind"], u["provider"]) for u in usage] == [
        ("extract", "claude"),
        ("pick", "rule"),
        ("pick", "claude"),
    ]
    assert all(u["duration_ms"] is not None for u in usage)


def test_web_search_row_gets_response_sent_when_the_page_reads_it():
    store = SearchStore(runner=lambda _t: {"status": "no_match", "message": "none"}, workers=1)
    job = store.start("UEMP1", "DEL to BOM")
    store._pool.shutdown(wait=True)
    (before,) = _rows(f"web-{job.id}")
    assert before["outcome"] == "no_match" and before["total_ms"] is None
    job.delivered()
    job.delivered()  # a second poll changes nothing
    (after,) = _rows(f"web-{job.id}")
    assert after["response_sent_ms"] is not None and after["total_ms"] is not None
    assert timing.current() is None


def _rows_for_channel(channel):
    with sqlite3.connect(config.DATABASE_PATH) as c:
        c.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in c.execute("SELECT * FROM request_timings WHERE channel=? ORDER BY id", (channel,))
        ]
