"""Trip planner (traveldesk.plan, /api/plan): understand → flights + stays +
destination → itinerary; questions, refine, hold → watch, book → queued stay.

Claude is mocked at the SDK (the bot's own client), LetsFG and the public data
APIs at HTTP; nothing leaves the machine."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from tests.test_need_info_flow import client  # noqa: F401 — fixture
from tests.test_web import offer
from traveldesk import config
from traveldesk.agents import claude_agent as agent
from traveldesk.booking import trip as trip_mod
from traveldesk.clients import letsfg_rest, open_data
from traveldesk.plan import itinerary, service, steps, store
from traveldesk.plan import understand as und
from traveldesk.web import server
from traveldesk.web.errors import BookingError

USER = "UEMP1"
START = (date.today() + timedelta(days=10)).isoformat()
END = (date.today() + timedelta(days=12)).isoformat()


# --- fakes -------------------------------------------------------------------------


def reading(**over):
    base = {
        "origin_city": "Mumbai",
        "destination_city": "Goa",
        "start_date": START,
        "end_date": END,
        "pax": 1,
        "budget": 40000,
        "round_trip": True,
        "return_time_pref": "any",
        "flight_pref": "best",
        "stay_near": "the beach",
        "stay_style": "any",
        "activities": [],
        "facts": [
            {"key": "destination", "label": "Goa", "said": True},
            {"key": "flights", "label": "Nonstop flights", "said": False},
        ],
        "question": "",
        "options": [],
        "redo": [],
        "reply": "Planning Goa.",
    }
    return base | over


DAYS = {
    "days": [
        {
            "date": START,
            "items": [
                {
                    "time": "08:05",
                    "type": "flight",
                    "title": "Fly to Goa",
                    "sub": "IndiGo",
                    "ref": "flight_out",
                },
                {"time": "13:00", "type": "stay", "title": "Check in", "sub": "", "ref": "stay"},
                {"time": "17:00", "type": "place", "title": "Fort Aguada", "sub": "", "ref": "place:0"},
                {"time": "20:00", "type": "place", "title": "Dinner", "sub": "", "ref": "place:9"},
            ],
        }
    ],
    "tips": ["Carry cash", "Book shacks ahead", "Pack sunscreen", "a fourth tip is dropped"],
    "reply": "Here's your Goa plan.",
}


class FakeClaude:
    """The anthropic client: answers by task, records what was asked."""

    def __init__(self):
        self.readings: list[dict] = [reading()]
        self.calls: list[str] = []
        self.sent: list[tuple[str, str]] = []  # (task, what Claude was given)
        self.layouts: list[dict] = []  # itinerary answers to give, in order (none: DAYS)
        self.edits: list[dict] = []  # answers to a change of the days (none: no edits)
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        system = kw["system"]
        task = (
            "understand"
            if "turn it\ninto trip fields" in system
            else "edit"
            if "smallest list of edits" in system
            else "itinerary"
        )
        self.calls.append(task)
        self.sent.append((task, kw["messages"][0]["content"]))
        out = self.readings.pop(0) if task == "understand" and len(self.readings) > 1 else None
        if task == "itinerary" and self.layouts:  # the last one is kept for a second layout
            out = self.layouts.pop(0) if len(self.layouts) > 1 else self.layouts[0]
        if task == "edit":
            out = self.edits.pop(0) if self.edits else {"edits": [], "reply": "", "not_done": ""}
        out = out or (self.readings[0] if task == "understand" else DAYS)
        assert kw["output_config"]["format"]["type"] == "json_schema"  # structured output
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(out))],
            usage=SimpleNamespace(input_tokens=10, output_tokens=10),
            stop_reason="end_turn",
        )


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(agent, "_client", lambda: fake)
    return fake


ROUTE = {
    "origin": "BOM",
    "destination": "GOI",
    "date_from": START,
    "return_from": END,
    "passengers": 1,
    "trip": {},
}
DIRECT = offer("B", 14800, "08:05", "09:20")
CHEAPER = offer("C", 11600, "06:10", "07:25")
SLOW = offer("A", 9000, "10:00", "14:50", stops=1)


@pytest.fixture
def world(monkeypatch, claude):
    """LetsFG flights (the /book search), hotels and the destination, all faked."""
    calls = {"flights": 0, "stays": 0, "destination": 0}

    def find_offers(text, fields):
        calls["flights"] += 1
        calls["last_fields"] = fields
        return {
            "status": "ok",
            "route": ROUTE,
            "search_id": "S1",
            "offers": [DIRECT, CHEAPER, SLOW],
            "found": 3,
        }

    def stays(u):
        calls["stays"] += 1
        return {
            "city": {"city_id": 1, "city_name": "Goa"},
            "currency": "INR",
            "searched_at": int(time.time()),
            "rates": [
                {
                    "hotel": {
                        "name": "Casa",
                        "hotel_code": 7,
                        "stars": 4,
                        "guest_rating": 4.6,
                        "lat": 15.55,
                        "lon": 73.79,
                    },
                    "offer": {
                        "price": 15400,
                        "session_id": "h",
                        "combination_id_v2": "c",
                        "board": "Breakfast",
                        "refundable": True,
                    },
                },
                {
                    "hotel": {
                        "name": "Palace",
                        "hotel_code": 8,
                        "stars": 5,
                        "guest_rating": 4.9,
                        "lat": 15.5,
                        "lon": 73.8,
                    },
                    "offer": {"price": 60000, "session_id": "h", "combination_id_v2": "d"},
                },
            ],
        }

    def destination(u):
        calls["destination"] += 1
        return {
            "point": {"lat": 15.4, "lng": 73.8},
            "weather": [{"date": START, "hi": 31, "lo": 20, "code": 0}],
            "places": [{"name": "Fort Aguada", "sub": "Fort", "photoUrl": None, "lat": 15.49, "lng": 73.77}],
        }

    monkeypatch.setattr(steps.searches, "find_offers", find_offers)
    monkeypatch.setattr(steps, "stays", stays)
    monkeypatch.setattr(steps, "destination", destination)
    return calls


def wait_status(trip_id, *statuses, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        t = store.get(trip_id)
        if t["status"] in statuses:
            return t
        time.sleep(0.02)
    raise AssertionError(f"trip stayed {store.get(trip_id)['status']}")


def kinds(trip_id, run=None):
    return [e["kind"] for e in store.events(trip_id, run=run) if run is None or e["run"] == run]


# --- understand (Claude) ------------------------------------------------------------


def test_understand_asks_when_a_price_changing_field_is_missing(claude):
    claude.readings = [reading(start_date=None, end_date=None, question="")]
    u = und.understand(["Goa from Mumbai"])
    assert u["missing"] == ["dates"]
    assert u["question"] == "When do you want to travel?"


def test_understand_fills_a_missing_end_and_drops_past_dates(claude):
    claude.readings = [reading(end_date=None)]
    u = und.understand(["Goa"])
    assert u["end_date"] == (date.fromisoformat(START) + timedelta(days=2)).isoformat()
    claude.readings = [reading(start_date="2001-01-01", end_date="2001-01-03")]
    assert und.understand(["Goa"])["missing"] == ["dates"]


def test_only_the_affected_steps_rerun():
    a = reading()
    assert und.changed_steps(a, reading(flight_pref="cheapest")) == {"flights"}
    assert und.changed_steps(a, reading(stay_near="Candolim")) == {"stays"}
    assert und.changed_steps(a, reading(activities=["spa"])) == set()
    assert und.changed_steps(a, reading(redo=["flights"])) == {"flights"}
    assert und.changed_steps(a, reading(destination_city="Kochi")) == {"flights", "stays", "destination"}


# --- choosing ---------------------------------------------------------------------------


def test_flight_choice_follows_the_preference():
    offers = [DIRECT, CHEAPER, SLOW]
    assert steps.choose_flights(offers, None, "cheapest")[0] is SLOW
    best, alts = steps.choose_flights(offers, None, "nonstop")
    assert best is CHEAPER and len(alts) == 2
    split = {"id": "split-x", "outbound": CHEAPER, "return": CHEAPER}
    assert steps.choose_flights(offers, split, "best")[0] is split


def test_stay_fits_what_the_budget_leaves():
    rates = [
        {"hotel": {"stars": 3, "guest_rating": 4.0}, "offer": {"price": 8000}},
        {"hotel": {"stars": 4, "guest_rating": 4.7}, "offer": {"price": 15000}},
        {"hotel": {"stars": 5, "guest_rating": 4.9}, "offer": {"price": 50000}},
    ]
    assert steps.choose_stay(rates, "any", 20000)["offer"]["price"] == 15000
    assert steps.choose_stay(rates, "budget", None)["offer"]["price"] == 8000
    assert steps.choose_stay(rates, "upscale", None)["offer"]["price"] == 50000
    assert steps.choose_stay(rates, "any", 5000) is None


def test_itinerary_pins_come_from_data_never_from_claude(claude):
    flights = {"chosen": steps.flight_view(DIRECT), "alternatives": []}
    stay = {"name": "Casa", "sub": "", "lat": 15.55, "lng": 73.79}
    places = [{"name": "Fort Aguada", "sub": "", "lat": 15.49, "lng": 73.77}]
    laid = itinerary.build(reading(), flights, stay, places, [], "")
    items = laid["days"][0]["items"]
    assert (items[1]["lat"], items[2]["lat"]) == (15.55, 15.49)
    assert items[3]["lat"] is None  # "place:9" isn't a place it was given
    assert items[0]["lat"] is not None  # the outbound flight lands at BOM's... airport data
    assert laid["tips"] == ["Carry cash", "Book shacks ahead", "Pack sunscreen"]
    assert itinerary.mark_in_plan(places, laid["days"])[0]["inPlan"] is True


# --- the pipeline -------------------------------------------------------------------------


def test_plan_streams_each_step_then_the_plan(world):
    trip_id = service.start(USER, "3 days in Goa from Mumbai under 40k")["tripId"]
    t = wait_status(trip_id, store.PLANNED)
    ks = kinds(trip_id)
    assert ks[0] == "understood" and ks[-1] == "plan"
    assert {"flights", "stays", "destination"} <= set(ks)
    plan = t["plan"]
    assert plan["trip"] == {"from": "Mumbai", "to": "Goa", "start": START, "end": END, "pax": 1, "nights": 2}
    assert plan["flights"]["chosen"]["id"] == "C"  # best value: the cheapest of the quick nonstops
    assert len(plan["flights"]["alternatives"]) == 2
    assert plan["stay"]["name"] == "Casa"  # the Palace is over what the budget leaves
    lines = {ln["item"]: ln for ln in plan["costs"]["lines"]}
    assert (lines["Flights"]["total"], lines["Stay"]["total"]) == (11600, 15400)
    assert lines["Food"]["estimate"] and "numbeo.com" in lines["Food"]["source"]
    assert plan["total"] == plan["costs"]["total"] == sum(ln["total"] for ln in lines.values())
    assert plan["facts"][1] == {"key": "flights", "label": "Nonstop flights", "said": False}
    assert world["last_fields"]["return_date"] == END  # round trip by default


def test_a_package_start_reads_the_travellers_words_first_and_theirs_win(world, claude):
    """POST /api/plan {package_slug}: the package's request follows the traveller's words,
    and its settings fill only what they left open (traveldesk/packages.py)."""
    claude.readings = [reading(stay_style="budget", facts=[{"key": "stay", "label": "Budget", "said": True}])]
    pkg = {"slug": "goa-beach", "title": "Goa beach break", "request": "3 days in Goa, near the beach",
           "settings": {"stay_style": "upscale", "pace": "relaxed", "food": "vegetarian"}}  # fmt: skip
    trip_id = service.start(USER, "From Mumbai, a budget hotel", package=pkg)["tripId"]
    t = wait_status(trip_id, store.PLANNED)
    [(task, sent)] = [c for c in claude.sent if c[0] == "understand"]
    assert sent.index("From Mumbai, a budget hotel") < sent.index("3 days in Goa, near the beach")
    assert "upscale" not in sent and "vegetarian" not in sent  # settings aren't stuffed into the text
    u = t["state"]["understanding"]
    assert u["stay_style"] == "budget"  # the traveller's words win
    assert (u["pace"], u["diet"]) == ("relaxed", "vegetarian")  # the package fills the rest
    assert t["state"]["package"]["slug"] == "goa-beach"
    # with no words of their own the package alone starts the trip
    claude.readings = [reading()]
    trip_id = service.start(USER, "", package=pkg)["tripId"]
    assert wait_status(trip_id, store.PLANNED)["state"]["understanding"]["stay_style"] == "upscale"
    with pytest.raises(BookingError):
        service.start(USER, "")


def test_question_pauses_and_the_answer_resumes(world, claude):
    claude.readings = [reading(start_date=None, end_date=None), reading()]
    trip_id = service.start(USER, "Goa from Mumbai")["tripId"]
    t = wait_status(trip_id, store.QUESTION)
    assert t["plan"]["question"]["text"] == "When do you want to travel?"
    assert world["flights"] == 0  # nothing searched before the dates are known
    service.answer(trip_id, USER, "next weekend")
    t = wait_status(trip_id, store.PLANNED)
    assert world["flights"] == 1 and t["plan"]["question"] is None
    assert t["state"]["conversation"] == ["Goa from Mumbai", "next weekend"]


def test_cheaper_flight_searches_flights_only(world, claude):
    trip_id = service.start(USER, "Goa")["tripId"]
    wait_status(trip_id, store.PLANNED)
    claude.readings = [reading(flight_pref="cheapest", redo=["flights"], reply="Cheaper flights.")]
    service.refine(trip_id, USER, "Cheaper flight")
    t = wait_status(trip_id, store.PLANNED, timeout=5)
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    assert world == world | {"flights": 2, "stays": 1, "destination": 1}
    assert t["plan"]["flights"]["chosen"]["id"] == "A"
    assert t["plan"]["stay"]["name"] == "Casa"  # kept
    run2 = kinds(trip_id, run=2)
    assert "destination" not in run2 and run2[-1] == "plan"


def test_a_failed_step_still_sends_the_rest(world, monkeypatch):
    def broken(u):
        raise steps.StepError("LetsFG has no hotels listed for Goa.")

    monkeypatch.setattr(steps, "stays", broken)
    trip_id = service.start(USER, "Goa")["tripId"]
    t = wait_status(trip_id, store.PLANNED)
    assert t["plan"]["stay"] is None and t["plan"]["flights"]["chosen"]
    assert {"step": "stays", "message": "LetsFG has no hotels listed for Goa."} in t["plan"]["errors"]
    assert next(e for e in store.events(trip_id) if e["kind"] == "stays")["data"]["error"]


# --- hold, watch, book -----------------------------------------------------------------


def planned(world):
    trip_id = service.start(USER, "Goa")["tripId"]
    wait_status(trip_id, store.PLANNED)
    return trip_id


def test_hold_rechecks_the_fare_and_watch_suggests_a_cheaper_one(world, monkeypatch, client):
    trip_id = planned(world)
    fresh = dict(CHEAPER, id="C2")  # the same flights, a new search's offer id
    monkeypatch.setattr(
        letsfg_rest, "search_flights", lambda *a, **k: {"status": "ok", "search_id": "S2", "offers": [fresh]}
    )
    out = service.hold(trip_id, USER)
    assert out["watching"] and out["heldUntil"]  # the stay's 6-hour rate hold
    t = store.get(trip_id)
    assert t["state"]["flights"]["private"]["search_id"] == "S2"
    assert t["plan"]["flights"]["chosen"]["id"] == "C2"

    cheaper = dict(CHEAPER, id="C3", price_total=10000)
    monkeypatch.setattr(
        letsfg_rest,
        "search_flights",
        lambda *a, **k: {"status": "ok", "search_id": "S3", "offers": [cheaper, SLOW]},
    )
    monkeypatch.setattr(config, "PLAN_WATCH_HOURS", 0)
    service.watch_once(client)
    t = store.get(trip_id)
    assert t["plan"]["priceDrop"] == {"flightId": "C3", "price": 10000, "was": 11600}
    assert "price_drop" in kinds(trip_id)
    assert t["plan"]["flights"]["chosen"]["id"] == "C2"  # never switched without the traveller

    service.choose_flight(trip_id, USER, "C3")
    t = wait_status(trip_id, store.PLANNED)
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    assert t["plan"]["flights"]["chosen"]["id"] == "C3" and t["plan"]["priceDrop"] is None
    assert t["state"]["flights"]["private"]["search_id"] == "S3"


def test_hold_refuses_a_fare_no_longer_on_sale(world, monkeypatch):
    trip_id = planned(world)
    monkeypatch.setattr(
        letsfg_rest, "search_flights", lambda *a, **k: {"status": "ok", "search_id": "S2", "offers": [SLOW]}
    )
    with pytest.raises(BookingError) as e:
        service.hold(trip_id, USER)
    assert e.value.status == 409


def test_book_flight_now_and_the_stay_after_the_24_hour_gap(world, monkeypatch):
    trip_id = planned(world)
    seen = {}

    def confirm_and_book(search, offer_id, user, details):
        seen.update(offer=offer_id, search_id=search.search_id, route=search.route)
        return 41

    monkeypatch.setattr(service.web_booking, "confirm_and_book", confirm_and_book)
    flight_status = {"status": "awaiting_payment"}
    monkeypatch.setattr(service.db, "get", lambda row_id: flight_status)
    monkeypatch.setattr(
        service.web_booking,
        "booking_status",
        lambda row_id, user: {"status": flight_status["status"], "message": "…", "pnr": None},
    )
    with pytest.raises(BookingError) as e:
        service.book(trip_id, USER)  # the cart comes from a locked plan
    assert e.value.status == 409 and "Lock" in e.value.message
    fresh = dict(CHEAPER, id="C")
    monkeypatch.setattr(
        letsfg_rest, "search_flights", lambda *a, **k: {"status": "ok", "search_id": "S1", "offers": [fresh]}
    )
    service.lock(trip_id, USER)
    out = service.book(trip_id, USER)
    assert seen == {"offer": "C", "search_id": "S1", "route": ROUTE}
    assert out["booking"]["stay"]["status"] == "queued"
    with pytest.raises(BookingError):
        service.book(trip_id, USER)  # already being booked

    monkeypatch.setattr(config, "DRY_RUN", False)
    now = time.time()
    service.advance_stay(store.get(trip_id), now)
    assert store.get(trip_id)["state"]["stay_booking"]["status"] == "queued"  # no ticket yet
    flight_status["status"] = "completed"
    service.advance_stay(store.get(trip_id), now)
    sb = store.get(trip_id)["state"]["stay_booking"]
    assert sb["status"] == "waiting"

    booked = {}
    monkeypatch.setattr(
        letsfg_rest, "book_hotel", lambda body: booked.update(body) or {"status": "started", "job_id": "J1"}
    )
    service.advance_stay(store.get(trip_id), now + 25 * 3600)
    assert booked["idempotency_key"] == f"plan-{trip_id}-stay" and booked["expected_price"] == 15400
    assert booked["guests"][0]["first_name"] == "Test"
    monkeypatch.setattr(
        letsfg_rest,
        "get_hotel_booking",
        lambda job: {"status": "succeeded", "confirmation": "C-9", "hotel": "Casa"},
    )
    service.advance_stay(store.get(trip_id), now + 26 * 3600)
    t = store.get(trip_id)
    assert t["state"]["stay_booking"]["confirmation"] == "C-9"
    assert t["status"] == store.BOOKED


def test_only_the_owner_changes_a_trip(world):
    trip_id = planned(world)
    with pytest.raises(BookingError) as e:
        service.refine(trip_id, "USOMEONE", "cheaper")
    assert e.value.status == 403
    assert service.view(trip_id, "USOMEONE")["booking"] is None  # a shared link reads the plan only


# --- LetsFG hotels and the public data APIs (HTTP mocked) --------------------------------


def mock_http(monkeypatch, module, attr, handler):
    monkeypatch.setattr(
        module, attr, httpx.Client(transport=httpx.MockTransport(handler), base_url="https://x")
    )


def test_hotel_search_and_the_24_hour_rule(monkeypatch):
    sent = []

    def handler(req):
        sent.append((req.url.path, json.loads(req.content or b"{}")))
        if req.url.path.endswith("/hotels/destinations"):
            return httpx.Response(200, json={"results": [{"Id": 5, "Name": "Goa, India"}]})
        if req.url.path.endswith("/hotels/search"):
            return httpx.Response(
                200, json={"hotels": [{"name": "Casa", "offers": [{"price": 9}]}], "currency": "INR"}
            )
        return httpx.Response(
            409,
            json={
                "error": "package_blocked",
                "code": "one_service_per_visit",
                "available_from": "2027-01-17T10:00",
            },
        )

    mock_http(monkeypatch, letsfg_rest, "_http_singleton", handler)
    city = letsfg_rest.hotel_city("Goa")
    assert city == {"city_id": 5, "city_name": "Goa, India"}
    found = letsfg_rest.search_hotels(city, START, END, adults=2, near="the beach")
    assert found["status"] == "ok" and found["hotels"][0]["name"] == "Casa"
    body = sent[1][1]
    assert body["currency"] == config.CURRENCY and body["near"] == "the beach" and body["adults"] == 2
    r = letsfg_rest.book_hotel({"x": 1})
    assert r == {"status": "blocked", "available_from": "2027-01-17T10:00", "message": ""}


def test_weather_and_places_from_open_data(monkeypatch):
    def handler(req):
        if "forecast" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "daily": {
                        "time": [START],
                        "temperature_2m_max": [31.4],
                        "temperature_2m_min": [20.2],
                        "weather_code": [61],
                    }
                },
            )
        if "geocoding" in str(req.url) or req.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "results": [{"name": "Goa", "latitude": 15.4, "longitude": 73.8, "country_code": "IN"}]
                },
            )
        return httpx.Response(
            200,
            json={
                "query": {
                    "pages": [
                        {
                            "title": "Saligao",
                            "description": "village in Goa",
                            "coordinates": [{"lat": 1, "lon": 2}],
                        },
                        {
                            "title": "Fort Aguada",
                            "description": "fort",
                            "coordinates": [{"lat": 15.49, "lon": 73.77}],
                            "pageviews": {"a": 10},
                            "thumbnail": {"source": "https://img/f.jpg"},
                        },
                        {
                            "title": "Calangute",
                            "description": "beach",
                            "coordinates": [{"lat": 15.5, "lon": 73.7}],
                            "pageviews": {"a": 50},
                        },
                    ]
                }
            },
        )

    mock_http(monkeypatch, open_data, "_http_singleton", handler)
    assert open_data.geocode("Goa", near=(15.5, 73.83))["lat"] == 15.4  # the match near the expected point
    assert open_data.forecast(15.4, 73.8, START, END) == [{"date": START, "hi": 31, "lo": 20, "code": 61}]
    places = open_data.places(15.4, 73.8)
    assert [p["name"] for p in places] == ["Calangute", "Fort Aguada"]  # most read first, no villages
    assert places[1]["photoUrl"] == "https://img/f.jpg"
    far = (date.today() + timedelta(days=40)).isoformat()
    assert open_data.forecast(15.4, 73.8, far, far) == []  # past Open-Meteo's 16 days: nothing made up


# --- HTTP + SSE ----------------------------------------------------------------------------


@pytest.fixture
def api(client):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.Api(slack_client=client)))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


def test_http_start_then_stream_until_the_plan(api, world):
    status, out = post(f"{api}/api/plan", {"user": USER, "text": "3 days in Goa from Mumbai"})
    assert status == 202 and out["tripId"]
    with urllib.request.urlopen(f"{api}/api/plan/{out['tripId']}/stream?user={USER}", timeout=10) as r:
        assert r.headers["Content-Type"].startswith("text/event-stream")
        body = r.read().decode()
    events = [line.split(": ", 1)[1] for line in body.splitlines() if line.startswith("event: ")]
    assert events[0] == "understood" and events[-1] == "plan"
    plan = json.loads(body.strip().rsplit("data: ", 1)[1])
    assert plan["tripId"] == out["tripId"] and plan["flights"]["chosen"]["id"] == "C"
    with urllib.request.urlopen(f"{api}/api/plan/{out['tripId']}?user={USER}", timeout=5) as r:
        assert json.loads(r.read())["status"] == "planned"
    # resuming after the last event: nothing new, the stream ends at once
    last = [line for line in body.splitlines() if line.startswith("id: ")][-1].split(": ")[1]
    with urllib.request.urlopen(
        f"{api}/api/plan/{out['tripId']}/stream?user={USER}&after={last}", timeout=5
    ) as r:
        assert "event:" not in r.read().decode()


def test_http_errors_are_json(api):
    try:
        post(f"{api}/api/plan/nope/answer", {"user": USER, "answer": "x"})
    except urllib.error.HTTPError as e:
        assert e.code == 404 and json.loads(e.read())["error"] == "Trip not found."
    else:
        raise AssertionError("expected 404")


def test_slack_plan_command_posts_the_outcome_in_the_thread(world, client):
    from traveldesk.slack import plan as slack_plan

    slack_plan.start(client, USER, "3 days in Goa from Mumbai", "D1")
    t = None
    end = time.time() + 5
    while time.time() < end and client.chat_postMessage.call_count < 2:
        time.sleep(0.02)
    texts = [c.kwargs["text"] for c in client.chat_postMessage.call_args_list]
    assert texts[0].startswith(":world_map: Planning")
    assert "Mumbai → Goa" in texts[1] and "Flights ₹11,600 · Stay ₹15,400 · Local transport ~₹" in texts[1]
    assert "Total ₹" in texts[1] and "budget ₹40,000" in texts[1]
    t = store.by_slack_thread(USER, "D1", "5.0")
    assert t and t["source"] == "slack"
    assert slack_plan.reply_in_thread(client, USER, "D1", "5.0", "cheaper flight") is True
    assert slack_plan.reply_in_thread(client, USER, "D1", "9.9", "hi") is False
    wait_status(t["id"], store.PLANNED)


def test_today_is_the_bot_calendar():
    assert trip_mod.today() <= date.fromisoformat(START)


# --- the destination's weather point: never another town that shares the name -------------

# What Open-Meteo's place search really answered for these names (3 Dec 2026).
_GOA_WORLD = [
    {
        "name": "Genoa",
        "latitude": 44.40478,
        "longitude": 8.94439,
        "country_code": "IT",
        "population": 580097,
        "feature_code": "PPLA",
    },
    {
        "name": "Goa",
        "latitude": 13.6978,
        "longitude": 123.4892,
        "country_code": "PH",
        "population": 20936,
        "feature_code": "PPLA3",
    },
    {"name": "Goá", "latitude": 43.26667, "longitude": -7.51667, "country_code": "ES", "feature_code": "PPL"},
]
_GOA_INDIA = [
    {"name": "Goa", "latitude": 24.60243, "longitude": 72.72583, "country_code": "IN", "feature_code": "PPL"},
    {"name": "Goā", "latitude": 32.44883, "longitude": 76.53989, "country_code": "IN", "feature_code": "PPL"},
]
_MANALI = [
    {
        "name": "Manali",
        "latitude": 13.16667,
        "longitude": 80.26667,
        "country_code": "IN",
        "population": 35248,
        "feature_code": "PPL",
    },
    {
        "name": "Manali",
        "latitude": 32.2574,
        "longitude": 77.17481,
        "country_code": "IN",
        "population": 8096,
        "feature_code": "PPL",
    },
]
_DUBAI = [
    {
        "name": "Dubai",
        "latitude": 27.0843,
        "longitude": 82.93179,
        "country_code": "IN",
        "population": 2139,
        "feature_code": "PPL",
    },
    {
        "name": "Dubai",
        "latitude": 25.07725,
        "longitude": 55.30927,
        "country_code": "AE",
        "population": 1137347,
        "feature_code": "PPLA",
    },
]


def _places_search(monkeypatch, world, india=None):
    def handler(req):
        india_only = req.url.params.get("countryCode") == "IN"
        return httpx.Response(200, json={"results": (india if india_only else world) or []})

    mock_http(monkeypatch, open_data, "_http_singleton", handler)


def test_goa_is_never_genoa(monkeypatch):
    _places_search(monkeypatch, _GOA_WORLD, _GOA_INDIA)
    # No match near the planner's point for Goa: its point is used, not Genoa or a Rajasthan village.
    p = open_data.geocode("Goa", near=(15.5, 73.83), country="IN")
    assert (p["lat"], p["lng"]) == (15.5, 73.83)
    # With no point to check against, a name that only matches other places gives no weather.
    assert open_data.geocode("Goa") is None


def test_the_match_near_the_expected_point_wins_over_a_bigger_one_elsewhere(monkeypatch):
    _places_search(monkeypatch, _MANALI, _MANALI)
    assert (
        open_data.geocode("Manali", near=(32.24, 77.19), country="IN")["lat"] == 32.2574
    )  # Himachal, not Tamil Nadu
    _places_search(monkeypatch, _DUBAI)
    assert (
        open_data.geocode("Dubai", near=(25.2, 55.27), country="AE")["lat"] == 25.07725
    )  # UAE, not Uttar Pradesh


def test_the_planner_hands_its_point_to_the_weather(monkeypatch):
    seen = {}

    def geocode(city, near=None, country=None):
        seen.update(city=city, near=near, country=country)
        return None

    monkeypatch.setattr(open_data, "geocode", geocode)
    u = {
        "destination_city": "Goa",
        "destination_lat": 15.5,
        "destination_lng": 73.83,
        "destination_country": "IN",
    }
    with pytest.raises(steps.StepError):
        steps.destination(u)
    assert seen == {"city": "Goa", "near": (15.5, 73.83), "country": "IN"}


def test_a_point_or_country_that_makes_no_sense_is_dropped():
    out = und._checked(
        {
            "destination_city": "Goa",
            "destination_lat": 915.0,
            "destination_lng": 73.8,
            "destination_country": "India",
        }
    )
    assert (
        out["destination_lat"] is None and out["destination_lng"] is None and out["destination_country"] == ""
    )


def test_understand_only_reads_the_request_without_planning(api, monkeypatch):
    calls = []

    def fake(conversation, previous=None):
        calls.append(conversation)
        return und._checked(
            reading(
                purpose="",
                companions="",
                facts=[
                    {"key": "destination", "label": "Goa", "said": True},
                    {"key": "origin", "label": "From Mumbai", "said": True},
                    {"key": "pax", "label": "1 person", "said": False},
                ],
            )
        )

    monkeypatch.setattr(und, "understand", fake)
    before = len(store.list_for(USER)) if hasattr(store, "list_for") else None
    status, out = post(f"{api}/api/plan/understand", {"user": USER, "text": "Goa from Mumbai next weekend"})
    assert status == 200
    assert calls == [["Goa from Mumbai next weekend"]]
    assert out["heard"]["destination_city"] == "Goa" and out["heard"]["origin_city"] == "Mumbai"
    assert out["said"] == ["destination", "origin"]  # pax was assumed: the page asks it
    if before is not None:
        assert len(store.list_for(USER)) == before  # no trip was started


# --- changing the plan by chat or voice -------------------------------------------------


def itinerary_input(claude, n=-1) -> dict:
    return json.loads([text for task, text in claude.sent if task == "itinerary"][n])


def edit_input(claude) -> dict:
    return json.loads([text for task, text in claude.sent if task == "edit"][-1])


def edit_op(op="set", day=1, item=1, to_day=0, time="", minutes=0, kind="meal", title="", sub="", ref=""):
    return {"op": op, "day": day, "item": item, "to_day": to_day, "time": time, "minutes": minutes,
            "kind": kind, "title": title, "sub": sub, "ref": ref}  # fmt: skip


def test_a_change_to_the_days_edits_only_that_item(world, claude):
    trip_id = planned(world)
    before = store.get(trip_id)["plan"]["days"]
    claude.readings = [reading(layout_requests=["Dinner at 20:30 on day 1"], reply="Moving dinner.")]
    claude.edits = [
        {
            "edits": [edit_op(item=4, time="20:30", minutes=90, title="Dinner")],
            "reply": "Dinner moved to 20:30.",
            "not_done": "",
        }
    ]
    service.refine(trip_id, USER, "move dinner to 8:30")
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    sent = edit_input(claude)
    assert sent["change"] == "move dinner to 8:30"  # the traveller's own words
    assert sent["plan"][0]["items"][3] | {"item": 4} == sent["plan"][0]["items"][3]
    assert sent["plan"][0]["items"][3]["title"] == "Dinner"
    after = t["plan"]["days"]
    assert after[0]["items"][3]["time"] == "20:30"
    assert after[0]["items"][:3] == before[0]["items"][:3]  # nothing else moved
    assert t["plan"]["reply"] == "Dinner moved to 20:30."
    assert "itinerary" not in claude.calls[-2:]  # no new layout
    assert world["flights"] == 1 and world["stays"] == 1  # nothing searched again


def test_a_change_the_model_cant_place_leaves_the_days_as_they_were(world, claude):
    trip_id = planned(world)
    before = store.get(trip_id)["plan"]["days"]
    service.refine(trip_id, USER, "something odd")
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    assert t["plan"]["days"] == before
    assert "couldn't tell what to change" in t["plan"]["notDone"]


def test_a_new_flight_still_lays_the_days_out_again_from_the_plan_they_saw(world, claude):
    trip_id = planned(world)
    claude.readings = [reading(flight_pref="cheapest", redo=["flights"])]
    service.refine(trip_id, USER, "cheaper flight")
    time.sleep(0.05)
    wait_status(trip_id, store.PLANNED)
    sent = itinerary_input(claude)
    assert sent["change"]["said"] == "cheaper flight"
    assert sent["change"]["previous_days"][0]["items"][-1]["title"] == "Dinner"


def test_earlier_layout_requests_survive_a_later_change(world, claude):
    trip_id = planned(world)
    claude.readings = [reading(layout_requests=["Drop Fort Aguada"])]
    service.refine(trip_id, USER, "drop Fort Aguada")
    time.sleep(0.05)
    wait_status(trip_id, store.PLANNED)
    # A cheaper flight: the reading keeps the earlier request, the itinerary still gets it.
    claude.readings = [
        reading(layout_requests=["Drop Fort Aguada"], flight_pref="cheapest", redo=["flights"])
    ]
    service.refine(trip_id, USER, "cheaper flight")
    time.sleep(0.05)
    wait_status(trip_id, store.PLANNED)
    assert itinerary_input(claude)["traveller_requests"] == ["Drop Fort Aguada"]
    understood = [text for task, text in claude.sent if task == "understand"][-1]
    assert "Drop Fort Aguada" in understood  # the earlier reading is given back to keep


def test_what_a_change_couldnt_do_is_said_not_hidden(world, claude):
    trip_id = planned(world)
    claude.edits = [{"edits": [], "reply": "", "not_done": "Dudhsagar Falls isn't in the places found."}]
    service.refine(trip_id, USER, "add Dudhsagar falls on day 1")
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    assert t["plan"]["notDone"] == "Dudhsagar Falls isn't in the places found."
    assert t["plan"]["headsUp"][0] == "Not changed: Dudhsagar Falls isn't in the places found."


def test_a_new_plan_gets_no_change_block(world, claude):
    planned(world)
    assert "change" not in itinerary_input(claude)


# --- lock, cart, checkout ----------------------------------------------------------------


def fresh_search(monkeypatch, *offers):
    monkeypatch.setattr(
        letsfg_rest,
        "search_flights",
        lambda *a, **k: {"status": "ok", "search_id": "S2", "offers": list(offers)},
    )


def test_lock_rechecks_the_fare_and_turns_the_plan_into_a_cart(world, monkeypatch):
    trip_id = planned(world)
    fresh_search(monkeypatch, dict(CHEAPER, id="C2", price_total=11900))
    out = service.lock(trip_id, USER)
    plan = out["plan"]
    assert plan["status"] == store.LOCKED and "₹11,900 (was ₹11,600)" in out["message"]
    cart = plan["cart"]
    assert [(i["id"], i["price"], i["included"]) for i in cart["items"]] == [
        ("flight", 11900, True),
        ("stay", 15400, True),
    ]
    assert cart["total"] == 27300
    assert cart["items"][0]["title"] == "Mumbai → Goa · IndiGo · Nonstop"
    assert store.get(trip_id)["state"]["flights"]["private"]["search_id"] == "S2"  # checkout books this
    assert "locked" in kinds(trip_id)
    assert service.lock(trip_id, USER)["message"] == "This plan is already locked."


def test_a_locked_plan_refuses_changes_until_unlocked(world, monkeypatch, claude):
    trip_id = planned(world)
    fresh_search(monkeypatch, dict(CHEAPER, id="C"))
    service.lock(trip_id, USER)
    for change in (
        lambda: service.refine(trip_id, USER, "move dinner to 8:30"),
        lambda: service.choose_flight(trip_id, USER, "B"),
    ):
        with pytest.raises(BookingError) as e:
            change()
        assert e.value.status == 409 and "Unlock" in e.value.message
    out = service.unlock(trip_id, USER)
    assert out["plan"]["status"] == store.PLANNED and out["plan"]["cart"] is None
    claude.readings = [reading(layout_requests=["Dinner at 20:30"])]
    service.refine(trip_id, USER, "move dinner to 8:30")
    time.sleep(0.05)
    assert wait_status(trip_id, store.PLANNED)["plan"]["layoutRequests"] == ["Dinner at 20:30"]


def test_the_stay_can_be_left_out_of_the_cart_and_is_then_not_booked(world, monkeypatch):
    trip_id = planned(world)
    fresh_search(monkeypatch, dict(CHEAPER, id="C"))
    service.lock(trip_id, USER)
    with pytest.raises(BookingError) as e:
        service.cart_item(trip_id, USER, "flight", False)
    assert e.value.status == 409
    out = service.cart_item(trip_id, USER, "stay", False)
    assert out["plan"]["cart"]["total"] == 11600
    monkeypatch.setattr(service.web_booking, "confirm_and_book", lambda *a: 41)
    monkeypatch.setattr(
        service.web_booking, "booking_status", lambda row_id, user: {"status": "picked", "message": "…"}
    )
    booked = service.book(trip_id, USER)
    assert booked["booking"]["stay"] is None  # nothing queued for the stay
    assert store.get(trip_id)["status"] == store.BOOKING
    with pytest.raises(BookingError):
        service.unlock(trip_id, USER)  # being booked


def test_lock_unlock_cart_over_http(world, monkeypatch, client):
    trip_id = planned(world)
    fresh_search(monkeypatch, dict(CHEAPER, id="C"))
    from traveldesk.web import plan_api

    m = plan_api._ACTION.match(f"/api/plan/{trip_id}/lock")
    status, body = plan_api.action(m, {"user": USER})
    assert status == 200 and body["plan"]["cart"]["total"] == 27000
    m = plan_api._ACTION.match(f"/api/plan/{trip_id}/cart")
    status, body = plan_api.action(m, {"user": USER, "item": "stay", "included": False})
    assert body["plan"]["cart"]["total"] == 11600
    m = plan_api._ACTION.match(f"/api/plan/{trip_id}/unlock")
    status, body = plan_api.action(m, {"user": USER})
    assert body["plan"]["status"] == "planned"


# --- edits applied to the days ------------------------------------------------------------

D = [
    {"date": "d1", "backup": "", "items": [
        {"time": "08:05", "type": "flight", "kind": "flight", "minutes": 75, "title": "Fly", "sub": "", "lat": 1, "lng": 1},
        {"time": "13:00", "type": "stay", "kind": "stay", "minutes": 20, "title": "Check in", "sub": "", "lat": 2, "lng": 2},
        {"time": "20:00", "type": "place", "kind": "meal", "minutes": 60, "title": "Dinner", "sub": "", "lat": None, "lng": None},
    ]},
    {"date": "d2", "backup": "rest", "items": [
        {"time": "09:00", "type": "place", "kind": "sight", "minutes": 90, "title": "Fort Aguada", "sub": "", "lat": 3, "lng": 3},
        {"time": "20:00", "type": "place", "kind": "meal", "minutes": 60, "title": "Dinner", "sub": "", "lat": None, "lng": None},
    ]},
    {"date": "d3", "backup": "", "items": [
        {"time": "10:00", "type": "place", "kind": "free", "minutes": 60, "title": "Free time", "sub": "", "lat": None, "lng": None},
    ]},
]  # fmt: skip
PLACES = [
    {"name": "Fort Aguada", "sub": "", "lat": 3, "lng": 3},
    {"name": "Basilica", "sub": "", "lat": 4, "lng": 4},
]


def test_edits_change_only_what_they_name():
    out, skipped = itinerary.apply_edits(
        D,
        [edit_op(day=1, item=3, time="18:30", minutes=60, title="Dinner"),
         edit_op(day=2, item=2, time="18:30", minutes=60, title="Dinner")],  # fmt: skip
        None, None, PLACES,
    )  # fmt: skip
    assert [i["time"] for i in out[0]["items"]] == ["08:05", "13:00", "18:30"]
    assert out[1]["items"][0] == D[1]["items"][0] and out[2] == D[2]
    assert D[0]["items"][2]["time"] == "20:00"  # the input isn't changed
    assert skipped == ""


def test_flights_are_never_edited_and_travel_days_never_swapped():
    out, skipped = itinerary.apply_edits(
        D,
        [edit_op(day=1, item=1, time="12:00"), edit_op(op="swap_days", day=1, to_day=2)],
        None,
        None,
        PLACES,
    )
    assert out == D
    assert "Flight times come from the ticket" in skipped and "can't be swapped" in skipped


def test_remove_add_move_and_swap():
    out, _ = itinerary.apply_edits(
        D,
        [
            edit_op(op="remove", day=2, item=1),
            edit_op(op="add", day=2, item=0, time="10:00", minutes=60, kind="sight", title="Basilica", ref="place:1"),
            edit_op(day=2, item=2, to_day=3, time="19:00", minutes=60, title="Dinner"),
            edit_op(op="add", day=3, item=0, time="nonsense", title="Bad"),
            edit_op(op="add", day=9, item=0, time="10:00", title="Bad"),
            edit_op(op="swap_days", day=2, to_day=3),
        ],
        None, None, PLACES,
    )  # fmt: skip
    assert [i["title"] for i in out[1]["items"]] == ["Free time", "Dinner"]  # day 3's, swapped in
    assert out[1]["items"][1]["time"] == "19:00"
    assert [i["title"] for i in out[2]["items"]] == ["Basilica"]
    assert (out[2]["items"][0]["lat"], out[2]["items"][0]["lng"]) == (4, 4)  # pinned from the place
    assert (out[1]["backup"], out[2]["backup"]) == ("", "rest")
    assert out[0] == D[0]


def test_a_change_to_the_days_after_a_failed_flight_search_still_only_edits(world, claude):
    """The 7 Dec bug: the flights failed at planning (LetsFG: payment method
    required), so "change spa session to 14:20" searched everything again and laid
    out every day anew, losing the rest of day 1."""
    trip_id = planned(world)
    t = store.get(trip_id)
    t["state"]["flights_ok"] = False
    store.update(trip_id, state=t["state"])
    before = t["plan"]["days"]
    claude.readings = [reading(layout_requests=["Fort Aguada at 17:30"])]
    claude.edits = [{"edits": [edit_op(item=3, time="17:30", minutes=90, kind="sight", title="Fort Aguada")],
                     "reply": "Fort Aguada moved to 17:30.", "not_done": ""}]  # fmt: skip
    service.refine(trip_id, USER, "change Fort Aguada to 17:30")
    time.sleep(0.05)
    t = wait_status(trip_id, store.PLANNED)
    after = t["plan"]["days"][0]["items"]
    assert [i["title"] for i in after] == [i["title"] for i in before[0]["items"]]  # nothing lost
    assert after[2]["time"] == "17:30" and after[3] == before[0]["items"][3]
    assert world["flights"] == 1 and world["stays"] == 1 and world["destination"] == 1  # nothing searched
    assert claude.calls[-2:] == ["understand", "edit"]  # the change: read, then edited, never laid out
