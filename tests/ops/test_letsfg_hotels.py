"""LetsFG hotel adapter with the REST client stubbed (no network), the TBO stub and the factory."""

import logging
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.test_hotel_details import CHEAP, FLEX, HOTEL
from traveldesk.ops import supplier as supplier_pkg
from traveldesk.ops.supplier import (
    City,
    Guest,
    HotelBookingRequest,
    HotelQuery,
    HotelSupplier,
    SupplierError,
    SupplierUnsupported,
    get_hotel_supplier,
    payment_mode,
)
from traveldesk.ops.supplier.letsfg_hotels import LetsFGHotels
from traveldesk.ops.supplier.tbo_hotels import TBOHotels

SEARCHED_AT = 1_800_000_000
CITY = {"city_id": 119805, "city_name": "Goa, Goa, India"}


@pytest.fixture
def rest(monkeypatch):
    from traveldesk.clients import letsfg_rest

    calls = {}

    def hotel_city(name):
        calls["city"] = name
        return dict(CITY)

    def search_hotels(city, check_in, check_out, **kw):
        calls["search"] = (city, check_in, check_out, kw)
        return {
            "status": "ok",
            "hotels": [{**HOTEL, "offers": [FLEX, CHEAP]}, {"name": "No code", "offers": [CHEAP]}],
            "currency": "INR",
            "searched_at": SEARCHED_AT,
            "caveats": ["prices include taxes"],
        }

    monkeypatch.setattr(letsfg_rest, "hotel_city", hotel_city)
    monkeypatch.setattr(letsfg_rest, "search_hotels", search_hotels)
    return calls


def _search(rest):
    sup = LetsFGHotels()
    city = sup.find_city("Goa", trace_id="t")
    q = HotelQuery(
        city, date(2027, 1, 15), date(2027, 1, 17), adults=2, rooms=1, near="Baga", max_total_paise=2_000_000
    )
    return q, sup.search(q, trace_id="t")


def test_protocol_and_payment_mode():
    assert isinstance(LetsFGHotels(), HotelSupplier) and isinstance(TBOHotels(), HotelSupplier)
    assert payment_mode(LetsFGHotels()) == "pay_link" and payment_mode(TBOHotels()) == "wallet"


def test_find_city_and_search_mapping(rest):
    q, res = _search(rest)
    assert q.city == City("letsfg", "119805", "Goa, Goa, India") and rest["city"] == "Goa"
    city, check_in, check_out, kw = rest["search"]
    assert city == CITY  # back to LetsFG's integer city id
    assert (check_in, check_out) == ("2027-01-15", "2027-01-17")
    assert kw == {"adults": 2, "rooms": 1, "near": "Baga", "max_total_price": 20_000.0}

    (h,) = res.hotels  # the hotel without a hotel_code is dropped
    assert (h.supplier, h.hotel_id, h.name, h.stars, h.chain) == (
        "letsfg",
        "1197806",
        HOTEL["name"],
        4.0,
        "Ramada",
    )
    assert (h.city, h.country, h.lat, h.lon, h.guest_rating, h.review_count) == (
        "Arpora", "India", 15.5605, 73.7707, 4.8, 3053
    )  # fmt: skip
    assert h.amenities == ("wifi", "pool", "spa") and h.images[0] == "https://i.travelapi.com/a.jpg"
    assert "offers" not in h.raw
    assert res.searched_at == datetime.fromtimestamp(SEARCHED_AT, UTC)
    assert res.caveats == ("prices include taxes",)

    flex, cheap = h.rates
    assert h.cheapest() is cheap
    assert (cheap.rate_id, cheap.room, cheap.board, cheap.total_paise) == (
        "c1", "Deluxe room with balcony", "Room Only", 654_022
    )  # fmt: skip
    assert (cheap.refundable, cheap.free_cancel_until, cheap.cancellation_policy, cheap.bed) == (
        False, None, "Non-Refundable", "1 x King bed"
    )  # fmt: skip
    assert flex.refundable is True
    assert flex.free_cancel_until == datetime(2027, 1, 11, 23, 59, 59, tzinfo=UTC)
    assert cheap.expires_at == datetime.fromtimestamp(SEARCHED_AT, UTC) + timedelta(hours=6)
    assert cheap.raw == {**CHEAP, "hotel_code": 1197806, "city": CITY, "searched_at": SEARCHED_AT}


def test_search_failure_raises(monkeypatch):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(
        letsfg_rest,
        "search_hotels",
        lambda *a, **k: {"status": "failed", "allowance": True, "message": "quota"},
    )
    with pytest.raises(SupplierError) as e:
        LetsFGHotels().search(
            HotelQuery(City("letsfg", "1", "Goa"), date(2027, 1, 15), date(2027, 1, 17)), trace_id="t"
        )
    assert e.value.retryable and "quota" in str(e.value)


def _request(rest):
    q, res = _search(rest)
    h = res.hotels[0]
    guest = Guest("Ms", "Test", "Traveller", "1990-01-02")
    return HotelBookingRequest(
        h, h.cheapest(), q, (guest,), "t@example.com", "+919800000000", "plan-abc-stay"
    )


def test_book_sends_exactly_the_planner_body(rest, monkeypatch):
    from traveldesk.clients import letsfg_rest

    sent = {}
    monkeypatch.setattr(
        letsfg_rest, "book_hotel", lambda body: sent.update(body) or {"status": "started", "job_id": "J1"}
    )
    r = LetsFGHotels().book(_request(rest), trace_id="t")
    # plan/service._book_stay's body for the same stay, None values dropped
    assert sent == {
        "session_id": "sess-1",
        "hotel_code": 1197806,
        "combination_id_v2": "c1",
        "expected_price": 6540.22,
        "expected_cost": 0,
        "currency": "INR",
        "hotel_name": "Ramada by Wyndham Goa Arpora",
        "city_id": 119805,
        "city_name": "Goa, Goa, India",
        "check_in": "2027-01-15",
        "check_out": "2027-01-17",
        "adults": 1,
        "guests": [
            {"title": "Ms", "first_name": "Test", "last_name": "Traveller", "date_of_birth": "1990-01-02"}
        ],
        "email": "t@example.com",
        "phone": "+919800000000",
        "room_name": "Deluxe room with balcony",
        "board": "Room Only",
        "refundable": False,
        "searched_at": SEARCHED_AT,
        "idempotency_key": "plan-abc-stay",
    }
    assert (r.state, r.supplier_ref) == ("pending", "J1")


def test_booking_keeps_guest_contact_out_of_logs_and_repr(rest, monkeypatch, caplog):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(letsfg_rest, "book_hotel", lambda body: {"status": "started", "job_id": "J1"})
    caplog.set_level(logging.INFO, logger="traveldesk.ops.supplier")
    req = _request(rest)
    LetsFGHotels().book(req, trace_id="t")
    text = " ".join(r.getMessage() for r in caplog.records) + repr(req)
    assert "op=hotel_book" in text
    for secret in ("t@example.com", "+919800000000", "1990-01-02", "Traveller"):
        assert secret not in text


@pytest.mark.parametrize(
    "reply,state,check",
    [
        (
            {"status": "blocked", "available_from": "2027-01-17T10:00", "message": "24h"},
            "blocked",
            lambda r: r.available_from == datetime(2027, 1, 17, 4, 30, tzinfo=UTC),  # IST, no offset
        ),
        (
            {"status": "price_changed", "change": {"now": 7100.5}, "message": "up"},
            "price_changed",
            lambda r: r.new_total_paise == 710_050,
        ),
        ({"status": "failed", "message": "refused (400)"}, "failed", lambda r: r.message == "refused (400)"),
        ({"status": "weird"}, "failed", lambda r: r.message),
    ],
)
def test_book_refusals(rest, monkeypatch, reply, state, check):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(letsfg_rest, "book_hotel", lambda body: reply)
    r = LetsFGHotels().book(_request(rest), trace_id="t")
    assert r.state == state and check(r)


@pytest.mark.parametrize(
    "status,state",
    [
        ("succeeded", "confirmed"),
        ("failed", "failed"),
        ("attention", "needs_attention"),
        ("in_progress", "pending"),
    ],
)
def test_get_booking_mapping(monkeypatch, status, state):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(
        letsfg_rest,
        "get_hotel_booking",
        lambda job: {"status": status, "confirmation": "C-9", "hotel": "Casa", "room": "Deluxe", "error": ""},
    )
    r = LetsFGHotels().get_booking("J1", trace_id="t")
    assert (r.state, r.supplier_ref, r.confirmation, r.hotel_name, r.room) == (
        state,
        "J1",
        "C-9",
        "Casa",
        "Deluxe",
    )


def test_transient_status_is_retryable(monkeypatch):
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(
        letsfg_rest, "get_hotel_booking", lambda job: {"status": "in_progress", "transient": True}
    )
    with pytest.raises(SupplierError) as e:
        LetsFGHotels().get_booking("J1", trace_id="t")
    assert e.value.retryable


def test_cancel_is_unsupported():
    with pytest.raises(SupplierUnsupported):
        LetsFGHotels().cancel("J1", trace_id="t")


def test_tbo_hotels_stub_raises_not_implemented():
    tbo = TBOHotels()
    for call in (
        lambda: tbo.find_city("Goa", trace_id="t"),
        lambda: tbo.search(None, trace_id="t"),
        lambda: tbo.book(None, trace_id="t"),
        lambda: tbo.get_booking("r", trace_id="t"),
        lambda: tbo.cancel("r", trace_id="t"),
        lambda: tbo.wallet_balance_paise(trace_id="t"),
    ):
        with pytest.raises(NotImplementedError, match="TBO"):
            call()


def test_get_hotel_supplier(monkeypatch):
    assert isinstance(get_hotel_supplier("letsfg"), LetsFGHotels)
    assert isinstance(get_hotel_supplier("TBO"), TBOHotels)
    with pytest.raises(ValueError):
        get_hotel_supplier("amadeus")
    monkeypatch.setattr(
        supplier_pkg, "get_settings", lambda: SimpleNamespace(hotel_supplier="", supplier="tbo")
    )
    assert isinstance(get_hotel_supplier(), TBOHotels)  # falls back to SUPPLIER
    monkeypatch.setattr(
        supplier_pkg, "get_settings", lambda: SimpleNamespace(hotel_supplier="letsfg", supplier="tbo")
    )
    assert isinstance(get_hotel_supplier(), LetsFGHotels)
