"""BOOKING_RULE in Python (agents/booking_rule.py): picks without a model when the request is clear."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from traveldesk.agents import booking_rule
from traveldesk.storage import db

# The rule booking_rule.py implements. If BOOKING_RULE changes, update booking_rule.py, then this copy.
STORED_RULE = (
    "Pick the cheapest nonstop economy flight inside the requested time window. "
    "If there is no nonstop, pick the cheapest one-stop flight with total journey under 6 hours."
)


@pytest.fixture(autouse=True)
def rule_on(monkeypatch):
    monkeypatch.setattr(booking_rule.config, "BOOKING_RULE", STORED_RULE)


def _seg(o, d, dep, arr, no="6E 1", cabin=""):
    return {"origin": o, "destination": d, "departure": dep, "arrival": arr, "airline": no[:2], "flight_no": no,
            "airline_name": "IndiGo", "cabin_class": cabin}  # fmt: skip


def offer(oid, price, *legs, currency="INR"):
    """legs: lists of segments; the first is the outbound, the second the inbound."""
    out = {"id": oid, "price": price, "currency": currency}
    for key, segs in zip(("outbound", "inbound"), legs, strict=False):
        out[key] = {"segments": segs}
    return out


def nonstop(day="2026-12-22", dep="07:00", arr="09:10", no="6E 1", o="DEL", d="BOM", cabin=""):
    return [_seg(o, d, f"{day}T{dep}:00", f"{day}T{arr}:00", no, cabin)]


def one_stop(dep="07:00", arr="12:00", no="6E 2", o="DEL", d="BOM", day="2026-12-22"):
    return [
        _seg(o, "AMD", f"{day}T{dep}:00", f"{day}T09:00:00", no),
        _seg("AMD", d, f"{day}T10:00:00", f"{day}T{arr}:00", no + "1"),
    ]


def pick(request, *offers, leg=""):
    return booking_rule.pick_offer(request, list(offers), leg=leg)


# --- the rule text -------------------------------------------------------------------


def test_rule_text_is_the_one_implemented():
    """Fails when the rule changes: update booking_rule.py for the new text, then STORED_RULE."""
    assert booking_rule.RULE_TEXT == STORED_RULE
    example = Path(__file__).resolve().parent.parent / ".env.example"
    line = next(x for x in example.read_text().splitlines() if x.startswith("BOOKING_RULE="))
    assert line.removeprefix("BOOKING_RULE=").strip() == STORED_RULE


def test_a_changed_rule_leaves_every_pick_to_the_model(monkeypatch):
    monkeypatch.setattr(booking_rule.config, "BOOKING_RULE", STORED_RULE.replace("6 hours", "8 hours"))
    res = pick("DEL to BOM 22 Dec", offer("A", 5000, nonstop()))
    assert res.offer_id is None and res.reason == "uncertain: BOOKING_RULE changed"


# --- what it picks -------------------------------------------------------------------


def test_cheapest_nonstop_beats_a_cheaper_one_stop():
    res = pick("DEL to BOM 22 Dec", offer("A", 6000, nonstop()), offer("B", 4000, one_stop()),
               offer("C", 5500, nonstop(no="AI 9")))  # fmt: skip
    assert (res.offer_id, res.reason) == ("C", "picked")


def test_time_window_uses_the_bots_windows():
    offers = [
        offer("EARLY", 3000, nonstop(dep="04:30", arr="06:40")),  # before morning (05:00)
        offer("MORN", 5000, nonstop(dep="11:55", arr="14:00", no="AI 1")),
        offer("NOON", 4000, nonstop(dep="12:00", arr="14:10", no="AI 2")),  # afternoon starts 12:00
        offer("EVE", 3500, nonstop(dep="18:00", arr="20:10", no="AI 3")),
    ]
    assert pick("DEL to BOM 22 Dec morning", *offers).offer_id == "MORN"
    assert pick("DEL to BOM 22 Dec afternoon", *offers).offer_id == "NOON"
    assert pick("delhi se mumbai 22 dec shaam", *offers).offer_id == "EVE"
    assert pick("DEL to BOM 22 Dec", *offers).offer_id == "EARLY"


def test_no_nonstop_takes_the_cheapest_one_stop_under_6_hours():
    res = pick("DEL to BOM 22 Dec", offer("LONG", 3000, one_stop(dep="07:00", arr="13:00")),  # exactly 6 h
               offer("OK", 4500, one_stop(dep="07:00", arr="12:30", no="AI 5")),
               offer("TWO", 2000, one_stop() + [_seg("BOM", "GOI", "2026-12-22T13:00:00", "2026-12-22T14:00:00")]))  # fmt: skip
    assert (res.offer_id, res.message) == ("OK", "No nonstop: cheapest one-stop flight under 6 hours.")


def test_journey_time_counts_the_time_zones():
    """DEL 23:00 → DXB 02:30 local is 5 h, not 3.5 h; LetsFG's total wins when given."""
    leg = [_seg("DEL", "MCT", "2026-12-22T23:00:00", "2026-12-23T00:30:00"),
           _seg("MCT", "DXB", "2026-12-23T01:30:00", "2026-12-23T02:30:00")]  # fmt: skip
    o = offer("A", 9000, leg)
    assert booking_rule._leg_seconds(o, 0, leg) == 5 * 3600
    o["outbound"]["total_duration_seconds"] = 7 * 3600
    assert booking_rule._leg_seconds(o, 0, leg) == 7 * 3600
    assert pick("DEL to DXB 22 Dec", o).reason == "no_match"


def test_nothing_fits():
    assert pick("DEL to BOM 22 Dec evening", offer("A", 5000, nonstop())).reason == "no_match"


def test_business_cabin_is_not_economy():
    res = pick("DEL to BOM 22 Dec", offer("BIZ", 3000, nonstop(cabin="business")),
               offer("ECO", 5000, nonstop(no="AI 1", cabin="Economy")))  # fmt: skip
    assert res.offer_id == "ECO"


def test_combined_round_trip_fare_checks_both_legs():
    back = "2026-12-29"
    offers = [
        offer("RT_STOP", 8000, nonstop(), one_stop(o="BOM", d="DEL", day=back)),
        offer(
            "RT_AM", 9000, nonstop(no="AI 1"), nonstop(day=back, dep="08:00", arr="10:10", o="BOM", d="DEL")
        ),
        offer(
            "RT_PM", 9500, nonstop(no="AI 2"), nonstop(day=back, dep="19:00", arr="21:10", o="BOM", d="DEL")
        ),
    ]
    assert pick("DEL to BOM 22 Dec, back 29 Dec", *offers).offer_id == "RT_AM"
    # the evening is the return's window, not the outbound's
    assert pick("DEL to BOM 22 Dec morning, back 29 Dec evening", *offers).offer_id == "RT_PM"


def test_split_legs_use_their_own_window():
    request = "DEL to BOM 22 Dec morning, back 29 Dec evening"
    out = [offer("O_AM", 5000, nonstop()), offer("O_PM", 4000, nonstop(dep="18:00", arr="20:00", no="AI 1"))]
    ret = [offer("R_AM", 3000, nonstop(day="2026-12-29", o="BOM", d="DEL")),
           offer("R_PM", 3500, nonstop(day="2026-12-29", dep="19:00", arr="21:00", o="BOM", d="DEL", no="AI 2"))]  # fmt: skip
    assert pick(request, *out, leg="outbound").offer_id == "O_AM"
    assert pick(request, *ret, leg="return").offer_id == "R_PM"


# --- what it leaves to the model -----------------------------------------------------


@pytest.mark.parametrize(
    "request_, why",
    [
        ("DEL to BOM 22 Dec after 6pm", "clock time"),
        ("DEL to BOM 22 Dec before noon", "clock time"),
        ("DEL to BOM 22 Dec, late morning", "time limit"),
        ("DEL to BOM 22 Dec night", "night"),
        ("DEL to BOM 22 Dec business class", "cabin"),
        ("DEL to BOM 22 Dec IndiGo only", "airline"),
        ("DEL to BOM 22 Dec nonstop", "stops"),
        ("DEL to BOM 22 Dec with 2 bags", "fare terms"),
        ("DEL to BOM 22 Dec morning or evening", "more than one time window"),
    ],
)
def test_uncertain_requests(request_, why):
    res = pick(request_, offer("A", 5000, nonstop()))
    assert (res.offer_id, res.reason) == (None, f"uncertain: {why}")


def test_price_tie_between_different_flights_is_uncertain():
    res = pick("DEL to BOM 22 Dec", offer("A", 5000, nonstop()), offer("B", 5000, nonstop(no="AI 1")))
    assert res.reason == "uncertain: price tie between different flights"
    # the same flight sold twice at one price is no real choice
    assert pick("DEL to BOM 22 Dec", offer("A", 5000, nonstop()), offer("B", 5000, nonstop())).offer_id == "A"


def test_missing_times_are_uncertain():
    no_time = offer("A", 5000, [_seg("DEL", "BOM", "", "")])
    assert pick("DEL to BOM 22 Dec morning", no_time).reason.startswith("uncertain: no departure time")
    assert pick("DEL to BOM 22 Dec", no_time).offer_id == "A"  # no window asked: a nonstop needs no time
    stop = offer("B", 5000, [_seg("DEL", "AMD", "2026-12-22T07:00:00", ""), _seg("AMD", "BOM", "", "")])
    assert pick("DEL to BOM 22 Dec", stop).reason.startswith("uncertain: journey time unknown")


# --- in _choose_one -------------------------------------------------------------------


@pytest.fixture
def agent(monkeypatch):
    from traveldesk.agents import claude_agent as a

    calls = []

    def create(**kw):
        calls.append(kw)
        text = json.dumps({"status": "picked", "offer_id": "B", "summary": "Claude's pick", "message": "ok"})
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))  # fmt: skip

    monkeypatch.setattr(a, "_client_singleton", SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(a.config, "BOOKING_RULE", STORED_RULE)
    monkeypatch.setattr(a.config, "LOCAL_LLM_ENABLED", True)  # the rule comes before the local model too

    def no_local(*_a, **_k):
        raise AssertionError("local model called")

    monkeypatch.setattr(a.local_llm, "_post", no_local)
    with db._lock, db._conn() as c:
        start = c.execute("SELECT COALESCE(MAX(id), 0) FROM ai_usage").fetchone()[0]

    def rows():
        with db._lock, db._conn() as c:
            return c.execute(
                "SELECT provider, model, task_kind, est_cost_usd, fallback_reason FROM ai_usage WHERE id > ?",
                (start,),
            ).fetchall()

    return a, calls, rows


def test_choose_one_uses_the_rule_without_a_model(agent):
    a, calls, rows = agent
    offers = [offer("A", 6000, nonstop()), offer("B", 5000, nonstop(no="AI 1", dep="06:05", arr="08:25"))]
    res = a._choose_one("DEL to BOM 22 Dec", offers, None)
    assert res["status"] == "picked" and res["chosen"]["id"] == "B"
    assert res["model"] == "booking_rule" and res["shown"] == 2
    assert res["choice"]["summary"] == "IndiGo AI 1 · 22 Dec 06:05 DEL → 08:25 BOM · nonstop"
    assert calls == []
    assert rows() == [("rule", "booking_rule", "pick", 0.0, None)]


def test_choose_one_asks_the_model_when_the_rule_is_unsure(agent, monkeypatch):
    a, calls, rows = agent
    monkeypatch.setattr(a.config, "LOCAL_LLM_ENABLED", False)
    offers = [offer("A", 6000, nonstop()), offer("B", 5000, nonstop(no="AI 1"))]
    res = a._choose_one("DEL to BOM 22 Dec IndiGo only", offers, None)
    assert res["model"] == a.config.CLAUDE_SONNET_MODEL and res["choice"]["summary"] == a._offer_summary(
        res["chosen"]
    )
    assert len(calls) == 1
    assert [r[0] for r in rows()] == ["rule", "claude"]
    assert rows()[0][4] == "uncertain: airline"


# --- the traveller's reason when nothing fits ---------------------------------------


def test_no_match_reason_names_the_window():
    late = offer("A", 5000, nonstop())  # nonstop() leaves in the morning
    r = pick("DEL to BOM 22 Dec evening", late)
    assert r.reason == "no_match" and r.window == "leaving evening"
    assert (
        r.message
        == "No nonstop flight leaving in the evening (17:00–midnight), and no one-stop under 6 hours."
    )


def test_no_match_reason_without_a_window():
    r = pick("DEL to BOM 22 Dec", offer("A", 5000, nonstop(cabin="business")))  # not economy
    assert r.reason == "no_match" and r.window == "none"
    assert r.message == "No nonstop flight, and no one-stop under 6 hours."


def test_no_match_reason_for_both_legs():
    r = booking_rule._no_match([("leaving", "morning"), ("coming back", "afternoon")])
    assert r.message == (
        "No nonstop flight leaving in the morning (05:00–12:00) and coming back in the "
        "afternoon (12:00–17:00), and no one-stop under 6 hours."
    )
    assert r.window == "leaving morning, coming back afternoon"


def test_no_offers_reason():
    assert pick("DEL to BOM 22 Dec").message == "The search found no flights."


# --- NAMED_WINDOWS boundaries ([start, end), local departure) -------------------------


@pytest.mark.parametrize(
    ("hhmm", "window"),
    [
        ("04:59", None),
        ("05:00", "morning"),
        ("11:59", "morning"),
        ("12:00", "afternoon"),
        ("16:59", "afternoon"),
        ("17:00", "evening"),
        ("21:59", "evening"),
        ("22:00", "evening"),  # evening runs to midnight: there is no "night" window
    ],
)
def test_named_window_boundaries(hhmm, window):
    segs = [{"departure": f"2026-12-22T{hhmm}:00"}]
    inside = [name for name in booking_rule.NAMED_WINDOWS if booking_rule._in_window(segs, name)]
    assert inside == ([window] if window else [])
