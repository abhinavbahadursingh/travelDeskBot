"""Travel policy: the evaluator (every rule: pass, fail, missing data → unknown), grades,
fare maths, distance bands, city tiers, versioning, the four modes at the three booking guards
(/book confirm, planner checkout, Slack Confirm), Slack's automatic pick, and the admin API.

No LLM, no network: LetsFG and Claude are faked as in the other tests, and the policy lives in a
fresh SQLite file migrated by the real Alembic migration (0010)."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from alembic import command

from tests.ops.conftest import alembic_cfg
from tests.test_trip_planner import (  # noqa: F401 — fixtures
    CHEAPER,
    DIRECT,
    SLOW,
    claude,
    planned,
    world,
)
from tests.test_web import ROUTE as WEB_ROUTE
from tests.test_web import offer as web_offer
from traveldesk import config
from traveldesk.ops import db as ops_db
from traveldesk.plan import service as plan_service
from traveldesk.plan import store as plan_store
from traveldesk.policy import evaluate as E
from traveldesk.policy import guard, picks, rank, service, slack_pick
from traveldesk.policy import rules as R
from traveldesk.policy.models import PolicyDecision
from traveldesk.slack import app as bot_app
from traveldesk.storage import db
from traveldesk.web import booking as web_booking
from traveldesk.web import offers as offer_logic
from traveldesk.web import passenger, server
from traveldesk.web.errors import BookingError
from traveldesk.web.searches import Search

USER = "UEMP1"  # in the conftest travellers.json
ADMIN, SENIOR = "UADMIN", "USENIOR"
TODAY = date(2026, 11, 1)  # conftest pins trip.today() here


_ROW_GET, _ROW_UPDATE = db.get, db.update  # the real ones: some tests patch db.get


@pytest.fixture(autouse=True)
def _leave_no_rows_in_flight():
    """Booking rows made here are cancelled afterwards: other tests' bot sweeps
    (start_web_confirmed) and duplicate checks share the same bookings table."""
    first, _ = db.new_request("UNOBODY", "policy test marker", "claude")
    yield
    last, _ = db.new_request("UNOBODY", "policy test marker", "claude")
    for n in range(first, last + 1):
        if _ROW_GET(n) is not None:
            _ROW_UPDATE(n, status="cancelled")


# --- building offers -----------------------------------------------------------------------


def seg(o, d, dep, arr, airline="6E", name="IndiGo", cabin="economy", **extra):
    s = {
        "origin": o,
        "destination": d,
        "departure": dep,
        "arrival": arr,
        "airline": airline,
        "airline_name": name,
    }
    if cabin is not None:
        s["cabin_class"] = cabin
    return s | extra


def fl(
    price,
    segs,
    *,
    back=None,
    refund="allowed_with_fee",
    currency="INR",
    out_secs=None,
    back_secs=None,
    **extra,
):
    o = {
        "id": extra.pop("id", "X"),
        "price_total": price,
        "currency": currency,
        "outbound": {"segments": segs} | ({"total_duration_seconds": out_secs} if out_secs else {}),
        "conditions": {"refund_before_departure": refund} if refund is not None else {},
    }
    if back:
        o["inbound"] = {"segments": back} | ({"total_duration_seconds": back_secs} if back_secs else {})
    return o | extra


DEL_BOM = [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00")]
BOM_DEL = [seg("BOM", "DEL", "2026-12-08T18:00:00", "2026-12-08T20:10:00")]


def ctx(today=TODAY, settings=None, fx=None, **rules):
    base = {k: None for k in R.FLIGHT_DEFAULTS} | {
        "allowed_cabins": [],
        "preferred_airlines": [],
        "blocked_airlines": [],
        "max_fare_by_band": {},
    }
    return E.Context(
        rules=base | rules,
        settings=settings or R.default_settings(),
        today=today,
        fx=fx or (lambda c: 1.0 if c == "INR" else None),
        airport=service.airport,
        policy_id=1,
        version=1,
        mode="require_reason",
    )


def hctx(settings=None, fx=None, **rules):
    base = {
        "max_per_night_inr": {},
        "max_stars": None,
        "free_cancellation_required": False,
        "preferred_chains": [],
    }
    return E.Context(
        rules=base | rules,
        settings=settings or R.default_settings(),
        today=TODAY,
        fx=fx or (lambda c: 1.0 if c == "INR" else None),
        airport=service.airport,
        policy_id=1,
        version=1,
    )


def msgs(ev):
    return [v["message"] for v in ev["violations"]]


def rules_of(ev):
    return [u["rule"] for u in ev["unchecked"]]


# --- flights: every rule ----------------------------------------------------------------------


def test_an_offer_inside_every_rule_is_in_policy():
    ev = E.evaluate_flight(
        fl(8000, DEL_BOM, out_secs=7800),
        ctx(
            allowed_cabins=["economy"],
            max_fare_inr=10000,
            min_advance_days=7,
            max_stops=1,
            max_duration_hours=4,
            refundable_required=True,
            blocked_airlines=["SG"],
        ),
    )
    assert ev["status"] == "in" and ev["violations"] == [] and ev["unchecked"] == []
    assert (ev["policy_id"], ev["version"], ev["mode"]) == (1, 1, "require_reason")


def test_no_rules_means_nothing_to_break():
    assert E.evaluate_flight(fl(99999, DEL_BOM), ctx())["status"] == "in"


def test_cabin_class():
    biz = fl(8000, [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00", cabin="C")])
    ev = E.evaluate_flight(biz, ctx(allowed_cabins=["economy", "premium_economy"]))
    assert ev["status"] == "out" and msgs(ev) == ["Business class not allowed"]
    assert ev["violations"][0] | {} == {
        "rule": "allowed_cabins",
        "message": "Business class not allowed",
        "actual": "business",
        "limit": ["economy", "premium_economy"],
    }
    missing = fl(8000, [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00", cabin=None)])
    ev = E.evaluate_flight(missing, ctx(allowed_cabins=["economy"]))
    assert ev["status"] == "unknown" and rules_of(ev) == ["allowed_cabins"]


def test_fare_cap_and_its_missing_data():
    ev = E.evaluate_flight(fl(14200, DEL_BOM), ctx(max_fare_inr=10000))
    assert ev["status"] == "out" and msgs(ev) == ["Fare ₹14,200 > ₹10,000 cap"]
    assert ev["excess_inr"] == 4200
    no_price = fl(None, DEL_BOM)
    no_price.pop("price_total")
    ev = E.evaluate_flight(no_price, ctx(max_fare_inr=10000))
    assert ev["status"] == "unknown" and ev["unchecked"] == [
        {"rule": "max_fare", "message": "Can't check: fare not given"}
    ]


def test_fares_are_checked_in_inr_and_an_unknown_currency_is_never_guessed():
    usd = fl(150, DEL_BOM, currency="USD")
    ev = E.evaluate_flight(usd, ctx(max_fare_inr=10000))
    assert ev["status"] == "unknown" and ev["unchecked"] == [
        {"rule": "max_fare", "message": "Can't check: currency"}
    ]
    ev = E.evaluate_flight(usd, ctx(max_fare_inr=10000, fx=lambda c: {"INR": 1.0, "USD": 90.0}.get(c)))
    assert ev["status"] == "out" and msgs(ev) == ["Fare ₹13,500 > ₹10,000 cap"]


def test_service_uses_the_apps_fx_rates_and_says_unknown_when_there_is_none(monkeypatch):
    from traveldesk.ops import fx

    monkeypatch.setattr(fx, "inr_rate", lambda c, on: (__import__("decimal").Decimal("90"), on))
    assert service.inr_rate("usd") == 90.0 and service.inr_rate("INR") == 1.0

    def down(c, on):
        raise fx.FxUnavailable("offline")

    monkeypatch.setattr(fx, "inr_rate", down)
    assert service.inr_rate("EUR") is None


def test_advance_booking_days():
    ev = E.evaluate_flight(fl(5000, DEL_BOM), ctx(min_advance_days=7, today=date(2026, 12, 3)))
    assert ev["status"] == "out" and msgs(ev) == ["Booked 2 days ahead, policy needs 7"]
    assert E.evaluate_flight(fl(5000, DEL_BOM), ctx(min_advance_days=7))["status"] == "in"
    no_day = fl(5000, [seg("DEL", "BOM", None, None)])
    assert rules_of(E.evaluate_flight(no_day, ctx(min_advance_days=7))) == ["min_advance_days"]


def test_stops():
    two = [
        seg("DEL", "AMD", "2026-12-05T07:00:00", "2026-12-05T08:30:00"),
        seg("AMD", "HYD", "2026-12-05T09:30:00", "2026-12-05T11:00:00"),
        seg("HYD", "BOM", "2026-12-05T12:00:00", "2026-12-05T13:30:00"),
    ]
    ev = E.evaluate_flight(fl(5000, two), ctx(max_stops=1))
    assert msgs(ev) == ["2 stops, policy allows 1"] and ev["violations"][0]["actual"] == 2
    empty = fl(5000, [])
    assert rules_of(E.evaluate_flight(empty, ctx(max_stops=1))) == ["offer", "max_stops"]


def test_duration_from_letsfg_or_worked_out_across_time_zones():
    ev = E.evaluate_flight(fl(5000, DEL_BOM, out_secs=9.5 * 3600), ctx(max_duration_hours=8))
    assert msgs(ev) == ["Takes 9h 30m, policy allows 8h"]
    # DEL 02:00 IST → LHR 07:00 GMT is 10h 30m in the air, not 5h.
    lhr = fl(
        50000,
        [seg("DEL", "LHR", "2026-12-05T02:00:00", "2026-12-05T07:00:00", airline="AI", name="Air India")],
    )
    assert msgs(E.evaluate_flight(lhr, ctx(max_duration_hours=10))) == ["Takes 10h 30m, policy allows 10h"]
    unknown = fl(5000, [seg("DEL", "ZZZ", "2026-12-05T02:00:00", "2026-12-05T07:00:00")])
    assert rules_of(E.evaluate_flight(unknown, ctx(max_duration_hours=10))) == ["max_duration_hours"]


def test_refundable_fares():
    assert (
        E.evaluate_flight(fl(5000, DEL_BOM, refund="allowed_with_fee"), ctx(refundable_required=True))[
            "status"
        ]
        == "in"
    )
    ev = E.evaluate_flight(fl(5000, DEL_BOM, refund="not_allowed"), ctx(refundable_required=True))
    assert msgs(ev) == ["Non-refundable fare, policy needs refundable"]
    ev = E.evaluate_flight(fl(5000, DEL_BOM, refund=None), ctx(refundable_required=True))
    assert ev["status"] == "unknown" and ev["unchecked"] == [
        {"rule": "refundable_required", "message": "Can't check: fare conditions not given"}
    ]


def test_blocked_and_preferred_airlines():
    ai = fl(
        5000,
        [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00", airline="AI", name="Air India")],
    )
    ev = E.evaluate_flight(ai, ctx(blocked_airlines=["AI"]))
    assert ev["status"] == "out" and msgs(ev) == ["Air India is a blocked airline"]
    assert E.evaluate_flight(ai, ctx(blocked_airlines=["air india"]))["status"] == "out"
    nameless = fl(
        5000, [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00", airline="", name="")]
    )
    assert rules_of(E.evaluate_flight(nameless, ctx(blocked_airlines=["AI"]))) == ["blocked_airlines"]
    # A preference is never a violation.
    ev = E.evaluate_flight(fl(5000, DEL_BOM), ctx(preferred_airlines=["6E"]))
    assert ev["status"] == "in" and ev["preferred"] is True
    ev = E.evaluate_flight(ai, ctx(preferred_airlines=["6E"]))
    assert ev["status"] == "in" and ev["preferred"] is False


# --- fare maths: round trips and two tickets ------------------------------------------------


def test_round_trip_without_slice_prices_halves_the_fare_and_says_approx():
    rt = fl(20000, DEL_BOM, back=BOM_DEL)
    ev = E.evaluate_flight(rt, ctx(max_fare_inr=9000))
    assert msgs(ev) == [
        "Fare ₹10,000 > ₹9,000 cap (out) (approx)",
        "Fare ₹10,000 > ₹9,000 cap (back) (approx)",
    ]
    assert ev["excess_inr"] == 2000
    # per person: the party's fare ÷ travellers ÷ 2
    assert E.evaluate_flight(rt, ctx(max_fare_inr=9000), pax=2)["status"] == "in"


def test_round_trip_with_slice_prices_uses_each_direction_exactly():
    rt = fl(18000, DEL_BOM, back=BOM_DEL)
    rt["outbound"]["price"], rt["inbound"]["price"] = 12000, 6000
    ev = E.evaluate_flight(rt, ctx(max_fare_inr=10000))
    assert msgs(ev) == ["Fare ₹12,000 > ₹10,000 cap (out)"]


def test_two_tickets_check_each_ticket_price():
    out = fl(12000, DEL_BOM, id="O")
    back = fl(7000, BOM_DEL, id="R")
    split = {"id": "split-1", "outbound": out, "return": back}
    assert E.is_split(split) and not E.is_split(out)
    ev = E.evaluate_flight(split, ctx(max_fare_inr=10000))
    assert msgs(ev) == ["Fare ₹12,000 > ₹10,000 cap (out)"]
    assert E.evaluate_flight(split, ctx(max_fare_inr=10000), pax=2)["status"] == "in"  # ÷ travellers
    back["conditions"] = {"refund_before_departure": "not_allowed"}
    assert msgs(E.evaluate_flight(split, ctx(refundable_required=True))) == [
        "Non-refundable fare (back), policy needs refundable"
    ]


def test_a_repriced_fare_is_checked_not_the_searched_one():
    assert E.evaluate_flight(fl(8000, DEL_BOM), ctx(max_fare_inr=10000), price=11000)["status"] == "out"


# --- distance bands -------------------------------------------------------------------------


def test_distance_bands():
    c = ctx()
    assert E.band(DEL_BOM, c) == "domestic_long"  # ~1,140 km
    assert E.band([seg("BOM", "GOI", "", "")], c) == "domestic_short"  # ~440 km
    assert E.band([seg("DEL", "LHR", "", "")], c) == "international"
    assert E.band(DEL_BOM, ctx(settings={"short_haul_km": 1200})) == "domestic_short"
    assert E.band([seg("DEL", "ZZZ", "", "")], c) is None


def test_a_band_cap_replaces_the_absolute_cap():
    caps = {"domestic_short": 4000, "domestic_long": 9000, "international": None}
    ev = E.evaluate_flight(
        fl(5000, [seg("BOM", "GOI", "2026-12-05T07:00:00", "2026-12-05T08:10:00")]),
        ctx(max_fare_inr=20000, max_fare_by_band=caps),
    )
    assert msgs(ev) == ["Fare ₹5,000 > ₹4,000 domestic short cap"]
    assert (
        E.evaluate_flight(fl(8000, DEL_BOM), ctx(max_fare_inr=5000, max_fare_by_band=caps))["status"] == "in"
    )
    lhr = fl(30000, [seg("DEL", "LHR", "2026-12-05T02:00:00", "2026-12-05T07:00:00")])
    assert msgs(E.evaluate_flight(lhr, ctx(max_fare_inr=20000, max_fare_by_band=caps))) == [
        "Fare ₹30,000 > ₹20,000 cap"
    ]
    unknown = fl(5000, [seg("DEL", "ZZZ", "2026-12-05T02:00:00", "2026-12-05T07:00:00")])
    ev = E.evaluate_flight(unknown, ctx(max_fare_by_band=caps))
    assert ev["status"] == "unknown" and rules_of(ev) == ["max_fare"]


# --- hotels -----------------------------------------------------------------------------------

TIERS = {"max_per_night_inr": {"tier1": 7000, "tier2": 5000, "tier3": 3500}}


def test_hotel_price_per_night_by_city_tier():
    ev = E.evaluate_stay(
        {"price": 24600, "currency": "INR"}, {"name": "Taj"}, hctx(**TIERS), nights=3, rooms=1, city="Mumbai"
    )
    assert ev["status"] == "out" and msgs(ev) == ["₹8,200/night > ₹7,000 cap (tier 1 city)"]
    assert ev["excess_inr"] == 3600
    assert E.evaluate_stay({"price": 21000}, {}, hctx(**TIERS), nights=3, city="Bangalore")["status"] == "in"
    # per room
    assert (
        E.evaluate_stay({"price": 24600}, {}, hctx(**TIERS), nights=3, rooms=2, city="Mumbai")["status"]
        == "in"
    )


def test_room_count_divides_the_price_and_an_unknown_one_is_assumed_and_said():
    two = E.evaluate_stay({"price": 36000}, {}, hctx(**TIERS), nights=2, rooms=2, city="Mumbai")
    assert msgs(two) == ["₹9,000/night > ₹7,000 cap (tier 1 city)"]
    assert two["excess_inr"] == 8000  # ₹2,000 over × 2 nights × 2 rooms
    assert (
        E.evaluate_stay({"price": 26000}, {}, hctx(**TIERS), nights=2, rooms=2, city="Mumbai")["status"]
        == "in"
    )
    unknown = E.evaluate_stay({"price": 18000}, {}, hctx(**TIERS), nights=2, rooms=None, city="Mumbai")
    assert msgs(unknown) == ["₹9,000/night > ₹7,000 cap (tier 1 city) (assumed 1 room)"]
    assert (
        E.evaluate_stay({"price": 18000}, {}, hctx(**TIERS), nights=2, rooms=0, city="Mumbai")["status"]
        == "out"
    )


def test_rooms_are_split_like_letsfg_takes_them():
    from traveldesk.clients import letsfg_rest

    assert letsfg_rest.room_split(4, None) == [4]  # LetsFG's default: one room for everyone
    assert letsfg_rest.room_split(4, 2) == [2, 2]
    assert letsfg_rest.room_split(5, 2) == [3, 2]
    assert letsfg_rest.room_split(1, 3) == [1]  # never a room without an adult
    assert letsfg_rest.room_split(9, 9) == [2, 2, 2, 2, 1]  # LetsFG takes up to five


def test_the_hotel_search_asks_for_the_rooms(monkeypatch):
    import httpx

    from tests.test_trip_planner import mock_http
    from traveldesk.clients import letsfg_rest

    sent = []

    def handler(req):
        sent.append(json.loads(req.content or b"{}"))
        return httpx.Response(200, json={"hotels": [], "currency": "INR"})

    mock_http(monkeypatch, letsfg_rest, "_http_singleton", handler)
    letsfg_rest.search_hotels({"city_id": 5}, "2026-12-10", "2026-12-12", adults=3, rooms=2)
    letsfg_rest.search_hotels({"city_id": 5}, "2026-12-10", "2026-12-12", adults=3)
    assert sent[0]["rooms"] == [{"adults": 2}, {"adults": 1}] and "adults" not in sent[0]
    assert sent[1]["adults"] == 3 and "rooms" not in sent[1]


def test_planner_stays_keep_the_rooms_searched_on_each_rate(monkeypatch):
    from traveldesk.clients import letsfg_rest
    from traveldesk.plan import steps
    from traveldesk.plan.understand import _checked

    asked = {}
    monkeypatch.setattr(letsfg_rest, "hotel_city", lambda name: {"city_id": 5})

    def search(city, ci, co, *, adults, rooms=None, near=None, **kw):
        asked.update(adults=adults, rooms=rooms)
        hotel = {"hotel_code": 7, "name": "Casa", "offers": [{"price": 20000, "currency": "INR"}]}
        return {"status": "ok", "hotels": [hotel], "currency": "INR", "searched_at": 1}

    monkeypatch.setattr(letsfg_rest, "search_hotels", search)
    u = {
        "destination_city": "Goa",
        "start_date": "2026-12-10",
        "end_date": "2026-12-12",
        "pax": 4,
        "rooms": 2,
    }
    out = steps.stays(u)
    assert asked == {"adults": 4, "rooms": 2} and out["rates"][0]["rooms"] == 2 and out["rooms_searched"] == 2
    out = steps.stays(u | {"rooms": None})
    assert asked["rooms"] == 1 and out["rates"][0]["rooms"] == 1  # one room for everyone: known, not assumed
    # what the traveller says: "2 rooms"; more rooms than people, or none said
    base = {k: None for k in ("origin_city", "destination_city", "start_date", "end_date")} | {"pax": 3}
    assert _checked(base | {"rooms": 2})["rooms"] == 2
    assert _checked(base | {"rooms": 7})["rooms"] == 3
    assert _checked(base)["rooms"] is None


def test_an_unlisted_city_is_tier_2_and_says_so():
    ev = E.evaluate_stay({"price": 15400}, {}, hctx(**TIERS), nights=2, rooms=1, city="Goa")
    assert msgs(ev) == ["₹7,700/night > ₹5,000 cap (Goa not on the city list, tier 2 used)"]
    tiers = R.default_settings() | {"city_tiers": {"goa": 1}}
    assert (
        E.evaluate_stay({"price": 13000}, {}, hctx(settings=tiers, **TIERS), nights=2, city="Goa")["status"]
        == "in"
    )
    assert E.tier_of("New Delhi", R.default_settings()) == (1, True)
    assert E.tier_of("Shimla", R.default_settings()) == (2, False)
    # the hotel's own city when the trip's isn't known
    assert E.evaluate_stay({"price": 12000}, {"city": "Gurugram"}, hctx(**TIERS), nights=2)["status"] == "in"


def test_hotel_price_missing_data_is_unknown():
    assert rules_of(E.evaluate_stay({"price": 9000}, {}, hctx(**TIERS), nights=None, city="Mumbai")) == [
        "max_per_night"
    ]
    assert rules_of(E.evaluate_stay({}, {}, hctx(**TIERS), nights=2, city="Mumbai")) == ["max_per_night"]
    ev = E.evaluate_stay({"price": 100, "currency": "USD"}, {}, hctx(**TIERS), nights=2, city="Mumbai")
    assert ev["unchecked"] == [{"rule": "max_per_night", "message": "Can't check: currency"}]


def test_hotel_stars_cancellation_and_chains():
    assert msgs(E.evaluate_stay({}, {"stars": 5}, hctx(max_stars=4), nights=2)) == [
        "5★ hotel, policy allows up to 4★"
    ]
    assert E.evaluate_stay({}, {"stars": 4}, hctx(max_stars=4), nights=2)["status"] == "in"
    assert rules_of(E.evaluate_stay({}, {}, hctx(max_stars=4), nights=2)) == ["max_stars"]
    free = hctx(free_cancellation_required=True)
    assert E.evaluate_stay({"refundable": True}, {}, free, nights=2)["status"] == "in"
    assert msgs(E.evaluate_stay({"refundable": False}, {}, free, nights=2)) == [
        "Non-refundable rate, policy needs free cancellation"
    ]
    assert rules_of(E.evaluate_stay({}, {}, free, nights=2)) == ["free_cancellation_required"]
    chains = hctx(preferred_chains=["Lemon Tree", "Taj"])
    ev = E.evaluate_stay({}, {"name": "Lemon Tree Premier, Goa"}, chains, nights=2)
    assert ev["status"] == "in" and ev["preferred"] is True
    assert E.evaluate_stay({}, {"name": "Casa"}, chains, nights=2)["preferred"] is False


# --- the policy in the database: grades, versions -------------------------------------------


@pytest.fixture
def policy_db(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'ops.db'}"
    command.upgrade(alembic_cfg(url), "head")
    # Put the ops database back afterwards: a policy saved here must not stay live for later tests.
    monkeypatch.setattr(ops_db, "_engine", ops_db._engine)
    monkeypatch.setattr(ops_db, "_Session", ops_db._Session)
    ops_db.configure(url)
    people = dict(config.TRAVELLERS)
    people[ADMIN] = {"given_name": "Ada", "family_name": "Admin", "email": "a@example.com", "admin": True}
    people[SENIOR] = {"given_name": "Sen", "family_name": "Ior", "email": "s@example.com", "grade": "Senior"}
    monkeypatch.setattr(config, "TRAVELLERS", people)
    monkeypatch.setattr(config, "refresh_travellers", lambda: people)
    monkeypatch.setattr(service, "inr_rate", lambda c: 1.0 if str(c).upper() == "INR" else None)
    service.invalidate()
    yield
    ops_db.engine().dispose()
    service.invalidate()


def make_policy(mode="require_reason", flight=None, hotel=None, grades=None, settings=None, by=ADMIN):
    rules = {
        "default": {"flight": R.FLIGHT_DEFAULTS | (flight or {}), "hotel": R.HOTEL_DEFAULTS | (hotel or {})}
    }
    rules |= grades or {}
    return service.save(by, {"mode": mode, "rules": rules, "settings": settings or R.default_settings()})


def test_no_policy_or_mode_off_means_no_badges(policy_db):
    assert service.flight(fl(99999, DEL_BOM), USER) is None
    make_policy(mode="off")
    assert service.flight(fl(99999, DEL_BOM), USER) is None


def test_a_grade_without_its_own_rules_uses_the_default(policy_db):
    make_policy(
        flight={"max_fare_inr": 10000, "min_advance_days": None},
        grades={
            "senior": {
                "flight": R.FLIGHT_DEFAULTS
                | {"max_fare_inr": 30000, "allowed_cabins": ["business"], "min_advance_days": None}
            }
        },
    )
    assert service.grade_of(SENIOR) == "senior" and service.grade_of(USER) == "default"
    pricey = fl(20000, [seg("DEL", "BOM", "2026-12-05T07:00:00", "2026-12-05T09:10:00", cabin="business")])
    assert service.flight(pricey, USER)["status"] == "out"
    assert service.flight(pricey, SENIOR)["status"] == "in"
    # senior has no hotel rules of its own → the default's
    mumbai = {"price": 30000}
    assert service.stay(mumbai, {"stars": 4}, SENIOR, nights=2, city="Mumbai")["status"] == "out"
    assert service.is_admin(ADMIN) and not service.is_admin(USER)


def test_saving_adds_a_version_and_old_decisions_keep_theirs(policy_db):
    v1 = make_policy(flight={"max_fare_inr": 10000})
    ev = service.flight(fl(12000, DEL_BOM), USER)
    assert ev["version"] == 1 and ev["status"] == "out"
    service.record(
        ref_type="booking",
        ref_id=7,
        kind="flight",
        user=USER,
        evaluation=ev,
        reason="Client visit, no other",
        summary="x",
    )
    v2 = make_policy(flight={"max_fare_inr": 15000})
    assert v2["version"] == 2 and v2["id"] != v1["id"]
    assert service.flight(fl(12000, DEL_BOM), USER)["version"] == 2
    old = service.version(v1["id"])
    assert old["rules"]["default"]["flight"]["max_fare_inr"] == 10000  # never changed
    [d] = service.decisions("booking", 7)
    assert (d["version"], d["policy_id"], d["status"], d["reason"]) == (
        1,
        v1["id"],
        "out",
        "Client visit, no other",
    )
    assert [v["version"] for v in service.versions()] == [2, 1] and service.versions()[0]["live"]


def test_invalid_policies_are_refused_with_every_field(policy_db):
    with pytest.raises(R.Invalid) as e:
        service.save(
            ADMIN,
            {
                "mode": "sometimes",
                "rules": {"default": {"flight": {"max_fare_inr": -5, "allowed_cabins": ["sofa"]}}},
                "settings": {"short_haul_km": 10, "city_tiers": {"Goa": 4}},
            },
        )
    assert set(e.value.errors) >= {
        "mode",
        "rules.default.flight.max_fare_inr",
        "rules.default.flight.allowed_cabins",
        "settings.short_haul_km",
        "settings.city_tiers.goa",
    }
    with pytest.raises(R.Invalid):
        service.save(ADMIN, {"rules": {"senior": {}}})  # no default grade


# --- guard: the four modes -------------------------------------------------------------------


def evaluation(status, mode):
    return {
        "status": status,
        "mode": mode,
        "violations": [
            {"rule": "max_fare", "message": "Fare ₹14,200 > ₹10,000 cap", "actual": 14200, "limit": 10000}
        ]
        if status == "out"
        else [],
        "unchecked": [{"rule": "max_stars", "message": "Can't check: star rating not given"}]
        if status == "unknown"
        else [],
    }


def test_guard_modes():
    assert guard.check(None) is None  # off / no policy
    assert guard.check(evaluation("in", "block")) is None
    assert "Out of the travel policy" in guard.check(evaluation("out", "warn"))
    with pytest.raises(BookingError) as e:
        guard.check(evaluation("out", "require_reason"), "short")
    assert e.value.status == 409 and e.value.extra["code"] == "policy_reason_required"
    assert guard.check(evaluation("out", "require_reason"), "Client meeting moved") is not None
    with pytest.raises(BookingError) as e:
        guard.check(evaluation("out", "block"), "Any reason at all here")
    assert e.value.status == 403 and e.value.extra["code"] == "policy_blocked"
    assert "Fare ₹14,200" in e.value.message
    # unknown is never refused, and never silently "in": a warning in every mode
    for mode in ("warn", "require_reason", "block"):
        assert "couldn't be checked" in guard.check(evaluation("unknown", mode))


# --- guard 1: /book confirm -----------------------------------------------------------------


@pytest.fixture
def details_ok(monkeypatch):
    monkeypatch.setattr(passenger, "form", lambda profile, picked: None)


PRICEY = web_offer("P", 14200, "07:10", "09:20")


def book_search():
    return Search(
        id="s1",
        user=USER,
        text="policy test: DEL to BOM",
        status="ok",
        route=WEB_ROUTE,
        search_id="S1",
        offers=[PRICEY],
        found=1,
    )


def decisions_for(row_id):
    return service.decisions("booking", row_id)


@pytest.mark.parametrize("mode", ["off", "warn", "require_reason", "block"])
def test_book_confirm_guard_in_every_mode(policy_db, details_ok, mode):
    make_policy(mode=mode, flight={"max_fare_inr": 10000, "min_advance_days": None})
    text = f"policy test: DEL to BOM {mode}"
    search = book_search()
    search.text = text
    if mode == "block":
        with pytest.raises(BookingError) as e:
            web_booking.confirm_and_book(search, "P", USER, policy_reason="Needed for the client")
        assert e.value.status == 403 and e.value.extra["policy"]["status"] == "out"
        return
    if mode == "require_reason":
        with pytest.raises(BookingError) as e:
            web_booking.confirm_and_book(search, "P", USER)
        assert e.value.status == 409 and e.value.extra["code"] == "policy_reason_required"
        assert e.value.extra["policy"]["violations"][0]["message"] == "Fare ₹14,200 > ₹10,000 cap"
        rid = web_booking.confirm_and_book(
            search, "P", USER, policy_reason="Only flight before the client meeting"
        )
    else:
        rid = web_booking.confirm_and_book(search, "P", USER)
    assert db.get(rid)["status"] == "web_confirmed"
    got = decisions_for(rid)
    if mode == "off":
        assert got == []
        return
    [d] = got
    assert (d["status"], d["mode"], d["version"], d["excess_inr"]) == ("out", mode, 1, 4200)
    assert d["reason"] == ("Only flight before the client meeting" if mode == "require_reason" else None)


USD_FARE = web_offer("U", 150, "07:10", "09:20") | {"currency": "USD"}  # no USD rate: can't check


@pytest.mark.parametrize("mode", ["warn", "require_reason", "block"])
def test_cant_check_books_in_every_mode_and_is_recorded(policy_db, details_ok, mode):
    make_policy(mode=mode, flight={"max_fare_inr": 10000, "min_advance_days": None})
    s = Search(
        id="s-u",
        user=USER,
        text=f"policy test: unknown {mode}",
        status="ok",
        route=WEB_ROUTE,
        search_id="S1",
        offers=[USD_FARE],
        found=1,
    )
    rid = web_booking.confirm_and_book(s, "U", USER)  # no reason asked
    [d] = decisions_for(rid)
    assert (d["status"], d["mode"], d["reason"], d["violations"]) == ("unknown", mode, None, [])
    assert d["unchecked"] == [{"rule": "max_fare", "message": "Can't check: currency"}]


def test_cant_check_is_recorded_at_slack_confirm(policy_db, monkeypatch):
    make_policy(mode="block", flight={"max_fare_inr": 10000, "min_advance_days": None})
    monkeypatch.setattr(bot_app.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(bot_app, "_request_passenger_details", lambda client, row, trigger: False)
    client = MagicMock()
    client.conversations_open.return_value = {"channel": {"id": "D1"}}
    rid, _ = db.new_request(USER, "policy test: unknown slack", "claude")
    picked = offer_logic.pick_record(WEB_ROUTE, "S1", USD_FARE, offers_found=1)
    db.update(rid, status="awaiting_confirm", details=picked)
    bot_app._handle_decision(slack_body(), client, {"value": json.dumps({"row": rid})}, "confirmed")
    assert db.get(rid)["status"] == "confirmed"  # block mode, but can't check is never refused
    [d] = decisions_for(rid)
    assert (d["status"], d["reason"]) == ("unknown", None)
    assert d["unchecked"] == [{"rule": "max_fare", "message": "Can't check: currency"}]


def test_cant_check_is_recorded_at_planner_checkout(policy_db, world, monkeypatch, booking_stub):
    make_policy(
        mode="block",
        flight={"max_fare_inr": None, "min_advance_days": None, "max_stops": None},
        hotel={"max_per_night_inr": {"tier1": None, "tier2": None, "tier3": None}, "max_stars": 4},
    )
    trip_id = lock_planned(world, monkeypatch, dict(CHEAPER, id="C"))
    state = plan_store.get(trip_id)["state"]
    state["stay"]["rate"]["hotel"].pop("stars")  # LetsFG gave no star rating
    plan_store.update(trip_id, state=state)
    plan_service.book(trip_id, USER)
    [d] = service.decisions("plan_stay", trip_id)
    assert (d["status"], d["kind"], d["reason"]) == ("unknown", "hotel", None)
    assert d["unchecked"] == [{"rule": "max_stars", "message": "Can't check: star rating not given"}]


def test_book_guard_never_trusts_the_page(policy_db, details_ok):
    """The server checks its own copy of the offer: a policy saved after the page loaded counts."""
    search = book_search()
    rid = web_booking.confirm_and_book(search, "P", USER)  # no policy yet
    assert decisions_for(rid) == []
    make_policy(mode="block", flight={"max_fare_inr": 10000, "min_advance_days": None})
    search.text = "again"
    with pytest.raises(BookingError):
        web_booking.confirm_and_book(search, "P", USER)


def test_search_cards_carry_badges(policy_db):
    make_policy(mode="warn", flight={"max_fare_inr": 10000, "min_advance_days": None})
    ok = web_offer("K", 6000)
    s = Search(
        id="s2",
        user=USER,
        text="x",
        status="ok",
        route=WEB_ROUTE,
        search_id="S1",
        offers=[ok, PRICEY],
        found=2,
    )
    out = s.to_json()
    by_id = {c["id"]: c["policy"]["status"] for c in out["all"]}
    assert by_id == {"K": "in", "P": "out"} and all("policy" in c for c in out["picks"])
    assert out["policy"] == {
        "mode": "warn",
        "version": 1,
        "policy_id": out["policy"]["policy_id"],
        "min_reason": 10,
    }


def test_confirm_on_web_is_guarded_too(policy_db, details_ok):
    make_policy(mode="require_reason", flight={"max_fare_inr": 10000, "min_advance_days": None})
    rid, _ = db.new_request(USER, "DEL BOM web confirm", "claude")
    db.update(
        rid,
        status="awaiting_confirm",
        details=offer_logic.pick_record(WEB_ROUTE, "S1", PRICEY, offers_found=1),
    )
    with pytest.raises(BookingError) as e:
        web_booking.confirm_on_web(rid, USER)
    assert e.value.extra["code"] == "policy_reason_required"
    web_booking.confirm_on_web(rid, USER, policy_reason="Customer asked for this time")
    assert decisions_for(rid)[0]["reason"] == "Customer asked for this time"


def test_http_api_returns_the_policy_refusal(policy_db, details_ok):
    make_policy(mode="require_reason", flight={"max_fare_inr": 10000, "min_advance_days": None})
    api = server.Api(slack_client=MagicMock())
    s = book_search()
    s.text = "DEL to BOM over HTTP"
    api.searches._jobs[s.id] = s  # a finished search in the real store
    s.finished = __import__("time").time()
    status, body = api.handle("POST", "/api/book/bookings", {"user": USER, "search": s.id, "offer": "P"})
    assert status == 409 and body["code"] == "policy_reason_required" and body["policy"]["status"] == "out"
    status, body = api.handle(
        "POST",
        "/api/book/bookings",
        {"user": USER, "search": s.id, "offer": "P", "policy_reason": "Client meeting at 10"},
    )
    assert status == 201 and body["booking_id"]


# --- guard 2: planner checkout (flight and stay) and ranking -------------------------------


def lock_planned(world, monkeypatch, fresh):
    trip_id = planned(world)
    from traveldesk.clients import letsfg_rest

    monkeypatch.setattr(
        letsfg_rest, "search_flights", lambda *a, **k: {"status": "ok", "search_id": "S1", "offers": [fresh]}
    )
    plan_service.lock(trip_id, USER)
    return trip_id


@pytest.fixture
def booking_stub(monkeypatch):
    seen = []

    def confirm_and_book(search, offer_id, user, details, policy_reason=None):
        ev, reason = web_booking._policy_check(
            offer_logic.pick_record(search.route, search.search_id, search.offer(offer_id), offers_found=1),
            user,
            policy_reason,
        )
        seen.append((offer_id, reason))
        return 41

    monkeypatch.setattr(plan_service.web_booking, "confirm_and_book", confirm_and_book)
    monkeypatch.setattr(plan_service.db, "get", lambda row_id: {"status": "awaiting_payment"})
    monkeypatch.setattr(
        plan_service.web_booking,
        "booking_status",
        lambda row_id, user: {"status": "awaiting_payment", "message": "…"},
    )
    return seen


@pytest.mark.parametrize("mode", ["off", "warn", "require_reason", "block"])
def test_planner_checkout_guard_in_every_mode(policy_db, world, monkeypatch, booking_stub, mode):
    # The stay (Casa, ₹7,700/night in Goa: tier 2, cap ₹5,000) is out; the flight is in.
    make_policy(
        mode=mode,
        flight={"max_fare_inr": None, "min_advance_days": None, "max_stops": None},
        hotel={"max_per_night_inr": {"tier1": 9000, "tier2": 5000, "tier3": 4000}, "max_stars": None},
    )
    trip_id = lock_planned(world, monkeypatch, dict(CHEAPER, id="C"))
    if mode == "block":
        with pytest.raises(BookingError) as e:
            plan_service.book(trip_id, USER)
        assert e.value.status == 403 and "The stay" in e.value.message and booking_stub == []
        return
    if mode == "require_reason":
        with pytest.raises(BookingError) as e:
            plan_service.book(trip_id, USER)
        assert e.value.extra["code"] == "policy_reason_required" and booking_stub == []
        plan_service.book(trip_id, USER, policy_reason="Team offsite hotel, pre-agreed")
    else:
        plan_service.book(trip_id, USER)
    assert booking_stub and booking_stub[0][0] == "C"
    stay = service.decisions("plan_stay", trip_id)
    if mode == "off":
        assert stay == []
        return
    assert stay[0]["status"] == "out" and stay[0]["kind"] == "hotel"
    assert stay[0]["reason"] == ("Team offsite hotel, pre-agreed" if mode == "require_reason" else None)
    assert "Goa not on the city list" in stay[0]["violations"][0]["message"]


def test_planner_flight_out_of_policy_needs_the_reason_at_checkout(
    policy_db, world, monkeypatch, booking_stub
):
    make_policy(
        mode="require_reason",
        flight={"max_fare_inr": 5000, "min_advance_days": None, "max_stops": None},
        hotel={"max_per_night_inr": {"tier1": None, "tier2": None, "tier3": None}, "max_stars": None},
    )
    trip_id = lock_planned(world, monkeypatch, dict(CHEAPER, id="C"))
    with pytest.raises(BookingError) as e:
        plan_service.book(trip_id, USER)
    assert e.value.extra["code"] == "policy_reason_required" and "This flight" in e.value.message


def test_planner_prefers_in_policy_and_shows_the_best_after_it(policy_db, world):
    # CHEAPER (₹11,600, nonstop) is the usual choice; only SLOW (₹9,000, 1 stop) is under ₹10,000.
    make_policy(
        mode="warn",
        flight={"max_fare_inr": 10000, "min_advance_days": None, "max_stops": 1},
        hotel={"max_per_night_inr": {"tier1": 9000, "tier2": 8000, "tier3": 4000}, "max_stars": 4},
    )
    trip_id = planned(world)
    plan = plan_store.get(trip_id)["plan"]
    chosen, alts = plan["flights"]["chosen"], plan["flights"]["alternatives"]
    assert chosen["id"] == "A" and chosen["policy"]["status"] == "in"
    assert alts[0]["id"] == "C" and alts[0]["policy"]["status"] == "out"
    # stays: Casa (₹7,700/night, 4★) is in; Palace (5★) is out and was never the choice here
    assert plan["stay"]["name"] == "Casa" and plan["stay"]["policy"]["status"] == "in"
    assert plan["policy"]["mode"] == "warn"
    view = plan_service.view(trip_id, USER)
    assert view["flights"]["chosen"]["policy"]["version"] == 1


def test_planner_stay_out_of_policy_best_is_shown_after_the_in_policy_one(policy_db, world, claude):
    # Upscale picks the Palace (5★); the policy allows 4★, so Casa is chosen and the Palace follows.
    make_policy(
        mode="warn",
        flight={"max_fare_inr": None, "min_advance_days": None, "max_stops": None},
        hotel={"max_per_night_inr": {"tier1": None, "tier2": None, "tier3": None}, "max_stars": 4},
    )
    from tests.test_trip_planner import reading

    claude.readings = [reading(stay_style="upscale", budget=None)]
    trip_id = planned(world)
    plan = plan_store.get(trip_id)["plan"]
    assert plan["stay"]["name"] == "Casa"
    assert [s["name"] for s in plan["stayAlternatives"]] == ["Palace"]
    assert (
        plan["stayAlternatives"][0]["policy"]["violations"][0]["message"]
        == "5★ hotel, policy allows up to 4★"
    )


def test_prefer_in_policy_order():
    status = {"a": "out", "b": "unknown", "c": "in", "d": "in"}.get
    assert rank.prefer_in_policy(["a", "b", "c", "d"], status) == ["c", "a", "b", "d"]
    assert rank.prefer_in_policy(["c", "a"], status) == ["c", "a"]
    assert rank.prefer_in_policy(["a", "b"], status) == ["a", "b"]


# --- guard 3: Slack Confirm, and the automatic pick ---------------------------------------


def slack_body(user=USER):
    return {
        "user": {"id": user},
        "trigger_id": "T1",
        "channel": {"id": "CDM1"},
        "container": {"channel_id": "CDM1", "message_ts": "1.0"},
        "message": {"ts": "1.0", "blocks": [{"type": "actions"}]},
    }


def slack_row(text):
    rid, _ = db.new_request(USER, text, "claude")
    picked = offer_logic.pick_record(WEB_ROUTE, "S1", PRICEY, offers_found=1) | {"model": "claude"}
    db.update(rid, status="awaiting_confirm", details=picked)
    return rid


@pytest.mark.parametrize("mode", ["off", "warn", "require_reason", "block"])
def test_slack_confirm_guard_in_every_mode(policy_db, monkeypatch, mode):
    make_policy(mode=mode, flight={"max_fare_inr": 10000, "min_advance_days": None})
    monkeypatch.setattr(bot_app.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(bot_app, "_request_passenger_details", lambda client, row, trigger: False)
    client = MagicMock()
    client.conversations_open.return_value = {"channel": {"id": "D1"}}
    rid = slack_row(f"DEL BOM slack {mode}")
    bot_app._handle_decision(slack_body(), client, {"value": json.dumps({"row": rid})}, "confirmed")
    row = db.get(rid)
    if mode == "block":
        assert row["status"] == "awaiting_confirm" and decisions_for(rid) == []
        assert "out of the travel policy" in str(client.chat_postMessage.call_args)
        return
    if mode == "require_reason":
        assert row["status"] == "awaiting_confirm"
        view = client.views_open.call_args.kwargs["view"]
        assert view["callback_id"] == "policy_reason" and "Fare ₹14,200" in json.dumps(
            view, ensure_ascii=False
        )
        # a too-short reason is refused inline; a good one books
        ack = MagicMock()
        short = {
            "state": {"values": {"reason": {"value": {"value": "because"}}}},
            "private_metadata": json.dumps({"row": rid}),
        }
        bot_app.on_policy_reason(ack, {"user": {"id": USER}}, client, short)
        assert (
            ack.call_args.kwargs.get("response_action") == "errors"
            and db.get(rid)["status"] == "awaiting_confirm"
        )
        good = {
            **short,
            "state": {"values": {"reason": {"value": {"value": "Client changed the meeting day"}}}},
        }
        bot_app.on_policy_reason(MagicMock(), {"user": {"id": USER}}, client, good)
        row = db.get(rid)
    assert row["status"] == "confirmed"
    got = decisions_for(rid)
    if mode == "off":
        assert got == []
        return
    assert got[0]["status"] == "out" and got[0]["mode"] == mode
    assert got[0]["reason"] == ("Client changed the meeting day" if mode == "require_reason" else None)


def test_the_card_shows_the_badge(policy_db):
    make_policy(mode="warn", flight={"max_fare_inr": 10000, "min_advance_days": None})
    picked = offer_logic.pick_record(WEB_ROUTE, "S1", PRICEY, offers_found=1)
    blocks = bot_app._confirm_blocks(1, USER, "x", picked, {"given_name": "T", "family_name": "U"})
    assert "Out of policy: Fare ₹14,200 > ₹10,000 cap" in json.dumps(blocks, ensure_ascii=False)


def test_only_an_in_policy_flight_books_itself(policy_db, monkeypatch):
    monkeypatch.setattr(config, "AUTO_BOOK_SECONDS", 30)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "MAX_PRICE", 50000)
    monkeypatch.setattr(bot_app, "_validate_for_trip", lambda profile, picked: SimpleNamespace(ok=True))
    make_policy(mode="warn", flight={"max_fare_inr": 10000, "min_advance_days": None})
    out = offer_logic.pick_record(WEB_ROUTE, "S1", PRICEY, offers_found=1)
    ok = offer_logic.pick_record(WEB_ROUTE, "S1", web_offer("K", 6000), offers_found=1)
    assert bot_app._auto_book_seconds(USER, out) == 0
    assert bot_app._auto_book_seconds(USER, ok) == 30


ROUTE_SEEN = {
    "origin": "DEL",
    "destination": "BOM",
    "depart_date": "2026-12-05",
    "return_from": None,
    "search_id": "S1",
    "currency": "INR",
    "passengers": 1,
    "trip": {},
}


def agent_pick(offer):
    return offer_logic.pick_record(WEB_ROUTE, "S1", offer, offers_found=3) | {
        "model": "claude-sonnet",
        "provider": "claude",
    }


def test_slack_switches_to_the_best_in_policy_flight(policy_db):
    make_policy(mode="require_reason", flight={"max_fare_inr": 10000, "min_advance_days": None})
    cheap, pricey = web_offer("K", 6000), PRICEY
    out = slack_pick.choose(agent_pick(pricey), [pricey, cheap], ROUTE_SEEN, USER)
    assert out["action"] == "switch" and out["picked"]["offer_id"] == "K"
    assert out["picked"]["policy"]["status"] == "in" and out["picked"]["model"] == "claude-sonnet"
    assert "out of the travel policy" in out["picked"]["notice"] and "Fare ₹14,200" in out["picked"]["notice"]
    kept = slack_pick.choose(agent_pick(cheap), [pricey, cheap], ROUTE_SEEN, USER)
    assert kept["action"] == "keep" and kept["picked"]["offer_id"] == "K"


def test_slack_with_nothing_in_policy_offers_the_top_three(policy_db):
    make_policy(mode="require_reason", flight={"max_fare_inr": 5000, "min_advance_days": None})
    offers = [
        web_offer(c, p, dep)
        for c, p, dep in (
            ("A", 6000, "06:00"),
            ("B", 7000, "07:00"),
            ("C", 8000, "08:00"),
            ("D", 9000, "09:00"),
        )
    ]
    out = slack_pick.choose(agent_pick(offers[2]), offers, ROUTE_SEEN, USER)
    assert out["action"] == "ask" and len(out["options"]) == 3
    assert out["options"][0]["offer_id"] == "C"  # the agent's pick first
    assert all(o["policy"]["status"] == "out" for o in out["options"])
    lines = slack_pick.option_lines(out["options"], bot_app._money)
    assert "Out of policy: Fare ₹8,000 > ₹5,000 cap" in lines[0]


def test_slack_run_search_auto_books_only_in_policy_else_asks(policy_db, monkeypatch):
    make_policy(mode="require_reason", flight={"max_fare_inr": 5000, "min_advance_days": None})
    offers = [web_offer("A", 6000), web_offer("B", 7000, "08:00", "10:10")]

    class Agent:
        def pick(self, text, traveller, booking_id=None, on_offers=None):
            on_offers(offers, ROUTE_SEEN)
            return agent_pick(offers[0])

    monkeypatch.setattr(bot_app.agent_factory, "get_agent", lambda: Agent())
    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "2.0"}
    bot_app.run_search(client, "D1", "1.0", USER, "policy test: DEL to BOM ask", {})
    rows = [
        r for r in [db.get(i) for i in range(1, 400)] if r and r["request"] == "policy test: DEL to BOM ask"
    ]
    row = rows[-1]
    assert row["status"] == "policy_choice"
    details = json.loads(row["details"])
    assert [o["offer_id"] for o in details["policy_options"]] == ["A", "B"]
    posted = json.dumps([c.kwargs for c in client.chat_postMessage.call_args_list], ensure_ascii=False)
    assert "No flight found is inside the travel policy" in posted and "policy_choose_0" in posted

    # The traveller chooses option 2: its card follows (never auto-booked).
    monkeypatch.setattr(config, "AUTO_BOOK_SECONDS", 30)
    client.conversations_open.return_value = {"channel": {"id": "D1"}}
    action = {"value": json.dumps({"row": row["id"], "option": 1})}
    bot_app.on_policy_choose(MagicMock(), slack_body(), client, action)
    row = db.get(row["id"])
    assert row["status"] == "awaiting_confirm" and json.loads(row["details"])["offer_id"] == "B"
    assert row["auto_book_at"] is None


def test_pick_records_keep_their_offer_for_the_check():
    rec = offer_logic.pick_record(WEB_ROUTE, "S1", PRICEY, offers_found=1)
    assert picks.raw_offer(rec) is PRICEY
    split = offer_logic.split_record(
        WEB_ROUTE | {"return_from": "2026-12-08"},
        {"id": "split-x", "outbound": web_offer("O", 5000), "return": web_offer("R", 4000)},
        offers_found=2,
    )
    raw = picks.raw_offer(split)
    assert E.is_split(raw) and raw["outbound"]["id"] == "O" and raw["return"]["id"] == "R"
    assert picks.raw_offer({"summary": "old row"}) is None


def test_a_pick_without_its_offer_is_unknown_never_in(policy_db):
    make_policy(mode="block", flight={"max_fare_inr": 10000, "min_advance_days": None})
    ev = picks.evaluate({"summary": "a row from before the policy", "price": 5000}, USER)
    assert ev["status"] == "unknown"


# --- saved trips and the hotel popup -------------------------------------------------------


def test_trip_items_and_hotel_rooms_get_badges(policy_db):
    from traveldesk.policy import badges

    make_policy(
        mode="warn",
        hotel={"max_per_night_inr": {"tier1": 7000, "tier2": 5000, "tier3": 3500}, "max_stars": 4},
    )
    rate = {
        "hotel": {"name": "Sea", "stars": 4, "hotel_code": 1},
        "offer": {"price": 9000, "refundable": True},
    }
    ev = badges.trip_item("hotel", {"_rate": rate}, USER, nights=2, city="Goa")
    assert ev["status"] == "in"
    ev = badges.trip_item("flight", {"_offer": PRICEY}, USER, nights=None, city=None)
    assert msgs(ev) == ["Fare ₹14,200 > ₹10,000 cap"]
    assert badges.trip_item("activity", {}, USER, nights=2, city="Goa") is None
    details = {
        "nights": 2,
        "rooms": [
            {"price_total": 9000, "currency": "INR", "refundable": True},
            {"price_total": 14000, "currency": "INR"},
        ],
    }
    out = badges.hotel_rooms(details, rate, USER, city="Goa")
    assert [r["policy"]["status"] for r in out["rooms"]] == ["in", "out"] and out["policy"]["status"] == "in"
    assert out["rooms"][1]["policy"]["violations"][0]["message"].endswith("(assumed 1 room)")
    # a rate saved with its room count: 2 rooms halve the per-night price
    out = badges.hotel_rooms(details, rate | {"rooms": 2}, USER, city="Goa")
    assert [r["policy"]["status"] for r in out["rooms"]] == ["in", "in"]
    ev = badges.trip_item(
        "hotel", {"_rate": rate | {"offer": {"price": 30000}, "rooms": 2}}, USER, nights=2, city="Goa"
    )
    assert msgs(ev) == ["₹7,500/night > ₹5,000 cap (Goa not on the city list, tier 2 used)"]


# --- the admin API -------------------------------------------------------------------------


def call(method, path, body=None):
    return server.Api(slack_client=MagicMock()).handle(method, path, body or {}, {})


def test_policy_endpoints_are_admin_only(policy_db):
    for method, path in (
        ("GET", "/api/policy"),
        ("PUT", "/api/policy"),
        ("GET", "/api/policy/versions"),
        ("GET", "/api/policy/report"),
    ):
        status, body = call(method, path, {"user": USER})
        assert status == 403 and body["code"] == "not_admin", path
    assert call("GET", "/api/policy", {})[0] == 401  # not signed in
    status, me = call("GET", "/api/policy/me", {"user": USER})
    assert status == 200 and me == {"admin": False, "grade": "default", "policy": None}
    assert call("GET", "/api/policy/me", {"user": ADMIN})[1]["admin"] is True


def test_admin_saves_versions_and_reads_the_report(policy_db):
    status, body = call("GET", "/api/policy", {"user": ADMIN})
    assert status == 200 and body["live"] is None and body["defaults"]["mode"] == "require_reason"
    assert "delhi ncr" in body["defaults"]["settings"]["city_tiers"]
    payload = {
        "user": ADMIN,
        **{k: body["defaults"][k] for k in ("name", "mode", "settings", "rules")},
        "note": "First",
    }
    status, v1 = call("PUT", "/api/policy", payload)
    assert status == 201 and v1["version"] == 1 and v1["created_by"] == ADMIN
    bad = dict(payload, mode="sometimes")
    status, err = call("PUT", "/api/policy", bad)
    assert status == 400 and "mode" in err["field_errors"]
    status, v2 = call("PUT", "/api/policy", dict(payload, mode="block", note="Stricter"))
    assert v2["version"] == 2
    status, versions = call("GET", "/api/policy/versions", {"user": ADMIN})
    assert [v["version"] for v in versions] == [2, 1] and versions[0]["live"] and not versions[1]["live"]
    status, old = call("GET", f"/api/policy/versions/{v1['id']}", {"user": ADMIN})
    assert old["mode"] == "require_reason" and old["note"] == "First"

    ev = evaluation("out", "block") | {"policy_id": v2["id"], "version": 2, "excess_inr": 4200}
    service.record(
        ref_type="booking",
        ref_id=1,
        kind="flight",
        user=USER,
        evaluation=ev,
        reason="Late meeting",
        summary="IndiGo DEL → BOM",
    )
    service.record(
        ref_type="booking",
        ref_id=2,
        kind="flight",
        user=USER,
        evaluation=evaluation("in", "block") | {"version": 2},
        summary="in",
    )
    unk = evaluation("unknown", "block") | {"policy_id": v2["id"], "version": 2}
    service.record(ref_type="booking", ref_id=3, kind="flight", user=USER, evaluation=unk, summary="USD fare")
    month = __import__("datetime").datetime.now(__import__("datetime").UTC).strftime("%Y-%m")
    status, rep = call("GET", "/api/policy/report", {"user": ADMIN, "from": month, "to": month})
    assert status == 200 and rep["total_count"] == 1 and rep["total_excess_inr"] == 4200
    assert rep["total_unchecked"] == 1
    [row] = rep["rows"]
    assert (row["count"], row["unchecked_count"]) == (1, 1)
    assert [b["status"] for b in row["bookings"]] == ["out", "unknown"]
    assert row["bookings"][1]["unchecked"][0]["message"] == "Can't check: star rating not given"
    assert (
        row["name"] == "Test User"
        and row["month"] == month
        and row["bookings"][0]["reason"] == "Late meeting"
    )
    assert call("GET", "/api/policy/report", {"user": ADMIN, "from": "2026-13"})[0] == 400


def test_decisions_table_keeps_what_was_decided(policy_db):
    with ops_db.session_scope() as s:
        assert s.query(PolicyDecision).count() == 0


def test_the_admin_panel_sign_in_can_edit_the_policy(policy_db):
    a = server.Api(slack_client=MagicMock())
    status, body = a.handle("POST", "/api/admin/login", {"username": "admin", "password": "admin"})
    assert status == 200
    panel = {"X-Admin-Session": body["session"]}
    status, me = a.handle("GET", "/api/policy/me", {}, panel)
    assert status == 200 and me["admin"] is True and me["panel"] == "admin"
    status, got = a.handle("GET", "/api/policy", {}, panel)
    assert status == 200 and got["live"] is None
    payload = {k: got["defaults"][k] for k in ("name", "mode", "settings", "rules")} | {"note": "From /admin"}
    status, v1 = a.handle("PUT", "/api/policy", payload, panel)
    assert status == 201 and v1["version"] == 1 and v1["created_by"] == "admin"
    assert a.handle("GET", "/api/policy/report", {}, panel)[0] == 200
    # A bad or ended panel session is no admin: it falls back to the traveller sign-in.
    assert a.handle("GET", "/api/policy", {"user": USER}, {"X-Admin-Session": "nope"})[0] == 403
    a.handle("POST", "/api/admin/logout", {}, panel)
    assert a.handle("GET", "/api/policy", {}, panel)[0] == 401
