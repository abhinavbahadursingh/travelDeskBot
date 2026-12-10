"""The neutral flight model: legs/conditions from LetsFG, JSON storage, the compat bridge, payment mode."""

import json
from datetime import UTC, datetime

import pytest

from tests.ops.fakes import FakeSupplier, make_offer
from tests.test_compact_offers import raw_offer
from traveldesk.booking import flight_scope
from traveldesk.ops.supplier import (
    FareConditions,
    Leg,
    Offer,
    Prepaid,
    Segment,
    Supplier,
    payment_mode,
)
from traveldesk.ops.supplier.base import offer_from_json, offer_to_json
from traveldesk.ops.supplier.compat import as_offer_dict
from traveldesk.ops.supplier.letsfg import LetsFGSupplier, offer_from_raw, rule_level
from traveldesk.ops.supplier.tbo import TBOSupplier


def _letsfg():
    return offer_from_raw(raw_offer(), "ws_x")


def test_legs_and_conditions_from_a_round_trip_offer():
    o = _letsfg()
    out, back = o.legs
    assert [(s.origin, s.destination) for s in out.segments] == [("DEL", "TRV"), ("TRV", "DXB")]
    assert (out.stops, out.duration_s) == (1, 51000)
    assert [(s.origin, s.destination) for s in back.segments] == [("DXB", "DEL")]
    assert (back.stops, back.duration_s) == (0, 13200)
    first = out.segments[0]
    assert (first.carrier, first.carrier_name, first.flight_no, first.duration_s) == (
        "AI",
        "Air India",
        "AI 512",
        3600,
    )
    assert first.cabin is None  # "" on the offer
    assert o.conditions == FareConditions(
        refund="not_allowed",
        change="allowed_with_fee",
        checked_bag="included",
        carry_on="included",
        seller="Trip.com",  # booking_provider when there is no seller_label
    )
    assert o.refundable is False
    assert (o.adults, o.currency, o.fare_paise) == (1, "INR", 4_492_000)
    assert len(o.segments) == 3
    assert o.signature() == flight_scope.signature(o.raw)


def test_times_are_utc_and_local_strings_are_kept():
    first, last = _letsfg().legs[0].segments
    assert first.depart_local == "2026-12-22T22:55:00"
    assert first.depart_at == datetime(2026, 12, 22, 17, 25, tzinfo=UTC)  # DEL is IST (+5:30)
    assert last.arrive_local == "2026-12-23T11:35:00"
    assert last.arrive_at == datetime(2026, 12, 23, 7, 35, tzinfo=UTC)  # DXB is +4:00


def test_blank_flight_number_is_none():
    back = _letsfg().legs[1]
    assert back.segments[0].flight_no is None
    assert _letsfg().signature()[-1][1] == ""  # as flight_scope.signature writes it


def test_flat_top_level_segments_are_one_leg():
    raw = {"id": "o", "price": 100, "segments": [{"airline": "6E", "flight_no": "6E1", "origin": "DEL",
                                                  "destination": "BOM", "departure": "2026-12-01T06:05"}]}  # fmt: skip
    o = offer_from_raw(raw, "s")
    assert len(o.legs) == 1 and o.legs[0].segments[0].flight_no == "6E1"
    assert o.signature() == flight_scope.signature(raw)


@pytest.mark.parametrize(
    "text,level",
    [
        ("not_allowed", "not_allowed"),
        ("Not allowed", "not_allowed"),
        ("non_refundable", "not_allowed"),
        ("Non-refundable", "not_allowed"),
        ("no", "not_allowed"),
        ("allowed_with_fee", "allowed_with_fee"),
        ("allowed with fee", "allowed_with_fee"),
        ("allowed", "allowed"),
        ("free", "allowed"),
        ("yes", "allowed"),
        ("refundable", "allowed"),
        ("unknown", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
        ("ask the airline", "unknown"),
    ],
)
def test_refund_text_variants(text, level):
    assert rule_level(text) == level
    o = offer_from_raw({**raw_offer(), "conditions": {"refund_before_departure": text}}, "s")
    assert o.conditions.refund == level
    assert o.refundable == (None if level == "unknown" else level != "not_allowed")


def test_unknown_refund_is_no_longer_refundable_true():
    o = offer_from_raw({**raw_offer(), "conditions": {"refund_before_departure": "unknown"}}, "s")
    assert o.refundable is None


def test_penalties_become_paise_only_when_numbers():
    c = {"refund_before_departure": "allowed_with_fee", "refund_penalty_amount": 1500,
         "change_before_departure": "allowed_with_fee", "change_fee_amount": "varies",
         "self_transfer": "self_transfer", "seller_label": "Kiwi", "booking_provider": "Trip.com",
         "fare_family": "Saver", "checked_bag": "not_included"}  # fmt: skip
    o = offer_from_raw({**raw_offer(), "conditions": c}, "s")
    assert (o.conditions.refund_penalty_paise, o.conditions.change_fee_paise) == (150_000, None)
    assert (o.conditions.self_transfer, o.conditions.seller, o.conditions.fare_family) == (
        True,
        "Kiwi",
        "Saver",
    )
    assert o.conditions.checked_bag == "not_included"


def test_search_passes_adults_through(monkeypatch):
    from traveldesk.clients import letsfg_rest
    from traveldesk.ops.supplier import SearchQuery

    seen = {}

    def search_flights(**kw):
        seen.update(kw)
        return {"status": "ok", "search_id": "ws", "offers": [raw_offer()]}

    monkeypatch.setattr(letsfg_rest, "search_flights", search_flights)
    from datetime import date

    (o,) = LetsFGSupplier().search(SearchQuery("DEL", "DXB", date(2026, 12, 22), adults=2), trace_id="t")
    assert seen["adults"] == 2 and o.adults == 2


def test_json_round_trip():
    o = _letsfg()
    stored = json.loads(json.dumps(offer_to_json(o)))
    back = offer_from_json(stored)
    assert back == o
    assert back.legs == o.legs and back.conditions == o.conditions
    assert back.segments[0].depart_at == datetime(2026, 12, 22, 17, 25, tzinfo=UTC)


def test_an_old_stored_offer_still_loads():
    old = {  # an ops_bookings.offer_json row from before legs/conditions/adults/currency
        "supplier": "letsfg",
        "offer_id": "wo_1",
        "search_id": "ws_1",
        "route": "DEL-BOM",
        "depart_at": "2026-12-01T00:35:00+00:00",
        "arrive_at": None,
        "fare_paise": 1_042_800,
        "carrier": "6E",
        "flight_no": "6E2001",
        "refundable": True,
        "raw": {"segments": []},
    }
    o = offer_from_json(old)
    assert (o.legs, o.conditions, o.adults, o.currency) == ((), FareConditions(), 1, "INR")
    assert o.fare_paise == 1_042_800 and o.refundable is True


def _neutral(adults=1, fare=2_000_000) -> Offer:
    seg = Segment(
        origin="DEL",
        destination="BOM",
        depart_at=datetime(2026, 12, 1, 0, 35, tzinfo=UTC),
        arrive_at=datetime(2026, 12, 1, 2, 55, tzinfo=UTC),
        depart_local="2026-12-01T06:05:00",
        arrive_local="2026-12-01T08:25:00",
        carrier="6E",
        carrier_name="IndiGo",
        flight_no="6E 2001",
        cabin="economy",
        duration_s=8400,
    )
    return Offer(
        supplier="tbo",
        offer_id="TB-1",
        search_id="trace-9",
        route="DEL-BOM",
        depart_at=seg.depart_at,
        arrive_at=seg.arrive_at,
        fare_paise=fare,
        carrier="6E",
        flight_no="6E 2001",
        refundable=True,
        legs=(Leg((seg,), 8400),),
        conditions=FareConditions(refund="allowed_with_fee", change="unknown", checked_bag="included"),
        adults=adults,
    )


def test_as_offer_dict_for_a_non_letsfg_offer_is_per_adult():
    d = as_offer_dict(_neutral(adults=2, fare=2_000_000))
    assert d["price"] == d["price_total"] == 10_000.0  # ₹20,000 for two adults → ₹10,000 each
    assert flight_scope.offer_price(d) == 10_000.0
    assert (d["id"], d["currency"], d["owner_airline"], d["_supplier"], d["_search_id"]) == (
        "TB-1", "INR", "6E", "tbo", "trace-9"
    )  # fmt: skip
    seg = d["outbound"]["segments"][0]
    assert seg == {
        "airline": "6E",
        "airline_name": "IndiGo",
        "flight_no": "6E 2001",
        "origin": "DEL",
        "destination": "BOM",
        "departure": "2026-12-01T06:05:00",
        "arrival": "2026-12-01T08:25:00",
        "duration_seconds": 8400,
        "cabin_class": "economy",
    }
    assert (d["outbound"]["total_duration_seconds"], d["outbound"]["stopovers"]) == (8400, 0)
    assert "inbound" not in d
    # unknown rules are left out, never written as "unknown"
    assert d["conditions"] == {"refund_before_departure": "allowed_with_fee", "checked_bag": "included"}
    assert flight_scope.signature(d) == _neutral().signature()


def test_as_offer_dict_derives_local_times_from_utc_when_missing():
    o = _neutral()
    seg = o.legs[0].segments[0]
    bare = Segment(origin="DEL", destination="BOM", depart_at=seg.depart_at, arrive_at=seg.arrive_at)
    from dataclasses import replace

    d = as_offer_dict(replace(o, legs=(Leg((bare,)),)))
    s = d["outbound"]["segments"][0]
    assert (s["departure"], s["arrival"]) == ("2026-12-01T06:05:00", "2026-12-01T08:25:00")


def test_non_letsfg_offer_survives_the_legacy_shape_and_back():
    o = _neutral()
    back = offer_from_raw(as_offer_dict(o), o.search_id)
    assert back.legs[0].segments[0].flight_no == "6E 2001"
    assert back.fare_paise == o.fare_paise
    assert back.conditions.refund == "allowed_with_fee" and back.refundable is True
    assert back.signature() == o.signature()


def test_a_letsfg_offer_passes_through_unchanged():
    o = _letsfg()
    assert as_offer_dict(o) is o.raw


def test_payment_mode():
    assert payment_mode(LetsFGSupplier()) == "pay_link"
    assert payment_mode(TBOSupplier()) == "wallet"
    assert payment_mode(object()) == "pay_link"
    assert isinstance(TBOSupplier(), Prepaid) and not isinstance(LetsFGSupplier(), Prepaid)
    with pytest.raises(NotImplementedError, match="TBO"):
        TBOSupplier().wallet_balance_paise(trace_id="t")


def test_fake_supplier_still_satisfies_the_protocol():
    assert isinstance(FakeSupplier(), Supplier)
    assert make_offer().legs == () and make_offer().conditions == FareConditions()
