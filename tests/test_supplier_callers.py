"""The planner's hotels and every flight search go through the supplier interfaces
(ops/supplier: get_supplier().search, get_hotel_supplier()). Same LetsFG requests, same output.

Each test runs a path twice against the same scripted LetsFG HTTP answers: once the way it
ran before (letsfg_rest called directly; for the hotel steps, the old code kept below as it
was), once as it runs now. LetsFG must get the same requests (endpoint and JSON body) and the
caller must give the same result (offer card, plan view, pick record, stored state).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from tests.test_fare_choice import EXTRACT, fake_claude, ow_offer, rt_offer
from tests.test_web import offer as web_offer
from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.booking import fare_choice
from traveldesk.clients import letsfg_rest
from traveldesk.ops.supplier import compat as supplier_compat
from traveldesk.ops.supplier import hotel_store
from traveldesk.plan import costs, service, steps
from traveldesk.slack import app as bot_app
from traveldesk.web import searches

FIXTURES = Path(__file__).parent / "fixtures" / "plan" / "hotels"


class LetsFG:
    """LetsFG's HTTP API, scripted by a function of (method, path, body) → (status, json).
    Records every request (threads included)."""

    def __init__(self, answer):
        self.answer = answer
        self.sent: list[tuple[str, str, dict]] = []
        self._lock = threading.Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.replace("/developers/api/v1", "")
        body = json.loads(request.content) if request.content else {}
        with self._lock:
            self.sent.append((request.method, path, body))
        status, data = self.answer(request.method, path, body)
        return httpx.Response(status, json=data)

    def take(self) -> list[tuple[str, str, dict]]:
        """The requests so far, in a stable order (split searches run in parallel), then forget them."""
        with self._lock:
            out, self.sent = sorted(self.sent, key=lambda r: json.dumps(r, sort_keys=True)), []
        return out


@pytest.fixture
def letsfg(monkeypatch):
    def install(answer):
        fake = LetsFG(answer)
        client = httpx.Client(
            base_url="https://letsfg.co/developers/api/v1", transport=httpx.MockTransport(fake.handler)
        )
        monkeypatch.setattr(letsfg_rest, "_http_singleton", client)
        monkeypatch.setattr(letsfg_rest.time, "sleep", lambda _s: None)
        return fake

    yield install
    letsfg_rest._http_singleton = None


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(config, "MAX_PRICE", None)
    monkeypatch.setattr(config, "SPLIT_SEARCH", True)
    monkeypatch.setattr(config, "SPLIT_MIN_SAVINGS_INR", 1000.0)
    monkeypatch.setattr(config, "SPLIT_MIN_SAVINGS_PCT", 10.0)
    monkeypatch.setattr(fare_choice, "_allowance_low_until", 0.0)
    monkeypatch.setattr(searches.secrets, "token_urlsafe", lambda n: "fixed")


def before_and_after(monkeypatch, run):
    """run() the way it ran before (every flight search straight to letsfg_rest.search_flights,
    as the callers called it), then as it runs now."""
    with monkeypatch.context() as m:
        m.setattr(supplier_compat, "search_flights", letsfg_rest.search_flights)
        before = run()
    with monkeypatch.context() as m:
        m.setattr(fare_choice, "_allowance_low_until", 0.0)
        after = run()
    return before, after


# --- flight searches ------------------------------------------------------------------------

RT = [rt_offer("RT", 12000), {**rt_offer("RT2", 15000), "booking_url": "https://letsfg.example/RT2"}]
OUT = [ow_offer("O1", 3000, "DEL", "BOM", "2026-12-12T08:00:00")]
BACK = [ow_offer("R1", 3500, "BOM", "DEL", "2026-12-15T19:00:00")]


def flights_by_route(method, path, body):
    assert (method, path) == ("POST", "/flights/search")
    if body.get("return_from"):
        offers, sid = RT, "S-RT"
    elif body["origin"] == "DEL":
        offers, sid = OUT, f"S-OUT-{body['date_from']}"
    else:
        offers, sid = BACK, f"S-RET-{body['date_from']}"
    return 200, {"search_id": sid, "offers": offers, "currency": "INR"}


def test_web_search_round_trip_with_split_same_requests_same_result(monkeypatch, letsfg):
    """web/searches.find_offers: agent._search, _start_split_searches, _wrong_airports,
    note_search, the round-trip result and the split pair."""
    fake = letsfg(flights_by_route)
    fake_claude(monkeypatch, EXTRACT)

    def run():
        seen = []
        res = searches.find_offers("DEL to BOM 12 Dec back 15 Dec", progress=seen.append)
        return res, seen, fake.take()

    (before, seen_b, sent_b), (after, seen_a, sent_a) = before_and_after(monkeypatch, run)
    assert len(sent_b) == 3 and sent_a == sent_b  # the round trip and both one-way legs
    assert after == before and seen_a == seen_b
    assert after["split"]["outbound"]["_search_id"] == "S-OUT-2026-12-12"


def test_chat_pick_same_requests_same_pick_record(monkeypatch, letsfg):
    """agents/claude_agent.pick (Slack and the chat): the pick record."""
    fake = letsfg(flights_by_route)
    fake_claude(monkeypatch, EXTRACT)
    monkeypatch.setattr(agent.db, "update", lambda *a, **k: None, raising=False)

    def run():
        return agent.pick("DEL to BOM 12 Dec back 15 Dec", {"name": "T"}, booking_id=None), fake.take()

    (before, sent_b), (after, sent_a) = before_and_after(monkeypatch, run)
    assert sent_a == sent_b and len(sent_a) == 3
    assert after == before and after["status"] == "picked"


def test_wrong_airport_check_reads_the_city_through_the_supplier(monkeypatch, letsfg):
    """LetsFG's segment city names reach _wrong_airports (Segment.origin_city / destination_city)."""
    baku = {**ow_offer("X", 9000, "DEL", "GYD", "2026-12-12T08:00:00")}
    baku["outbound"]["segments"][0] |= {"origin_city": "New Delhi", "destination_city": "Baku"}
    fake = letsfg(lambda m, p, b: (200, {"search_id": "S", "offers": [baku], "currency": "INR"}))
    ex = {"origin": "DEL", "destination": "GYD", "date_from": "2026-12-12", "return_from": None}
    ex |= {"origin_city": "Delhi", "destination_city": "Ganja"}

    def run():
        search = agent._search(ex)
        return search, agent._wrong_airports(ex, search, "Delhi to Ganja"), fake.take()

    (s_b, wrong_b, sent_b), (s_a, wrong_a, sent_a) = before_and_after(monkeypatch, run)
    assert sent_a == sent_b and s_a == s_b
    assert (
        wrong_a
        == wrong_b
        == [{"side": "destination", "code": "GYD", "model_city": "Ganja", "letsfg_city": "Baku"}]
    )


@pytest.mark.parametrize("status", [402, 429])
def test_search_quota_answer_same_result_and_pauses_split_fares(monkeypatch, letsfg, status):
    """A 402/429 is SupplierError(code="allowance", http_status) in the supplier; the callers
    get LetsFG's failed dict back, so fare_choice.note_search still pauses split searches."""
    fake = letsfg(lambda m, p, b: (status, {"error": "quota", "detail": "Daily searches used"}))
    ex = {"origin": "DEL", "destination": "BOM", "date_from": "2026-12-12", "return_from": None}

    def run():
        out = agent._search(ex)
        fare_choice.note_search(out)
        return out, fare_choice.allowance_low(), fake.take()

    (b, low_b, sent_b), (a, low_a, sent_a) = before_and_after(monkeypatch, run)
    assert sent_a == sent_b and a == b
    assert a["status"] == "failed" and a["allowance"] is True and a["http_status"] == status
    assert low_a is low_b is True


def test_other_search_failures_keep_their_status(monkeypatch, letsfg):
    ex = {"origin": "DEL", "destination": "BOM", "date_from": "2026-12-12", "return_from": None}
    for status, body in ((401, {"error": "bad key"}), (500, {"error": "boom"})):
        fake = letsfg(lambda m, p, b, s=status, d=body: (s, d))
        (b, sent_b), (a, sent_a) = before_and_after(monkeypatch, lambda f=fake: (agent._search(ex), f.take()))
        assert a == b and sent_a == sent_b
    assert a["status"] == "failed" and b["http_status"] == 500
    no_id = letsfg(lambda m, p, b: (200, {"offers": []}))  # no search_id: can't book from it
    (b, _), (a, _) = before_and_after(monkeypatch, lambda: (agent._search(ex), no_id.take()))
    assert a == b and a["status"] == "failed" and "http_status" not in a


def test_slack_price_check_search_same_request_same_result(monkeypatch, letsfg):
    """slack/app._search_same_route (the re-search after an expired offer or a price change)."""
    fake = letsfg(flights_by_route)
    picked = {"origin": "DEL", "destination": "BOM", "depart_date": "2026-12-12", "return_from": "2026-12-15"}

    def run():
        search = bot_app._search_same_route(picked)
        offer = search["offers"][0]
        return search, bot_app._picked_from_offer({"leg": None}, offer, search), fake.take()

    (s_b, p_b, sent_b), (s_a, p_a, sent_a) = before_and_after(monkeypatch, run)
    assert sent_a == sent_b and s_a == s_b and p_a == p_b
    assert sent_a[0][2]["return_from"] == "2026-12-15" and sent_a[0][2]["adults"] == 1


def test_planner_search_again_same_request_same_offers_for_one_adult(monkeypatch, letsfg):
    """plan/service._search_again (hold, lock and the price watch) for one traveller."""
    fake = letsfg(flights_by_route)
    priv = {"route": {"origin": "DEL", "destination": "BOM", "date_from": "2026-12-12",
                      "return_from": "2026-12-15", "passengers": 1}}  # fmt: skip
    (b, sent_b), (a, sent_a) = before_and_after(
        monkeypatch, lambda: (service._search_again(priv), fake.take())
    )
    assert sent_a == sent_b and a == b


# --- one adult's fare: the planner's search for the whole party ----------------------------

PARTY = web_offer("P1", 16968, "08:05", "10:20")  # LetsFG's price for the 2 adults searched


def test_two_adult_planner_search_prices_one_adult_and_costs_count_the_party(monkeypatch, letsfg):
    """_search_again asks LetsFG for the whole party (adults=2, as before). LetsFG's price
    covers both (Offer.fare_paise covers Offer.adults); the planner reads one adult's fare
    (compat.as_offer_dict), as its first search (adults=1) gave it, and plan/costs multiplies
    by the travellers once: no fare is counted twice."""
    fake = letsfg(lambda m, p, b: (200, {"search_id": "S2", "offers": [PARTY], "currency": "INR"}))
    priv = {"route": {"origin": "DEL", "destination": "BOM", "date_from": "2026-12-05",
                      "return_from": None, "passengers": 2}}  # fmt: skip
    fresh = service._search_again(priv)
    [(_, path, body)] = fake.take()
    assert path == "/flights/search" and body["adults"] == 2  # LetsFG gets the same request
    [o] = fresh["offers"]
    assert o["price_total"] == 8484 and o["id"] == "P1" and o["outbound"] == PARTY["outbound"]
    assert costs.flight_cost(steps.flight_view(o)["price"], 2) == 16968

    # The planner's lock re-checks the chosen flight (found by the planner's 1-adult search at
    # 8,484): the same fare now, so no "fare is now" message and the plan shows 8,484 a person.
    chosen = {**PARTY, "id": "P0", "price_total": 8484}
    state = {"flights": {"private": {"route": priv["route"], "chosen_id": "P0", "offers": [chosen]},
                         "public": {"chosen": steps.flight_view(chosen)}}}  # fmt: skip
    letsfg(lambda m, p, b: (200, {"search_id": "S3", "offers": [PARTY], "currency": "INR"}))
    assert service._recheck_fare(state, "lock") == ""
    assert state["flights"]["public"]["chosen"]["price"] == 8484
    assert state["flights"]["private"]["search_id"] == "S3"


def test_one_adult_offer_dict_is_letsfgs_own():
    from traveldesk.ops.supplier.letsfg import offer_from_raw

    one = offer_from_raw(PARTY, "S")
    assert supplier_compat.as_offer_dict(one) is PARTY  # unchanged, not a copy
    two = offer_from_raw(PARTY, "S", adults=2)
    assert supplier_compat.as_offer_dict(two) == {**PARTY, "price_total": 8484}


# --- hotels: the old planner code, as it was, for the before run ---------------------------


def old_stays(u):
    city = letsfg_rest.hotel_city(u["destination_city"])
    if not city:
        raise steps.StepError(f"LetsFG has no hotels listed for {u['destination_city']}.")
    rooms = len(letsfg_rest.room_split(u["pax"], u.get("rooms")))
    found = letsfg_rest.search_hotels(
        city, u["start_date"], u["end_date"], adults=u["pax"], rooms=rooms, near=u.get("stay_near") or None
    )
    if found.get("status") != "ok":
        raise steps.StepError(found.get("message") or "The hotel search failed.")
    rates = [{**r, "rooms": rooms} for r in old_rates(found["hotels"])]
    if not rates:
        raise steps.StepError(f"No hotel rooms found in {u['destination_city']} for these dates.")
    options = {
        str(h["hotel_code"]): old_room_options(h.get("offers") or [])
        for h in found["hotels"]
        if h.get("hotel_code") is not None
    }
    return {"city": city, "rates": rates, "rooms": options, "rooms_searched": rooms,
            "searched_at": found["searched_at"], "currency": found["currency"]}  # fmt: skip


def old_room_options(offers):
    rooms = [
        {k: o[k] for k in steps.ROOM_KEYS if o.get(k) is not None}
        for o in offers
        if isinstance(o, dict) and isinstance(o.get("price"), (int, float))
    ]
    return sorted(rooms, key=lambda r: r["price"])[: steps.MAX_ROOMS]


def old_rates(hotels):
    out = []
    for h in hotels:
        offers = [
            o
            for o in h.get("offers") or []
            if isinstance(o, dict) and isinstance(o.get("price"), (int, float))
        ]
        if not offers:
            continue
        best = min(offers, key=lambda o: (o["price"], "breakfast" not in str(o.get("board") or "").lower()))
        out.append({"hotel": {k: v for k, v in h.items() if k != "offers"}, "offer": best})
    return out


def old_choose_stay(rates, style, budget_left):
    import statistics

    pool = [r for r in rates if budget_left is None or r["offer"]["price"] <= budget_left] or (
        [] if budget_left is not None else rates
    )
    if not pool:
        return None
    price = lambda r: r["offer"]["price"]  # noqa: E731
    rating = lambda r: r["hotel"].get("guest_rating") or 0  # noqa: E731
    if style == "budget":
        return min(pool, key=price)
    if style == "upscale":
        return max(pool, key=lambda r: (r["hotel"].get("stars") or 0, rating(r), -price(r)))
    median = statistics.median_high(price(r) for r in pool)
    return max((r for r in pool if price(r) <= median), key=lambda r: (rating(r), -price(r)))


def old_stay_view(rate, u, searched_at):
    from datetime import datetime

    h, o = rate["hotel"], rate["offer"]
    bits = [h.get("address") or h.get("city"), o.get("board"),
            "Free cancellation" if o.get("refundable") else "Non-refundable"]  # fmt: skip
    return {
        "hotelId": str(h["hotel_code"]) if h.get("hotel_code") is not None else None,
        "name": h.get("name") or "Hotel",
        "sub": " · ".join(str(b) for b in bits if b),
        "price": o["price"],
        "currency": o.get("currency") or config.CURRENCY,
        "nights": steps._nights(u),
        "stars": h.get("stars"),
        "rating": h.get("guest_rating"),
        "lat": h.get("lat"),
        "lng": h.get("lon"),
        "photoUrl": (h.get("images") or [None])[0],
        "refundable": o.get("refundable"),
        "rateHeldUntil": datetime.fromtimestamp(searched_at + steps.RATE_HOLD_HOURS * 3600).isoformat(
            timespec="minutes"
        ),
    }


def old_book_stay(t):
    """plan/service._book_stay's LetsFG call and its answer, as they were."""
    state = t["state"]
    u, stay = state["understanding"], state["stay"]
    rate, city = stay["rate"], stay["found"]["city"]
    p = service.traveller_profile.load(t["user_id"]) or {}
    o, h = rate["offer"], rate["hotel"]
    title = {"m": "Mr", "f": "Ms"}.get(str(p.get("gender") or "").lower()[:1], "Mr")
    body = {
        "session_id": o["session_id"], "hotel_code": h["hotel_code"],
        "combination_id": o.get("combination_id"), "combination_id_v2": o["combination_id_v2"],
        "expected_price": o["price"], "expected_cost": o.get("expected_cost", 0),
        "currency": o.get("currency") or config.CURRENCY, "fx_rate": o.get("fx_rate"),
        "hotel_name": h.get("name"), **city, "check_in": u["start_date"], "check_out": u["end_date"],
        "adults": 1,
        "guests": [{"title": title, "first_name": p.get("given_name"), "last_name": p.get("family_name"),
                    "date_of_birth": p.get("date_of_birth")}],
        "email": p.get("email"), "phone": p.get("phone"), "room_name": o.get("room"),
        "board": o.get("board"), "refundable": o.get("refundable"),
        "free_cancellation_until": o.get("free_cancellation_until"),
        "searched_at": stay["found"]["searched_at"], "idempotency_key": f"plan-{t['id']}-stay",
    }  # fmt: skip
    r = letsfg_rest.book_hotel({k: v for k, v in body.items() if v is not None})
    if r["status"] == "started":
        return {"status": "booking", "job_id": r["job_id"], "message": "Booking the stay…"}
    if r["status"] == "blocked" and r.get("available_from"):
        return {"status": "waiting", "book_after": str(r["available_from"])[:16],
                "message": r.get("message") or "LetsFG allows the stay later."}  # fmt: skip
    if r["status"] == "price_changed":
        now = (r.get("change") or {}).get("now")
        return {"status": "needs_you",
                "message": f"The stay costs more now ({service._money(now) if now else 'a new price'}). Change the stay in the plan to book it."}  # fmt: skip
    return {"status": "failed", "message": r.get("message") or "The stay couldn't be booked."}


def old_poll(r):
    """advance_stay's answer to GET /hotels/booking/{job}, as it was."""
    if r.get("status") == "succeeded":
        return {"status": "booked", "confirmation": r.get("confirmation"),
                "message": f"Stay booked: {r.get('hotel') or ''} {r.get('room') or ''}".strip()}  # fmt: skip
    if r.get("status") in ("failed", "attention"):
        return {
            "status": "failed",
            "message": r.get("error") or "The stay couldn't be booked. Nothing was charged.",
        }
    return {}


# --- hotels ---------------------------------------------------------------------------------

GOA = json.loads((FIXTURES / "goa.json").read_text())
HOTELS = [
    {**r["hotel"], "offers": [r["offer"], {**r["offer"], "price": r["offer"]["price"] + 1500, "board": "Room only",
                                            "combination_id_v2": "dearer"}]}
    for r in GOA["rates"]
]  # fmt: skip
TIE = {"hotel_code": 42, "name": "Tie", "stars": 4, "guest_rating": 4.0,
       "offers": [{"price": 5000, "board": "Room only", "session_id": "s", "combination_id_v2": "a"},
                  {"price": 5000.0, "board": "Breakfast", "session_id": "s", "combination_id_v2": "b"},
                  {"price": "n/a", "session_id": "s", "combination_id_v2": "c"}]}  # fmt: skip


def hotel_api(method, path, body):
    if path == "/hotels/destinations":
        return 200, {"results": [{"Id": GOA["city"]["city_id"], "Name": GOA["city"]["city_name"]}]}
    assert path == "/hotels/search"
    return 200, {"hotels": [*HOTELS, TIE], "currency": "INR", "caveats": ["taxes included"]}


@pytest.mark.parametrize(
    "u",
    [
        {"destination_city": "Goa", "start_date": "2027-01-15", "end_date": "2027-01-17", "pax": 1},
        {
            "destination_city": "Goa",
            "start_date": "2027-01-15",
            "end_date": "2027-01-17",
            "pax": 4,
            "rooms": 2,
            "stay_near": "the beach",
        },  # fmt: skip
    ],
)
def test_planner_hotel_search_same_requests_same_stored_search(monkeypatch, letsfg, u):
    fake = letsfg(hotel_api)
    monkeypatch.setattr(letsfg_rest.time, "time", lambda: 1_800_000_000)
    before = old_stays(u)
    sent_b = fake.take()
    after = steps.stays(u)
    sent_a = fake.take()
    assert sent_a == sent_b and [p for _, p, _ in sent_a] == ["/hotels/destinations", "/hotels/search"]
    assert after == before
    assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)  # ints stay ints
    assert [r["offer"]["combination_id_v2"] for r in after["rates"]][-1] == "b"  # breakfast wins a tie


def test_hotel_search_failure_same_message(monkeypatch, letsfg):
    letsfg(lambda m, p, b: (200, {"results": [{"Id": 1, "Name": "Goa"}]}) if p.endswith("destinations")
           else (500, {"error": "down"}))  # fmt: skip
    u = {"destination_city": "Goa", "start_date": "2027-01-15", "end_date": "2027-01-17", "pax": 1}
    with pytest.raises(steps.StepError) as before:
        old_stays(u)
    with pytest.raises(steps.StepError) as after:
        steps.stays(u)
    assert str(after.value) == str(before.value)
    letsfg(lambda m, p, b: (200, {"results": []}))
    with pytest.raises(steps.StepError, match="no hotels listed for Goa"):
        steps.stays(u)


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_saved_hotel_searches_read_back_unchanged(path):
    """tests/fixtures/plan/hotels and the trips saved in the DB: the old stored form reads as
    (Hotel, RoomRate) and writes back key for key."""
    saved = json.loads(path.read_text())
    found = {**saved, "rooms": {}}
    for rate in saved["rates"]:
        hotel, room = hotel_store.read_rate(rate, found)
        assert hotel_store.rate_dict(hotel, room) == rate
        assert (hotel.supplier, room.supplier) == ("letsfg", "letsfg")
        assert room.total_paise == round(rate["offer"]["price"] * 100)
        assert room.raw["searched_at"] == saved["searched_at"] and room.raw["city"] == saved["city"]
    assert steps.room_options([r["offer"] for r in saved["rates"]]) == old_room_options(
        [r["offer"] for r in saved["rates"]]
    )


@pytest.mark.parametrize("style", ["any", "budget", "upscale"])
@pytest.mark.parametrize("budget", [None, 5000, 9000.5, 100])
@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_choose_stay_and_stay_view_same_as_before(path, style, budget):
    saved = json.loads(path.read_text())
    u = {"start_date": saved["check_in"], "end_date": saved["check_out"]}
    rates = saved["rates"]
    assert steps.choose_stay(rates, style, budget) is old_choose_stay(rates, style, budget)
    for rate in rates:
        assert steps.stay_view(rate, u, saved["searched_at"]) == old_stay_view(rate, u, saved["searched_at"])


def _stay_trip(monkeypatch, pax=1):
    found = {**GOA, "rooms": {}}
    u = {"destination_city": "Goa", "start_date": "2027-01-15", "end_date": "2027-01-17", "pax": pax}
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(service.policy_service, "rate", lambda *a, **k: None)
    profile = {"given_name": "Asha", "family_name": "Rao", "gender": "F", "email": "a@example.com",
               "phone": "+919800000000", "date_of_birth": "1990-01-02"}  # fmt: skip
    monkeypatch.setattr(service.traveller_profile, "load", lambda user: profile)
    return {"id": "T1", "user_id": "U1",
            "state": {"understanding": u, "stay": {"rate": GOA["rates"][1], "found": found}}}  # fmt: skip


BOOK_ANSWERS = {
    "started": (200, {"booking_job_id": "J1", "booking_id": "B1"}),
    "blocked": (409, {"error": "package_blocked", "code": "one_service_per_visit",
                      "available_from": "2027-01-14T10:30:00", "message": "One service per visit"}),
    "blocked_no_time": (409, {"code": "one_service_per_visit"}),
    "price_changed": (409, {"detail": {"error": "price_changed", "change": {"was": 4491.32, "now": 5120.5}}}),
    "failed": (400, {"error": "sold_out"}),
}  # fmt: skip


@pytest.mark.parametrize("answer", BOOK_ANSWERS)
def test_planner_stay_booking_same_request_same_state(monkeypatch, letsfg, answer):
    """plan/service._book_stay → get_hotel_supplier().book: the /hotels/book body and the stay's state."""
    t = _stay_trip(monkeypatch)
    fake = letsfg(lambda m, p, b: BOOK_ANSWERS[answer])
    before = old_book_stay(t)
    sent_b = fake.take()
    after = service._book_stay(t)
    sent_a = fake.take()
    assert sent_a == sent_b and sent_a[0][:2] == ("POST", "/hotels/book")
    assert list(sent_a[0][2]) == list(sent_b[0][2])  # same keys in the same order
    assert after == before


def test_stay_booking_rules_unchanged(monkeypatch, letsfg):
    """The multi-guest rule and DRY_RUN answer before any LetsFG call."""
    fake = letsfg(lambda m, p, b: pytest.fail("LetsFG was called"))
    group = _stay_trip(monkeypatch, pax=2)
    assert service._book_stay(group) == {
        "status": "needs_you",
        "message": "The stay needs every guest's name. Book it from LetsFG for the group.",
    }
    solo = _stay_trip(monkeypatch)
    monkeypatch.setattr(config, "DRY_RUN", True)
    assert service._book_stay(solo) == {
        "status": "dry_run",
        "message": "DRY_RUN is on: the stay would be booked now.",
    }
    assert fake.take() == []


POLL_ANSWERS = [
    (200, {"status": "succeeded", "confirmation": "C-9", "hotel": "Spazio", "room": "Courtyard"}),
    (200, {"status": "succeeded", "confirmation": "C-9"}),
    (200, {"status": "failed", "error": "Card declined"}),
    (200, {"status": "failed", "message": "not the error field"}),
    (200, {"status": "attention"}),
    (200, {"status": "in_progress"}),
    (503, {"error": "busy"}),  # transient: asked again next round
    (404, {"error": "no such job"}),  # → attention
]


@pytest.mark.parametrize("status,body", POLL_ANSWERS)
def test_stay_booking_poll_same_request_same_state(monkeypatch, letsfg, status, body):
    """advance_stay's "booking" step → get_hotel_supplier().get_booking."""
    t = _stay_trip(monkeypatch)
    t |= {"status": "planned", "run": 1}
    t["state"] |= {
        "flight_booking": 41,
        "stay_booking": {"status": "booking", "job_id": "J1", "message": "Booking the stay…"},
    }
    fake = letsfg(lambda m, p, b: (status, body))
    before = {**t["state"]["stay_booking"], **old_poll(letsfg_rest.get_hotel_booking("J1"))}
    sent_b = fake.take()
    saved = {}
    monkeypatch.setattr(service.db, "get", lambda row: {"status": "completed"})
    monkeypatch.setattr(service.store, "update", lambda tid, **kw: saved.update(kw))
    monkeypatch.setattr(service.store, "get", lambda tid: t)
    monkeypatch.setattr(service.store, "add_event", lambda *a, **k: None)
    monkeypatch.setattr(service, "_booking_view", lambda t: {})
    monkeypatch.setattr(service, "_tell_slack", lambda *a, **k: None)
    service.advance_stay(t, time.time())
    sent_a = fake.take()
    assert sent_a == sent_b and {(m, p) for m, p, _ in sent_a} == {("GET", "/hotels/booking/J1")}
    assert t["state"]["stay_booking"] == before
    assert bool(saved) == (before["status"] != "booking")
