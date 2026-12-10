"""Slack shows the top 5 offers as soon as LetsFG answers, then the AI's pick."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from traveldesk import agents
from traveldesk.clients import letsfg_rest
from traveldesk.slack import app as bot_app
from traveldesk.web import offers as offer_logic


def _offer(oid, price, dep="2026-12-15T06:05:00", arr="2026-12-15T08:25:00", stops=0):
    segs = [
        {
            "airline": "6E",
            "airline_name": "IndiGo",
            "origin": "DEL",
            "destination": "BOM",
            "departure": dep,
            "arrival": arr,
        }
    ]
    segs += [dict(segs[0], destination="GOI")] * stops
    return {
        "id": oid,
        "price": price,
        "price_total": price,
        "currency": "INR",
        "outbound": {"segments": segs},
    }


OFFERS = [_offer(f"o{i}", 5000 + 100 * i) for i in range(8)]


def test_top_offers_are_the_picks_then_the_cheapest():
    top = offer_logic.top_offers(OFFERS, 5)
    assert len(top) == 5
    assert len({id(o) for _, o in top}) == 5
    assert top[: len(offer_logic.rank(OFFERS))] == offer_logic.rank(OFFERS)
    assert offer_logic.top_offers(OFFERS[:2], 5) == offer_logic.top_offers(OFFERS[:2], 2)


@pytest.fixture
def stub(monkeypatch):
    a = agents.get_agent()
    monkeypatch.setattr(a.config, "MAX_PRICE", None)
    order = []

    def search(*_a, **_k):
        order.append("search")
        return {"status": "ok", "search_id": "S", "offers": OFFERS, "currency": "INR"}

    def plain_json(model, system, prompt, **k):
        order.append(k["task_kind"])
        if k["task_kind"] == "extract":
            return {
                "status": "ok",
                "origin": "DEL",
                "destination": "BOM",
                "origin_city": "Delhi",
                "destination_city": "Mumbai",
                "date_from": "2026-12-15",
                "return_from": None,
            }
        return {"status": "picked", "offer_id": "o0", "summary": "6E DEL-BOM"}

    monkeypatch.setattr(letsfg_rest, "search_flights", search)
    monkeypatch.setattr(a, "_plain_json", plain_json)
    return order


def test_slack_posts_top_five_before_the_pick(stub):
    order = stub
    client = MagicMock()
    client.chat_postMessage.side_effect = lambda **kw: order.append(("post", kw)) or {"ts": "2.0"}
    bot_app.run_search(client, "D1", "1.0", "UEMP1", "DEL to BOM 15 Dec", {})
    posts = [x[1] for x in order if isinstance(x, tuple)]
    steps = [x if isinstance(x, str) else "post" for x in order]
    assert steps == ["extract", "search", "post", "pick", "post"]
    top, card = posts
    assert top["thread_ts"] == "1.0"  # in the request's thread
    assert top["text"].startswith("Found 8 flights. Top 5 while I pick")
    assert top["text"].count("\n• ") == 5 and "₹5,000" in top["text"]
    assert "Confirm your travel booking" in card["text"]


def test_a_failed_top_offers_post_does_not_stop_the_pick(stub):
    client = MagicMock()
    calls = []

    def post(**kw):
        calls.append(kw)
        if kw.get("thread_ts") == "1.0" and "Top 5" in kw.get("text", ""):
            raise RuntimeError("slack down")
        return {"ts": "2.0"}

    client.chat_postMessage.side_effect = post
    bot_app.run_search(client, "D1", "1.0", "UEMP1", "DEL to BOM 15 Dec", {})
    assert "Confirm your travel booking" in calls[-1]["text"]


def test_agents_without_on_offers_still_work():
    class OldAgent:
        def pick(self, text, traveller, booking_id=None):
            return {"status": "no_match", "message": "none"}

    out = bot_app._call_agent_pick(OldAgent(), "x", {}, 1, on_offers=lambda *a: None)
    assert out["status"] == "no_match"
