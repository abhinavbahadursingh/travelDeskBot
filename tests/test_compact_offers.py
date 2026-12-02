"""The Sonnet pick sees compact offers: the fields BOOKING_RULE needs, not raw LetsFG offers."""

from __future__ import annotations

import json

from traveldesk import agents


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


def test_pick_prompt_has_every_offer_and_no_urls(monkeypatch):
    a = agents.get_agent()
    monkeypatch.setattr(a.config, "MAX_PRICE", None)
    offers = [raw_offer(f"wo_{i}", 40000 + i) for i in range(30)]
    monkeypatch.setattr(
        a.letsfg_rest,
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
    assert out["offers_shown"] == 30  # raw offers this size: only ~8 fit
    shown = json.loads(prompts["pick"].split("Offers JSON:\n", 1)[1])
    assert len(shown) == 30
    assert "letsfg.co" not in prompts["pick"] and "fetched_at" not in prompts["pick"]


def test_flight_numbers_with_or_without_airline_code():
    a = agents.get_agent()
    assert a._flight_no({"airline": "6E", "flight_no": "6218"}) == "6E 6218"
    assert a._flight_no({"airline": "6E", "flight_no": "6E 6218"}) == "6E 6218"
    assert a._flight_no({"airline": "AI", "flight_no": ""}) == "AI"
