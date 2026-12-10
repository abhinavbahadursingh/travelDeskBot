"""The Sonnet pick sees compact offers: the fields BOOKING_RULE needs, not raw LetsFG offers."""

from __future__ import annotations

from traveldesk import agents
from traveldesk.clients import letsfg_rest


def _seg(origin, dest, dep, arr, airline="AI", name="Air India", no="", secs=3600):
    return {
        "airline": airline,
        "airline_name": name,
        "flight_no": no,
        "origin": origin,
        "destination": dest,
        "origin_city": "x",
        "destination_city": "y",
        "departure": dep,
        "arrival": arr,
        "duration_seconds": secs,
        "cabin_class": "",
        "aircraft": "",
        "starlink": None,
    }


def raw_offer(oid="wo_1", price=44920.0, **conditions):
    """Shaped like a real LetsFG /flights/search offer (2026-12-02, DEL-DXB return)."""
    return {
        "id": oid,
        "price": price,
        "price_total": price,
        "currency": "INR",
        "price_formatted": f"{price:.2f} INR",
        "outbound": {
            "segments": [
                _seg("DEL", "TRV", "2026-12-22T22:55:00", "2026-12-23T02:20:00", no="AI 512"),
                _seg("TRV", "DXB", "2026-12-23T09:00:00", "2026-12-23T11:35:00", no="AI 933"),
            ],
            "total_duration_seconds": 51000,
            "stopovers": 1,
        },
        "inbound": {
            "segments": [_seg("DXB", "DEL", "2026-12-29T13:10:00", "2026-12-29T18:20:00", secs=13200)],
            "total_duration_seconds": 13200,
            "stopovers": 0,
        },
        "conditions": {
            "refund_before_departure": "not_allowed",
            "change_before_departure": "allowed_with_fee",
            "checked_bag": "included",
            "carry_on": "included",
            "booking_provider": "Trip.com",
            **conditions,
        },
        "booking_url": "https://letsfg.co/en?stage=results&sid=ws_x&offer=wo_1",
        "checkout_url": "https://letsfg.co/en?stage=results&sid=ws_x&offer=wo_1",
        "unlock_url": "https://letsfg.co/developers/api/v1/bookings/unlock",
        "book_url": "https://letsfg.co/developers/api/v1/flights/book",
        "source": "skyscanner_meta",
        "fetched_at": "2026-12-02T10:04:54.187640",
    }


def test_compact_offer_keeps_what_the_rule_needs():
    c = agents.get_agent()._compact_offer(raw_offer())
    assert c == {
        "id": "wo_1",
        "price": 44920.0,
        "currency": "INR",
        "airline": "Air India",
        "outbound": {
            "flights": ["AI 512", "AI 933"],
            "depart": "DEL 2026-12-22T22:55",
            "arrive": "DXB 2026-12-23T11:35",
            "stops": 1,
            "via": ["TRV"],
            "duration_min": 850,
        },
        "return": {
            "flights": ["AI"],
            "depart": "DXB 2026-12-29T13:10",
            "arrive": "DEL 2026-12-29T18:20",
            "stops": 0,
            "duration_min": 220,
        },
        "baggage": {"checked": "included", "cabin": "included"},
        "refundable": "not_allowed",
        "changes": "allowed_with_fee",
    }


def test_separate_tickets_are_flagged():
    a = agents.get_agent()
    assert a._compact_offer(raw_offer(self_transfer="self_transfer"))["separate_tickets"] is True
    assert "separate_tickets" not in a._compact_offer(raw_offer(self_transfer="not_self_transfer"))


def test_flat_segments_offer_still_compacts():
    a = agents.get_agent()
    flat = {
        "id": "o",
        "price_total": 5000,
        "segments": [_seg("DEL", "BOM", "2026-12-15T06:05", "2026-12-15T08:25")],
    }
    c = a._compact_offer(flat)
    assert c["outbound"]["depart"] == "DEL 2026-12-15T06:05" and c["outbound"]["stops"] == 0
    assert "return" not in c


def test_pick_prompt_has_compact_offers_and_no_urls(monkeypatch):
    a = agents.get_agent()
    monkeypatch.setattr(a.config, "MAX_PRICE", None)
    offers = [raw_offer(f"wo_{i}", 40000 + i) for i in range(30)]
    monkeypatch.setattr(
        letsfg_rest,
        "search_flights",
        lambda *_a, **_k: {"status": "ok", "search_id": "S", "offers": offers, "currency": "INR"},
    )
    prompts = {}

    def plain_json(model, system, prompt, **k):
        prompts[k["task_kind"]] = prompt
        if k["task_kind"] == "extract":
            return {
                "status": "ok",
                "origin": "DEL",
                "destination": "DXB",
                "origin_city": "Delhi",
                "destination_city": "Dubai",
                "date_from": "2026-12-22",
                "return_from": "2026-12-29",
            }
        return {"status": "picked", "offer_id": "wo_3", "summary": "AI DEL-DXB"}

    monkeypatch.setattr(a, "_plain_json", plain_json)
    out = a.pick("DEL to DXB 22 Dec return 29 Dec", {}, booking_id=None)
    assert out["status"] == "picked" and out["offer_id"] == "wo_3"
    assert out["offers_shown"] == 15  # all 30 have one stop: the cheapest 15 one-stop
    shown = prompts["pick"].split("prices totals):\n", 1)[1].splitlines()
    assert len(shown) == 15
    assert "letsfg.co" not in prompts["pick"] and "fetched_at" not in prompts["pick"]


def test_flight_numbers_with_or_without_airline_code():
    a = agents.get_agent()
    assert a._flight_no({"airline": "6E", "flight_no": "6218"}) == "6E 6218"
    assert a._flight_no({"airline": "6E", "flight_no": "6E 6218"}) == "6E 6218"
    assert a._flight_no({"airline": "AI", "flight_no": ""}) == "AI"


def _sonnet_pick(monkeypatch, a, answer, reason="uncertain: test", message="", window=""):
    """booking_rule leaves the pick open; Sonnet's reply is `answer(prompt)`.
    The dict returned gets the prompt Sonnet saw and the ai_usage rows written."""
    monkeypatch.setattr(
        a.booking_rule,
        "pick_offer",
        lambda *_a, **_k: a.booking_rule.RulePick(None, reason, message, window),
    )
    rows = []
    monkeypatch.setattr(a.db, "record_ai_usage", lambda **k: rows.append(k))
    monkeypatch.setattr(a, "_local_on", lambda _kind: False)
    seen = {"rows": rows}

    def plain_json(model, system, prompt, **_k):
        seen["system"], seen["prompt"] = system, prompt
        return answer(prompt)

    monkeypatch.setattr(a, "_plain_json", plain_json)
    return seen


def test_sonnet_summary_is_replaced_by_the_python_one(monkeypatch):
    a = agents.get_agent()
    offers = [raw_offer("wo_1", 40000), raw_offer("wo_2", 41000)]
    seen = _sonnet_pick(
        monkeypatch,
        a,
        lambda _p: {
            "status": "picked",
            "offer_id": "wo_2",
            "summary": "Air India AI 999 · made up",
            "message": "ok",
        },
    )
    out = a._choose_one("DEL to DXB 22 Dec", offers, None)
    assert out["status"] == "picked" and out["chosen"]["id"] == "wo_2"
    assert out["choice"]["summary"] == a._offer_summary(offers[1])
    assert "AI 512" in out["choice"]["summary"] and "AI 999" not in out["choice"]["summary"]
    assert "summary" not in seen["system"]  # no longer asked of the model


def test_in_window_nonstop_45th_cheapest_is_still_shown(monkeypatch):
    a = agents.get_agent()
    connections = [raw_offer(f"wo_{i}", 30000 + i) for i in range(44)]  # one stop each way out
    nonstop = {
        "id": "wo_nonstop",
        "price": 50000.0,
        "currency": "INR",
        "outbound": {
            "segments": [_seg("DEL", "DXB", "2026-12-22T08:00:00", "2026-12-22T10:30:00", no="AI 915")]
        },
    }
    offers = connections + [nonstop]
    assert sorted(offers, key=lambda o: o["price"]).index(nonstop) == 44  # the 45th cheapest overall

    def answer(prompt):
        ids = [line.split("|")[0] for line in prompt.split("prices totals):\n", 1)[1].splitlines()]
        return (
            {"status": "picked", "offer_id": "wo_nonstop"} if "wo_nonstop" in ids else {"status": "no_match"}
        )

    seen = _sonnet_pick(monkeypatch, a, answer)
    out = a._choose_one("DEL to DXB 22 Dec morning, nonstop", offers, None)
    assert out["status"] == "picked" and out["chosen"]["id"] == "wo_nonstop"
    lines = seen["prompt"].split("prices totals):\n", 1)[1].splitlines()
    assert out["shown"] == len(lines) == 1 + 15  # the one nonstop + the cheapest 15 one-stop


def _no_model(*_a, **_k):
    raise AssertionError("no model may be asked")


def test_empty_shortlist_is_no_match_without_a_model(monkeypatch):
    a = agents.get_agent()
    two_stops = {
        "id": "wo_2stop",
        "price": 30000.0,
        "outbound": {
            "segments": [
                _seg("DEL", "BOM", "2026-12-22T06:00:00", "2026-12-22T08:00:00"),
                _seg("BOM", "MCT", "2026-12-22T10:00:00", "2026-12-22T12:00:00"),
                _seg("MCT", "DXB", "2026-12-22T14:00:00", "2026-12-22T15:00:00"),
            ]
        },
    }
    seen = _sonnet_pick(monkeypatch, a, _no_model, reason="uncertain: night")
    monkeypatch.setattr(a, "pick_model_for", _no_model)  # may ask Haiku
    monkeypatch.setattr(a, "_local_on", lambda _kind: True)  # the local model isn't asked either
    monkeypatch.setattr(a, "_local_pick_call", _no_model)
    out = a._choose_one("DEL to DXB 22 Dec", [two_stops], None)
    assert out == {
        "model": a._RULE_MODEL,
        "shown": 0,
        "status": "no_match",
        "message": "No nonstop or one-stop flight in the search results.",
    }
    [row] = seen["rows"]
    assert row["provider"] == "rule" and row["task_kind"] == "pick"
    assert row["fallback_reason"] == "rule_no_match" and row["fallback_detail"] == "uncertain: night"


def test_rule_no_match_is_final_without_a_model(monkeypatch, caplog):
    import logging

    a = agents.get_agent()
    reason = "No nonstop flight leaving in the morning (05:00–12:00), and no one-stop under 6 hours."
    seen = _sonnet_pick(
        monkeypatch, a, _no_model, reason="no_match", message=reason, window="leaving morning"
    )
    monkeypatch.setattr(a, "pick_model_for", _no_model)
    with caplog.at_level(logging.INFO, logger="claude_agent"):
        out = a._choose_one("DEL to DXB 22 Dec morning", [raw_offer("wo_1", 40000)], None)
    assert out["status"] == "no_match" and out["model"] == a._RULE_MODEL and out["message"] == reason
    [row] = seen["rows"]
    assert (row["provider"], row["task_kind"], row["fallback_reason"]) == ("rule", "pick", "rule_no_match")
    assert row["fallback_detail"] is None
    [log] = [r for r in caplog.records if "no_match without a model" in r.getMessage()]
    assert log.levelname == "INFO"
    text = log.getMessage()
    assert "'DEL to DXB 22 Dec morning'" in text and "window=leaving morning" in text and "offers=1" in text


def test_no_offers_at_all_says_so(monkeypatch):
    a = agents.get_agent()
    _sonnet_pick(monkeypatch, a, _no_model)  # a changed BOOKING_RULE: the rule is unsure
    monkeypatch.setattr(a, "pick_model_for", _no_model)
    assert a._choose_one("DEL to DXB 22 Dec", [], None)["message"] == "The search found no flights."


def test_rule_no_match_row_is_cost_free_in_the_db():
    from traveldesk.storage import db

    a = agents.get_agent()
    a._record_rule(None, "rule_no_match")
    with db._lock, db._conn() as c:
        row = c.execute(
            "SELECT provider, task_kind, fallback_reason, est_cost_usd FROM ai_usage ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert tuple(row) == ("rule", "pick", "rule_no_match", 0.0)


def test_rule_uncertain_still_asks_the_model(monkeypatch):
    a = agents.get_agent()
    seen = _sonnet_pick(monkeypatch, a, lambda _p: {"status": "picked", "offer_id": "wo_1"})
    out = a._choose_one("DEL to DXB 22 Dec", [raw_offer("wo_1", 40000)], None)
    assert out["status"] == "picked" and out["model"] != a._RULE_MODEL and "prompt" in seen
