"""Planner v2 (system prompt v2, items 1–4): richer reading of the request, the
cost table with traceable estimates, the section 7 checks, and the planner
re-laying the days once when a check fails.

Flights and hotels are the saved LetsFG responses in tests/fixtures/plan (the
dev key is out of searches; nothing here calls LetsFG or Claude)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests import plan_fixtures as fx
from tests.test_trip_planner import FakeClaude, reading, wait_status  # noqa: F401
from traveldesk.agents import claude_agent as agent
from traveldesk.plan import checks, costs, service, steps, store
from traveldesk.plan import understand as und

START, END = "2026-12-15", "2026-12-17"


# --- saved responses -----------------------------------------------------------------


def test_saved_flights_replay_on_the_requested_days():
    offers = fx.flight_offers("Delhi", "Mumbai", START, END, pax=2)
    first = offers[0]
    seg = first["outbound"]["segments"][0]
    assert (seg["origin"], seg["destination"]) == ("DEL", "BOM")
    assert seg["departure"] == f"{START}T06:05:00" and seg["arrival"] == f"{START}T08:25:00"  # saved times
    assert first["price_total"] == 10428 * 2  # saved one-way fare × 2 legs, for one adult (as searched)
    back = first["inbound"]["segments"][0]
    assert (back["origin"], back["destination"], back["departure"][:10]) == ("BOM", "DEL", END)
    assert fx.flight_offers("Delhi", "Chennai", START, END, 1) == []  # nothing saved: no invented route


def test_saved_hotels_are_priced_for_the_nights_and_party():
    saved = json.loads((fx.DIR / "hotels" / "mumbai.json").read_text())  # 2 nights, 1 adult
    found = fx.hotel_rates("Mumbai", START, "2026-12-19", pax=2)  # 4 nights, 2 travellers
    assert len(found["rates"]) == len(saved["rates"]) == 30
    assert found["rates"][0]["offer"]["price"] == pytest.approx(
        saved["rates"][0]["offer"]["price"] * 2 * 2, abs=0.01
    )


# --- item 1: reading the request --------------------------------------------------------


def _read(**over):
    base = reading() | {"questions": [], "destination_country": "IN"}
    base.pop("question"), base.pop("options")
    return und._checked(base | over)


def test_up_to_three_questions_and_the_first_kept_for_older_readers():
    qs = [{"text": f"Q{i}?", "options": ["a", "b", "c", "d"]} for i in range(5)]
    u = _read(origin_city="", start_date=None, questions=qs)
    assert [q["text"] for q in u["questions"]] == ["Q0?", "Q1?", "Q2?"]
    assert u["questions"][0]["options"] == ["a", "b", "c"]
    assert (u["question"], u["options"]) == ("Q0?", ["a", "b", "c"])
    assert u["missing"] == ["origin", "dates"]


def test_older_single_question_answer_still_reads():
    u = und._checked(reading(origin_city="", question="From where?", options=["Delhi"]))
    assert u["questions"] == [{"text": "From where?", "options": ["Delhi"]}]


def test_new_fields_are_normalised():
    u = _read(pace="frantic", budget_covers="?", diet=" jain ", children_ages=[6, 40, "x"], seniors=-1,
              red_eye_ok="no", checked_bags=9, must_dos=["Siddhivinayak", " "])  # fmt: skip
    assert (u["pace"], u["budget_covers"], u["diet"]) == ("balanced", "all", "jain")
    assert (u["children_ages"], u["seniors"], u["red_eye_ok"], u["checked_bags"]) == ([6], 0, None, None)
    assert u["must_dos"] == ["Siddhivinayak"]


def test_a_new_pace_or_diet_lays_out_the_days_only():
    before = _read()
    assert und.changed_steps(before, before | {"pace": "relaxed", "diet": "jain"}) == set()
    assert und.changed_steps(before, before | {"budget_covers": "travel_and_stay"}) == {"stays"}


def test_the_prompt_resolves_yearless_dates_forward():
    from datetime import date

    assert "next one on or after today" in und._system(date(2026, 12, 4))


# --- item 3: the cost table ----------------------------------------------------------------


def test_every_estimate_row_names_its_source_and_working():
    for (ctype, level), row in costs.ESTIMATES.items():
        assert row["food"] > 0 and row["local"] > 0 and row["entry"] > 0, (ctype, level)
        assert "numbeo.com" in row["source"] and costs.CHECKED in row["source"]
        assert "Food =" in row["notes"] and "Local =" in row["notes"]
    # Levels go up in cost within a city type.
    for ctype in costs.CITY_TYPE_ANCHORS:
        foods = [costs.ESTIMATES[(ctype, lv)]["food"] for lv in costs.LEVELS]
        assert foods == sorted(foods)


def test_city_types():
    assert costs.city_type("Mumbai", "IN") == "india_metro"
    assert costs.city_type("Goa", "IN") == "india_other"
    assert costs.city_type("London", "GB") == "intl_high"
    assert costs.city_type("Baku", "AZ") == "intl_mid"


def _mumbai(pax=1, budget=None, **over):
    u = reading(destination_city="Mumbai", start_date=START, end_date=END, pax=pax, budget=budget) | {
        "destination_country": "IN", "budget_covers": "all"} | over  # fmt: skip
    found = fx.hotel_rates("Mumbai", START, END, pax)
    offers = fx.flight_offers("Delhi", "Mumbai", START, END, pax)
    flight = steps.flight_view(offers[0])
    rates = sorted(found["rates"], key=lambda r: -r["offer"]["price"])
    stay = steps.stay_view(rates[0], u, found["searched_at"])  # the dearest saved hotel
    alts = [steps.flight_view(o) for o in offers[1:3]]
    return u, flight, stay, alts, found["rates"]


def test_cost_table_adds_up_and_labels_estimates():
    u, flight, stay, alts, rates = _mumbai(pax=2)
    t = costs.table(u, flight, stay, steps.airport_point("BOM"), alts, rates)
    by = {ln["item"]: ln for ln in t["lines"]}
    assert not by["Flights"]["estimate"] and by["Flights"]["source"] == "LetsFG live fare"
    assert all(by[k]["estimate"] for k in ("Local transport", "Food", "Entry fees and activities", "Buffer"))
    assert t["total"] == pytest.approx(sum(ln["total"] for ln in t["lines"]), abs=1)
    assert by["Buffer"]["total"] == pytest.approx(
        0.08 * sum(by[k]["total"] for k in by if k != "Buffer"), abs=2
    )
    assert t["perPerson"] == round(t["total"] / 2)
    assert "road km airport ↔ hotel" in by["Local transport"]["note"]  # from the hotel's real position


def test_flights_cost_the_fare_per_traveller_times_travellers():
    """LetsFG prices per person and the planner searches for one adult: a party of 3 pays
    the fare 3 times, and the per-person column shows the fare itself (not ÷ 3 again)."""
    u, flight, stay, alts, rates = _mumbai(pax=3)
    fare = flight["price"]
    t = costs.table(u, flight, stay, None, alts, rates)
    by = {ln["item"]: ln for ln in t["lines"]}
    assert by["Flights"]["total"] == round(fare * 3)
    assert by["Flights"]["perPerson"] == round(fare)
    assert by["Flights"]["note"].startswith(f"{fare:,.0f} per traveller × 3")
    solo = costs.table(_mumbai(pax=1)[0], flight, stay, None, alts, rates)
    assert {ln["item"]: ln for ln in solo["lines"]}["Flights"]["total"] == round(fare)
    # a cheaper flight saves its difference for every traveller
    cheaper = dict(alts[0], price=fare - 1000)
    over = costs.table(u | {"budget": 1000}, flight, stay, None, [cheaper], rates)
    fix = next(f for f in over["fixes"] if f["text"].startswith("Take "))
    assert fix["saves"] == 3000


def test_over_budget_gives_the_cheapest_fixes_from_the_saved_search():
    u, flight, stay, alts, rates = _mumbai(budget=20000)
    t = costs.table(u, flight, stay, steps.airport_point("BOM"), alts, rates)
    assert t["overBy"] == t["total"] - 20000 > 0
    assert t["fixes"] and t["fixes"] == sorted(t["fixes"], key=lambda f: -f["saves"])
    hotel_fix = next(f for f in t["fixes"] if f["text"].startswith("Stay at"))
    cheapest_ok = min(r["offer"]["price"] for r in rates if (r["hotel"].get("guest_rating") or 0) >= 3.8)
    assert hotel_fix["saves"] == round(stay["price"] - cheapest_ok)


def test_a_flights_and_hotel_budget_is_compared_with_those_only():
    u, flight, stay, alts, rates = _mumbai(budget=200000, budget_covers="travel_and_stay")
    t = costs.table(u, flight, stay, None, alts, rates)
    assert t["compared"] == round(flight["price"] + stay["price"])


# --- item 4: the checks ------------------------------------------------------------------


def _plan(days, u=None, **over):
    u = u or _mumbai()[0]
    _, flight, stay, _, _ = _mumbai()
    base = {
        "trip": {"start": START, "end": END, "pax": 1},
        "days": days,
        "flights": {"chosen": flight},
        "stay": stay | {"nights": 2},
        "places": [{"name": "Gateway of India", "lat": 18.922, "lng": 72.8347}],
        "weather": [{"date": d} for d in (START, "2026-12-16", END)],
        "facts": [],
        "headsUp": [],
        "costs": {"lines": [{"item": "x", "total": 1, "source": "s"}], "total": 1},
        "errors": [],
    }
    return u, base | over


def it(time_, title, type_="place", kind="", minutes=60, lat=None, lng=None):
    return {
        "time": time_,
        "type": type_,
        "kind": kind,
        "minutes": minutes,
        "title": title,
        "sub": "",
        "lat": lat,
        "lng": lng,
    }


GOOD = [
    {
        "date": START,
        "items": [
            it("06:05", "Fly to Mumbai", "flight", "flight", 140),
            it("13:00", "Check in", "stay", "stay", 20),
            it("19:30", "Dinner near the hotel", kind="meal"),
        ],
    },  # fmt: skip
    {
        "date": "2026-12-16",
        "items": [
            it("08:00", "Breakfast at the hotel", kind="meal", minutes=45),
            it("10:00", "Gateway of India", kind="sight", minutes=90, lat=18.922, lng=72.8347),
            it("13:00", "Lunch near Colaba", kind="meal"),
            it("14:30", "Rest at the hotel", kind="rest", minutes=120),
            it("19:30", "Dinner near the hotel", kind="meal"),
        ],
    },  # fmt: skip
    {
        "date": END,
        "items": [
            it("03:30", "Check out", "stay", "stay", 15),
            it("03:40", "Cab to the airport", kind="transfer", minutes=20),
            it("06:05", "Fly home", "flight", "flight", 140),
        ],
    },  # fmt: skip
]


def _by_id(results):
    return {r["id"]: r for r in results}


def test_a_sound_plan_passes_every_check():
    u, plan = _plan(GOOD)
    results = checks.run(u, plan)
    assert not checks.failed(results), checks.failed(results)


def test_sightseeing_before_landing_plus_transfer_fails():
    days = json.loads(json.dumps(GOOD))
    days[0]["items"].insert(1, it("08:30", "Gateway of India", kind="sight", lat=18.922, lng=72.8347))
    r = _by_id(checks.run(*_plan(days)))["arrival_departure"]
    assert r["ok"] is False and "before landing + transfer" in r["detail"]


def test_a_late_checkout_for_an_early_flight_fails():
    days = json.loads(json.dumps(GOOD))
    days[2]["items"][0]["time"] = "05:00"
    assert _by_id(checks.run(*_plan(days)))["arrival_departure"]["ok"] is False


def test_a_named_restaurant_and_an_unlisted_sight_are_ungrounded():
    days = json.loads(json.dumps(GOOD))
    days[1]["items"][2]["title"] = "Lunch at Leopold Cafe"
    days[1]["items"].append(it("21:00", "Haji Ali Dargah", kind="sight"))
    r = _by_id(checks.run(*_plan(days)))["grounded"]
    assert r["ok"] is False and "Leopold" in r["detail"] and "Haji Ali" in r["detail"]


def test_pace_must_dos_and_diet():
    u = _mumbai()[0] | {"pace": "relaxed", "must_dos": ["Marine Drive"], "diet": "jain"}
    days = json.loads(json.dumps(GOOD))
    days[1]["items"] += [
        it("16:30", "Kala Ghoda", kind="sight", lat=18.93, lng=72.83),
        it("18:00", "Colaba Causeway", kind="sight", lat=18.92, lng=72.83),
    ]
    r = _by_id(checks.run(*_plan(days, u)))
    assert r["pace"]["ok"] is False and r["must_dos"]["ok"] is False and r["needs"]["ok"] is False


def test_no_durations_means_slack_cant_be_shown():
    days = json.loads(json.dumps(GOOD))
    for d in days:
        for i in d["items"]:
            i["minutes"] = None
    assert _by_id(checks.run(*_plan(days)))["slack"]["ok"] is False


def test_over_budget_passes_only_when_stated_with_fixes():
    u = _mumbai(budget=1000)[0]
    u_, plan = _plan(
        GOOD, u, costs={"lines": [{"item": "x", "total": 5000, "source": "s"}], "total": 5000, "fixes": []}
    )
    assert _by_id(checks.run(u, plan))["budget"]["ok"] is False
    plan["costs"]["fixes"] = [{"text": "cheaper hotel", "saves": 4000}]
    plan["headsUp"] = ["Over budget by ₹4,000."]
    assert _by_id(checks.run(u, plan))["budget"]["ok"] is True


def test_international_needs_the_visa_line():
    u = _mumbai()[0] | {"destination_country": "GB"}
    assert _by_id(checks.run(*_plan(GOOD, u)))["documents"]["ok"] is False


# --- the planner end to end (saved responses, fake Claude) -------------------------------


class V2Claude(FakeClaude):
    """Answers the itinerary with a layout from `layouts` in turn (last one repeats)."""

    def __init__(self, layouts):
        super().__init__()
        self.layouts = layouts
        self.itinerary_inputs: list[dict] = []

    def create(self, **kw):
        if "turn it\ninto trip fields" in kw["system"]:
            return super().create(**kw)
        self.calls.append("itinerary")
        self.itinerary_inputs.append(json.loads(kw["messages"][0]["content"]))
        out = self.layouts.pop(0) if len(self.layouts) > 1 else self.layouts[0]
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(out))],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            stop_reason="end_turn",
        )


def _layout(days):
    ref = lambda i: "place:0" if i.get("lat") else ("flight_out" if i["type"] == "flight" else "")  # noqa: E731
    return {"days": [d | {"backup": ""} | {"items": [i | {"ref": ref(i)} for i in d["items"]]} for d in days],
            "tips": ["a", "b", "c"], "reply": "Done."}  # fmt: skip


@pytest.fixture
def saved_world(monkeypatch):
    u = reading(origin_city="Delhi", destination_city="Mumbai", start_date=START, end_date=END, budget=60000) | {
        "destination_country": "IN"}  # fmt: skip
    monkeypatch.setattr(steps.searches, "find_offers", fx.find_offers(u))
    monkeypatch.setattr(
        steps, "stays", lambda u: fx.hotel_rates("Mumbai", u["start_date"], u["end_date"], u["pax"])
    )
    monkeypatch.setattr(steps, "destination", lambda u: {
        "point": {}, "weather": [{"date": d, "hi": 31, "lo": 22, "code": 0} for d in (START, "2026-12-16", END)],
        "places": [{"name": "Gateway of India", "sub": "Monument", "photoUrl": None, "lat": 18.922, "lng": 72.8347}]})  # fmt: skip
    return u


def _start(monkeypatch, u, layouts):
    fake = V2Claude(layouts)
    fake.readings = [u]
    monkeypatch.setattr(agent, "_client", lambda: fake)
    out = service.start("UEMP1", "Delhi to Mumbai 15-17 Dec, 60k")
    t = wait_status(out["tripId"], store.PLANNED, store.FAILED, timeout=10)
    return fake, t


def test_a_failed_check_lays_out_the_days_once_more(monkeypatch, saved_world):
    bad = json.loads(json.dumps(GOOD))
    bad[0]["items"].insert(1, it("08:30", "Gateway of India", kind="sight"))  # before landing
    fake, t = _start(monkeypatch, saved_world, [_layout(bad), _layout(GOOD)])
    assert fake.calls.count("itinerary") == 2
    assert any("before landing" in p for p in fake.itinerary_inputs[1]["problems"])
    plan = t["plan"]
    assert not [r for r in plan["checks"] if r["ok"] is False and r["id"] in checks.ITINERARY_CHECKS]
    assert plan["costs"]["total"] == plan["total"] and len(plan["tips"]) == 3


def test_what_still_fails_is_a_heads_up(monkeypatch, saved_world):
    bad = json.loads(json.dumps(GOOD))
    bad[0]["items"].insert(1, it("08:30", "Gateway of India", kind="sight"))
    fake, t = _start(monkeypatch, saved_world, [_layout(bad)])
    assert fake.calls.count("itinerary") == 2  # tried once more, then shown with the heads-up
    assert any(h.startswith("Arrival and departure days") for h in t["plan"]["headsUp"])


def test_itinerary_gets_times_worked_out_from_the_data(monkeypatch, saved_world):
    fake, t = _start(monkeypatch, saved_world, [_layout(GOOD)])
    sent = fake.itinerary_inputs[0]
    assert sent["arrival"]["lands"] == "08:25"  # the saved DEL–BOM arrival
    assert sent["departure"]["leave_hotel_by"] < "04:05"  # 06:05 − 2 h − the drive
    assert sent["places"][0]["minutes_from_hotel"] is not None
    assert sent["weather"][0]["sky"] == "clear"


def test_the_hotel_leaves_room_for_the_estimates(monkeypatch, saved_world):
    fake, t = _start(monkeypatch, saved_world, [_layout(GOOD)])
    plan = t["plan"]
    assert plan["costs"]["total"] <= 60000 or plan["costs"]["fixes"]


def test_assumed_cost_facts_ask_to_confirm(monkeypatch, saved_world):
    u = saved_world | {"facts": [{"key": "trip_type", "label": "Round trip", "said": False}]}
    fake, t = _start(monkeypatch, u, [_layout(GOOD)])
    assert any(h.startswith("Assumed: Round trip") for h in t["plan"]["headsUp"])


def test_a_trip_running_past_the_forecast_says_so(monkeypatch):
    from datetime import date

    monkeypatch.setattr(steps.trip, "today", lambda: date(2026, 12, 4))  # forecast to 19 Dec
    assert steps.forecast_note({"start_date": "2026-12-10", "end_date": "2026-12-12"}, []) is None
    assert "up to 19 Dec" in steps.forecast_note({"start_date": "2026-12-18", "end_date": "2026-12-20"}, [{}])
    assert "16 days before" in steps.forecast_note({"start_date": "2027-01-10", "end_date": "2027-01-12"}, [])


def test_the_ride_from_the_airport_may_start_at_landing():
    days = json.loads(json.dumps(GOOD))
    days[0]["items"].insert(1, it("08:25", "Cab to the hotel", kind="transfer", minutes=40))
    assert _by_id(checks.run(*_plan(days)))["arrival_departure"]["ok"] is True


def test_the_flight_search_text_carries_the_dates():
    """The search stops at "no departure date" when the text has none, before the
    trip fields are applied: every planner search failed that way (3–4 Dec)."""
    text, fields = steps.flight_request(reading(start_date=START, end_date=END, pax=2))
    assert text == f"Mumbai to Goa on {START} returning {END} for 2 people"
    assert fields["depart_date"] == START and fields["return_date"] == END
