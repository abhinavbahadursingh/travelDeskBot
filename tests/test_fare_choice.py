"""Round trip: the combined fare or two one-way tickets, and how pick() gets there."""

import logging
from types import SimpleNamespace

import pytest

from traveldesk import config
from traveldesk.agents import claude_agent
from traveldesk.booking import fare_choice


def o(price, oid="X"):
    return {"id": oid, "price_total": price}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(config, "SPLIT_MIN_SAVINGS_INR", 1000.0)
    monkeypatch.setattr(config, "SPLIT_MIN_SAVINGS_PCT", 10.0)
    monkeypatch.setattr(config, "SPLIT_SEARCH", True)
    monkeypatch.setattr(config, "MAX_PRICE", None)


def test_threshold_is_the_higher_of_rupees_and_percent():
    assert fare_choice.threshold(5000, "INR") == 1000  # 10 % = 500
    assert fare_choice.threshold(20000, "INR") == 2000  # 10 % = 2000


@pytest.mark.parametrize(
    "rt,out,ret,winner,reason",
    [
        (14200, 7000, 6600, "round_trip", "below_threshold"),  # saves 600 < 1420
        (14200, 6000, 6000, "split", "saves_enough"),  # saves 2200 ≥ 1420
        (8000, 3500, 3500, "split", "saves_enough"),  # saves 1000 = ₹1,000 floor
        (8000, 3600, 3500, "round_trip", "below_threshold"),  # saves 900
        (8000, 4500, 4000, "round_trip", "below_threshold"),  # split dearer
        (8000, None, 3000, "round_trip", "no_split_pair"),
        (None, 3000, 3000, "split", "no_round_trip_fare"),
    ],
)
def test_choose(rt, out, ret, winner, reason, caplog):
    caplog.set_level(logging.INFO, "traveldesk.fare_choice")
    c = fare_choice.choose(o(rt) if rt else None, o(out) if out else None, o(ret) if ret else None, "INR")
    assert (c.winner, c.reason) == (winner, reason)
    # Both prices are logged whichever wins.
    line = caplog.records[-1].getMessage()
    assert f"winner={winner}" in line and f"rt={rt or '-'}" in line


def test_foreign_currency_without_rate_keeps_combined(monkeypatch):
    from traveldesk.ops import fx

    def no_rate(*a, **k):
        raise fx.FxUnavailable("down")

    monkeypatch.setattr(fx, "inr_rate", no_rate)
    c = fare_choice.choose(o(1000), o(300), o(300), "USD")
    assert (c.winner, c.reason) == ("round_trip", "no_fx_rate")


def test_foreign_currency_converts_the_rupee_floor(monkeypatch):
    from decimal import Decimal

    from traveldesk.ops import fx

    monkeypatch.setattr(fx, "inr_rate", lambda cur, on: (Decimal("100"), on))  # ₹1,000 = 10 units
    assert fare_choice.threshold(50, "EUR") == 10  # 10 % = 5


def test_allowance_pause(monkeypatch):
    assert not fare_choice.allowance_low()
    fare_choice.note_search({"status": "failed", "http_status": 429})
    assert fare_choice.allowance_low()


def test_time_filter_uses_the_return_legs_departure():
    evening = {"id": "E", "inbound": {"segments": [{"departure": "2026-12-15T19:10:00"}]}}
    morning = {"id": "M", "inbound": {"segments": [{"departure": "2026-12-15T07:10:00"}]}}
    assert fare_choice.filter_time([evening, morning], "evening", "inbound") == [evening]


# --- pick() end to end, LetsFG and Claude faked -------------------------------


def seg(o, d, dep):
    return {
        "origin": o,
        "destination": d,
        "departure": dep,
        "arrival": dep,
        "airline": "6E",
        "origin_country": "IN",
        "destination_country": "IN",
    }


def rt_offer(oid, price, ret_dep="2026-12-15T19:00:00"):
    return {
        "id": oid,
        "price_total": price,
        "currency": "INR",
        "outbound": {"segments": [seg("DEL", "BOM", "2026-12-12T08:00:00")]},
        "inbound": {"segments": [seg("BOM", "DEL", ret_dep)]},
    }


def ow_offer(oid, price, o_, d_, dep):
    return {"id": oid, "price_total": price, "currency": "INR", "outbound": {"segments": [seg(o_, d_, dep)]}}


def fake_letsfg(monkeypatch, *, rt, out, ret, calls):
    def search(origin, dest, date_from, *, return_from=None, **k):
        calls.append((origin, dest, date_from, return_from))
        if return_from:
            offers, sid = rt, "S-RT"
        elif origin == "DEL":
            offers, sid = out, f"S-OUT-{date_from}"
        else:
            offers, sid = ret, f"S-RET-{date_from}"
        if offers is None:
            return {"status": "failed", "http_status": 429, "message": "quota"}
        return {"status": "ok", "search_id": sid, "offers": offers, "currency": "INR"}

    monkeypatch.setattr(claude_agent.letsfg_rest, "search_flights", search)


def fake_claude(monkeypatch, extract):
    """Extraction answers `extract`; each pick takes the cheapest offer it was shown."""

    def plain_json(model, system, prompt, *, task_kind, **k):
        if task_kind == "extract":
            return extract
        import json
        import re

        offers = json.loads(re.search(r"Offers JSON:\n(.*)", prompt, re.S).group(1))
        best = min(offers, key=lambda x: x["price"])
        return {"status": "picked", "offer_id": best["id"], "summary": f"pick {best['id']}"}

    monkeypatch.setattr(claude_agent, "_plain_json", plain_json)


EXTRACT = {
    "status": "ok",
    "origin": "DEL",
    "destination": "BOM",
    "origin_city": "New Delhi",
    "destination_city": "Mumbai",
    "date_from": "2026-12-12",
    "return_from": "2026-12-15",
    "trip_type": "round_trip",
    "return_time_pref": "any",
    "flex_days": 0,
    "passengers": 1,
    "message": "",
}


def test_pick_round_trip_fare_wins_by_default(monkeypatch):
    calls = []
    fake_letsfg(
        monkeypatch,
        rt=[rt_offer("RT1", 14200)],
        out=[ow_offer("O1", 7000, "DEL", "BOM", "2026-12-12T08:00:00")],
        ret=[ow_offer("R1", 6600, "BOM", "DEL", "2026-12-15T19:00:00")],
        calls=calls,
    )
    fake_claude(monkeypatch, EXTRACT)
    out = claude_agent.pick("DEL to BOM 12 Dec back 15th", {})
    assert out["status"] == "picked" and out["fare_kind"] == "round_trip"
    assert out["offer_id"] == "RT1" and out["search_id"] == "S-RT"
    assert out["fare_choice"]["split_price"] == 13600 and out["fare_choice"]["reason"] == "below_threshold"
    assert set(calls) == {
        ("DEL", "BOM", "2026-12-12", "2026-12-15"),
        ("DEL", "BOM", "2026-12-12", None),
        ("BOM", "DEL", "2026-12-15", None),
    }


def test_pick_split_when_it_saves_enough(monkeypatch):
    fake_letsfg(
        monkeypatch,
        rt=[rt_offer("RT1", 14200)],
        out=[ow_offer("O1", 6000, "DEL", "BOM", "2026-12-12T08:00:00")],
        ret=[ow_offer("R1", 6000, "BOM", "DEL", "2026-12-15T19:00:00")],
        calls=[],
    )
    fake_claude(monkeypatch, EXTRACT)
    out = claude_agent.pick("DEL to BOM 12 Dec back 15th", {})
    assert out["fare_kind"] == "split" and out["price"] == 12000
    outbound, back = out["legs"]
    assert (outbound["leg"], outbound["offer_id"], outbound["search_id"]) == (
        "outbound",
        "O1",
        "S-OUT-2026-12-12",
    )
    assert (back["leg"], back["offer_id"], back["origin"], back["destination"]) == (
        "return",
        "R1",
        "BOM",
        "DEL",
    )
    assert "offer_id" not in out  # never booked as one ticket by mistake


def test_return_time_pref_filters_both_kinds(monkeypatch):
    extract = {**EXTRACT, "return_time_pref": "evening"}
    fake_letsfg(
        monkeypatch,
        rt=[rt_offer("RT-AM", 9000, "2026-12-15T07:00:00"), rt_offer("RT-PM", 14200)],
        out=[ow_offer("O1", 3000, "DEL", "BOM", "2026-12-12T08:00:00")],
        ret=[
            ow_offer("R-AM", 2000, "BOM", "DEL", "2026-12-15T07:00:00"),
            ow_offer("R-PM", 4000, "BOM", "DEL", "2026-12-15T20:00:00"),
        ],
        calls=[],
    )
    fake_claude(monkeypatch, extract)
    out = claude_agent.pick("DEL to BOM 12 Dec back 15th evening", {})
    # Evening only: RT-PM 14,200 vs O1 + R-PM 7,000 → split.
    assert out["fare_choice"]["round_trip_price"] == 14200
    assert [leg["offer_id"] for leg in out["legs"]] == ["O1", "R-PM"]


def test_flex_searches_one_way_legs_only(monkeypatch):
    calls = []
    fake_letsfg(
        monkeypatch,
        rt=[rt_offer("RT1", 9000)],
        out=[ow_offer("O1", 7000, "DEL", "BOM", "2026-12-12T08:00:00")],
        ret=[ow_offer("R1", 6600, "BOM", "DEL", "2026-12-15T19:00:00")],
        calls=calls,
    )
    fake_claude(monkeypatch, {**EXTRACT, "flex_days": 2})
    claude_agent.pick("DEL to BOM 12 Dec back 15th, flexible by 2 days", {})
    combined = [c for c in calls if c[3]]
    outbound_days = sorted(c[2] for c in calls if c[0] == "DEL" and not c[3])
    assert combined == [("DEL", "BOM", "2026-12-12", "2026-12-15")]
    assert outbound_days == ["2026-12-11", "2026-12-12", "2026-12-13"]  # capped at ±1


def test_quota_answer_falls_back_to_combined_and_pauses_split(monkeypatch):
    calls = []
    fake_letsfg(monkeypatch, rt=[rt_offer("RT1", 14200)], out=None, ret=None, calls=calls)
    fake_claude(monkeypatch, EXTRACT)
    out = claude_agent.pick("DEL to BOM 12 Dec back 15th", {})
    assert out["fare_kind"] == "round_trip" and out["fare_choice"]["reason"] == "no_split_pair"
    assert fare_choice.allowance_low()
    calls.clear()
    claude_agent.pick("DEL to BOM 12 Dec back 15th", {})
    assert calls == [("DEL", "BOM", "2026-12-12", "2026-12-15")]  # combined only now


def test_one_way_runs_one_search(monkeypatch):
    calls = []
    fake_letsfg(
        monkeypatch,
        rt=[],
        out=[ow_offer("O1", 3000, "DEL", "BOM", "2026-12-12T08:00:00")],
        ret=[],
        calls=calls,
    )
    fake_claude(monkeypatch, {**EXTRACT, "return_from": None, "trip_type": "one_way"})
    out = claude_agent.pick("DEL to BOM 12 Dec", {})
    assert out["offer_id"] == "O1" and "fare_kind" not in out
    assert calls == [("DEL", "BOM", "2026-12-12", None)]


def test_plain_json_sends_output_config(monkeypatch):
    sent = {}

    class Messages:
        def create(self, **k):
            sent.update(k)
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text='{"status": "ok"}')],
                usage=None,
                stop_reason="end_turn",
            )

    monkeypatch.setattr(claude_agent, "_client", lambda: SimpleNamespace(messages=Messages()))
    claude_agent._plain_json("m", "s", "p", task_kind="extract", booking_id=None, schema={"type": "object"})
    assert sent["output_config"] == {"format": {"type": "json_schema", "schema": {"type": "object"}}}
