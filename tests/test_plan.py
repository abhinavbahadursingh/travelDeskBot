"""POST /api/plan: typed and spoken trip requests, follow-ups in a session, "book it"."""

from __future__ import annotations

import pytest

from traveldesk.web.plan import PlanStore, trip_length

DEL_GOI = {
    "status": "ok",
    "origin": "DEL",
    "destination": "GOI",
    "origin_city": "New Delhi",
    "destination_city": "Goa",
    "date_from": "2026-12-15",
    "return_from": None,
    "passengers": 2,
}


class FakeExtract:
    """Stands in for Claude's extract_trip: records what it was asked."""

    def __init__(self, answer=None):
        self.calls: list[tuple[str, dict | None]] = []
        self.answer = answer or (lambda text: DEL_GOI)

    def __call__(self, text, overrides):
        self.calls.append((text, overrides))
        return dict(self.answer(text))


def ask(store, text, mode="text", sid="session-1", lang="en-IN"):
    return store.handle({"text": text, "input_mode": mode, "session_id": sid, "lang": lang})


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Plan a 3 day trip from Delhi to Goa on 15 December for 2 people", (3, "days")),
        ("Jaipur ka 2 din ka trip plan karo next weekend", (2, "days")),
        ("जयपुर का 2 दिन का ट्रिप प्लान करो", (2, "days")),
        ("जयपुर का दो दिन का ट्रिप", (2, "days")),
        ("Goa for three nights", (3, "nights")),
        ("Plan a 3 day trip to Goa — Make it 4 days instead", (4, "days")),
        ("Delhi to Goa, back in 3 days", None),  # when, not how long
        ("Delhi to Goa, 3 days later", None),
        ("Delhi to Goa tomorrow, dinner on the beach", None),
        ("Delhi to Goa on 15 December", None),
    ],
)
def test_trip_length(text, expected):
    assert trip_length(text) == expected


def test_a_typed_plan_has_the_trip_and_no_spoken_summary():
    fake = FakeExtract()
    status, out = ask(
        PlanStore(extract=fake), "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people"
    )
    assert status == 200
    assert out["trip"] == {
        "id": "session-1",
        "origin": "New Delhi",
        "destination": "Goa",
        "origin_code": "DEL",
        "destination_code": "GOI",
        "start": "2026-12-15",
        "end": "2026-12-17",
        "travellers": 2,
        "nights": 2,
    }
    assert out["question"] is None and out["days"] == [] and out["flights"] == []  # nothing made up
    assert {"label": "3 days", "said": True} in out["facts"]
    assert {"label": "2 travellers", "said": True} in out["facts"]
    assert out["speech_summary"] == ""  # typed: nothing to read aloud
    assert out["input_mode"] == "text" and out["action"] is None
    # The length sets the return day, so the extraction mustn't ask "back when?".
    assert fake.calls[0][1] == {"trip_type": "one_way"}


def test_a_spoken_plan_gets_a_short_summary_in_the_chosen_language():
    store = PlanStore(extract=FakeExtract())
    _, en = ask(store, "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people", mode="voice")
    assert en["speech_summary"].startswith("New Delhi to Goa, Tuesday 15 December, 3 days, 2 travellers.")
    _, hi = ask(
        store,
        "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people",
        mode="voice",
        sid="session-2",
        lang="hi-IN",
    )
    assert hi["speech_summary"].startswith("New Delhi से Goa, 15 दिसंबर, 3 दिन, 2 यात्री।")


def test_make_it_4_days_changes_the_plan_in_the_same_session():
    fake = FakeExtract()
    store = PlanStore(extract=fake)
    ask(store, "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people", mode="voice")
    status, out = ask(store, "Make it 4 days instead", mode="voice")
    assert status == 200
    assert (
        fake.calls[1][0]
        == "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people — Make it 4 days instead"
    )
    assert out["trip"]["end"] == "2026-12-18" and out["trip"]["nights"] == 3
    assert {"label": "4 days", "said": True} in out["facts"]
    # Another session is another trip.
    ask(store, "Make it 4 days instead", sid="session-other")
    assert fake.calls[2][0] == "Make it 4 days instead"


def test_a_missing_origin_is_asked_and_the_answer_joins_the_request():
    def answer(text):
        if "Delhi" in text:
            return {
                **DEL_GOI,
                "destination": "JAI",
                "destination_city": "Jaipur",
                "date_from": "2026-12-12",
                "passengers": 1,
            }
        return {
            "status": "need_info",
            "message": "Where are you flying from?",
            "origin": "",
            "destination": "JAI",
            "date_from": "2026-12-12",
            "return_from": None,
        }

    fake = FakeExtract(answer)
    store = PlanStore(extract=fake)
    _, q = ask(store, "Jaipur ka 2 din ka trip plan karo next weekend", mode="voice")
    assert q["question"] == {"text": "Where are you flying from?", "options": []}
    assert q["speech_summary"] == "Where are you flying from?"
    _, out = ask(store, "Delhi", mode="voice")
    assert fake.calls[1][0] == "Jaipur ka 2 din ka trip plan karo next weekend — Delhi"
    assert out["trip"]["destination"] == "Jaipur" and out["trip"]["end"] == "2026-12-13"
    assert {"label": "1 traveller", "said": False} in out["facts"]  # assumed: shown so it can be changed


def test_a_round_trip_without_a_return_day_offers_choices():
    fake = FakeExtract(
        lambda t: {
            "status": "need_info",
            "need_return": True,
            "message": "Round trip: when do you want to come back?",
            **{k: DEL_GOI[k] for k in ("origin", "destination", "date_from", "return_from")},
        }
    )
    _, out = ask(PlanStore(extract=fake), "Delhi to Goa round trip on 15 Dec")
    assert out["question"]["options"] == ["Back in 2 days", "Back in 3 days", "One way"]
    assert fake.calls[0][1] is None  # no length said: the extraction decides


@pytest.mark.parametrize(
    "said", ["book it", "Book it please", "ok book karo", "बुक करो", "yes, go ahead and book"]
)
def test_book_it_returns_the_plan_with_a_book_action_and_no_new_extraction(said):
    fake = FakeExtract()
    store = PlanStore(extract=fake)
    _, plan = ask(store, "Plan a 3 day trip from Delhi to Goa on 15 December for 2 people", mode="voice")
    _, out = ask(store, said, mode="voice")
    assert out["action"] == "book"
    assert out["trip"] == plan["trip"]
    assert "Confirm" in out["speech_summary"]
    assert len(fake.calls) == 1


def test_book_it_without_a_plan_asks_for_one():
    _, out = ask(PlanStore(extract=FakeExtract()), "book it", mode="voice")
    assert out["action"] is None and out["question"]["text"].startswith("There's no plan to book yet")


@pytest.mark.parametrize("said", ["Book a flight from Delhi to Goa on 15 Dec", "booking for 2 people to Goa"])
def test_a_request_that_mentions_booking_is_still_a_trip_request(said):
    fake = FakeExtract()
    _, out = ask(PlanStore(extract=fake), said)
    assert out["action"] is None and len(fake.calls) == 1


@pytest.mark.parametrize(
    "body, error",
    [
        ({"text": ""}, "Describe the trip"),
        ({"text": "x" * 301}, "Describe the trip"),
        ({"text": "Goa", "input_mode": "telepathy"}, "input_mode"),
        ({"text": "Goa", "session_id": "../../etc"}, "session_id"),
    ],
)
def test_bad_requests_are_refused(body, error):
    status, out = PlanStore(extract=FakeExtract()).handle(body)
    assert status == 400 and error in out["error"]


def test_a_session_id_is_made_when_none_is_sent():
    _, out = PlanStore(extract=FakeExtract()).handle({"text": "Delhi to Goa on 15 Dec"})
    assert len(out["session_id"]) >= 8 and out["trip"]["id"] == out["session_id"]


def test_extraction_failure_is_a_plain_message_and_the_text_is_not_kept():
    calls = []

    def broken(text, overrides):
        calls.append(text)
        raise RuntimeError("anthropic down")

    store = PlanStore(extract=broken)
    status, out = ask(store, "Delhi to Goa on 15 Dec")
    assert status == 500 and "Try again" in out["error"]
    ask(store, "Delhi to Goa on 15 Dec")
    assert calls[1] == "Delhi to Goa on 15 Dec"  # retried as is, not joined to the failed try


def test_sessions_expire():
    now = [0.0]
    fake = FakeExtract()
    store = PlanStore(extract=fake, clock=lambda: now[0])
    ask(store, "Delhi to Goa on 15 Dec")
    now[0] += 7 * 3600
    ask(store, "Make it 4 days instead")
    assert fake.calls[1][0] == "Make it 4 days instead"


@pytest.mark.parametrize(
    "text, said",
    [
        ("Jaipur ka 2 din ka trip plan karo next weekend", False),
        ("Delhi to Jaipur next weekend", True),
        ("DEL-JAI on 5 Dec", True),
        ("दिल्ली से जयपुर का 2 दिन का ट्रिप", True),
        ("2 day trip to Jaipur from home", True),
    ],
)
def test_a_departure_city_nobody_said_is_shown_as_assumed(text, said):
    fake = FakeExtract(
        lambda t: {**DEL_GOI, "destination": "JAI", "destination_city": "Jaipur", "passengers": 1}
    )
    _, out = ask(PlanStore(extract=fake), text, mode="voice")
    labels = {f["label"]: f["said"] for f in out["facts"]}
    if said:
        assert labels["New Delhi → Jaipur"] is True
        assert "assumed" not in out["speech_summary"]
    else:
        assert labels["From New Delhi"] is False and labels["To Jaipur"] is True
        assert "I've assumed you leave from New Delhi." in out["speech_summary"]
